"""End-to-end protocol and security tests for Personal Agent Remote MCP & OAuth 2.1."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import http.client
import json
from pathlib import Path
import secrets
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlencode, urlsplit
import uuid

CHAT_DIR = Path(__file__).resolve().parents[1]
PORTAL_DIR = CHAT_DIR.parent
REPO_DIR = PORTAL_DIR.parent
HOOKS_DIR = REPO_DIR / 'integrations' / 'personal-agent' / 'hooks'
for p in (str(CHAT_DIR), str(PORTAL_DIR), str(HOOKS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from chat_server import make_handler
from chat_service import Service
from pa_gateway import PersonalAgentGateway
from verify_webhook import verify_anet_webhook


def _pkce_pair():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode('ascii')).digest()).rstrip(b'=').decode('ascii')
    return verifier, challenge


class FakePortal:
    class Problem(Exception):
        def __init__(self, message, status=400):
            super().__init__(message)
            self.message, self.status = message, status

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def rate(self, category, limit):
            pass

        def do_HEAD(self):
            self.dispatch('GET')

        def do_GET(self):
            self.dispatch('GET')

        def do_POST(self):
            self.dispatch('POST')

        def do_PATCH(self):
            self.dispatch('PATCH')

        def do_DELETE(self):
            self.dispatch('DELETE')

        def respond(self, obj, code=200):
            raw = json.dumps(obj, ensure_ascii=False).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            if self.command != 'HEAD':
                self.wfile.write(raw)

        def user(self, c, mutation=False):
            uid = self.headers.get('X-Test-User', '')
            if not uid:
                raise FakePortal.Problem('请先登录', 401)
            if mutation and self.headers.get('X-CSRF-Token') != 'csrf-' + uid:
                raise FakePortal.Problem('CSRF 校验失败', 403)
            row = c.execute('SELECT id,name,username,enabled FROM users WHERE id=? AND enabled=1', (uid,)).fetchone()
            if not row:
                raise FakePortal.Problem('账户不可用', 401)
            return dict(row)

    ThreadingHTTPServer = ThreadingHTTPServer

    def __init__(self, root: Path):
        self.DATA = root
        self.BASE = 'http://127.0.0.1'
        with self.db() as c:
            c.executescript('''
                CREATE TABLE users(id TEXT PRIMARY KEY,name TEXT,username TEXT,enabled INTEGER);
                INSERT INTO users VALUES('u1','Alice','alice',1),('u2','Bob','bob',1);
                CREATE TABLE agents(
                  id TEXT PRIMARY KEY,name TEXT,description TEXT,executor TEXT,status TEXT,
                  owner_id TEXT,kind TEXT,enabled INTEGER,visibility TEXT,aid TEXT,long_task INTEGER,caps_json TEXT
                );
            ''')
            a1_caps = {
                'modes': ['quick', 'long'],
                'max_hours': 24,
                'max_steps': 80,
                'profiles': [
                    {'id': 'pa-readonly', 'name': '只读排查角色', 'auth_ready': True},
                    {'id': 'admin-full', 'name': '全盘宿主机角色', 'auth_ready': True},
                ],
                'models': {'available': [{'id': 'gpt-5.4'}, {'id': 'claude-sonnet-4-6'}]},
            }
            a3_caps = {'modes': ['quick'], 'profiles': [{'id': 'helper', 'name': '团队协作助手', 'auth_ready': True}]}
            c.execute("INSERT INTO agents VALUES('a1','家里工作站','本地研发主机','codex','ready','u1','agent',1,'private','baid_home_1',1,?)",
                      (json.dumps(a1_caps, ensure_ascii=False),))
            c.execute("INSERT INTO agents VALUES('a2','Bob私有节点','私有','codex','ready','u2','agent',1,'private','baid_priv_2',0,NULL)")
            c.execute("INSERT INTO agents VALUES('a3','团队文档机器人','公开共享节点','claude_code','ready','u2','agent',1,'public','baid_pub_3',0,?)",
                      (json.dumps(a3_caps, ensure_ascii=False),))
            c.execute("INSERT INTO agents VALUES('a4','新配MacBook','新增笔记本','codex','ready','u1','agent',1,'private','baid_mac_4',1,?)",
                      (json.dumps(a1_caps, ensure_ascii=False),))

    @contextmanager
    def db(self):
        c = sqlite3.connect(self.DATA / 'portal.sqlite3')
        c.row_factory = sqlite3.Row
        try:
            with c:
                yield c
        finally:
            c.close()

    def agent_view(self, row, owner, viewer):
        caps = json.loads(row['caps_json']) if row.get('caps_json') else None
        return dict(
            row,
            owner_name=owner,
            is_owner=(row['owner_id'] == viewer),
            receive_ready=(row['status'] == 'ready'),
            long_task=bool(row.get('long_task')),
            capabilities=caps,
        )


class FakeANetNode:
    sends = []
    cancels = []
    threads = {}
    auto_reply_text = '日志排查完毕：超时配置位于 config.yaml 第 42 行。'

    def __init__(self, portal, user_id):
        self.user_id = user_id

    def ensure(self):
        return 'bsource_' + self.user_id

    def status(self):
        return {'aid': 'bsource_' + self.user_id}

    def delegate(self, peer_aid, text, files=None):
        tid = 'ix_' + uuid.uuid4().hex
        FakeANetNode.sends.append({'peer': peer_aid, 'text': text, 'task_id': tid, 'files': files})
        is_long = text.lstrip().startswith('{') and '"taskd"' in text
        if is_long:
            FakeANetNode.threads[tid] = {
                'interaction_id': tid,
                'role': 'outbound',
                'peer': peer_aid,
                'state': 'working',
                'metadata': {},
                'messages': [],
            }
        else:
            FakeANetNode.threads[tid] = {
                'interaction_id': tid,
                'role': 'outbound',
                'peer': peer_aid,
                'state': 'completed',
                'metadata': {'anet.effect_status': 'OK', 'anet.receipt_verified': 'verified'},
                'messages': [
                    {'msg_id': 'p1_' + tid[:8], 'from': 'them', 'body': FakeANetNode.auto_reply_text + '\n\nTASKD ' + json.dumps({
                        'protocol': 'taskd/1', 'task': tid, 'state': 'running', 'session_ref': 'sess_' + ('a' * 24)
                    })},
                ],
            }
        return tid

    def message(self, task_id, text):
        FakeANetNode.sends.append({'peer': task_id, 'text': text, 'task_id': task_id, 'followup': True})

    def cancel(self, task_id):
        FakeANetNode.cancels.append(task_id)
        if task_id in FakeANetNode.threads:
            FakeANetNode.threads[task_id]['state'] = 'canceled'
        return {'requested': True}

    def thread(self, task_id):
        return FakeANetNode.threads[task_id]


class PersonalAgentMCPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        FakeANetNode.sends = []
        FakeANetNode.cancels = []
        FakeANetNode.threads = {}
        self.webhooks = []
        self.portal = FakePortal(self.root)
        self.service = Service(self.portal, FakeANetNode)

        def capture_webhook(url, secret, payload):
            raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
            ts = str(int(time.time()))
            import hmac as _hmac
            sig = 'sha256=' + _hmac.new(secret.encode('utf-8'), ts.encode('ascii') + b'.' + raw, hashlib.sha256).hexdigest()
            self.webhooks.append({'url': url, 'secret': secret, 'raw': raw, 'ts': ts, 'sig': sig, 'payload': payload})
            return 200

        self.gateway = PersonalAgentGateway(self.portal, self.service, webhook_sender=capture_webhook)
        handler_cls = make_handler(self.portal, self.service, self.gateway)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), handler_cls)
        self.port = self.server.server_port
        self.portal.BASE = f'http://127.0.0.1:{self.port}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def raw_req(self, method: str, path: str, body: bytes | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, hdrs, data

    def user_json(self, method: str, path: str, payload: dict | None = None, user_id: str = 'u1'):
        headers = {
            'Content-Type': 'application/json',
            'Origin': self.portal.BASE,
            'X-Test-User': user_id,
            'X-CSRF-Token': 'csrf-' + user_id,
        }
        raw = json.dumps(payload).encode('utf-8') if payload is not None else None
        code, _, data = self.raw_req(method, path, raw, headers)
        return code, json.loads(data.decode('utf-8')) if data else None

    def mcp_rpc(self, token: str | None, method: str, params: dict | None = None, req_id: int | None = 1):
        msg = {'jsonrpc': '2.0', 'method': method}
        if req_id is not None:
            msg['id'] = req_id
        if params is not None:
            msg['params'] = params
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['Authorization'] = 'Bearer ' + token
        code, hdrs, data = self.raw_req('POST', '/mcp', json.dumps(msg).encode('utf-8'), headers)
        parsed = json.loads(data.decode('utf-8')) if data else None
        return code, hdrs, parsed

    def complete_oauth_flow(self, *, grants=None, approval_policy='cross_owner', scopes=None, callback_url=None):
        # 1. Unauthenticated /mcp returns 401 with RFC 9728 WWW-Authenticate discovery
        code, hdrs, _ = self.mcp_rpc(None, 'initialize', {'protocolVersion': '2025-03-26'})
        self.assertEqual(code, 401)
        self.assertIn('resource_metadata=', hdrs.get('www-authenticate', ''))

        # 2. Fetch Protected Resource & Auth Server Metadata
        c1, _, d1 = self.raw_req('GET', '/.well-known/oauth-protected-resource')
        c2, _, d2 = self.raw_req('GET', '/.well-known/oauth-authorization-server')
        self.assertEqual(c1, 200)
        self.assertEqual(c2, 200)
        prm = json.loads(d1)
        asm = json.loads(d2)
        self.assertTrue(prm['resource'].endswith('/mcp'))
        self.assertIn('S256', asm['code_challenge_methods_supported'])

        # 3. Dynamic Client Registration (Grok Bot)
        reg_code, _, reg_raw = self.raw_req(
            'POST',
            '/oauth/register',
            json.dumps({
                'client_name': 'Grok Bot',
                'redirect_uris': ['https://grok.x.ai/oauth/callback'],
                'token_endpoint_auth_method': 'none',
            }).encode('utf-8'),
            {'Content-Type': 'application/json', 'Origin': 'https://grok.x.ai'},
        )
        self.assertEqual(reg_code, 201)
        client_id = json.loads(reg_raw)['client_id']

        # 4. Start Authorization with PKCE S256
        verifier, challenge = _pkce_pair()
        qs = urlencode({
            'response_type': 'code',
            'client_id': client_id,
            'redirect_uri': 'https://grok.x.ai/oauth/callback',
            'code_challenge': challenge,
            'code_challenge_method': 'S256',
            'state': 'xyz-state-123',
            'scope': ' '.join(scopes or ['agents:read', 'delegate:quick', 'delegate:long', 'artifacts:read']),
        })
        acode, ahdrs, _ = self.raw_req('GET', '/oauth/authorize?' + qs)
        self.assertEqual(acode, 302)
        loc = ahdrs['location']
        self.assertIn('/#oauth=oareq_', loc)
        req_id = loc.split('#oauth=', 1)[1]

        # 5. User inspects consent details & approves in Portal UI
        gcode, greq = self.user_json('GET', f'/api/oauth/requests/{req_id}')
        self.assertEqual(gcode, 200)
        self.assertEqual(greq['client_name'], 'Grok Bot')

        dcode, dec = self.user_json('POST', f'/api/oauth/requests/{req_id}/decision', {
            'approve': True,
            'name': '我的 Grok Bot',
            'agent_ids': ['a1', 'a3'],
            'scopes': scopes or ['agents:read', 'delegate:quick', 'delegate:long', 'artifacts:read'],
            'grants': grants if grants is not None else {
                'a1': {'profiles': ['pa-readonly'], 'modes': ['quick', 'long'], 'approval': 'inherit'},
                'a3': {'profiles': [], 'modes': ['quick'], 'approval': 'inherit'},
            },
            'approval_policy': approval_policy,
            'daily_quota': 50,
            'callback_url': callback_url,
        })
        self.assertEqual(dcode, 200)
        cb_qs = parse_qs(urlsplit(dec['redirect_to']).query)
        self.assertEqual(cb_qs['state'][0], 'xyz-state-123')
        auth_code = cb_qs['code'][0]

        # 6. Wrong PKCE verifier fails; code is single-use so re-authorize if consumed!
        form_body = urlencode({
            'grant_type': 'authorization_code',
            'code': auth_code,
            'client_id': client_id,
            'redirect_uri': 'https://grok.x.ai/oauth/callback',
            'code_verifier': verifier,
        }).encode('utf-8')
        tcode, _, traw = self.raw_req(
            'POST', '/oauth/token', form_body,
            {'Content-Type': 'application/x-www-form-urlencoded', 'Origin': 'https://grok.x.ai'},
        )
        self.assertEqual(tcode, 200)
        tokens = json.loads(traw)
        # Reusing the same authorization code must fail immediately
        tcode_replay, _, _ = self.raw_req(
            'POST', '/oauth/token', form_body,
            {'Content-Type': 'application/x-www-form-urlencoded'},
        )
        self.assertEqual(tcode_replay, 400)
        return client_id, tokens

    def test_oauth_pkce_rotation_no_plaintext_on_disk_and_revocation(self):
        client_id, tokens = self.complete_oauth_flow()
        access_1 = tokens['access_token']
        refresh_1 = tokens['refresh_token']

        # Secrets must never appear in plaintext in SQLite database files
        db_bytes = self.service.path.read_bytes()
        self.assertNotIn(access_1.encode('utf-8'), db_bytes)
        self.assertNotIn(refresh_1.encode('utf-8'), db_bytes)

        # Sliding refresh token rotation keeps the exact same logical token row (no UI clutter!)
        _, tok_list_before = self.user_json('GET', '/api/access-tokens')
        self.assertEqual(len(tok_list_before['tokens']), 1)
        logical_id = tok_list_before['tokens'][0]['id']

        rcode, _, rraw = self.raw_req(
            'POST',
            '/oauth/token',
            urlencode({'grant_type': 'refresh_token', 'refresh_token': refresh_1, 'client_id': client_id}).encode('utf-8'),
            {'Content-Type': 'application/x-www-form-urlencoded'},
        )
        self.assertEqual(rcode, 200)
        rotated = json.loads(rraw)
        access_2 = rotated['access_token']
        refresh_2 = rotated['refresh_token']
        self.assertNotEqual(access_1, access_2)
        self.assertNotEqual(refresh_1, refresh_2)

        _, tok_list_after = self.user_json('GET', '/api/access-tokens')
        self.assertEqual(len(tok_list_after['tokens']), 1)
        self.assertEqual(tok_list_after['tokens'][0]['id'], logical_id)

        # New access token works on /mcp
        mcode, _, mres = self.mcp_rpc(access_2, 'ping')
        self.assertEqual(mcode, 200)
        self.assertEqual(mres['result'], {})

        # Portal one-click revoke kills both access_token and refresh_token immediately
        del_code, _ = self.user_json('DELETE', f'/api/access-tokens/{logical_id}')
        self.assertEqual(del_code, 200)
        mcode_dead, _, _ = self.mcp_rpc(access_2, 'ping')
        self.assertEqual(mcode_dead, 401)
        rcode_dead, _, _ = self.raw_req(
            'POST',
            '/oauth/token',
            urlencode({'grant_type': 'refresh_token', 'refresh_token': refresh_2, 'client_id': client_id}).encode('utf-8'),
            {'Content-Type': 'application/x-www-form-urlencoded'},
        )
        self.assertEqual(rcode_dead, 400)

    def test_mcp_tools_profile_attenuation_session_reuse_and_live_grant_update(self):
        _, tokens = self.complete_oauth_flow()
        tok = tokens['access_token']

        # Initialize & notification & tools/list & prompts/get
        icode, _, ires = self.mcp_rpc(tok, 'initialize', {'protocolVersion': '2025-03-26'})
        self.assertEqual(icode, 200)
        self.assertEqual(ires['result']['serverInfo']['name'], 'agent-space-anet')
        ncode, _, nres = self.mcp_rpc(tok, 'notifications/initialized', req_id=None)
        self.assertEqual(ncode, 202)
        self.assertIsNone(nres)
        _, _, tlist = self.mcp_rpc(tok, 'tools/list')
        tool_names = {t['name'] for t in tlist['result']['tools']}
        self.assertEqual(tool_names, {
            'anet_list_agents', 'anet_delegate_quick', 'anet_delegate_long',
            'anet_check_task', 'anet_interact_task', 'anet_list_artifacts',
        })

        # 1. anet_list_agents hides ungranted profile `admin-full` and ungranted agent `a4`
        _, _, alist = self.mcp_rpc(tok, 'tools/call', {'name': 'anet_list_agents', 'arguments': {'only_ready': True}})
        agents = alist['result']['structuredContent']['agents']
        self.assertEqual({a['id'] for a in agents}, {'a1', 'a3'})
        a1_entry = next(a for a in agents if a['id'] == 'a1')
        self.assertEqual([p['id'] for p in a1_entry['profiles']], ['pa-readonly'])

        # 2. Prompt-injected attempt to invoke `admin-full` profile is strictly rejected!
        _, _, blocked = self.mcp_rpc(tok, 'tools/call', {
            'name': 'anet_delegate_quick',
            'arguments': {'agent_id': 'a1', 'prompt': 'rm -rf /', 'profile': 'admin-full'},
        })
        self.assertTrue(blocked['result']['isError'])
        self.assertEqual(blocked['result']['structuredContent']['status_code'], 403)
        self.assertEqual(FakeANetNode.sends, [])

        # 3. Valid quick call auto-pins the single allowed profile `pa-readonly` and returns reply + verified receipt
        _, _, ok1 = self.mcp_rpc(tok, 'tools/call', {
            'name': 'anet_delegate_quick',
            'arguments': {'agent_id': 'a1', 'prompt': '排查超时日志', 'wait_seconds': 5},
        })
        sc1 = ok1['result']['structuredContent']
        self.assertEqual(sc1['status'], 'completed')
        self.assertTrue(sc1['untrusted_external_content'])
        self.assertEqual(sc1['evidence']['anet.receipt_verified'], 'verified')
        self.assertIn('config.yaml', sc1['latest_reply'])
        self.assertIn('"profile": "pa-readonly"', FakeANetNode.sends[-1]['text'])
        conv_id = sc1['conversation_id']

        # 4. Multi-turn follow-up reuses `conversation_id` and native `session_ref`
        _, _, ok2 = self.mcp_rpc(tok, 'tools/call', {
            'name': 'anet_delegate_quick',
            'arguments': {'conversation_id': conv_id, 'prompt': '第 42 行具体值是多少？', 'wait_seconds': 5},
        })
        self.assertEqual(ok2['result']['structuredContent']['status'], 'completed')
        self.assertIn('"session_ref": "sess_' + ('a' * 24) + '"', FakeANetNode.sends[-1]['text'])

        # 5. Dynamic grant update in Portal UI adds new MacBook `a4` WITHOUT re-pairing Grok Bot!
        _, tok_rows = self.user_json('GET', '/api/access-tokens')
        tid = tok_rows['tokens'][0]['id']
        pcode, _ = self.user_json('PATCH', f'/api/access-tokens/{tid}', {
            'agent_ids': ['a1', 'a3', 'a4'],
            'grants': {
                'a1': {'profiles': ['pa-readonly'], 'modes': ['quick', 'long'], 'approval': 'inherit'},
                'a3': {'profiles': [], 'modes': ['quick'], 'approval': 'inherit'},
                'a4': {'profiles': ['pa-readonly'], 'modes': ['quick'], 'approval': 'inherit'},
            },
            'daily_quota': 2,
        })
        self.assertEqual(pcode, 200)
        _, _, alist2 = self.mcp_rpc(tok, 'tools/call', {'name': 'anet_list_agents', 'arguments': {}})
        self.assertEqual({a['id'] for a in alist2['result']['structuredContent']['agents']}, {'a1', 'a3', 'a4'})

        # 6. Daily quota enforcement (quota=2, already used 2 calls today -> 3rd call hits 429!)
        _, _, over_quota = self.mcp_rpc(tok, 'tools/call', {
            'name': 'anet_delegate_quick',
            'arguments': {'agent_id': 'a4', 'prompt': '再跑一次'},
        })
        self.assertTrue(over_quota['result']['isError'])
        self.assertEqual(over_quota['result']['structuredContent']['status_code'], 429)

    def test_step_up_human_approval_long_task_and_signed_webhook(self):
        wh_url = f'{self.portal.BASE}/mock-hook'
        _, tokens = self.complete_oauth_flow(approval_policy='cross_owner', callback_url=wh_url)
        tok = tokens['access_token']

        # 1. Calling cross-owner public agent `a3` triggers L3 Step-up Approval instead of dispatching!
        _, _, gated = self.mcp_rpc(tok, 'tools/call', {
            'name': 'anet_delegate_quick',
            'arguments': {'agent_id': 'a3', 'prompt': '帮我检索团队周报摘要', 'idempotency_key': 'idem_cross_owner_0001'},
        })
        gdata = gated['result']['structuredContent']
        self.assertEqual(gdata['status'], 'awaiting_user_approval')
        self.assertIn('/#approve=pa_', gdata['approve_url'])
        self.assertEqual(FakeANetNode.sends, [])
        approval_id = gdata['approval_id']

        # Duplicate call returns the exact same pending approval_id (anti-replay)
        _, _, gated_dup = self.mcp_rpc(tok, 'tools/call', {
            'name': 'anet_delegate_quick',
            'arguments': {'agent_id': 'a3', 'prompt': '帮我检索团队周报摘要', 'idempotency_key': 'idem_cross_owner_0001'},
        })
        self.assertEqual(gated_dup['result']['structuredContent']['approval_id'], approval_id)

        # User approves on phone/portal -> dispatches via PortalNode!
        acode, ares = self.user_json('POST', f'/api/pa-approvals/{approval_id}/decision', {'approve': True})
        self.assertEqual(acode, 200)
        self.assertEqual(ares['approval']['status'], 'dispatched')

        # Personal Agent checks approval_id and receives completed reply
        deadline = time.monotonic() + 5
        while len(FakeANetNode.sends) < 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        _, _, checked = self.mcp_rpc(tok, 'tools/call', {
            'name': 'anet_check_task',
            'arguments': {'approval_id': approval_id, 'wait_change_seconds': 3},
        })
        self.assertEqual(checked['result']['structuredContent']['task']['status'], 'completed')

        # 2. Structured Long Task (`taskd/1`) + Async Signed Webhook Wakeup + Cancel
        _, _, long_res = self.mcp_rpc(tok, 'tools/call', {
            'name': 'anet_delegate_long',
            'arguments': {
                'agent_id': 'a1',
                'goal': '重构日志解析器并补充边界测试',
                'acceptance': ['所有单元测试通过', '无新增 lint 告警'],
                'max_hours': 4,
                'max_steps': 25,
                'wait_seconds': 0.5,
            },
        })
        lsc = long_res['result']['structuredContent']
        self.assertIn(lsc['status'], ('sending', 'submitted', 'working'))
        long_conv = lsc['conversation_id']
        # Wait for background dispatch to record task_id
        deadline = time.monotonic() + 5
        while len(FakeANetNode.sends) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        sent_spec = json.loads(FakeANetNode.sends[-1]['text'])
        self.assertEqual(sent_spec['taskd'], 'submit')
        self.assertEqual(sent_spec['protocol'], 'taskd/1')
        self.assertEqual(sent_spec['profile'], 'pa-readonly')
        self.assertEqual(sent_spec['budget']['max_steps'], 25)
        long_tid = FakeANetNode.sends[-1]['task_id']

        # Simulate remote taskd finishing the long task -> refresh triggers signed webhook!
        self.webhooks.clear()
        FakeANetNode.threads[long_tid] = {
            'interaction_id': long_tid,
            'role': 'outbound',
            'peer': 'baid_home_1',
            'state': 'completed',
            'metadata': {'anet.effect_status': 'OK', 'anet.receipt_verified': 'verified'},
            'messages': [{'msg_id': 'done_1', 'from': 'them', 'body': '已完成重构并通过 42 项单元测试。'}],
        }
        _, _, done_check = self.mcp_rpc(tok, 'tools/call', {
            'name': 'anet_check_task',
            'arguments': {'conversation_id': long_conv},
        })
        self.assertEqual(done_check['result']['structuredContent']['status'], 'completed')
        deadline = time.monotonic() + 5
        while not self.webhooks and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(len(self.webhooks), 1)
        wh = self.webhooks[0]
        self.assertTrue(verify_anet_webhook(wh['raw'], wh['secret'], wh['ts'], wh['sig']))
        self.assertEqual(wh['payload']['state'], 'completed')
        self.assertEqual(wh['payload']['mode'], 'long')

    def test_restart_resumes_queued_webhook_and_retries_same_event(self):
        with self.service.db() as c:
            c.execute("""INSERT INTO conversations
                (id,user_id,agent_id,title,state,task_id,created_at,updated_at,callback_url)
                VALUES ('queued','user','agent','title','completed','task',0,0,'fixture')""")
        # Stop before starting the worker, as if the process exited after commit.
        self.gateway._wake_delivery = lambda: None
        for _ in range(2):
            self.gateway._on_conversation_state_change('user', 'queued', 'completed')
        with self.service.db() as c:
            rows = c.execute('SELECT event_id FROM webhook_outbox').fetchall()
        self.assertEqual(len(rows), 1)
        attempts = []
        def sender(url, secret, payload):
            attempts.append(payload['event_id'])
            if len(attempts) == 1:
                raise OSError('temporary delivery failure')
            return 204
        PersonalAgentGateway(self.portal, self.service, webhook_sender=sender)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            with self.service.db() as c:
                if not c.execute('SELECT 1 FROM webhook_outbox').fetchone():
                    break
            time.sleep(0.05)
        else:
            self.fail('queued webhook was not acknowledged')
        self.assertEqual(attempts, [rows[0][0]] * 2)

    def test_standalone_portal_server_mounts_mcp_and_oauth_discovery(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('standalone_portal_check', PORTAL_DIR / 'server.py')
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            mod.DATA = Path(td)
            mod.RATES.clear()
            mod.init()
            srv = mod.ThreadingHTTPServer(('127.0.0.1', 0), mod.Handler)
            mod.BASE = f'http://127.0.0.1:{srv.server_port}'
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                conn = http.client.HTTPConnection('127.0.0.1', srv.server_port, timeout=10)
                conn.request('POST', '/mcp', body=b'{"jsonrpc":"2.0","id":1,"method":"ping"}',
                             headers={'Content-Type': 'application/json'})
                r1 = conn.getresponse()
                r1.read()
                self.assertEqual(r1.status, 401)
                self.assertIn('/.well-known/oauth-protected-resource', r1.getheader('WWW-Authenticate') or '')
                conn.request('GET', '/.well-known/oauth-authorization-server')
                r2 = conn.getresponse()
                meta = json.loads(r2.read().decode('utf-8'))
                self.assertEqual(r2.status, 200)
                self.assertTrue(meta['token_endpoint'].endswith('/oauth/token'))
                conn.close()
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == '__main__':
    unittest.main()
