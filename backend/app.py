"""
ScriptAgent Web UI
使用 Flask 提供简单的 Web 界面
"""

import os

# ── SSL 修复：使用 certifi 的 CA 证书，修复 "unable to get local issuer certificate" ──
import certifi
os.environ["SSL_CERT_FILE"] = certifi.where()
os.environ["SSL_CERT_DIR"] = ""

from flask import Flask, request, jsonify, send_file, Response, stream_with_context, send_from_directory
from flask_cors import CORS
import json
import logging
import time
import zipfile
from datetime import datetime
from io import BytesIO
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parent / '.env')
from src.position_integration import configure_models
configure_models()
from src.resource_loader import ACTION_POSTURE_CATEGORIES, ACTION_POSTURE_LABELS, ResourceLoader
from src.autogen_bridge import AutoGenStreamBridge
from src.autogen_pipeline import run_autogen_pipeline
from src.generation_stages import run_generation_pipeline, validate_request as validate_generation_request
from src.director_word_pipeline import run_director_word_pipeline
from src import registry as _registry
from src.standard_delivery import ARCHIVE_NAME, STANDARD_FILES, delivery_directory, standard_members
from src.word_exporter import export_script_to_word

# 加载环境变量
load_dotenv()

# ── 日志配置 ──
_log_dir = Path(__file__).parent.parent / "logs"
_log_dir.mkdir(exist_ok=True)
_log_file = _log_dir / f"app_{datetime.now().strftime('%Y%m%d')}.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(_log_file, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
logger = logging.getLogger(__name__)


def _prepare_history_request(data, label):
    request_data = dict(data or {})
    session_id = str(time.time_ns())
    scene_pool = request_data.get('scene_pool')
    scene_id = ','.join(str(item) for item in scene_pool) if isinstance(scene_pool, list) else ''
    scene_id = scene_id or str(request_data.get('scene_id') or '')
    try:
        act_count = int(request_data.get('act_count') or 3)
    except (TypeError, ValueError):
        act_count = 3
    _registry.register_session(
        ts=session_id,
        files={},
        scene_id=scene_id,
        act_count=act_count,
        label=label,
        form_data=_registry.snapshot_form_data(request_data),
        status='running',
    )
    request_data['_history_session_id'] = session_id
    return session_id, request_data


def _create_chat_completion_with_quota_fallback(client, primary_model, fallback_model, **kwargs):
    from src.character_generation import create_completion_with_fallback
    return create_completion_with_fallback(client, primary_model, fallback_model, **kwargs)

app = Flask(__name__)
app.config['JSON_AS_ASCII'] = False  # 支持中文
app.config['MAX_CONTENT_LENGTH'] = int(
    os.getenv('SCRIPT_AGENT_MAX_CONTENT_LENGTH', str(2 * 1024 * 1024))
)
_repo_dir = Path(__file__).resolve().parent.parent
_frontend_dir = _repo_dir / "frontend"
_output_dir = Path(__file__).resolve().parent / 'outputs'


class _ScriptPrefixMiddleware:
    """Allow the app to sit behind a `/script` URL prefix."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        path_info = environ.get("PATH_INFO", "")
        if path_info == "/script":
            query_string = environ.get("QUERY_STRING", "")
            location = "/script/"
            if query_string:
                location = f"{location}?{query_string}"
            start_response(
                "308 Permanent Redirect",
                [
                    ("Location", location),
                    ("Content-Type", "text/plain; charset=utf-8"),
                    ("Content-Length", "0"),
                ],
            )
            return [b""]
        elif path_info.startswith("/script/"):
            environ["PATH_INFO"] = path_info[len("/script"):]
        return self.wsgi_app(environ, start_response)


app.wsgi_app = _ScriptPrefixMiddleware(app.wsgi_app)

# 启用CORS（跨域资源共享）
_cors_origins = os.getenv("CORS_ORIGINS", "*")
_cors_origins = [
    origin.strip()
    for origin in _cors_origins.split(",")
    if origin.strip()
] or "*"
CORS(app, resources={
    r"/api/*": {
        "origins": _cors_origins,
        "methods": ["GET", "POST", "PATCH", "OPTIONS"],
        "allow_headers": ["Content-Type"]
    }
})

# 初始化资源加载器
resource_loader = ResourceLoader()


def _serve_frontend_asset(asset_path='index.html'):
    target = (_frontend_dir / asset_path).resolve()
    try:
        target.relative_to(_frontend_dir.resolve())
    except ValueError:
        return jsonify({'success': False, 'error': 'Invalid frontend asset path'}), 400

    if target.is_file():
        return send_from_directory(str(_frontend_dir), asset_path)
    return send_from_directory(str(_frontend_dir), 'index.html')


@app.route('/api/health', methods=['GET'])
def health_check():
    """部署探活：前后端分离后，后端只承诺 API 可用。"""
    return jsonify({
        'success': True,
        'service': 'script-agent-api',
        'time': datetime.now().isoformat(timespec='seconds'),
    })


@app.route('/api/shot_types', methods=['GET'])
def get_shot_types():
    """返回合法的 shot_type 和 shot_blend 枚举值"""
    from src.schema import VALID_SHOT_TYPE, VALID_SHOT_BLEND
    return jsonify({
        'success': True,
        'shot_types': sorted(VALID_SHOT_TYPE),
        'shot_blends': sorted(VALID_SHOT_BLEND),
    })


@app.route('/api/actions', methods=['GET'])
def get_actions():
    """返回动作库列表（按站姿、坐姿、跪姿、蹲姿四个兼容状态分组）"""
    try:
        groups = {state: [] for state, _ in ACTION_POSTURE_CATEGORIES}
        for action in resource_loader.actions:
            for state in (action.compatible_states or ['standing']):
                groups.setdefault(state, []).append({
                    'trigger': action.action_id,
                    'description': action.description,
                    'state': state,
                    'category': ACTION_POSTURE_LABELS.get(state, state),
                })
        return jsonify({'success': True, 'data': groups})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/styles', methods=['GET'])
def get_styles():
    """获取所有可用画风"""
    try:
        styles = resource_loader.get_available_styles()
        return jsonify({
            'success': True,
            'data': styles
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/api/scenes', methods=['GET'])
def get_all_scenes():
    """获取所有场景"""
    try:
        scenes = resource_loader.get_all_scenes()
        scenes_data = []
        for scene in scenes:
            from src import position_integration
            available = not position_integration.enabled() or scene.id in position_integration.settings().get('scenes', {})
            raw = resource_loader.load_scene_info(scene.id) if available else None
            regions = []
            if raw:
                for r in raw.get("regions", []):
                    regions.append({
                        "name": r["name"],
                        "description": r.get("description", ""),
                        "anchors": [a["name"] for a in r.get("anchors", [])],
                        "markers": [m["name"] for m in r.get("scene_markers", [])],
                    })
            scenes_data.append({
                'id': scene.id,
                'name': scene.name,
                'description': scene.description,
                'regions': regions,
                'position_available': available,
            })
        return jsonify({'success': True, 'data': scenes_data})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/scenes/<style_tag>', methods=['GET'])
def get_scenes(style_tag):
    """根据画风获取场景列表"""
    try:
        scenes = resource_loader.get_scenes_by_style(style_tag)
        scenes_data = [
            {
                'id': scene.id,
                'name': scene.name,
                'description': scene.description,
                'positions': scene.valid_positions,
                'camera_groups': scene.camera_groups
            }
            for scene in scenes
        ]
        return jsonify({
            'success': True,
            'data': scenes_data
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


_CHAR_DISPLAY_FIELDS = (
    'name', 'gender', 'age', 'gameobject_name',
    'appearance', 'acting_style', 'traits', 'background',
)

@app.route('/api/characters', methods=['GET'])
def get_all_characters():
    """获取所有角色（只返回标准展示字段，过滤引擎专用字段）"""
    try:
        char_file = resource_loader.resource_dir / 'characters_resource.json'
        with open(char_file, 'r', encoding='utf-8-sig') as f:
            raw = json.load(f)
        characters = []
        for c in raw:
            if not isinstance(c, dict) or not (c.get('name') or '').strip():
                continue
            entry = {}
            for k in _CHAR_DISPLAY_FIELDS:
                entry[k] = c.get(k, [] if k == 'traits' else ({} if k == 'appearance' else ''))
            characters.append(entry)
        return jsonify({'success': True, 'data': characters})
    except Exception as e:
        logger.error("get_all_characters 失败: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/characters', methods=['POST'])
def add_character():
    """永久添加角色到角色库"""
    try:
        data = request.json
        name = (data.get('name') or '').strip()
        if not name:
            return jsonify({'success': False, 'error': '角色名称不能为空'}), 400

        description = (data.get('description') or '').strip()

        char_file = resource_loader.resource_dir / 'characters_resource.json'
        with open(char_file, 'r', encoding='utf-8-sig') as f:
            characters = json.load(f)

        if any((c.get('name') or '') == name for c in characters if isinstance(c, dict)):
            return jsonify({'success': False, 'error': f'角色「{name}」已存在于角色库中'}), 400

        new_char = {
            "name": name,
            "gender": (data.get('gender') or '未知').strip(),
            "ip": (data.get('ip') or '自定义').strip(),
            "manufacturer": "用户创建",
            "background": (data.get('background') or description or f"用户自定义角色：{name}").strip(),
            "Faction": (data.get('Faction') or '未知').strip(),
            "personality_traits": (data.get('personality_traits') or description or '性格由AI自由发挥').strip(),
            "role_position": "未知",
            "important_relationships": []
        }

        characters.append(new_char)

        with open(char_file, 'w', encoding='utf-8') as f:
            json.dump(characters, f, ensure_ascii=False, indent=2)

        return jsonify({'success': True, 'data': new_char})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/characters/<style_tag>', methods=['GET'])
def get_characters(style_tag):
    """根据画风获取角色列表（旧接口保留）"""
    try:
        characters = resource_loader.get_characters_by_style(style_tag)
        characters_data = [
            {
                'id': char.id,
                'name': char.name,
                'description': char.description,
                'personality': char.personality
            }
            for char in characters
        ]
        return jsonify({
            'success': True,
            'data': characters_data
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/api/generate_characters', methods=['POST'])
def generate_characters():
    """Compatibility API; the page uses durable character jobs."""
    from src.character_generation import generate_characters as generate_cast, validate_request
    from src.position_integration import save
    data = request.get_json(silent=True)
    try:
        validate_request(data)
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    try:
        characters, model = generate_cast(resource_loader, data)
        filename = f"characters_{time.time_ns()}.json"
        save(_output_dir / filename, characters)
        return jsonify({'success': True, 'data': characters, 'filename': filename, 'model': model})
    except ValueError as exc:
        return jsonify({'success': False, 'error': str(exc)}), 400
    except RuntimeError as exc:
        logger.error("Character generation rejected: %s", exc)
        return jsonify({'success': False, 'error': str(exc)}), 502
    except Exception as exc:
        logger.error("Character generation failed: category=%s", type(exc).__name__)
        return jsonify({'success': False, 'error': '角色模型请求未完成，请稍后重试或查看任务记录。'}), 503


@app.route('/api/generation_jobs', methods=['POST'])
def submit_generation_job():
    from src import generation_jobs
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({'error': '请求格式无效'}), 400
    try:
        return jsonify(generation_jobs.submit(body.get('job_id'), body.get('params'))), 202
    except (ValueError, TypeError) as exc:
        return jsonify({'error': str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({'error': str(exc)}), 409


@app.route('/api/generation_jobs/<job_id>', methods=['GET'])
def get_generation_job(job_id):
    from src import generation_jobs
    try:
        return jsonify(generation_jobs.status(job_id, request.args.get('cursor', 0)))
    except FileNotFoundError:
        return jsonify({'error': '任务不存在'}), 404
    except (ValueError, TypeError) as exc:
        return jsonify({'error': str(exc)}), 400


@app.route('/api/generate', methods=['POST'])
def generate_script():
    """生成剧本（流式输出，AutoGen 多 Agent 版）"""
    try:
        validate_generation_request(request.get_json(silent=True))
    except (ValueError, TypeError) as exc:
        return jsonify({'error': str(exc)}), 400
    session_id, request_data = _prepare_history_request(request.get_json(silent=True), '生成中')

    def generate():
        bridge = AutoGenStreamBridge(
            on_error=lambda message: _registry.update_session_status(session_id, 'failed', message)
        )
        bridge.run_in_thread(
            run_generation_pipeline(bridge, resource_loader, request_data)
        )
        yield from bridge.flask_generator()

    return Response(
        stream_with_context(generate()),
        mimetype='application/x-ndjson',
        headers={'Cache-Control': 'no-cache, no-transform', 'X-Accel-Buffering': 'no'},
    )


@app.route('/api/generate_director_word', methods=['POST'])
def generate_director_word():
    """导演 Word 模式：只调用 DirectorAgent，生成可读分镜剧本并导出 Word。"""
    session_id, request_data = _prepare_history_request(request.get_json(silent=True), '导演 Word 生成中')

    def generate():
        bridge = AutoGenStreamBridge(
            on_error=lambda message: _registry.update_session_status(session_id, 'failed', message)
        )
        bridge.run_in_thread(
            run_director_word_pipeline(bridge, resource_loader, request_data)
        )
        yield from bridge.flask_generator()

    return Response(
        stream_with_context(generate()),
        mimetype='application/x-ndjson',
        headers={'Cache-Control': 'no-cache, no-transform', 'X-Accel-Buffering': 'no'},
    )


def _output_file(filename, directory=None):
    """Resolve a single generated file without following it outside the output directory."""
    if not filename or filename in {'.', '..'} or any(char in filename for char in '/\\:'):
        return None
    output = _output_dir.resolve()
    folder = (directory or output).resolve()
    if not folder.is_relative_to(output):
        return None
    path = (folder / filename).resolve()
    return path if path.parent == folder and path.is_file() else None


@app.route('/api/script_content/<filename>', methods=['GET'])
def get_script_content(filename):
    """返回生成的剧本 JSON 内容（供前端编辑器加载）"""
    try:
        filepath = _output_file(filename)
        if filepath is None or filepath.suffix != '.json':
            return jsonify({'success': False, 'error': '文件不存在'}), 404
        with open(filepath, 'r', encoding='utf-8') as f:
            content = json.load(f)
        return jsonify({'success': True, 'data': content})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/script_content/session/<session_id>', methods=['GET'])
def get_session_script_content(session_id):
    session = _registry.load_registry().get('sessions', {}).get(session_id)
    if not session:
        return jsonify({'success': False, 'error': '会话剧本不存在'}), 404
    try:
        if request.args.get('source') != 'planning':
            delivery = _session_delivery(session)
            if delivery:
                acts = []
                for name in delivery['members']:
                    if Path(name).name == STANDARD_FILES['script']:
                        acts.extend(json.loads(_read_delivery_member(session, delivery, name)))
                return jsonify({'success': True, 'data': acts})
        path = _registry.support_path(_output_dir, session, 'script')
        if path is not None and path.is_file():
            with path.open(encoding='utf-8') as stream:
                return jsonify({'success': True, 'data': json.load(stream)})
    except (ValueError, OSError, KeyError, zipfile.BadZipFile):
        return jsonify({'success': False, 'error': '会话剧本暂时无法读取'}), 422
    return jsonify({'success': False, 'error': '会话剧本不存在'}), 404


@app.route('/api/validate_script', methods=['POST'])
def validate_edited_script():
    """Edited downloads use the same final-format gate as generated scripts."""
    from src.script_contract import normalize_script, validate_script
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or 'script' not in body:
        return jsonify({'valid': False, 'errors': [{'path': '$', 'code': 'REQUEST', 'message': '缺少 script'}], 'warnings': []}), 400
    try:
        if isinstance(body['script'], list) and any('script_id' in act and any('blocking_state_id' in event for event in act.get('scene', [])) for act in body['script'] if isinstance(act, dict)):
            return jsonify({'valid': False, 'errors': [{'code': 'REPLAN_REQUIRED', 'message': '新版剧本修改后需要重新生成走位及注视计划，请使用原始下载或重新生成。'}], 'warnings': []}), 422
        data, warnings = normalize_script(body['script'], resource_loader)
        report = validate_script(data, resource_loader)
        report['warnings'].extend(warnings)
        return jsonify({**report, 'data': data if report['valid'] else None}), 200 if report['valid'] else 422
    except (ValueError, TypeError, KeyError) as exc:
        return jsonify({'valid': False, 'errors': [{'path': '$', 'code': 'SCHEMA', 'message': str(exc)}], 'warnings': []}), 422


@app.route('/api/character_image/<gameobject_name>', methods=['GET'])
def character_image(gameobject_name):
    """返回角色模型预览图（Images/<gameobject_name>.png）"""
    images_dir = resource_loader.resource_dir / 'Images'
    # 只允许字母数字下划线，防止路径穿越
    import re
    if not re.fullmatch(r'[\w\-]+', gameobject_name):
        return ('', 404)
    for ext in ('png', 'jpg', 'jpeg', 'webp'):
        fname = f'{gameobject_name}.{ext}'
        if (images_dir / fname).exists():
            return send_from_directory(str(images_dir), fname)
    return ('', 404)


@app.route('/api/download/<filename>', methods=['GET'])
def download_file(filename):
    """下载生成的脚本文件"""
    try:
        filepath = _output_file(filename)
        standard_archive = ARCHIVE_NAME.fullmatch(filename)
        if filepath is None and standard_archive:
            directory = delivery_directory(_output_dir, {'run_id': standard_archive[2]})
            filepath = _output_file(filename, directory)
        if filepath is None:
            return jsonify({
                'success': False,
                'error': '文件不存在'
            }), 404
        
        return send_file(
            filepath,
            as_attachment=True,
            download_name=filename,
            mimetype='application/zip' if filename.endswith('.zip') else 'image/png' if filename.endswith('.png') else 'application/json'
        )
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e)
        }), 500


@app.route('/api/position_plan/<session_id>', methods=['GET'])
def get_position_plan(session_id):
    """返回某次会话的 position_plan JSON（含 anchor 名称映射，供前端做 Position N → 锚点名 显示）"""
    try:
        data = _registry.load_registry()
        session = data.get("sessions", {}).get(session_id)
        if not session:
            return jsonify({'success': False, 'error': '会话不存在'}), 404

        fname = session.get("files", {}).get("position_plan")
        if not fname:
            return jsonify({'success': False, 'error': '无 position_plan 文件'}), 404

        fpath = _output_dir / fname
        if not fpath.exists():
            return jsonify({'success': False, 'error': '文件不存在'}), 404

        with open(fpath, 'r', encoding='utf-8') as f:
            plan = json.load(f)
        return jsonify({'success': True, 'data': plan})
    except Exception as e:
        logger.error("get_position_plan 失败: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/history', methods=['GET'])
def get_history():
    """返回历史生成会话列表（按时间倒序）"""
    try:
        sessions = _registry.list_sessions_desc()
        for session in sessions:
            session['position_reusable'] = _registry.support_path(_output_dir, session, 'position_bundle') is not None
            session.pop('support_files', None)
            try:
                delivery = _session_delivery(session)
            except (ValueError, OSError, zipfile.BadZipFile):
                continue
            if delivery:
                session['delivery'] = delivery
                session['files'] = STANDARD_FILES.copy()
        return jsonify({'success': True, 'data': sessions})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/history/<session_id>/label', methods=['PATCH'])
def update_history_label(session_id):
    """更新历史会话的自定义标签"""
    try:
        data = request.json or {}
        label = str(data.get('label', ''))
        ok = _registry.update_label(session_id, label)
        if not ok:
            return jsonify({'success': False, 'error': '会话不存在'}), 404
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/download_session/<session_id>', methods=['GET'])
def download_session_zip(session_id):
    """Download the four-file delivery, or the artifacts of an independent stage."""
    try:
        data = _registry.load_registry()
        session = data.get("sessions", {}).get(session_id)
        if not session:
            return jsonify({'success': False, 'error': '会话不存在'}), 404

        delivery_archive = _session_delivery_archive(session)
        if delivery_archive is not None:
            if not delivery_archive.is_file():
                return jsonify({'success': False, 'error': '四文件交付包不存在'}), 404
            return send_file(delivery_archive, as_attachment=True, download_name=f'session_{session_id}.zip',
                             mimetype='application/zip')

        files_info = session.get("files", {})
        word_export = session.get("word_export")

        output_dir = _output_dir
        buf = BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
            # 收集所有文件
            for fname in files_info.values():
                if fname:
                    fpath = output_dir / fname
                    if fpath.exists():
                        zf.write(fpath, fname)
            # word 导出（如果存在）
            if word_export:
                fpath = output_dir / word_export
                if fpath.exists():
                    zf.write(fpath, word_export)

        buf.seek(0)
        return send_file(
            buf,
            as_attachment=True,
            download_name=f"session_{session_id}.zip",
            mimetype='application/zip',
        )
    except Exception as e:
        logger.error("download_session_zip 失败: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


def _session_delivery_archive(session):
    delivery = session.get('delivery')
    archive = (delivery or session.get('files', {})).get('archive' if delivery else 'standard_bundle')
    if not archive:
        return None
    match = ARCHIVE_NAME.fullmatch(archive)
    if not match or (delivery and match[2] != delivery['run_id']):
        raise ValueError('四文件交付包名称无效。')
    root = delivery_directory(_output_dir, delivery) if delivery else _output_dir
    return root / archive


def _session_delivery(session):
    archive = _session_delivery_archive(session)
    if archive is None or not archive.is_file():
        return None
    if session.get('delivery'):
        delivery = session['delivery']
        return {**delivery, 'members': standard_members(delivery['members'])}
    with zipfile.ZipFile(archive) as package:
        members = standard_members(package.namelist())
    return {'archive': archive.name, 'members': members, 'preview': archive.name.startswith('standard_preview_')}


def _read_delivery_member(session, delivery, member):
    if session.get('delivery'):
        return (delivery_directory(_output_dir, delivery) / 'files' / member).read_bytes()
    with zipfile.ZipFile(_session_delivery_archive(session)) as package:
        return package.read(member)


@app.route('/api/download_session/<session_id>/<path:member>', methods=['GET'])
def download_session_member(session_id, member):
    session = _registry.load_registry().get('sessions', {}).get(session_id)
    try:
        delivery = _session_delivery(session) if session else None
        if not delivery or member not in delivery['members']:
            return jsonify({'success': False, 'error': '标准文件不存在'}), 404
        content = _read_delivery_member(session, delivery, member)
        return send_file(BytesIO(content), as_attachment=True, download_name=Path(member).name,
                         mimetype='application/json')
    except (ValueError, OSError, KeyError, zipfile.BadZipFile):
        return jsonify({'success': False, 'error': '标准文件暂时无法读取'}), 422


@app.route('/api/download_word/<filename>', methods=['GET'])
def download_word(filename):
    """将剧本 JSON 导出为 Word 文档并下载（只含对话和镜头描述）"""
    try:
        output_dir = _output_dir.resolve()
        json_path = _output_file(filename)
        if json_path is None or json_path.suffix != '.json':
            return jsonify({'success': False, 'error': '剧本文件不存在'}), 404

        # 提取时间戳用于 docx 文件名和 session_id
        stem = json_path.stem  # e.g. script_1746400000
        ts = stem.split('_', 1)[-1] if '_' in stem else stem
        docx_filename = f"script_{ts}.docx"
        docx_path = (output_dir / docx_filename).resolve()
        if docx_path.parent != output_dir:
            return jsonify({'success': False, 'error': '导出文件路径无效'}), 404

        if not docx_path.exists():
            with open(json_path, 'r', encoding='utf-8') as f:
                script_data = json.load(f)
            export_script_to_word(script_data, docx_path)
            _registry.update_word_export(ts, docx_filename)

        return send_file(
            docx_path,
            as_attachment=True,
            download_name=docx_filename,
            mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        )
    except Exception as e:
        logger.error("download_word 失败: %s", e)
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/', defaults={'asset_path': 'index.html'}, methods=['GET'])
@app.route('/<path:asset_path>', methods=['GET'])
def serve_frontend(asset_path):
    """Serve the static frontend so `/script/*` can point at this backend."""
    if asset_path.startswith('api/'):
        return jsonify({'success': False, 'error': 'Not Found'}), 404
    return _serve_frontend_asset(asset_path)


if __name__ == '__main__':
    host = os.getenv('SCRIPT_AGENT_HOST', '127.0.0.1')
    port = int(os.getenv('SCRIPT_AGENT_PORT', '5001'))
    debug = os.getenv('SCRIPT_AGENT_DEBUG', 'false').strip().lower() in {
        '1',
        'true',
        'yes',
        'on',
    }
    app.run(debug=debug, host=host, port=port)
