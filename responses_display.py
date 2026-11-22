"""
responses_display — what Open WebUI keeps from a /v1/responses answer.

Config ``responses_answer_only`` (default ``true``).

Open WebUI stores every output item the stream leaves behind: a reasoning block per thinking burst
("Thought for N seconds"), a card per tool call and its result, and the answer. With this on, the
stream Open WebUI sees carries ONE assistant message — the answer, with the text from around tool
calls joined by paragraph breaks — and the live state goes into Open WebUI status lines instead:
thinking, which tool on what, gateway status (provider wait, fallback). The status line hides when
the answer text starts and when the turn ends (Open WebUI hides its whole status block when the last
status has ``hidden: true``), so the stored message shows the answer only.

The model's context is unaffected: on this path the gateway reloads the transcript (tool calls
included) from its session DB (sid marker), never from what Open WebUI stored. The sid marker rides
in the answer text and is kept.

Event shapes: Open WebUI 0.11.3 ``handle_responses_streaming_event`` — items addressed by
``output_index``; ``response.completed.response.output`` replaces the whole output when non-empty;
a ``data: {"event": {...}}`` line goes to its event emitter (``status`` → ``statusHistory``).
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any, Dict, Optional

from responses_session import SID_MARKER_RE, build_marker

THINKING = "思考中…"
_HOME = os.path.expanduser("~")
_TERMINAL = ("response.completed", "response.failed", "response.incomplete")


# ── status line text ───────────────────────────────────────────────


def _short(value: Any, limit: int = 80) -> str:
    s = " ".join(str(value or "").split())
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _where(value: Any, limit: int = 70) -> str:
    """A path or URL for a status line: inline data stays out, the home folder becomes ~."""
    s = str(value or "")
    if s[:5].lower() == "data:":
        return "（內嵌圖片）"
    if s == _HOME or s.startswith(_HOME + "/"):
        s = "~" + s[len(_HOME):]
    if len(s) > limit:
        s = "…" + s[-(limit - 1):]
    return s


def tool_status(name: str, arguments: Any) -> str:
    """The status line shown while a tool runs."""
    args = arguments
    if isinstance(args, str):
        try:
            args = json.loads(args or "{}")
        except ValueError:
            args = {}
    if not isinstance(args, dict):
        args = {}
    name = str(name or "")
    if name == "terminal":
        return f"執行指令：{_short(args.get('command'))}"
    if name == "process":
        return f"背景程序：{_short(args.get('action'), 20)}"
    if name == "execute_code":
        return "執行程式碼"
    if name == "read_file":
        return f"讀取 {_where(args.get('path'))}"
    if name == "write_file":
        return f"寫入 {_where(args.get('path'))}"
    if name == "patch":
        return f"修改 {_where(args.get('path'))}"
    if name == "search_files":
        return f"搜尋檔案：{_short(args.get('pattern'), 60)}"
    if name == "web_search":
        return f"搜尋網路：{_short(args.get('query'), 60)}"
    if name == "web_extract":
        urls = args.get("urls") or []
        urls = urls if isinstance(urls, list) else [urls]
        more = f" 等 {len(urls)} 個網頁" if len(urls) > 1 else ""
        return f"讀取網頁 {_where(urls[0] if urls else '', 60)}{more}"
    if name == "vision_analyze":
        return f"查看圖片 {_where(args.get('image_url') or args.get('path'), 60)}"
    if name.startswith("browser_"):
        target = args.get("url") or args.get("ref") or args.get("text") or ""
        return f"操作瀏覽器：{name[8:]}" + (f" {_short(target, 50)}" if target else "")
    if name == "delegate_task":
        return "派出子代理"
    if name in ("todo", "todo_list"):
        return "更新待辦清單"
    if name == "memory":
        return "更新記憶"
    if name in ("skill_view", "skills_list"):
        return f"查看技能 {_short(args.get('name'), 40)}".rstrip()
    if name == "skill_manage":
        return "更新技能"
    if name == "session_search":
        return f"翻找過去的對話：{_short(args.get('query'), 50)}".rstrip("：")
    return f"使用工具 {name}"


# ── stream ─────────────────────────────────────────────────────────


def _event_frame(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n".encode("utf-8")


def _status_frame(description: str, *, done: bool = False, hidden: bool = False) -> bytes:
    data: Dict[str, Any] = {"description": description, "done": done}
    if hidden:
        data["hidden"] = True
    return f"data: {json.dumps({'event': {'type': 'status', 'data': data}}, ensure_ascii=False)}\n\n".encode("utf-8")


def _message_text(item: Dict[str, Any]) -> str:
    parts = item.get("content")
    if not isinstance(parts, list):
        return ""
    return "".join(str(p.get("text") or "") for p in parts
                   if isinstance(p, dict) and p.get("type") in ("output_text", "text"))


class AnswerOnlyStream:
    """Rewrites a Responses SSE byte stream (any chunking) into answer + status lines.

    ``feed(chunk)`` returns the bytes to send on; ``close()`` flushes a trailing partial frame and
    hides a status line left visible by a stream that ended without a terminal event.
    """

    def __init__(self) -> None:
        self._buf = b""
        self._msg_id = f"msg_{uuid.uuid4().hex[:24]}"
        self._open = False
        self._text = ""
        self._gap = False  # next text starts a new paragraph (a tool ran / a new message item)
        self._status: Optional[str] = None  # the visible status line, None = hidden / none
        self._streamed: Dict[str, bool] = {}  # upstream message item id -> got text deltas
        self._created = False
        self._finished = False
        self._seq = 0

    # -- plumbing --------------------------------------------------------------------
    def feed(self, chunk: bytes) -> bytes:
        if not chunk:
            return b""
        self._buf += chunk.replace(b"\r\n", b"\n")
        out = b""
        while b"\n\n" in self._buf:
            frame, self._buf = self._buf.split(b"\n\n", 1)
            out += self._frame(frame)
        return out

    def close(self) -> bytes:
        out = b""
        if self._buf.strip():
            out += self._frame(self._buf)
        self._buf = b""
        if not self._finished:
            out += self._hide()
        return out

    def _ev(self, event: str, data: dict) -> bytes:
        self._seq += 1
        data.setdefault("sequence_number", self._seq)
        return _event_frame(event, data)

    def _frame(self, frame: bytes) -> bytes:
        raw = frame + b"\n\n"
        text = frame.decode("utf-8", errors="replace")
        event: Optional[str] = None
        data_lines = []
        for line in text.split("\n"):
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].lstrip(" "))
        if not data_lines:
            return raw  # comments (": keepalive"), blank frames
        try:
            data = json.loads("\n".join(data_lines))
        except ValueError:
            return raw
        if not isinstance(data, dict):
            return raw
        etype = str(data.get("type") or event or "")

        if event == "hermes.status" or etype == "hermes.status":
            msg = _short(data.get("text") or data.get("message") or "", 120)
            return self._show(msg) if msg else b""
        if self._finished:
            return b"" if etype.startswith("response.") else raw
        if etype in ("response.created", "response.in_progress"):
            if etype == "response.created":
                if self._created:
                    return b""  # a resumed stream: the prelude already opened this response
                self._created = True
            return raw
        if etype == "response.output_item.added":
            return self._item_added(data.get("item") or {})
        if etype == "response.output_item.done":
            item = data.get("item") or {}
            if item.get("type") == "message" and not self._streamed.get(str(item.get("id"))):
                self._streamed[str(item.get("id"))] = True
                return self._add_text(_message_text(item))
            return b""
        if etype == "response.output_text.delta":
            self._streamed[str(data.get("item_id"))] = True
            return self._add_text(str(data.get("delta") or ""))
        if etype.startswith("response.reasoning"):
            return self._show(THINKING)
        if etype in _TERMINAL:
            return self._finish(event or etype, data)
        if etype.startswith("response.") and ("output_index" in data or "item_id" in data):
            return b""  # item-addressed events of items Open WebUI no longer sees
        return raw

    # -- items -----------------------------------------------------------------------
    def _item_added(self, item: Dict[str, Any]) -> bytes:
        kind = item.get("type")
        if kind == "message":
            self._streamed.setdefault(str(item.get("id")), False)
            if self._text:
                self._gap = True
            return b""
        if kind == "reasoning":
            return self._show(THINKING)
        if kind == "function_call":
            if self._text:
                self._gap = True
            return self._show(tool_status(str(item.get("name") or ""), item.get("arguments")))
        return b""  # function_call_output and anything else stays off the wire

    def _add_text(self, delta: str) -> bytes:
        if not self._open or self._gap:
            delta = delta.lstrip()  # display only; the gateway's transcript keeps the bytes
            if not delta:
                return b""
        out = self._hide()
        if not self._open:
            self._open = True
            out += self._ev("response.output_item.added", {
                "type": "response.output_item.added", "output_index": 0,
                "item": {"id": self._msg_id, "type": "message", "status": "in_progress",
                         "role": "assistant", "content": []}})
            out += self._ev("response.content_part.added", {
                "type": "response.content_part.added", "item_id": self._msg_id, "output_index": 0,
                "content_index": 0, "part": {"type": "output_text", "text": "", "annotations": []}})
        if self._gap and self._text:
            have = self._text
            delta = ("" if have.endswith("\n\n") else "\n" if have.endswith("\n") else "\n\n") + delta
        self._gap = False
        self._text += delta
        return out + self._delta(delta)

    def _delta(self, delta: str) -> bytes:
        return self._ev("response.output_text.delta", {
            "type": "response.output_text.delta", "item_id": self._msg_id, "output_index": 0,
            "content_index": 0, "delta": delta, "logprobs": []})

    def _item(self) -> Dict[str, Any]:
        return {"id": self._msg_id, "type": "message", "status": "completed", "role": "assistant",
                "content": [{"type": "output_text", "text": self._text, "annotations": []}]}

    def _finish(self, event: str, data: Dict[str, Any]) -> bytes:
        self._finished = True
        out = b""
        raw_resp = data.get("response")
        resp: Dict[str, Any] = raw_resp if isinstance(raw_resp, dict) else {}
        # The sid marker keeps the session going on the next turn. It normally arrives on the last
        # text delta; if upstream put it only into the final item, carry it over.
        for item in resp.get("output") or []:
            if not (isinstance(item, dict) and item.get("type") == "message"):
                continue
            found = SID_MARKER_RE.search(_message_text(item))
            if found and found.group(0) not in self._text:
                marker = build_marker(found.group(1))
                if self._open:
                    self._text += marker
                    out += self._delta(marker)
                else:
                    out += self._add_text(marker)
                break
        if self._open:
            part = {"type": "output_text", "text": self._text, "annotations": []}
            out += self._ev("response.output_text.done", {
                "type": "response.output_text.done", "item_id": self._msg_id, "output_index": 0,
                "content_index": 0, "text": self._text})
            out += self._ev("response.content_part.done", {
                "type": "response.content_part.done", "item_id": self._msg_id, "output_index": 0,
                "content_index": 0, "part": part})
            out += self._ev("response.output_item.done", {
                "type": "response.output_item.done", "output_index": 0, "item": self._item()})
        out += self._hide()
        if resp:
            resp["output"] = [self._item()] if self._open else []
        return out + _event_frame(event, data)

    # -- status line -----------------------------------------------------------------
    def _show(self, text: str) -> bytes:
        if text == self._status:
            return b""
        self._status = text
        return _status_frame(text)

    def _hide(self) -> bytes:
        if self._status is None:
            return b""
        self._status = None
        return _status_frame("", done=True, hidden=True)


# ── blocking ───────────────────────────────────────────────────────


def answer_only_response(resp_json: Dict[str, Any]) -> bool:
    """Non-streaming counterpart: keep one message item holding the joined answer text."""
    output = resp_json.get("output")
    if not isinstance(output, list):
        return False
    texts = [_message_text(i).strip() for i in output if isinstance(i, dict) and i.get("type") == "message"]
    texts = [t for t in texts if t]
    if not texts:
        resp_json["output"] = []
        return True
    joined = "\n\n".join(texts)
    resp_json["output"] = [{"id": f"msg_{uuid.uuid4().hex[:24]}", "type": "message", "status": "completed",
                            "role": "assistant",
                            "content": [{"type": "output_text", "text": joined, "annotations": []}]}]
    if "output_text" in resp_json:
        resp_json["output_text"] = joined
    return True
