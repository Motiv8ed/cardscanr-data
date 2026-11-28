#!/usr/bin/env python3
"""Minimal CDP helpers for read-only Facebook inspection on port 9228."""
from __future__ import annotations

import asyncio
import json
import urllib.request
from pathlib import Path
from typing import Any, Optional

CDP_HTTP = "http://127.0.0.1:9228"
EXTRACT_JS = Path(
    r"D:\CardScanR-Ops\community_growth_os\discovery_recall\extract_posts_dom.js"
)
FB_TAB_ERROR_NO_TARGET = "no_facebook_page_target"
FB_TAB_ERROR_CDP = "cdp_unreachable"
FB_TAB_ERROR_NO_WS = "no_websocket"


class CdpFacebookTargetError(RuntimeError):
    """Unified Facebook CDP tab resolution failure (port, tab, or websocket)."""

    def __init__(self, error: str, status: str, detail: str = "") -> None:
        self.error = error
        self.status = status
        self.detail = detail
        message = error if not detail else f"{error}:{detail}"
        super().__init__(message)


def _cdp_json(path: str) -> Any:
    with urllib.request.urlopen(CDP_HTTP + path, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def pick_facebook_page_tab(tabs: list[Any]) -> dict[str, Any] | None:
    for tab in tabs:
        if tab.get("type") == "page" and "facebook.com" in (tab.get("url") or ""):
            return tab
    return None


def load_facebook_page_tab(*, list_json: Any | None = None) -> dict[str, Any]:
    """Resolve the facebook.com page target; raise CdpFacebookTargetError on failure."""
    if list_json is None:
        try:
            list_json = _cdp_json("/json/list")
        except Exception as exc:
            raise CdpFacebookTargetError(
                FB_TAB_ERROR_CDP,
                "CDP_DOWN",
                f"{type(exc).__name__}:{exc}",
            ) from exc
    if not isinstance(list_json, list):
        raise CdpFacebookTargetError(
            FB_TAB_ERROR_CDP,
            "CDP_DOWN",
            "tab_list_not_array",
        )
    page = pick_facebook_page_tab(list_json)
    if not page:
        raise CdpFacebookTargetError(FB_TAB_ERROR_NO_TARGET, "NO_FB_TAB")
    if not page.get("webSocketDebuggerUrl"):
        raise CdpFacebookTargetError(FB_TAB_ERROR_NO_WS, "EVAL_ERROR")
    return page


def facebook_page_target() -> dict[str, Any]:
    try:
        return load_facebook_page_tab()
    except CdpFacebookTargetError as exc:
        raise RuntimeError(exc.error) from exc


async def _ws_call(ws, state: dict, method: str, params: Optional[dict] = None) -> dict:
    state["id"] = int(state.get("id") or 0) + 1
    msg_id = state["id"]
    payload: dict[str, Any] = {"id": msg_id, "method": method}
    if params:
        payload["params"] = params
    await ws.send(json.dumps(payload))
    while True:
        data = json.loads(await ws.recv())
        if data.get("id") == msg_id:
            return data


async def _with_page(coro_factory):
    import websockets

    page = facebook_page_target()
    async with websockets.connect(page["webSocketDebuggerUrl"], max_size=40_000_000) as ws:
        state: dict[str, Any] = {"id": 0}
        await _ws_call(ws, state, "Runtime.enable")
        await _ws_call(ws, state, "Page.enable")
        return await coro_factory(ws, state, page)


async def navigate(url: str, *, wait_ms: int = 4500) -> dict[str, Any]:
    async def run(ws, state, page):
        await _ws_call(ws, state, "Page.navigate", {"url": url})
        await asyncio.sleep(wait_ms / 1000.0)
        r = await _ws_call(
            ws,
            state,
            "Runtime.evaluate",
            {
                "expression": "({url: location.href, title: document.title})",
                "returnByValue": True,
            },
        )
        return {
            "ok": True,
            "navigated": url,
            "location": r.get("result", {}).get("result", {}).get("value"),
            "targetId": page.get("id"),
        }

    return await _with_page(run)


async def evaluate(expression: str) -> Any:
    async def run(ws, state, _page):
        r = await _ws_call(
            ws,
            state,
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        if r.get("error"):
            raise RuntimeError(str(r["error"]))
        res = r.get("result", {}).get("result", {})
        if res.get("subtype") == "error":
            raise RuntimeError(res.get("description") or "evaluate_error")
        return res.get("value")

    return await _with_page(run)


async def extract_posts_dom() -> dict[str, Any]:
    """Load extract_posts_dom.js and run extractPostsDom() in the page."""
    src = EXTRACT_JS.read_text(encoding="utf-8")
    # Strip CommonJS export tail; expose function globally for evaluate.
    if "module.exports" in src:
        src = src.split("if (typeof module")[0]
    expression = src + "\n;extractPostsDom();\n"

    async def run(ws, state, page):
        r = await _ws_call(
            ws,
            state,
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        if r.get("error"):
            raise RuntimeError(str(r["error"]))
        res = r.get("result", {}).get("result", {})
        if res.get("subtype") == "error":
            raise RuntimeError(res.get("description") or "extract_error")
        value = res.get("value")
        if not isinstance(value, dict):
            raise RuntimeError("extractPostsDom returned non-object")
        value["_targetUrl"] = page.get("url")
        return value

    return await _with_page(run)


def navigate_sync(url: str, wait_ms: int = 4500) -> dict[str, Any]:
    return asyncio.run(navigate(url, wait_ms=wait_ms))


def extract_posts_sync() -> dict[str, Any]:
    return asyncio.run(extract_posts_dom())


def evaluate_sync(expression: str) -> Any:
    return asyncio.run(evaluate(expression))
