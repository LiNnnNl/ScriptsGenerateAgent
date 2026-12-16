"""
cinematography package — post-processing pipeline for shot/camera planning.

Entry point: run_cinematography_pipeline()
"""
import copy
import json
import logging
from pathlib import Path

from .client import LLMJsonClient
from .camera import CameraPlanningStage, ShotPlanningStage
from .positioning import CinematographyPositionStage
from .positioning.grounding import load_scene_grid
from ..scene_segments import acting_characters, is_empty_shot, is_silent_beat, protect_empty_shot, protect_empty_shots

# Lazy import to avoid circular dependency — schema lives outside this package
def _get_camera_validators():
    import sys, importlib
    mod = importlib.import_module("src.schema")
    return mod.validate_camera_script, mod.format_camera_script_errors

logger = logging.getLogger(__name__)

# ───────────────��──────────────────────────────
# shot_blend mapping: Stage 3 → current framework
# ─────────────────���────────────────────────────
# Current framework only recognises "cut" / "blend" / "easein".
# Stage 3 uses a richer set; map them back so downstream Unity stays compatible.
_SHOT_BLEND_MAP = {
    "Cut":        "cut",
    "Hard In":    "cut",
    "Hard Out":   "cut",
    "Ease In":    "easein",
    "Ease In Out":"blend",
    "Ease Out":   "blend",
    "Linear":     "blend",
    "Custom":     "blend",
}


# ──────────────────────────────────────────────
# Public API
# ─────────────────────────────────────────────��

def run_cinematography_pipeline(script, scene, resource_dir, output_dir, timestamp, act_scene_map=None, progress_callback=None, source_context=None, write_outputs=True):
    """
    Synchronous three-stage cinematography post-processing pipeline.
    Designed to run inside asyncio.get_event_loop().run_in_executor().

    Args:
        script: list of scene-objects (draft_script from autogen pipeline)
        scene: Scene object from resource_loader（默认/单场景的锚点来源）
        resource_dir: Path to backend/resources/
        output_dir: str path for output files
        timestamp: int timestamp used for naming
        act_scene_map: 可选，{幕序号(0-based): Scene}。多场景模式下据此按幕取对应
            场景的锚点 scene_info（不依赖剧本字段，按 index 直接定位）；
            未提供或某幕缺失时回退到默认 `scene` 的 base_scene_info（单场景行为不变）。

    Returns:
        {"ok": True, "enriched_script": [...], "filename": "cinematography_*.json"}
        {"ok": False, "error": "..."}
    """
    try:
        from .. import position_integration
        if position_integration.enabled():
            return position_integration.run_cinematography(
                script, scene, resource_dir, output_dir, timestamp, act_scene_map, progress_callback, source_context, write_outputs)
        resource_dir = Path(resource_dir)
        output_dir = Path(output_dir)

        camera_lib_path = resource_dir / "cinematography" / "CameraLib.json"
        if not camera_lib_path.exists():
            return {"ok": False, "error": f"CameraLib.json not found at {camera_lib_path}"}

        with open(camera_lib_path, "r", encoding="utf-8-sig") as f:
            camera_lib = json.load(f)

        layout_lib_path = resource_dir / "cinematography" / "LayoutLib.json"
        if not layout_lib_path.exists():
            return {"ok": False, "error": f"LayoutLib.json not found at {layout_lib_path}"}

        with open(layout_lib_path, "r", encoding="utf-8-sig") as f:
            layout_lib = json.load(f)

        # Base scene_info built from resource (where = scene.name placeholder)
        base_scene_info = get_scene_info_json(scene, resource_dir)
        ground_grids = {}
        for act_index, _ in enumerate(script if isinstance(script, list) else [script]):
            act_scene = (act_scene_map or {}).get(act_index) or scene
            if act_scene.id not in ground_grids:
                ground_grids[act_scene.id] = load_scene_grid(act_scene.id, resource_dir, position_integration.settings())
        # 多场景：按 scene.id 缓存各场景的 scene_info，避免逐幕重复读盘
        _scene_info_cache = {}

        stage_output_dir = output_dir / "CinematographyStages"
        stage_output_dir.mkdir(parents=True, exist_ok=True)

        client = LLMJsonClient()

        enriched_script = []
        stage1_all = []
        stage2_all = []
        stage3_all = []
        last_position_plan = None
        last_position_detail = None
        all_position_plans = []
        all_position_details = []
        # Per-scene data kept for the Stage-3 retry loop
        _scene_retry_data = []

        for _act_idx, scene_obj in enumerate(script if isinstance(script, list) else [script]):
            if not isinstance(scene_obj, dict):
                enriched_script.append(scene_obj)
                continue

            # ── Stage 1: ShotPlanningStage ────────────���────────────────
            try:
                stage1 = ShotPlanningStage(
                    script_json=scene_obj,
                    llm_client=client,
                    output_path=stage_output_dir / f"stage1_script_{timestamp}.json",
                    stage_output_dir=stage_output_dir,
                    progress_callback=progress_callback,
                )
                result1 = stage1.run()
                enriched_scene = result1.get("script_with_shot_description") or scene_obj
                if isinstance(enriched_scene, list) and enriched_scene:
                    enriched_scene = enriched_scene[0]
                stage1_all.append(result1)
                logger.info("[Cinematography] Stage 1 done: %s",
                            scene_obj.get("scene information", {}).get("where", "?"))
            except Exception as e:
                logger.warning("[Cinematography] Stage 1 failed, skipping: %s", e)
                enriched_scene = scene_obj

            protect_empty_shots(enriched_scene, ensure_camera=True)
            _normalise_shot_contract(enriched_scene)

            # ── 冲突修复1: save "scene" beats before Stage 3 overwrites them ──
            scene_shot_backup = _backup_scene_shots(enriched_scene)

            # ── 冲突修复3: build per-scene scene_info with correct `where` ──
            # CameraPlanningStage._build_region_map validates scene_info.where == script.where
            # The script's where comes from DirectorAgent (AI-generated text), which may differ
            # from scene.name in the resource. Override scene_info.where with the script's value.
            script_where = enriched_scene.get("scene information", {}).get("where", "")

            # 多场景：按本幕序号取对应场景的锚点 scene_info（带缓存），缺省回退 base_scene_info
            per_act_base = base_scene_info
            per_act_scene = act_scene_map.get(_act_idx) if act_scene_map else None
            if per_act_scene is not None:
                if per_act_scene.id not in _scene_info_cache:
                    _scene_info_cache[per_act_scene.id] = get_scene_info_json(per_act_scene, resource_dir)
                per_act_base = _scene_info_cache[per_act_scene.id]

            scene_info = copy.deepcopy(per_act_base)
            if script_where:
                scene_info["where"] = script_where

            # ── Stage 2: CinematographyPositionStage ──────────────────
            position_plan_json = None
            position_detail_json = None
            stage2_result = None
            try:
                stage2 = CinematographyPositionStage(
                    script_json=enriched_scene,
                    scene_info_json=scene_info,
                    layout_lib_json=layout_lib,
                    llm_client=client,
                    stage_output_dir=stage_output_dir,
                    progress_callback=progress_callback,
                    scene_grid=ground_grids[(per_act_scene or scene).id],
                )
                stage2_result = stage2.run()
                position_plan_json = stage2_result.get("position_plan")
                position_detail_json = stage2_result.get("position_detail")
                # Stage2 成功时立即更新 last_position_*；Stage3 失败时用 Stage2 的正确结果
                last_position_plan = position_plan_json
                last_position_detail = position_detail_json
                stage2_all.append(stage2_result)
                logger.info("[Cinematography] Stage 2 done: %s",
                            scene_obj.get("scene information", {}).get("where", "?"))
            except Exception as e:
                raise ValueError(f'站位规划失败，禁止发布不完整结果: {e}') from e

            # ── Stage 3: CameraPlanningStage ────────────────────────
            try:
                stage3 = CameraPlanningStage(
                    script_json=enriched_scene,
                    scene_info_json=scene_info,
                    camera_lib_json=camera_lib,
                    position_plan_json=position_plan_json,
                    position_detail_json=position_detail_json,
                    llm_client=client,
                    output_dir=stage_output_dir,
                    stage_output_dir=stage_output_dir,
                    progress_callback=progress_callback,
                )
                result3 = stage3.run()
                final_scene = result3.get("script_with_camera_plan") or enriched_scene
                if isinstance(final_scene, list) and final_scene:
                    final_scene = final_scene[0]
                stage3_all.append(result3)
                logger.info("[Cinematography] Stage 3 done: %s",
                            scene_obj.get("scene information", {}).get("where", "?"))
            except Exception as e:
                logger.warning("[Cinematography] Stage 3 failed, using Stage 1 result: %s", e)
                final_scene = enriched_scene

            # ── 冲突修复1: restore shot:"scene" + camera fields for move nodes ──
            _restore_scene_shots(final_scene, scene_shot_backup)

            # ── 冲突修复2: normalise shot_blend to current framework format ──
            _normalise_shot_blend(final_scene)
            _normalise_shot_contract(final_scene)

            enriched_script.append(final_scene)
            all_position_plans.append(position_plan_json)
            all_position_details.append(position_detail_json)
            _scene_retry_data.append({
                "scene_obj": final_scene,
                "scene_info": scene_info,
                "position_plan": position_plan_json,
                "position_detail": position_detail_json,
            })

        # Save intermediate results
        inter_path = output_dir / f"cinematography_{timestamp}.json"
        with open(inter_path, "w", encoding="utf-8") as f:
            json.dump(
                {"stage1_results": stage1_all, "stage2_results": stage2_all, "stage3_results": stage3_all},
                f, ensure_ascii=False, indent=2,
            )

        # Build camera_script and validate; retry Stage 3 once if invalid
        camera_script = _build_camera_script(enriched_script, camera_lib)
        try:
            _validate_camera_script, _format_camera_script_errors = _get_camera_validators()
            validation = _validate_camera_script(camera_script)
            if not validation["valid"]:
                error_desc = _format_camera_script_errors(validation["errors"])
                logger.warning("[Cinematography] camera_script validation failed:\n%s", error_desc)

                failed_scene_indices = {err["scene_index"] for err in validation["errors"]}
                if -1 in failed_scene_indices:
                    failed_scene_indices = set(range(len(_scene_retry_data)))
                for retry_si in failed_scene_indices:
                    if retry_si >= len(_scene_retry_data):
                        continue
                    data = _scene_retry_data[retry_si]
                    logger.info("[Cinematography] Retrying Stage 3 for scene %d", retry_si)
                    if progress_callback:
                        progress_callback(
                            "warning",
                            "camera_retry",
                            f"🔁 [摄影指导期][Stage3 retry] camera_script 校验失败，正在重跑场景 {retry_si + 1}",
                        )
                    try:
                        stage3_retry = CameraPlanningStage(
                            validation_feedback=error_desc,
                            script_json=data["scene_obj"],
                            scene_info_json=data["scene_info"],
                            camera_lib_json=camera_lib,
                            position_plan_json=data["position_plan"],
                            position_detail_json=data["position_detail"],
                            llm_client=client,
                            output_dir=stage_output_dir,
                            stage_output_dir=stage_output_dir,
                            progress_callback=progress_callback,
                        )
                        retry_result = stage3_retry.run()
                        new_scene = retry_result.get("script_with_camera_plan")
                        if new_scene:
                            if isinstance(new_scene, list) and new_scene:
                                new_scene = new_scene[0]
                            backup = _backup_scene_shots(data["scene_obj"])
                            _restore_scene_shots(new_scene, backup)
                            _normalise_shot_blend(new_scene)
                            _normalise_shot_contract(new_scene)
                            enriched_script[retry_si] = new_scene
                            logger.info("[Cinematography] Stage 3 retry done for scene %d", retry_si)
                    except Exception as retry_exc:
                        logger.warning("[Cinematography] Stage 3 retry failed for scene %d: %s", retry_si, retry_exc)

                # Rebuild camera_script with (possibly corrected) enriched_script
                camera_script = _build_camera_script(enriched_script, camera_lib)
                retry_validation = _validate_camera_script(camera_script)
                if retry_validation["valid"]:
                    logger.info("[Cinematography] camera_script validation passed after Stage 3 retry")
                else:
                    raise ValueError(_format_camera_script_errors(retry_validation['errors']))
            else:
                logger.info("[Cinematography] camera_script validation passed")
        except Exception as val_exc:
            raise ValueError(f'镜头校验失败: {val_exc}') from val_exc

        result = {
            "ok": True,
            "enriched_script": enriched_script,
            "filename": inter_path.name,
            "camera_script": camera_script,
            "position_plan": all_position_plans[0] if len(all_position_plans) == 1 else {"scenes": all_position_plans},
            "position_detail": all_position_details[0] if len(all_position_details) == 1 else {"scenes": all_position_details},
            "position_coordinates": [result["position_coordinates"] for result in stage2_all],
        }
        if write_outputs:
            for key in ('camera_script', 'position_plan', 'position_detail'):
                name = f'{key}_{timestamp}.json'
                with (output_dir / name).open('w', encoding='utf-8') as stream:
                    json.dump(result[key], stream, ensure_ascii=False, indent=2)
                result[f'{key}_filename'] = name
        return result

    except Exception as e:
        logger.exception("[Cinematography] pipeline exception")
        return {"ok": False, "error": str(e)}


# ─────────────────────────────��────────────────
# Conflict-fix helpers
# ────────────────────────────────────────────��─

def _backup_scene_shots(scene_obj):
    """
    Back up every movement or empty shot that must remain a scene shot.
    """
    backup = {}
    for idx, beat in enumerate(scene_obj.get("scene", [])):
        if not isinstance(beat, dict):
            continue
        empty_shot = is_empty_shot(beat)
        if "move" in beat or empty_shot:
            entry = {"shot": beat.get('shot') if beat.get('shot') == 'object' else 'scene', "empty_shot": empty_shot}
            if "camera" in beat:
                entry["camera"] = beat["camera"]
            if empty_shot:
                entry["duration"] = beat.get("duration") or "5s"
                entry["shot_description"] = beat.get("shot_description", "")
            backup[idx] = entry
    return backup


def _restore_scene_shots(scene_obj, backup):
    """Restore shot/camera fields saved by _backup_scene_shots."""
    if not backup:
        return
    for idx, beat in enumerate(scene_obj.get("scene", [])):
        if not isinstance(beat, dict):
            continue
        if idx in backup:
            beat["shot"] = backup[idx]["shot"]
            if "camera" in backup[idx]:
                beat["camera"] = backup[idx]["camera"]
            # Stage 3 assigns shot_type based on "character" context;
            # for "scene" beats use a wide shot if Stage 3 picked a close one.
            if beat.get("shot_type") in ("近景", "中近景"):
                beat["shot_type"] = "全景"
            if backup[idx].get("empty_shot"):
                beat["duration"] = backup[idx]["duration"]
                beat["shot_description"] = backup[idx]["shot_description"]
                protect_empty_shot(beat, ensure_camera=True)


def _normalise_shot_blend(scene_obj):
    """
    Map Stage 3 shot_blend values ("Cut", "Ease In Out", ...) back to the
    three values the current framework and Unity runtime recognise:
    "cut" / "blend" / "easein".
    """
    for beat in scene_obj.get("scene", []):
        if not isinstance(beat, dict):
            continue
        raw = beat.get("shot_blend", "")
        if raw in _SHOT_BLEND_MAP:
            beat["shot_blend"] = _SHOT_BLEND_MAP[raw]
        elif isinstance(raw, str) and raw.lower() in ("cut", "blend", "easein"):
            beat["shot_blend"] = raw.lower()
        # If value is already correct (lowercase), leave it; unknown values left as-is.


def _normalise_shot_contract(scene_obj):
    """Deterministically repair cross-field shot invariants before validation."""
    object_shot_types = {"物体中景", "物体特写", "插入镜头"}
    for beat in scene_obj.get("scene", []):
        if not isinstance(beat, dict):
            continue

        shot = beat.get("shot") or "character"
        if shot == "object":
            target = beat.get("target")
            target = target.strip() if isinstance(target, str) else ""
            if not target:
                speaker = beat.get("speaker")
                speaker = speaker.strip() if isinstance(speaker, str) else ""
                if speaker:
                    beat["shot"] = "character"
                    raw_type = str(beat.get("shot_type") or "").strip()
                    beat["shot_type"] = "中景" if not raw_type or raw_type in object_shot_types else raw_type
                    follow = beat.get("Follow")
                    beat["Follow"] = follow if type(follow) is int and follow in (0, 1) else 0
                    for field in ("camera", "target", "target_anchor"):
                        beat.pop(field, None)
                else:
                    beat["shot"] = "scene"
                    camera = beat.get("camera")
                    beat["camera"] = camera if type(camera) is int and camera >= 0 else 1
                    for field in ("target", "target_anchor", "shot_type", "Follow"):
                        beat.pop(field, None)
                continue

            beat["target"] = target
            beat["target_anchor"] = beat.get("target_anchor") or "center"
            raw_type = str(beat.get("shot_type") or "").strip()
            if raw_type not in object_shot_types:
                if "插入" in raw_type:
                    raw_type = "插入镜头"
                elif "特写" in raw_type or raw_type in {"近景", "中近景"}:
                    raw_type = "物体特写"
                else:
                    raw_type = "物体中景"
            beat["shot_type"] = raw_type
            beat.pop("camera", None)
            beat.pop("Follow", None)
        elif shot == "scene":
            camera = beat.get("camera")
            beat["camera"] = camera if type(camera) is int and camera >= 0 else 1
            for field in ("target", "target_anchor", "shot_type", "Follow"):
                beat.pop(field, None)
        else:
            beat["shot"] = "character"
            if not beat.get("shot_type") or beat.get("shot_type") in object_shot_types:
                beat["shot_type"] = "中景"
            follow = beat.get("Follow")
            beat["Follow"] = follow if type(follow) is int and follow in (0, 1) else 0
            for field in ("camera", "target", "target_anchor"):
                beat.pop(field, None)


# ──────────────────────────────────────────────
# scene_info_json builders
# ──────────────────────────────────────────────

def get_scene_info_json(scene, resource_dir):
    """
    Priority: hand-crafted JSON > auto-generated from Scene object.
    Hand-crafted files: resources/cinematography/scene_info/{scene.id}.json

    精确匹配失败时按归一化键模糊匹配文件名，兼容空格/下划线/大小写差异
    （如 scene.id "Space Station" ↔ 文件 "SpaceStation.json"）。
    """
    import re as _re
    resource_dir = Path(resource_dir)
    folder = resource_dir / "cinematography" / "scene_info"
    custom_path = folder / f"{scene.id}.json"
    if not custom_path.exists():
        wanted = _re.sub(r"[^a-z0-9]", "", (scene.id or "").lower())
        custom_path = None
        if wanted and folder.exists():
            for cand in folder.glob("*.json"):
                if _re.sub(r"[^a-z0-9]", "", cand.stem.lower()) == wanted:
                    custom_path = cand
                    break
    if custom_path and custom_path.exists():
        with open(custom_path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    return _build_scene_info_from_scene(scene)


def _build_camera_script(enriched_script, camera_lib):
    """
    Extract camera fields from the enriched script into a standalone camera_script structure.
    Each event maps 1-to-1 with a scene beat via event_index.
    Motion settings are derived from CameraLib DefaultMotionPreset for the chosen shot_type.
    """
    scenes = []
    script_list = enriched_script if isinstance(enriched_script, list) else [enriched_script]
    for scene_index, scene_obj in enumerate(script_list):
        if not isinstance(scene_obj, dict):
            continue
        events = []
        for event_index, beat in enumerate(scene_obj.get("scene", [])):
            if not isinstance(beat, dict):
                continue

            shot = beat.get("shot", "character")
            shot_type = beat.get("shot_type") or ("物体中景" if shot == "object" else None if shot == "scene" else "中景")
            cam_def = camera_lib.get(shot_type, {}) if shot_type else {}
            default_preset = cam_def.get("DefaultMotionPreset", "none")
            motion_enabled = default_preset != "none" and shot != 'scene'
            if not motion_enabled:
                default_preset = 'none'

            # Camera subject: speaker for dialogue beats, first mover for move beats
            target = beat.get('target', '') if shot == 'object' else beat.get("speaker") or "" if shot == "character" else ""
            if shot == "character" and not target:
                moves = beat.get("move") or []
                if moves and isinstance(moves, list):
                    target = moves[0].get("character", "")
            if shot == "character" and not target:
                active = {entry.get('character') for entry in beat.get('current position', [])}
                target = next((name for name in acting_characters(beat) if name in active), '')
            if shot == "character" and not target:
                for pos_entry in beat.get("current position", []):
                    if isinstance(pos_entry, dict) and pos_entry.get("character"):
                        target = pos_entry.get("character", "")
                        break

            # Find target's current position
            target_position = ""
            if shot == "character" and target:
                for pos_entry in beat.get("current position", []):
                    if isinstance(pos_entry, dict) and pos_entry.get("character") == target:
                        target_position = pos_entry.get("position", "")
                        break
            if shot == "character" and not target_position:
                for pos_entry in beat.get("current position", []):
                    if isinstance(pos_entry, dict) and pos_entry.get("position"):
                        target_position = pos_entry.get("position", "")
                        if not target:
                            target = pos_entry.get("character", "")
                        break

            event = {
                "event_index": event_index,
                "shot": shot,
                "shot_blend": beat.get("shot_blend", "cut"),
                "follow": beat.get("Follow", 0),
                "shot_description": beat.get("shot_description", ""),
                "motion_enabled": motion_enabled,
                "motion_preset": default_preset,
            }
            if shot == "character":
                event.update(target=target, target_position=target_position, shot_type=shot_type)
                if is_silent_beat(beat) and 'duration' in beat:
                    event['duration'] = beat['duration']
            elif shot == "object":
                event.update(target=target, target_anchor=beat.get("target_anchor") or "center", shot_type=shot_type)
                if 'duration' in beat:
                    event['duration'] = beat['duration']
            else:
                event["camera"] = beat.get("camera", 1)
                if 'duration' in beat:
                    event['duration'] = beat['duration']
            if motion_enabled:
                event["play_motion_on_activate"] = True
                event["motion_start_delay"] = 0.0
                event["motion_reset_on_replay"] = True

            events.append(event)

        scenes.append({"shot_index": scene_index, "events": events})

    return {"scenes": scenes}


def _build_scene_info_from_scene(scene):
    """
    Auto-generate scene_info_json from a Scene object (scenes_resource.json format).
    The `where` field is set to scene.name here; run_cinematography_pipeline overrides
    it per-scene with the script's actual `scene information.where` value before
    passing to CameraPlanningStage, avoiding the where-mismatch ValueError.
    """
    regions = []

    if scene.camera_groups:
        pos_desc = {p["id"]: p for p in scene.valid_positions}
        for group in scene.camera_groups:
            group_name = group.get("name", group.get("id", ""))
            anchors = [
                {
                    "name": pid,
                    "description": pos_desc.get(pid, {}).get("description", ""),
                    "is_sittable": pos_desc.get(pid, {}).get("is_sittable", False),
                }
                for pid in group.get("position_ids", [])
            ]
            regions.append({
                "name": group_name,
                "description": scene.description,
                "anchors": anchors,
                "spatial_relations": {},
            })
    else:
        anchors = [
            {
                "name": pos["id"],
                "description": pos.get("description", ""),
                "is_sittable": pos.get("is_sittable", False),
            }
            for pos in scene.valid_positions
        ]
        regions.append({
            "name": scene.name,
            "description": scene.description,
            "anchors": anchors,
            "spatial_relations": {},
        })

    return {
        "where": scene.name,
        "scene_id": scene.id,
        "description": scene.description,
        "regions": regions,
    }
