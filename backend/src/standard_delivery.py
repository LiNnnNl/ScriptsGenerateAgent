"""Convert validated generation results to the four-file filming format."""

import copy
import json
import math
import re
import zipfile
from pathlib import Path, PurePosixPath

from .position_integration import event_state, position_state
from .scene_segments import DEFAULT_EMPTY_SHOT_DURATION
from .script_contract import MANDARIN
from .cinematography.positioning.facing import validate_body_facing


POSES = {'standing': 'stand', 'sitting': 'sit', 'kneeling': 'kneel', 'squatting': 'crouch', 'lying': 'lie'}
STANDARD_FILENAMES = ('script.json', 'spatial_solution.json', 'camera_script.json', 'actors_profile.json')
STANDARD_FILES = {PurePosixPath(name).stem: name for name in STANDARD_FILENAMES}
ARCHIVE_NAME = re.compile(r'standard_(preview|delivery)_(\d+)\.zip', re.ASCII)
ACTOR_FIELDS = ('name', 'age', 'gender', 'gameobject_name', 'appearance', 'acting_style', 'traits', 'background')
APPEARANCE_FIELDS = ('height', 'body_type', 'hair', 'face')
AUTHOR_FIELDS = re.compile(r'^\s*(拍摄主体|景别|人物动作|台词)\s*[:：]\s*([^\n]+)', re.MULTILINE)
AUTHOR_QUOTE = re.compile(r'(.+?)\s*[:：]\s*[“「"](.+)[”」"]\s*[。.．]?')
AUTHOR_LENGTH = re.compile(r'(\d+(?:\.\d+)?)\s*[-–—−~～至]\s*(\d+(?:\.\d+)?)\s*秒')


def _authored_shot(row, event, camera_sizes):
    """Use explicit camera instructions only when the row still matches the script."""
    fields = dict(AUTHOR_FIELDS.findall(row))
    if not fields.keys() >= {'拍摄主体', '景别', '人物动作', '台词'}:
        return {}
    quote = AUTHOR_QUOTE.fullmatch(fields['台词'].strip())
    if event['speaker']:
        if not quote or quote.groups() != (event['speaker'], event['content'].get(event['language_track'])):
            return {}
    elif fields['台词'].strip().rstrip('。.') not in {'无', '无台词'}:
        return {}

    composition, _, motion = re.sub(r'[。.]+$', '', fields['景别'].strip()).replace('，', ',').partition(',')
    duration = None
    times = AUTHOR_LENGTH.search(row.splitlines()[0])
    if times:
        start, end = map(float, times.groups())
        if end > start and math.isfinite(end):
            duration = round(end - start, 3)
    return {
        'targets': re.split(r'[、,，]\s*', fields['拍摄主体'].strip().rstrip('。．.')),
        'description': fields['人物动作'].strip(),
        'composition': composition.strip() if composition.strip() in camera_sizes else None,
        'motion': motion.strip(),
        'duration': duration,
    }


def _legacy_spatial(act, detail, coordinates, script_id):
    scene_id = act['scene information']['where']
    if any(document.get('where') != scene_id for document in (detail, coordinates)):
        raise ValueError('历史点位与剧本场景不一致。')
    if coordinates.get('placement_mode') != 'navmesh_ground':
        raise ValueError('点位尚未使用 NavMesh 地面采样，禁止将锚点高度导出为人物站位。')
    poses = {row['position']: POSES[row['state']] for row in act['initial position']}
    old_to_new, placements = {}, {}
    for row in detail['groups'] + detail['singles']:
        original = row['position_id']
        placement_id = f'PL{int(original.removeprefix("Position ")):04d}'
        point = coordinates['positions'][original]
        if not point.get('region_id') or not point.get('cell_id'):
            raise ValueError(f'点位 {original} 缺少真实的 NavMesh 区域或网格引用。')
        position = [point[axis] for axis in ('x', 'y', 'z')]
        if placement_id in placements or not all(type(n) in (int, float) and math.isfinite(n) for n in position):
            raise ValueError(f'历史点位 {original} 重复或坐标无效。')
        old_to_new[original] = placement_id
        placements[placement_id] = {
            'placement_id': placement_id, 'character': row['character'],
            'region_id': point['region_id'], 'cell_id': point['cell_id'], 'pose': poses.get(original),
            'layer_id': point.get('layer_id', ''), 'placement_mode': 'navmesh_ground',
            'position': position, 'rotation': copy.deepcopy(point.get('rotation')),
            'root_rotation_space': point.get('root_rotation_space'),
            'model_yaw_correction': point.get('model_yaw_correction', 0),
            'rotation_source': point.get('rotation_source', ''),
        }
        validate_body_facing(placements[placement_id])
    spatial = {
        'schema_version': '4.0', 'solution_id': f'SP_{script_id}',
        'parent_script': {'script_id': script_id, 'file_name': 'script.json'},
        'parent_blocking_plan': {'plan_id': None, 'file_name': None},
        'scene_id': scene_id, 'placement_mode': 'navmesh_ground',
        'geometry_validated': False, 'executable': False,
        'placements': list(placements.values()),
    }
    return spatial, old_to_new, placements


def _native_spatial(native):
    documents = native['documents']
    states, placements = position_state(native)
    source = documents['spatial_solution.json']
    # Unity needs the ground mode, layer, facing convention and validation binding too.
    spatial = copy.deepcopy(source)
    spatial['placements'] = copy.deepcopy(list(placements.values()))
    spatial['geometry_validated'] = source.get('geometry_validated') is True
    spatial['executable'] = (
        spatial['geometry_validated'] and source.get('executable') is True
        and native['final']['capabilities'].get('can_execute') is True
        and all(row.get('region_id') and row.get('cell_id') and row.get('pose') in {'stand', 'sit', 'kneel', 'lie'}
                for row in spatial['placements'])
    )
    return spatial, states, placements


def _native_moves(event, states):
    """Read successive placements from the approved timeline, including multi-leg routes."""
    def active(state_id):
        return {row['character']: row['placement_id'] for row in states[state_id]['actors'] if row['presence'] == 'present'}

    moves = {}
    for transition in event.get('blocking_transitions', []):
        starts = active(transition['from_state_id'])
        ends = active(transition['to_state_id'])
        for name, start in starts.items():
            end = ends.get(name)
            if end and start != end:
                moves.setdefault(name, []).append((start, end))
    return moves


def _event_performance(event, current, placements, subjects=None):
    emotions = event.get('emotion') or []
    emotion_by_actor = {row['character']: row for row in emotions} if isinstance(emotions, list) else {}
    actions = event.get('actions') or []
    result = []
    for action in actions:
        name = action['character']
        if name not in current or (subjects is not None and name not in subjects):
            continue
        row = {key: action.get(key, '') for key in ('character', 'state', 'action', 'motion_detail')}
        emotion = emotion_by_actor.get(name, {})
        row.update(emotion=emotion.get('emotion', ''), emotionStyle=emotion.get('emotionStyle', ''))
        if 'then-interact' in action:
            row['then-interact'] = action['then-interact']
        result.append(row)
    performed = {row['character'] for row in result}
    for name, emotion in emotion_by_actor.items():
        if name in performed or name not in current or (subjects is not None and name not in subjects):
            continue
        state = next((state for state, pose in POSES.items() if pose == placements[current[name]].get('pose')), '')
        if state:
            result.append(dict(character=name, state=state, action='', motion_detail='',
                               emotion=emotion.get('emotion', ''), emotionStyle=emotion.get('emotionStyle', '')))
    return result


def _referenced_position(placements, name, placement_id):
    if placement_id not in placements or placements[placement_id]['character'] != name:
        raise ValueError(f'人物 {name} 引用了无效点位 {placement_id}。')
    return placement_id


def _event_moves(event, routes, placements, event_index):
    originals = {move['character']: move for move in event.get('move') or []}
    moves = []
    for name, legs in routes.items():
        route = [dict(id=f'move_{event_index + 1:04d}_{len(moves) + 1:02d}_{index + 1:02d}',
                      starting=_referenced_position(placements, name, start),
                      destination=_referenced_position(placements, name, end))
                 for index, (start, end) in enumerate(legs)]
        move = dict(character=name, destination=route[-1]['destination'], route=route)
        if 'then-interact' in originals.get(name, {}):
            move['then-interact'] = originals[name]['then-interact']
        moves.append(move)
    return moves


def _positive_seconds(value):
    if isinstance(value, str):
        match = re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*(?:秒(?:钟)?|s)?\s*', value)
        value = float(match.group(1)) if match else None
    return value if type(value) in (float, int) and value > 0 and math.isfinite(value) else None


def _camera_event(source, event, current, authored, legacy_ids, event_duration):
    shot = source['shot']
    target = source.get('target', '')
    target_position = source.get('target_position', '')
    composition = source.get('shot_type')
    follow = source.get('follow', 0)
    preset = source.get('motion_preset') or 'none'
    delay = source.get('motion_start_delay') or 0.0
    motion = authored.get('motion')
    if authored.get('composition') and motion in {'固定镜头', '跟拍镜头', '固定', '跟拍'}:
        candidates = [name for name in authored['targets'] if name in current]
        if candidates:
            shot = 'character'
            target = event['speaker'] if event['speaker'] in candidates else candidates[0]
            target_position = current[target]
            composition = authored['composition']
            follow = int(motion.startswith('跟拍'))
            preset, delay = 'none', 0.0

    duration = authored.get('duration') or _positive_seconds(source.get('duration')) or _positive_seconds(event_duration)
    if duration is None:
        dialogue = event['content'].get(event['language_track'], '')
        duration = max(1.0, round(len(dialogue) / 5, 1)) if event['speaker'] else DEFAULT_EMPTY_SHOT_DURATION
    row = {
        'shot_index': 0, 'shot': shot,
        'camera': source.get('camera') if shot == 'scene' else None,
        'duration': duration, 'motion_reset_on_replay': source.get('motion_reset_on_replay', True),
    }
    if shot != 'scene':
        target_position = legacy_ids.get(target_position, target_position)
        if shot == 'character' and (target not in current or current[target] != target_position):
            raise ValueError(f'镜头目标 {target} 与事件人物点位 {target_position} 不一致。')
        blend = 'cut' if source.get('shot_blend', 'cut').lower() == 'cut' else 'blend'
        enabled = source.get('motion_enabled') is True and preset != 'none' and duration > delay
        row.update(target=target, target_position=target_position, target_anchor=source.get('target_anchor') or 'center',
                   shot_composition=composition, shot_blend=blend, motion_intent=motion or '', follow=follow, motion_enabled=enabled,
                   motion_preset=preset if enabled else 'none',
                   motion_sequence=[{'preset': preset, 'duration': round(duration - delay, 6), 'shot_blend': blend}] if enabled else [],
                   ignore_collision=False, motion_start_delay=delay if enabled else 0.0)
    plan = event['shot_description'] or (source.get('shot_description') or '').strip()
    if not plan:
        plan = f'{target}的{composition}' if target else f'场景机位 {row["camera"]}'
    return {'event_index': event['event_index'], 'shot_plan': plan, 'shot_sequence': [row]}


def build_standard_delivery(script, camera, actors, *, run_id, camera_sizes, native_scenes=None,
                            legacy_details=None, legacy_coordinates=None, authored_rows=None):
    """Return the ZIP entries, grouping multi-act projects by scene-specific spatial solution."""
    camera_scenes = camera['scenes']
    if not script or len(script) != len(camera_scenes):
        raise ValueError('剧本和镜头幕数不一致。')
    legacy_scenes = (legacy_details or {}).get('scenes', [legacy_details])
    if native_scenes is None:
        if not legacy_details or len(legacy_scenes) != len(script) or len(legacy_coordinates or []) != len(script):
            raise ValueError('缺少与剧本对应的逐幕站位及坐标。')
    elif len(native_scenes) != len(script):
        raise ValueError('原生点位与剧本幕数不一致。')
    profiles = {}
    for actor in actors:
        if actor['name'] in profiles:
            raise ValueError(f'演员档案中有重名角色 {actor["name"]}。')
        profile = {key: actor[key] for key in ACTOR_FIELDS}
        profile['appearance'] = {key: actor['appearance'][key] for key in APPEARANCE_FIELDS}
        profiles[actor['name']] = profile
    documents = {}
    for index, (act, camera_scene) in enumerate(zip(script, camera_scenes)):
        info = act['scene information']
        who = info['who']
        events, camera_events = [], []
        script_id = f'S{run_id}_A{index + 1:03d}'
        legacy_ids, native_events = {}, None
        if native_scenes is None:
            spatial, legacy_ids, placements = _legacy_spatial(act, legacy_scenes[index], legacy_coordinates[index], script_id)
        else:
            native = native_scenes[index]
            spatial, states, placements = _native_spatial(native)
            native_events = native['documents']['script.json'][0]['scene']
            script_id = spatial['parent_script']['script_id']
            if len(native_events) != len(act['scene']):
                raise ValueError('原生点位与剧本事件数量不一致。')
        for placement in spatial['placements']:
            validate_body_facing(placement)
        if spatial['scene_id'] != info['where'] or any(p['character'] not in who for p in placements.values()):
            raise ValueError('场景或人物与点位文件不一致。')
        if camera_scene['shot_index'] != index or len(camera_scene['events']) != len(act['scene']):
            raise ValueError('剧本与镜头事件不一致。')
        language = info.get('language_config') or MANDARIN
        tracks = {row['id'] for row in language['tracks']}
        rows = authored_rows[index] if authored_rows and len(authored_rows) == len(script) else []
        for event_index, (source, shot) in enumerate(zip(act['scene'], camera_scene['events'])):
            if source['event_index'] != event_index or shot['event_index'] != event_index:
                raise ValueError('剧本与镜头事件编号不一致。')
            if native_events is None:
                current = {row['character']: legacy_ids[row['position']] for row in source['current position']}
                routes = {mv['character']: [(current[mv['character']], legacy_ids[mv['destination']])]
                          for mv in source.get('move') or []}
            else:
                native_event = native_events[event_index]
                current = {row['character']: row['placement_id'] for row in event_state(native_event, states)['actors']
                           if row['presence'] == 'present'}
                routes = _native_moves(native_event, states)
            track = source.get('language_track') or language['default_track']
            speaker = source.get('speaker') or ''
            variants = dict(source.get('content_variants') or {})
            variants.setdefault(track, (source.get('content') or '') if speaker else '')
            if track not in tracks or variants.keys() - tracks or (speaker and speaker not in current):
                raise ValueError('对白轨道或说话人引用不一致。')
            event = {
                'event_index': event_index, 'speaker': speaker, 'language_track': track,
                'content': variants, 'move': _event_moves(source, routes, placements, event_index),
                'current position': [dict(character=name, position=_referenced_position(placements, name, pid))
                                     for name, pid in current.items()],
                'shot_description': (source.get('shot_description') or '').strip(),
            }
            authored = _authored_shot(rows[event_index], event, camera_sizes) if len(rows) == len(act['scene']) else {}
            if authored:
                event['shot_description'] = authored['description']
            elif not speaker:
                narrative = (source.get('content') or '').strip()
                if narrative and narrative not in {'无', '无台词'} and narrative not in event['shot_description']:
                    event['shot_description'] = f'{narrative}\n{event["shot_description"]}'.strip()
            subjects = authored.get('targets') if native_events is None else None
            event['performance'] = _event_performance(source, current, placements, subjects)
            if 'then-interact' in source:
                event['then-interact'] = source['then-interact']
            events.append(event)
            camera_events.append(_camera_event(shot, event, current, authored, legacy_ids, source.get('duration')))

        prefix = '' if len(script) == 1 else f'act_{index + 1:03d}/'
        documents[prefix + 'script.json'] = [{'script_id': script_id, 'scene information': {**info, 'language_config': language}, 'scene': events}]
        documents[prefix + 'spatial_solution.json'] = spatial
        documents[prefix + 'camera_script.json'] = {'scenes': [{'shot_index': 0, 'events': camera_events}]}
        documents[prefix + 'actors_profile.json'] = [profiles[name] for name in who]
    return documents


def json_text(document):
    return json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + '\n'


def write_standard_zip(path, documents):
    with zipfile.ZipFile(path, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for name, document in documents.items():
            archive.writestr(name, json_text(document).encode('utf-8'))


def standard_members(names):
    """Require the four files at the root or in each numbered act folder."""
    names = list(names)
    files = set(names)
    if files == set(STANDARD_FILENAMES) and len(names) == len(STANDARD_FILENAMES):
        return list(STANDARD_FILENAMES)
    act_count, remainder = divmod(len(names), len(STANDARD_FILENAMES))
    expected = [f'act_{act:03d}/{name}' for act in range(1, act_count + 1) for name in STANDARD_FILENAMES]
    if remainder or act_count < 2 or len(files) != len(names) or files != set(expected):
        raise ValueError('交付包必须包含每幕的四份标准 JSON。')
    return expected


def write_standard_delivery(pending, run_id, documents):
    """Write all deliverables before the caller atomically publishes the run folder."""
    members = standard_members(documents)
    for name in members:
        if name.endswith('spatial_solution.json'):
            for placement in documents[name]['placements']:
                validate_body_facing(placement)
    preview = any(not documents[name]['executable'] for name in members if name.endswith('spatial_solution.json'))
    archive = f"standard_{'preview' if preview else 'delivery'}_{run_id}.zip"
    for name in members:
        target = pending / 'files' / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(json_text(documents[name]).encode('utf-8'))
    write_standard_zip(pending / archive, {name: documents[name] for name in members})
    return {'run_id': str(run_id), 'archive': archive, 'members': members, 'preview': preview}


def delivery_directory(root, delivery):
    run_id = delivery['run_id']
    if not isinstance(run_id, str) or not re.fullmatch(r'[0-9]+', run_id):
        raise ValueError('交付记录编号无效。')
    return Path(root) / 'deliveries' / run_id
