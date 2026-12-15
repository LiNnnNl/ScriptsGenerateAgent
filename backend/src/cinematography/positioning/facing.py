"""Deterministic body facing in Unity world space (+Z=0 degrees, +X=90)."""

import math


def _xyz(value):
    values = [value.get(axis) for axis in 'xyz'] if isinstance(value, dict) else value
    if (not isinstance(values, (list, tuple)) or len(values) != 3
            or any(type(number) not in (int, float) or not math.isfinite(number) for number in values)):
        return None
    return list(values)


def _yaw(origin, target):
    target = _xyz(target)
    if target is None:
        return None
    dx, dz = target[0] - origin[0], target[2] - origin[2]
    if math.hypot(dx, dz) <= 1e-6:
        return None
    return round(math.degrees(math.atan2(dx, dz)) % 360, 6) % 360


def validate_body_facing(placement):
    pid = placement.get('placement_id', '')
    if placement.get('root_rotation_space') != 'body_facing_world':
        raise ValueError(f'点位 {pid} 缺少 root_rotation_space=body_facing_world。')
    rotation = placement.get('rotation')
    if not isinstance(rotation, list) or _xyz(rotation) is None:
        raise ValueError(f'点位 {pid} 的 rotation 必须为三个有限数值，不能为 null。')
    if not 0 <= rotation[1] < 360:
        raise ValueError(f'点位 {pid} 的身体朝向必须在 0–360 度范围内。')
    if placement.get('model_yaw_correction', 0) != 0:
        raise ValueError(f'点位 {pid} 的身体朝向不能追加模型旋转补偿。')


def movement_starts(draft, points, ids=None):
    def pid(name, slot):
        return ids.get((name, slot)) if ids is not None else slot

    current = {row['character']: pid(row['character'], row['position'])
               for row in draft.get('initial position', [])}
    initial = set(current.values())
    starts = {}
    for event in draft.get('scene', []):
        for move in event.get('move') or []:
            name = move['character']
            start = current.get(name)
            end = pid(name, move['destination'])
            if start in points and end in points and end not in initial:
                starts.setdefault(end, points[start])
            current[name] = end
    return starts


def assign_body_facing(placements, *, targets=None, starts=None):
    """Prefer planned targets, then arrival direction, previous facing, then +Z."""
    previous = {}
    for placement in placements:
        pid = placement['placement_id']
        position = _xyz(placement['position'])
        if position is None:
            raise ValueError(f'点位 {pid} 缺少有限的 XYZ，无法计算身体朝向。')
        yaw = _yaw(position, (targets or {}).get(pid))
        source = 'planned_target'
        if yaw is None:
            start = _xyz((starts or {}).get(pid))
            yaw = _yaw(start, position) if start is not None else None
            source = 'movement_direction'
        name = placement.get('character')
        if yaw is None:
            if name and name in previous:
                yaw, source = previous[name], 'previous_placement'
            else:
                yaw, source = 0.0, 'default_world_forward'
        placement.update(rotation=[0.0, yaw, 0.0], root_rotation_space='body_facing_world',
                         model_yaw_correction=0, rotation_source=source)
        validate_body_facing(placement)
        if name:
            previous[name] = yaw


def resolve_legacy_facing(coordinates, planning, scene_info, draft):
    positions = coordinates['positions']
    points = {pid: [row[axis] for axis in 'xyz'] for pid, row in positions.items()}
    targets, names = {}, {}

    def object_position(name, region):
        matches = [(row['name'], item['position']) for row in scene_info.get('regions', [])
                   for item in row.get('anchors', []) + row.get('scene_markers', [])
                   if item.get('name') == name and _xyz(item.get('position')) is not None]
        local = [point for candidate_region, point in matches if candidate_region == region]
        choices = local or [point for _, point in matches]
        return choices[0] if len(choices) == 1 else None

    for group in planning.get('groups', []):
        members = [row for row in group.get('positions', []) if row['position_id'] in points]
        if not members:
            continue
        center = [sum(points[row['position_id']][axis] for row in members) / len(members) for axis in range(3)]
        by_name = {row.get('character'): row['position_id'] for row in members}
        look = group.get('lookat') or {'mode': 'center'}
        for row in members:
            pid = row['position_id']
            names[pid] = row.get('character', '')
            if look.get('mode') == 'center':
                targets[pid] = center
            elif look.get('target_character') in by_name:
                target_id = by_name[look['target_character']]
                targets[pid] = center if target_id == pid else points[target_id]
            elif look.get('target_object'):
                targets[pid] = object_position(look['target_object'], group.get('region'))
    for row in planning.get('singles', []):
        pid = row['position_id']
        names[pid] = row.get('character', '')
        look = row.get('lookat')
        if look in points:
            targets[pid] = points[look]
        elif look and look != 'center':
            targets[pid] = object_position(look, row.get('region'))
    placements = [dict(placement_id=pid, character=names.get(pid, ''), position=point) for pid, point in points.items()]
    assign_body_facing(placements, targets=targets, starts=movement_starts(draft, points))
    for placement in placements:
        positions[placement['placement_id']].update({key: placement[key] for key in
            ('rotation', 'root_rotation_space', 'model_yaw_correction', 'rotation_source')})
