"""Protected credential-prompt state for the WebUI (skill secret capture).

This mirrors the structure of :mod:`api.clarify`, but it carries a *secret*
value (an API key / token a skill needs) instead of a free-form answer. The
threat model is different, so this module is deliberately stricter:

* The secret value travels only in the browser's ``POST /api/secret/respond``
  request body and is held in memory for the lifetime of a single waiting
  callback. It is **never** placed in an SSE payload, the run journal, a tool
  result, the transcript, a log line, ``localStorage`` or a URL. Only non-secret
  metadata (the env-var name, prompt text, owning skill, help URL and the target
  profile) is published to subscribers.
* The persisted write happens inside the agent *worker thread* (via the
  turn-scoped capture callback bound in :mod:`api.streaming`), whose process
  ``HERMES_HOME`` is pinned to the owning profile. The HTTP responder only hands
  the raw value to that waiting worker and reports back the worker's safe
  result, so a value can only ever be saved to the profile that requested it —
  there is no ``os.environ`` global write that could leak across multiplexed
  profiles.
* Every pending prompt is bound to the complete owner identity
  (profile home, session id, stream/run id and a single-use prompt id). A
  delivery is accepted only when it matches a still-pending entry for the same
  stream; a stale, replayed, cross-session or wrong-stream delivery is refused
  and the prompt stays open (fail closed).

The cross-*profile* boundary itself is enforced one layer up, at the POST
dispatch gate (``_guard_request_session_visibility`` in :mod:`api.routes`),
which already answers ``409 session_profile_mismatch`` for a ``session_id`` the
requesting profile cannot see. This module adds the stream/prompt/replay checks
on top of that gate.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

from api.session_events import publish_session_list_changed

_logger = logging.getLogger("api.secret_prompt")


class SecretSafetyUnsupported(RuntimeError):
    """The installed runtime does not expose the profile-scoped secret-save
    primitives (``set_hermes_home_override`` / ``set_secret_scope`` /
    ``set_multiplex_context``) this module's isolation guarantee depends on.

    Raised instead of silently falling through to an unscoped
    ``save_env_value_secure`` call, which could publish the value into the
    shared process ``os.environ`` under multiplexing. Callers must treat this
    as a save failure (fail closed), never as success.
    """


# Matches ``gateway/session_secret_prompt.py::SECRET_TIMEOUT_S`` (main's CLI
# secret-panel deadline) so the browser prompt expires on the same clock the
# agent-side capture would have used in the classic CLI.
DEFAULT_TIMEOUT_SECONDS = 120

# How long the HTTP responder waits for the worker thread to persist the value
# and report a safe result before returning an optimistic "received" status.
# Bounded so a slow/dead worker can never pin an HTTP handler thread.
SAVE_HANDSHAKE_TIMEOUT_SECONDS = 15.0

_lock = threading.Lock()
_pending: dict[str, "_SecretEntry"] = {}
_gateway_notify_cbs: dict[str, Callable[[dict], None]] = {}

# ── SSE subscriber registry (reconnect / session-switch support) ─────────────
_secret_sse_subscribers: dict[str, list[queue.Queue]] = {}


class _SecretEntry:
    """One pending secret request inside a session.

    Only ``public_data`` is ever serialised to a client; ``_value`` is the raw
    secret and is held transiently between delivery and persistence, then wiped.
    """

    __slots__ = (
        "secret_id",
        "env_var",
        "session_id",
        "stream_id",
        "profile_home",
        "public_data",
        "value_event",
        "_value",
        "delivered",
        "done_event",
        "result",
        "consumed",
    )

    def __init__(self, data: dict):
        self.secret_id: str = str(data.get("secret_id") or "") or uuid.uuid4().hex[:16]
        self.env_var: str = str(data.get("env_var") or "")
        self.session_id: str = str(data.get("session_id") or "")
        self.stream_id: str = str(data.get("stream_id") or "")
        self.profile_home: str = str(data.get("profile_home") or "")
        # The publishable, non-secret view (no raw value ever stored here).
        self.public_data: dict = dict(data)
        self.public_data.pop("profile_home", None)  # internal binding, not for the client
        self.public_data["secret_id"] = self.secret_id
        # Set when a value is delivered OR the prompt is cancelled/cleared.
        self.value_event = threading.Event()
        self._value: Optional[str] = None
        self.delivered: bool = False
        # Set by the worker once it has persisted (or failed to persist) the value.
        self.done_event = threading.Event()
        self.result: Optional[dict] = None
        # Single-use guard: a delivered/consumed entry rejects replays.
        self.consumed: bool = False


def register_gateway_notify(session_key: str, cb: Callable[[dict], None]) -> None:
    """Register the per-session callback that pushes a ``secret`` SSE event."""
    with _lock:
        _gateway_notify_cbs[session_key] = cb


def unregister_gateway_notify(session_key: str) -> None:
    """Drop the per-session callback and unblock any waiting secret prompt."""
    with _lock:
        _gateway_notify_cbs.pop(session_key, None)
        entry = _pending.pop(session_key, None)
        if entry is not None:
            _secret_sse_notify(session_key, None)
    if entry is not None:
        entry.value_event.set()  # unblock the worker (delivered stays False)
        publish_session_list_changed("attention_cleared")


def clear_pending(session_key: str) -> int:
    """Clear any pending secret prompt for the session (stop/cancel/timeout).

    Unblocks the waiting worker (as a cancellation) and takes down the browser
    card via an SSE ``pending=None`` notify. Keeps the notify callback in place.
    """
    with _lock:
        entry = _pending.pop(session_key, None)
        if entry is not None:
            _secret_sse_notify(session_key, None)
    if entry is None:
        return 0
    entry.value_event.set()
    publish_session_list_changed("attention_cleared")
    return 1


def _with_timeout_metadata(data: dict) -> dict:
    item = dict(data or {})
    requested_at = float(item.get("requested_at") or time.time())
    raw_timeout = item.get("timeout_seconds")
    timeout_seconds = int(raw_timeout) if raw_timeout is not None else DEFAULT_TIMEOUT_SECONDS
    item["requested_at"] = requested_at
    item["timeout_seconds"] = timeout_seconds
    if timeout_seconds <= 0:
        item["expires_at"] = 0
    else:
        item["expires_at"] = float(item.get("expires_at") or requested_at + timeout_seconds)
    return item


def _secret_sse_notify(session_id: str, head: dict | None) -> None:
    """Push a secret event to all SSE subscribers for a session (non-secret only)."""
    payload = {"pending": dict(head) if head else None}
    for q in _secret_sse_subscribers.get(session_id, ()):
        try:
            q.put_nowait(payload)
        except queue.Full:
            pass  # drop if subscriber is slow; the card self-heals on the next poll


def sse_subscribe(session_id: str) -> queue.Queue:
    q: queue.Queue = queue.Queue(maxsize=16)
    with _lock:
        _secret_sse_subscribers.setdefault(session_id, []).append(q)
    return q


def sse_unsubscribe(session_id: str, q: queue.Queue) -> None:
    with _lock:
        subs = _secret_sse_subscribers.get(session_id)
        if subs:
            try:
                subs.remove(q)
            except ValueError:
                pass
            if not subs:
                _secret_sse_subscribers.pop(session_id, None)


def register_pending(session_key: str, data: dict) -> _SecretEntry:
    """Queue a pending secret request and notify the UI callback if registered.

    Secret prompts are intentionally **not** stacked: a skill's missing vars are
    captured one at a time, so a single in-flight entry per session is enough and
    keeps the card unambiguous. A second request while one is pending supersedes
    the first (the superseded worker is unblocked as cancelled).
    """
    data = _with_timeout_metadata(data)
    with _lock:
        prior = _pending.get(session_key)
        entry = _SecretEntry(data)
        _pending[session_key] = entry
        cb = _gateway_notify_cbs.get(session_key)
        head = dict(entry.public_data)
        _secret_sse_notify(session_key, head)
    if prior is not None and prior is not entry:
        prior.value_event.set()  # unblock the superseded worker as cancelled
    publish_session_list_changed("attention_pending")
    if cb:
        try:
            cb(head)
        except Exception:
            pass
    return entry


def get_pending(session_key: str, profile_home: str | None = None) -> dict | None:
    """Return the non-secret view of the pending secret request, if any.

    When ``profile_home`` is supplied (the HTTP ``/api/secret/pending`` path
    always supplies it, resolved from the request's own active profile) it
    must exactly match the entry's owning home or this returns ``None`` --
    the session-level profile-visibility gate upstream is not sufficient on
    its own (a session can be revisited by a renamed/retargeted profile).
    Internal/trusted callers that omit it get the unchecked legacy view.
    """
    with _lock:
        entry = _pending.get(session_key)
        if entry is None:
            return None
        if profile_home is not None and str(profile_home) != entry.profile_home:
            return None
        return dict(entry.public_data)


def has_pending(session_key: str) -> bool:
    with _lock:
        return session_key in _pending


def pending_count(session_key: str) -> int:
    with _lock:
        return 1 if session_key in _pending else 0


def await_value(entry: _SecretEntry, timeout: float, cancel_fn: Callable[[], bool]) -> tuple[Optional[str], bool]:
    """Block (worker side) until a value is delivered, or cancel/timeout fires.

    Polls in ~1s slices so a cancelled run unwinds promptly. Returns
    ``(value, delivered)``: ``delivered`` is True only when the browser supplied
    a value; False on timeout, cancellation or supersession.
    """
    deadline = None if timeout <= 0 else time.monotonic() + timeout
    while True:
        # Check the event BEFORE consulting cancel_fn(): a delivery can land in
        # the same instant a Stop/cancel request is observed, and the delivered
        # value must always win that race. Checking cancel_fn() first would
        # drop an already-delivered value on the floor -- never persisted, and
        # never wiped from entry._value either (the HTTP responder would then
        # block its full handshake timeout for a done_event that never fires).
        if entry.value_event.is_set():
            with _lock:
                return (entry._value, True) if entry.delivered else (None, False)
        if cancel_fn():
            return None, False
        wait_for = 1.0
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None, False
            wait_for = min(1.0, remaining)
        if entry.value_event.wait(timeout=wait_for):
            # value_event is also set on cancel/clear/supersede; distinguish by
            # the delivered flag the responder set under the lock.
            with _lock:
                return (entry._value, True) if entry.delivered else (None, False)


def retire(session_key: str, entry: _SecretEntry) -> None:
    """Drop an entry whose worker has stopped waiting (a pure timeout), so a late
    browser delivery cannot match a prompt no one is listening for anymore.

    No-op when the entry was already superseded/consumed/cleared (those paths pop
    it themselves), which keeps this safe to call unconditionally after a
    not-delivered ``await_value``.
    """
    with _lock:
        if _pending.get(session_key) is entry and not entry.consumed:
            _pending.pop(session_key, None)
            entry._value = None  # defensive: nothing should be held here, but never leave it
            _secret_sse_notify(session_key, None)
        else:
            return
    publish_session_list_changed("attention_cleared")


def report_save_result(entry: _SecretEntry, result: dict) -> None:
    """Worker publishes its safe persistence result and wipes the raw value."""
    with _lock:
        entry.result = dict(result or {})
        entry._value = None  # wipe the secret from memory the instant it is persisted
    entry.done_event.set()


def _owner_mismatch(entry: "_SecretEntry", stream_id: str | None, profile_home: str | None) -> str | None:
    """Return a refusal reason when the caller's claimed owner identity does not
    exactly match the pending entry's, or ``None`` when it matches.

    Both ``stream_id`` and ``profile_home`` are MANDATORY here (not optional
    client-supplied fields the caller can omit to skip the check): a request's
    ``session_id`` having already passed the profile-visibility gate at the
    HTTP dispatch layer is not sufficient on its own -- a session can be
    revisited by a renamed/retargeted profile, and a run/stream can rotate
    within a session, so the exact run and profile-home identity are checked
    again here, at the point of use.
    """
    if not stream_id:
        return "stream_id_required"
    if str(stream_id) != entry.stream_id:
        return "wrong_stream"
    if profile_home is None:
        return "profile_required"
    if str(profile_home) != entry.profile_home:
        return "profile_mismatch"
    return None


def cancel(session_key: str, secret_id: str, *, stream_id: str | None = None, profile_home: str | None = None) -> dict:
    """Decline a pending secret prompt from the browser (the Cancel button).

    Validates the prompt id, the owning stream and the owning profile home so
    a stale cancel can never tear down a newer prompt or one belonging to a
    different run/profile, then unblocks the waiting worker as a cancellation
    — the skill setup is reported skipped, exactly as a timeout would be.
    Fails closed on any mismatch.
    """
    secret_id = str(secret_id or "")
    with _lock:
        entry = _pending.get(session_key)
        if entry is None:
            return {"accepted": False, "reason": "not_found"}
        if entry.consumed:
            return {"accepted": False, "reason": "already_answered"}
        if not secret_id or secret_id != entry.secret_id:
            return {"accepted": False, "reason": "stale"}
        mismatch = _owner_mismatch(entry, stream_id, profile_home)
        if mismatch:
            return {"accepted": False, "reason": mismatch}
        entry.consumed = True
        # delivered stays False, so await_value returns (None, False) -> skipped.
        if _pending.get(session_key) is entry:
            _pending.pop(session_key, None)
        _secret_sse_notify(session_key, None)
    entry.value_event.set()
    publish_session_list_changed("attention_resolved")
    return {"accepted": True, "cancelled": True}


def _skipped(var_name: str) -> dict:
    """Shape mirrors ``gateway/session_secret_prompt.py::_skipped`` so the Agent's
    capture loop treats a cancel/timeout/decline as "not captured"."""
    return {
        "success": True, "reason": "cancelled", "stored_as": str(var_name or ""),
        "validated": False, "skipped": True,
        "message": "Secret setup was skipped.",
    }


def _whitelist_save_result(saved: dict, var_name: str) -> dict:
    """Construct status from typed booleans and the requested variable only.

    Even a known field name must not carry an arbitrary saver string.
    """
    saved = saved if isinstance(saved, dict) else {}
    return {
        "success": saved.get("success") is True,
        "stored_as": var_name,
        "validated": saved.get("validated") is True,
    }


def _persist_secret_value(var_name: str, value: str, profile_home: str) -> dict:
    """Persist a delivered secret via the canonical saver, under a verified,
    profile-scoped context.

    Stamps the owning profile's home (``set_hermes_home_override``), installs
    a secret scope bound to that home (``set_secret_scope``), and forces
    multiplex semantics for the save (``set_multiplex_context(True)``) so
    ``save_env_value_secure``'s own ``_publish_env_value`` mirror treats this
    write as routed and never falls through to the shared ``os.environ`` --
    including for the default/root profile, which is otherwise
    indistinguishable from "no scope installed" to that mirror.

    Fails closed: if the installed runtime does not expose these primitives,
    this raises :class:`SecretSafetyUnsupported` rather than calling the saver
    unscoped.
    """
    try:
        from hermes_constants import set_hermes_home_override, reset_hermes_home_override
        from agent.secret_scope import (
            set_secret_scope, reset_secret_scope,
            current_secret_scope, current_secret_scope_home,
            set_multiplex_context, reset_multiplex_context,
        )
        from hermes_cli.config import save_env_value_secure
    except ImportError as exc:
        raise SecretSafetyUnsupported(
            "installed runtime does not expose the profile-scoped secret-save primitives"
        ) from exc

    home = str(profile_home or "")
    if not home or not Path(home).is_absolute():
        raise SecretSafetyUnsupported("an explicit absolute profile home is required")
    # Keep the requesting turn's mapping: the canonical saver publishes into
    # it in place. A throwaway mapping would strand the credential until the
    # next turn, even though skill setup reported success.
    caller_scope = current_secret_scope()
    caller_home = current_secret_scope_home()
    if caller_scope is not None and caller_home != home:
        raise SecretSafetyUnsupported("secret scope does not belong to the requesting profile")
    if caller_scope is not None and not isinstance(caller_scope, dict):
        raise SecretSafetyUnsupported("requesting secret scope is not mutable")
    scope = caller_scope if caller_scope is not None else {}
    home_token = set_hermes_home_override(home)
    scope_token = set_secret_scope(scope, profile_home=home)
    multiplex_token = set_multiplex_context(True)
    try:
        saved = save_env_value_secure(var_name, value)
    finally:
        reset_multiplex_context(multiplex_token)
        reset_secret_scope(scope_token)
        reset_hermes_home_override(home_token)
    return _whitelist_save_result(saved, var_name)


def make_capture_callback(
    *,
    session_id: str,
    stream_id: str,
    profile_home: str = "",
    profile: str = "",
    cancel_fn: Optional[Callable[[], bool]] = None,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    logger: Optional[logging.Logger] = None,
) -> Callable[..., dict]:
    """Build the turn-scoped skill-secret capture callback bound in the Agent.

    The returned callable matches the Agent's capture contract
    (``tools/skills_tool_setup.py``): ``callback(var_name, prompt, metadata)``
    returning a result dict whose ``success``/``skipped`` the Agent reads. It:

    * publishes only non-secret metadata to ``api.secret_prompt`` (and thence to
      the browser),
    * blocks until the browser delivers a value, the prompt is declined, the run
      is cancelled, or the deadline passes,
    * persists a delivered value with ``save_env_value_secure`` **in the calling
      thread** — which, for a WebUI turn, is the agent worker whose process
      ``HERMES_HOME`` is pinned to the owning profile, so the write lands in that
      profile's ``.env`` and never in a shared ``os.environ`` slot,
    * returns a result dict that never contains the raw value, and hands the
      responder the same non-secret result before wiping the held value.

    Keeping this here (rather than inline in ``api.streaming``) lets it run
    directly in a worker-thread test with the real ContextVar propagation.
    """
    log = logger or _logger
    cancel = cancel_fn or (lambda: False)

    def _callback(var_name, prompt, metadata=None):
        meta = metadata if isinstance(metadata, dict) else {}
        data = {
            "env_var": str(var_name or ""),
            "prompt": str(prompt or ""),
            "skill_name": str(meta.get("skill_name") or ""),
            "session_id": session_id,
            "stream_id": stream_id,
            "profile_home": profile_home or "",
            "profile": str(profile or ""),
            "kind": "secret",
            "requested_at": time.time(),
            "timeout_seconds": timeout,
        }
        if meta.get("help"):
            data["help"] = str(meta["help"])
        if meta.get("required_for"):
            data["required_for"] = str(meta["required_for"])
        entry = register_pending(session_id, data)
        value, delivered = await_value(entry, timeout, cancel)
        if not delivered or not value:
            # Timeout/cancel/supersede: drop the entry so a late browser delivery
            # cannot match a prompt this worker no longer awaits.
            retire(session_id, entry)
            return _skipped(var_name)
        try:
            saved = _persist_secret_value(var_name, value, profile_home)
            result = {
                **saved, "skipped": False, "accepted": True,
                "message": "Secret stored securely. The secret value was not exposed to the model.",
            }
        except Exception:
            # Fail closed: report not-stored. Deliberately no exc_info/exception
            # text in the log line -- a saver exception's message could itself
            # contain the raw value (e.g. a validator echoing the bad input).
            log.warning("Secret capture save failed for %s", var_name)
            result = {
                "success": False, "stored_as": str(var_name or ""), "validated": False,
                "skipped": True, "accepted": True,
                "message": "Secret could not be stored.",
            }
        finally:
            value = None  # drop the raw value from this frame promptly
        report_save_result(entry, result)
        return result

    return _callback


def deliver(session_key: str, secret_id: str, value: str, *, stream_id: str | None = None, profile_home: str | None = None) -> dict:
    """Deliver a browser-supplied secret to the waiting worker (responder side).

    Validates the delivery against the still-pending entry and fails closed on
    any mismatch (stale/replayed/wrong-stream/wrong-profile/expired). On
    success, hands the value to the worker and waits (bounded) for the
    worker's safe save result.

    Returns a dict with ``accepted`` plus non-secret status fields. Never logs or
    returns the raw value.
    """
    secret_id = str(secret_id or "")
    with _lock:
        entry = _pending.get(session_key)
        if entry is None:
            return {"accepted": False, "reason": "not_found"}
        if entry.consumed:
            return {"accepted": False, "reason": "already_answered"}
        if not secret_id or secret_id != entry.secret_id:
            # Single-use prompt id mismatch: a stale card or a replay.
            return {"accepted": False, "reason": "stale"}
        mismatch = _owner_mismatch(entry, stream_id, profile_home)
        if mismatch:
            return {"accepted": False, "reason": mismatch}
        # Deadline check happens HERE, under the lock, at the moment of
        # acceptance -- not just by the worker-side waiter. Without this, a
        # value that lands just after the worker's own deadline fires (but
        # before it has woken up and retired the entry) would be accepted and
        # silently swallowed: delivered=True is set, but no one is listening
        # for it anymore, and the browser gets a false "stored_as" success.
        expires_at = float(entry.public_data.get("expires_at") or 0)
        if expires_at and time.time() > expires_at:
            entry.consumed = True
            if _pending.get(session_key) is entry:
                _pending.pop(session_key, None)
            _secret_sse_notify(session_key, None)
            expired = True
        else:
            expired = False
            # Claim the entry single-use and hand over the value, all under the
            # lock so await_value observes delivered+value atomically.
            entry.consumed = True
            entry._value = str(value)
            entry.delivered = True
            # Remove from the pending map so a concurrent replay cannot match it.
            if _pending.get(session_key) is entry:
                _pending.pop(session_key, None)
            _secret_sse_notify(session_key, None)
    if expired:
        entry.value_event.set()  # unblock the worker's own deadline wait promptly
        publish_session_list_changed("attention_resolved")
        return {"accepted": False, "reason": "expired"}
    entry.value_event.set()
    publish_session_list_changed("attention_resolved")
    # Wait (bounded) for the worker to persist and report a safe result.
    if entry.done_event.wait(timeout=SAVE_HANDSHAKE_TIMEOUT_SECONDS):
        result = dict(entry.result or {})
        result.setdefault("accepted", True)
        result.setdefault("stored_as", entry.env_var)
        return result
    # The worker has the value and will persist it; we just could not confirm in
    # time. Report received-but-unconfirmed rather than block the browser.
    return {"accepted": True, "stored": None, "stored_as": entry.env_var, "pending_confirmation": True}
