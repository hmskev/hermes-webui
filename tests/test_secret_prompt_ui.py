"""Wiring + UI pins for the protected credential prompt.

Static-analysis checks (mirroring ``test_4504_clarify_stuck_on_expiry``) that:
  * ``api.streaming`` binds the turn-scoped capture callback around the agent
    run, publishes only the non-secret view over SSE, and releases + clears the
    prompt on teardown and on cancel/stop,
  * the browser card uses a MASKED input, never persists the value to
    localStorage / the transcript / the URL, wipes it on every exit, sanitises
    the skill-supplied help link, and builds its text with ``textContent`` (no
    HTML injection from skill frontmatter), and
  * the ``secret`` event is on the run-journal replay list (reconnect) and the
    pending check runs on session mount/switch.
"""

from __future__ import annotations

import os

import pytest


_HERE = os.path.dirname(__file__)
_STREAMING = os.path.join(_HERE, "..", "api", "streaming.py")
_ROUTES = os.path.join(_HERE, "..", "api", "routes.py")
_MESSAGES = os.path.join(_HERE, "..", "static", "messages.js")
_STYLE = os.path.join(_HERE, "..", "static", "style.css")
_I18N = os.path.join(_HERE, "..", "static", "i18n.js")


def _read(path):
    with open(path) as f:
        return f.read()


# ── streaming binding / teardown / cancel ───────────────────────────────────
class TestStreamingBinding:
    @pytest.fixture(autouse=True)
    def _load(self):
        self.src = _read(_STREAMING)

    def test_binds_turn_scoped_capture_around_run(self):
        assert "bind_turn_secret_capture" in self.src, (
            "streaming must bind the Agent's turn-scoped secret-capture ContextVar "
            "so a WebUI turn becomes a real credential-capture surface."
        )
        assert "make_capture_callback" in self.src
        assert "_secret_capture_cm.__enter__()" in self.src

    def test_publishes_only_non_secret_view_over_sse(self):
        # The notify callback forwards the registry's public view verbatim.
        assert "put('secret', secret_data)" in self.src

    def test_releases_and_unregisters_on_teardown(self):
        assert "_secret_capture_cm.__exit__(None, None, None)" in self.src
        assert "_unreg_secret_notify(session_id)" in self.src

    def test_clears_pending_secret_on_cancel(self):
        assert "from api.secret_prompt import clear_pending as _clear_secret_pending" in self.src
        assert "_clear_secret_pending(_secret_session_id)" in self.src


class TestRoutesWiring:
    @pytest.fixture(autouse=True)
    def _load(self):
        self.src = _read(_ROUTES)

    def test_respond_route_registered(self):
        assert '"/api/secret/respond"' in self.src
        assert "_handle_secret_respond" in self.src

    def test_pending_and_stream_routes_registered(self):
        assert '"/api/secret/pending"' in self.src
        assert '"/api/secret/stream"' in self.src

    def test_respond_never_logs_value(self):
        body = self.src[self.src.index("def _handle_secret_respond"):]
        body = body[: body.index("\ndef ")]
        # The handler must not route the value through logging.
        assert "logger" not in body or "value" not in body.split("logger", 1)[1][:200]
        # And must hand the value straight to the registry, then drop it.
        assert "del value" in body


# ── browser card ─────────────────────────────────────────────────────────────
class TestSecretCardJS:
    @pytest.fixture(autouse=True)
    def _load(self):
        self.js = _read(_MESSAGES)

    def _fn(self, name):
        start = self.js.index(name)
        # crude bound: next top-level function/async function after this one
        after = self.js[start + len(name):]
        ends = [after.index(m) for m in ("\nfunction ", "\nasync function ") if m in after]
        end = min(ends) if ends else len(after)
        return after[:end]

    def test_input_is_masked(self):
        body = self._fn("function _ensureSecretCardDom(")
        assert 'input.type = "password"' in body, "credential input must be masked"
        assert 'input.autocomplete = "off"' in body

    def test_respond_posts_value_and_wipes_input(self):
        body = self._fn("async function respondSecret(")
        assert '"/api/secret/respond"' in body
        assert "secret_id" in body and "stream_id" in body
        # The value must be wiped from the DOM after submit, win or lose.
        assert "input.value = ''" in body

    def test_value_never_persisted_client_side(self):
        # The whole module must not stash a secret value in storage/url, and the
        # masked value must never be pushed into the transcript (S.messages).
        card_region = self.js[self.js.index("Protected credential prompt"):]
        card_region = card_region[: card_region.index("var _clarifyEventSource")]
        assert "localStorage.setItem" not in card_region
        assert "sessionStorage.setItem" not in card_region
        assert "S.messages.push" not in card_region, (
            "the credential value must never be echoed into the transcript"
        )

    def test_cancel_posts_cancel_flag(self):
        body = self._fn("async function cancelSecret(")
        assert "cancel: true" in body
        assert "hideSecretCard()" in body

    def test_help_link_sanitised(self):
        body = self._fn("function _safeSecretHelpLink(")
        assert "https?:\\/\\/" in body or "https?://" in body, (
            "only http(s) help URLs may become clickable links"
        )

    def test_no_innerhtml_injection_of_meta(self):
        # The card builds text via textContent; the only innerHTML is the static
        # inline lock SVG. Skill/profile/env strings must never reach innerHTML.
        card_region = self.js[self.js.index("function _ensureSecretCardDom("):]
        card_region = card_region[: card_region.index("function showSecretForSession(")]
        # Exactly one innerHTML assignment, and it is the constant SVG markup.
        assert card_region.count("innerHTML") == 1
        assert 'lock.innerHTML =' in card_region

    def test_secret_sse_and_replay_and_mount(self):
        assert "source.addEventListener('secret'" in self.js
        assert "'approval','clarify','secret'" in self.js, (
            "'secret' must be on the run-journal replay list for reconnect"
        )
        assert "checkSecretPendingOnce(sid)" in self.js

    def test_secret_polling_wired_into_session_switch(self):
        # A real fallback-poll lifecycle (mirroring approval/clarify) so an
        # external-browser resolution or an expiry reaches a reconnecting or
        # session-switching tab's card without a page reload.
        assert "function startSecretPolling(sid)" in self.js
        assert "function stopSecretPolling()" in self.js
        assert "function stopSecretPollingForSession(sid)" in self.js
        mount_sites = self.js.count("startSecretPolling(sid)") + self.js.count("startSecretPolling(activeSid)")
        assert mount_sites >= 2, "startSecretPolling must be wired at session-mount call sites"

    def test_secret_card_hidden_on_session_switch_teardown(self):
        sessions_js = _read(os.path.join(_HERE, "..", "static", "sessions.js"))
        assert "if(typeof stopSecretPolling==='function') stopSecretPolling();" in sessions_js
        assert "if(typeof hideSecretCard==='function') hideSecretCard();" in sessions_js

    def test_no_success_toast_without_confirmed_store(self):
        body = self._fn("async function respondSecret(")
        assert "result.stored === true" in body, (
            "a success toast must require an explicit confirmed store, not just ok:true"
        )

    def test_cancel_snapshots_owner_before_hide(self):
        body = self._fn("async function cancelSecret(")
        snapshot_idx = body.index("const secretId = _secretId;")
        stream_idx = body.index("const streamId = _secretStreamId;")
        hide_idx = body.index("hideSecretCard();")
        assert snapshot_idx < hide_idx and stream_idx < hide_idx, (
            "the owner (secret_id/stream_id) must be read BEFORE hideSecretCard() "
            "clears them, or cancel sends an empty stream_id"
        )


class TestCardStylingAndI18n:
    def test_css_present(self):
        css = _read(_STYLE)
        assert ".secret-card" in css and ".secret-input" in css
        assert "@media (max-width:560px)" in css  # mobile responsive rules

    def test_i18n_keys_present(self):
        i18n = _read(_I18N)
        for key in ("secret_heading", "secret_save", "secret_skip", "secret_hint"):
            assert key in i18n, f"missing i18n key {key}"
