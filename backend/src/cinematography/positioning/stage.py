"""
Stage 2 of the cinematography pipeline: Position Planning.

Three substages
---------------
Substage 1 (grouping)     : LLM reads LayoutLib + script positions →
                            assigns positions (with characters) to groups (2+) or singles.
Substage 2 (planning)     : LLM reads groups + scene_info →
                            assigns region / neartarget / layout / lookat.
Substage 3 (coordinates)  : CoordinateSkill computes x/y/z for each position
                            (stored in position_coordinates, separate from position_detail).

Outputs
-------
position_plan_json   – {where, groups: [{group_id, layout, region, neartarget,
                        positions: [{position_id, character}], lookat}],
                        singles: [{position_id, character, region, neartarget, lookat}]}
position_detail_json – {where, groups: [{position_id, group_id, region, character,
                        layout, lookat}], singles: [{position_id, character, region,
                        neartarget, lookat}]}
"""

import copy
import json
import logging
import math
from pathlib import Path
from typing import Any, Dict, List, Optional

from .coordinate_skill import CoordinateSkill
from .grounding import NavMeshGrounding
from .facing import resolve_legacy_facing
from .detail_converter import PositionDetailConverter
from .rules import cinematography_position_grouping_prompt, cinematography_position_planning_prompt
from ...position_metadata import attach_position_metadata, normalize_position_metadata
from ...schema import validate_position_plan, format_position_plan_errors
from ...scene_segments import is_empty_shot

logger = logging.getLogger(__name__)

STAGE_FILENAME = "director_stage2_position_planning.json"
GROUPING_FILENAME = "position_stage1_grouping.json"
PLANNING_FILENAME = "position_stage2_planning.json"
COORDINATE_FILENAME = "position_stage3_compilation.json"


class CinematographyPositionStage:

    def __init__(
        self,
        script_json: Dict,
        scene_info_json: Dict,
        layout_lib_json: Dict,
        llm_client,
        stage_output_dir,
        progress_callback=None,
        scene_grid=None,
    ):
        self.script_json = script_json
        self.scene_info_json = scene_info_json
        self.layout_lib_json = layout_lib_json
        self.llm_client = llm_client
        self.stage_output_dir = Path(stage_output_dir)
        self.stage_output_dir.mkdir(parents=True, exist_ok=True)
        self.progress_callback = progress_callback
        self.scene_grid = scene_grid

        self.grouping_result: Optional[Dict] = None
        self.planning_result: Optional[Dict] = None
        self.coordinate_result: Optional[Dict] = None

    # ──────────────────────────────────────────────
    # Public
    # ──────────────────────────────────────────────

    def run(self) -> Dict:
        where = self._resolve_where()
        position_ids = self._collect_position_ids()
        char_map = self._collect_position_characters()
        shot_descriptions = self._collect_shot_descriptions()

        # Substage 1: grouping (with character assignments)
        fallback_plan = None
        try:
            self.grouping_result = self._run_grouping(where, position_ids, char_map, shot_descriptions)
        except ValueError as exc:
            self.grouping_result = self._fallback_grouping(position_ids, char_map)
            fallback_plan = self._fallback_planning(where, self.grouping_result)
            logger.warning("[Stage2][grouping] using scene anchors for preview: %s", exc)
            self._emit_progress("warning", "position_anchor_preview", "站位模型未返回可用方案，已用现有场景锚点生成预览。点位待验收。")
        self._save(GROUPING_FILENAME, self.grouping_result)
        self._emit_progress("success", "position_grouping", self._format_grouping_summary(where, self.grouping_result))
        logger.info("[Stage2][grouping] groups=%d singles=%d",
                    len(self.grouping_result.get("groups", [])),
                    len(self.grouping_result.get("singles", [])))

        # Substage 2: planning (region/neartarget/lookat)
        self.planning_result = fallback_plan if fallback_plan is not None else self._run_planning(where, self.grouping_result)
        position_metadata = normalize_position_metadata(self.script_json)
        attach_position_metadata(self.planning_result, position_metadata)
        self._save(PLANNING_FILENAME, self.planning_result)
        self._emit_progress("success", "position_planning", self._format_planning_summary(where, self.planning_result))
        logger.info("[Stage2][planning] done")

        # Substage 3: coordinate calculation
        self.coordinate_result = self._run_coordinates(self.planning_result)
        self._save(COORDINATE_FILENAME, self.coordinate_result)
        self._emit_progress("success", "position_coordinates", self._format_coordinate_summary(where, self.coordinate_result))
        logger.info("[Stage2][coordinates] positions resolved=%d",
                    len(self.coordinate_result.get("positions", {})))

        # Build position_detail via PositionDetailConverter (same as Unity)
        position_detail = PositionDetailConverter(self.planning_result).convert()
        attach_position_metadata(position_detail, position_metadata)

        stage_result = {
            "where": where,
            "stage": "position_planning",
            "substages": {
                "grouping": copy.deepcopy(self.grouping_result),
                "planning": copy.deepcopy(self.planning_result),
                "coordinates": copy.deepcopy(self.coordinate_result),
            },
            "position_plan": copy.deepcopy(self.planning_result),
            "position_detail": copy.deepcopy(position_detail),
            "position_coordinates": copy.deepcopy(self.coordinate_result),
        }
        self._save(STAGE_FILENAME, stage_result)
        return stage_result

    def _emit_progress(self, level: str, phase: str, message: str) -> None:
        if not self.progress_callback:
            return
        try:
            self.progress_callback(level, phase, message)
        except Exception:
            pass

    def _format_grouping_summary(self, where: str, grouping: Dict) -> str:
        lines = [f"📍 [摄影指导期][Stage2]《{where}》站位分组完成"]
        for group in grouping.get("groups", [])[:6]:
            chars = ", ".join(
                item.get("character") or item.get("position_id", "")
                for item in group.get("positions", [])
            )
            lines.append(f"- {group.get('group_id', 'Group')}: {chars} / {group.get('layout', 'layout')}")
        for single in grouping.get("singles", [])[:6]:
            lines.append(f"- 单人: {single.get('character') or single.get('position_id', '')}")
        return "\n".join(lines)

    def _format_planning_summary(self, where: str, planning: Dict) -> str:
        lines = [f"📍 [摄影指导期][Stage2]《{where}》区域与朝向规划完成"]
        for group in planning.get("groups", [])[:6]:
            chars = ", ".join(
                item.get("character") or item.get("position_id", "")
                for item in group.get("positions", [])
            )
            lines.append(f"- {group.get('group_id', 'Group')}: {chars} → {group.get('region', '')}")
        for single in planning.get("singles", [])[:6]:
            lines.append(
                f"- {single.get('character') or single.get('position_id', '')}: {single.get('region', '')} / {single.get('neartarget', '')}"
            )
        return "\n".join(lines)

    def _format_coordinate_summary(self, where: str, coordinates: Dict) -> str:
        positions = coordinates.get("positions", {})
        lines = [f"📍 [摄影指导期][Stage2]《{where}》坐标计算完成：{len(positions)} 个位置"]
        for position_id, value in list(positions.items())[:8]:
            if isinstance(value, dict):
                x = value.get("x", value.get("X", ""))
                y = value.get("y", value.get("Y", ""))
                z = value.get("z", value.get("Z", ""))
                lines.append(f"- {position_id}: ({x}, {y}, {z})")
            else:
                lines.append(f"- {position_id}: {value}")
        return "\n".join(lines)

    # ──────────────────────────────────────────────
    # Substage implementations
    # ──────────────────────────────────────────────

    def _run_grouping(
        self,
        where: str,
        position_ids: List[str],
        char_map: Dict[str, str],
        shot_descriptions: Dict,
    ) -> Dict:
        # Build enriched list with character info for the LLM
        positions_with_chars = [
            {"position_id": pid, "character": char_map.get(pid, "")}
            for pid in position_ids
        ]
        system_prompt = cinematography_position_grouping_prompt
        user_payload = {
            "where": where,
            "positions": positions_with_chars,
            "shot_descriptions": shot_descriptions,
            "layout_lib": self.layout_lib_json,
        }
        for attempt in range(3):
            try:
                result = self.llm_client.complete_json(system_prompt, user_payload)
                result.setdefault("groups", [])
                result.setdefault("singles", [])
                self._backfill_characters(result, char_map)
                errors = self._position_coverage_errors(result, position_ids)
                if not errors:
                    return result
                error = "; ".join(errors)
            except RuntimeError as exc:
                # The shared client has already used its retry budget at this point.
                raise ValueError(f"站位分组未取得模型方案：{exc}") from exc
            except Exception as exc:
                error = str(exc)
            user_payload["correction_required"] = error + "；请重新输出完整分组，每个输入位置恰好出现一次。"
            logger.warning("[Stage2][grouping] attempt %d/3: %s", attempt + 1, error)
        raise ValueError("站位分组失败：" + error)

    def _run_planning(self, where: str, grouping: Dict) -> Dict:
        system_prompt = cinematography_position_planning_prompt

        MAX_RETRIES = 2
        correction = ""
        for attempt in range(MAX_RETRIES + 1):
            user_payload: Dict = {
                "grouping": grouping,
                "scene_info": self.scene_info_json,
            }
            if correction:
                user_payload["correction_required"] = correction
            try:
                result = self.llm_client.complete_json(system_prompt, user_payload)
                result.setdefault("where", where)
                result.setdefault("groups", grouping.get("groups", []))
                result.setdefault("singles", grouping.get("singles", []))

                plan_validation = validate_position_plan(result)
                plan_validation["errors"].extend(self._position_coverage_errors(result, self._collect_position_ids()))
                if not plan_validation["errors"]:
                    # 写入 outputs 前强制丢弃 group 层的 neartarget
                    for g in result.get("groups", []):
                        g.pop("neartarget", None)
                    return result

                error_msg = format_position_plan_errors(plan_validation["errors"])
                logger.warning(
                    "[Stage2][planning] schema 校验失败（尝试 %d/%d）:\n%s",
                    attempt + 1, MAX_RETRIES + 1, error_msg,
                )
                if attempt < MAX_RETRIES:
                    correction = (
                        f"上次输出存在以下字段问题，请修正后重新输出完整 JSON：\n{error_msg}"
                    )
                else:
                    logger.warning("[Stage2][planning] 已达最大重试次数，停止坐标生成")

            except Exception as exc:
                logger.warning("[Stage2][planning] LLM failed (%s), using fallback", exc)
                result = self._fallback_planning(where, grouping)
                for g in result.get("groups", []):
                    g.pop("neartarget", None)
                return result

        raise ValueError("站位规划校验失败：" + error_msg)

    def _run_coordinates(self, planning: Dict) -> Dict:
        """Resolve preferences to exact exported NavMesh XYZ before camera planning."""
        skill = CoordinateSkill()
        grounding = NavMeshGrounding(self.scene_grid)
        positions: Dict[str, Dict[str, Any]] = {}
        occupied = set()

        for group in planning.get("groups", []):
            region = group.get("region", "")
            neartarget = group.get("neartarget", "")
            layout = group.get("layout", "two_person")
            pos_ids = [item.get("position_id", "") for item in group.get("positions", [])]

            coords = skill.calculate(
                region_name=region,
                anchor_name=neartarget,
                layout=layout,
                layout_lib=self.layout_lib_json,
                scene_info=self.scene_info_json,
                group_positions=pos_ids,
                grounding=grounding,
                occupied=occupied,
            )
            positions.update(coords)

        for single in planning.get("singles", []):
            pos_id = single.get("position_id", "")
            region = single.get("region", "")
            neartarget = single.get("neartarget", "")

            coords = skill.calculate(
                region_name=region,
                anchor_name=neartarget,
                layout="single",
                layout_lib=self.layout_lib_json,
                scene_info=self.scene_info_json,
                group_positions=[pos_id],
                grounding=grounding,
                occupied=occupied,
            )
            positions.update(coords)

        result = {
            "where": planning.get("where", ""),
            "placement_mode": "navmesh_ground",
            "positions": positions,
        }
        resolve_legacy_facing(result, planning, self.scene_info_json, self.script_json)
        return result

    # ──────────────────────────────────────────────
    # Fallbacks
    # ──────────────────────────────────────────────

    def _fallback_grouping(self, position_ids: List[str], char_map: Dict[str, str]) -> Dict:
        """All positions become singles when LLM grouping fails."""
        return {
            "groups": [],
            "singles": [
                {"position_id": pid, "character": char_map.get(pid, ""), "rationale": "fallback"}
                for pid in position_ids
            ],
        }

    def _fallback_planning(self, where: str, grouping: Dict) -> Dict:
        """Assign compatibility previews to existing anchors with finite coordinates."""
        groups = grouping.get("groups", [])
        singles = grouping.get("singles", [])
        if not groups and not singles:
            return {"where": where, "groups": [], "singles": []}
        anchors = []
        for region in self.scene_info_json.get("regions", []):
            for anchor in region.get("anchors", []):
                point = anchor.get("position") or {}
                values = [point.get(axis) for axis in ("x", "y", "z")]
                if region.get("name") and anchor.get("name") and all(type(value) in (int, float) and math.isfinite(value) for value in values):
                    anchors.append((region["name"], anchor["name"]))
        if not anchors:
            raise ValueError(f"场景「{where}」缺少可用锚点，无法生成点位预览。")

        planned_groups = [
            {**group, "region": anchors[index % len(anchors)][0], "layout": group.get("layout") or "two_person",
             "lookat": {"mode": "center"}}
            for index, group in enumerate(groups)
        ]
        planned_singles = []
        for index, single in enumerate(singles, start=len(groups)):
            region, anchor = anchors[index % len(anchors)]
            planned = {**single, "region": region, "neartarget": anchor, "lookat": "center"}
            planned.pop("layout", None)
            planned_singles.append(planned)
        result = {"where": where, "groups": planned_groups, "singles": planned_singles}
        errors = validate_position_plan(result)["errors"]
        if errors:
            raise ValueError("锚点预览未通过校验：" + format_position_plan_errors(errors))
        return result

    # ──────────────────────────────────────────────
    # Helpers
    # ──────────────────────────────────────────────

    def _resolve_where(self) -> str:
        return (self.script_json.get("scene information", {}).get("where")
                or self.script_json.get("where", ""))

    @staticmethod
    def _position_coverage_errors(result: Dict, expected: List[str]) -> List[str]:
        from collections import Counter
        entries = [item for group in result.get("groups", []) for item in group.get("positions", [])]
        entries.extend(result.get("singles", []))
        counts = Counter(item.get("position_id", "") for item in entries)
        errors = [f"位置 {pid} 必须恰好出现一次，实际 {counts[pid]} 次" for pid in expected if counts[pid] != 1]
        errors.extend(f"未知位置 {pid}" for pid in counts if pid not in expected)
        return errors

    def _collect_position_ids(self) -> List[str]:
        """All unique Position IDs used in the script, in first-seen order."""
        ids: List[str] = []
        seen: set = set()

        def add(pos_id: str):
            if pos_id and pos_id not in seen:
                seen.add(pos_id)
                ids.append(pos_id)

        for entry in self.script_json.get("initial position", []):
            add(entry.get("position", ""))
        for beat in self.script_json.get("scene", []):
            for entry in beat.get("current position", []):
                add(entry.get("position", ""))
            for move in beat.get("move", []):
                add(move.get("destination", ""))
        return ids

    def _collect_position_characters(self) -> Dict[str, str]:
        """
        Build position_id → character mapping from the script.
        First assignment wins (initial position has priority).
        """
        char_map: Dict[str, str] = {}

        def assign(pos_id: str, character: str):
            if pos_id and character and pos_id not in char_map:
                char_map[pos_id] = character

        for entry in self.script_json.get("initial position", []):
            assign(entry.get("position", ""), entry.get("character", ""))
        for beat in self.script_json.get("scene", []):
            for entry in beat.get("current position", []):
                assign(entry.get("position", ""), entry.get("character", ""))
            for move in beat.get("move", []):
                assign(move.get("destination", ""), move.get("character", ""))
        return char_map

    def _collect_shot_descriptions(self) -> Dict[int, str]:
        """beat_index → shot_description (non-empty only)."""
        result: Dict[int, str] = {}
        for i, beat in enumerate(self.script_json.get("scene", []), start=1):
            if is_empty_shot(beat):
                continue
            desc = beat.get("shot_description", "")
            if desc:
                result[i] = desc
        return result

    def _backfill_characters(self, grouping: Dict, char_map: Dict[str, str]):
        """Fill missing character fields in grouping output from char_map."""
        for group in grouping.get("groups", []):
            for item in group.get("positions", []):
                if isinstance(item, dict) and not item.get("character"):
                    item["character"] = char_map.get(item.get("position_id", ""), "")
        for single in grouping.get("singles", []):
            if isinstance(single, dict) and not single.get("character"):
                single["character"] = char_map.get(single.get("position_id", ""), "")

    def _save(self, filename: str, data: Any):
        path = self.stage_output_dir / filename
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
