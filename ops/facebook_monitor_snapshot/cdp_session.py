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


def _cdp_json(path: str) -> Any:
    with urllib.request.urlopen(CDP_HTTP + path, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def facebook_page_target() -> dict[str, Any]:
    tabs = _cdp_json("/json/list")
    for t in tabs:
        if t.get("type") == "page" and "facebook.com" in (t.get("url") or ""):
            return t
    raise RuntimeError("no facebook.com page target on CDP 9228")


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
