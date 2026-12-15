"""Generation-stage selection shared by durable and streaming requests."""
from __future__ import annotations

STAGES = {'full': '完整生成', 'script': '只生成剧本', 'positions': '只生成点位', 'camera': '只生成镜头', 'characters': '生成角色'}


def validate_request(params):
    if not isinstance(params, dict):
        raise ValueError('生成参数必须为对象。')
    stage = params.get('generation_stage', 'full')
    if not isinstance(stage, str) or stage not in STAGES:
        raise ValueError('请选择有效的生成阶段：完整生成、剧本、点位或镜头。')
    if stage == 'characters':
        from .character_generation import validate_request as validate_characters
        validate_characters(params)
        return stage
    source = params.get('source_session_id')
    if source and stage != 'camera':
        raise ValueError('复用点位仅用于镜头生成。')
    if source and (not isinstance(source, str) or not source.isdecimal() or len(source) > 80):
        raise ValueError('已有点位记录编号无效。')
    if stage in ('positions', 'camera'):
        text = params.get('creative_idea', '')
        if not isinstance(text, str) or not (text.strip() or source):
            raise ValueError('请导入或粘贴已有剧本；镜头生成也可以选择已有点位记录。')
        from . import position_integration
        if not position_integration.enabled():
            raise ValueError('独立点位和镜头生成需要启用新版站位服务。')
        if source:
            from . import registry
            record = registry.load_registry().get('sessions', {}).get(source)
            bundle = registry.support_path(registry.REGISTRY_PATH.parent, record, 'position_bundle')
            if not record or record.get('status') != 'success' or bundle is None:
                raise ValueError('所选记录没有已完成的新版点位，请选择其他记录。')
    if stage != 'script' and not source:
        from .position_integration import check_request
        check_request(params)
    return stage


async def run_generation_pipeline(bridge, loader, params, *, job_directory=None):
    stage = validate_request(params)
    if stage == 'characters':
        from .character_generation import run_character_pipeline
        await run_character_pipeline(bridge, loader, params, job_directory=job_directory)
    elif stage in ('positions', 'camera'):
        from .asset_stage_pipeline import run_asset_stage_pipeline
        await run_asset_stage_pipeline(bridge, loader, params)
    else:
        from .autogen_pipeline import run_autogen_pipeline
        await run_autogen_pipeline(bridge, loader, params)
