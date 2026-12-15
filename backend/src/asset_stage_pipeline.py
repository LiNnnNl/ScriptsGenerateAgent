"""Independent blocking/camera jobs using the same native delivery contracts."""
from __future__ import annotations

import asyncio
import copy
import json
import os
from pathlib import Path, PurePosixPath
import time
import zipfile

from . import position_integration as position, registry
from .generation_stages import STAGES

OUTPUTS = Path(__file__).resolve().parents[1] / 'outputs'


def _log(bridge, message, phase='progress'):
    bridge.put_event({'type': 'log', 'level': 'info', 'stage': 'asset_stage', 'phase': phase, 'message': message})


def load_position_session(session_id, destination):
    """Read an approved history bundle into a new job, keeping old bytes intact."""
    session = registry.load_registry().get('sessions', {}).get(session_id)
    bundle = registry.support_path(OUTPUTS, session, 'position_bundle')
    if not session or session.get('status') != 'success' or bundle is None or not bundle.is_file():
        raise ValueError('这条记录没有可复用的新版点位交付包。')
    bundle = bundle.resolve()
    bundle.relative_to(OUTPUTS.resolve())
    with zipfile.ZipFile(bundle) as archive:
        members = archive.infolist()
        if len(members) > 4096 or sum(item.file_size for item in members) > 192 * 1024 * 1024:
            raise ValueError('点位交付包过大，无法复用。')
        names = set()
        for item in members:
            path = PurePosixPath(item.filename)
            if path.is_absolute() or '..' in path.parts or '\\' in item.filename or item.filename in names or ((item.external_attr >> 16) & 0o170000) == 0o120000:
                raise ValueError('点位交付包包含无效路径。')
            names.add(item.filename)
        archive.extractall(destination)
    roots = sorted(path.parent for path in Path(destination).glob('act_*/final_result.json'))
    if not roots or len(roots) > 10 or [root.name for root in roots] != [f'act_{i + 1:03d}' for i in range(len(roots))]:
        raise ValueError('点位交付包的幕编号不完整。')
    natives = []
    for root in roots:
        final, documents = position.verify_delivery(root)
        # This source is the unchanged approved script, never a rewritten copy.
        natives.append({'root': str(root), 'final': final, 'documents': documents,
                        'source': copy.deepcopy(documents['script.json'])})
    return natives, session


def check_reused_script(text, natives):
    if not text.strip():
        return
    from .autogen_pipeline import _try_parse_json_scenes
    supplied = _try_parse_json_scenes(text)
    frozen = [native['documents']['script.json'][0] for native in natives]
    if supplied != frozen:
        raise ValueError('输入剧本与所选点位绑定的剧本不同。请使用原剧本 JSON，或取消复用点位后重新规划。')


async def prepare_input(bridge, loader, params):
    from .autogen_pipeline import _build_direct_draft, _try_parse_json_scenes, _normalize_direct_scene, _complete_script_descriptions
    from .autogen_agents import create_director_agent
    from .script_contract import normalize_script
    text = params['creative_idea'].strip()
    pool = params.get('scene_pool') or [params.get('scene_id')]
    scenes = [loader.get_scene_by_id(scene_id) for scene_id in pool]
    if not scenes or any(scene is None for scene in scenes):
        raise ValueError('请选择已有场景。')
    parsed = _try_parse_json_scenes(text)
    if parsed is None and text.startswith(('[', '{')):
        raise ValueError('剧本 JSON 无法解析，请检查格式或导入剧本场景数组。')
    if parsed is not None:
        drafts = copy.deepcopy(parsed)
    else:
        _log(bridge, '正在结构化已有剧本，保留原对白。', 'import')
        characters = loader.build_custom_characters(params.get('custom_characters') or [])
        count = max(1, min(10, int(params.get('act_count') or 1)))
        factory = lambda: create_director_agent(characters, scenes[0], loader, 0, 1, direct_mode=True)
        drafts = await _build_direct_draft(text, characters, scenes[0], bridge, factory(),
                                         act_count=count, director_factory=factory)
    if not 1 <= len(drafts) <= 10:
        raise ValueError('导入剧本需要包含 1–10 幕。')
    contexts = position.authored_contexts(text, len(drafts))
    by_id = {scene.id: scene for scene in scenes}
    by_name = {scene.name: scene for scene in scenes}
    assignments = params.get('act_scenes') or []
    prepared = []
    for index, draft in enumerate(drafts):
        if not isinstance(draft, dict) or not isinstance(draft.get('scene'), list) or not draft['scene'] or not all(isinstance(event, dict) for event in draft['scene']):
            raise ValueError(f'第 {index + 1} 幕没有有效的剧本事件。')
        original_where = draft.get('scene information', {}).get('where')
        assigned = assignments[index] if index < len(assignments) else None
        scene = by_id.get(assigned) or by_id.get(original_where) or by_name.get(original_where) or scenes[0]
        position.scene_directory(scene.id)
        native = any('blocking_state_id' in event for event in draft['scene'])
        if not native:
            draft = _normalize_direct_scene(draft, [], scene.name, '导入已有剧本')
            draft, _ = normalize_script([draft], loader)
            draft = _complete_script_descriptions(draft)[0]
        draft.setdefault('scene information', {})['where'] = scene.id
        if not draft['scene information'].get('who'):
            raise ValueError(f'第 {index + 1} 幕未提供人物，请补齐剧本中的 scene information.who。')
        prepared.append((draft, scene.id, contexts.get(index, '') if parsed is None else '', native))
    return prepared


def _native_source(draft, script_id):
    """Replan a native script as new narration; never reuse its old state IDs."""
    source = copy.deepcopy(draft)
    source['script_id'] = script_id
    for index, event in enumerate(source['scene']):
        for key in ('blocking_state_id', 'blocking_transitions'):
            event.pop(key, None)
        event['event_id'] = f'{script_id}_E{index + 1:04d}'
        event['event_index'] = index
    return [source]


async def run_asset_stage_pipeline(bridge, loader, params):
    stage = params['generation_stage']
    timestamp = time.time_ns()
    pending = OUTPUTS / '.pending' / str(timestamp)
    pending.mkdir(parents=True, exist_ok=False)
    _log(bridge, f'{STAGES[stage]}：使用已有剧本。', 'start')
    def progress(level, phase, message):
        bridge.put_event({'type': 'log', 'level': level, 'stage': stage, 'phase': phase, 'message': message})
    natives = []
    if params.get('source_session_id'):
        natives, original_session = load_position_session(params['source_session_id'], pending / 'reused')
        check_reused_script(params.get('creative_idea') or '', natives)
        title = original_session.get('label') or '镜头生成'
        _log(bridge, '已读取并校验已有点位，直接规划镜头。', 'reuse_positions')
    else:
        prepared = await prepare_input(bridge, loader, params)
        title = '点位生成' if stage == 'positions' else '镜头生成'
        if stage == 'camera':
            _log(bridge, '未选择已有点位，先补齐镜头引用所需的人物点位；下次可选择本次记录直接重算镜头。', 'camera_dependencies')
        for index, (draft, scene_id, context, was_native) in enumerate(prepared):
            script_id = f'S{timestamp}_A{index + 1:03d}'
            source = _native_source(draft, script_id) if was_native else position.narrative_input(draft, script_id, context)
            _log(bridge, f'第 {index + 1}/{len(prepared)} 幕：规划站位、坐标与注视。', 'position_start')
            job_id = f'stage-{timestamp}-act-{index + 1}'
            if was_native:
                native = await asyncio.to_thread(position.run_position, source, scene_id, job_id, progress)
            else:
                native = await asyncio.to_thread(position.run_position_for_draft, source, draft, scene_id, job_id, progress, context)
            if not was_native:
                native['editorial'] = copy.deepcopy(draft)
                position.validate_motion_continuity(native, draft)
            natives.append(native)
    camera = None
    if stage == 'camera':
        from .cinematography import _build_camera_script
        from .cinematography.client import LLMJsonClient
        from .schema import validate_camera_script
        camera_lib = position.read(loader.resource_dir / 'cinematography/CameraLib.json')
        client = LLMJsonClient()
        views = []
        for index, native in enumerate(natives):
            stages = pending / 'CinematographyStages' / f'act_{index + 1:03d}'
            stages.mkdir(parents=True)
            _log(bridge, f'第 {index + 1}/{len(natives)} 幕：生成镜头参数。', 'camera_start')
            view = await asyncio.to_thread(position.plan_camera_scene, native, camera_lib, client, stages,
                                           progress, native.get('editorial'))
            views.append(view)
        camera = _build_camera_script(views, camera_lib)
        report = validate_camera_script(camera)
        if not report['valid']:
            raise ValueError('镜头 JSON 格式校验失败：' + json.dumps(report['errors'], ensure_ascii=False))
        errors = position.validate_camera_targets(camera, natives)
        if errors:
            raise ValueError('镜头与点位引用不一致：' + json.dumps(errors, ensure_ascii=False))
    files = {'script': f'script_{timestamp}.json', 'position_plan': f'blocking_plan_{timestamp}.json',
             'position_detail': f'spatial_solution_{timestamp}.json', 'validation': f'validation_{timestamp}.json'}
    script = [native['documents']['script.json'][0] for native in natives]
    position.save(pending / files['script'], script)
    for key, document in (('position_plan', 'blocking_plan.json'), ('position_detail', 'spatial_solution.json')):
        values = [native['documents'][document] for native in natives]
        position.save(pending / files[key], values[0] if len(values) == 1 else {'schema_version': 'position-scenes.1', 'scenes': values})
    if camera is not None:
        files['camera_script'] = f'camera_script_{timestamp}.json'
        position.save(pending / files['camera_script'], camera)
    native_files = position.publish_artifacts(pending, timestamp, natives, camera)
    position_mode = position.mode_for_scenes(natives)
    files.update(native_files)
    warnings = [warning for native in natives for warning in position.audit_authored_distances(native)]
    warnings.extend({'code': issue['code'], 'message': issue['message']} for native in natives for issue in native['final'].get('open_issues', []))
    position.save(pending / files['validation'], {'valid': True, 'errors': [], 'warnings': warnings,
                  'generation_stage': stage, 'position_mode': position_mode,
                  'can_execute': all(native['final']['capabilities'].get('can_execute', False) for native in natives)})
    # Publish only after the same native hashes and references have passed.
    for filename in files.values():
        os.replace(pending / filename, OUTPUTS / filename)
    session_id = str(params.get('_history_session_id') or timestamp)
    scene_ids = [act['scene information']['where'] for act in script]
    registry.register_session(session_id, files, scene_id=','.join(dict.fromkeys(scene_ids)),
                              act_count=len(script), label=title, form_data=registry.snapshot_form_data(params))
    bridge.put_event({'type': 'success', 'generation_stage': stage, 'title': title,
        'session_id': session_id, 'filename': files['script'], 'camera_script_filename': files.get('camera_script'),
        'position_plan_filename': files['position_plan'], 'position_detail_filename': files['position_detail'],
        'validation_filename': files['validation'], 'position_mode': position_mode,
        'position_files': native_files, 'warnings': warnings})
