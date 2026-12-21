"""Real installed-runtime smoke test for the profile-scoped secret save path.

Mirrors the parent reviewer's own ad hoc fixture
(``/home/hermes/profiles/developer/work/smoke-webui-real-harness.py``, which this
repo must not modify) but drives ``api.secret_prompt.deliver`` through its
*current*, hardened signature -- the real installed ``hermes-agent`` runtime
(home override + stamped secret scope + ``set_multiplex_context(True)``), not
mocks, and for the DEFAULT/root profile specifically (the case
``_publish_env_value`` would otherwise treat as "no scope -> publish to
os.environ").

Runs as a subprocess so the real module-level home/scope mutation this proves
safe never touches this test process's own environment.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap

import pytest

_AGENT_ROOT = "/home/hermes/.hermes/hermes-agent"


def _run_smoke(tmp_path, *, profile_home_kwarg: str) -> dict:
    home = tmp_path / "default-profile-home"
    home.mkdir()
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = textwrap.dedent(f"""
        import contextvars, json, os, sys, threading, time
        from pathlib import Path
        HOME = Path({str(home)!r})
        os.environ['HERMES_HOME'] = str(HOME)
        os.environ['HERMES_BASE_HOME'] = str(HOME.parent)
        os.environ['HERMES_CONFIG_PATH'] = str(HOME / 'config.yaml')
        sys.path.insert(0, {_AGENT_ROOT!r})
        sys.path.insert(0, {repo_root!r})
        from tools.skills_tool import bind_turn_secret_capture
        from tools.skills_tool_setup import _capture_required_environment_variables
        from api.secret_prompt import make_capture_callback, get_pending, deliver
        from hermes_cli.config import load_env

        VAR = 'WEBUI_SMOKE_DEFAULT_PROFILE_CANARY'
        VALUE = 'synthetic-fixture-value-never-a-real-credential'
        os.environ.pop(VAR, None)

        callback = make_capture_callback(
            session_id='smoke-default-profile', stream_id='smoke-default-run',
            profile_home=str(HOME), profile='default', timeout=10,
        )
        box = {{}}
        with bind_turn_secret_capture(callback):
            ctx = contextvars.copy_context()
            def capture():
                box['result'] = ctx.run(
                    _capture_required_environment_variables, 'synthetic-fixture',
                    [{{'name': VAR, 'prompt': 'Synthetic fixture only'}}],
                )
            thread = threading.Thread(target=capture)
            thread.start()
            deadline = time.monotonic() + 8
            pending = None
            while time.monotonic() < deadline:
                pending = get_pending('smoke-default-profile')
                if pending:
                    break
                time.sleep(.01)
            if not pending:
                raise RuntimeError('No prompt opened')
            response = deliver(
                'smoke-default-profile', pending['secret_id'], VALUE,
                stream_id='smoke-default-run', {profile_home_kwarg}
            )
            thread.join(12)

        result = {{
            'thread_finished': not thread.is_alive(),
            'harness_requirement_cleared': box.get('result', {{}}).get('missing_names') == [],
            'saved_to_target_profile': load_env().get(VAR) == VALUE,
            'not_in_process_environ': VALUE not in os.environ.values(),
            'response_accepted': bool(response.get('accepted')),
            'response_value_free': VALUE not in json.dumps(response),
            'metadata_value_free': VALUE not in json.dumps(pending),
            'env_mode': oct((HOME / '.env').stat().st_mode & 0o777) if (HOME / '.env').exists() else None,
        }}
        print(json.dumps(result))
    """)
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True, text=True, timeout=30,
        env={**os.environ, "PYTHONPATH": ""},
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


@pytest.mark.skipif(not os.path.isdir(_AGENT_ROOT), reason="installed hermes-agent runtime not present")
def test_default_profile_save_never_reaches_process_environ(tmp_path):
    """The default/root profile is the exact case the installed
    ``_publish_env_value`` mirror otherwise treats as unrouted (scope present,
    not "serving a routed profile") and would publish into the SHARED
    ``os.environ`` -- this must not happen for a WebUI-captured secret."""
    result = _run_smoke(tmp_path, profile_home_kwarg="profile_home=str(HOME)")
    assert result["thread_finished"]
    assert result["harness_requirement_cleared"]
    assert result["saved_to_target_profile"]
    assert result["not_in_process_environ"]
    assert result["response_accepted"]
    assert result["response_value_free"]
    assert result["metadata_value_free"]
    assert result["env_mode"] == "0o600"


@pytest.mark.skipif(not os.path.isdir(_AGENT_ROOT), reason="installed hermes-agent runtime not present")
def test_safety_primitives_unavailable_fails_closed(tmp_path, monkeypatch):
    """If the installed runtime ever drops the home-override/secret-scope/
    multiplex-context primitives this module relies on, the save must refuse
    (fail closed) rather than fall through to an unscoped, unprotected write."""
    import importlib

    import api.secret_prompt as sp
    importlib.reload(sp)

    monkeypatch.setattr(sp, "SecretSafetyUnsupported", sp.SecretSafetyUnsupported)

    def _boom(*a, **k):
        raise ImportError("primitives unavailable in this build")

    # Simulate an installed runtime that no longer exposes the scope helpers:
    # the import inside _persist_secret_value must raise, and the capture
    # callback must report a safe failure, never a bare unscoped save.
    with monkeypatch.context() as m:
        m.setitem(sys.modules, "hermes_constants", None)
        with pytest.raises(sp.SecretSafetyUnsupported):
            sp._persist_secret_value("VAR", "value", "/some/home")
