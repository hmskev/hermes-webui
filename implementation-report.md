# Secure credential prompts for the WebUI — implementation report

Branch: `feat/secure-webui-prompts` (worktree
`/home/hermes/profiles/developer/work/secure-webui-prompts`)
Base commit: `b1935597c0402096c578c5cc3fd627f6ff60e68e` (master)
Agent source (read-only reference): `/home/hermes/.hermes/hermes-agent` @
`635946321261959a049bef1d640a0938a32a8bbf`

## What was missing

The installed Agent collects a skill's missing `required_environment_variables`
through the `tools.skills_tool._turn_secret_capture` ContextVar
(`tools/skills_tool_setup.py::_capture_required_environment_variables`). When no
callback is bound and the surface is a gateway surface — the WebUI sets
`HERMES_SESSION_PLATFORM=webui` — the Agent returns the "Secure secret entry is
not available" hint and the variable stays missing. The WebUI never bound a
callback, so credential-gated skills could not be set up from the browser (the
screenshot's missing "protected credential prompt").

## What was implemented

In-process WebUI local-chat backend (`api/streaming.py::_run_agent_streaming`),
which is the installed legacy runtime's chat path.

- **`api/secret_prompt.py` (new):** per-session pending-prompt registry and the
  turn-scoped capture-callback factory `make_capture_callback(...)`. Holds the
  raw value only transiently between delivery and persistence, then wipes it;
  publishes non-secret metadata only; fail-closed `deliver` / `cancel` /
  `retire` with single-use prompt ids bound to session + stream.
- **`api/streaming.py`:** builds the callback and binds it with
  `tools.skills_tool.bind_turn_secret_capture(...)` around
  `agent.run_conversation`; registers a `secret` SSE notify (`put('secret', …)`);
  releases the binding and clears the prompt on teardown; clears the pending
  prompt on Stop/cancel.
- **`api/routes.py`:** `POST /api/secret/respond` (deliver / cancel),
  `GET /api/secret/pending`, `GET /api/secret/stream` (reconnect SSE), plus a
  `secret` sidebar-attention summary. All behind the existing auth, CSRF and
  `_guard_request_session_visibility` (cross-profile) gates.
- **Frontend (`static/messages.js`, `style.css`, `i18n.js`):** masked
  `#secretCard` (`<input type="password">`) with **Save securely** / **Skip**,
  explaining the target profile and purpose; `secret` chat-stream listener;
  `secret` added to the run-journal replay list (reconnect); one-shot
  `checkSecretPendingOnce` on session mount/switch; terminal-event cleanup.
  Built with `textContent` (no HTML injection); help value linked only when
  `http(s)`; value wiped on every exit; never written to storage, URL or
  transcript. Mobile rules at ≤560px.
- **`docs/secure-credential-prompts.md` (new):** feature + security model +
  explicit parity gap.

Persistence reuses the canonical `hermes_cli.config.save_env_value_secure`
(profile `.env` via the credential lifecycle), executed in the agent worker
thread whose process `HERMES_HOME` is pinned to the owning profile. The HTTP
responder never writes the credential; it only unblocks the worker.

## Security properties (verified by tests)

- Value never reaches the model, tool result, transcript, run journal, any SSE
  payload, logs, `localStorage`, or a URL — only non-secret metadata is
  published; the input is wiped on exit.
- Written to the owning profile's `.env` and not to a sibling profile's store.
- Cross-profile delivery refused `409 session_profile_mismatch` at the dispatch
  gate before the handler runs.
- Stale / replayed / wrong-stream / already-answered deliveries fail closed and
  leave the prompt open; cancel / timeout / Stop / supersede unblock the worker
  as a skip and retire the entry so a late delivery cannot match it.

### `os.environ` note

`save_env_value_secure` also exports the value into the process environment so
the skill's own commands can read it — identical to the Agent's canonical
CLI/gateway capture (`gateway/session_secret_prompt.py`). Reads elsewhere go
through `agent.secret_scope.get_secret`, which is profile-scoped under
multiplexing. This is the existing mechanism, reused, not a new leak.

## Known gap (not silently assumed)

Native **gateway-session transport** (`api/gateway_sessions.py`) is **not**
wired for secret prompts: when a session is driven through the gateway process,
the Agent emits its own `secret` server→client frame and the WebUI gateway
viewer does not yet translate it into this card the way it does for `clarify`.
The installed runtime is the legacy in-process path, which is fully supported;
the gateway path is documented as unsupported rather than pretended. Closing it
would mirror the `clarify.request`/`clarify` handling in
`api/gateway_sessions.py::_Owner`.

## Tests

New (all green):

- `tests/test_secret_prompt_capture.py` — 12 tests: worker-context ContextVar
  binding (the root-cause fix), end-to-end capture through the Agent's real
  `_capture_required_environment_variables` in a worker thread saving the canary
  to the owning profile `.env` only, unbound-capture gap, non-leak of value in
  public view / SSE / result, stale / replay / wrong-stream / supersede,
  cancel / timeout / clear.
- `tests/test_secret_prompt_http.py` — 8 tests through `handle_post` /
  `_handle_secret_pending`: happy-path delivery to a real waiting worker with a
  value-free response, cross-profile 409, stale / wrong-stream / replay 409,
  missing-value 400, cancel skip, pending-GET metadata-only.
- `tests/test_secret_prompt_ui.py` — 16 tests: streaming binding / teardown /
  cancel wiring, routes registration + no-value-logging, masked input, value
  wipe, no client-side persistence / transcript echo, cancel flag, help-link
  sanitisation, single static `innerHTML` (SVG only), SSE + replay + mount
  wiring, CSS + i18n presence.

### Commands and results

Test harness: system Python 3.13 lacks `ensurepip`, so `.venv` in this worktree
is a symlink to the parent's working venv at
`/home/hermes/profiles/developer/work/webui-baseline/.venv` (gitignored, not
committed). Runs use the isolated-state wrapper
`/home/hermes/profiles/developer/work/run-webui-verification.sh` (sets isolated
`TMPDIR`, `HERMES_HOME`, `HERMES_BASE_HOME`, `HERMES_CONFIG_PATH`,
`HERMES_WEBUI_STATE_DIR`, `HERMES_WEBUI_TEST_STATE_DIR`, unsets `PYTHONPATH`) →
`./scripts/test.sh`.

- New suites: `test_secret_prompt_capture.py test_secret_prompt_http.py
  test_secret_prompt_ui.py` → **36 passed**.
- Regression-before-fix evidence:
  `TestWorkerContextCapture::test_unbound_capture_does_not_capture` shows the
  Agent leaves the var in `missing_names` with no callback bound;
  `test_capture_saves_canary_to_profile_env_only` shows it captured once the
  binding is in place.
- Neighboring parity (identical to parent baseline):
  - `test_issue9119_approval_bridge_binding.py test_approval_sse.py
    test_clarify_sse.py test_background_tasks.py` → **104 passed**.
  - `test_approval_profile_scoped_grants.py test_issue4948_local_stale_approval.py
    test_clarify_unblock.py test_4504_clarify_stuck_on_expiry.py
    test_background_process_restart_recovery.py
    test_issue9084_secret_scope_profile_stamp.py` → **61 passed, 4 skipped**.
  - Broader affected subset (clarify/approval/attention/run-journal SSE +
    new) → **171 passed**.

## Isolated browser-test instructions (for the parent reviewer)

Do not use real state. From the feature worktree:

```sh
HERMES_HOME=/home/hermes/profiles/developer/work/webui-feature-verification/home \
HERMES_BASE_HOME=/home/hermes/profiles/developer/work/webui-feature-verification/base \
HERMES_CONFIG_PATH=/home/hermes/profiles/developer/work/webui-feature-verification/home/config.yaml \
HERMES_WEBUI_STATE_DIR=/home/hermes/profiles/developer/work/webui-feature-verification/state \
HERMES_WEBUI_PORT=8789 \
.venv/bin/python bootstrap.py
```

Then browse `http://127.0.0.1:8789`, open a session, and run a skill that
declares a missing `required_environment_variables` (or
`setup.collect_secrets`). The masked card appears; **Save securely** persists to
`…/home/.env` (verify the value is absent from the transcript, the chat SSE
stream, and server logs); **Skip** unblocks the turn. Test desktop and a ≤560px
width; reload mid-prompt (reconnect) and switch sessions (card follows the
owning session only). This does not require a GitHub remote and must not touch
`/home/hermes/hermes-webui` or the running service.

## Not done / out of scope

- No deploy, no service restart, no changes to production
  `/home/hermes/hermes-webui` or any profile state.
- Gateway-session transport parity (above) left as a documented gap.
- i18n strings added to the English catalog only; other locales fall back to
  English via `t()`.
