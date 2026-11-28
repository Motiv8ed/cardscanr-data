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


@pytest.mark.parametrize(
    "verdict,ctx_overrides",
    [
        ("FAILED_CLOSED_LOGIN_WALL", {"loginWall": True, "url": "https://www.facebook.com/login"}),
        ("FAILED_CLOSED_FACEBOOK_UNAVAILABLE", {"serviceUnavailable": True}),
        ("FAILED_CLOSED_IDENTITY", {"composerName": "Random User"}),
        (
            "FAILED_CLOSED_WRONG_SURFACE",
            {"onHomeFeed": True, "onPageProfile": False, "composerName": "Someone Else"},
        ),
    ],
)
def test_probe_live_context_verdict_as_status(verdict: str, ctx_overrides: dict):
    import facebook_identity_context as fic

    base = {
        "url": "https://www.facebook.com/",
        "pageIdsFromBoost": [],
        "loginWall": False,
        "serviceUnavailable": False,
        "emptyShell": False,
        "professionalDashboard": False,
        "hasCardScanRNav": False,
        "onPageProfile": False,
        "onHomeFeed": False,
        "onGroup": False,
        "textHead": "hello",
        "title": "Facebook",
        "composerName": None,
    }
    base.update(ctx_overrides)
    probe = {
        "verdict": "LIVE_PAGE_IDENTITY_PROVEN",
        "asPage": False,
        "cdp_reachable": True,
        "observed_at": "t",
    }
    kwargs = {}
    if verdict == "FAILED_CLOSED_IDENTITY":
        kwargs["require_page_actor"] = True
    if verdict == "FAILED_CLOSED_WRONG_SURFACE":
        kwargs["require_page_surface"] = True

    with patch("facebook_page_identity.probe_identity", return_value=probe):
        with patch("cdp_session.evaluate_sync", return_value=base):
            ctx = fic.probe_live_context(**kwargs)
    summary = fic.summarize_identity(ctx)
    assert summary["verdict"] == verdict
    assert summary["status"] == verdict
    assert fic.driver_aborted_value(summary) == verdict
    assert not fic.driver_skip_restore(fic.driver_aborted_value(summary))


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
    assert fic.driver_aborted_value(summary) == "CONTEXT_OK"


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