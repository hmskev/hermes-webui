"""Protected credential-prompt capture: state machine, worker-context binding,
profile-scoped persistence, and secret non-leakage.

These pin the WebUI half of the missing "protected credential prompt" flow. The
installed Agent routes a skill's missing ``required_environment_variables``
through the ``tools.skills_tool._turn_secret_capture`` ContextVar
(``tools/skills_tool_setup.py::_capture_required_environment_variables``). Before
this change the WebUI never bound a callback, so a gateway surface fell back to
the "secret entry is not available" hint and the browser could never supply the
value. ``api.secret_prompt.make_capture_callback`` binds that callback for a turn
and persists the delivered value in the owning profile's context.

Security properties under test:
  * the bound callback is visible to a tool WORKER thread via the same
    ``contextvars.copy_context()`` the Agent uses (``tools/thread_context.py``),
  * a delivered value is written to the owning profile's ``.env`` and NOT into
    ``os.environ`` (no cross-profile leak under multiplexing),
  * the value never appears in the publishable prompt view, the SSE payload, or
    the result handed back to the Agent,
  * cancel / timeout / stale / replay / wrong-stream / supersede all fail closed.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
import threading
import time

import pytest


CANARY = "sk-canary-DO-NOT-LEAK-7f3a9b2c1d"
VAR = "HERMES_WEBUI_SECRET_CANARY_KEY"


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


@pytest.fixture()
def isolated_home(tmp_path, monkeypatch):
    """A target profile home, deliberately DIFFERENT from the process's own
    ambient ``HERMES_HOME``.

    Earlier versions of this fixture pinned the process-wide ``HERMES_HOME``
    env var to this directory, which made the "saved to the right home, not
    to os.environ" assertions pass for the wrong reason: the whole test
    process's own notion of its home was swapped to match, so a save path
    that (bug) wrote straight through the ambient environment rather than the
    per-turn ``set_hermes_home_override``/``set_secret_scope``/
    ``set_multiplex_context`` primitives would have passed just as well. A
    multiplexed WebUI server can never do that per-request swap (concurrent
    requests for other profiles share the one process), so a test that
    depends on it proves nothing about the real isolation contract.

    Here the ambient ``HERMES_HOME`` stays pointed at a DECOY directory (the
    server's own launch-profile home) for the whole test; only the
    turn-scoped capture path -- exercised through ``profile_home=`` -- may
    ever land the value in the real target directory.
    """
    decoy_home = tmp_path / "process-launch-profile-home"
    decoy_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(decoy_home))
    home = tmp_path / "profile-home"
    home.mkdir()
    # Keep the capture var out of the ambient environment so the "not in
    # os.environ" assertion is meaningful.
    monkeypatch.delenv(VAR, raising=False)
    # Drop any cached .env read so load_env sees this fresh home.
    with contextlib.suppress(Exception):
        from agent.secret_scope import invalidate_env_file_cache
        invalidate_env_file_cache()
    return home


def _wait_pending(sp, sid, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pending = sp.get_pending(sid)
        if pending:
            return pending
        time.sleep(0.01)
    raise AssertionError("secret prompt never became pending")


# ── worker-context binding + profile-scoped save ────────────────────────────
class TestWorkerContextCapture:
    def test_bound_callback_visible_in_worker_thread(self, sp):
        """The ContextVar the Agent reads must be visible to a tool worker thread
        started with ``contextvars.copy_context()`` — the root-cause fix."""
        from tools import skills_tool

        cb = sp.make_capture_callback(session_id="s", stream_id="st", timeout=1)
        seen = {}
        with skills_tool.bind_turn_secret_capture(cb):
            assert skills_tool._turn_secret_capture.get() is cb
            ctx = contextvars.copy_context()

            def _worker():
                seen["cb"] = skills_tool._turn_secret_capture.get()

            t = threading.Thread(target=lambda: ctx.run(_worker))
            t.start()
            t.join(5)
        assert seen["cb"] is cb, "worker thread did not inherit the bound callback"
        # Binding is turn-scoped: it is gone once the context manager exits.
        assert skills_tool._turn_secret_capture.get() is None

    def test_capture_saves_canary_to_profile_env_only(self, sp, isolated_home):
        """End-to-end through the Agent's real capture function, in a worker
        thread: the delivered canary lands in this profile's ``.env`` and never
        in ``os.environ``, and the Agent sees a value-free success result."""
        from tools import skills_tool, skills_tool_setup
        from hermes_cli.config import load_env

        sid, stream = "sess-capture", "stream-capture"
        cb = sp.make_capture_callback(
            session_id=sid, stream_id=stream, profile_home=str(isolated_home),
            profile="default", cancel_fn=lambda: False, timeout=10,
        )
        box = {}

        def _run_capture():
            with skills_tool.bind_turn_secret_capture(cb):
                ctx = contextvars.copy_context()

                def _worker():
                    box["result"] = ctx.run(
                        skills_tool_setup._capture_required_environment_variables,
                        "demo-skill",
                        [{"name": VAR, "prompt": f"Enter {VAR}", "required_for": "demo API"}],
                    )

                t = threading.Thread(target=_worker)
                t.start()
                # Deliver from the responder side once the worker is blocked.
                pending = _wait_pending(sp, sid)
                assert pending["env_var"] == VAR
                delivered = sp.deliver(sid, pending["secret_id"], CANARY, stream_id=stream, profile_home=str(isolated_home))
                assert delivered.get("accepted") is True
                t.join(10)

        _run_capture()

        # The Agent's capture reports the var captured (nothing remaining).
        result = box["result"]
        assert result["missing_names"] == [], result
        assert result["setup_skipped"] is False

        # Persisted to THIS profile's .env via the canonical credential path ...
        assert (isolated_home / ".env").read_text().find(CANARY) != -1
        # ... and NOT written into the process's own AMBIENT home (the decoy
        # launch-profile home the `isolated_home` fixture leaves HERMES_HOME
        # pointed at) -- the turn-scoped override, not the ambient env, must
        # have been what routed this write.
        decoy_env = isolated_home.parent / "process-launch-profile-home" / ".env"
        assert not decoy_env.exists() or CANARY not in decoy_env.read_text()
        assert load_env().get(VAR) != CANARY, (
            "the save must not be visible through the process's own ambient "
            "HERMES_HOME -- only through the owning profile's home"
        )
        # ... and NOT written into any OTHER profile's store either.
        sibling = isolated_home.parent / "other-profile-home"
        sibling.mkdir(exist_ok=True)
        assert not (sibling / ".env").exists() or CANARY not in (sibling / ".env").read_text()
        # The value handed back to the Agent (and thence anywhere the model could
        # see) never contains the raw secret.
        assert CANARY not in repr(result)

    def test_unbound_capture_does_not_capture(self, sp):
        """Before the fix (no callback bound), the Agent's capture leaves the var
        in ``missing_names`` — this is the gap the binding closes."""
        from tools import skills_tool, skills_tool_setup

        # Guarantee no process-global callback is installed either.
        assert skills_tool._turn_secret_capture.get() is None
        prior = skills_tool._secret_capture_callback
        skills_tool._secret_capture_callback = None
        try:
            result = skills_tool_setup._capture_required_environment_variables(
                "demo-skill", [{"name": VAR, "prompt": f"Enter {VAR}"}]
            )
        finally:
            skills_tool._secret_capture_callback = prior
        assert VAR in result["missing_names"], result


# ── non-leakage ─────────────────────────────────────────────────────────────
class TestNoSecretLeak:
    def test_public_view_and_sse_never_carry_value(self, sp):
        sid = "sess-leak"
        sub = sp.sse_subscribe(sid)
        entry = sp.register_pending(sid, {
            "env_var": VAR, "prompt": "Enter", "session_id": sid, "stream_id": "x",
            "profile_home": "/secret/home/path", "profile": "default",
        })
        # The publishable view carries metadata only.
        pub = sp.get_pending(sid)
        assert CANARY not in repr(pub)
        assert "profile_home" not in pub, "internal binding must not be published"
        # The SSE notify emitted on register carries the same metadata only.
        msg = sub.get(timeout=1)
        assert msg["pending"] and CANARY not in repr(msg)
        assert "profile_home" not in msg["pending"]
        # The entry starts with no held value; only a delivery populates it, and
        # report_save_result (worker side) wipes it — see test_report_save_result.
        assert entry._value is None

    def test_report_save_result_strips_value(self, sp):
        sid = "sess-strip"
        entry = sp.register_pending(sid, {"env_var": VAR, "session_id": sid, "stream_id": "x"})
        entry._value = CANARY
        sp.report_save_result(entry, {"success": True, "stored_as": VAR})
        assert entry._value is None
        assert CANARY not in repr(entry.result)


# ── fail-closed: stale / replay / wrong-stream / supersede ──────────────────
class TestFailClosed:
    def test_stale_secret_id_denied(self, sp):
        sid = "sess-stale"
        sp.register_pending(sid, {"env_var": VAR, "session_id": sid, "stream_id": "x"})
        out = sp.deliver(sid, "not-the-id", CANARY, stream_id="x", profile_home="")
        assert out == {"accepted": False, "reason": "stale"}
        assert sp.get_pending(sid) is not None  # prompt stays open

    def test_wrong_stream_denied(self, sp):
        sid = "sess-wrongstream"
        e = sp.register_pending(sid, {"env_var": VAR, "session_id": sid, "stream_id": "owner-stream"})
        out = sp.deliver(sid, e.secret_id, CANARY, stream_id="other-stream", profile_home="")
        assert out["accepted"] is False and out["reason"] == "wrong_stream"
        assert sp.get_pending(sid) is not None

    def test_wrong_profile_home_denied(self, sp):
        """A stream/prompt id match alone is not enough: the exact owning
        profile home must also match, so a renamed/retargeted profile sharing
        the same session/stream ids cannot pull the value in."""
        sid = "sess-wrongprofile"
        e = sp.register_pending(sid, {
            "env_var": VAR, "session_id": sid, "stream_id": "x", "profile_home": "/home/alice",
        })
        out = sp.deliver(sid, e.secret_id, CANARY, stream_id="x", profile_home="/home/mallory")
        assert out["accepted"] is False and out["reason"] == "profile_mismatch"
        assert sp.get_pending(sid) is not None
        assert e._value is None and not e.consumed

    def test_missing_stream_id_denied(self, sp):
        """stream_id is mandatory, not an optional client field: omitting it
        must never be treated as "skip the check"."""
        sid = "sess-nostream"
        e = sp.register_pending(sid, {"env_var": VAR, "session_id": sid, "stream_id": "x"})
        out = sp.deliver(sid, e.secret_id, CANARY, stream_id=None, profile_home="")
        assert out["accepted"] is False and out["reason"] == "stream_id_required"
        assert sp.get_pending(sid) is not None

    def test_replay_denied_after_delivery(self, sp):
        sid = "sess-replay"
        e = sp.register_pending(sid, {"env_var": VAR, "session_id": sid, "stream_id": "x"})
        first = sp.deliver(sid, e.secret_id, CANARY, stream_id="x", profile_home="")
        assert first.get("accepted") is True
        # The entry is single-use and already removed from the pending map.
        assert sp.get_pending(sid) is None
        replay = sp.deliver(sid, e.secret_id, CANARY, stream_id="x", profile_home="")
        assert replay["accepted"] is False
        assert replay["reason"] in ("not_found", "already_answered")

    def test_expired_submission_refused_even_if_matched(self, sp):
        """The deadline is enforced atomically at acceptance time, under the
        same lock as the match check -- not just by the worker-side waiter,
        which could already have stopped listening."""
        sid = "sess-expired"
        e = sp.register_pending(sid, {
            "env_var": VAR, "session_id": sid, "stream_id": "x",
            "requested_at": time.time() - 1000, "timeout_seconds": 1,
        })
        assert e.public_data["expires_at"] < time.time()
        out = sp.deliver(sid, e.secret_id, CANARY, stream_id="x", profile_home="")
        assert out["accepted"] is False and out["reason"] == "expired"
        assert e._value is None and not e.delivered
        # The prompt is retired, not left dangling for a later mismatched replay.
        assert sp.get_pending(sid) is None

    def test_delivery_wins_race_against_concurrent_stop(self, sp):
        """If a value is delivered the SAME instant a Stop/cancel request is
        observed, the delivery must win: a dropped-on-the-floor delivered
        value would strand the raw secret in ``entry._value`` (never wiped,
        since ``report_save_result`` would never run) and leave the HTTP
        responder blocking its full handshake timeout before falling back to
        ``pending_confirmation`` despite a value that was never persisted."""
        sid = "sess-race"
        e = sp.register_pending(sid, {"env_var": VAR, "session_id": sid, "stream_id": "x"})
        # Simulate: deliver() has already landed (value_event set, delivered
        # True) in the instant before the worker's loop observes cancel_fn().
        delivered = sp.deliver(sid, e.secret_id, CANARY, stream_id="x", profile_home="")
        assert delivered.get("accepted") is True

        cancel_calls = {"n": 0}

        def _cancel_fn():
            cancel_calls["n"] += 1
            return True  # a Stop request is also pending, concurrently

        value, was_delivered = sp.await_value(e, timeout=5, cancel_fn=_cancel_fn)
        assert was_delivered is True, "a concurrently-landed delivery must not be dropped as a cancel"
        assert value == CANARY
        # cancel_fn must never even be consulted once the event is already set.
        assert cancel_calls["n"] == 0

    def test_supersede_cancels_earlier_prompt(self, sp):
        sid = "sess-supersede"
        first = sp.register_pending(sid, {"env_var": "A", "session_id": sid, "stream_id": "x"})
        second = sp.register_pending(sid, {"env_var": "B", "session_id": sid, "stream_id": "x"})
        # The earlier prompt's waiter is unblocked (as cancelled).
        assert first.value_event.is_set()
        assert not first.delivered
        assert sp.get_pending(sid)["secret_id"] == second.secret_id


# ── cancel / timeout through the capture callback ───────────────────────────
class TestCancelAndTimeout:
    def test_cancel_unblocks_worker_as_skipped(self, sp, isolated_home):
        from hermes_cli.config import load_env

        sid, stream = "sess-cancel", "stream-cancel"
        cb = sp.make_capture_callback(session_id=sid, stream_id=stream,
                                      profile_home=str(isolated_home), timeout=10)
        box = {}
        t = threading.Thread(target=lambda: box.update(r=cb(VAR, "Enter", {"skill_name": "s"})))
        t.start()
        pending = _wait_pending(sp, sid)
        out = sp.cancel(sid, pending["secret_id"], stream_id=stream, profile_home=str(isolated_home))
        assert out["accepted"] is True and out["cancelled"] is True
        t.join(10)
        assert box["r"]["skipped"] is True
        assert box["r"]["success"] is True  # a skip is not an error
        # Nothing was persisted.
        assert load_env().get(VAR) != CANARY

    def test_timeout_skips_and_retires(self, sp, isolated_home):
        sid, stream = "sess-timeout", "stream-timeout"
        cb = sp.make_capture_callback(session_id=sid, stream_id=stream,
                                      profile_home=str(isolated_home), timeout=0)
        # timeout=0 means "unlimited" to await_value, so drive the deadline via
        # cancel_fn instead to make the no-response path deterministic.
        cb = sp.make_capture_callback(session_id=sid, stream_id=stream,
                                      profile_home=str(isolated_home),
                                      cancel_fn=lambda: True, timeout=5)
        out = cb(VAR, "Enter", {"skill_name": "s"})
        assert out["skipped"] is True
        # The entry is retired so a late browser delivery cannot match it.
        assert sp.get_pending(sid) is None
        late = sp.deliver(sid, "whatever", CANARY, stream_id=stream, profile_home=str(isolated_home))
        assert late["accepted"] is False

    def test_clear_pending_unblocks_and_notifies(self, sp):
        sid = "sess-clear"
        sub = sp.sse_subscribe(sid)
        e = sp.register_pending(sid, {"env_var": VAR, "session_id": sid, "stream_id": "x"})
        sub.get(timeout=1)  # drain the register notify
        cleared = sp.clear_pending(sid)
        assert cleared == 1
        assert e.value_event.is_set() and not e.delivered
        assert sp.get_pending(sid) is None
        assert sub.get(timeout=1) == {"pending": None}
