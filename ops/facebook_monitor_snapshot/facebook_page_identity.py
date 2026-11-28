#!/usr/bin/env python3
"""Authoritative CardScanR Page identity probe via CDP Runtime.evaluate.

Tab title/URL heuristics are insufficient: the Page home feed often shows
title "Facebook" and url https://www.facebook.com/ with no /CardScanR path.
"""
from __future__ import annotations

import asyncio
import json
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

AEST = timezone(timedelta(hours=10))
CDP_HTTP = "http://127.0.0.1:9228"
EXPECTED_PAGE_ID = "1183835114823533"
EXPECTED_COMPOSER_NAMES = {"cardscanr", "card scanr"}

_EVAL = r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const html = document.documentElement ? document.documentElement.outerHTML : '';
    const composer = /What.?s on your mind,\s*([^?\n]+)\?/i.exec(text);
    const boost = [...html.matchAll(/page_id=(\d+)/g)].map(m => m[1]);
    const serviceUnavailable = /service unavailable/i.test(text)
    || /error fetching|temporarily blocked|try again later/i.test(text);
    const emptyShell = text.trim().length < 40 && html.length < 500;
    return {
    url: location.href,
    title: document.title,
    bodyLen: text.length,
    htmlLen: html.length,
    textHead: text.replace(/\s+/g, ' ').slice(0, 240),
    composerName: composer ? composer[1].trim() : null,
    pageIdsFromBoost: [...new Set(boost)].slice(0, 8),
    professionalDashboard: /Professional dashboard/i.test(text),
    tipsForYourPage: /Tips for your Page/i.test(text),
    hasCardScanRNav: /Cardscanr/i.test(text),
    managePageCardscanr: /Manage Page/i.test(text) && /Cardscanr/i.test(text),
    textHasWhatsOnYourMind: /What.?s on your mind/i.test(text),
    textHasShareAThought: /Share a thought/i.test(text),
    textHasPhotoVideo: /Photo.video/i.test(text),
    loginWall: /facebook\.com\/login/i.test(location.href || '')
      || (/log in/i.test(document.title || '') && /login/i.test(location.href || '')),
    pagePermalink: !!document.querySelector('a[href*="/CardScanR"]'),
    textHasWhatsOnYourMindCardscanr: /What.?s on your mind,\s*Cardscanr\?/i.test(text),
    serviceUnavailable,
    emptyShell,
  };
})()
"""


def _now() -> datetime:
    return datetime.now(AEST)


def _cdp_json(path: str) -> Any:
    with urllib.request.urlopen(CDP_HTTP + path, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _resolve_facebook_page_tab() -> dict[str, Any]:
    import cdp_session

    return cdp_session.load_facebook_page_tab(list_json=_cdp_json("/json/list"))


async def _evaluate_on_facebook_page() -> dict[str, Any]:
    import cdp_session
    import websockets

    try:
        page = _resolve_facebook_page_tab()
    except cdp_session.CdpFacebookTargetError as exc:
        return {"ok": False, "error": exc.error, "status": exc.status, "detail": exc.detail}
    ws_url = page.get("webSocketDebuggerUrl")
    if not ws_url:
        return {
            "ok": False,
            "error": cdp_session.FB_TAB_ERROR_NO_WS,
            "status": "EVAL_ERROR",
        }
    async with websockets.connect(ws_url, max_size=20_000_000) as ws:
        msg_id = 0

        async def call(method: str, params: dict | None = None) -> dict:
            nonlocal msg_id
            msg_id += 1
            payload: dict[str, Any] = {"id": msg_id, "method": method}
            if params:
                payload["params"] = params
            await ws.send(json.dumps(payload))
            while True:
                data = json.loads(await ws.recv())
                if data.get("id") == msg_id:
                    return data

        await call("Runtime.enable")
        result = await call(
            "Runtime.evaluate",
            {"expression": _EVAL, "returnByValue": True, "awaitPromise": True},
        )
        if result.get("error"):
            return {"ok": False, "error": str(result["error"])}
        value = (
            result.get("result", {}).get("result", {}).get("value")
            if "result" in result
            else None
        )
        if not isinstance(value, dict):
            return {"ok": False, "error": "evaluate_no_value", "raw": result}
        value["ok"] = True
        value["targetId"] = page.get("id")
        value["targetUrl"] = page.get("url")
        value["targetTitle"] = page.get("title")
        return value


def probe_identity(*, cdp_http: str = CDP_HTTP) -> dict[str, Any]:
    """Return authoritative identity verdict for CardScanR Page on CDP 9228."""
    global CDP_HTTP
    CDP_HTTP = cdp_http
    out: dict[str, Any] = {
        "cdp": 9228,
        "expected_page_id": EXPECTED_PAGE_ID,
        "observed_at": _now().isoformat(),
        "method": "cdp_runtime_evaluate",
    }
    try:
        ver = _cdp_json("/json/version")
        out["browser"] = ver.get("Browser")
        out["cdp_reachable"] = True
    except Exception as exc:
        out["cdp_reachable"] = False
        out["asPage"] = False
        out["login_wall"] = False
        out["verdict"] = "FAILED_CLOSED_CDP"
        out["status"] = "CDP_DOWN"
        out["error"] = f"{type(exc).__name__}:{exc}"
        return out

    try:
        dom = asyncio.run(_evaluate_on_facebook_page())
    except Exception as exc:
        out["asPage"] = False
        out["login_wall"] = False
        out["verdict"] = "FAILED_CLOSED_EVAL"
        out["status"] = "EVAL_ERROR"
        out["error"] = f"{type(exc).__name__}:{exc}"
        return out

    if not dom.get("ok"):
        err = str(dom.get("error") or "")
        dom_status = dom.get("status")
        out["asPage"] = False
        out["login_wall"] = False
        out["error"] = err or "evaluate_failed"
        if dom_status == "CDP_DOWN" or err == "cdp_unreachable":
            out["verdict"] = "FAILED_CLOSED_CDP"
            out["status"] = "CDP_DOWN"
            out["cdp_reachable"] = False
        elif err == "no_facebook_page_target" or dom_status == "NO_FB_TAB":
            out["verdict"] = "FAILED_CLOSED_NO_FB_TAB"
            out["status"] = "NO_FB_TAB"
        else:
            out["verdict"] = "FAILED_CLOSED_EVAL"
            out["status"] = "EVAL_ERROR"
        return out

    out["dom"] = {
        k: dom.get(k)
        for k in (
            "url",
            "title",
            "bodyLen",
            "htmlLen",
            "textHead",
            "composerName",
            "pageIdsFromBoost",
            "professionalDashboard",
            "tipsForYourPage",
            "hasCardScanRNav",
            "loginWall",
            "pagePermalink",
            "textHasWhatsOnYourMindCardscanr",
            "managePageCardscanr",
            "textHasWhatsOnYourMind",
            "textHasShareAThought",
            "textHasPhotoVideo",
            "serviceUnavailable",
            "emptyShell",
            "boostPageIdExact",
        )
        if k in dom or k == "boostPageIdExact"
    }
    page_ids = list(dom.get("pageIdsFromBoost") or [])
    out["dom"]["boostPageIdExact"] = EXPECTED_PAGE_ID in page_ids
    composer = (dom.get("composerName") or "").strip().lower()
    login_wall = bool(dom.get("loginWall"))
    service_unavailable = bool(dom.get("serviceUnavailable") or dom.get("emptyShell"))
    page_id_match = EXPECTED_PAGE_ID in page_ids
    # Align with facebook_identity_context: Page composer + (exact page id OR
    # Professional dashboard chrome with CardScanR nav). tipsForYourPage is
    # flaky on the Page home feed and must not false-fail a live Page actor.
    # Current FB Page feed often shows "What's on your mind?" without appending
    # the Page name until the Create post dialog opens.
    dashboard_chrome = bool(dom.get("professionalDashboard")) and bool(
        dom.get("hasCardScanRNav")
    )
    manage_page = bool(dom.get("managePageCardscanr"))
    composer_surface = bool(
        dom.get("textHasWhatsOnYourMind")
        or dom.get("textHasShareAThought")
        or dom.get("textHasPhotoVideo")
    )
    actor_is_page = (
        composer in EXPECTED_COMPOSER_NAMES
        or bool(dom.get("textHasWhatsOnYourMindCardscanr"))
        or (manage_page and composer_surface and page_id_match)
        or (dashboard_chrome and composer_surface and page_id_match)
    )
    as_page = (
        not login_wall
        and not service_unavailable
        and actor_is_page
        and (page_id_match or dashboard_chrome)
    )
    # Strong path: exact page id on boost + composer name.
    if (
        not login_wall
        and not service_unavailable
        and composer in EXPECTED_COMPOSER_NAMES
        and page_id_match
    ):
        as_page = True
    # Strong path for current Page UI: Manage Page Cardscanr + page id + composer.
    if (
        not login_wall
        and not service_unavailable
        and manage_page
        and page_id_match
        and composer_surface
    ):
        as_page = True

    out["login_wall"] = login_wall
    out["serviceUnavailable"] = service_unavailable
    out["asPage"] = bool(as_page)
    out["asPage_heuristic"] = bool(as_page)  # back-compat for older readers
    out["identityProvenCardScanRPage"] = bool(as_page)
    out["evidence"] = {
        "composerName": dom.get("composerName"),
        "page_id": EXPECTED_PAGE_ID if page_id_match else (page_ids[:1] or [None])[0],
        "professionalDashboard": dom.get("professionalDashboard"),
        "tipsForYourPage": dom.get("tipsForYourPage"),
        "hasCardScanRNav": dom.get("hasCardScanRNav"),
        "managePageCardscanr": manage_page,
        "composerSurface": composer_surface,
        "pageIdMatch": page_id_match,
        "dashboardChrome": dashboard_chrome,
        "textHead": dom.get("textHead"),
    }
    if login_wall:
        out["verdict"] = "FAILED_CLOSED_LOGIN_WALL"
    elif service_unavailable:
        # Do not mislabel Facebook outage / empty shell as "not Page identity".
        out["verdict"] = "FAILED_CLOSED_FACEBOOK_UNAVAILABLE"
        out["asPage"] = False
        out["identityProvenCardScanRPage"] = False
    elif as_page:
        out["verdict"] = "LIVE_PAGE_IDENTITY_PROVEN"
    else:
        out["verdict"] = "FAILED_CLOSED_IDENTITY"
    return out


def restore_page_identity(*, cdp_http: str = CDP_HTTP, timeout_s: float = 45.0) -> dict[str, Any]:
    """Navigate existing CDP 9228 Facebook tab onto CardScanR Page context and re-probe.

    Does not bypass auth/identity checks — only restores the live Page surface so
    probe_identity can prove CardScanR Page (composer + dashboard chrome / page id).
    """
    import time

    global CDP_HTTP
    CDP_HTTP = cdp_http
    before = probe_identity(cdp_http=cdp_http)
    report: dict[str, Any] = {
        "at": _now().isoformat(),
        "routine": "restore_page_identity",
        "before": {
            "verdict": before.get("verdict"),
            "asPage": before.get("asPage"),
            "url": (before.get("dom") or {}).get("url"),
        },
        "navigations": [],
    }
    if before.get("asPage"):
        report["after"] = report["before"]
        report["restored"] = True
        report["note"] = "already_as_page"
        return report

    urls = (
        "https://www.facebook.com/",
        "https://www.facebook.com/CardScanR",
        f"https://www.facebook.com/profile.php?id={EXPECTED_PAGE_ID}",
    )

    async def _navigate(url: str) -> dict[str, Any]:
        import cdp_session
        import websockets

        try:
            page = _resolve_facebook_page_tab()
        except cdp_session.CdpFacebookTargetError as exc:
            return {"ok": False, "error": exc.error, "status": exc.status}
        async with websockets.connect(page["webSocketDebuggerUrl"], max_size=20_000_000) as ws:
            mid = 0

            async def call(method: str, params: dict | None = None) -> dict:
                nonlocal mid
                mid += 1
                payload: dict[str, Any] = {"id": mid, "method": method}
                if params:
                    payload["params"] = params
                await ws.send(json.dumps(payload))
                while True:
                    data = json.loads(await ws.recv())
                    if data.get("id") == mid:
                        return data

            await call("Page.enable")
            nav = await call("Page.navigate", {"url": url})
            await asyncio.sleep(3.5)
            # Soft reload once if shell is thin.
            try:
                await call("Page.reload", {"ignoreCache": False})
                await asyncio.sleep(3.0)
            except Exception:
                pass
            return {"ok": True, "url": url, "nav": nav.get("result") or nav.get("error")}

    deadline = time.time() + timeout_s
    after = before
    for url in urls:
        if time.time() > deadline:
            break
        try:
            nav = asyncio.run(_navigate(url))
        except Exception as exc:
            nav = {"ok": False, "error": f"{type(exc).__name__}:{exc}", "url": url}
        report["navigations"].append(nav)
        time.sleep(1.0)
        after = probe_identity(cdp_http=cdp_http)
        if after.get("asPage"):
            break

    report["after"] = {
        "verdict": after.get("verdict"),
        "asPage": after.get("asPage"),
        "url": (after.get("dom") or {}).get("url"),
        "composerName": (after.get("evidence") or {}).get("composerName"),
        "pageIdMatch": (after.get("evidence") or {}).get("pageIdMatch"),
        "dashboardChrome": (after.get("evidence") or {}).get("dashboardChrome"),
    }
    report["restored"] = bool(after.get("asPage"))
    report["identity"] = after
    return report


if __name__ == "__main__":
    print(json.dumps(probe_identity(), indent=2))
