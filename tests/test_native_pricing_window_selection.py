import pytest
from cardscanr_market_engine.providers.desktop_win32_ebay_nav import _select_browser_window

MAIN = {"hwnd":6423762,"owner":0,"titleEmpty":False,"style":0x17cf0000,"exstyle":0x200100,"rect":(1912,-8,3848,1040)}
STATUS = {"hwnd":17763274,"owner":6423762,"titleEmpty":True,"style":0x96000000,"exstyle":0x82000a0,"rect":(1919,1010,2543,1033)}

@pytest.mark.parametrize("rows", [[MAIN],[STATUS,MAIN],[MAIN,STATUS]])
def test_exact_observed_chrome_status_popup_is_not_a_second_window(rows):
    assert _select_browser_window(rows)==MAIN["hwnd"]

@pytest.mark.parametrize("rows", [[],[STATUS],[MAIN,dict(MAIN,hwnd=123)],
    [MAIN,dict(STATUS,owner=456)], [MAIN,dict(STATUS,titleEmpty=False)],
    [MAIN,dict(STATUS,exstyle=0x80)], [MAIN,dict(STATUS,style=0x17cf0000)],
    [MAIN,dict(STATUS,rect=(2000,500,2500,1020))],
    [MAIN,dict(STATUS,rect=(2000,500,2500,523))],
    [MAIN,dict(STATUS,rect=(0,1010,500,1033))]])
def test_reject_unrelated_windows_dialogs_and_unknown_popups(rows):
    with pytest.raises(RuntimeError,match="NATIVE_PRICING_WINDOW_UNVERIFIED"):
        _select_browser_window(rows)
