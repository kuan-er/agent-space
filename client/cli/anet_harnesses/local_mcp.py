"""Zero-dependency Stdio MCP server (`anet_local`) for same-machine multi-agent collaboration.

Supports both newline-delimited JSON-RPC 2.0 (MCP 2024-11-05 / 2025-03-26) and
Content-Length framed JSON-RPC so Codex, Claude Code, WorkBuddy, and DeepSeek
Harness all connect cleanly without third-party SDK dependencies.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from .local_collab import dispatch_local_op, ensure_taskd_importable

PROTOCOL_VERSION = '2024-11-05'

TOOLS = [
    {
        'name': 'portal_agents',
        'description': '按名字或 AID 查询当前配对账号有权使用的私有及共享智能体。来源为门户绑定目录，网络名片签名需另行验证。',
        'inputSchema': {'type': 'object', 'properties': {'query': {'type': 'string'}},
                        'additionalProperties': False},
    },
    {
        'name': 'local_agents',
        'description': '列出当前这台电脑上可用的智能体软件端点（如 Codex、Claude Code）及已配置的角色画像（Role Profiles），查看各自绑定的默认模型、推理强度、工作目录与职责说明。',
        'inputSchema': {
            'type': 'object',
            'properties': {},
            'additionalProperties': False,
        },
    },
    {
        'name': 'local_call',
        'description': '通过同机极速本地通道委派本机另一个智能体或角色协同处理任务（毫秒级本机直连，不经过公网中继）。支持多轮会话复用（thread_id）、零拷贝本机文件引用（context_files）以及允许修改的目录边界（allowed_paths）。',
        'inputSchema': {
            'type': 'object',
            'required': ['target', 'prompt'],
            'properties': {
                'target': {
                    'type': 'string',
                    'description': '目标本机智能体或角色标识（例如 "codex"、"claude_code"，或 local_agents 返回的自定义角色 id）。',
                },
                'prompt': {
                    'type': 'string',
                    'description': '需要目标智能体协同完成的任务说明、审查请求或具体问题。',
                },
                'thread_id': {
                    'type': 'string',
                    'description': '可选。传入上次返回的 thread_id 可直接复用对端热会话上下文，继续多轮协作。',
                },
                'context_files': {
                    'type': 'array',
                    'items': {'type': 'string'},
                    'description': '可选。零拷贝传入本机文件或目录路径列表（支持附带行号如 /path/file.py#L10-L60），对端直接按需读取本地文件，节省 Token。',
                },
                'allowed_paths': {
                    'type': 'array',
                    'items': {'type': 'string'},
                    'description': '可选。限定目标智能体允许修改的目录或文件路径边界。',
                },
                'model': {
                    'type': 'string',
                    'description': '可选。覆盖目标智能体本次使用的模型名称。',
                },
                'reasoning_effort': {
                    'type': 'string',
                    'enum': ['low', 'medium', 'high', 'xhigh'],
                    'description': '可选。覆盖本次推理强度档位。',
                },
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'local_board_write',
        'description': '向本机共享协作黑板写入接口契约（如 OpenAPI/Schema）、子任务进度或代码审阅结论，供同一台电脑上的其他智能体直接读取对齐。',
        'inputSchema': {
            'type': 'object',
            'required': ['key', 'content'],
            'properties': {
                'key': {'type': 'string', 'description': '条目键名，例如 "api-contract"、"db-schema"、"review-notes"。'},
                'content': {'type': 'string', 'description': '要共享的结构化内容或说明文本（最长 32 KB）。'},
                'author': {'type': 'string', 'description': '可选。写入方标识（如 "claude_code" 或角色名）。'},
            },
            'additionalProperties': False,
        },
    },
    {
        'name': 'local_board_read',
        'description': '读取本机共享协作黑板。不传 key 时返回所有条目的摘要列表；传入 key 时返回该条目的完整内容。',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'key': {'type': 'string', 'description': '可选。要读取的具体条目键名。'},
            },
            'additionalProperties': False,
        },
    },
]


def _context_from_env() -> dict:
    data_dir = os.environ.get('ANET_DATA_DIR') or str(Path.home() / '.anet')
    ctx = {'anet_root': data_dir}
    hcfg = os.environ.get('ANET_HARNESS_CONFIG')
    if hcfg:
        ctx['harness_config_path'] = hcfg
    return ctx


def _format_tool_result(data: dict, *, is_error: bool = False) -> dict:
    return {
        'content': [{'type': 'text', 'text': json.dumps(data, ensure_ascii=False, indent=2)}],
        'isError': bool(is_error),
    }


def handle_rpc(msg: dict, context: dict) -> dict | None:
    method = msg.get('method')
    req_id = msg.get('id')
    if req_id is None:
        # Notification (e.g. notifications/initialized) -> no response
        return None
    params = msg.get('params') if isinstance(msg.get('params'), dict) else {}

    if method == 'initialize':
        client_ver = params.get('protocolVersion')
        ver = client_ver if isinstance(client_ver, str) and client_ver else PROTOCOL_VERSION
        return {
            'jsonrpc': '2.0',
            'id': req_id,
            'result': {
                'protocolVersion': ver,
                'capabilities': {'tools': {'listChanged': False}},
                'serverInfo': {'name': 'anet-local', 'version': '1.0.0'},
            },
        }
    if method == 'ping':
        return {'jsonrpc': '2.0', 'id': req_id, 'result': {}}
    if method == 'tools/list':
        return {'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': TOOLS}}
    if method == 'tools/call':
        name = params.get('name')
        args = params.get('arguments') if isinstance(params.get('arguments'), dict) else {}
        depth = int(os.environ.get('ANET_LOCAL_DEPTH') or '0')
        try:
            if name == 'portal_agents':
                query = args.get('query', '')
                if not isinstance(query, str):
                    raise ValueError('query must be a string')
                node = Path(context['anet_root'])
                ensure_taskd_importable(node)
                from taskd.directory import lookup
                res = lookup(node, query)
                res['verification'] = 'portal_binding'
                return {'jsonrpc': '2.0', 'id': req_id, 'result': _format_tool_result(res)}
            if name == 'local_agents':
                res = dispatch_local_op(context, {'op': 'agents'}, timeout=15.0)
                return {'jsonrpc': '2.0', 'id': req_id, 'result': _format_tool_result(res)}
            if name == 'local_board_read':
                res = dispatch_local_op(context, {'op': 'board_read', 'key': args.get('key')}, timeout=15.0)
                return {'jsonrpc': '2.0', 'id': req_id, 'result': _format_tool_result(res)}
            if name == 'local_board_write':
                res = dispatch_local_op(
                    context,
                    {'op': 'board_write', 'key': args.get('key', ''), 'content': args.get('content', ''), 'author': args.get('author', '')},
                    timeout=15.0,
                )
                return {'jsonrpc': '2.0', 'id': req_id, 'result': _format_tool_result(res, is_error=not res.get('ok', True))}
            if name == 'local_call':
                res = dispatch_local_op(context, {'op': 'call', '_depth': depth, **args}, timeout=360.0)
                return {'jsonrpc': '2.0', 'id': req_id, 'result': _format_tool_result(res, is_error=not res.get('ok'))}
            return {
                'jsonrpc': '2.0',
                'id': req_id,
                'error': {'code': -32601, 'message': f'Unknown tool: {name}'},
            }
        except Exception as err:
            return {
                'jsonrpc': '2.0',
                'id': req_id,
                'result': _format_tool_result({'ok': False, 'error': str(err)}, is_error=True),
            }
    return {
        'jsonrpc': '2.0',
        'id': req_id,
        'error': {'code': -32601, 'message': f'Method not found: {method}'},
    }


def serve_stdio(in_stream=None, out_stream=None, context: dict | None = None) -> int:
    inp = in_stream or sys.stdin.buffer
    out = out_stream or sys.stdout.buffer
    ctx = context if context is not None else _context_from_env()

    while True:
        first = inp.readline()
        if not first:
            break
        stripped = first.strip()
        if not stripped:
            continue
        use_headers = False
        if stripped.lower().startswith(b'content-length:'):
            use_headers = True
            length = int(stripped.split(b':', 1)[1].strip())
            while True:
                hdr = inp.readline()
                if not hdr or hdr in (b'\r\n', b'\n'):
                    break
            raw_body = inp.read(length)
            if not raw_body:
                break
        else:
            raw_body = stripped

        try:
            msg = json.loads(raw_body.decode('utf-8-sig'))
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        reply = handle_rpc(msg, ctx)
        if reply is None:
            continue
        encoded = json.dumps(reply, ensure_ascii=False).encode('utf-8')
        if use_headers:
            out.write(f'Content-Length: {len(encoded)}\r\n\r\n'.encode('ascii') + encoded)
        else:
            out.write(encoded + b'\n')
        out.flush()
    return 0


def main() -> int:
    return serve_stdio()


if __name__ == '__main__':
    raise SystemExit(main())
