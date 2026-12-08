"""Behavioral (execution, not string-match) tests for the credential-prompt
card's client-side logic.

``tests/_secret_card_node_harness.js`` extracts the self-contained secret-card
module out of ``static/messages.js`` and actually RUNS it in a minimal fake-DOM
sandbox under Node, with a controllable mock ``api()`` — so owner-snapshot
ordering, stale-async-response handling, and confirmed-vs-unconfirmed toast
gating are exercised as real control flow, not grepped for.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

_HERE = os.path.dirname(__file__)
_HARNESS = os.path.join(_HERE, "_secret_card_node_harness.js")


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_secret_card_behavioral_scenarios():
    proc = subprocess.run(["node", _HARNESS], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stdout + "\n" + proc.stderr
    payload = json.loads(proc.stdout)
    failed = [r for r in payload["results"] if not r["pass"]]
    assert not failed, json.dumps(failed, indent=2)
    # Guard against the harness itself silently losing scenarios (e.g. a typo
    # in a scenario name swallowing an exception before `check()` runs).
    assert payload["total"] >= 9
