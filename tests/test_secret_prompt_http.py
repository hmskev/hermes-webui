"""HTTP surface for the protected credential prompt.

Exercises ``/api/secret/respond`` and ``/api/secret/pending`` through
``handle_post`` / ``handle_get`` so the real request pipeline runs — CSRF gate,
the cross-profile session-visibility gate (``_guard_request_session_visibility``),
and the handler's own stale/replay/wrong-stream/cancel checks.

The value travels only in the request body; these tests assert it is never
echoed in a response, and that a cross-profile or stale delivery is refused
(409) before any worker could persist it.
"""

from __future__ import annotations

import threading
import time
from urllib.parse import urlparse

import pytest


CANARY = "sk-http-canary-DO-NOT-LEAK-11aa22bb"
VAR = "HERMES_WEBUI_HTTP_CANARY_KEY"
SID = "sess-http-secret"
STREAM = "stream-http-secret"


@pytest.fixture()
def sp():
    from api import secret_prompt
    return secret_prompt


@pytest.fixture(autouse=True)
def _cleanup(sp):
    yield
    sp._pending.clear()
    sp._secret_sse_subscribers.clear()
    sp._gateway_notify_cbs.clear()


def _post(monkeypatch, path, body, *, visible=True, session_profile="default", profile_home=""):
    """Drive ``handle_post`` end to end; returns (kind, status, payload) replies."""
    import api.routes as routes

    replies = []

    def _status(args, kwargs, default):
        return kwargs.get("status", args[0] if args else default)

    monkeypatch.setattr(routes, "_check_csrf", lambda _h: True, raising=False)
    monkeypatch.setattr(routes, "read_body", lambda _h: dict(body), raising=False)
    monkeypatch.setattr(routes, "j", lambda _h, obj, *a, **k: replies.append(("j", _status(a, k, 200), obj)) or True)
    monkeypatch.setattr(
        routes, "bad", lambda _h, msg, *a, **k: replies.append(("bad", _status(a, k, 400), msg)) or True,
    )
    # Pin the cross-profile gate's view of the session's owner.
    monkeypatch.setattr(
        routes, "get_session_profile_readonly",
        lambda sid: session_profile if sid == SID else None, raising=False,
    )
    monkeypatch.setattr(
        routes, "_session_visible_to_active_profile",
        lambda prof, handler=None: visible, raising=False,
    )
    # The handler re-checks the exact owning profile home at the point of use
    # (on top of the session-visibility gate above); pin it to match the
    # entries these tests register with no explicit profile_home ("").
    monkeypatch.setattr("api.profiles.get_active_hermes_home", lambda: profile_home, raising=False)

    class _PostHandler:
        headers = {"Content-Type": "application/json"}
        command = "POST"
        client_address = ("127.0.0.1", 0)

    handler = _PostHandler()
    handler.path = path
    routes.handle_post(handler, urlparse(path))
    return replies


def _only(replies):
    assert len(replies) == 1, replies
    return replies[0]


# ── happy path ───────────────────────────────────────────────────────────────
def test_respond_delivers_to_waiting_worker_and_returns_safe_status(monkeypatch, sp, tmp_path):
    """A real worker waits on the callback; the HTTP respond hands it the value,
    the worker persists via a stubbed save, and the response carries no secret."""
    saved = {}
    monkeypatch.setattr(
        "hermes_cli.config.save_env_value_secure",
        lambda key, value: saved.update(key=key, value=value) or {"success": True, "stored_as": key, "validated": False},
    )
    cb = sp.make_capture_callback(session_id=SID, stream_id=STREAM, profile="default", profile_home=str(tmp_path), timeout=10)
    box = {}
    t = threading.Thread(target=lambda: box.update(r=cb(VAR, "Enter", {"skill_name": "demo"})))
    t.start()
    # Wait until the worker is blocked and the prompt is pending.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not sp.get_pending(SID):
        time.sleep(0.01)
    pending = sp.get_pending(SID)
    assert pending and pending["env_var"] == VAR

    kind, status, payload = _only(_post(monkeypatch, "/api/secret/respond", {
        "session_id": SID, "secret_id": pending["secret_id"], "stream_id": STREAM, "value": CANARY,
    }, profile_home=str(tmp_path)))
    t.join(10)

    assert status == 200 and payload["ok"] is True and payload["accepted"] is True
    assert payload["stored_as"] == VAR
    # No secret in the response, anywhere.
    assert CANARY not in repr(payload)
    # The worker received and persisted exactly the delivered value.
    assert saved == {"key": VAR, "value": CANARY}
    # The result handed back to the Agent carries no raw value either.
    assert CANARY not in repr(box["r"])


# ── cross-profile refusal (the dispatch gate) ────────────────────────────────
def test_respond_cross_profile_refused_before_delivery(monkeypatch, sp):
    """A session owned by another profile is refused 409 at the guard, before the
    handler runs — so no value can be delivered to the other profile's worker."""
    e = sp.register_pending(SID, {"env_var": VAR, "session_id": SID, "stream_id": STREAM})
    kind, status, payload = _only(_post(
        monkeypatch, "/api/secret/respond",
        {"session_id": SID, "secret_id": e.secret_id, "stream_id": STREAM, "value": CANARY},
        visible=False, session_profile="other-profile",
    ))
    assert status == 409
    assert payload.get("code") == "session_profile_mismatch"
    # The prompt is untouched and no value was consumed.
    assert sp.get_pending(SID) is not None
    assert e._value is None and not e.consumed


# ── stale / replay / wrong-stream (handler checks) ───────────────────────────
def test_respond_stale_secret_id_409(monkeypatch, sp):
    sp.register_pending(SID, {"env_var": VAR, "session_id": SID, "stream_id": STREAM})
    _, status, payload = _only(_post(monkeypatch, "/api/secret/respond", {
        "session_id": SID, "secret_id": "wrong-id", "stream_id": STREAM, "value": CANARY,
    }))
    assert status == 409 and payload["stale"] is True and payload["reason"] == "stale"


def test_respond_wrong_stream_409(monkeypatch, sp):
    e = sp.register_pending(SID, {"env_var": VAR, "session_id": SID, "stream_id": STREAM})
    _, status, payload = _only(_post(monkeypatch, "/api/secret/respond", {
        "session_id": SID, "secret_id": e.secret_id, "stream_id": "some-other-stream", "value": CANARY,
    }))
    assert status == 409 and payload["reason"] == "wrong_stream"


def test_respond_replay_409(monkeypatch, sp):
    """A value delivered once cannot be replayed (single-use prompt id)."""
    monkeypatch.setattr(
        "hermes_cli.config.save_env_value_secure",
        lambda key, value: {"success": True, "stored_as": key, "validated": False},
    )
    cb = sp.make_capture_callback(session_id=SID, stream_id=STREAM, timeout=10)
    t = threading.Thread(target=lambda: cb(VAR, "Enter", {}))
    t.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not sp.get_pending(SID):
        time.sleep(0.01)
    sid_meta = sp.get_pending(SID)
    first = _only(_post(monkeypatch, "/api/secret/respond", {
        "session_id": SID, "secret_id": sid_meta["secret_id"], "stream_id": STREAM, "value": CANARY,
    }))
    t.join(10)
    assert first[1] == 200
    replay = _only(_post(monkeypatch, "/api/secret/respond", {
        "session_id": SID, "secret_id": sid_meta["secret_id"], "stream_id": STREAM, "value": CANARY,
    }))
    assert replay[1] == 409 and replay[2]["stale"] is True


def test_respond_missing_value_is_400(monkeypatch, sp):
    e = sp.register_pending(SID, {"env_var": VAR, "session_id": SID, "stream_id": STREAM})
    reply = _only(_post(monkeypatch, "/api/secret/respond", {
        "session_id": SID, "secret_id": e.secret_id, "stream_id": STREAM,
    }))
    assert reply[0] == "bad" and reply[1] == 400
    assert e._value is None  # nothing delivered


# ── cancel (the Skip button) ─────────────────────────────────────────────────
def test_respond_cancel_unblocks_worker_as_skipped(monkeypatch, sp):
    save_calls = []
    monkeypatch.setattr(
        "hermes_cli.config.save_env_value_secure",
        lambda key, value: save_calls.append(key) or {"success": True, "stored_as": key},
    )
    cb = sp.make_capture_callback(session_id=SID, stream_id=STREAM, timeout=10)
    box = {}
    t = threading.Thread(target=lambda: box.update(r=cb(VAR, "Enter", {})))
    t.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not sp.get_pending(SID):
        time.sleep(0.01)
    meta = sp.get_pending(SID)
    _, status, payload = _only(_post(monkeypatch, "/api/secret/respond", {
        "session_id": SID, "secret_id": meta["secret_id"], "stream_id": STREAM, "cancel": True,
    }))
    t.join(10)
    assert status == 200 and payload["cancelled"] is True
    assert box["r"]["skipped"] is True
    assert save_calls == []  # cancel never persists


# ── pending GET carries metadata only ────────────────────────────────────────
def test_pending_get_returns_metadata_only(monkeypatch, sp):
    import api.routes as routes
    sp.register_pending(SID, {
        "env_var": VAR, "prompt": "Enter", "session_id": SID, "stream_id": STREAM,
        "profile_home": "/a/private/home", "profile": "default", "skill_name": "demo",
    })
    replies = []
    monkeypatch.setattr(routes, "j", lambda _h, obj, *a, **k: replies.append(obj) or True)
    monkeypatch.setattr(routes, "bad", lambda _h, msg, *a, **k: replies.append({"error": msg}) or True)
    monkeypatch.setattr("api.profiles.get_active_hermes_home", lambda: "/a/private/home", raising=False)

    class _H:
        headers = {}
        command = "GET"
        client_address = ("127.0.0.1", 0)

    h = _H()
    path = f"/api/secret/pending?session_id={SID}"
    h.path = path
    routes._handle_secret_pending(h, urlparse(path))
    assert replies and replies[0]["pending"]["env_var"] == VAR
    assert "profile_home" not in replies[0]["pending"]
    assert CANARY not in repr(replies[0])
