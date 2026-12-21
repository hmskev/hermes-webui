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

## Security review follow-up (13 findings fixed)

The prototype above overclaimed completeness. An independent review
(`secure-webui-review.md`) ran real probes against the initial diff and found
13 defects; this section is the authoritative record of what was actually
fixed, with failing-first tests, on this isolated branch. **The 36-tests-green
state from the original commit was not evidence of correctness** — several of
the probes below failed against that commit despite the test suite passing.

| # | Finding | Fix | Test |
|---|---|---|---|
| 1 | `profile_home` recorded but never enforced; `stream_id` optional | `deliver`/`cancel`/`get_pending` now re-check the exact owning `stream_id` (mandatory) and `profile_home` (resolved via `get_active_hermes_home()`, not the request's `profile` name — renamed/retargeted profiles don't fool it) at the point of use, on top of the existing session-visibility gate | `test_wrong_profile_home_denied`, `test_missing_stream_id_denied`, `test_respond_*` (http) |
| 2 | `deliver` didn't check `expires_at` under lock | Deadline checked atomically inside the same locked critical section as the match check | `test_expired_submission_refused_even_if_matched`; parent probe `expired_submission_refused` |
| 3 | `await_value` could drop an already-delivered value when racing a concurrent Stop, stranding the raw value in memory and never signalling `done_event` | `await_value` now checks `value_event.is_set()` **before** consulting `cancel_fn()` every iteration, so a landed delivery always wins the race | `test_delivery_wins_race_against_concurrent_stop` |
| 4 | Saver-exception logging used `exc_info=True` (could leak the value via the exception message) | Logs a fixed, generic line with no exception object/text | parent probe `save_exception_canary_absent_from_logs` |
| 5 | HTTP/UI always toasted "saved securely" on `ok:true`, even for `stored:false`/`pending_confirmation` | `respondSecret` only toasts success when `result.stored === true`; unconfirmed/failed cases get distinct, non-committal messages | `tests/_secret_card_node_harness.js` scenarios 3–5 |
| 6 | `cancelSecret` hid the card (clearing `_secretStreamId`) **before** reading it, sending an empty `stream_id` | Owner snapshotted into locals before `hideSecretCard()` | harness scenario 1; `test_cancel_snapshots_owner_before_hide` |
| 7 | A deferred HTTP response for session A / an old prompt could hide session B's or a new prompt's card | `_secretPromptGeneration` + `_secretOwnerStillVisible()`: snapshotted at send time, checked before any DOM/state mutation on return | harness scenario 2 |
| 8 | No explicit hide/reload on session switch; only recovery paths called the one-shot check | `loadSession`'s teardown now calls `stopSecretPolling()`/`hideSecretCard()` unconditionally (mirrors approval/clarify); mount sites call `startSecretPolling(sid)` | `test_secret_card_hidden_on_session_switch_teardown`, `test_secret_polling_wired_into_session_switch` |
| 9 | Frontend never subscribed to `/api/secret/stream`; external resolution/expiry couldn't reach the card | Added `startSecretPolling`/`stopSecretPolling`, mirroring the clarify/approval **fallback HTTP-poll** pattern already used in this codebase (SSE is deliberately avoided here — see the connection-pool-exhaustion note on `startClarifyPolling`); duplicate same-prompt metadata is a no-op (doesn't bump the generation or clobber typed input) | harness + `test_secret_polling_wired_into_session_switch` |
| 10 | No client-side expiry handling | `_applySecretPendingSnapshot` treats a `pending.expires_at` in the past as "no pending" and hides the card instead of inviting a doomed submit (the server still refuses it independently per #2) | harness scenario 6 |
| 11 | Only `en` locale keys added | Not a parity-gate failure: `i18n.js`'s `t()` already falls back to `LOCALES.en[key]` for any missing key (documented at the top of the file), and no test in this repo enforces full per-locale key parity for arbitrary feature keys (`test_login_locale_parity.py` is specific to the login page's `_LOGIN_LOCALE`, unrelated). Left as English-only by design; no code change needed. |
| 12 | `report_save_result`/the capture callback spread the saver's dict unchecked into the tool result | `_whitelist_save_result()` keeps only `success`/`stored_as`/`validated` | covered by existing non-leak tests + new persist-path tests |
| 13 | Unverified whether the installed `save_env_value_secure` avoids `os.environ` publication under the WebUI's context, including for the default/root profile | New `_persist_secret_value()` always wraps the save in `set_hermes_home_override` + `set_secret_scope({}, profile_home=...)` + `set_multiplex_context(True)` (forces the installed `_publish_env_value` mirror to treat the write as routed, even for the default profile) and raises `SecretSafetyUnsupported` — fails closed — if those primitives are missing | `tests/test_secret_prompt_real_harness_smoke.py` (real installed `hermes-agent` runtime, not mocks) |

Also corrected: the existing `isolated_home` fixture in
`test_secret_prompt_capture.py` previously pinned the **process-wide**
`HERMES_HOME` env var to the target directory, which made the
"isolated"/"not in os.environ" assertions pass regardless of whether the
turn-scoped `set_hermes_home_override`/`set_secret_scope`/
`set_multiplex_context` primitives actually worked — a multiplexed WebUI
server can never do that per-request swap, so the test proved nothing about
the real contract. The fixture now leaves the ambient `HERMES_HOME` pointed at
a *decoy* launch-profile home for the whole test, and the test asserts the
save is invisible through that ambient home (not just present in the real
target's `.env` file).

### Verification run

- `python3 /home/hermes/profiles/developer/work/probe-webui-secret-security.py`
  (unmodified parent script) now reports all three synthetic-canary probes
  `true`: `expired_submission_refused`, `missing_run_refused`,
  `save_exception_canary_absent_from_logs`.
- `sh /home/hermes/profiles/developer/work/run-webui-verification.sh -q
  tests/test_secret_prompt_capture.py tests/test_secret_prompt_http.py
  tests/test_secret_prompt_ui.py tests/test_secret_prompt_real_harness_smoke.py
  tests/test_secret_prompt_js_behavior.py` — 63 passed.
- `tests/_secret_card_node_harness.js` (real Node execution of the extracted
  card module, not a string match) was run against the pre-fix
  `static/messages.js` to confirm it is a genuine regression test: 6 of 8
  applicable scenarios failed there and now pass.
- Parent's own browser fixture
  (`/home/hermes/profiles/developer/work/webui-secret-browser-fixture.py`)
  extracts the identical `static/messages.js` block the Node harness does; it
  was not re-run here (no browser automation available in this environment),
  but the two findings it reported
  (`newPromptStillVisible=false`, `cancelPreservedRun=false`) are exactly
  findings #7 and #6 above, both covered by the harness and fixed.
- `python3 /home/hermes/profiles/developer/work/smoke-webui-real-harness.py`
  (parent's own script, not edited by this worktree) now passes
  `profile_home=str(HOME)` to `deliver(...)` and reports
  `thread_finished/harness_requirement_cleared/saved_to_target_profile/
  not_in_process_environ/response_value_free/metadata_value_free` all `true`
  and `env_mode: "0o600"` — the #1 and #13 guarantees hold through the real
  installed `hermes-agent` runtime, not mocks. (An earlier run of this
  session incorrectly predicted this script would need `profile_home` and
  fail without it; the parent's script already carries that argument, and a
  missing one is `None`-defaulted rather than a hard `TypeError` either way —
  see the `deliver`/`cancel` signatures.)
- **Known limitation surfaced by that script's `same_turn_secret_available`
  field (currently `false`):** `_persist_secret_value` scopes
  `set_secret_scope`/`set_multiplex_context` only for the duration of the
  save call itself (reset in a `finally` immediately after). If the SAME
  agent turn needs the just-captured value again before the turn ends (e.g.
  immediately retrying the tool that required it), a plain
  `agent.secret_scope.get_secret(VAR)` call in that turn will not see it
  unless something else refreshes the turn's own outer scope mapping from
  disk. The value is correctly on disk and never in `os.environ` either way;
  this is a same-turn-reuse gap, not a leak, and is not one of the review's
  13 numbered findings — flagged here rather than fixed, given scope.
