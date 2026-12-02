"""Exercise the actual native click implementation in a network-isolated browser."""
import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav


@pytest.mark.parametrize("case", ["normal", "checkbox", "checkbox_icon", "hidden_no_icon", "disabled_checkbox", "checked_checkbox", "multiple_checkboxes", "wrong_query", "new_tab", "wrong_origin", "overlay", "gate", "changed"])
def test_sold_pointer_uses_visible_same_search_link(monkeypatch, case):
    playwright = pytest.importorskip("playwright.sync_api")
    chrome = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe"
    if not chrome.is_file():
        pytest.skip("installed Chrome required")
    url = "https://www.ebay.com.au/sch/i.html?_nkw=Golduck"
    href = url + "&LH_Sold=1"
    if case == "wrong_query": href = href.replace("Golduck", "Pikachu")
    if case == "wrong_origin": href = href.replace("www.ebay.com.au", "example.invalid")
    target = ' target="_blank"' if case == "new_tab" else ""
    overlay = '<div style="position:fixed;inset:0;z-index:99;background:white"></div>' if case == "overlay" else ""
    if case in {"checkbox", "checkbox_icon", "hidden_no_icon", "disabled_checkbox", "checked_checkbox", "multiple_checkboxes"}:
        attr = ' disabled' if case == "disabled_checkbox" else ' checked' if case == "checked_checkbox" else ''
        extra = '<input type="checkbox">' if case == "multiple_checkboxes" else ''
        # A real checkbox has its own activation handler; clicking the text
        # container has no effect. All destination requests are routed locally.
        html = f'<a style="display:flex;width:200px" href="{href}"><input type="checkbox"{attr}>{extra}<div style="flex:1">Sold items</div></a>'
        if case in {"checkbox_icon", "hidden_no_icon"}:
            icon = '<span class="checkbox__icon" style="display:inline-block;width:18px;height:18px;background:#ddd"></span>' if case == "checkbox_icon" else ''
            html = html.replace('<input type="checkbox">', '<span class="checkbox"><input type="checkbox" style="display:none">'+icon+'</span>')
        html += """<script>document.querySelector('a').addEventListener('click',e=>{e.preventDefault();if(e.target.matches('input[type=checkbox],.checkbox__icon'))location.href=e.currentTarget.href;});</script>"""
    else:
        html = f'<a style="display:block;width:100px" href="{href}"{target}><span>Sold items</span></a>' + overlay
    with playwright.sync_playwright() as p:
        b = p.chromium.launch(executable_path=str(chrome), headless=True, args=["--disable-background-networking"])
        try:
            page = b.new_page()
            requests = []
            def route(r):
                requests.append(r.request.url)
                if r.request.url == url: r.fulfill(content_type="text/html", body=html)
                elif r.request.url == url + "&LH_Sold=1": r.fulfill(content_type="text/html", body="Sold 1 Dec 2026")
                else: r.abort()
            page.route("**/*", route)
            page.goto(url)
            cdp = page.context.new_cdp_session(page)
            events = []
            class Adapter:
                def __init__(self, *a, **kw): pass
                def evaluate_function(self, source, arg, **kw):
                    return page.evaluate(source, arg)
                def call(self, method, params, **kw):
                    events.append((method, params["type"]))
                    return cdp.send(method, params)
                def close(self): pass
            def gate(_):
                if case == "gate": raise RuntimeError("MARKETPLACE_WORK_GATE_BLOCKED")
                if case == "changed": page.locator("a").evaluate("e => e.href = e.href.replace('Golduck', 'Pikachu')")
            monkeypatch.setattr(nav, "DirectCdpSession", Adapter)
            monkeypatch.setattr(nav, "_page_socket", lambda target: (target, "fixture"))
            monkeypatch.setattr(nav, "_require_gate", gate)
            if case in {"normal", "checkbox", "checkbox_icon"}:
                nav._activate_control("fixture", {"url": url}, "sold")
                page.wait_for_url(url + "&LH_Sold=1")
                assert events == [("Input.dispatchMouseEvent", "mousePressed"), ("Input.dispatchMouseEvent", "mouseReleased")]
                assert requests.count(url + "&LH_Sold=1") == 1
            else:
                with pytest.raises(RuntimeError): nav._activate_control("fixture", {"url": url}, "sold")
                assert not events
                assert page.url == url
                assert len(requests) == 1
        finally: b.close()
