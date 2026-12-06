"""Regression tests for the API turn watchdog (Dec 2026 incident).

An Open WebUI turn that orchestrated subagents was killed by a flat
wall-clock cap (``asyncio.wait_for(HERMES_API_MAX_TURN_SECONDS=1800)`` in
``gateway/platforms/api_server.py``) and finalised with 0 chars, so the chat
showed an empty assistant bubble with no error:

    [api_server] chat completion chatcmpl-dfae524c1e334... exceeded 1800s;
    finalising partial turn (0 chars)

The cap is now inactivity-based, mirroring the gateway path
(``gateway/run.py``), and a parent blocked inside ``delegate_task`` is never
judged on its own idleness.  This suite pins the three guarantees that matter:

1. an orchestrator waiting on children is not stopped by the idle cap;
2. a genuinely stalled turn still dies, and a runaway one still hits a ceiling;
3. a stopped turn always produces user-visible text, never "".
"""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from gateway.platforms.api_server import (  # noqa: E402
    _agent_has_active_subagents,
    _api_turn_float_env,
    _format_turn_duration,
    _turn_timeout_note,
    _turn_watchdog_verdict,
)

CAPS = {"idle_cap": 1800.0, "hard_cap": 7200.0, "hard_cap_delegating": 21600.0}


# --- verdict: the normal, healthy cases -----------------------------------

def test_busy_turn_keeps_running():
    assert _turn_watchdog_verdict(600, 3, False, **CAPS) is None


def test_long_but_active_turn_keeps_running():
    # 90 minutes in, streaming tokens 2s ago: the old flat cap killed this.
    assert _turn_watchdog_verdict(5400, 2, False, **CAPS) is None


# --- verdict: stalls and ceilings still fire ------------------------------

def test_stalled_turn_is_stopped():
    assert _turn_watchdog_verdict(2000, 1800, False, **CAPS) == "idle"


def test_idle_cap_is_exclusive_of_elapsed_time():
    # Short turn, but wedged for longer than the idle cap -> still stopped.
    assert _turn_watchdog_verdict(1810, 1805, False, **CAPS) == "idle"


def test_runaway_active_turn_hits_hard_ceiling():
    # Never idle (a tool-call loop), so only the ceiling can stop it.
    assert _turn_watchdog_verdict(7200, 1, False, **CAPS) == "hard"


# --- verdict: delegation is the whole point -------------------------------

def test_active_subagents_suppress_the_idle_cap():
    # Parent is blocked in delegate_task; children carry their own timeout.
    assert _turn_watchdog_verdict(9000, 8000, True, **CAPS) is None


def test_active_subagents_raise_the_ceiling_but_do_not_remove_it():
    assert _turn_watchdog_verdict(7300, 5, True, **CAPS) is None
    assert _turn_watchdog_verdict(21600, 5, True, **CAPS) == "hard"


def test_idle_cap_resumes_once_children_are_reclaimed():
    # A wedged child is removed from _active_children by its own timeout;
    # from that moment the parent is judged on idleness again.  Elapsed is
    # kept under the ceiling here so this isolates the idle rule.
    assert _turn_watchdog_verdict(5000, 4000, False, **CAPS) == "idle"
    assert _turn_watchdog_verdict(5000, 10, False, **CAPS) is None


def test_delegating_ceiling_is_sticky_after_children_finish():
    # The parent still has to write the final answer from its children's
    # results.  It must not be killed the instant they are reclaimed, which
    # is what a non-sticky ceiling did: a 3h orchestration died exactly when
    # it started drafting.
    assert _turn_watchdog_verdict(
        9000, 20, False, ever_delegated=True, **CAPS
    ) is None
    # ...but the raised ceiling is still a ceiling.
    assert _turn_watchdog_verdict(
        21600, 20, False, ever_delegated=True, **CAPS
    ) == "hard"


def test_turn_that_never_delegated_keeps_the_lower_ceiling():
    assert _turn_watchdog_verdict(9000, 20, False, **CAPS) == "hard"


# --- verdict: disabling limits --------------------------------------------

def test_zero_means_unlimited():
    assert _turn_watchdog_verdict(
        999_999, 999_999, False,
        idle_cap=0.0, hard_cap=0.0, hard_cap_delegating=0.0,
    ) is None


def test_ceiling_alone_can_be_disabled():
    assert _turn_watchdog_verdict(
        999_999, 10, False,
        idle_cap=1800.0, hard_cap=0.0, hard_cap_delegating=0.0,
    ) is None


# --- subagent detection: safe by default ----------------------------------

def test_no_children_variants_report_false():
    assert _agent_has_active_subagents(None) is False
    assert _agent_has_active_subagents(SimpleNamespace()) is False
    assert _agent_has_active_subagents(
        SimpleNamespace(_active_children=[], _active_children_lock=None)
    ) is False


def test_magicmock_attribute_is_not_mistaken_for_children():
    # MagicMock()._active_children auto-creates a truthy stub; it must not be
    # read as a live child list (same guard as gateway/run.py).
    assert _agent_has_active_subagents(MagicMock()) is False


def test_populated_children_report_true():
    import threading
    agent = SimpleNamespace(
        _active_children=[object()], _active_children_lock=threading.Lock()
    )
    assert _agent_has_active_subagents(agent) is True


def test_broken_lock_fails_closed():
    class Boom:
        def __enter__(self):
            raise RuntimeError("lock is broken")

        def __exit__(self, *a):
            return False

    agent = SimpleNamespace(_active_children=[object()], _active_children_lock=Boom())
    assert _agent_has_active_subagents(agent) is False


# --- a stopped turn is never silent ---------------------------------------

def test_idle_note_is_actionable():
    note = _turn_timeout_note(
        "idle", elapsed=2000, idle=1850, limit=1800,
        activity={"current_tool": "terminal", "api_call_count": 12,
                  "max_iterations": 120},
    )
    assert note.strip()
    assert "terminal" in note
    assert "12/120" in note
    assert "api_turn_idle_timeout" in note


def test_hard_note_names_the_delegating_knob():
    note = _turn_timeout_note(
        "hard", elapsed=21600, idle=4, limit=21600,
        activity={"api_call_count": 31, "max_iterations": 120},
        has_children=True,
    )
    assert note.strip()
    assert "api_turn_hard_timeout" in note
    assert "subagents active: yes" in note


def test_note_survives_an_empty_activity_summary():
    assert _turn_timeout_note("idle", elapsed=60, idle=60, limit=30).strip()


# --- env parsing must never crash a turn ----------------------------------

def test_float_env_falls_back():
    import os

    saved = os.environ.pop("HERMES_TEST_CAP", None)
    try:
        assert _api_turn_float_env("HERMES_TEST_CAP", 1800.0) == 1800.0
        for bad in ("", "   ", "not-a-number", "None"):
            os.environ["HERMES_TEST_CAP"] = bad
            assert _api_turn_float_env("HERMES_TEST_CAP", 1800.0) == 1800.0
        os.environ["HERMES_TEST_CAP"] = "0"
        assert _api_turn_float_env("HERMES_TEST_CAP", 1800.0) == 0.0
        os.environ["HERMES_TEST_CAP"] = "90"
        assert _api_turn_float_env("HERMES_TEST_CAP", 1800.0) == 90.0
    finally:
        os.environ.pop("HERMES_TEST_CAP", None)
        if saved is not None:
            os.environ["HERMES_TEST_CAP"] = saved


def test_duration_formatting():
    assert _format_turn_duration(0) == "0 min"
    assert _format_turn_duration(1850) == "30 min"
    assert _format_turn_duration(7200) == "2 h 00 min"


# Runnable without pytest (no pytest on the Hermes hosts):
#   python3 tests/test_api_turn_watchdog.py
if __name__ == "__main__":
    _failed = []
    _tests = sorted(
        (name, fn) for name, fn in list(globals().items())
        if name.startswith("test_") and callable(fn)
    )
    for _name, _fn in _tests:
        try:
            _fn()
            print(f"  ok   {_name}")
        except Exception as _exc:  # noqa: BLE001
            _failed.append((_name, _exc))
            print(f"  FAIL {_name}: {_exc!r}")
    print("")
    print(f"{len(_tests) - len(_failed)}/{len(_tests)} passed")
    sys.exit(1 if _failed else 0)
