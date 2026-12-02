import json
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from cardscanr_market_engine.providers.native_sold_trace import NativeSoldTrace, BINDING, safe_trace
from cardscanr_market_engine.providers.post_sold_capture_cdp import DirectCdpSession

URL = "https://www.ebay.com.au/sch/i.html?_nkw=Golduck"


def test_trace_distinguishes_click_redirect_and_sold_commit_without_private_content():
    trace = NativeSoldTrace(Mock(), URL)
    trace.frame = "main"; trace.context = 7
    trace.event("Runtime.bindingCalled", {"name": BINDING, "executionContextId": 7, "payload": "trustedClick"})
    trace.event("Runtime.bindingCalled", {"name": BINDING, "executionContextId": 8, "payload": "trustedClick"})
    trace.event("Network.requestWillBeSent", {"type": "Document", "frameId": "main", "requestId": "a", "request": {"url": URL+"&LH_Sold=1", "headers": {"Cookie": "PRIVATE"}}})
    trace.event("Network.requestWillBeSent", {"type": "Document", "frameId": "child", "requestId": "b", "request": {"url": URL}})
    trace.event("Network.requestWillBeSent", {"type": "Document", "frameId": "main", "requestId": "a", "request": {"url": URL}, "redirectResponse": {"status": 302}})
    trace.event("Network.responseReceived", {"type": "Document", "requestId": "a", "response": {"status": 429}})
    trace.event("Page.frameNavigated", {"frame": {"id": "main", "url": URL}})
    trace.observe({"url": URL, "body": "PRIVATE"}, False)
    data = trace.finish()
    assert data["trustedClick"] == 1 and data["documentRequests"] == 2 and data["soldRequests"] == 1
    assert data["redirects"] == 1 and data["soldCommits"] == 0 and data["http429"]
    assert "PRIVATE" not in json.dumps(data) and URL not in json.dumps(data)
    assert safe_trace({"trustedClick": 99999, "pointerDown": True, "body": "PRIVATE"}) == {"trustedClick": 1000}


@pytest.mark.parametrize("mode", ["normal", "prevented", "off_target"])
def test_real_cdp_passive_click_and_document_trace(mode):
    prevented = mode == "prevented"
    off_target = mode == "off_target"
    from cardscanr_market_engine.native_windows_pricing_browser import _executable
    try: chrome = _executable()
    except RuntimeError: pytest.skip("installed Chrome required")
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def do_GET(self):
            self.send_response(200); self.send_header("Content-Type", "text/html"); self.end_headers()
            script = "<script>document.querySelector('a').addEventListener('click',e=>e.preventDefault())</script>" if prevented else ""
            self.wfile.write(("<a class='su-selection-group__link' href='/sch/i.html?_nkw=Golduck&LH_Sold=1' style='display:block;width:160px;height:40px'>Sold items</a>"+script).encode())
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler); Thread(target=server.serve_forever,daemon=True).start()
    url=f'http://127.0.0.1:{server.server_port}/sch/i.html?_nkw=Golduck'
    proc=browser=page=trace=None
    try:
        with tempfile.TemporaryDirectory(prefix='cardscanr-sold-trace-') as directory:
            root=Path(directory)
            proc=subprocess.Popen([str(chrome),'--headless=new','--remote-debugging-port=0',f'--user-data-dir={root}','--no-first-run','--disable-background-networking','--disable-sync','--disable-component-update','about:blank'])
            try:
                for _ in range(100):
                    if (root/'DevToolsActivePort').exists(): break
                    time.sleep(.1)
                port,path=(root/'DevToolsActivePort').read_text().splitlines()[:2]
                browser=DirectCdpSession(f'ws://127.0.0.1:{port}{path}',suppress_origin=True)
                target=next(t['targetId'] for t in browser.call('Target.getTargets')['targetInfos'] if t['type']=='page')
                page=DirectCdpSession(f'ws://127.0.0.1:{port}/devtools/page/{target}',suppress_origin=True)
                page.call('Page.navigate',{'url':url})
                for _ in range(40):
                    if page.evaluate('!!document.querySelector("a")'): break
                    time.sleep(.1)
                trace=NativeSoldTrace(DirectCdpSession(f'ws://127.0.0.1:{port}/devtools/page/{target}',suppress_origin=True),url); trace.arm()
                point=page.evaluate('(()=>{const r=document.querySelector("a").getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2]})()')
                if off_target: point = [300, 100]
                # Match native production: short-lived input connection, separate observer.
                sender = DirectCdpSession(f'ws://127.0.0.1:{port}/devtools/page/{target}',suppress_origin=True)
                try:
                    for kind,buttons in [('mousePressed',1),('mouseReleased',0)]:
                        sender.call('Input.dispatchMouseEvent',{'type':kind,'x':point[0],'y':point[1],'button':'left','buttons':buttons,'clickCount':1})
                        trace.bump('pressAcknowledged' if buttons else 'releaseAcknowledged')
                finally: sender.close()
                for _ in range(15):
                    time.sleep(.1);trace.drain()
                data=trace.finish();trace=None
                assert data['traceReady'] and not data['traceIncomplete']
                assert data['pressAcknowledged']==1 and data['releaseAcknowledged']==1
                assert data['anyPointerDown']==1 and data['anyPointerUp']==1 and data['anyTrustedClick']==1
                assert data['trustedClick']==int(not off_target)
                assert data['pointerDown']==int(not off_target) and data['pointerUp']==int(not off_target)
                assert data['offTargetClick']==int(off_target)
                assert bool(data['documentRequests']) == (not prevented and not off_target)
                assert data['clickBubble']==int(not off_target) and bool(data['clickPrevented']) is prevented
            finally:
                if trace: trace.finish()
                if page: page.close()
                if browser:
                    try: browser.call('Browser.close',timeout=3)
                    except Exception: pass
                    browser.close()
                if proc:
                    try: proc.wait(timeout=8)
                    except subprocess.TimeoutExpired: proc.terminate();proc.wait(timeout=5)
    finally:
        server.shutdown();server.server_close()


@pytest.mark.parametrize("changes,expected", [({}, "LOCAL_INPUT_DELIVERY_UNCONFIRMED"), ({"http429": True}, "MARKETPLACE_RESPONSE_REVIEW_REQUIRED"), ({"traceIncomplete": True}, "TRACE_INCOMPLETE"), ({"documentRequests": 1}, "DOCUMENT_NAVIGATION_REVIEW_REQUIRED"), ({"anyTrustedClick": 1}, "CLICK_WITHOUT_DOCUMENT_NAVIGATION"), ({"anyPointerDown": None}, "INPUT_EVIDENCE_INSUFFICIENT")])
def test_supervisor_diagnosis(changes, expected):
    from cardscanr_market_engine.providers.native_sold_trace import recovery_diagnosis
    trace = dict(traceReady=True, traceIncomplete=False, pressAcknowledged=1, releaseAcknowledged=1, anyPointerDown=0, anyPointerUp=0, anyTrustedClick=0, documentRequests=0, polls=68)
    assert recovery_diagnosis({**trace, **changes}) == expected
