"""Shared scene-segment semantics used across the generation pipeline."""

from __future__ import annotations

import re
from typing import Any


DEFAULT_EMPTY_SHOT_DURATION = 5.0


def is_silent_beat(segment: Any) -> bool:
    return isinstance(segment, dict) and "move" not in segment and isinstance(segment.get("speaker"), str) and not segment["speaker"].strip()


def acting_characters(segment, cast=()):
    """Return characters explicitly acting on camera, apart from the position snapshot."""
    if segment.get('shot') == 'object':
        return []
    text = '\n'.join(str(segment.get(key) or '') for key in ('content', 'shot_description'))
    if re.search(r'(?:^|\n)\s*(?:【空镜】|空镜\s*[:：]|拍摄主体\s*[:：]\s*(?:空镜|无(?:人物)?)[。\s]|无人入镜)', text):
        return []
    actions = segment.get('actions') or []
    names = [row['character'] for row in actions if isinstance(row, dict) and row.get('character')
             and (row.get('state') or row.get('motion_detail'))]
    for name in cast or [row.get('character') for row in segment.get('current position') or [] if isinstance(row, dict)]:
        if not isinstance(name, str) or not name:
            continue
        pattern = rf'(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])' if name.isascii() else re.escape(name)
        if re.search(pattern, text):
            names.append(name)
    return list(dict.fromkeys(names))


def is_empty_shot(segment: Any, cast=()) -> bool:
    """Recognize environment shots without removing silent character performances."""
    return is_silent_beat(segment) and not acting_characters(segment, cast)


def protect_empty_shot(segment: dict, *, ensure_camera: bool = False) -> bool:
    """Normalize the invariant fields of an empty shot in place."""
    if not is_empty_shot(segment):
        return False

    segment["speaker"] = ""
    segment.setdefault("content", "无台词")
    segment["duration"] = segment.get("duration") or DEFAULT_EMPTY_SHOT_DURATION
    segment["shot"] = 'object' if segment.get('shot') == 'object' else 'scene'
    segment["actions"] = []
    # These fields belong only to character shots.
    if segment['shot'] != 'object':
        segment.pop("shot_type", None)
    segment.pop("Follow", None)
    if ensure_camera and segment["shot"] == "scene" and segment.get("camera") is None:
        segment["camera"] = 1
    return True


def protect_empty_shots(script: Any, *, ensure_camera: bool = False) -> Any:
    """Apply the empty-shot invariant to every beat in a script payload."""
    scenes = script if isinstance(script, list) else [script]
    for scene_obj in scenes:
        if not isinstance(scene_obj, dict):
            continue
        for segment in scene_obj.get("scene", []):
            if isinstance(segment, dict):
                protect_empty_shot(segment, ensure_camera=ensure_camera)
    return script
