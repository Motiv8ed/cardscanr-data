from __future__ import annotations

import sys
from unittest.mock import patch

import pytest

FB_PAGE = {
    "type": "page",
    "url": "https://www.facebook.com/",
    "id": "TAB42",
    "webSocketDebuggerUrl": "ws://127.0.0.1:9228/devtools/page/TAB42",
}


def _reload():
    for name in ("cdp_session", "facebook_page_identity"):
        sys.modules.pop(name, None)


@pytest.fixture(autouse=True)
def _fresh():
    _reload()
    yield
    _reload()


def test_tab_picker_agreement_found_tab():
    import cdp_session as cdp
    import facebook_page_identity as fpi

    tabs = [{"type": "background_page", "url": "chrome://newtab"}, FB_PAGE]

    def list_json(path: str):
        assert path == "/json/list"
        return tabs

    with patch.object(cdp, "_cdp_json", side_effect=list_json):
        via_helper = cdp.load_facebook_page_tab(list_json=tabs)
        via_wrapper = cdp.facebook_page_target()
    with patch.object(fpi, "_cdp_json", side_effect=list_json):
        via_identity = fpi._resolve_facebook_page_tab()
    assert via_helper["id"] == via_wrapper["id"] == via_identity["id"] == "TAB42"


def test_tab_picker_agreement_no_fb_tab():
    import cdp_session as cdp
    import facebook_page_identity as fpi

    tabs = [{"type": "page", "url": "https://example.com/", "webSocketDebuggerUrl": "ws://x"}]
    with patch.object(cdp, "_cdp_json", return_value=tabs):
        with pytest.raises(cdp.CdpFacebookTargetError) as err1:
            cdp.load_facebook_page_tab(list_json=tabs)
        with pytest.raises(RuntimeError) as err2:
            cdp.facebook_page_target()
    assert err1.value.error == "no_facebook_page_target"
    assert err1.value.status == "NO_FB_TAB"
    assert err2.value.args[0] == "no_facebook_page_target"

    def fpi_json(path: str):
        if path == "/json/version":
            return {"Browser": "Chrome/1"}
        if path == "/json/list":
            return tabs
        raise AssertionError(path)

    def run_via_shared_picker(_coro):
        try:
            fpi._resolve_facebook_page_tab()
        except cdp.CdpFacebookTargetError as exc:
            return {"ok": False, "error": exc.error, "status": exc.status, "detail": exc.detail}
        return {"ok": False, "error": "unexpected_tab"}

    with patch.object(fpi, "_cdp_json", side_effect=fpi_json):
        with patch.object(fpi.asyncio, "run", side_effect=run_via_shared_picker):
            out = fpi.probe_identity()
    assert out["status"] == "NO_FB_TAB"
    assert out["error"] == "no_facebook_page_target"


def test_tab_picker_agreement_cdp_unreachable():
    import cdp_session as cdp
    import facebook_page_identity as fpi

    with patch.object(cdp, "_cdp_json", side_effect=OSError("connection refused")):
        with pytest.raises(cdp.CdpFacebookTargetError) as caught:
            cdp.load_facebook_page_tab()
        with pytest.raises(RuntimeError) as wrapped:
            cdp.facebook_page_target()
    assert caught.value.status == "CDP_DOWN"
    assert caught.value.error == "cdp_unreachable"
    assert wrapped.value.args[0] == "cdp_unreachable"

    with patch.object(fpi, "_cdp_json", side_effect=OSError("connection refused")):
        out = fpi.probe_identity()
    assert out["status"] == "CDP_DOWN"