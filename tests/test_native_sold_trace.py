import json
import ctypes
import os
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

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
def test_real_cdp_passive_click_and_document_trace(mode, monkeypatch):
    if os.name != "nt": pytest.skip("Windows native background fixture")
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
            self.wfile.write(("<div style='height:2200px'></div><a class='su-selection-group__link' href='/sch/i.html?_nkw=Golduck&LH_Sold=1' style='display:flex;width:160px;height:18px'><span class='checkbox'><input type='checkbox' style='display:none'><span class='checkbox__icon' style='display:block;width:18px;height:18px;background:#777'></span></span>Sold items</a><div style='height:1200px'></div>"+script).encode())
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler); Thread(target=server.serve_forever,daemon=True).start()
    url=f'http://127.0.0.1:{server.server_port}/sch/i.html?_nkw=Golduck'
    proc=browser=page=trace=None
    try:
        with tempfile.TemporaryDirectory(prefix='cardscanr-sold-trace-') as directory:
            root=Path(directory)
            proc=subprocess.Popen([str(chrome),'--remote-debugging-port=0',f'--user-data-dir={root}','--no-first-run','--disable-background-networking','--disable-sync','--disable-component-update','--disable-backgrounding-occluded-windows','--no-startup-window'], creationflags=subprocess.CREATE_NO_WINDOW)
            try:
                for _ in range(200):
                    if (root/'DevToolsActivePort').exists(): break
                    time.sleep(.1)
                port,path=(root/'DevToolsActivePort').read_text().splitlines()[:2]
                browser=DirectCdpSession(f'ws://127.0.0.1:{port}{path}',suppress_origin=True,timeout=15)
                target=browser.call('Target.createTarget',{'url':'about:blank','newWindow':True,'background':True,'width':1050,'height':760},timeout=15)['targetId']
                page=DirectCdpSession(f'ws://127.0.0.1:{port}/devtools/page/{target}',suppress_origin=True,timeout=15)
                page.call('Page.navigate',{'url':url},timeout=15)
                for _ in range(40):
                    if page.evaluate('!!document.querySelector("a")'): break
                    time.sleep(.1)
                trace=NativeSoldTrace(DirectCdpSession(f'ws://127.0.0.1:{port}/devtools/page/{target}',suppress_origin=True),url); trace.arm()
                # Monitor the disposable browser itself, not unrelated app switches.
                from ctypes import wintypes
                u=ctypes.windll.user32
                def foreground_pid():
                    pid=wintypes.DWORD();u.GetWindowThreadProcessId(u.GetForegroundWindow(),ctypes.byref(pid));return pid.value
                time.sleep(.5)
                assert foreground_pid()!=proc.pid, 'Fixture must begin behind another window'
                before=wintypes.POINT();u.GetCursorPos(ctypes.byref(before))
                stop=Event();raised=Event()
                def monitor():
                    while not stop.is_set():
                        if foreground_pid()==proc.pid:raised.set()
                        stop.wait(.025)
                watcher=Thread(target=monitor,daemon=True);watcher.start()
                socket=f'ws://127.0.0.1:{port}/devtools/page/{target}'
                try:
                    if off_target:
                        from cardscanr_market_engine.providers.native_browser_input import click_once
                        sender=DirectCdpSession(socket,suppress_origin=True)
                        try:click_once(sender,[300,100],confirm_before_press=lambda:None,trace=trace)
                        finally:sender.close()
                    else:
                        # Only the disposable loopback fixture uses these stubs.
                        from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav
                        assert url.startswith('http://127.0.0.1:') and page.evaluate('location.href')==url
                        monkeypatch.setattr(nav,'_page_socket',lambda requested: (target,socket) if requested==target else pytest.fail('Unexpected fixture target'))
                        monkeypatch.setattr(nav,'_require_gate',lambda market: None if market=='AU' else pytest.fail('Unexpected market'))
                        nav._activate_control(target,{'url':url},'sold',trace=trace)
                    for _ in range(15):
                        time.sleep(.1);trace.drain()
                finally:
                    stop.set();watcher.join(1)
                after=wintypes.POINT();u.GetCursorPos(ctypes.byref(after))
                assert not raised.is_set() and foreground_pid()!=proc.pid, 'Fixture browser gained foreground focus'
                assert (before.x,before.y)==(after.x,after.y), 'Cursor changed during acceptance test; rerun when idle'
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
                    try: proc.wait(timeout=20)
                    except subprocess.TimeoutExpired: proc.terminate();proc.wait(timeout=20)
    finally:
        server.shutdown();server.server_close()


@pytest.mark.parametrize("changes,expected", [({}, "LOCAL_INPUT_DELIVERY_UNCONFIRMED"), ({"http429": True}, "MARKETPLACE_RESPONSE_REVIEW_REQUIRED"), ({"traceIncomplete": True}, "TRACE_INCOMPLETE"), ({"documentRequests": 1}, "DOCUMENT_NAVIGATION_REVIEW_REQUIRED"), ({"anyTrustedClick": 1}, "CLICK_WITHOUT_DOCUMENT_NAVIGATION"), ({"anyPointerDown": None}, "INPUT_EVIDENCE_INSUFFICIENT")])
def test_supervisor_diagnosis(changes, expected):
    from cardscanr_market_engine.providers.native_sold_trace import recovery_diagnosis
    trace = dict(traceReady=True, traceIncomplete=False, pressAcknowledged=1, releaseAcknowledged=1, anyPointerDown=0, anyPointerUp=0, anyTrustedClick=0, documentRequests=0, polls=68)
    assert recovery_diagnosis({**trace, **changes}) == expected


@pytest.mark.skipif(os.name != "nt", reason="requires Windows Chrome")
def test_covered_window_renderer_and_guarded_sold_activation(monkeypatch):
    """Independent local fixture: the exact dedicated rendering option keeps
    a covered tab responsive; one guarded click must request the rendered link.
    Do not use the production profile, fixed production port or marketplace.
    """
    from cardscanr_market_engine.native_windows_pricing_browser import _executable
    from cardscanr_market_engine.providers.native_browser_input import renderer_ready
    from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_): pass
        def do_GET(self):
            from urllib.parse import urlsplit, parse_qs
            url = urlsplit(self.path)
            sold = parse_qs(url.query).get("LH_Sold") == ["1"]
            if url.path == "/sch/":
                requests.append(sold)
            body = (b"<h1>Local sold results</h1>" if sold else
                    b"<div style='height:2450px'></div><a aria-label='Sold items' href='/sch/?_nkw=fixture&amp;LH_Sold=1' style='display:inline-block;margin-left:210px'><span class='checkbox'><input type='checkbox' style='display:none'><span class='checkbox__icon' style='display:inline-block;width:18px;height:18px;background:#aaa'></span></span> Sold items</a><div style='height:1800px'></div>")
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/sch/?_nkw=fixture"
    proc = browser = page = trace = None
    try:
        with tempfile.TemporaryDirectory(prefix="cardscanr-covered-sold-") as directory:
            root = Path(directory)
            try:
                proc = subprocess.Popen([str(_executable()), "--remote-debugging-port=0",
                    "--remote-debugging-address=127.0.0.1", f"--user-data-dir={root}",
                    "--no-first-run", "--disable-background-networking", "--no-startup-window",
                    "--disable-backgrounding-occluded-windows"], creationflags=subprocess.CREATE_NO_WINDOW)
                for _ in range(150):
                    if (root/"DevToolsActivePort").exists(): break
                    time.sleep(.1)
                port, path = (root/"DevToolsActivePort").read_text().splitlines()[:2]
                browser = DirectCdpSession(f"ws://127.0.0.1:{port}{path}", suppress_origin=True, timeout=10)
                target = browser.call("Target.createTarget", {"url":url,"newWindow":True,
                    "background":True,"width":1050,"height":760}, timeout=15)["targetId"]
                socket = f"ws://127.0.0.1:{port}/devtools/page/{target}"
                page = DirectCdpSession(socket,suppress_origin=True,timeout=10)
                for _ in range(60):
                    if page.evaluate("!!document.querySelector('a')",timeout=4): break
                    time.sleep(.2)
                assert page.evaluate("location.href",timeout=4)==url
                wid=browser.call("Browser.getWindowForTarget",{"targetId":target})["windowId"]
                browser.call("Browser.setWindowBounds",{"windowId":wid,
                    "bounds":{"left":40,"top":40,"width":1050,"height":760}})
                cover=browser.call("Target.createTarget",{"url":"about:blank","newWindow":True,
                    "background":False},timeout=10)["targetId"]
                cwid=browser.call("Browser.getWindowForTarget",{"targetId":cover})["windowId"]
                browser.call("Browser.setWindowBounds",{"windowId":cwid,
                    "bounds":{"left":0,"top":0,"width":1250,"height":900}})
                browser.call("Target.activateTarget",{"targetId":cover})
                time.sleep(1.5)
                assert renderer_ready(page)
                trace=NativeSoldTrace(DirectCdpSession(socket,suppress_origin=True),url)
                trace.arm()
                monkeypatch.setattr(nav,"_page_socket",lambda requested:
                    (target,socket) if requested==target else pytest.fail("unexpected fixture target"))
                monkeypatch.setattr(nav,"_require_gate",lambda market:
                    None if market=="AU" else pytest.fail("unexpected market"))
                nav._activate_control(target,{"url":url},"sold",trace=trace)
                for _ in range(40):
                    trace.drain()
                    if page.evaluate("!!document.querySelector('h1')",timeout=4): break
                    time.sleep(.2)
                assert page.evaluate("document.querySelector('h1')?.textContent",timeout=4)=="Local sold results"
                data=trace.finish(); trace=None
                assert data["pressAcknowledged"]==1 and data["releaseAcknowledged"]==1
                assert data["anyTrustedClick"]==1 and data["trustedClick"]==1
                assert data["documentRequests"]==1
                assert requests==[False,True]
            finally:
                if trace: trace.finish()
                if page: page.close()
                if browser:
                    try: browser.call("Browser.close",timeout=3)
                    except Exception: pass
                    browser.close()
                if proc:
                    try: proc.wait(timeout=10)
                    except subprocess.TimeoutExpired: proc.terminate();proc.wait(timeout=5)
    finally:
        server.shutdown();server.server_close()
