#!/usr/bin/env python3
"""
Hermes SSE Tool Card Enhancer Proxy (Multi-Tenant Router)

在 Open WebUI 和多個 Hermes Gateway profiles 之間的透明代理路由器。

路由規則（config.yaml upstreams）：
  /<port>/v1/*  → http://127.0.0.1:<port>/v1/*
  其他路徑       → DEFAULT_UPSTREAM（:30000）

模組：
  runtime.py              logging / config / crash debug / 記憶體保護 / 共用 aiohttp session
  completions_handler.py  /v1/chat/completions：history sanitize（入）+ 轉發
  stream_enhance.py       SSE 轉換：hermes.tool.progress → <details> tool card（出）
  responses_handler.py    /v1/responses：sid marker session 續接

配置：config.yaml（env BIND_PORT / BIND_HOST 可覆寫）
Systemd service: hermes-tool-filter.service
"""

import asyncio
import json
import time
from typing import Optional

import aiohttp
from fastapi import FastAPI, Request
from fastapi.responses import Response, JSONResponse, StreamingResponse

from runtime import (
    CONFIG, BIND_HOST, BIND_PORT, PORT_MAP, DEFAULT_UPSTREAM, MAX_REQUEST_BODY,
    logger, get_session, mem_guard_reject, start_health_dump,
)
from completions_handler import handle_completions_request
from responses_handler import handle_responses_request
from responses_display import AnswerOnlyStream
import responses_session
import run_control

APP = FastAPI(title="Hermes Tool Card Enhancer Router")


# ── Upstream Resolver ─────────────────────────────────────

def resolve_upstream(path: str) -> str:
    """
    根據路徑解析目標 upstream。

    /30000/v1/chat/completions  -> http://127.0.0.1:30000/v1/chat/completions
    /30001/v1/models           -> http://127.0.0.1:30001/v1/models
    /v1/models                 -> http://127.0.0.1:30000/v1/models  (default)
    """
    # Strip leading slash
    stripped = path.lstrip("/")

    # Try each port prefix
    for port, base in PORT_MAP.items():
        if stripped.startswith(port + "/"):
            remainder = stripped[len(port) + 1 :]
            return base + "/" + remainder
        # Also match just the port alone (e.g. /30001)
        if stripped == port:
            return base

    # Default: prepend to DEFAULT_UPSTREAM
    return DEFAULT_UPSTREAM + "/" + stripped


# ── Health Check ───────────────────────────────────────────

# Must be registered before the catch-all proxy route, or it is shadowed.
@APP.get("/health")
async def health():
    return {
        "status": "ok",
        "ports": {p: u for p, u in PORT_MAP.items()},
        "default_upstream": DEFAULT_UPSTREAM,
    }


# ── Route: Catch-all proxy ────────────────────────────────

_FORWARD_HEADERS = ("authorization", "content-type", "x-hermes-session-id", "x-hermes-session-key")


def _proxy_error(status: int, code: str, message: str, headers: Optional[dict] = None) -> JSONResponse:
    return JSONResponse(
        content={"error": {"message": message, "type": "proxy_error", "code": code}},
        status_code=status,
        headers=headers,
    )


async def _resume_stream(queue, prelude: bytes, route: str):
    """Carry a held turn's remaining SSE frames into the follow-up's own response.

    ``prelude`` opens a response the client can attach to (the upstream's own ``response.created``
    went out on the connection the user already closed). Everything after that is upstream's own
    bytes, including its terminal event, so the client ends the answer at the right moment.
    On the responses route with ``responses_answer_only`` the frames go through the same display
    rewrite as a normal answer (it also drops upstream's second ``response.created``).
    """
    display = (AnswerOnlyStream() if route == "responses" and CONFIG.get("responses_answer_only", True)
               else None)

    def out(data: bytes) -> bytes:
        return display.feed(data) if display is not None else data

    yield out(prelude)
    while True:
        try:
            chunk = await asyncio.wait_for(queue.get(), timeout=10.0)
        except asyncio.TimeoutError:
            # A silent stretch usually means the agent is thinking or running a tool: keep the
            # client's idle timer alive instead of letting it drop the connection.
            yield b": keepalive\n\n"
            continue
        if chunk is None:
            break
        if display is None and route == "responses" and len(chunk) < 900 and (
            b"event: response.created" in chunk or b"event: response.in_progress" in chunk
        ):
            continue  # the prelude already opened this response
        data = out(chunk)
        if data:
            yield data
    if display is not None:
        tail = display.close()
        if tail:
            yield tail


async def _maybe_steer(req_json: dict, fwd_headers: dict, route: str, sess):
    """Redirect a mid-turn follow-up into ``POST /v1/runs/{id}/steer``.

    Open WebUI does not abort the running answer when the user types again — it opens a
    second request for the same conversation, which the gateway queues behind the live turn.
    Steering folds the correction into the turn already in progress; this returns the short
    acknowledgement Open WebUI needs for the message it just sent, or None to proxy normally
    (no live run, empty text, or a gateway that refused the steer).
    """
    conv_key = None
    for header_name, header_value in fwd_headers.items():
        if header_name.lower() in ("x-hermes-session-key", "x-hermes-session-id") and header_value:
            conv_key = header_value
            break
    if conv_key is None and route == "responses":
        # Open WebUI never sends X-Hermes-Session-Id: the sid rides inside the input text as a
        # <!--hermes-sid:...--> marker. Without reading it the key gets derived from scratch
        # (api-<sha>) and can never match the sid the live run was registered under, so a real
        # follow-up silently fell through to a second turn queued behind the live one — the
        # exact failure this function exists to prevent.
        try:
            conv_key = responses_session.extract_session_id(req_json.get("input"))
        except Exception:
            conv_key = None
    if conv_key is None:
        conv_key = run_control.conversation_key(req_json)
    if run_control.active_run(conv_key) is None:
        return None
    text = run_control.last_user_text(req_json)
    if not text:
        return None
    if not await run_control.steer_active(conv_key, text, sess):
        return None
    logger.info(f"[run-control] mid-turn message became a steer ({len(text)} chars)")
    model = req_json.get("model", "hermes-agent")
    stream_flag = bool(req_json.get("stream", route == "completions"))
    stamp = int(time.time() * 1000)
    sse_headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                   "Connection": "keep-alive"}

    # If this conversation is being held after Stop, the rest of the answer is still arriving on
    # the held socket: take it over and keep streaming, so the follow-up shows the real reply
    # rather than ending on the acknowledgement line. What was said before this point is gone —
    # that request already closed — and that is fine.
    held = run_control.hold_queue(conv_key) if stream_flag else None
    if held is not None:
        if route == "responses":
            response_id = f"resp_steer{stamp}"
            return StreamingResponse(
                _resume_stream(held, run_control.resume_prelude_responses(response_id, model), route),
                media_type="text/event-stream", headers=sse_headers)
        completion_id = f"chatcmpl-steer-{stamp}"
        return StreamingResponse(
            _resume_stream(held, run_control.resume_prelude_chat(completion_id, model), route),
            media_type="text/event-stream", headers=sse_headers)

    if route == "responses":
        response_id = f"resp_steer{stamp}"
        if stream_flag:
            return Response(content=run_control.steer_ack_responses_sse(response_id, model),
                            media_type="text/event-stream", headers=sse_headers)
        return JSONResponse(content=run_control.steer_ack_responses_json(response_id, model))
    completion_id = f"chatcmpl-steer-{stamp}"
    if stream_flag:
        return Response(content=run_control.steer_ack_sse(completion_id, model),
                        media_type="text/event-stream", headers=sse_headers)
    return JSONResponse(content=run_control.steer_ack_json(completion_id, model))


@APP.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
async def proxy(request: Request, path: str):
    """
    Single catch-all proxy. /<port>/v1/* goes to that port's Gateway,
    anything else to DEFAULT_UPSTREAM (see resolve_upstream).

    Routes:
    - */v1/responses/**      → responses_handler
    - */v1/chat/completions  → completions_handler (enhance-v2)
    - other paths            → passthrough
    """
    original_path = f"/{path}"
    upstream_port = path.split("/", 1)[0]
    upstream_url = resolve_upstream(original_path)
    req_id = path[:60]
    start_time = time.monotonic()
    logger.debug(f"[req-trace] ENTER {request.method} {original_path[:80]} req_id={req_id}")

    # ── Memory self-protection: reject under pressure before reading body ──
    if mem_guard_reject():
        return _proxy_error(503, "memory_pressure", "Proxy under memory pressure, retry later",
                            headers={"Retry-After": "5"})

    # ── Request body cap: refuse pathological request bodies ──
    too_large = f"Request body exceeds {MAX_REQUEST_BODY // (1024*1024)}MB limit"
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > MAX_REQUEST_BODY:
        return _proxy_error(413, "body_too_large", too_large)
    body = await request.body()
    if len(body) > MAX_REQUEST_BODY:
        return _proxy_error(413, "body_too_large", too_large)
    body_read_ms = (time.monotonic() - start_time) * 1000

    # Forward auth/content-type + Hermes session headers only
    fwd_headers = {hn: hv for hn, hv in request.headers.items() if hn.lower() in _FORWARD_HEADERS}

    try:
        req_json = json.loads(body) if body else {}
    except json.JSONDecodeError:
        req_json = {}

    msg_count = 0
    if "messages" in req_json and isinstance(req_json["messages"], list):
        msg_count = len(req_json["messages"])

    sess = await get_session()

    if "/v1/responses" in original_path:
        route = "responses"
    elif "/v1/chat/completions" in original_path:
        route = "completions"
    else:
        route = "passthrough"
    if route != "passthrough":
        logger.info(
            f"[perf] REQ {route} body={len(body)}B msgs={msg_count} "
            f"body_read={body_read_ms:.1f}ms req_id={req_id}"
        )

    # Mid-turn steering: a follow-up in a conversation whose turn is still running becomes
    # POST /v1/runs/{id}/steer instead of a queued second turn.
    if route in ("responses", "completions") and request.method.upper() == "POST":
        steered = await _maybe_steer(req_json, fwd_headers, route, sess)
        if steered is not None:
            return steered

    if route == "responses":
        result = await handle_responses_request(
            request, upstream_url, fwd_headers, body, req_json, sess, CONFIG
        )
    elif route == "completions":
        result = await handle_completions_request(
            request, upstream_url, fwd_headers, body, req_json, sess, upstream_port,
        )
    else:
        # Passthrough for other endpoints (/v1/models, etc.)
        result = await _passthrough(request, upstream_url, fwd_headers, body, sess)

    logger.info(
        f"[perf] EXIT {route} req_id={req_id} TOTAL={time.monotonic() - start_time:.1f}s "
        f"body={len(body)}B msgs={msg_count}"
    )
    return result


async def _passthrough(request, upstream_url, fwd_headers, body, sess):
    """通用透傳：不處理，直接轉發"""
    method = request.method.upper()
    resp_body = b""
    resp_status = 502
    try:
        # Same per-request cap as the completions non-streaming path (the shared session
        # has none): a hung upstream would otherwise pin this client connection forever.
        _timeout = aiohttp.ClientTimeout(total=3600, connect=10, sock_read=3600)
        async with sess.request(
            method, upstream_url, data=body, headers=fwd_headers, timeout=_timeout
        ) as resp:
            resp_body = await resp.read()
            resp_status = resp.status
            try:
                parsed = json.loads(resp_body) if resp_body else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                # Non-JSON upstream body (HTML error page, empty 4xx/5xx, or a body not
                # even decodable as UTF-8): pass it through with its own content type
                # instead of rewriting it to {} / answering a generic 502 that hides
                # the real upstream failure.
                return Response(content=resp_body, status_code=resp_status,
                                media_type=resp.content_type)
            return JSONResponse(content=parsed, status_code=resp_status)
    except Exception as e:
        logger.warning(f"[passthrough] {method} {upstream_url[:80]} failed: {type(e).__name__}: {e}")
        return _proxy_error(502, "upstream_failure", "Internal proxy error")


# ── Start background health dump task ──
@APP.on_event("startup")
async def _on_startup():
    """Start background tasks when the server starts."""
    await start_health_dump()


# ── Main ───────────────────────────────────────────────────

if __name__ == "__main__":
    import uvicorn
    logger.info("=" * 60)
    logger.info("Hermes Tool Card Enhancer Proxy (Multi-Tenant)")
    logger.info(f"Listening on http://{BIND_HOST}:{BIND_PORT}")
    logger.info("-" * 60)
    for port, url in PORT_MAP.items():
        logger.info(f"  /{port}/v1/*  ->  {url}/v1/*")
    logger.info(f"Default upstream: {DEFAULT_UPSTREAM}")
    logger.info("=" * 60)
    logger.info("Crash debug: SIGUSR2 handler registered (kill -USR2 <pid> for thread dump)")
    uvicorn.run(APP, host=BIND_HOST, port=BIND_PORT, log_level="info")
