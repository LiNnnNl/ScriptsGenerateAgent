import copy

from ...resource_loader import ACTION_POSTURE_LABELS, POSTURE_TRANSITION_TARGETS
from ...action_fallback import ActionCatalog
from ...scene_segments import is_empty_shot
from ..context import build_event_context
from .rules import SYSTEM_PROMPT


class ActionSelectionStage:
    """Select final action IDs without exposing the full script to the model."""

    WINDOW_SIZE = 8
    def __init__(self, script, resource_loader, llm_client, progress_callback=None):
        self.script = copy.deepcopy(script)
        self.actions = list(resource_loader.actions if hasattr(resource_loader, "actions") else resource_loader)
        self.client = llm_client
        self.progress_callback = progress_callback
        self.catalog = ActionCatalog(self.actions)
        self.warnings = []

    def run(self):
        for act_index, scene_obj in enumerate(self.script):
            if not isinstance(scene_obj, dict):
                continue
            states = {
                item.get("character"): item.get("state", "standing")
                for item in scene_obj.get("initial position", [])
                if isinstance(item, dict) and item.get("character")
            }
            beats = scene_obj.get("scene", [])
            for beat in beats:
                if is_empty_shot(beat):
                    beat["actions"] = []
            selectable = [
                index for index, beat in enumerate(beats)
                if isinstance(beat, dict) and "move" not in beat and not is_empty_shot(beat)
            ]
            cursor = 0
            while cursor < len(beats):
                window = [index for index in selectable if cursor <= index < cursor + self.WINDOW_SIZE]
                if window:
                    self._run_window(act_index, scene_obj, window, states)
                for event_index in range(cursor, min(cursor + self.WINDOW_SIZE, len(beats))):
                    self._advance_states(beats[event_index], states)
                cursor += self.WINDOW_SIZE
        return {"script": self.script, "warnings": self.warnings}

    def _run_window(self, act_index, scene_obj, event_indices, states):
        who = list((scene_obj.get("scene information") or {}).get("who") or states)
        events = []
        for event_index in event_indices:
            beat = scene_obj["scene"][event_index]
            script_description, visual_description = build_event_context(scene_obj, event_index)
            current_actions = beat.get("actions", []) if isinstance(beat.get("actions"), list) else []
            locked = [
                self._public_action(action) for action in current_actions
                if isinstance(action, dict) and action.get("action") in POSTURE_TRANSITION_TARGETS
            ]
            events.append({
                "event_index": event_index,
                "current_actions": [self._public_action(action) for action in current_actions if isinstance(action, dict)],
                "locked_action_characters": [action.get("character") for action in locked if action.get("character")],
                "script_description": script_description,
                "visual_description": visual_description,
                "characters": who,
            })

        relevant_states = set(states.values())
        for event in events:
            original = scene_obj["scene"][event["event_index"]].get("actions", [])
            relevant_states.update(
                POSTURE_TRANSITION_TARGETS[action.get("action")]
                for action in original if isinstance(action, dict) and action.get("action") in POSTURE_TRANSITION_TARGETS
            )
        payload = {
            "task": "select_actions",
            "act_index": act_index,
            "initial_character_states": dict(states),
            "action_candidates": [
                {
                    "action": action.action_id,
                    "description": action.description,
                    "compatible_states": list(action.compatible_states),
                }
                for action in self.actions
                if action.action_id not in POSTURE_TRANSITION_TARGETS
                and relevant_states.intersection(action.compatible_states)
            ],
            "events": events,
        }
        raw = self.client.complete_json(SYSTEM_PROMPT, payload)
        result_map = self._result_map(raw, event_indices)
        simulated_states = dict(states)
        for event_index in event_indices:
            beat = scene_obj["scene"][event_index]
            original = beat.get("actions", []) if isinstance(beat.get("actions"), list) else []
            original_by_character = {action.get("character"): action for action in original}
            locked = [copy.deepcopy(action) for action in original if action.get("action") in POSTURE_TRANSITION_TARGETS]
            locked_characters = {action.get("character") for action in locked}
            interaction_by_character = {
                action.get("character"): action
                for action in original if action.get("then-interact") is not None
            }
            selected = []
            seen = set()
            for item in result_map[event_index].get("actions", []):
                if not isinstance(item, dict):
                    raise ValueError("ActionSelectionAgent actions must be objects")
                character = item.get("character")
                if character not in who or character in seen or character in locked_characters:
                    raise ValueError(f"ActionSelectionAgent returned invalid or duplicate character: {character}")
                seen.add(character)
                action_id = item.get("action")
                state = simulated_states.get(character, "standing")
                action = self._compatible_action(action_id, state)
                motion_detail = str(item.get("motion_detail") or "").strip()
                if action is None:
                    interaction = interaction_by_character.get(character)
                    previous = interaction or original_by_character.get(character, {})
                    motion_detail = str(previous.get("motion_detail") or "").strip()
                    action = self._compatible_action(previous.get("action"), state) or self.catalog.replacement(
                        action_id, state, motion_detail or str(beat.get('shot_description') or ''))
                    if action is None and interaction is not None and self.actions:
                        raise ValueError(f"第 {act_index + 1} 幕第 {event_index + 1} 个镜头的角色 {character} 缺少兼容动作，无法保留该动作关联的交互。")
                    self._warn_fallback(act_index, event_index, character, state, action_id, action)
                    if action is None and interaction is None and not motion_detail:
                        continue
                entry = {
                    "character": character,
                    "state": state,
                    "action": action.action_id if action else "",
                    "motion_detail": motion_detail,
                }
                if character in interaction_by_character:
                    entry["then-interact"] = copy.deepcopy(interaction_by_character[character]["then-interact"])
                selected.append(entry)
            missing_interactions = set(interaction_by_character) - seen - locked_characters
            if missing_interactions:
                raise ValueError(
                    "ActionSelectionAgent must select an action for interaction characters: "
                    + ", ".join(sorted(missing_interactions))
                )
            for entry in locked:
                character = entry.get("character")
                entry["state"] = simulated_states.get(character, entry.get("state", "standing"))
                selected.append(entry)
                target = POSTURE_TRANSITION_TARGETS.get(entry.get("action"))
                if character and target:
                    simulated_states[character] = target
            beat["actions"] = selected
        self._emit("success", "action_selection", f"已完成第 {act_index + 1} 幕 {len(event_indices)} 个镜头的动作选择")

    def _compatible_action(self, action_id, state):
        if isinstance(action_id, str) and action_id not in POSTURE_TRANSITION_TARGETS:
            return self.catalog.compatible(action_id, state)
        return None

    def _warn_fallback(self, act_index, event_index, character, state, action_id, action):
        location = f"第 {act_index + 1} 幕第 {event_index + 1} 个镜头"
        posture = ACTION_POSTURE_LABELS.get(state, state)
        requested = f"「{action_id[:120]}」" if isinstance(action_id, str) and action_id else "无效动作编号"
        outcome = f"已改用「{action.action_id}」" if action else "已保留剧本描述并跳过该角色的动画"
        message = f"{location}，{character} 的{posture}无法使用{requested}，{outcome}。"
        self.warnings.append({
            "path": f"$[{act_index}].scene[{event_index}].actions",
            "code": "ACTION_FALLBACK",
            "message": message,
        })
        self._emit("warning", "action_fallback", message)

    @staticmethod
    def _public_action(action):
        return {
            key: action.get(key)
            for key in ("character", "action", "motion_detail", "then-interact")
            if key in action
        }

    @staticmethod
    def _result_map(raw, event_indices):
        results = raw.get("results") if isinstance(raw, dict) else None
        if not isinstance(results, list):
            raise ValueError("ActionSelectionAgent must return results[]")
        mapped = {}
        for item in results:
            if not isinstance(item, dict):
                raise ValueError("ActionSelectionAgent results must be objects")
            event_index = item.get("event_index")
            if event_index in mapped or event_index not in event_indices or not isinstance(item.get("actions"), list):
                raise ValueError("ActionSelectionAgent returned invalid event coverage")
            mapped[event_index] = item
        if set(mapped) != set(event_indices):
            raise ValueError("ActionSelectionAgent must return every requested event exactly once")
        return mapped

    @staticmethod
    def _advance_states(beat, states):
        for action in beat.get("actions", []) if isinstance(beat, dict) and isinstance(beat.get("actions"), list) else []:
            if not isinstance(action, dict):
                continue
            target = POSTURE_TRANSITION_TARGETS.get(action.get("action"))
            if action.get("character") and target:
                states[action["character"]] = target

    def _emit(self, level, phase, message):
        if self.progress_callback:
            self.progress_callback(level, phase, message)
