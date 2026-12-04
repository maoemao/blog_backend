import http.client
import json
import socket
import ssl
import time
import uuid
from typing import Any

from app.agent.types import AssistantReply, ToolCall

GEMINI_API_HOST = 'generativelanguage.googleapis.com'
_MODEL_STATE: dict[str, Any] = {'preferred': None, 'failed': set()}


def _ordered_models(primary: str, fallbacks: list[str]) -> list[str]:
    pool: list[str] = []
    for m in [primary, *fallbacks]:
        if m and m not in pool:
            pool.append(m)
    healthy = [m for m in pool if m not in _MODEL_STATE['failed']]
    failed = [m for m in pool if m in _MODEL_STATE['failed']]
    pref = _MODEL_STATE['preferred']
    if pref and pref in healthy:
        healthy = [pref, *[m for m in healthy if m != pref]]
    return [*healthy, *failed]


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


def _to_gemini_payload(
    messages: list[dict[str, Any]],
    tool_specs: list[dict[str, Any]],
    model: str = '',
) -> dict[str, Any]:
    """将统一的消息数组转为 Gemini REST generateContent / streamGenerateContent 请求体"""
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

    gen_config: dict[str, Any] = {'temperature': 0.5}
    # Gemini 3.x / 4.x 默认深度思考容易导致对话等待过久或读超时，聊天 Agent 设为 low 以显著降低延迟
    model_lower = (model or '').lower()
    if model_lower.startswith('gemini-3') or model_lower.startswith('gemini-4'):
        gen_config['thinkingConfig'] = {'thinkingLevel': 'low'}

    payload: dict[str, Any] = {
        'contents': contents,
        'generationConfig': gen_config,
    }
    if system_texts:
        payload['systemInstruction'] = {'parts': [{'text': '\n\n'.join(system_texts)}]}
    if tool_specs:
        payload['tools'] = [{'functionDeclarations': _to_gemini_tool_declarations(tool_specs)}]
    return payload


def _parse_gemini_parts(
    parts: list[dict[str, Any]],
    text_chunks: list[str],
    tool_calls: list[ToolCall],
    pending_thought_sig: str | None,
) -> str | None:
    """解析单批 Gemini candidates[0].content.parts，保留 thoughtSignature"""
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
    return pending_thought_sig


class GeminiModel:
    """真实 Gemini 模型适配器（基于流式 SSE + 原生 Function Calling，强制 IPv4，严格控制总超时避免代理断流）"""

    def __init__(
        self,
        api_key: str,
        model: str = 'gemini-3.1-flash-lite',
        timeout: int = 20,
        total_timeout: int = 45,
        max_retries: int = 1,
        fallback_models: list[str] | None = None,
    ):
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.total_timeout = total_timeout
        self.max_retries = max_retries
        self.last_used_model = model
        self.fallback_models = [
            m.strip() for m in (fallback_models or [])
            if m and m.strip() and m.strip() != model
        ]

    def _call_stream_once(self, body: bytes, model_name: str, req_timeout: float | None = None) -> AssistantReply:
        """
        使用 :streamGenerateContent?alt=sse 替代非流式 :generateContent：
        服务端边生成边推块，避免长思考/长回答期间连接静默超过读超时。
        """
        path = f'/v1beta/models/{model_name}:streamGenerateContent?alt=sse'
        headers = {
            'Content-Type': 'application/json; charset=utf-8',
            'Connection': 'close',
            'x-goog-api-key': self.api_key,
        }

        effective_timeout = max(5.0, float(req_timeout if req_timeout is not None else self.timeout))
        conn = _IPv4HTTPSConnection(
            GEMINI_API_HOST,
            443,
            timeout=effective_timeout,
            context=ssl.create_default_context(),
        )
        try:
            conn.request('POST', path, body=body, headers=headers)
            resp = conn.getresponse()
            if resp.status != 200:
                raw = resp.read().decode('utf-8', errors='replace')
                if resp.status == 503:
                    raise RuntimeError(f'Gemini 模型 ({model_name}) 当前高峰拥挤 (HTTP 503)，请稍后重试：{raw[:240]}')
                raise RuntimeError(f'Gemini API 请求失败 (HTTP {resp.status}): {raw[:240]}')

            text_chunks: list[str] = []
            tool_calls: list[ToolCall] = []
            pending_thought_sig: str | None = None
            saw_candidate = False

            while True:
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode('utf-8', errors='replace').strip()
                if not line.startswith('data:'):
                    continue
                data_str = line[5:].strip()
                if not data_str or data_str == '[DONE]':
                    continue
                try:
                    chunk = json.loads(data_str)
                except json.JSONDecodeError:
                    continue

                candidates = chunk.get('candidates') or []
                if not candidates:
                    continue
                saw_candidate = True
                parts = (candidates[0].get('content') or {}).get('parts') or []
                pending_thought_sig = _parse_gemini_parts(
                    parts,
                    text_chunks,
                    tool_calls,
                    pending_thought_sig,
                )

            if not saw_candidate:
                raise RuntimeError('Gemini 未返回有效候选结果')

            content = ''.join(text_chunks).strip() if text_chunks else None
            return AssistantReply(content=content, tool_calls=tool_calls)
        finally:
            conn.close()

    def next(self, messages: list[dict[str, Any]], tool_specs: list[dict[str, Any]]) -> AssistantReply:
        candidate_models = _ordered_models(self.model, self.fallback_models)
        deadline = time.monotonic() + max(self.total_timeout, self.timeout)
        last_err: Exception | None = None

        for idx, model_name in enumerate(candidate_models):
            remaining = deadline - time.monotonic()
            if idx > 0 and remaining < 6:
                break

            payload = _to_gemini_payload(messages, tool_specs, model=model_name)
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            # 有备用模型时，429/503/404/超时直接快速切备用模型，避免在挂死的模型上重复浪费时间触发 Nginx 60s 断流
            has_fallbacks = len(candidate_models) > 1
            attempts = (self.max_retries + 1) if (idx == 0 and not has_fallbacks) else 1

            for attempt in range(attempts):
                req_timeout = min(float(self.timeout), max(5.0, deadline - time.monotonic()))
                try:
                    reply = self._call_stream_once(body, model_name=model_name, req_timeout=req_timeout)
                    self.last_used_model = model_name
                    _MODEL_STATE['preferred'] = model_name
                    _MODEL_STATE['failed'].discard(model_name)
                    return reply
                except OSError as exc:
                    last_err = RuntimeError(f'无法连接 Gemini API ({model_name}): {exc}')
                    _MODEL_STATE['failed'].add(model_name)
                    if _MODEL_STATE['preferred'] == model_name:
                        _MODEL_STATE['preferred'] = None
                    if attempt < attempts - 1 and (deadline - time.monotonic()) >= 8:
                        time.sleep(0.5)
                        continue
                    break  # 当前模型超时/断连，立刻切下一个备用模型
                except RuntimeError as exc:
                    err_text = str(exc)
                    if any(code in err_text for code in ('HTTP 503', 'HTTP 429', 'HTTP 404', 'HTTP 500', 'HTTP 502')):
                        last_err = exc
                        _MODEL_STATE['failed'].add(model_name)
                        if _MODEL_STATE['preferred'] == model_name:
                            _MODEL_STATE['preferred'] = None
                        if attempt < attempts - 1 and (deadline - time.monotonic()) >= 8:
                            time.sleep(0.5)
                            continue
                        break
                    raise

        if last_err is not None:
            raise last_err
        raise RuntimeError('无法连接 Gemini API')
