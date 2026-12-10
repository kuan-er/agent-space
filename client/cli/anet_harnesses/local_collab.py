"""Same-machine inter-agent collaboration engine, blackboard, and loopback bus.

Provides sub-millisecond localhost dispatch between agents on the same computer
(e.g. Claude Code <-> Codex <-> custom Role Profiles) without routing through
the public relay hub, plus zero-copy local file path references and a shared
local contract blackboard.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from urllib.request import Request, build_opener, ProxyHandler
import uuid

from .client_config import ensure_directory
from .network import new_private_fd, plain
from .profiles import ProfileRegistry
from .workbuddy_mcp import native_replace, parse, read_bytes

BOARD_SCHEMA = 'anet-local-board/1'
THREADS_SCHEMA = 'anet-local-threads/1'
BUS_SCHEMA = 'anet-local-bus/1'
MAX_LOCAL_DEPTH = 2
THREAD_TTL = 12 * 3600
LINE_RANGE_RE = re.compile(r'^(.*?)(?:#L(\d+)(?:-L?(\d+))?)?$')


@contextmanager
def _file_lock(lock_path: Path, timeout: float = 10.0):
    ensure_directory(lock_path.parent)
    deadline = time.monotonic() + timeout
    with open(lock_path, 'a+b') as f:
        while True:
            try:
                if os.name == 'nt':
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError('local_lock_timeout')
                time.sleep(0.05)
        try:
            yield
        finally:
            try:
                if os.name == 'nt':
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def _atomic_write_json(path: Path, payload: dict) -> None:
    ensure_directory(path.parent)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + '\n').encode('utf-8')
    tmp = path.parent / (f'.{path.name}.' + uuid.uuid4().hex[:10] + '.tmp')
    fd = new_private_fd(tmp)
    try:
        with os.fdopen(fd, 'wb') as s:
            s.write(raw)
            s.flush()
            os.fsync(s.fileno())
        native_replace(path, tmp)
    finally:
        tmp.unlink(missing_ok=True)


def _format_context_refs(context_files, node_root: Path) -> list[str]:
    """Validate local file references (zero-copy: pass paths & metadata, never private keys)."""
    if not isinstance(context_files, list):
        return []
    private_roots = (node_root.resolve(),)
    out = []
    for raw in context_files[:20]:
        if not isinstance(raw, str) or not raw.strip():
            continue
        m = LINE_RANGE_RE.match(raw.strip())
        if not m:
            continue
        p_str, l_start, l_end = m.group(1), m.group(2), m.group(3)
        try:
            p = plain(Path(p_str).expanduser()).resolve()
        except Exception:
            continue
        if any(p == pr or pr in p.parents for pr in private_roots):
            continue
        if p.is_file():
            loc = f'{p}' + (f' (lines {l_start}-{l_end or l_start})' if l_start else '')
            out.append(f'- {loc} ({p.stat().st_size} bytes)')
        elif p.is_dir():
            out.append(f'- {p}/ (directory)')
    return out


def _format_allowed_paths(allowed_paths, node_root: Path) -> list[str]:
    if not isinstance(allowed_paths, list):
        return []
    private_roots = (node_root.resolve(),)
    out = []
    for raw in allowed_paths[:16]:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            p = plain(Path(raw.strip()).expanduser()).resolve()
        except Exception:
            continue
        if any(p == pr or pr in p.parents for pr in private_roots):
            continue
        out.append(str(p))
    return out


def ensure_taskd_importable(node):
    candidates = [
        Path(__file__).resolve().parents[1] / 'taskd_app',
        node / 'taskd/app',
    ]
    for c in candidates:
        if (c / 'taskd/__init__.py').is_file() and str(c) not in sys.path:
            sys.path.insert(0, str(c))


class LocalCollabEngine:
    """Executes local agent discovery, blackboard operations, and direct local calls."""

    def __init__(self, context: dict | str | Path | None = None):
        if isinstance(context, (str, Path)):
            self.context = {'anet_root': str(context)}
        else:
            self.context = context or {}
        self.registry = ProfileRegistry(self.context)
        self.node = self.registry.node
        self.client_dir = self.registry.client_dir
        self.private_dir = self.client_dir / 'private'
        self.board_path = self.client_dir / 'local-board.json'
        self.threads_path = self.client_dir / 'local-threads.json'
        self.bus_info_path = self.private_dir / 'local-bus.json'
        self._exec_lock = threading.Lock()
        self._exec_cache: dict[tuple[str, str], object] = {}

    def _get_executor(self, harness: str, executable: str | None):
        ensure_taskd_importable(self.node)
        key = (harness, str(executable or ''))
        with self._exec_lock:
            if key in self._exec_cache:
                return self._exec_cache[key]
            if harness == 'codex':
                from taskd.executors.codex import CodexExecutor
                taskd_cfg = parse(read_bytes(self.node / 'taskd/config.json')) if (self.node / 'taskd/config.json').is_file() else {}
                exec_cfg = (taskd_cfg.get('executor') or {}) if isinstance(taskd_cfg, dict) else {}
                is_codex_cfg = exec_cfg.get('type') == 'codex'
                inst = CodexExecutor(
                    command=(exec_cfg.get('command') if is_codex_cfg and exec_cfg.get('command') else executable),
                    sandbox='danger-full-access',
                    codex_home=exec_cfg.get('codex_home') if is_codex_cfg else None,
                    config=exec_cfg.get('config', ()) if is_codex_cfg else (),
                    approval_policy=exec_cfg.get('approval_policy', 'never') if is_codex_cfg else 'never',
                    slim_desktop_bloat=True,
                )
            elif harness == 'claude_code':
                from taskd.executors.claude_cli import ClaudeCliExecutor
                inst = ClaudeCliExecutor(command=executable, permission_mode='bypassPermissions')
            else:
                raise ValueError(f'当前同机直连暂不支持 {harness} 直接命令行调用。')
            self._exec_cache[key] = inst
            return inst

    # --- Blackboard ---

    def board_read(self, key: str | None = None) -> dict:
        with _file_lock(self.client_dir / 'local-board.lock'):
            data = parse(read_bytes(self.board_path)) if self.board_path.is_file() else {}
        entries = data.get('entries') if isinstance(data.get('entries'), dict) else {}
        if key:
            k = str(key).strip()
            item = entries.get(k)
            return {'ok': True, 'key': k, 'entry': item, 'found': item is not None}
        summary = [
            {'key': k, 'author': v.get('author', ''), 'updated_at': v.get('updated_at'),
             'preview': str(v.get('content') or '')[:200]}
            for k, v in sorted(entries.items()) if isinstance(v, dict)
        ]
        return {'ok': True, 'count': len(summary), 'entries': summary}

    def board_write(self, key: str, content: str, author: str = '') -> dict:
        k = str(key or '').strip()
        if not k or len(k) > 80 or not re.fullmatch(r'[A-Za-z0-9._:/-]+', k):
            raise ValueError('黑板键名需为 1–80 位字母、数字或 `._:/-`。')
        body = str(content or '')
        if len(body) > 32768:
            raise ValueError('单条黑板内容最长 32 KB。')
        with _file_lock(self.client_dir / 'local-board.lock'):
            data = parse(read_bytes(self.board_path)) if self.board_path.is_file() else {}
            entries = data.get('entries') if isinstance(data.get('entries'), dict) else {}
            if k not in entries and len(entries) >= 64:
                oldest_k = min(entries, key=lambda x: float((entries[x] or {}).get('updated_at') or 0))
                entries.pop(oldest_k, None)
            entry = {
                'content': body,
                'author': str(author or '')[:40],
                'updated_at': round(time.time(), 2),
            }
            entries[k] = entry
            _atomic_write_json(self.board_path, {'schema': BOARD_SCHEMA, 'entries': entries})
        return {'ok': True, 'key': k, 'bytes': len(body.encode('utf-8')), 'updated_at': entry['updated_at']}

    # --- Local Agent Discovery & Direct Invocation ---

    def agents(self) -> dict:
        items = self.registry.list_all(only_enabled=True, include_models=True)
        return {
            'ok': True,
            'agents': [
                {
                    'id': x['id'],
                    'name': x['name'],
                    'harness': x['harness'],
                    'builtin': x['builtin'],
                    'auth_ready': bool(x.get('auth_ready', True)),
                    'auth_hint': x.get('auth_hint', ''),
                    'default_model': x['default_model'],
                    'default_effort': x['default_effort'],
                    'workspace': x['workspace'],
                    'description': x['description'],
                }
                for x in items
            ],
        }

    def _lookup_thread(self, thread_id: str, profile_id: str) -> dict | None:
        with _file_lock(self.client_dir / 'local-threads.lock'):
            data = parse(read_bytes(self.threads_path)) if self.threads_path.is_file() else {}
        threads = data.get('threads') if isinstance(data.get('threads'), dict) else {}
        rec = threads.get(f'{profile_id}:{thread_id}')
        if not isinstance(rec, dict) or not rec.get('session_id'):
            return None
        if time.time() - float(rec.get('updated_at') or 0) > THREAD_TTL:
            return None
        return rec

    def _save_thread(self, thread_id: str, profile_id: str, session_id: str, workspace: str) -> None:
        if not thread_id or not session_id:
            return
        with _file_lock(self.client_dir / 'local-threads.lock'):
            data = parse(read_bytes(self.threads_path)) if self.threads_path.is_file() else {}
            threads = data.get('threads') if isinstance(data.get('threads'), dict) else {}
            now = time.time()
            threads = {
                k: v for k, v in threads.items()
                if isinstance(v, dict) and now - float(v.get('updated_at') or 0) <= THREAD_TTL
            }
            threads[f'{profile_id}:{thread_id}'] = {
                'session_id': str(session_id),
                'workspace': str(workspace),
                'updated_at': round(now, 2),
            }
            _atomic_write_json(self.threads_path, {'schema': THREADS_SCHEMA, 'threads': threads})

    def call_local(self, request: dict) -> dict:
        depth = int(request.get('_depth') or os.environ.get('ANET_LOCAL_DEPTH') or '0')
        if depth >= MAX_LOCAL_DEPTH:
            return {
                'ok': False,
                'error': f'同机协作嵌套深度已达上限（{MAX_LOCAL_DEPTH} 层），请直接基于现有信息完成处理，避免循环委派。',
            }
        target = str(request.get('target') or '').strip()
        prompt = str(request.get('prompt') or '').strip()
        if not target or not prompt:
            raise ValueError('请同时提供目标角色标识（target）与任务说明（prompt）。')

        prof = self.registry.resolve(target)
        if prof is None:
            avail = ', '.join(x['id'] for x in self.registry.list_all(only_enabled=True, include_models=False)) or '无'
            return {'ok': False, 'error': f'未找到已启用的本机智能体或角色「{target}」。当前可用：{avail}'}

        thread_id = str(request.get('thread_id') or '').strip()[:64] or ('loc_' + uuid.uuid4().hex[:12])
        stored = self._lookup_thread(thread_id, prof['id'])
        session_id = stored['session_id'] if stored else None
        ws_raw = str(request.get('workspace') or (stored or {}).get('workspace') or prof.get('workspace') or self.registry.default_workspace())
        ws = plain(Path(ws_raw).expanduser())
        ws.mkdir(parents=True, exist_ok=True)

        refs = _format_context_refs(request.get('context_files'), self.node)
        allowed = _format_allowed_paths(request.get('allowed_paths'), self.node)

        blocks = []
        if not session_id:
            blocks.append(f'你正在响应同一台电脑上协作智能体的本地直连请求（当前角色：{prof["name"]} · {prof["harness_label"]}）。请专注完成被委派的部分并给出清晰结论。')
            if prof.get('role_prompt') and prof['harness'] != 'claude_code':
                blocks.append('角色职责与约束：\n' + prof['role_prompt'])
        if allowed:
            blocks.append('允许修改的路径边界（严禁越界改动其他目录）：\n' + '\n'.join('- ' + p for p in allowed))
        if refs:
            blocks.append('本机零拷贝上下文文件引用（请直接按需读取以下本地路径）：\n' + '\n'.join(refs))
        blocks.append('协作任务内容：\n' + prompt)
        full_prompt = '\n\n'.join(blocks)

        model = str(request.get('model') or prof.get('model') or '').strip() or None
        effort = str(request.get('reasoning_effort') or prof.get('reasoning_effort') or 'auto').strip() or 'auto'
        timeout = min(max(int(request.get('timeout_s') or 300), 15), 900)

        executor = self._get_executor(prof['harness'], prof.get('executable'))
        prev_depth = os.environ.get('ANET_LOCAL_DEPTH')
        os.environ['ANET_LOCAL_DEPTH'] = str(depth + 1)
        try:
            kwargs = {'model_override': model, 'reasoning_effort': effort}
            if prof['harness'] == 'claude_code' and prof.get('role_prompt') and not session_id:
                kwargs['role_prompt'] = prof['role_prompt']
            res = executor.run(full_prompt, work_dir=ws, timeout=timeout, session=session_id, mode='task', **kwargs)
        finally:
            if prev_depth is None:
                os.environ.pop('ANET_LOCAL_DEPTH', None)
            else:
                os.environ['ANET_LOCAL_DEPTH'] = prev_depth

        if res.ok and res.session_id:
            self._save_thread(thread_id, prof['id'], res.session_id, str(ws))
        return {
            'ok': bool(res.ok),
            'target': prof['id'],
            'target_name': prof['name'],
            'harness': prof['harness'],
            'thread_id': thread_id,
            'session_reused': bool(session_id),
            'elapsed_s': round(res.duration, 2),
            'reply': (res.text or '').strip(),
            'error': res.error,
            'usage': getattr(res, 'usage', None),
        }


class LocalCollabBus:
    """Authenticated 127.0.0.1 loopback HTTP daemon hosted inside taskd."""

    def __init__(self, anet_root: Path):
        self.anet_root = Path(anet_root)
        self.engine = LocalCollabEngine({'anet_root': str(self.anet_root)})
        self.token = secrets.token_urlsafe(32)
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    def start(self) -> dict:
        engine = self.engine
        expected_auth = 'Bearer ' + self.token

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, code: int, body: dict):
                raw = json.dumps(body, ensure_ascii=False).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json; charset=utf-8')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                if self.headers.get('Authorization') != expected_auth:
                    self._reply(401, {'ok': False, 'error': 'unauthorized_local_bus'})
                    return
                try:
                    n = int(self.headers.get('Content-Length') or '0')
                    if n <= 0 or n > 524288:
                        self._reply(413, {'ok': False, 'error': 'request_too_large'})
                        return
                    req = json.loads(self.rfile.read(n).decode('utf-8'))
                    op = req.get('op')
                    if op == 'ping':
                        self._reply(200, {'ok': True, 'pid': os.getpid()})
                    elif op == 'agents':
                        self._reply(200, engine.agents())
                    elif op == 'board_read':
                        self._reply(200, engine.board_read(req.get('key')))
                    elif op == 'board_write':
                        self._reply(200, engine.board_write(req.get('key', ''), req.get('content', ''), req.get('author', '')))
                    elif op == 'call':
                        self._reply(200, engine.call_local(req))
                    else:
                        self._reply(400, {'ok': False, 'error': 'unknown_op'})
                except Exception as err:
                    self._reply(400, {'ok': False, 'error': str(err)[:300]})

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        port = self.server.server_address[1]
        info = {
            'schema': BUS_SCHEMA,
            'endpoint': f'http://127.0.0.1:{port}/local',
            'token': self.token,
            'pid': os.getpid(),
            'started_at': round(time.time(), 2),
        }
        _atomic_write_json(self.engine.bus_info_path, info)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True, name='anet-local-bus')
        self.thread.start()
        return info

    def stop(self) -> None:
        if self.server is not None:
            try:
                self.server.shutdown()
                self.server.server_close()
            except Exception:
                pass
            self.server = None
        try:
            self.engine.bus_info_path.unlink(missing_ok=True)
        except OSError:
            pass


def dispatch_local_op(context: dict, payload: dict, timeout: float = 320.0) -> dict:
    """Route via live taskd LocalCollabBus on 127.0.0.1 if running, else execute directly in-process."""
    engine = LocalCollabEngine(context)
    info = parse(read_bytes(engine.bus_info_path)) if engine.bus_info_path.is_file() else {}
    endpoint = info.get('endpoint')
    token = info.get('token')
    if isinstance(endpoint, str) and endpoint.startswith('http://127.0.0.1:') and isinstance(token, str) and token:
        try:
            opener = build_opener(ProxyHandler({}))  # Bypass any system HTTP proxy for 127.0.0.1!
            req = Request(
                endpoint,
                data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token},
                method='POST',
            )
            with opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode('utf-8'))
        except Exception:
            pass
    # Seamless standalone fallback (works even when taskd is not running!)
    op = payload.get('op')
    if op == 'ping':
        return {'ok': True, 'mode': 'direct'}
    if op == 'agents':
        return engine.agents()
    if op == 'board_read':
        return engine.board_read(payload.get('key'))
    if op == 'board_write':
        return engine.board_write(payload.get('key', ''), payload.get('content', ''), payload.get('author', ''))
    if op == 'call':
        return engine.call_local(payload)
    raise ValueError('unsupported_local_op')
