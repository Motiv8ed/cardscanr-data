from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

import pytest

SNAPSHOT = Path(__file__).resolve().parent.parent
GROK_PATH = SNAPSHOT / "grok_monitor_20261018.py"

SKIP_ABORT = ("CDP_DOWN", "NO_FB_TAB", "EVAL_ERROR")
VERDICT_ABORT = (
    "FAILED_CLOSED_LOGIN_WALL",
    "FAILED_CLOSED_IDENTITY",
    "FAILED_CLOSED_FACEBOOK_UNAVAILABLE",
    "FAILED_CLOSED_WRONG_SURFACE",
)


def _load_grok_with_mocks(*, identity_summary: dict):
    restore_calls: list[str] = []
    release_calls: list[str] = []

    lease = MagicMock()
    lease.status.side_effect = [{}, {"OWNER": "rule_verification"}]
    lease.acquire.return_value = {"acquired": True}
    lease.release.side_effect = lambda owner: release_calls.append(owner) or {"released": True}

    ops = MagicMock()
    ops._identity_summary.return_value = identity_summary
    ops.restore_page_home.side_effect = lambda **_: (
        restore_calls.append("restore"),
        {"ok": True},
    )[1]

    cdp_session = MagicMock()

    sys.modules["facebook_browser_lease"] = lease
    sys.modules["facebook_ops_reads"] = ops
    sys.modules["cdp_session"] = cdp_session
    sys.modules["win_compat"] = MagicMock(exclusive_file_lock=MagicMock(), pid_alive=MagicMock())

    for name in list(sys.modules):
        if "grok_monitor_20261018" in name:
            del sys.modules[name]

    spec = importlib.util.spec_from_file_location("grok_monitor_20261018_test", GROK_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    with patch("builtins.open", mock_open()):
        spec.loader.exec_module(module)
    return module, restore_calls, release_calls


@pytest.mark.parametrize("status", SKIP_ABORT)
def test_grok_aborted_skip_statuses_and_no_restore(status: str):
    verdict_by_status = {
        "CDP_DOWN": "FAILED_CLOSED_CDP",
        "NO_FB_TAB": "FAILED_CLOSED_NO_FB_TAB",
        "EVAL_ERROR": "FAILED_CLOSED_EVAL",
    }
    summary = {
        "asPage": False,
        "status": status,
        "cdp_reachable": status == "CDP_DOWN" and False or True,
        "verdict": verdict_by_status[status],
    }
    module, restore_calls, release_calls = _load_grok_with_mocks(identity_summary=summary)
    assert module.out["aborted"] == status
    assert restore_calls == []
    assert release_calls == ["rule_verification"]


@pytest.mark.parametrize("verdict", VERDICT_ABORT)
def test_grok_aborted_uses_verdict_and_restores(verdict: str):
    summary = {
        "asPage": False,
        "status": verdict,
        "cdp_reachable": True,
        "verdict": verdict,
    }
    module, restore_calls, release_calls = _load_grok_with_mocks(identity_summary=summary)
    assert module.out["aborted"] == verdict
    assert restore_calls == ["restore"]
    assert release_calls == ["rule_verification"]


def test_grok_proven_page_continues():
    summary = {
        "asPage": True,
        "status": "ok",
        "cdp_reachable": True,
        "verdict": "LIVE_PAGE_IDENTITY_PROVEN",
    }
    module, restore_calls, _release = _load_grok_with_mocks(identity_summary=summary)
    assert module.out.get("aborted") is None
    assert restore_calls == ["restore"]


def test_grok_not_page_aborted_and_restores():
    summary = {
        "asPage": False,
        "status": "not_page",
        "cdp_reachable": True,
        "verdict": "CONTEXT_OK",
    }
    module, restore_calls, _release = _load_grok_with_mocks(identity_summary=summary)
    assert module.out["aborted"] == "not_page"
    assert restore_calls == ["restore"]


@pytest.mark.parametrize(
    "verdict",
    ["CONTEXT_OK", "ok", "LIVE_PAGE_IDENTITY_PROVEN"],
)
def test_driver_aborted_never_success_looking_verdict(verdict: str):
    import facebook_identity_context as fic

    summary = {
        "asPage": False,
        "status": "not_page",
        "verdict": verdict,
        "cdp_reachable": True,
    }
    aborted = fic.driver_aborted_value(summary)
    assert aborted == "not_page"
    assert aborted not in {verdict, "ok", "CONTEXT_OK", "LIVE_PAGE_IDENTITY_PROVEN"}