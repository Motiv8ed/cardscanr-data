from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

import pytest

SNAPSHOT = Path(__file__).resolve().parent.parent
GROK_PATH = SNAPSHOT / "grok_monitor_20261018.py"

_SKIP_RESTORE = frozenset({"CDP_DOWN", "NO_FB_TAB", "EVAL_ERROR"})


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
        if name.endswith("grok_monitor_20261018"):
            del sys.modules[name]

    spec = importlib.util.spec_from_file_location("grok_monitor_20261018_test", GROK_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    with patch("builtins.open", mock_open()):
        spec.loader.exec_module(module)
    return restore_calls, release_calls, lease


@pytest.mark.parametrize(
    "status",
    ["CDP_DOWN", "NO_FB_TAB", "EVAL_ERROR"],
)
def test_grok_skips_restore_on_browser_unreachable(status: str):
    summary = {
        "asPage": False,
        "status": status,
        "cdp_reachable": status == "CDP_DOWN" and False or True,
        "verdict": f"FAILED_CLOSED_{status}",
    }
    restore_calls, release_calls, lease = _load_grok_with_mocks(identity_summary=summary)
    assert restore_calls == []
    assert release_calls == ["rule_verification"]
    lease.release.assert_called()


def test_grok_restores_on_not_page():
    summary = {
        "asPage": False,
        "status": "not_page",
        "cdp_reachable": True,
        "verdict": "FAILED_CLOSED_IDENTITY",
    }
    restore_calls, release_calls, _lease = _load_grok_with_mocks(identity_summary=summary)
    assert restore_calls == ["restore"]
    assert release_calls == ["rule_verification"]