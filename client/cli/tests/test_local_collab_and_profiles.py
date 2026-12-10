import io
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

# Python <3.11 tomllib shim for macOS 3.9 test runner
try:
    import tomllib  # noqa: F401
except ImportError:
    try:
        import tomli as _tomli
        sys.modules.setdefault('tomllib', _tomli)
    except ImportError:
        _toml = types.ModuleType('tomllib')
        def _loads(s):
            out = {}
            sec = out
            for raw in s.splitlines():
                line = raw.strip()
                if not line or line.startswith('#'):
                    continue
                if line.startswith('[') and line.endswith(']'):
                    parts = line[1:-1].split('.')
                    cur = out
                    for p in parts:
                        cur = cur.setdefault(p, {})
                    sec = cur
                elif '=' in line:
                    k, v = [x.strip() for x in line.split('=', 1)]
                    if v.startswith('{') and v.endswith('}'):
                        d = {}
                        inner = v[1:-1].strip()
                        if inner:
                            for pair in inner.split(','):
                                pk, pv = [x.strip() for x in pair.split('=', 1)]
                                d[json.loads(pk)] = json.loads(pv)
                        sec[k] = d
                    else:
                        sec[k] = json.loads(v)
            return out
        _toml.loads = _loads
        sys.modules.setdefault('tomllib', _toml)

from anet_harnesses.client_config import Client
from anet_harnesses.local_collab import LocalCollabBus, dispatch_local_op
from anet_harnesses.local_mcp import serve_stdio
from anet_harnesses.profiles import ProfileRegistry, check_harness_auth
from taskd.executors.base import ExecResult, classify_auto_effort
from taskd.executors.claude_cli import _parse_claude_event
from taskd.quick import ProgressBroadcaster


class LocalCollabAndProfilesTest(unittest.TestCase):
    def _make_fixture(self, root: Path):
        node = root / '.anet'
        home = root / 'home'
        ws = home / 'ANet'
        node.mkdir(parents=True)
        ws.mkdir(parents=True)
        anet_bin = node / 'bin' / ('anet.exe' if os.name == 'nt' else 'anet')
        anet_bin.parent.mkdir(parents=True)
        anet_bin.write_bytes(b'MZ-anet')
        codex_bin = home / '.codex/packages/standalone/releases/0.169.0/bin' / ('codex.exe' if os.name == 'nt' else 'codex')
        claude_bin = home / '.local/bin' / ('claude.exe' if os.name == 'nt' else 'claude')
        codex_bin.parent.mkdir(parents=True)
        claude_bin.parent.mkdir(parents=True)
        codex_bin.write_bytes(b'MZ-codex')
        claude_bin.write_bytes(b'MZ-claude')
        return node, home, ws, anet_bin

    def test_multi_harness_discovery_and_role_profiles_crud(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            node, home, ws, _ = self._make_fixture(root)
            reg = ProfileRegistry({'anet_root': str(node), 'config_home': str(home)})

            enabled = reg.list_all(only_enabled=True)
            ids = [x['id'] for x in enabled]
            self.assertIn('codex', ids)
            self.assertIn('claude_code', ids)

            saved = reg.save({
                'name': '前端交互专员',
                'harness': 'claude_code',
                'model': 'claude-sonnet-4-6',
                'reasoning_effort': 'high',
                'workspace': str(ws),
                'role_prompt': '专注组件设计与响应式样式，严格遵守接口契约。',
                'enabled': True,
            })
            self.assertEqual(saved['harness'], 'claude_code')
            self.assertEqual(saved['default_effort'], 'high')

            # Public capabilities view never leaks raw local paths
            pub = reg.public_capabilities_view()
            pub_json = json.dumps(pub, ensure_ascii=False)
            self.assertIn('前端交互专员', pub_json)
            self.assertNotIn(str(home), pub_json)

            toggled = reg.toggle(saved['id'], False)
            self.assertFalse(toggled['enabled'])
            self.assertIsNone(reg.resolve(saved['id']))

            reg.remove(saved['id'])
            self.assertNotIn(saved['id'], [x['id'] for x in reg.list_all()])

    def test_non_destructive_dual_mcp_wiring_and_unmerge(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            node, home, _, anet_bin = self._make_fixture(root)
            ctx = {'anet_root': str(node), 'config_home': str(home), 'anet_binary': str(anet_bin)}
            client = Client(ctx)

            # Pre-populate Claude config with an unrelated user MCP server
            claude_cfg = home / '.claude.json'
            claude_cfg.write_text(json.dumps({
                'mcpServers': {'github': {'command': 'npx', 'args': ['github-mcp']}}
            }), encoding='utf-8')

            res = client.configure_agent('claude_code')
            self.assertTrue(res['configured'])
            self.assertTrue(res['local_configured'])

            merged = json.loads(claude_cfg.read_text('utf-8'))
            self.assertIn('github', merged['mcpServers'])
            self.assertIn('anet', merged['mcpServers'])
            self.assertIn('anet_local', merged['mcpServers'])

            # Codex TOML dual wiring & clean unmerge
            codex_cfg = home / '.codex/config.toml'
            codex_cfg.write_text('model = "gpt-5.4"\n\n[mcp_servers.eps]\ncommand = "eps"\n', encoding='utf-8')
            res_cx = client.configure_agent('codex')
            self.assertTrue(res_cx['configured'])
            self.assertTrue(res_cx['local_configured'])
            toml_txt = codex_cfg.read_text('utf-8')
            self.assertIn('[mcp_servers.anet]', toml_txt)
            self.assertIn('[mcp_servers.anet_local]', toml_txt)
            self.assertIn('[mcp_servers.eps]', toml_txt)

            client.remove_agent('codex')
            after_txt = codex_cfg.read_text('utf-8')
            self.assertNotIn('anet_local', after_txt)
            self.assertIn('[mcp_servers.eps]', after_txt)

    def test_portal_agents_uses_paired_directory_and_filters_by_name(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        import threading
        from anet_harnesses.local_mcp import handle_rpc

        requests = []
        class Directory(BaseHTTPRequestHandler):
            def do_POST(self):
                requests.append((self.path, self.headers.get('Authorization')))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({'source': 'agent-space', 'observed_at': 123,
                    'agents': [{'name': 'Private Test', 'aid': 'one'}, {'name': 'Other', 'aid': 'two'}]}).encode())

            def log_message(self, *args):
                pass

        with HTTPServer(('127.0.0.1', 0), Directory) as server, tempfile.TemporaryDirectory() as tmp:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                folder = Path(tmp) / 'portal'
                folder.mkdir()
                (folder / 'connection.json').write_text(json.dumps({
                    'portal': f'http://127.0.0.1:{server.server_port}', 'node_token': 'test-only'}))
                reply = handle_rpc({'id': 1, 'method': 'tools/call', 'params': {
                    'name': 'portal_agents', 'arguments': {'query': 'private'}}}, {'anet_root': tmp})
            finally:
                server.shutdown()
                worker.join()
        self.assertFalse(reply['result']['isError'])
        body = json.loads(reply['result']['content'][0]['text'])
        self.assertEqual(body['agents'], [{'name': 'Private Test', 'aid': 'one'}])
        self.assertEqual((body['source'], body['verification'], body['observed_at']),
                         ('agent-space', 'portal_binding', 123))
        self.assertEqual(requests, [('/api/node/directory', 'Bearer test-only')])

    def test_local_bus_blackboard_and_mcp_stdio_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            node, home, ws, _ = self._make_fixture(root)
            sample_file = ws / 'schema.sql'
            sample_file.write_text('CREATE TABLE orders (id INT PRIMARY KEY);\n', encoding='utf-8')

            bus = LocalCollabBus(node)
            bus.engine = bus.engine.__class__({'anet_root': str(node), 'config_home': str(home)})
            bus.start()
            try:
                fake_calls = []

                class DummyExec:
                    def run(self, prompt, *, work_dir, timeout, session=None, mode='task', **kwargs):
                        fake_calls.append({'prompt': prompt, 'session': session, 'kwargs': kwargs})
                        return ExecResult(True, '接口契约审查通过', session_id=session or 'claude-sess-42', duration=0.42,
                                          usage={'input_tokens': 320, 'cached_input_tokens': 160, 'output_tokens': 28})

                with patch.object(bus.engine, '_get_executor', return_value=DummyExec()):
                    ctx = {'anet_root': str(node), 'config_home': str(home)}
                    reqs = [
                        {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': '2024-11-05'}},
                        {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                        {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
                        {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {
                            'name': 'local_board_write',
                            'arguments': {'key': 'api-v1', 'content': 'POST /orders -> 201', 'author': 'codex'},
                        }},
                        {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {
                            'name': 'local_board_read',
                            'arguments': {'key': 'api-v1'},
                        }},
                        {'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call', 'params': {
                            'name': 'local_call',
                            'arguments': {
                                'target': 'claude_code',
                                'prompt': '请核对订单表结构',
                                'thread_id': 't-orders',
                                'context_files': [f'{sample_file}#L1-L1'],
                                'allowed_paths': [str(ws)],
                                'reasoning_effort': 'low',
                            },
                        }},
                        {'jsonrpc': '2.0', 'id': 6, 'method': 'tools/call', 'params': {
                            'name': 'local_call',
                            'arguments': {
                                'target': 'claude_code',
                                'prompt': '补充索引建议',
                                'thread_id': 't-orders',
                            },
                        }},
                    ]
                    in_buf = io.BytesIO(('\n'.join(json.dumps(r) for r in reqs) + '\n').encode('utf-8'))
                    out_buf = io.BytesIO()
                    serve_stdio(in_buf, out_buf, context=ctx)

                    lines = [json.loads(x) for x in out_buf.getvalue().decode('utf-8').strip().splitlines()]
                    self.assertEqual(len(lines), 6)
                    tools = lines[1]['result']['tools']
                    self.assertEqual({t['name'] for t in tools}, {'portal_agents', 'local_agents', 'local_call', 'local_board_write', 'local_board_read'})

                    read_res = json.loads(lines[3]['result']['content'][0]['text'])
                    self.assertEqual(read_res['entry']['content'], 'POST /orders -> 201')

                    call1 = json.loads(lines[4]['result']['content'][0]['text'])
                    self.assertTrue(call1['ok'])
                    self.assertFalse(call1['session_reused'])
                    self.assertEqual(call1['reply'], '接口契约审查通过')
                    self.assertIn('schema.sql', fake_calls[0]['prompt'])

                    call2 = json.loads(lines[5]['result']['content'][0]['text'])
                    self.assertTrue(call2['ok'])
                    self.assertTrue(call2['session_reused'])
                    self.assertEqual(fake_calls[1]['session'], 'claude-sess-42')

                    # Recursion depth guard
                    blocked = dispatch_local_op(ctx, {'op': 'call', '_depth': 2, 'target': 'codex', 'prompt': 'loop'})
                    self.assertFalse(blocked['ok'])
                    self.assertIn('上限', blocked['error'])
            finally:
                bus.stop()

    def test_claude_stream_json_parser(self):
        usage, done, msg, sid = {}, [False], [''], [None]
        _parse_claude_event('{"type":"system","subtype":"init","session_id":"abc-123"}', usage, result_done=done, last_msg=msg, sid_box=sid)
        self.assertEqual(sid[0], 'abc-123')
        self.assertFalse(done[0])
        _parse_claude_event(
            '{"type":"result","subtype":"success","is_error":false,"result":"协同完成","session_id":"abc-123","usage":{"input_tokens":100,"cache_read_input_tokens":50,"output_tokens":20}}',
            usage, result_done=done, last_msg=msg, sid_box=sid,
        )
        self.assertTrue(done[0])
        self.assertEqual(msg[0], '协同完成')
        self.assertEqual(usage['input_tokens'], 150)
        self.assertEqual(usage['cached_input_tokens'], 50)

    def test_auto_effort_classifier(self):
        self.assertEqual(classify_auto_effort('你好，你现在在线吗？'), 'low')
        self.assertEqual(classify_auto_effort('查看当前目录文件'), 'low')
        self.assertEqual(classify_auto_effort('帮我修改 server.py 并运行 pytest 排查报错'), 'medium')
        self.assertEqual(classify_auto_effort('看下这张报错截图', has_files=True), 'medium')
        self.assertEqual(
            classify_auto_effort('请对整个分布式 A2A 架构做一次深度安全审计，梳理根因分析并给出性能优化方案'),
            'high',
        )

    def test_check_harness_auth_preflight(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            node, home, _, _ = self._make_fixture(root)
            clean_env = {k: v for k, v in os.environ.items()
                         if k not in ('OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN',
                                      'CLAUDE_CODE_OAUTH_TOKEN')}
            with patch.dict(os.environ, clean_env, clear=True), \
                 patch('subprocess.run', return_value=subprocess.CompletedProcess([], 1)):
                ok0, hint0 = check_harness_auth('codex', home=home, node=node)
                self.assertFalse(ok0)
                self.assertIn('codex', hint0.lower())

                (home / '.codex').mkdir(parents=True, exist_ok=True)
                (home / '.codex' / 'auth.json').write_text('{"tokens":{"access_token":"tok_ok"}}', encoding='utf-8')
                ok1, _ = check_harness_auth('codex', home=home, node=node)
                self.assertTrue(ok1)

                cl0, cl_hint = check_harness_auth('claude_code', home=home, node=node)
                self.assertFalse(cl0)
                self.assertIn('claude', cl_hint.lower())

                (home / '.claude').mkdir(parents=True, exist_ok=True)
                (home / '.claude' / '.credentials.json').write_text('{"claudeAiOauth":{"accessToken":"sk-ant-oat"}}', encoding='utf-8')
                cl1, _ = check_harness_auth('claude_code', home=home, node=node)
                self.assertTrue(cl1)

    def test_progress_broadcaster_rolling_ticker(self):
        import time
        pushes = []
        pb = ProgressBroadcaster(
            lambda tid, payload, state: pushes.append((tid, json.loads(payload[6:]), state)),
            'ix_roll1',
            min_interval=0.15,
            meta={'auto_effort': True, 'reasoning_effort': 'low'},
        )
        pb.record({'kind': 'accepted', 'label': '对端节点已接收指令', 'detail': ''})
        # Second event inside min_interval becomes dirty and must be flushed by ticker!
        pb.record({'kind': 'session', 'label': '正在启动引擎', 'detail': ''})
        pb.start_ticker()
        try:
            time.sleep(2.1)
        finally:
            pb.close()
        self.assertGreaterEqual(len(pushes), 2)
        latest = pushes[-1][1]
        self.assertTrue(latest.get('auto_effort'))
        self.assertGreaterEqual(len(latest.get('steps', [])), 2)

    def test_executor_and_quick_callsites_preserve_auto_effort_and_multimodal(self):
        from taskd.activity import Activity, execution
        from taskd.executors.codex import _parse_codex_event
        from taskd.quick import QuickResponder
        from taskd.store import Store

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / 'act').mkdir(parents=True, exist_ok=True)
            act = Activity(root / 'act')
            steps = []
            with execution(act, 't-item-upd', 10, on_step=steps.append):
                _parse_codex_event(
                    '{"type":"item.updated","item":{"type":"command_execution","command":"pytest","aggregated_output":"line1\\n3 passed in 0.4s"}}',
                    {},
                )
            self.assertTrue(any('3 passed in 0.4s' in s.get('detail', '') for s in steps))

            # Verify QuickResponder._answer passes images, auto-effort -> 'medium' (with file), and returns .anet_out files
            work_dir = root / 'ws'
            work_dir.mkdir()
            in_root = root / 'inputs'
            store = Store(root / 'state')
            replies = []
            captured_exec = []

            class FakeTransport:
                def get(self, tid):
                    payload = json.dumps({
                        'conversation_id': 'c1',
                        'message': '你好，看下截图',
                        'reasoning_effort': 'auto',
                    }, ensure_ascii=False)
                    return {
                        'id': tid, 'peer': 'bpeer', 'state': 'submitted',
                        'messages': [{'id': 'm1', 'role': 'requester', 'text': '来自用户的直接对话。\n' + payload, 'files': [{'name': 'shot.png'}]}],
                    }

                def pull(self, tid, dest):
                    dest.mkdir(parents=True, exist_ok=True)
                    (dest / 'shot.png').write_bytes(b'\x89PNG\r\n\x1a\nfake')

                def reply(self, tid, text, state, files=None):
                    replies.append((tid, text, state, [Path(f).name for f in (files or [])]))

            class FakeExec:
                name = 'codex'
                accepts_model_selection = True
                caps = {'images': True}

                def run(self, prompt, *, work_dir, timeout, session=None, mode='task', **kwargs):
                    captured_exec.append(kwargs)
                    out_dir = Path(work_dir) / '.anet_out'
                    out_dir.mkdir(exist_ok=True)
                    (out_dir / 'chart.png').write_bytes(b'\x89PNG\r\n\x1a\nout')
                    return ExecResult(True, '已查看截图并生成图表', session_id='s1', duration=0.3,
                                      usage={'input_tokens': 50, 'output_tokens': 10, 'auto_effort': True})

            qr = QuickResponder(FakeExec(), FakeTransport(), store, work_dir, {'anet_root': str(root)}, in_root)
            qr.router.resolve_dispatch = lambda profile_id=None: (qr.executor, None)
            (root / 'state' / 'quick').mkdir(parents=True, exist_ok=True)
            from taskd.store import atomic_json
            import threading
            qr.cancel_events['ix_mm1'] = threading.Event()
            atomic_json(qr._path('ix_mm1'), {'id': 'ix_mm1', 'peer': 'bpeer', 'seen': [], 'replies': 0, 'work_dir': str(work_dir)})
            qr._answer('ix_mm1')

            self.assertEqual(len(captured_exec), 1)
            self.assertEqual(captured_exec[0]['reasoning_effort'], 'medium')
            self.assertEqual([p.name for p in captured_exec[0]['images']], ['shot.png'])
            comp = [r for r in replies if r[2] == 'completed']
            self.assertEqual(len(comp), 1)
            self.assertEqual(comp[0][3], ['chart.png'])
            self.assertIn('"auto_effort":true', comp[0][1])

    def test_multi_workspace_registry_auto_children_and_direct_execution(self):
        from anet_harnesses.workspaces import WorkspaceRegistry
        from anet_harnesses.client_config import Client, Conflict
        from taskd.quick import QuickResponder
        from taskd.store import Store, atomic_json
        from taskd.executors.codex import CodexExecutor
        import threading

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            node, home, ws_default, _ = self._make_fixture(root)

            # Create a parent projects folder with two child repos and one dot-folder
            projects = root / 'Projects'
            proj_alpha = projects / 'alpha-api'
            proj_beta = projects / 'beta-ui'
            proj_hidden = projects / '.cache'
            for p in (proj_alpha, proj_beta, proj_hidden):
                p.mkdir(parents=True)
            (proj_alpha / '.git').mkdir()
            (proj_beta / 'package.json').write_text('{"name":"beta-ui"}\n', encoding='utf-8')

            # Simulate existing selftest.json so Client.workspace MUST NOT mutate taskd/config.json
            (node / 'taskd').mkdir(parents=True, exist_ok=True)
            (node / 'taskd' / 'config.json').write_text(json.dumps({'work_dir': str(ws_default)}) + '\n', encoding='utf-8')
            (node / 'taskd' / 'selftest.json').write_text('{"ok":true,"fingerprint":"sealed"}\n', encoding='utf-8')
            taskd_cfg_before = (node / 'taskd' / 'config.json').read_bytes()

            client = Client({'anet_root': str(node), 'config_home': str(home)})
            # Reject choosing internal .anet data directory
            with self.assertRaises(Conflict):
                client.workspace(str(node / 'client'))

            # Register parent Projects directory with auto_children=True (without replacing default), then update it again to verify atomic overwrite
            client.workspace(str(ws_default), operation='save', name='默认工作区 (ANet)', set_default=True)
            res = client.workspace(str(projects), operation='save', name='所有项目', auto_children=True, set_default=False)
            self.assertEqual((node / 'taskd' / 'config.json').read_bytes(), taskd_cfg_before)
            ws_items = res['workspaces']
            names = {w['name'] for w in ws_items}
            self.assertIn('所有项目', names)
            self.assertIn('所有项目 / alpha-api', names)
            self.assertIn('所有项目 / beta-ui', names)
            self.assertFalse(any('.cache' in n for n in names))

            alpha_item = next(w for w in ws_items if w['name'].endswith('alpha-api'))
            beta_item = next(w for w in ws_items if w['name'].endswith('beta-ui'))
            self.assertTrue(alpha_item.get('auto_discovered'))

            # Verify CodexExecutor defaults to danger-full-access and honors sandbox_override
            ce = CodexExecutor('/bin/echo')
            self.assertEqual(ce.sandbox, 'danger-full-access')
            argv = ce.argv(work_dir=proj_alpha, out_file=root / 'out.txt', sandbox_override='danger-full-access')
            self.assertIn('danger-full-access', argv)
            self.assertNotIn('workspace-write', argv)

            # Verify QuickResponder runs directly inside selected workspace (NOT taskd-work/quick/ix_xxx)
            # and isolates session reuse when switching workspaces!
            store = Store(node / 'taskd' / 'state')
            (node / 'taskd' / 'state' / 'quick').mkdir(parents=True, exist_ok=True)
            exec_runs = []
            replies = []
            current_ws_req = [alpha_item['id']]

            class WsTransport:
                def get(self, tid):
                    payload = json.dumps({
                        'conversation_id': 'conv-ws-switch',
                        'message': '查看当前项目代码',
                        'workspace': current_ws_req[0],
                    }, ensure_ascii=False)
                    return {
                        'id': tid, 'peer': 'bpeer', 'state': 'submitted',
                        'messages': [{'id': f'm-{tid}', 'role': 'requester', 'text': '来自用户的直接对话。\n' + payload}],
                    }
                def reply(self, tid, text, state, files=None):
                    replies.append((tid, text, state))

            class WsExec:
                name = 'codex'
                accepts_model_selection = True
                accepts_sandbox_override = True
                caps = {'resume': True}
                def run(self, prompt, *, work_dir, timeout, session=None, mode='task', **kwargs):
                    exec_runs.append({'work_dir': Path(work_dir).resolve(), 'session': session, 'kwargs': kwargs})
                    return ExecResult(True, 'ok', session_id=session or f'sess-{len(exec_runs)}', duration=0.2)

            qr = QuickResponder(WsExec(), WsTransport(), store, ws_default, {'anet_root': str(node), 'config_home': str(home)}, root / 'inputs')
            qr.router.resolve_dispatch = lambda profile_id=None: (qr.executor, None)

            # Turn 1 in alpha-api
            qr.cancel_events['ix_w1'] = threading.Event()
            atomic_json(qr._path('ix_w1'), {'id': 'ix_w1', 'peer': 'bpeer', 'seen': [], 'replies': 0})
            qr._answer('ix_w1')
            self.assertEqual(exec_runs[0]['work_dir'], proj_alpha.resolve())
            self.assertNotIn('taskd-work', str(exec_runs[0]['work_dir']))
            self.assertEqual(exec_runs[0]['kwargs'].get('sandbox_override'), 'danger-full-access')
            self.assertIsNone(exec_runs[0]['session'])

            # Turn 2 still in alpha-api -> reuses sess-1
            qr.cancel_events['ix_w2'] = threading.Event()
            atomic_json(qr._path('ix_w2'), {'id': 'ix_w2', 'peer': 'bpeer', 'seen': [], 'replies': 0})
            qr._answer('ix_w2')
            self.assertEqual(exec_runs[1]['work_dir'], proj_alpha.resolve())
            self.assertEqual(exec_runs[1]['session'], 'sess-1')

            # Turn 3 switches to beta-ui -> runs directly in beta-ui AND starts fresh session!
            current_ws_req[0] = beta_item['id']
            qr.cancel_events['ix_w3'] = threading.Event()
            atomic_json(qr._path('ix_w3'), {'id': 'ix_w3', 'peer': 'bpeer', 'seen': [], 'replies': 0})
            qr._answer('ix_w3')
            self.assertEqual(exec_runs[2]['work_dir'], proj_beta.resolve())
            self.assertIsNone(exec_runs[2]['session'])

    def test_unified_reused_node_app_sync_and_busy_deferral(self):
        import hashlib
        import importlib.util
        import time
        from taskd import builtin

        ie_path = Path(__file__).resolve().parents[2] / 'windows/installer/install_engine.py'
        spec = importlib.util.spec_from_file_location('install_engine_test', ie_path)
        ie = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ie)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            data = root / 'data'
            node = root / 'anet'
            app = node / 'taskd/app/taskd'
            payload = root / 'payload'
            p_app = payload / 'node/taskd/app/taskd'
            for d in (data, app, p_app):
                d.mkdir(parents=True)

            (app / 'sample.py').write_text('VERSION = 1\n', encoding='utf-8')
            new_bytes = b'VERSION = 2\n'
            (p_app / 'sample.py').write_bytes(new_bytes)

            cfg = {
                'work_dir': str(root),
                'executor': {'type': 'codex', 'sandbox': 'danger-full-access'},
                'requester': {
                    'harness_sources': {
                        'enabled': True,
                        'release_policy': {
                            'package_schema': 'anet-harness-release-closure/2',
                            'package_sha256': '0' * 64,
                            'service_exe_sha256': '1' * 64,
                        },
                    },
                },
            }
            cfg_path = node / 'taskd/config.json'
            cfg_path.write_text(json.dumps(cfg) + '\n', encoding='utf-8')
            old_fp = builtin.fingerprint(cfg, node / 'taskd/app')
            (node / 'taskd/selftest.json').write_text(json.dumps({'ok': True, 'fingerprint': old_fp}) + '\n', encoding='utf-8')

            manifest = {
                'harness_release': {'schema': 'anet-harness-release-closure/2', 'package_sha256': 'f' * 64},
                'files': [{
                    'path': 'node/taskd/app/taskd/sample.py',
                    'bytes': len(new_bytes),
                    'sha256': hashlib.sha256(new_bytes).hexdigest(),
                }],
            }
            receipt = {'release': '0.3.0-preview.16', 'data_root': str(data), 'node_reused': True,
                       'runtime': {'anet_root': str(node), 'node_root': str(node / 'taskd')}}

            # 1. Busy daemon defers upgrade without touching app or selftest
            (node / 'taskd/status.json').write_text(
                json.dumps({'ts': time.time(), 'work': {'counts': {'running': 1, 'queued': 0}}}),
                encoding='utf-8',
            )
            ie.sync_reused_node_app(None, receipt, payload, manifest)
            st_busy = json.loads((data / 'setup-state.json').read_text('utf-8'))
            self.assertEqual(st_busy['state'], 'existing_node_busy_deferred')
            self.assertEqual((app / 'sample.py').read_text('utf-8'), 'VERSION = 1\n')

            # 2. Idle daemon upgrades app atomically, updates package_sha256, preserves selftest fingerprint, and touches reload
            (node / 'taskd/status.json').write_text(
                json.dumps({'ts': time.time(), 'work': {'counts': {'running': 0, 'queued': 0}}}),
                encoding='utf-8',
            )
            with patch.object(ie, 'execute', return_value=''):
                ie.sync_reused_node_app(None, receipt, payload, manifest)
            st_ok = json.loads((data / 'setup-state.json').read_text('utf-8'))
            self.assertEqual(st_ok['state'], 'existing_node_app_upgraded')
            self.assertTrue(st_ok['selftest_preserved'])
            self.assertEqual((app / 'sample.py').read_bytes(), new_bytes)
            self.assertTrue((node / 'taskd/reload').exists())
            new_cfg = json.loads(cfg_path.read_text('utf-8'))
            self.assertEqual(new_cfg['requester']['harness_sources']['release_policy']['package_sha256'], 'f' * 64)
            new_st = json.loads((node / 'taskd/selftest.json').read_text('utf-8'))
            self.assertTrue(new_st['ok'])
            self.assertEqual(new_st['fingerprint'], builtin.fingerprint(new_cfg, node / 'taskd/app'))

            # 3. Subsequent run is idempotent
            ie.sync_reused_node_app(None, receipt, payload, manifest)
            st_cur = json.loads((data / 'setup-state.json').read_text('utf-8'))
            self.assertEqual(st_cur['state'], 'existing_node_app_current')


if __name__ == '__main__':
    unittest.main()
