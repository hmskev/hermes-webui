# Protected credential prompts (skill secret capture)

When a skill declares `required_environment_variables` (or
`setup.collect_secrets`) that are not yet present in a profile, the Hermes Agent
asks its host surface to collect the value *without ever showing it to the
model*. The classic CLI opened a masked "Skill Setup Required" panel; the
desktop/TUI gateway routes a `secret` server→client request to the attached
viewer. This document describes the WebUI implementation of the same capability.

## How the Agent asks

The Agent's skill-readiness code
(`tools/skills_tool_setup.py::_capture_required_environment_variables`) reads a
turn-scoped capture callback from the `tools.skills_tool._turn_secret_capture`
ContextVar. If no callback is bound and the surface is a gateway surface (the
WebUI sets `HERMES_SESSION_PLATFORM=webui`), the Agent falls back to the
"Secure secret entry is not available" hint and the variable stays missing.

Previously the WebUI never bound that callback, so credential-gated skills could
not be set up from the browser. The WebUI now binds a per-turn callback.

## WebUI flow

1. **Bind (per turn).** `api/streaming.py::_run_agent_streaming` builds a
   callback with `api.secret_prompt.make_capture_callback(...)` and binds it with
   `tools.skills_tool.bind_turn_secret_capture(...)` around `agent.run_conversation`.
   Because the binding is a `ContextVar`, tool worker threads started with the
   Agent's `contextvars.copy_context()` (`tools/thread_context.py`) inherit it.
2. **Prompt.** When a skill needs a value, the callback registers a pending
   entry in `api.secret_prompt` carrying **non-secret metadata only** (env-var
   name, prompt text, owning skill, help URL, purpose, target profile, session
   and stream ids). The metadata is pushed to the browser as a `secret` SSE
   event on the chat stream (and is available via `GET /api/secret/pending` and
   the `GET /api/secret/stream` reconnect channel).
3. **Masked entry.** The browser renders a masked `<input type="password">`
   card (`static/messages.js`, `#secretCard`) explaining the target profile and
   purpose, with **Save securely** and **Skip**.
4. **Deliver.** The value is sent only in the `POST /api/secret/respond` body.
   The handler validates the delivery and hands the raw value to the waiting
   worker, which persists it with `hermes_cli.config.save_env_value_secure` — the
   same credential-lifecycle path the CLI/gateway use — and returns a value-free
   status.
5. **Teardown.** The binding is released and any pending prompt is cleared on
   turn teardown and on Stop/cancel.

## Security properties

- **The value never reaches the model, a tool result, the transcript, the run
  journal, any SSE payload, logs, `localStorage`, or a URL.** Only non-secret
  metadata is published. The browser wipes the input on every exit.
- **Persistence happens in the owning profile's worker context.** The agent
  worker uses an explicit profile-home override and stamped secret scope, so
  `save_env_value_secure` writes to that profile's `.env`. The HTTP responder
  never writes the credential itself; it only unblocks the worker.
- **Cross-profile responses are refused** by the shared POST/GET
  `_guard_request_session_visibility` gate (`409 session_profile_mismatch`),
  before the handler runs.
- **Stale / replayed / wrong-stream / already-answered deliveries fail closed.**
  Each prompt has a single-use id bound to the owning session and stream; a
  delivery that does not match the still-pending entry is refused and the prompt
  stays open.
- **Cancel, timeout, Stop, supersession** all unblock the worker as a *skip*
  (the Agent treats the variable as not-captured), and retire the entry so a
  late delivery cannot match it.
- **No HTML injection.** The card is built with `textContent`; the only
  `innerHTML` is a constant inline lock icon. A skill-supplied help value becomes
  a clickable link only when it is an `http(s)` URL.

### Note on `os.environ`

The WebUI forces context-local multiplex semantics while calling the canonical
saver, including for the default profile. This prevents publication into shared
`os.environ`. A correctly stamped requesting turn's scope is preserved and
updated in place, so `agent.secret_scope.get_secret` can use the saved value in
the same turn without discarding other credentials. Missing safety primitives,
missing absolute profile homes, and mismatched scope owners fail closed.

Responses are constructed from typed status fields and the requested variable
name, never arbitrary saver output or exception text. The browser reports a
successful save only after persistence is confirmed.

## Supported surface and known gaps

- **Supported:** the in-process WebUI local-chat backend
  (`api/streaming.py::_run_agent_streaming`), which is the installed legacy
  runtime's chat path. Desktop and narrow/mobile widths; reconnect and session
  switching via chat-stream metadata and periodic `GET /api/secret/pending`
  reconciliation. Polling avoids exhausting HTTP/1.1 connections alongside the
  existing session and approval streams. Duplicate metadata preserves a typed
  draft; session switches wipe it. Stale HTTP responses cannot clear newer forms.
- **Not implemented (explicit gap):** native gateway-session transport. When a
  session is driven through the gateway process (`api/gateway_sessions.py`), the
  Agent emits its own `secret` server→client request frame; the WebUI gateway
  viewer does not yet translate that frame into this card the way it does for
  `clarify`. This path is documented here rather than silently assumed to work.
  The in-process binding above does not depend on it.

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `GET`  | `/api/secret/pending?session_id=…` | Non-secret view of the pending prompt (or `null`). |
| `GET`  | `/api/secret/stream?session_id=…`  | SSE channel pushing the non-secret pending view on open/clear. |
| `POST` | `/api/secret/respond` | `{session_id, secret_id, stream_id, value}` to deliver, or `{…, cancel: true}` to skip. |

All three sit behind the existing auth, CSRF, and session-profile-visibility
gates; no new permissive defaults are introduced.
