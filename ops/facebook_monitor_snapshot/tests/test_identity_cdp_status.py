from __future__ import annotations

import sys
from unittest.mock import MagicMock, patch

import pytest


def _reload_identity_modules():
    for name in (
        "facebook_identity_context",
        "facebook_page_identity",
        "cdp_session",
    ):
        sys.modules.pop(name, None)


@pytest.fixture(autouse=True)
def _fresh_modules():
    _reload_identity_modules()
    yield
    _reload_identity_modules()


def test_probe_identity_cdp_down():
    import facebook_page_identity as fpi

    with patch.object(fpi, "_cdp_json", side_effect=OSError("connection refused")):
        out = fpi.probe_identity()
    assert out["status"] == "CDP_DOWN"
    assert out["cdp_reachable"] is False
    assert out["login_wall"] is False
    assert out["verdict"] == "FAILED_CLOSED_CDP"


def test_probe_identity_no_fb_tab():
    import facebook_page_identity as fpi

    with patch.object(fpi, "_cdp_json", return_value={"Browser": "Chrome/1"}):
        with patch.object(
            fpi.asyncio,
            "run",
            return_value={"ok": False, "error": "no_facebook_page_target"},
        ):
            out = fpi.probe_identity()
    assert out["status"] == "NO_FB_TAB"
    assert out["cdp_reachable"] is True
    assert out["verdict"] == "FAILED_CLOSED_NO_FB_TAB"


def test_probe_live_context_cdp_down_skips_evaluate():
    import facebook_identity_context as fic

    probe = {
        "verdict": "FAILED_CLOSED_CDP",
        "status": "CDP_DOWN",
        "asPage": False,
        "cdp_reachable": False,
        "error": "URLError:down",
        "observed_at": "t",
    }
    with patch("facebook_page_identity.probe_identity", return_value=probe):
        eval_mock = MagicMock()
        with patch("cdp_session.evaluate_sync", eval_mock):
            ctx = fic.probe_live_context()
    eval_mock.assert_not_called()
    summary = fic.summarize_identity(ctx)
    assert summary["status"] == "CDP_DOWN"
    assert summary["cdp_reachable"] is False
    assert summary["pageProbe"]["verdict"] == "FAILED_CLOSED_CDP"


def test_probe_live_context_eval_error():
    import facebook_identity_context as fic

    probe = {
        "verdict": "LIVE_PAGE_IDENTITY_PROVEN",
        "asPage": True,
        "cdp_reachable": True,
        "observed_at": "t",
    }
    with patch("facebook_page_identity.probe_identity", return_value=probe):
        with patch("cdp_session.evaluate_sync", side_effect=RuntimeError("ws dead")):
            ctx = fic.probe_live_context()
    summary = fic.summarize_identity(ctx)
    assert summary["status"] == "EVAL_ERROR"
    assert summary["cdp_reachable"] is True


def test_probe_live_context_no_fb_tab():
    import facebook_identity_context as fic

    probe = {
        "verdict": "FAILED_CLOSED_NO_FB_TAB",
        "status": "NO_FB_TAB",
        "asPage": False,
        "cdp_reachable": True,
        "error": "no_facebook_page_target",
        "observed_at": "t",
    }
    with patch("facebook_page_identity.probe_identity", return_value=probe):
        eval_mock = MagicMock()
        with patch("cdp_session.evaluate_sync", eval_mock):
            ctx = fic.probe_live_context()
    eval_mock.assert_not_called()
    assert fic.summarize_identity(ctx)["status"] == "NO_FB_TAB"


def test_probe_live_context_reachable_not_page():
    import facebook_identity_context as fic

    probe = {
        "verdict": "FAILED_CLOSED_IDENTITY",
        "asPage": False,
        "cdp_reachable": True,
        "observed_at": "t",
    }
    ctx_payload = {
        "url": "https://www.facebook.com/",
        "composerName": "Some User",
        "pageIdsFromBoost": [],
        "loginWall": False,
        "serviceUnavailable": False,
        "emptyShell": False,
        "professionalDashboard": False,
        "hasCardScanRNav": False,
        "onPageProfile": False,
        "onHomeFeed": True,
        "onGroup": False,
        "textHead": "hello",
        "title": "Facebook",
    }
    with patch("facebook_page_identity.probe_identity", return_value=probe):
        with patch("cdp_session.evaluate_sync", return_value=ctx_payload):
            ctx = fic.probe_live_context()
    summary = fic.summarize_identity(ctx)
    assert summary["status"] == "not_page"
    assert summary["asPage"] is False
    assert summary["cdp_reachable"] is True


def test_probe_live_context_page_success():
    import facebook_identity_context as fic

    probe = {
        "verdict": "LIVE_PAGE_IDENTITY_PROVEN",
        "asPage": True,
        "cdp_reachable": True,
        "observed_at": "t",
    }
    ctx_payload = {
        "url": "https://www.facebook.com/",
        "composerName": "Cardscanr",
        "pageIdsFromBoost": ["1183835114823533"],
        "loginWall": False,
        "serviceUnavailable": False,
        "emptyShell": False,
        "professionalDashboard": True,
        "hasCardScanRNav": True,
        "onPageProfile": True,
        "onHomeFeed": False,
        "onGroup": False,
        "textHead": "Tips",
        "title": "Facebook",
    }
    with patch("facebook_page_identity.probe_identity", return_value=probe):
        with patch("cdp_session.evaluate_sync", return_value=ctx_payload):
            ctx = fic.probe_live_context()
    summary = fic.summarize_identity(ctx)
    assert summary["status"] == "ok"
    assert summary["asPage"] is True