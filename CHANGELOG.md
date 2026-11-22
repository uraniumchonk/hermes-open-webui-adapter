# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), versions are `MAJOR.MINOR.PATCH`,
and tags are cut from `main`.

## [Unreleased]

### Added

- **Responses: Open WebUI keeps the answer only** (`responses_answer_only`, default `true`).
  Reasoning blocks and tool cards no longer pile up in the chat record. The stream Open WebUI
  sees carries one assistant message (text from around tool calls joined with paragraph breaks);
  while the turn runs, a status line says what happens now — thinking, `執行指令：…`,
  `讀取 …`, `查看圖片 …`, Gateway `hermes.status` text — and hides when the answer starts and
  when the turn ends. The model's context is untouched: the Gateway reloads the transcript from
  its session DB. The rewrite runs after run-id capture and sid-marker injection (the marker stays
  in the answer, and is carried over if it only reached the final item), handles any chunking,
  and also covers the Stop-hold resume stream and non-streaming responses. Set
  `responses_answer_only: false` for the previous cards.

## [1.2.1] - 2026-11-11

### Changed

- **Stop hold window 20 s → 60 s.** Desktop uses Open WebUI's send-now (abort and submit with no
  gap); on a phone you stop first and then type, which can take a while. 60 s covers both paths
  without changing the mechanism.

### Fixed

- **The hold is now set synchronously in the cancel path.** Open WebUI's send-now runs
  `stopResponse(false)` then `submitPrompt` with no gap — abort and the next request are
  milliseconds apart. Setting `holding` only when the grace watcher first runs meant that
  follow-up could arrive before the task was even scheduled, find no hold, and get the
  acknowledgement line instead of the rest of the answer.
- **The active record is dropped when the hold ends.** It used to stay behind after a run finished
  on its own, so a later message counted as mid-turn and burned a steer round-trip on a `409`
  before falling back to a normal turn. `clear_active` only drops the key when the recorded id
  still matches, so a newer run is never clobbered.

## [1.2.0] - 2026-11-11

### Added

- **A steered follow-up keeps streaming the rest of the answer.** After Stop the turn is held and
  its upstream socket is still delivering, but the follow-up only got the
  "（已插入當前回應中，繼續執行…）" line and closed — the rest of the reply was lost to the user even
  though the server was still producing it. The follow-up now takes that stream over: a prelude
  the client can attach to, then upstream's own frames verbatim (terminal event included), with a
  keepalive comment during silent tool stretches. Whatever was said before the handover point is
  gone — that request already closed — and the next message just attaches again.

## [1.1.1] - 2026-11-11

### Fixed

- **Mid-turn steering never fired for real Open WebUI traffic.** `_maybe_steer` looked for an
  `X-Hermes-Session-Id` header and otherwise derived the conversation key from the request body
  (`api-<sha>`). Open WebUI never sends that header — the sid rides inside the input as a
  `<!--hermes-sid:...-->` marker — so the key could not match the sid the live run was registered
  under and every follow-up became a second turn queued behind the running one. The earlier
  verification passed only because the test script supplied the header itself. Now the key is
  resolved header → marker → derived.
- **An expired stop window could kill the wrong turn.** The grace watcher's hard stop addressed
  "whatever run is active for this conversation right now" instead of the run it was holding, so
  once a follow-up landed as a fresh run, the 20 s timer ended *that* answer about 19 s in and
  Open WebUI just showed it stopping. It now verifies the run id first and leaves a newer run
  alone.

## [1.1.0] - 2026-11-11

### Added

- **Mid-turn steering.** A message sent while an answer is still streaming is folded into the
  running turn at its next tool boundary (`POST /v1/runs/{id}/steer`) instead of being queued
  behind it, and the follow-up gets an immediate ack in the chat.
- **Stop is a hold window, not an instant kill.** Pressing Stop keeps the upstream socket open
  for `stop_grace_seconds` (default 20) so the conversation stays addressable: a message typed
  inside that window steers into the running turn, and only if nobody takes over before the
  window closes does the proxy send `POST /v1/runs/{id}/stop`.
- `run_control.py` — per-conversation live run registry, with ack payloads in both the chat
  completions and responses shapes.
- `stream_enhance.on_upstream_meta` hook, so a handler can capture the gateway's run id.

### Fixed

- Stop/steer now carry the caller's own `Authorization` header. Without it the gateway answered
  `401` and the control silently fell back to queueing: the symptom was "Stop does nothing",
  with no error surfaced anywhere.
- Redact base64 inside the Responses `function_call_output` item. A large image pushed the local
  session past its 1 MiB line limit (`LineTooLong`), the stream broke mid-item, and Open WebUI
  reported `Tool "vision_analyze" not found` followed by `No user message found in input`.
  Small images were fine, phone photos (~1.6 MB) were not, so it looked intermittent.
- The `responses_session_id` reference patch now passes `history_from_session`, so a compressing
  turn runs on the compressed transcript instead of the pre-compression one (which rewrote token
  counts with the old, larger size and re-triggered compression next turn).

### Changed

- `patches/` keeps only the three Gateway reference patches the filter actually depends on;
  personal patches and the port watchdog moved to a private repo.

## [1.0.0] - 2026-09-26

### Added

- Two endpoints, two context models: `/v1/chat/completions` keeps history on the client (edit and
  retry any message), `/v1/responses` keeps it in the Hermes session DB (seamless compression,
  no payload growth).
- Slim-down architecture: `main.py` split into `runtime` and `stream_enhance`, dead code and
  disabled features removed, the two catch-all proxies merged into one.
- `/health` registered before the catch-all proxy route.

## [0.0.1] - 2026-09-18

### Added

- Initial release: SSE proxy between Open WebUI and the Hermes Gateway, Responses session marker
  for continuity, structured tool history so tool cards keep their arguments and results.
