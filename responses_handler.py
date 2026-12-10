"""
Responses Handler — 處理 /v1/responses 端點。

Open WebUI 在 Responses API 模式下會直接發送 Responses 格式的請求：
- input: 字串或物件陣列
- instructions: system prompt
- previous_response_id: 用於維護對話狀態
- tools: Responses 格式的工具定義

Hermes Gateway 已經原生支援 Responses API，所以我們主要負責：
1. 路由轉發（POST / GET / DELETE）
2. 串流時將 Responses SSE 轉為 Chat Completions SSE（讓 Open WebUI 能正確解析）
3. 非串流時將 Responses JSON 轉為 Chat Completions JSON
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, AsyncGenerator, Dict, Optional

import aiohttp
from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

import run_control
from responses_display import AnswerOnlyStream, answer_only_response
from responses_session import (
    extract_session_id,
    inject_marker_into_blocking_response,
    rewrite_input_to_last_user,
    stream_with_marker,
)

logger = logging.getLogger(__name__)

# The gateway's response id doubles as the run id (api_server_run_control patch), and it is
# the handle /v1/runs/{id}/steer and /stop address. Read off the passthrough frames here.
_RESP_RUN_ID_RE = re.compile(rb'"id"\s*:\s*"(resp_[A-Za-z0-9_-]{8,})"')


def build_previous_tool_context(
    output_items: list,
    max_result_length: int = 2000,
) -> tuple[list, str]:
    """
    從上一輪 Responses output items 建立工具歷史 context。

    只支援 structured 格式（OpenAI native tool role messages）。

    Returns:
        (payload, kind) — kind is always "messages"
    """
    pending_calls: dict[str, dict] = {}
    pairs: list[tuple[dict, str]] = []  # (function_call_item, output_str)
    orphan_outputs: list[str] = []

    for item in output_items or []:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "function_call":
            call_id = item.get("id") or item.get("call_id") or ""
            if call_id:
                pending_calls[call_id] = item
        elif item_type == "function_call_output":
            call_id = item.get("call_id") or ""
            output = item.get("output") or ""
            if call_id and call_id in pending_calls:
                pairs.append((pending_calls.pop(call_id), output))
            elif output:
                orphan_outputs.append(output)

    # remaining calls without output
    for call_id, fc in pending_calls.items():
        pairs.append((fc, ""))

    messages: list[dict] = []
    for fc, output in pairs:
        call_id = fc.get("id") or fc.get("call_id") or f"call_htf_prev_{len(messages)}"
        name = fc.get("name") or "unknown"
        args_raw = fc.get("arguments") or "{}"
        if not isinstance(args_raw, str):
            try:
                args_raw = json.dumps(args_raw, ensure_ascii=False)
            except (TypeError, ValueError):
                args_raw = "{}"
        out = output if isinstance(output, str) else str(output)
        if len(out) > max_result_length:
            out = out[:max_result_length] + "..."
        messages.append({
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": args_raw},
            }],
        })
        messages.append({
            "role": "tool",
            "tool_call_id": call_id,
            "content": out,
        })
    for output in orphan_outputs:
        out = output if isinstance(output, str) else str(output)
        if len(out) > max_result_length:
            out = out[:max_result_length] + "..."
        cid = f"call_htf_orphan_{len(messages)}"
        messages.append({
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": cid,
                "type": "function",
                "function": {"name": "unknown", "arguments": "{}"},
            }],
        })
        messages.append({
            "role": "tool",
            "tool_call_id": cid,
            "content": out,
        })
    return messages, "messages"



# ── Format Conversion: Responses ↔ Chat Completions ───────

def responses_to_chat_json(response: Dict[str, Any]) -> Dict[str, Any]:
    """
    將 Responses API 的回應轉為 Chat Completions JSON 格式。
    
    Responses: {id, output: [{type: message, content: [...]}], usage}
    Chat: {choices: [{message: {role, content, tool_calls}, finish_reason}], usage}
    """
    output_items = response.get("output", [])
    usage = response.get("usage", {})

    text_parts: list[str] = []
    tool_calls: list[dict] = []
    finish_reason = "stop"

    for item in output_items:
        item_type = item.get("type", "")
        
        if item_type == "message":
            for part in item.get("content", []):
                if part.get("type") == "output_text":
                    text_parts.append(part.get("text", ""))
            if item.get("status") == "incomplete":
                finish_reason = "incomplete"
        
        elif item_type == "function_call":
            tool_calls.append({
                "id": item.get("id", item.get("call_id", "")),
                "type": "function",
                "function": {
                    "name": item.get("name", "unknown"),
                    "arguments": item.get("arguments", "{}"),
                },
            })
    
    if tool_calls:
        finish_reason = "tool_calls"

    return {
        "id": response.get("id", ""),
        "object": "chat.completion",
        "created": response.get("created_at", int(time.time())),
        "model": response.get("model", ""),
        "choices": [{
            "index": 0,
            "message": {
                "role": "assistant",
                "content": "".join(text_parts) if text_parts else None,
                **({"tool_calls": tool_calls} if tool_calls else {}),
            },
            "finish_reason": finish_reason,
        }],
        "usage": usage,
    }


def responses_sse_to_chat_sse(
    event_type: str,
    data: Dict[str, Any],
    model: str,
    completion_id: str,
    created: int,
) -> Optional[bytes]:
    """
    將 Responses API 的 SSE 事件轉為 Chat Completions SSE 格式。
    
    支援的事件：
    - response.output_text.delta → delta.content
    - response.output_item.added (function_call) → delta.tool_calls
    - response.completed → finish chunk with usage
    """
    if event_type == "response.output_text.delta":
        delta_text = data.get("delta", "")
        if delta_text:
            payload = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{
                    "index": 0,
                    "delta": {"content": delta_text},
                    "finish_reason": None,
                }],
            }
            return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")

    elif event_type == "response.output_item.added":
        item = data.get("item", {})
        if item.get("type") == "function_call":
            payload = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{
                    "index": 0,
                    "delta": {
                        "tool_calls": [{
                            "index": data.get("output_index", 0),
                            "id": item.get("id", item.get("call_id", "")),
                            "type": "function",
                            "function": {
                                "name": item.get("name", ""),
                                "arguments": item.get("arguments", ""),
                            },
                        }],
                    },
                    "finish_reason": None,
                }],
            }
            return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")

    elif event_type == "response.completed":
        resp_data = data.get("response", {})
        usage = resp_data.get("usage", {})
        output_items = resp_data.get("output", [])
        
        has_tool_calls = any(i.get("type") == "function_call" for i in output_items)
        finish = "tool_calls" if has_tool_calls else "stop"

        payload = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{
                "index": 0,
                "delta": {},
                "finish_reason": finish,
            }],
            "usage": usage,
        }
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")

    return None


# ── Main Handler ───────────────────────────────────────────

async def handle_responses_request(
    request: Request,
    upstream_url: str,
    fwd_headers: Dict[str, str],
    body: bytes,
    req_json: Dict[str, Any],
    sess: aiohttp.ClientSession,
    config: dict,
) -> Any:
    """
    主處理器：處理所有 /v1/responses 請求。
    
    支援：
    - POST /v1/responses (建立對話)
    - GET /v1/responses/{id} (查詢)
    - DELETE /v1/responses/{id} (刪除)
    """
    method = request.method.upper()

    if method == "POST":
        return await _handle_post_responses(
            request, upstream_url, fwd_headers, body, req_json, sess, config
        )
    elif method == "GET":
        return await _handle_get_response(upstream_url, fwd_headers, sess)
    elif method == "DELETE":
        return await _handle_delete_response(upstream_url, fwd_headers, sess)
    else:
        return JSONResponse(
            content={"error": {"message": f"Method {method} not supported for /v1/responses", "type": "not_supported"}},
            status_code=405,
        )


async def _handle_post_responses(
    request: Request,
    upstream_url: str,
    fwd_headers: Dict[str, str],
    body: bytes,
    req_json: Dict[str, Any],
    sess: aiohttp.ClientSession,
    config: dict,
) -> Any:
    """處理 POST /v1/responses 請求"""
    model = req_json.get("model", "hermes-agent")
    stream_flag = req_json.get("stream", False)
    
    # 取得設定
    sse_mode = config.get("responses_sse_mode", "passthrough")
    
    # ── Session continuation via sid marker (responses path only) ──
    # The marker (<!--hermes-sid:<id>-->) was embedded in the previous turn's
    # assistant content (see responses_session). Found → rewrite input to
    # [last user] only + X-Hermes-Session-Id header; the gateway loads the
    # full transcript (including tool calls) from SessionDB. Not found →
    # first turn: forward as-is, the response side embeds the marker.
    sid = extract_session_id(req_json.get("input"))
    if sid:
        if rewrite_input_to_last_user(req_json):
            fwd_headers = {**fwd_headers, "X-Hermes-Session-Id": sid}
            body = json.dumps(req_json, ensure_ascii=False).encode("utf-8")
            logger.info(
                f"[responses-session] Continuation: sid={sid[:12]}… "
                f"input rewritten to last user only (body={len(body)}B)"
            )
        else:
            logger.warning(
                f"[responses-session] Marker found (sid={sid[:12]}…) but no user "
                f"item in input; forwarding as-is"
            )
    else:
        # ── Inject previous tool results into input (previous_response_id path) ──
        # When Open WebUI sends a stateful request with previous_response_id,
        # it only carries user messages in the input — tool results from the
        # previous turn are lost.  Fetch the prior response and inject its
        # function_call / function_call_output items so the model can see them.
        modified_body = await _inject_previous_tool_results(
            request, upstream_url, fwd_headers, req_json, sess, config
        )
        if modified_body is not None:
            body = modified_body

    # Only embed a marker in the response when the request carried none
    # (first turn). Continuation turns already have the first assistant's
    # marker — re-embedding would clutter every message.
    should_embed = sid is None
    # Open WebUI keeps the answer only; thinking / tool calls show as live status lines.
    answer_only = bool(config.get("responses_answer_only", True))

    if stream_flag:
        return await _stream_responses(
            upstream_url, fwd_headers, body, model, sse_mode,
            should_embed=should_embed, answer_only=answer_only,
        )
    else:
        return await _blocking_responses(
            upstream_url, fwd_headers, body, should_embed=should_embed, answer_only=answer_only,
        )


async def _inject_previous_tool_results(
    request: Request,
    upstream_url: str,
    fwd_headers: Dict[str, str],
    req_json: Dict[str, Any],
    sess: aiohttp.ClientSession,
    config: dict,
) -> Optional[bytes]:
    """
    當請求帶有 previous_response_id 時，取得上一輪 response 的 tool results，
    以 OpenAI native tool role messages 注入 input list。

    路徑 A — native conversation_history：保留 previous_response_id（主要機制）。
    路徑 B — 本函數：list input 插入 assistant.tool_calls + role=tool；
              string input 無法承載 tool role，跳過 injection。

    返回新的 body bytes；不需要修改則返回 None。
    """
    prev_id = req_json.get("previous_response_id")
    if not prev_id:
        return None
    
    # 取得 upstream 的 base URL
    upstream_base = upstream_url.rsplit("/v1/responses", 1)[0]
    get_url = f"{upstream_base}/v1/responses/{prev_id}"
    
    try:
        async with sess.get(get_url, headers=fwd_headers) as resp:
            if resp.status != 200:
                logger.debug(f"[responses] Previous response {prev_id} not found (status={resp.status})")
                return None
            
            prev_resp = await resp.json()
            output_items = prev_resp.get("output", [])
            if not output_items:
                output_items = prev_resp.get("response", {}).get("output", [])
            
            max_result_length = int(config.get("sanitization_result_max_length", 2000))

            payload, kind = build_previous_tool_context(
                output_items, max_result_length=max_result_length
            )
            if not payload:
                logger.debug(f"[responses] No tool items to summarize from {prev_id}")
                return None

            current_input = req_json.get("input", "")

            # structured + list input → insert native tool role messages
            if isinstance(current_input, list):
                new_input: list = []
                injected = False
                for item in current_input:
                    if (
                        not injected
                        and isinstance(item, dict)
                        and item.get("role") == "user"
                    ):
                        new_input.extend(payload)
                        new_input.append(item)
                        injected = True
                    else:
                        new_input.append(item)
                if not injected:
                    new_input = list(payload) + list(current_input)
                req_json["input"] = new_input
                new_body = json.dumps(req_json, ensure_ascii=False).encode("utf-8")
                n_tools = sum(1 for m in payload if m.get("role") == "tool")
                logger.info(
                    f"[responses] Injected {n_tools} structured tool message(s) "
                    f"from {prev_id} into input list (path B: structured)"
                )
                return new_body

            # String input: cannot carry tool role messages, skip injection
            if isinstance(current_input, str):
                logger.info(
                    f"[responses] Skipping tool injection for string input "
                    f"from {prev_id} (string cannot carry tool role messages)"
                )
                return None
            
    except Exception as e:
        logger.warning(f"[responses] Failed to inject previous tool results: {e}")
        return None


async def _blocking_responses(
    upstream_url: str,
    fwd_headers: Dict[str, str],
    body: bytes,
    should_embed: bool = True,
    answer_only: bool = True,
) -> JSONResponse:
    """
    非串流模式：等待完整回應後再回傳。
    
    直接透傳 Responses API 的 JSON 回應，因為 Open WebUI 在 Responses 模式下
    期望的就是 Responses 格式的回應。
    """
    # Non-streaming: the response body arrives all at once at the END of the
    # agent run, so the wire is silent during the whole task — the idle
    # timeout must be generous. No 10-min cap: long tasks are legitimate.
    timeout = aiohttp.ClientTimeout(total=3600, connect=10, sock_read=3600)
    async with aiohttp.ClientSession(timeout=timeout, read_bufsize=524288) as local_sess:
        async with local_sess.post(
            upstream_url, data=body, headers=fwd_headers
        ) as resp:
            resp_body = await _read_json_body(resp)
            logger.info(
                f"[responses] Non-streaming response received, "
                f"status={resp.status}, output_items={len(resp_body.get('output', []))}"
            )
            # Embed the sid marker in the final assistant text so the next
            # request can continue this session (responses path only).
            # First turn only (should_embed) — continuation turns keep the
            # single marker on the first assistant message.
            out_sid = resp.headers.get("X-Hermes-Session-Id", "").strip()
            if should_embed and out_sid and resp.status == 200 and isinstance(resp_body, dict):
                if inject_marker_into_blocking_response(resp_body, out_sid):
                    logger.info(
                        f"[responses-session] Marker embedded (blocking): sid={out_sid[:12]}…"
                    )
            if answer_only and resp.status == 200 and isinstance(resp_body, dict):
                answer_only_response(resp_body)
            return JSONResponse(content=resp_body, status_code=resp.status)


async def _stream_responses(
    upstream_url: str,
    fwd_headers: Dict[str, str],
    body: bytes,
    model: str,
    sse_mode: str,
    should_embed: bool = True,
    answer_only: bool = True,
) -> StreamingResponse:
    """
    串流模式：SSE passthrough 或轉換。
    
    當 sse_mode="passthrough" 時，直接透傳 Responses SSE 事件。
    當 sse_mode="convert" 時，將 Responses SSE 轉為 Chat Completions SSE。
    passthrough + answer_only：Open WebUI 只收到回答；推理與工具呼叫變成即時狀態列
    （responses_display.AnswerOnlyStream）。
    """
    completion_id = f"chatcmpl-{int(time.time()*1000)}"
    created_ts = int(time.time())

    async def generate() -> AsyncGenerator[bytes, None]:
        conv_key: Optional[str] = None
        run_id_box: Dict[str, Any] = {"id": None}
        upstream_base = upstream_url.rsplit("/v1/responses", 1)[0]
        auth_header = ""
        for header_name, header_value in fwd_headers.items():
            if header_name.lower() == "authorization" and header_value:
                auth_header = header_value
                break

        async def _tracked(iterator):
            """Pass frames through while learning this stream's run id."""
            async for chunk in iterator:
                if run_id_box["id"] is None:
                    found = _RESP_RUN_ID_RE.search(chunk if isinstance(chunk, (bytes, bytearray)) else b"")
                    if found:
                        run_id = found.group(1).decode("utf-8", errors="replace")
                        run_id_box["id"] = run_id
                        run_control.note_active(conv_key, run_id, upstream_base, "responses",
                                                auth_header)
                yield chunk

        # NO lifetime cap (total=None): a healthy agent task can run far
        # longer than 10 minutes (the old total=600 killed in-flight tasks
        # at exactly 600s — 2026-09-23 incident). Dead-upstream detection
        # is idle-based instead: the gateway emits ": keepalive" SSE
        # comments every 10s (CHAT_COMPLETIONS_SSE_KEEPALIVE_SECONDS), so
        # 120s without ANY data (keepalives included) means the upstream
        # is dead — same semantics as transform_stream's
        # STALE_STREAM_TIMEOUT=120s on the completions path.
        timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_read=120)
        # Not an ``async with`` on purpose: on client cancel the response (and this session)
        # are handed to the grace watcher, which keeps them alive so the gateway never sees a
        # dead socket and can be steered to a clean stop at the next tool boundary.
        local_sess = aiohttp.ClientSession(timeout=timeout, read_bufsize=524288)
        resp = None
        handed_off = False
        display: Optional[AnswerOnlyStream] = None
        try:
            resp = await local_sess.post(
                upstream_url, data=body, headers=fwd_headers
            )
            logger.info(
                f"[responses] Streaming started, mode={sse_mode}, "
                f"upstream_status={resp.status}"
            )

            # Session marker (responses path only): the gateway returns
            # its session id in the response header; embed it in the
            # final assistant text so the next request continues this
            # session (history + tool calls loaded from SessionDB).
            # First turn only (should_embed) — continuation turns keep
            # the single marker on the first assistant message.
            out_sid = resp.headers.get("X-Hermes-Session-Id", "").strip()
            conv_key = out_sid or None

            if sse_mode == "passthrough":
                if should_embed and out_sid and resp.status == 200:
                    # Frame-level passthrough with marker injection
                    # (last delta + done text + completed envelope).
                    source = _tracked(stream_with_marker(resp, out_sid))
                else:
                    # 直接透傳 SSE 事件（Open WebUI 能處理原生 Responses SSE）
                    source = _tracked(resp.content)
                # The display rewrite runs last: the run id and the marker are taken from / put
                # into the upstream frames first, and the marker then rides in the answer text.
                display = AnswerOnlyStream() if answer_only and resp.status == 200 else None
                async for chunk in source:
                    out = display.feed(bytes(chunk)) if display is not None else bytes(chunk)
                    if out:
                        yield out
                if display is not None:
                    tail = display.close()
                    display = None
                    if tail:
                        yield tail
            else:
                # 轉換模式：將 Responses SSE 轉為 Chat Completions SSE
                async for chunk in _stream_and_convert(
                    resp, model, completion_id, created_ts,
                    marker_sid=out_sid if (should_embed and resp.status == 200) else "",
                ):
                    yield chunk
                return

        except asyncio.CancelledError:
            # Client hung up (Open WebUI Stop). Hand the live upstream to the grace watcher:
            # it steers "stop now" in at the next tool boundary and only hard-stops the run if
            # it outlives the grace window (run_control.grace_stop).
            logger.info("[responses] Client disconnected — handing upstream to the grace watcher")
            if run_id_box["id"] and conv_key and resp is not None:
                try:
                    run_control.begin_hold(conv_key)  # synchronous: the follow-up may be 1 ms away
                    asyncio.create_task(
                        run_control.grace_stop(conv_key, resp, None, close_after=local_sess))
                    handed_off = True
                except Exception:
                    handed_off = False
            if not handed_off:
                run_control.end_hold(conv_key)
                try:
                    await run_control.stop_active(conv_key)
                except Exception:
                    pass
            raise
        except Exception as e:
            logger.error(f"[responses] Streaming error: {type(e).__name__}: {e}")
            if display is not None:
                yield display.close()  # do not leave a status line spinning above the error
            yield b'data: {"error":{"message":"Internal proxy error","type":"proxy_error"}}\n\n'
        finally:
            if not handed_off:
                run_control.clear_active(conv_key, run_id_box["id"])
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
                try:
                    await local_sess.close()
                except Exception:
                    pass

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


async def _stream_and_convert(
    resp: aiohttp.ClientResponse,
    model: str,
    completion_id: str,
    created_ts: int,
    marker_sid: str = "",
) -> AsyncGenerator[bytes, None]:
    """讀取 Responses SSE 並轉換為 Chat Completions SSE。

    marker_sid 非空時，在 response.completed 的 finish chunk 之前補發一個
    delta.content = <!--hermes-sid:...-->，讓轉換模式下的 assistant 文字也
    帶上 session marker（同 passthrough 的 stream_with_marker）。
    """
    from responses_session import build_marker

    buffer = b""
    last_heartbeat = time.monotonic()
    marker = build_marker(marker_sid) if marker_sid else ""

    while True:
        # 心跳
        elapsed = time.monotonic() - last_heartbeat
        if elapsed >= 15:
            yield b": keepalive\n\n"
            last_heartbeat = time.monotonic()

        try:
            line = await asyncio.wait_for(resp.content.readline(), timeout=1.0)
        except asyncio.TimeoutError:
            continue

        if not line:
            break

        buffer += line

        while b"\n\n" in buffer:
            frame_bytes, buffer = buffer.split(b"\n\n", 1)
            frame = frame_bytes.decode("utf-8", errors="replace")

            lines = frame.strip().split("\n")
            event_type = None
            data_lines = []

            for line_item in lines:
                if line_item.startswith("event: "):
                    event_type = line_item[7:].strip()
                elif line_item.startswith("data:"):
                    data_lines.append(line_item[5:].lstrip(" "))

            if not event_type or not data_lines:
                continue

            data_str = "\n".join(data_lines)
            try:
                data_obj = json.loads(data_str)
            except json.JSONDecodeError:
                continue

            chunk = responses_sse_to_chat_sse(
                event_type, data_obj, model, completion_id, created_ts
            )
            if event_type == "response.completed" and marker:
                # Emit the sid marker as a content delta BEFORE the finish
                # chunk so it lands in the accumulated assistant text.
                marker_payload = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": model,
                    "choices": [{
                        "index": 0,
                        "delta": {"content": marker},
                        "finish_reason": None,
                    }],
                }
                yield f"data: {json.dumps(marker_payload, ensure_ascii=False)}\n\n".encode("utf-8")
                logger.info(f"[responses-session] Marker embedded (convert): sid={marker_sid[:12]}…")
            if chunk:
                yield chunk

            last_heartbeat = time.monotonic()


async def _read_json_body(resp: aiohttp.ClientResponse) -> Any:
    """Read the upstream body as JSON. A non-JSON body (HTML error page, empty 4xx/5xx)
    would otherwise raise ContentTypeError/JSONDecodeError up to FastAPI and surface
    as a 500 that hides the real upstream status."""
    body = await resp.text()
    try:
        return json.loads(body) if body else {}
    except json.JSONDecodeError:
        return {"error": {"message": "Upstream returned a non-JSON body", "type": "upstream_error",
                          "upstream_status": resp.status, "body": body[:2000]}}


async def _handle_get_response(
    upstream_url: str,
    fwd_headers: Dict[str, str],
    sess: aiohttp.ClientSession,
) -> JSONResponse:
    """處理 GET /v1/responses/{id}"""
    # The shared session has no read timeout; bound these metadata lookups per request.
    timeout = aiohttp.ClientTimeout(total=60, connect=10, sock_read=60)
    async with sess.get(upstream_url, headers=fwd_headers, timeout=timeout) as resp:
        resp_body = await _read_json_body(resp)
        return JSONResponse(content=resp_body, status_code=resp.status)


async def _handle_delete_response(
    upstream_url: str,
    fwd_headers: Dict[str, str],
    sess: aiohttp.ClientSession,
) -> JSONResponse:
    """處理 DELETE /v1/responses/{id}"""
    timeout = aiohttp.ClientTimeout(total=60, connect=10, sock_read=60)
    async with sess.delete(upstream_url, headers=fwd_headers, timeout=timeout) as resp:
        resp_body = await _read_json_body(resp)
        return JSONResponse(content=resp_body, status_code=resp.status)
