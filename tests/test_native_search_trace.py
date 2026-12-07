"""Offline tests; no browser connections or marketplace traffic."""
import json
from unittest.mock import Mock
import pytest
from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav
from cardscanr_market_engine.providers.native_search_trace import (
    NativeSearchTrace, safe_destination, document_snapshot, MAX_EVENTS,
)

def test_redirect_chain_only_records_main_document_and_safe_fields():
    s=Mock()
    s.call.return_value={"frameTree":{"frame":{"id":"main"}}}
    trace=NativeSearchTrace(s,"Pikachu 58")
    trace.arm()
    first="https://www.ebay.com.au/sch/i.html?_nkw=Pikachu+58&private=SECRET"
    final="https://www.ebay.com.au/?token=PRIVATE"
    trace.event("Network.requestWillBeSent",{"frameId":"iframe","type":"Document","requestId":"ignore","request":{"url":first}})
    trace.event("Network.requestWillBeSent",{"frameId":"main","type":"Document","requestId":"a","request":{"url":first,"headers":{"Cookie":"SECRET"}}})
    trace.event("Network.requestWillBeSent",{"frameId":"main","type":"Document","requestId":"a","request":{"url":final},"redirectResponse":{"url":first,"status":302}})
    trace.event("Network.responseReceived",{"requestId":"a","type":"Document","response":{"url":final,"status":403,"headers":{"Set-Cookie":"SECRET"}}})
    result=trace.finish()
    assert result["ready"] and not result["incomplete"]
    assert [x["event"] for x in result["events"]]==["request","redirect","request","response"]
    assert result["events"][0]["destination"]["queryMatches"]
    assert result["events"][1]["status"]==302
    assert result["events"][-1]["status"]==403
    assert result["events"][-1]["destination"]["route"]=="/"
    assert not any(x in json.dumps(result) for x in ["SECRET","PRIVATE","Pikachu","Cookie","ignore"])
    assert {c.args[0] for c in s.call.call_args_list}=={"Page.enable","Page.getFrameTree","Network.enable"}
    s.close.assert_called_once()

def test_trace_limits_and_failure_are_diagnostic_only():
    s=Mock()
    s.call.side_effect=TimeoutError()
    trace=NativeSearchTrace(s,"")
    trace.arm()
    for i in range(MAX_EVENTS+2):
        trace.add("request","https://example.com/private/secret")
    result=trace.finish()
    assert not result["ready"] and result["incomplete"]
    assert len(result["events"])==MAX_EVENTS
    assert "secret" not in json.dumps(result)
    s.close.assert_called_once()

@pytest.mark.parametrize("url",["https://www.ebay.com.au.evil.test/sch/i.html","https://user:password@www.ebay.com.au/sch/i.html","https://www.ebay.com.au/account/private-name","invalid"])
def test_destination_does_not_leak_untrusted_paths(url):
    out=safe_destination(url,"Pikachu")
    assert out["route"]=="other"
    assert not any(t in json.dumps(out) for t in ["evil.test","password","private-name"])

def test_wait_preserves_actual_rejected_document(monkeypatch):
    state={"url":"https://www.ebay.com.au/sch/i.html?_nkw=Test","title":"Error Page | eBay","body":"SORRY\\nSomething went wrong on our end","challengeUi":{},"documentHttpStatus":403,"documentNavigationType":"navigate","documentRedirectCount":2}
    monkeypatch.setattr(nav,"_read",lambda *_:("target",state))
    with pytest.raises(nav.NativePageResponseError,match="EBAY_ACCESS_DENIED_403") as err:
        nav._wait("target",lambda s:False,timeout=1)
    assert err.value.status==403
    assert err.value.document["destination"]["route"]=="/sch/i.html"
    assert err.value.document["redirectCount"]==2
    assert "Test" not in json.dumps(err.value.document)
