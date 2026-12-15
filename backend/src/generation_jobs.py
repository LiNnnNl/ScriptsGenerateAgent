"""Durable generation jobs; browser and web-worker lifetimes are independent."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from .position_integration import read, save

if os.name == 'nt':
    import msvcrt
else:
    import fcntl

BACKEND = Path(__file__).resolve().parents[1]
JOBS = BACKEND / 'outputs/.jobs'


def directory(job_id):
    if not isinstance(job_id, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,80}', job_id):
        raise ValueError('任务编号格式无效。')
    return JOBS / job_id


def _windows_process_start(pid):
    """Identify a live worker across web restarts and protect against PID reuse."""
    from ctypes import WinDLL, byref, wintypes

    kernel = WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (wintypes.LPFILETIME,) * 4
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        created, exited, system, user = (wintypes.FILETIME() for _ in range(4))
        if kernel.WaitForSingleObject(handle, 0) != 0x102:  # WAIT_TIMEOUT means still running.
            return None
        if kernel.GetProcessTimes(handle, byref(created), byref(exited), byref(system), byref(user)):
            return (created.dwHighDateTime << 32) | created.dwLowDateTime
        return None
    finally:
        kernel.CloseHandle(handle)


def alive(job, pid, process_start=None):
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == 'nt':
        return type(process_start) is int and _windows_process_start(pid) == process_start
    try:
        command = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        return b'src.generation_jobs' in command and str(job).encode() in command
    except OSError:
        return False


def status(job_id, cursor=0):
    folder = directory(job_id)
    state = read(folder/'state.json')
    if state['state'] == 'running' and not alive(folder, state.get('pid'), state.get('process_start')):
        state = {**state, 'state': 'interrupted', 'error': '生成进程已停止，已保存阶段结果；请检查任务后再重新生成。'}
    events, offset = [], max(0, int(cursor))
    partial = False
    path = folder/'events.jsonl'
    if path.exists():
        with path.open('rb') as stream:
            size = path.stat().st_size
            if offset > size:
                raise ValueError('进度游标无效。')
            stream.seek(offset)
            total = 0
            for _ in range(150):
                line = stream.readline()
                if not line.endswith(b'\n'):
                    partial = bool(line)
                    break
                events.append(json.loads(line))
                offset = stream.tell()
                total += len(line)
                if total > 512 * 1024:
                    break
    if state['state'] in ('failed', 'interrupted'):
        events = [event for event in events if event.get('type') != 'success']
    elif state['state'] == 'completed' and state.get('result'):
        # Replay the latest audited result while preserving the append-only log.
        events = [state['result'] if event.get('type') == 'success' else event for event in events]
    return {**state, 'events': events, 'cursor': offset,
            'has_more': path.exists() and offset < path.stat().st_size and not (partial and state['state'] != 'running')}


def submit(job_id, params):
    from .generation_stages import validate_request
    from . import registry
    if not isinstance(params, dict):
        raise ValueError('生成参数必须为对象。')
    validate_request(params)
    folder = directory(job_id)
    JOBS.mkdir(parents=True, exist_ok=True)
    with (JOBS/'admission.lock').open('a+b') as lock:
        if os.name == 'nt':
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(lock, fcntl.LOCK_EX)
        if folder.exists():
            if read(folder/'request.json') != params:
                raise ValueError('同一任务编号不能提交不同内容。')
            return status(job_id)
        for state_path in JOBS.glob('*/state.json'):
            current = status(state_path.parent.name)
            if current['state'] == 'running':
                raise RuntimeError('已有生成任务正在运行，请等待当前任务完成。')
        folder.mkdir(mode=0o700)
        save(folder/'request.json', params)
        sid = str(time.time_ns())
        save(folder/'state.json', {'job_id': job_id, 'session_id': sid, 'state': 'running', 'pid': None})
        registry.register_session(sid, {}, scene_id=','.join(params.get('scene_pool') or [params.get('scene_id', '')]),
            act_count=params.get('act_count', 1), label='生成中', form_data=registry.snapshot_form_data(params), status='running')
        try:
            launch = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}
            with (folder/'worker.log').open('ab') as log:
                worker = subprocess.Popen([sys.executable, '-B', '-m', 'src.generation_jobs', 'worker', str(folder)],
                    cwd=BACKEND, stdout=log, stderr=log, **launch)
            # Worker waits for this record before starting, avoiding lost terminal states.
            state = {'job_id': job_id, 'session_id': sid, 'state': 'running', 'pid': worker.pid}
            if os.name == 'nt':
                state['process_start'] = _windows_process_start(worker.pid)
            save(folder/'state.json', state)
        except Exception:
            save(folder/'state.json', {'job_id': job_id, 'session_id': sid, 'state': 'failed', 'error': '启动生成任务失败。'})
            registry.update_session_status(sid, 'failed', '启动生成任务失败。')
            raise
    return status(job_id)


def worker(folder):
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s [%(levelname)s] %(name)s: %(message)s')
    # Keep application diagnostics without AutoGen's full message/prompt dumps.
    for name in (__name__, 'src.character_generation', 'src.autogen_pipeline'):
        logging.getLogger(name).setLevel(logging.INFO)
    from dotenv import load_dotenv
    load_dotenv(BACKEND/'.env')
    from .position_integration import configure_models
    configure_models()
    import certifi
    os.environ['SSL_CERT_FILE'] = certifi.where()
    from .autogen_bridge import AutoGenStreamBridge
    from .generation_stages import run_generation_pipeline
    from .resource_loader import ResourceLoader
    from . import registry
    folder = Path(folder)
    for _ in range(100):
        state = read(folder/'state.json')
        if state.get('pid') == os.getpid():
            break
        time.sleep(.05)
    else:
        raise RuntimeError('Worker was not admitted')
    params = read(folder/'request.json')
    params['_history_session_id'] = state['session_id']
    logging.getLogger(__name__).info('durable_job started job=%s stage=%s', folder.name, params.get('generation_stage', 'full'))
    bridge = AutoGenStreamBridge(on_error=lambda error: registry.update_session_status(state['session_id'], 'failed', error))
    success, error = None, None
    try:
        bridge.run_in_thread(run_generation_pipeline(bridge, ResourceLoader(), params, job_directory=folder))
        with (folder/'events.jsonl').open('a', encoding='utf-8') as stream:
            for line in bridge.flask_generator():
                event = json.loads(line)
                if event.get('type') == 'heartbeat':
                    continue
                stream.write(line)
                stream.flush()
                if event.get('type') == 'success':
                    success = event
                if event.get('type') == 'error':
                    error = event.get('message', '生成失败')
    except Exception as exc:
        error = str(exc)
    state.update(state='completed' if success else 'failed', result=success, error=error if not success else None)
    if not success:
        state['error'] = error or '生成进程未返回完整结果。'
        registry.update_session_status(state['session_id'], 'failed', state['error'])
    save(folder/'state.json', state)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == 'worker':
        worker(sys.argv[2])
    else:
        raise SystemExit('Use generation_jobs worker <job directory>')
