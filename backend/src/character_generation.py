"""Bounded character generation with provider-aware JSON requests and audits."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import time

import httpx
from openai import OpenAI, APIConnectionError, APIStatusError

from .prompt_renderers.character_generation import build_character_generation_prompt, character_generation_system_prompt
from .position_integration import save

logger = logging.getLogger(__name__)
OUTPUTS = Path(__file__).resolve().parents[1] / 'outputs'
BATCH_SIZE = 2
MAX_ATTEMPTS = 3
FIELDS = ('name', 'gender', 'ip', 'manufacturer', 'background', 'Faction',
          'personality_traits', 'role_position', 'important_relationships', 'gameobject_name')


class CharacterOutputError(ValueError):
    """A completed model response may be safely retried for the current batch."""


def validate_request(params):
    if not isinstance(params, dict):
        raise ValueError('角色生成参数必须为对象。')
    count = params.get('character_count', 2)
    if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 10:
        raise ValueError('角色数量必须是 1–10 之间的整数。')
    if not isinstance(params.get('creative_idea', ''), str):
        raise ValueError('创作灵感必须为文本。')
    pool = params.get('scene_pool')
    if pool is not None and (not isinstance(pool, list) or any(not isinstance(item, str) for item in pool)):
        raise ValueError('场景池格式无效。')
    if params.get('scene_id') is not None and not isinstance(params['scene_id'], str):
        raise ValueError('场景编号格式无效。')
    partial = params.get('partial_characters', [])
    if not isinstance(partial, list) or len(partial) > count or any(not isinstance(item, dict) for item in partial):
        raise ValueError('已指定角色不能多于角色总数。')
    names = []
    for item in partial:
        if not isinstance(item.get('name', ''), str) or not isinstance(item.get('description', ''), str):
            raise ValueError('角色姓名和描述必须为文本。')
        name = item.get('name', '').strip()
        if not name or len(name) > 80 or name in names:
            raise ValueError('已指定角色姓名不能为空、重复或超过 80 个字符。')
        names.append(name)


def create_completion_with_fallback(client, primary_model, fallback_model, **kwargs):
    from .autogen_agents import is_quota_error
    models = list(dict.fromkeys(model for model in (primary_model, fallback_model) if model))
    for index, model in enumerate(models):
        options = dict(kwargs)
        base_url = str(getattr(client, 'base_url', os.getenv('BASE_URL', ''))).lower()
        if 'bigmodel.cn' in base_url and model.lower().startswith('glm-5.3'):
            options['extra_body'] = {**options.get('extra_body', {}), 'thinking': {'type': 'enabled'}, 'reasoning_effort': 'low'}
            options['max_tokens'] = max(options.get('max_tokens', 0), 16384)
        elif 'volces.com' in base_url:
            options['extra_body'] = {**options.get('extra_body', {}), 'thinking': {'type': 'disabled'}}
        try:
            return client.chat.completions.create(model=model, **options), model
        except Exception as exc:
            if index + 1 == len(models) or not is_quota_error(exc):
                raise
            # Exception text can contain URLs or request details; log the category only.
            logger.warning('Character model quota fallback: %s -> %s', model, models[index + 1])
    raise ValueError('未配置角色生成模型。')


def parse_characters(text, count, required_names, forbidden_names, valid_models, registered_models=None):
    cleaned = (text or '').strip()
    fenced = re.fullmatch(r'```(?:json)?\s*\n?(.*?)\n?```', cleaned, re.S | re.I)
    if fenced:
        cleaned = fenced.group(1).strip()
    try:
        value = json.loads(cleaned, parse_constant=lambda value: (_ for _ in ()).throw(ValueError('nonfinite JSON')))
    except (ValueError, TypeError) as exc:
        raise CharacterOutputError('角色 JSON 为空或不完整') from exc
    rows = value.get('characters') if isinstance(value, dict) else value
    if not isinstance(rows, list) or len(rows) != count or any(not isinstance(row, dict) for row in rows):
        raise CharacterOutputError('角色数量或 JSON 结构不正确')
    normalized, names = [], []
    for row in rows:
        record = {}
        for key in FIELDS:
            if key == 'important_relationships':
                continue
            item = row.get(key, '')
            if item is None:
                item = ''
            if not isinstance(item, str):
                raise CharacterOutputError('角色文字字段类型不正确')
            record[key] = item.strip()
        name = record['name']
        if not name or len(name) > 80 or name in names or name in forbidden_names:
            raise CharacterOutputError('角色姓名缺失、重复或与已完成角色冲突')
        if not record['background']:
            raise CharacterOutputError('角色背景缺失')
        names.append(name)
        relationships = row.get('important_relationships', [])
        if not isinstance(relationships, list) or any(not isinstance(item, dict) for item in relationships):
            raise CharacterOutputError('人物关系格式不正确')
        record['important_relationships'] = []
        for relationship in relationships:
            if any(not isinstance(relationship.get(key, ''), str) for key in ('object', 'relationship')):
                raise CharacterOutputError('人物关系字段类型不正确')
            record['important_relationships'].append({key: relationship.get(key, '').strip() for key in ('object', 'relationship')})
        # The catalog owns known characters' model identities; model output may only
        # choose freely for newly invented names.
        registered_model = (registered_models or {}).get(name)
        if registered_model:
            record['gameobject_name'] = registered_model
        if valid_models and record['gameobject_name'] not in valid_models:
            raise CharacterOutputError('角色模型映射不在可用资源中')
        if not valid_models:
            record['gameobject_name'] = ''
        normalized.append({key: record[key] for key in FIELDS})
    if not set(required_names) <= set(names):
        raise CharacterOutputError('模型遗漏或改写了指定角色姓名')
    by_name = {row['name']: row for row in normalized}
    return [by_name[name] for name in required_names] + [row for row in normalized if row['name'] not in required_names]


def generate_characters(loader, params, *, progress=None, checkpoint=None, client=None):
    validate_request(params)
    count = params.get('character_count', 2)
    pool = params.get('scene_pool') or [params.get('scene_id')]
    scenes = [loader.get_scene_by_id(scene_id) for scene_id in pool]
    if not scenes or any(scene is None for scene in scenes):
        raise ValueError('请选择有效场景后生成角色。')
    scene_desc = '\n'.join(scene.name + '：' + scene.description for scene in scenes)
    models = json.loads((loader.resource_dir/'characters_resource.json').read_text(encoding='utf-8-sig'))
    available = [item for item in models if item.get('gameobject_name')]
    valid_models = {item['gameobject_name'] for item in available}
    registered_models = {item['name'].strip(): item['gameobject_name'] for item in available
                         if isinstance(item.get('name'), str) and item['name'].strip()}
    model_instruction = ('可用角色模型（gameobject_name 必须从中选取）：\n' + '\n'.join(
        f"- {item['gameobject_name']} | {item.get('name', '')} | {item.get('gender', '')} | {', '.join(item.get('traits') or [])}"
        for item in available)) if available else '模型资源库为空，gameobject_name 只填空字符串。'
    specified = params.get('partial_characters', [])
    fixed_names = [item['name'].strip() for item in specified]
    completed, used_model = [], os.getenv('MODEL', 'doubao-seed-2-0-lite-260215')
    fallback = os.getenv('FALLBACK_MODEL', used_model)
    owned_client = client is None
    if owned_client:
        client = OpenAI(api_key=os.getenv('API_KEY'), base_url=os.getenv('BASE_URL', 'https://ark.cn-beijing.volces.com/api/v3'), timeout=180,
                        max_retries=0, http_client=httpx.Client(trust_env=False))
    def report(message):
        if progress:
            progress(message)
    try:
        for start in range(0, count, BATCH_SIZE):
            batch_number, batch_count = start // BATCH_SIZE + 1, (count + BATCH_SIZE - 1) // BATCH_SIZE
            needed = min(BATCH_SIZE, count-start)
            fixed = specified[start:start + needed]
            required = [item['name'].strip() for item in fixed]
            forbidden = {item['name'] for item in completed} | (set(fixed_names)-set(required))
            instructions = '本批只生成以下指定角色并保持姓名：' + json.dumps(fixed, ensure_ascii=False) if fixed else ''
            instructions += f'\n本批共 {needed} 人，剩余名额自由创作。禁止使用这些已完成或其他批次的姓名：{json.dumps(sorted(forbidden), ensure_ascii=False)}。'
            if completed:
                instructions += '\n已完成角色仅供关系衔接，不要重写：' + json.dumps([
                    {key: row[key] for key in ('name','gender','role_position','personality_traits')} for row in completed], ensure_ascii=False)
            prompt = build_character_generation_prompt(character_count=needed, scene_desc=scene_desc,
                creative_idea=params.get('creative_idea', '').strip(), char_instructions=instructions,
                model_instruction=model_instruction, object_output=True)
            last_problem = None
            for attempt in range(1, MAX_ATTEMPTS+1):
                report(f'正在生成角色，第 {batch_number}/{batch_count} 批（已完成 {len(completed)}/{count} 人）' + (f'，重试 {attempt-1}/{MAX_ATTEMPTS-1}' if attempt > 1 else ''))
                retry_hint = f'\n上次返回未通过校验：{last_problem}。请重新输出本批完整 JSON，背景保持简洁，不能省略角色或字段。' if last_problem else ''
                # Unknown network outcomes are not automatically resubmitted.
                try:
                    response, used_model = create_completion_with_fallback(client, used_model, fallback,
                        messages=[{'role':'system','content':character_generation_system_prompt}, {'role':'user','content':prompt+retry_hint}],
                        max_tokens=16384, temperature=0.3, response_format={'type':'json_object'})
                except APIConnectionError:
                    raise RuntimeError('角色模型连接中断，未自动重复提交结果未知的请求；已完成批次保留在任务记录中。') from None
                except APIStatusError as exc:
                    logger.warning('cast_request rejected http_status=%s model=%s', exc.status_code, used_model)
                    message = '模型服务暂时限流或额度不足，请稍后重试。' if exc.status_code == 429 else '角色模型服务拒绝请求，请检查模型配置或稍后重试。'
                    raise RuntimeError(message) from None
                choice = response.choices[0] if response.choices else None
                message = getattr(choice, 'message', None)
                content = getattr(message, 'content', '') or ''
                reasoning = getattr(message, 'reasoning_content', '') or ''
                finish = getattr(choice, 'finish_reason', None)
                usage = getattr(response, 'usage', None)
                details = getattr(usage, 'completion_tokens_details', None)
                logger.info('cast_response batch=%s/%s attempt=%s model=%s finish_reason=%s prompt_tokens=%s completion_tokens=%s reasoning_tokens=%s content_chars=%s reasoning_chars=%s',
                    batch_number,batch_count,attempt,used_model,finish,getattr(usage,'prompt_tokens',None),
                    getattr(usage,'completion_tokens',None),getattr(details,'reasoning_tokens',None),len(content),len(reasoning))
                if finish == 'content_filter' or getattr(message, 'refusal', None):
                    raise RuntimeError('模型未能处理这份角色创作请求，请调整创作内容后重试。')
                try:
                    if finish == 'length':
                        raise CharacterOutputError('模型输出达到长度上限')
                    if not content.strip() and reasoning.strip():
                        # Only a standalone complete JSON candidate is eligible;
                        # reasoning prose and partial fragments are never published.
                        characters = parse_characters(reasoning,needed,required,forbidden,valid_models,registered_models)
                        logger.info('cast_response recovered_complete_reasoning_json batch=%s',batch_number)
                    else:
                        characters = parse_characters(content,needed,required,forbidden,valid_models,registered_models)
                    break
                except CharacterOutputError as exc:
                    last_problem = str(exc)
                    logger.warning('cast_response rejected batch=%s attempt=%s reason=%s',batch_number,attempt,last_problem)
                    if attempt == MAX_ATTEMPTS:
                        raise RuntimeError(f'第 {batch_number} 批角色生成经 {MAX_ATTEMPTS} 次尝试仍未通过：{last_problem}。已完成批次保留在任务记录中。') from exc
                    time.sleep(min(attempt, 2))
            completed.extend(characters)
            if checkpoint:
                save(checkpoint, {'completed':len(completed),'requested':count,'characters':completed})
            report(f'角色第 {batch_number}/{batch_count} 批已校验，完成 {len(completed)}/{count} 人。')
    finally:
        if owned_client:
            client.close()
    return completed, used_model


async def run_character_pipeline(bridge, loader, params, *, job_directory=None):
    import asyncio
    from . import registry
    timestamp = time.time_ns()
    def progress(message):
        bridge.put_event({'type':'log','level':'info','stage':'characters','phase':'batch','message':message})
    checkpoint = Path(job_directory)/'validated_characters.json' if job_directory else None
    characters, model = await asyncio.to_thread(generate_characters, loader, params, progress=progress, checkpoint=checkpoint)
    filename = f'characters_{timestamp}.json'
    save(OUTPUTS/filename, characters)
    session_id = str(params.get('_history_session_id') or timestamp)
    registry.register_session(session_id, {'characters':filename}, scene_id=','.join(params.get('scene_pool') or [params.get('scene_id','')]),
        act_count=0,label='角色档案',form_data=registry.snapshot_form_data(params))
    bridge.put_event({'type':'success','generation_stage':'characters','session_id':session_id,
                     'filename':filename,'data':characters,'model':model,'title':'角色档案'})
