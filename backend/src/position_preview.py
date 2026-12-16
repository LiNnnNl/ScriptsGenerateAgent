"""Place editorial slots on real Unity ground samples for an unapproved preview."""

import copy
import math
import re

from .resource_loader import POSTURE_TRANSITION_TARGETS
from .cinematography.positioning.facing import assign_body_facing, movement_starts


GROUND_GAP_METERS = 0.6
POSE_NAMES = {'sit': '坐姿', 'kneel': '跪姿'}
REQUESTED_POSES = {'sitting': 'sit', 'kneeling': 'kneel'}


def required_poses(draft, authored_context=''):
    poses = {row.get('state') for row in draft['initial position']}
    descriptions = [authored_context]
    for beat in draft['scene']:
        descriptions.append(str(beat.get('shot_description') or ''))
        for action in beat.get('actions', []):
            poses.add(action.get('state'))
            poses.add(POSTURE_TRANSITION_TARGETS.get(action.get('action')))
    required = {REQUESTED_POSES[state] for state in poses if state in REQUESTED_POSES}
    narrative = '\n'.join(descriptions)
    if re.search(r'坐(?:在|到|于|上)[^。\n，]{0,28}(?:椅|凳|坐垫|座位|长椅)|坐姿|落座', narrative):
        required.add('sit')
    if re.search(r'跪下|跪地|跪坐|跪姿|跪倒', narrative):
        required.add('kneel')
    return required


def missing_pose_support(grid, required):
    supported = set()
    sittable = {row['id'] for row in grid.get('objects', []) if row.get('id') and row.get('is_sittable') is True}
    for point in grid.get('pose_points', []):
        supported.update(pose for pose in point.get('supported_poses', [])
                         if pose != 'sit' or point.get('object_id') in sittable)
    if 'pose_points' not in grid:
        cells = grid.get('cells', [])
        if sittable and any(cell.get('valid_sit') is True for cell in cells):
            supported.add('sit')
        if any(cell.get('valid_kneel') is True for cell in cells):
            supported.add('kneel')
    return required - supported


def _ground_samples(grid):
    regions = {row['id']: [] for row in grid['regions']}
    bounds = grid.get('scene_bounds') or {}
    occupied_ids = set()
    for row in grid['cells']:
        cid, region = row.get('cell_id'), row.get('region_id')
        if cid in occupied_ids:
            raise ValueError(f'Unity 场景网格包含重复的地面点位 {cid}。')
        if (not cid or region not in regions or row.get('static_occupied')
                or not all(row.get(key) is True for key in ('navigation_verified', 'valid_stand', 'available', 'walkable'))):
            continue
        nav = row.get('nav_position')
        if not isinstance(nav, dict):
            continue
        point = [nav.get(axis) for axis in 'xyz']
        if not all(type(value) in (int, float) and math.isfinite(value) for value in point):
            continue
        if bounds and any(abs(nav[axis] - bounds['center'][axis]) > bounds['size'][axis] / 2 for axis in 'xz'):
            continue
        occupied_ids.add(cid)
        regions[region].append((cid, point))
    return regions


def _horizontal_distance_squared(left, right):
    return (left[0] - right[0]) ** 2 + (left[2] - right[2]) ** 2


def _layout(grid, count, description):
    samples = _ground_samples(grid)
    regions = {row['id']: row['name'] for row in grid['regions']}
    for region in sorted(samples, key=lambda key: (regions[key] not in description, -len(samples[key]), key)):
        cells = samples[region]
        if len(cells) < count:
            continue
        center = [sum(point[axis] for _, point in cells) / len(cells) for axis in range(3)]
        chosen = []
        for cid, point in sorted(cells, key=lambda cell: (_horizontal_distance_squared(cell[1], center), cell[0])):
            if all(_horizontal_distance_squared(point, prev) >= GROUND_GAP_METERS ** 2 for _, prev in chosen):
                chosen.append((cid, point))
            if len(chosen) == count:
                return region, chosen
    raise ValueError(f'当前场景没有足够的可站立地面点，无法为 {count} 个点位生成走位预览。')


def build_ground_preview(source, draft, grid, unsupported):
    script = copy.deepcopy(source)
    act = script[0]
    scene_id, sid = act['scene information']['where'], act['script_id']
    if grid.get('scene_id') != scene_id or grid.get('coordinate_system') != 'Unity_XZ':
        raise ValueError('地面预览需要与本幕一致的 Unity 场景网格。')
    slots = dict.fromkeys((row['character'], row['position']) for row in draft['initial position'])
    for beat in draft['scene']:
        slots.update(dict.fromkeys((move['character'], move['destination']) for move in beat.get('move', [])))
    if not slots or len(act['scene']) != len(draft['scene']):
        raise ValueError('地面预览缺少与剧本对应的人物点位或事件。')
    region, cells = _layout(grid, len(slots), act['scene information'].get('what') or '')
    ids = {}
    placements = []
    for (character, slot), (cell, point) in zip(slots, cells):
        pid = f'PL{len(placements) + 1:04d}'
        ids[character, slot] = pid
        placements.append({'placement_id': pid, 'character': character, 'region_id': region, 'cell_id': cell,
                           'pose': 'stand', 'position': point})

    points = {row['placement_id']: row['position'] for row in placements}
    assign_body_facing(placements, starts=movement_starts(draft, points, ids))

    current = {row['character']: ids[row['character'], row['position']] for row in draft['initial position']}
    states = []

    def snapshot():
        state_id = f'BS{len(states) + 1:04d}'
        states.append({'blocking_state_id': state_id, 'actors': [
            {'character': name, 'presence': 'present', 'placement_id': pid, 'pose': 'stand'} for name, pid in current.items()
        ]})
        return state_id

    state = snapshot()
    for event, original in zip(act['scene'], draft['scene']):
        event['blocking_state_id'] = state
        event['blocking_transitions'] = []
        moves = original.get('move', [])
        if moves:
            current.update({move['character']: ids[move['character'], move['destination']] for move in moves})
            next_state = snapshot()
            event['blocking_transitions'].append({'from_state_id': state, 'to_state_id': next_state, 'start_when': 'after_actions'})
            state = next_state

    issue = '、'.join(POSE_NAMES[pose] for pose in sorted(unsupported))
    warning = {'code': 'GROUND_PLACEMENT_PREVIEW', 'message': f'{scene_id} 缺少可用的{issue}支撑。已安排可站立的地面点供预览，原剧本表演仍需资源适配。'}
    parent = {'script_id': sid, 'file_name': 'script.json'}
    plan_id = f'PREVIEW_BP_{sid}'
    plan = {'scene_id': scene_id, 'plan_id': plan_id, 'parent_script': parent, 'blocking_states': states, 'preview_only': True}
    spatial = {'schema_version': '4.0', 'solution_id': f'PREVIEW_SP_{sid}', 'scene_id': scene_id,
               'parent_script': parent, 'parent_blocking_plan': {'plan_id': plan_id, 'file_name': 'blocking_plan.json'},
               'geometry_validated': False, 'executable': False, 'placements': placements}
    return {'preview_only': True, 'documents': {'script.json': script, 'blocking_plan.json': plan, 'spatial_solution.json': spatial},
            'final': {'status': 'ground_preview', 'capabilities': {'can_validate_in_unity': False, 'can_execute': False},
                      'open_issues': [warning]}, 'source': source}
