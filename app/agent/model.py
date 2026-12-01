import http.client
import json
import socket
import ssl
import uuid
from typing import Any

from app.agent.types import AssistantReply, ToolCall

GEMINI_API_HOST = 'generativelanguage.googleapis.com'


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    """强制使用 IPv4 连接 Google API，避免部分 VPS 上 IPv6 路由不通导致 60 秒超时"""

    def connect(self):
        last_err = None
        for res in socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_STREAM):
            af, socktype, proto, _, sa = res
            sock = None
            try:
                sock = socket.socket(af, socktype, proto)
                sock.settimeout(self.timeout)
                sock.connect(sa)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except OSError as err:
                last_err = err
                if sock is not None:
                    sock.close()
        if last_err is not None:
            raise last_err
        raise OSError(f'无法解析 {self.host} 的 IPv4 地址')


def _to_gemini_tool_declarations(tool_specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将标准 ToolSpec 转为 Gemini functionDeclarations（移除 Gemini 不接受的 additionalProperties）"""
    decls = []
    for spec in tool_specs:
        fn = spec.get('function') or {}
        params = dict(fn.get('parameters') or {})
        params.pop('additionalProperties', None)
        decl: dict[str, Any] = {
            'name': fn['name'],
            'description': fn.get('description', ''),
        }
        if params.get('properties'):
            decl['parameters'] = params
        decls.append(decl)
    return decls


def _to_gemini_payload(messages: list[dict[str, Any]], tool_specs: list[dict[str, Any]]) -> dict[str, Any]:
    """将统一的消息数组转为 Gemini REST generateContent 请求体"""
    system_texts = []
    contents = []
    tool_name_by_call_id: dict[str, str] = {}

    for msg in messages:
        role = msg.get('role')
        if role == 'system':
            if msg.get('content'):
                system_texts.append(str(msg['content']))
            continue

        if role == 'user':
            contents.append({
                'role': 'user',
                'parts': [{'text': str(msg.get('content') or '')}],
            })
        elif role == 'assistant':
            parts = []
            if msg.get('content'):
                parts.append({'text': str(msg['content'])})
            for tc in msg.get('tool_calls') or []:
                fn = tc.get('function') or {}
                call_id = tc.get('id') or ''
                name = fn.get('name') or ''
                if call_id and name:
                    tool_name_by_call_id[call_id] = name
                args = fn.get('arguments')
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {}
                fc_part: dict[str, Any] = {
                    'functionCall': {
                        'name': name,
                        'args': args if isinstance(args, dict) else {},
                    }
                }
                sig = tc.get('thought_signature') or tc.get('thoughtSignature')
                if sig:
                    fc_part['thoughtSignature'] = sig
                parts.append(fc_part)
            if parts:
                contents.append({'role': 'model', 'parts': parts})
        elif role == 'tool':
            call_id = msg.get('tool_call_id') or ''
            tool_name = msg.get('name') or tool_name_by_call_id.get(call_id, 'tool')
            raw_content = msg.get('content')
            if isinstance(raw_content, str):
                try:
                    resp_obj = json.loads(raw_content)
                except json.JSONDecodeError:
                    resp_obj = {'result': raw_content}
            elif isinstance(raw_content, dict):
                resp_obj = raw_content
            else:
                resp_obj = {'result': raw_content}

            fr_part = {
                'functionResponse': {
                    'name': tool_name,
                    'response': resp_obj,
                }
            }
            if (
                contents
                and contents[-1].get('role') == 'user'
                and contents[-1].get('parts')
                and 'functionResponse' in contents[-1]['parts'][0]
            ):
                contents[-1]['parts'].append(fr_part)
            else:
                contents.append({'role': 'user', 'parts': [fr_part]})

    payload: dict[str, Any] = {
        'contents': contents,
        'generationConfig': {'temperature': 0.5},
    }
    if system_texts:
        payload['systemInstruction'] = {'parts': [{'text': '\n\n'.join(system_texts)}]}
    if tool_specs:
        payload['tools'] = [{'functionDeclarations': _to_gemini_tool_declarations(tool_specs)}]
    return payload


class GeminiModel:
    """真实 Gemini 模型适配器（支持原生 Function Calling，强制 IPv4，零第三方依赖）"""

    def __init__(self, api_key: str, model: str = 'gemini-3.1-flash-lite', timeout: int = 45):
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def next(self, messages: list[dict[str, Any]], tool_specs: list[dict[str, Any]]) -> AssistantReply:
        path = f'/v1beta/models/{self.model}:generateContent'
        payload = _to_gemini_payload(messages, tool_specs)
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        headers = {
            'Content-Type': 'application/json; charset=utf-8',
            'x-goog-api-key': self.api_key,
        }

        conn = _IPv4HTTPSConnection(
            GEMINI_API_HOST,
            443,
            timeout=self.timeout,
            context=ssl.create_default_context(),
        )
        try:
            conn.request('POST', path, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read().decode('utf-8', errors='replace')
            if resp.status != 200:
                if resp.status == 503:
                    raise RuntimeError(f'Gemini 模型 ({self.model}) 当前高峰拥挤 (HTTP 503)，请稍后重试：{raw[:240]}')
                raise RuntimeError(f'Gemini API 请求失败 (HTTP {resp.status}): {raw[:240]}')

            data = json.loads(raw)
        except OSError as exc:
            raise RuntimeError(f'无法连接 Gemini API: {exc}') from exc
        finally:
            conn.close()

        candidates = data.get('candidates') or []
        if not candidates:
            raise RuntimeError('Gemini 未返回有效候选结果')

        parts = (candidates[0].get('content') or {}).get('parts') or []
        text_chunks: list[str] = []
        tool_calls: list[ToolCall] = []
        pending_thought_sig: str | None = None

        for part in parts:
            part_sig = part.get('thoughtSignature') or part.get('thought_signature')
            if part.get('thought'):
                if part_sig:
                    pending_thought_sig = str(part_sig)
                continue
            if 'functionCall' in part:
                fc = part['functionCall'] or {}
                sig = str(part_sig) if part_sig else pending_thought_sig
                pending_thought_sig = None
                tool_calls.append(ToolCall(
                    id=f'call_{uuid.uuid4().hex[:8]}',
                    name=str(fc.get('name') or ''),
                    arguments=fc.get('args') if isinstance(fc.get('args'), dict) else {},
                    thought_signature=sig,
                ))
            elif part.get('text'):
                text_chunks.append(str(part['text']))

        content = ''.join(text_chunks).strip() if text_chunks else None
        return AssistantReply(content=content, tool_calls=tool_calls)
