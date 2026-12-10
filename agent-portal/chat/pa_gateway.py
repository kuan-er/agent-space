"""Personal Agent OAuth 2.1, Capability Grants, Step-up Approval, and Async Webhooks.

Designed for always-on cloud personal agents (OpenAI Dots, xAI Grok Bot, etc.)
connecting to Agent Space via Remote Streamable HTTP MCP (`/mcp`).
Zero third-party dependencies; all credentials stored only as SHA-256 digests.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import socket
import time
import threading
import urllib.parse
import urllib.request
import uuid

from chat_service import APPROVAL_POLICIES, SCOPES, ChatError, _normalize_grants, _scope_allows

DEFAULT_OAUTH_SCOPES = ['agents:read', 'delegate:quick', 'delegate:long', 'artifacts:read']
SUPPORTED_OAUTH_SCOPES = ['agents:read', 'delegate:quick', 'delegate:long', 'artifacts:read', 'chat:read', 'chat:write']
ACCESS_TOKEN_TTL = 3600
REFRESH_SLIDING_DAYS = 90
AUTH_CODE_TTL = 300
AUTH_REQ_TTL = 900
APPROVAL_TTL = 86400
ROTATION_GRACE_SECONDS = 30
NOTIFY_STATES = frozenset({'completed', 'failed', 'input-required', 'auth-required', 'canceled', 'cancelled', 'unverified'})
PKCE_VERIFIER_RE = re.compile(r'^[A-Za-z0-9._~-]{43,128}$')
PKCE_CHALLENGE_RE = re.compile(r'^[A-Za-z0-9_-]{43,128}$')


class OAuthError(Exception):
    def __init__(self, error: str, description: str, status: int = 400):
        super().__init__(description)
        self.error = error
        self.description = description
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise RuntimeError('webhook redirect blocked')


def _b64url_sha256(text: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(text.encode('ascii')).digest()).rstrip(b'=').decode('ascii')


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _is_local_base(base_url: str) -> bool:
    return str(base_url or '').startswith(('http://127.0.0.1', 'http://localhost'))


def _validate_redirect_uri(uri: str) -> str:
    if not isinstance(uri, str) or not 1 <= len(uri.strip()) <= 512:
        raise OAuthError('invalid_redirect_uri', 'redirect_uri 长度或格式无效。')
    u = uri.strip()
    parsed = urllib.parse.urlsplit(u)
    if parsed.fragment or parsed.username or parsed.password or not parsed.netloc:
        raise OAuthError('invalid_redirect_uri', 'redirect_uri 不能包含锚点或内嵌凭据。')
    host = (parsed.hostname or '').lower()
    if parsed.scheme == 'https':
        return u
    # RFC 8252 loopback redirect for desktop / CLI MCP hosts (e.g. Grok CLI / Desktop)
    if parsed.scheme == 'http' and host in ('127.0.0.1', 'localhost', '::1'):
        return u
    raise OAuthError('invalid_redirect_uri', 'redirect_uri 必须使用 HTTPS 或本机回环地址。')


def _check_public_webhook_target(url: str, allow_loopback: bool) -> None:
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname
    if not host:
        raise ValueError('missing hostname')
    port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    if not infos:
        raise ValueError('dns empty')
    for info in infos:
        ip_obj = ipaddress.ip_address(info[4][0])
        if allow_loopback and ip_obj.is_loopback:
            continue
        if (ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local
                or ip_obj.is_multicast or ip_obj.is_reserved or ip_obj.is_unspecified):
            raise ValueError('blocked non-public webhook address')


class PersonalAgentGateway:
    def __init__(self, portal, service, webhook_sender=None):
        self.p = portal
        self.s = service
        self.webhook_sender = webhook_sender or self._send_http_webhook
        with self.s.db() as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS webhook_outbox(
                  event_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, payload TEXT NOT NULL,
                  attempts INTEGER NOT NULL DEFAULT 0, due INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS webhook_due ON webhook_outbox(due);
                CREATE TRIGGER IF NOT EXISTS webhook_conversation_deleted AFTER DELETE ON conversations
                BEGIN DELETE FROM webhook_outbox WHERE conversation_id=OLD.id; END;
                CREATE TABLE IF NOT EXISTS oauth_clients(
                  client_id TEXT PRIMARY KEY,
                  client_name TEXT NOT NULL,
                  redirect_uris TEXT NOT NULL,
                  auth_method TEXT NOT NULL,
                  secret_digest TEXT,
                  created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS oauth_requests(
                  id TEXT PRIMARY KEY,
                  client_id TEXT NOT NULL,
                  client_name TEXT NOT NULL,
                  redirect_uri TEXT NOT NULL,
                  state TEXT,
                  scope TEXT NOT NULL,
                  code_challenge TEXT NOT NULL,
                  code_challenge_method TEXT NOT NULL,
                  resource TEXT,
                  created_at INTEGER NOT NULL,
                  expires_at INTEGER NOT NULL,
                  decided INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS oauth_codes(
                  digest TEXT PRIMARY KEY,
                  user_id TEXT NOT NULL,
                  client_id TEXT NOT NULL,
                  client_name TEXT NOT NULL,
                  redirect_uri TEXT NOT NULL,
                  code_challenge TEXT NOT NULL,
                  code_challenge_method TEXT NOT NULL,
                  token_name TEXT NOT NULL,
                  agent_ids TEXT NOT NULL,
                  scopes TEXT NOT NULL,
                  grants TEXT NOT NULL,
                  approval_policy TEXT NOT NULL,
                  daily_quota INTEGER NOT NULL,
                  callback_url TEXT,
                  expires_at INTEGER NOT NULL,
                  used_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS oauth_refresh_tokens(
                  digest TEXT PRIMARY KEY,
                  token_id TEXT NOT NULL,
                  client_id TEXT NOT NULL,
                  user_id TEXT NOT NULL,
                  expires_at INTEGER NOT NULL,
                  previous_digest TEXT,
                  previous_until INTEGER
                );
                CREATE TABLE IF NOT EXISTS pa_approvals(
                  id TEXT PRIMARY KEY,
                  user_id TEXT NOT NULL,
                  token_id TEXT NOT NULL,
                  caller_label TEXT NOT NULL,
                  agent_id TEXT NOT NULL,
                  agent_name TEXT NOT NULL,
                  conversation_id TEXT,
                  mode TEXT NOT NULL,
                  request_json TEXT NOT NULL,
                  idempotency_key TEXT NOT NULL,
                  payload_sha256 TEXT NOT NULL,
                  reason TEXT NOT NULL,
                  status TEXT NOT NULL,
                  result_conversation_id TEXT,
                  result_message_id TEXT,
                  error_text TEXT,
                  created_at INTEGER NOT NULL,
                  expires_at INTEGER NOT NULL,
                  decided_at INTEGER
                );
                CREATE INDEX IF NOT EXISTS pa_approvals_user ON pa_approvals(user_id,created_at DESC);
            ''')
        self._worker_lock = threading.Lock()
        self._worker_active = False
        self._wake = threading.Event()
        self.s.on_state_change = self._on_conversation_state_change
        with self.s.db() as c:
            pending = c.execute('SELECT 1 FROM webhook_outbox LIMIT 1').fetchone()
        if pending:
            self._wake_delivery()

    def base_url(self, request_host: str | None = None) -> str:
        configured = str(getattr(self.p, 'BASE', '') or '').rstrip('/')
        if configured:
            return configured
        if request_host:
            return 'http://' + request_host.strip()
        return 'http://127.0.0.1:8890'

    # ------------------------------------------------------------------ OAuth 2.1 Discovery & DCR

    def protected_resource_metadata(self, base: str | None = None) -> dict:
        b = self.base_url(base)
        return {
            'resource': b + '/mcp',
            'authorization_servers': [b],
            'bearer_methods_supported': ['header'],
            'scopes_supported': SUPPORTED_OAUTH_SCOPES,
            'resource_documentation': b + '/docs/anet-api-v1.txt',
        }

    def auth_server_metadata(self, base: str | None = None) -> dict:
        b = self.base_url(base)
        return {
            'issuer': b,
            'authorization_endpoint': b + '/oauth/authorize',
            'token_endpoint': b + '/oauth/token',
            'registration_endpoint': b + '/oauth/register',
            'revocation_endpoint': b + '/oauth/revoke',
            'response_types_supported': ['code'],
            'grant_types_supported': ['authorization_code', 'refresh_token'],
            'token_endpoint_auth_methods_supported': ['none', 'client_secret_post'],
            'code_challenge_methods_supported': ['S256'],
            'scopes_supported': SUPPORTED_OAUTH_SCOPES,
            'client_id_metadata_document_supported': True,
        }

    def register_client(self, data: dict) -> dict:
        if not isinstance(data, dict):
            raise OAuthError('invalid_client_metadata', '客户端注册请求必须为 JSON 对象。')
        raw_name = str(data.get('client_name') or 'Personal Agent').strip()
        client_name = raw_name[:60] or 'Personal Agent'
        raw_uris = data.get('redirect_uris')
        if not isinstance(raw_uris, list) or not 1 <= len(raw_uris) <= 10:
            raise OAuthError('invalid_redirect_uri', '请提供 1–10 个有效的 redirect_uris。')
        uris = list(dict.fromkeys(_validate_redirect_uri(u) for u in raw_uris))
        auth_method = str(data.get('token_endpoint_auth_method') or 'none').strip()
        if auth_method not in ('none', 'client_secret_post'):
            auth_method = 'none'
        now = int(time.time())
        client_id = 'pa_' + secrets.token_urlsafe(18)
        raw_secret = ('pasec_' + secrets.token_urlsafe(28)) if auth_method == 'client_secret_post' else None
        secret_digest = _sha256(raw_secret) if raw_secret else None
        with self.s.db() as c:
            c.execute('DELETE FROM oauth_requests WHERE expires_at<?', (now - 3600,))
            c.execute(
                'INSERT INTO oauth_clients VALUES(?,?,?,?,?,?)',
                (client_id, client_name, json.dumps(uris), auth_method, secret_digest, now),
            )
        resp = {
            'client_id': client_id,
            'client_name': client_name,
            'redirect_uris': uris,
            'grant_types': ['authorization_code', 'refresh_token'],
            'response_types': ['code'],
            'token_endpoint_auth_method': auth_method,
            'client_id_issued_at': now,
        }
        if raw_secret:
            resp['client_secret'] = raw_secret
            resp['client_secret_expires_at'] = 0
        return resp

    def _resolve_client(self, client_id: str, redirect_uri: str) -> dict:
        if not isinstance(client_id, str) or not 3 <= len(client_id) <= 200:
            raise OAuthError('invalid_client', 'client_id 无效。')
        validated_redirect = _validate_redirect_uri(redirect_uri)
        with self.s.db() as c:
            row = c.execute('SELECT * FROM oauth_clients WHERE client_id=?', (client_id,)).fetchone()
        if row:
            uris = json.loads(row['redirect_uris'])
            if validated_redirect not in uris:
                raise OAuthError('invalid_redirect_uri', 'redirect_uri 与客户端注册地址不匹配。')
            return dict(row)
        # Support URL-based Client ID Metadata Documents (CIMD) used by MCP OAuth 2.1 hosts:
        # when client_id is an https:// URL on the same origin as redirect_uri, accept as public PKCE client.
        if client_id.startswith('https://'):
            cid_u = urllib.parse.urlsplit(client_id)
            red_u = urllib.parse.urlsplit(validated_redirect)
            if cid_u.netloc and (cid_u.netloc == red_u.netloc or red_u.hostname in ('127.0.0.1', 'localhost')):
                label = cid_u.hostname or 'Personal Agent'
                return {
                    'client_id': client_id,
                    'client_name': label[:60],
                    'redirect_uris': json.dumps([validated_redirect]),
                    'auth_method': 'none',
                    'secret_digest': None,
                }
        raise OAuthError('invalid_client', '未知的客户端编号，请先通过 /oauth/register 注册。')

    def start_authorization(self, query: dict) -> str:
        """Validate GET /oauth/authorize parameters and create a short-lived consent request ID."""
        def _first(key: str, default: str = '') -> str:
            val = query.get(key)
            if isinstance(val, list):
                return str(val[0]) if val else default
            return str(val) if val is not None else default

        response_type = _first('response_type')
        if response_type != 'code':
            raise OAuthError('unsupported_response_type', '仅支持 response_type=code。')
        client_id = _first('client_id').strip()
        redirect_uri = _first('redirect_uri').strip()
        client = self._resolve_client(client_id, redirect_uri)
        challenge = _first('code_challenge').strip()
        method = _first('code_challenge_method', 'S256').strip()
        if method != 'S256' or not PKCE_CHALLENGE_RE.fullmatch(challenge):
            raise OAuthError('invalid_request', '必须提供有效的 PKCE S256 code_challenge。')
        raw_scope = _first('scope').strip()
        scopes = [s for s in raw_scope.split() if s in SCOPES] if raw_scope else list(DEFAULT_OAUTH_SCOPES)
        if not scopes:
            scopes = list(DEFAULT_OAUTH_SCOPES)
        state = _first('state')[:512]
        resource = _first('resource')[:512]
        req_id = 'oareq_' + secrets.token_urlsafe(20)
        now = int(time.time())
        with self.s.db() as c:
            c.execute('DELETE FROM oauth_requests WHERE expires_at<?', (now,))
            c.execute(
                'INSERT INTO oauth_requests VALUES(?,?,?,?,?,?,?,?,?,?,?,0)',
                (req_id, client['client_id'], client['client_name'], redirect_uri, state,
                 ' '.join(dict.fromkeys(scopes)), challenge, 'S256', resource, now, now + AUTH_REQ_TTL),
            )
        return req_id

    def get_authorization_request(self, user_id: str, req_id: str) -> dict:
        self.s.user(user_id)
        if not isinstance(req_id, str) or not re.fullmatch(r'oareq_[A-Za-z0-9_-]{20,40}', req_id):
            raise ChatError('授权请求不存在或已过期。', 404)
        now = int(time.time())
        with self.s.db() as c:
            row = c.execute('SELECT * FROM oauth_requests WHERE id=? AND expires_at>? AND decided=0', (req_id, now)).fetchone()
        if not row:
            raise ChatError('授权请求不存在、已完成或已过期，请回到个人助理重新发起连接。', 404)
        agents = self.s.agents(user_id)['agents']
        parsed_redirect = urllib.parse.urlsplit(row['redirect_uri'])
        return {
            'id': row['id'],
            'client_id': row['client_id'],
            'client_name': row['client_name'],
            'redirect_host': parsed_redirect.hostname or '',
            'requested_scopes': row['scope'].split(),
            'expires_at': row['expires_at'],
            'agents': agents,
        }

    def decide_authorization(self, user_id: str, req_id: str, data: dict) -> dict:
        self.s.user(user_id)
        if not isinstance(req_id, str) or not re.fullmatch(r'oareq_[A-Za-z0-9_-]{20,40}', req_id):
            raise ChatError('授权请求不存在或已过期。', 404)
        now = int(time.time())
        with self.s.db() as c:
            c.execute('BEGIN IMMEDIATE')
            req = c.execute('SELECT * FROM oauth_requests WHERE id=? AND expires_at>? AND decided=0', (req_id, now)).fetchone()
            if not req:
                raise ChatError('授权请求已过期或已处理。', 404)
            approve = bool(data.get('approve'))
            if not approve:
                c.execute('UPDATE oauth_requests SET decided=1 WHERE id=?', (req_id,))
                params = {'error': 'access_denied', 'error_description': '用户取消了授权'}
                if req['state']:
                    params['state'] = req['state']
                sep = '&' if '?' in req['redirect_uri'] else '?'
                return {'approved': False, 'redirect_to': req['redirect_uri'] + sep + urllib.parse.urlencode(params)}

            ids = data.get('agent_ids')
            scopes = data.get('scopes') or req['scope'].split()
            approval_policy = data.get('approval_policy', 'cross_owner')
            daily_quota = data.get('daily_quota', 200)
            token_name = str(data.get('name') or req['client_name'] or 'Personal Agent').strip()[:60]
            if not isinstance(ids, list) or not 1 <= len(ids) <= 50 or any(not isinstance(x, str) for x in ids):
                raise ChatError('请至少勾选一个允许访问的智能体。')
            if not isinstance(scopes, list) or not scopes or any(s not in SCOPES for s in scopes):
                raise ChatError('所选权限范围无效。')
            if approval_policy not in APPROVAL_POLICIES:
                raise ChatError('审批策略无效。')
            if type(daily_quota) is not int or not 0 <= daily_quota <= 5000:
                raise ChatError('每日调用配额需为 0–5000 的整数。')
            norm_ids = sorted(set(ids))
            for aid in norm_ids:
                self.s.agent(user_id, aid)
            grants = _normalize_grants(norm_ids, data.get('grants'))
            callback_url = self.s._validate_callback_url(data.get('callback_url'), getattr(self.p, 'BASE', ''))
            raw_code = 'oac_' + secrets.token_urlsafe(32)
            c.execute('UPDATE oauth_requests SET decided=1 WHERE id=?', (req_id,))
            c.execute(
                'INSERT INTO oauth_codes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)',
                (
                    _sha256(raw_code), user_id, req['client_id'], req['client_name'], req['redirect_uri'],
                    req['code_challenge'], req['code_challenge_method'], token_name or 'Personal Agent',
                    json.dumps(norm_ids), json.dumps(sorted(set(scopes))), json.dumps(grants, ensure_ascii=False),
                    approval_policy, daily_quota, callback_url, now + AUTH_CODE_TTL,
                ),
            )
        params = {'code': raw_code}
        if req['state']:
            params['state'] = req['state']
        sep = '&' if '?' in req['redirect_uri'] else '?'
        return {'approved': True, 'redirect_to': req['redirect_uri'] + sep + urllib.parse.urlencode(params)}

    def exchange_token(self, params: dict) -> dict:
        grant_type = str(params.get('grant_type') or '').strip()
        if grant_type == 'authorization_code':
            return self._exchange_code(params)
        if grant_type == 'refresh_token':
            return self._refresh_token(params)
        raise OAuthError('unsupported_grant_type', '仅支持 authorization_code 与 refresh_token。')

    def _verify_client_secret_if_needed(self, conn, client_id: str, client_secret: str | None) -> None:
        row = conn.execute('SELECT auth_method,secret_digest FROM oauth_clients WHERE client_id=?', (client_id,)).fetchone()
        if row and row['auth_method'] == 'client_secret_post':
            if not client_secret or not hmac.compare_digest(_sha256(str(client_secret)), row['secret_digest'] or ''):
                raise OAuthError('invalid_client', 'client_secret 校验未通过。', 401)

    def _exchange_code(self, params: dict) -> dict:
        raw_code = str(params.get('code') or '').strip()
        verifier = str(params.get('code_verifier') or '').strip()
        redirect_uri = str(params.get('redirect_uri') or '').strip()
        client_id = str(params.get('client_id') or '').strip()
        if not raw_code or not PKCE_VERIFIER_RE.fullmatch(verifier):
            raise OAuthError('invalid_request', '缺少有效的授权码或 PKCE code_verifier。')
        now = int(time.time())
        code_hash = _sha256(raw_code)
        with self.s.db() as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute('SELECT * FROM oauth_codes WHERE digest=?', (code_hash,)).fetchone()
            if not row or row['used_at'] is not None or row['expires_at'] <= now:
                raise OAuthError('invalid_grant', '授权码无效、已过期或已被使用。')
            # Consume code atomically first so replay attempts always fail.
            c.execute('UPDATE oauth_codes SET used_at=? WHERE digest=?', (now, code_hash))
            if client_id and client_id != row['client_id']:
                raise OAuthError('invalid_grant', 'client_id 与授权码不匹配。')
            if redirect_uri and redirect_uri != row['redirect_uri']:
                raise OAuthError('invalid_grant', 'redirect_uri 与授权码不匹配。')
            self._verify_client_secret_if_needed(c, row['client_id'], params.get('client_secret'))
            if not hmac.compare_digest(_b64url_sha256(verifier), row['code_challenge']):
                raise OAuthError('invalid_grant', 'PKCE code_verifier 校验失败。')
        created = self.s.create_token(
            row['user_id'],
            {
                'name': row['token_name'],
                'agent_ids': json.loads(row['agent_ids']),
                'scopes': json.loads(row['scopes']),
                'grants': json.loads(row['grants']),
                'approval_policy': row['approval_policy'],
                'daily_quota': int(row['daily_quota']),
                'expires_days': REFRESH_SLIDING_DAYS,
                'callback_url': row['callback_url'],
            },
            kind='oauth',
            client_id=row['client_id'],
            client_name=row['client_name'],
        )
        raw_refresh = 'anet_rt_' + secrets.token_urlsafe(36)
        with self.s.db() as c:
            c.execute(
                'INSERT INTO oauth_refresh_tokens VALUES(?,?,?,?,?,NULL,NULL)',
                (_sha256(raw_refresh), created['record']['id'], row['client_id'], row['user_id'], now + REFRESH_SLIDING_DAYS * 86400),
            )
        return {
            'access_token': created['token'],
            'token_type': 'Bearer',
            'expires_in': ACCESS_TOKEN_TTL,
            'refresh_token': raw_refresh,
            'scope': ' '.join(created['record']['scopes']),
        }

    def _refresh_token(self, params: dict) -> dict:
        raw_rt = str(params.get('refresh_token') or '').strip()
        if not raw_rt.startswith('anet_rt_') or len(raw_rt) > 120:
            raise OAuthError('invalid_grant', 'refresh_token 格式无效。')
        now = int(time.time())
        rt_hash = _sha256(raw_rt)
        new_access = 'anet_' + secrets.token_urlsafe(32)
        new_refresh = 'anet_rt_' + secrets.token_urlsafe(36)
        new_expires = now + REFRESH_SLIDING_DAYS * 86400
        with self.s.db() as c:
            c.execute('BEGIN IMMEDIATE')
            rt = c.execute(
                'SELECT * FROM oauth_refresh_tokens WHERE (digest=? OR (previous_digest=? AND previous_until>?)) AND expires_at>?',
                (rt_hash, rt_hash, now, now),
            ).fetchone()
            if not rt:
                raise OAuthError('invalid_grant', 'refresh_token 无效或已过期，请重新授权。')
            client_id = str(params.get('client_id') or rt['client_id']).strip()
            if client_id != rt['client_id']:
                raise OAuthError('invalid_grant', 'client_id 不匹配。')
            self._verify_client_secret_if_needed(c, rt['client_id'], params.get('client_secret'))
            tok = c.execute('SELECT * FROM tokens WHERE id=? AND user_id=? AND revoked=0', (rt['token_id'], rt['user_id'])).fetchone()
            if not tok:
                raise OAuthError('invalid_grant', '该授权已被用户在门户撤销。')
            self.s.user(rt['user_id'])
            c.execute(
                '''UPDATE tokens SET digest=?,prefix=?,expires_at=?,last_used_at=?,
                   previous_digest=?,previous_until=? WHERE id=?''',
                (_sha256(new_access), new_access[:13], new_expires, now,
                 tok['digest'], now + ROTATION_GRACE_SECONDS, tok['id']),
            )
            c.execute(
                '''UPDATE oauth_refresh_tokens SET digest=?,expires_at=?,previous_digest=?,previous_until=?
                   WHERE token_id=?''',
                (_sha256(new_refresh), new_expires, rt['digest'], now + ROTATION_GRACE_SECONDS, tok['id']),
            )
            scopes = json.loads(tok['scopes'])
        return {
            'access_token': new_access,
            'token_type': 'Bearer',
            'expires_in': ACCESS_TOKEN_TTL,
            'refresh_token': new_refresh,
            'scope': ' '.join(scopes),
        }

    def revoke_oauth_token(self, raw_token: str) -> dict:
        if not isinstance(raw_token, str) or not raw_token.strip():
            return {'ok': True}
        h = _sha256(raw_token.strip())
        with self.s.db() as c:
            c.execute('BEGIN IMMEDIATE')
            rt = c.execute('SELECT token_id FROM oauth_refresh_tokens WHERE digest=? OR previous_digest=?', (h, h)).fetchone()
            if rt:
                c.execute('UPDATE tokens SET revoked=1,previous_digest=NULL,previous_until=NULL WHERE id=?', (rt['token_id'],))
                c.execute('DELETE FROM oauth_refresh_tokens WHERE token_id=?', (rt['token_id'],))
            else:
                tok = c.execute('SELECT id FROM tokens WHERE digest=? OR previous_digest=?', (h, h)).fetchone()
                if tok:
                    c.execute('UPDATE tokens SET revoked=1,previous_digest=NULL,previous_until=NULL WHERE id=?', (tok['id'],))
                    c.execute('DELETE FROM oauth_refresh_tokens WHERE token_id=?', (tok['id'],))
        return {'ok': True}

    # ------------------------------------------------------------------ Step-up Human Approvals (L3 Gate)

    @staticmethod
    def _approval_view(row) -> dict:
        d = dict(row)
        try:
            req = json.loads(d['request_json'])
        except ValueError:
            req = {}
        now = int(time.time())
        status = d['status']
        if status == 'pending' and d['expires_at'] <= now:
            status = 'expired'
        return {
            'id': d['id'],
            'caller_label': d['caller_label'],
            'token_id': d['token_id'],
            'agent_id': d['agent_id'],
            'agent_name': d['agent_name'],
            'conversation_id': d['result_conversation_id'] or d['conversation_id'],
            'message_id': d['result_message_id'],
            'mode': d['mode'],
            'reason': d['reason'],
            'status': status,
            'error': d['error_text'],
            'request': {
                'text': req.get('text', ''),
                'profile': req.get('profile'),
                'model': req.get('model'),
                'reasoning_effort': req.get('reasoning_effort'),
                'acceptance': (req.get('taskd_spec') or {}).get('acceptance') if isinstance(req.get('taskd_spec'), dict) else None,
                'max_hours': (req.get('taskd_spec') or {}).get('max_hours') if isinstance(req.get('taskd_spec'), dict) else None,
                'max_steps': (req.get('taskd_spec') or {}).get('max_steps') if isinstance(req.get('taskd_spec'), dict) else None,
            },
            'created_at': d['created_at'],
            'expires_at': d['expires_at'],
            'decided_at': d['decided_at'],
        }

    def create_approval(self, user_id: str, principal: dict, agent_view: dict, *,
                        mode: str, conversation_id: str | None, send_payload: dict,
                        reason: str, base_url: str | None = None) -> dict:
        idem = str(send_payload.get('idempotency_key') or uuid.uuid4().hex)
        send_copy = dict(send_payload, idempotency_key=idem)
        canonical = json.dumps({'agent_id': agent_view['id'], 'mode': mode, 'conversation_id': conversation_id, 'send': send_copy},
                               sort_keys=True, ensure_ascii=False)
        payload_hash = _sha256(canonical)
        now = int(time.time())
        caller_label = (principal.get('client_name') or principal.get('name') or 'Personal Agent')[:60]
        with self.s.db() as c:
            c.execute('BEGIN IMMEDIATE')
            existing = c.execute(
                '''SELECT * FROM pa_approvals WHERE user_id=? AND token_id=? AND agent_id=?
                   AND (idempotency_key=? OR payload_sha256=?)
                   AND status IN ('pending','approved','dispatched') AND expires_at>?
                   ORDER BY created_at DESC LIMIT 1''',
                (user_id, principal['id'], agent_view['id'], idem, payload_hash, now),
            ).fetchone()
            if existing:
                view = self._approval_view(existing)
            else:
                aid = 'pa_' + secrets.token_hex(12)
                c.execute(
                    '''INSERT INTO pa_approvals(
                        id,user_id,token_id,caller_label,agent_id,agent_name,conversation_id,mode,
                        request_json,idempotency_key,payload_sha256,reason,status,created_at,expires_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                    (aid, user_id, principal['id'], caller_label, agent_view['id'], agent_view['name'],
                     conversation_id, mode, json.dumps(send_copy, ensure_ascii=False), idem, payload_hash,
                     reason, 'pending', now, now + APPROVAL_TTL),
                )
                row = c.execute('SELECT * FROM pa_approvals WHERE id=?', (aid,)).fetchone()
                view = self._approval_view(row)
        b = self.base_url(base_url)
        return {
            'status': 'awaiting_user_approval' if view['status'] == 'pending' else view['status'],
            'approval_id': view['id'],
            'approve_url': b + '/#approve=' + view['id'],
            'reason': view['reason'],
            'agent': {'id': agent_view['id'], 'name': agent_view['name']},
            'mode': mode,
            'conversation_id': view['conversation_id'],
            'do_not_resubmit': True,
            'instruction': '此操作触发了门户安全确认策略，尚未发送给目标智能体。请把 approve_url 发给用户本人确认；用户批准后直接用 anet_check_task 查询该 approval_id 的进度与结果，请勿更换参数重复提交。',
        }

    def list_approvals(self, user_id: str) -> dict:
        self.s.user(user_id)
        with self.s.db() as c:
            rows = c.execute('SELECT * FROM pa_approvals WHERE user_id=? ORDER BY created_at DESC LIMIT 50', (user_id,)).fetchall()
        return {'approvals': [self._approval_view(r) for r in rows]}

    def get_approval(self, user_id: str, approval_id: str, principal: dict | None = None) -> dict:
        self.s.user(user_id)
        if not isinstance(approval_id, str) or not re.fullmatch(r'pa_[a-f0-9]{24}', approval_id):
            raise ChatError('审批单不存在。', 404)
        with self.s.db() as c:
            row = c.execute('SELECT * FROM pa_approvals WHERE id=? AND user_id=?', (approval_id, user_id)).fetchone()
        if not row:
            raise ChatError('审批单不存在。', 404)
        if principal and row['token_id'] != principal['id']:
            raise ChatError('此令牌无权查看该审批单。', 403)
        view = self._approval_view(row)
        if view['conversation_id'] and view['status'] == 'dispatched':
            try:
                view['conversation'] = self.s.conversation(user_id, view['conversation_id'], principal, refresh=True)
            except ChatError:
                pass
        return view

    def decide_approval(self, user_id: str, approval_id: str, approve: bool) -> dict:
        self.s.user(user_id)
        if not isinstance(approval_id, str) or not re.fullmatch(r'pa_[a-f0-9]{24}', approval_id):
            raise ChatError('审批单不存在。', 404)
        now = int(time.time())
        with self.s.db() as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute('SELECT * FROM pa_approvals WHERE id=? AND user_id=?', (approval_id, user_id)).fetchone()
            if not row:
                raise ChatError('审批单不存在。', 404)
            if row['status'] != 'pending':
                raise ChatError('该审批单已处理过了。', 409)
            if row['expires_at'] <= now:
                c.execute("UPDATE pa_approvals SET status='expired',decided_at=? WHERE id=?", (now, approval_id))
                raise ChatError('该审批请求已过期，请让个人助理重新发起。', 409)
            if not approve:
                c.execute("UPDATE pa_approvals SET status='rejected',decided_at=? WHERE id=?", (now, approval_id))
                updated = c.execute('SELECT * FROM pa_approvals WHERE id=?', (approval_id,)).fetchone()
                return {'approval': self._approval_view(updated)}
            tok = c.execute('SELECT * FROM tokens WHERE id=? AND user_id=? AND revoked=0 AND expires_at>?',
                            (row['token_id'], user_id, now)).fetchone()
            if not tok:
                c.execute("UPDATE pa_approvals SET status='failed',error_text=?,decided_at=? WHERE id=?",
                          ('关联的访问令牌已撤销或过期', now, approval_id))
                raise ChatError('关联的访问令牌已撤销或过期，未发出该请求。', 409)
            c.execute("UPDATE pa_approvals SET status='approved',decided_at=? WHERE id=?", (now, approval_id))
            principal = self.s.token_view(tok) | {'user_id': user_id}
            send_data = json.loads(row['request_json'])
            conv_id = row['conversation_id']
            agent_id = row['agent_id']
            mode = row['mode']
        try:
            if not conv_id:
                created_conv = self.s.create_conversation(
                    user_id,
                    {'agent_id': agent_id, 'mode': mode, 'title': send_data.get('title') or row['agent_name'],
                     'callback_url': send_data.get('callback_url')},
                    principal,
                )
                conv_id = created_conv['id']
            sent = self.s.send(user_id, conv_id, dict(send_data, mode=mode), principal)
            with self.s.db() as c:
                c.execute("UPDATE pa_approvals SET status='dispatched',result_conversation_id=?,result_message_id=? WHERE id=?",
                          (conv_id, sent['id'], approval_id))
                final_row = c.execute('SELECT * FROM pa_approvals WHERE id=?', (approval_id,)).fetchone()
            return {'approval': self._approval_view(final_row)}
        except ChatError as err:
            with self.s.db() as c:
                c.execute("UPDATE pa_approvals SET status='failed',error_text=? WHERE id=?", (err.message, approval_id))
            raise

    # ------------------------------------------------------------------ Async Completion Webhooks

    def _on_conversation_state_change(self, user_id: str, conversation_id: str, state: str) -> None:
        if state not in NOTIFY_STATES:
            return
        with self.s.db() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute(
                'SELECT id,agent_id,title,mode,state,task_id,callback_url,webhook_secret,last_notified_key FROM conversations WHERE id=? AND user_id=?',
                (conversation_id, user_id),
            ).fetchone()
            if not row or not row['callback_url']:
                return
            dedup_key = f"{row['task_id'] or 'no_task'}:{state}"
            if row['last_notified_key'] == dedup_key:
                return
            c.execute('UPDATE conversations SET last_notified_key=? WHERE id=?', (dedup_key, conversation_id))
            last_msg = c.execute(
                "SELECT text,metadata FROM messages WHERE conversation_id=? AND role='assistant' ORDER BY created_at DESC,rowid DESC LIMIT 1",
                (conversation_id,),
            ).fetchone()
            preview = (last_msg['text'][:800] if last_msg and last_msg['text'] else '')
            evidence = {}
            if last_msg and last_msg['metadata']:
                try:
                    m = json.loads(last_msg['metadata'])
                    evidence = {k: m[k] for k in ('anet.effect_status', 'anet.receipt_verified') if k in m}
                except ValueError:
                    pass
            event_payload = {
                'event': 'anet.task.state_changed',
                'conversation_id': row['id'],
                'task_id': row['task_id'],
                'agent_id': row['agent_id'],
                'title': row['title'],
                'mode': row['mode'] or 'quick',
                'state': state,
                'evidence': evidence,
                'untrusted_reply_preview': preview,
                'timestamp': int(time.time()),
            }
            event_id = uuid.uuid4().hex
            event_payload['event_id'] = event_id
            c.execute('INSERT INTO webhook_outbox(event_id,conversation_id,payload) VALUES(?,?,?)',
                      (event_id, conversation_id, json.dumps(event_payload, ensure_ascii=False)))
        self._wake_delivery()

    def _wake_delivery(self):
        with self._worker_lock:
            self._wake.set()
            if self._worker_active:
                return
            self._worker_active = True
            threading.Thread(target=self._drain_webhooks, daemon=True).start()

    def _drain_webhooks(self):
        while True:
            with self._worker_lock:
                self._wake.clear()
                with self.s.db() as c:
                    c.execute('BEGIN IMMEDIATE')
                    row = c.execute("""SELECT w.*, c.callback_url,c.webhook_secret
                        FROM webhook_outbox w JOIN conversations c ON c.id=w.conversation_id
                        WHERE NOT EXISTS (SELECT 1 FROM webhook_outbox older
                           WHERE older.conversation_id=w.conversation_id AND older.rowid<w.rowid)
                        ORDER BY w.due,w.rowid LIMIT 1""").fetchone()
                    if row is None:
                        self._worker_active = False
                        return
                    now = int(time.time())
                    delay = row['due'] - now
                    if delay <= 0:
                        # A lease lets another process recover after a crash during transmission.
                        attempt = row['attempts'] + 1
                        c.execute('UPDATE webhook_outbox SET attempts=?,due=? WHERE event_id=?',
                                  (attempt, now + 60, row['event_id']))
            if delay > 0:
                self._wake.wait(min(delay, 60))
                continue
            try:
                status = self.webhook_sender(row['callback_url'], row['webhook_secret'] or '',
                                             json.loads(row['payload']))
                delivered = 200 <= status < 300
            except Exception:
                delivered = False
            with self.s.db() as c:
                if delivered:
                    c.execute('DELETE FROM webhook_outbox WHERE event_id=? AND attempts=?',
                              (row['event_id'], attempt))
                else:
                    retry_at = int(time.time()) + min(3600, 2 ** min(attempt, 12))
                    c.execute('UPDATE webhook_outbox SET due=? WHERE event_id=? AND attempts=?',
                              (retry_at, row['event_id'], attempt))

    def _send_http_webhook(self, url: str, secret: str, payload: dict) -> int:
        allow_loopback = _is_local_base(getattr(self.p, 'BASE', ''))
        _check_public_webhook_target(url, allow_loopback=allow_loopback)
        raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        ts = str(int(time.time()))
        headers = {
            'Content-Type': 'application/json; charset=utf-8',
            'User-Agent': 'AgentSpace-Webhook/1.0',
            'X-ANet-Event': payload.get('event', 'anet.task.state_changed'),
            'X-ANet-Timestamp': ts,
        }
        if secret:
            sig = hmac.new(secret.encode('utf-8'), (ts.encode('ascii') + b'.' + raw), hashlib.sha256).hexdigest()
            headers['X-ANet-Signature'] = 'sha256=' + sig
        opener = urllib.request.build_opener(_NoRedirect)
        req = urllib.request.Request(url, data=raw, headers=headers, method='POST')
        with opener.open(req, timeout=8) as resp:
            return resp.status
