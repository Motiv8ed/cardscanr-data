#!/usr/bin/env python3
"""Live actor / Page / group context probes. Never reuse stale identity proof."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

AEST = timezone(timedelta(hours=10))
EXPECTED_PAGE_ID = "1183835114823533"
EXPECTED_PAGE_NAMES = {"cardscanr", "card scanr"}

_CONTEXT_JS = r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const html = document.documentElement ? document.documentElement.outerHTML : '';
  const url = location.href || '';
  const composer = /What.?s on your mind,\s*([^?\n]+)\?/i.exec(text);
  const commentAs = /Comment as\s+([^\n]+)/i.exec(text);
  const pageIds = [...html.matchAll(/page_id=(\d+)/g)].map(m => m[1]);
  const groupMatch = url.match(/\/groups\/([^/?#]+)/i);
  const profileId = (url.match(/[?&]id=(\d+)/) || [])[1]
    || (url.match(/\/profile\.php\?id=(\d+)/) || [])[1]
    || null;
  const onPageProfile = /\/CardScanR(\/?|$|\?)/i.test(url)
    || (profileId === '1183835114823533')
    || /facebook\.com\/profile\.php\?id=1183835114823533/i.test(url);
  const onHomeFeed = /^https?:\/\/(www\.)?facebook\.com\/?(\?|$)/i.test(url)
    && !/\/groups\//i.test(url) && !onPageProfile;
  const serviceUnavailable = /service unavailable/i.test(text)
    || /error fetching|temporarily blocked|try again later/i.test(text);
  const emptyShell = text.trim().length < 40 && html.length < 500;
  const loginWall = /facebook\.com\/login/i.test(url)
    || (/log in/i.test(document.title || '') && /login/i.test(url));
  return {
    url,
    title: document.title || '',
    textHead: text.replace(/\s+/g, ' ').slice(0, 280),
    composerName: composer ? composer[1].trim() : null,
    commentAsName: commentAs ? commentAs[1].trim().slice(0, 80) : null,
    pageIdsFromBoost: [...new Set(pageIds)].slice(0, 8),
    groupSlugOrId: groupMatch ? groupMatch[1] : null,
    profileId,
    onPageProfile,
    onHomeFeed,
    onGroup: !!groupMatch,
    professionalDashboard: /Professional dashboard/i.test(text),
    tipsForYourPage: /Tips for your Page/i.test(text),
    hasCardScanRNav: /Cardscanr/i.test(text),
    managePage: /Manage Page/i.test(text),
    serviceUnavailable,
    emptyShell,
    loginWall,
  };
})()
"""

_PROBE_SHORT_CIRCUIT_VERDICTS = frozenset(
    {
        "FAILED_CLOSED_CDP",
        "FAILED_CLOSED_NO_FB_TAB",
        "FAILED_CLOSED_EVAL",
    }
)

DRIVER_SKIP_ABORTED = frozenset({"CDP_DOWN", "NO_FB_TAB", "EVAL_ERROR"})

_VERDICT_DRIVER_ABORTED = frozenset(
    {
        "FAILED_CLOSED_LOGIN_WALL",
        "FAILED_CLOSED_IDENTITY",
        "FAILED_CLOSED_FACEBOOK_UNAVAILABLE",
        "FAILED_CLOSED_WRONG_SURFACE",
    }
)


def _now() -> datetime:
    return datetime.now(AEST)


def driver_aborted_value(summary: dict[str, Any]) -> str:
    """Map identity summary to grok_monitor `aborted` (skip statuses, else verdict)."""
    status = summary.get("status")
    if isinstance(status, str) and status in DRIVER_SKIP_ABORTED:
        return status
    verdict = summary.get("verdict")
    if isinstance(verdict, str) and verdict:
        return verdict
    if isinstance(status, str) and status:
        return status
    return "not_page"


def driver_skip_restore(aborted: str) -> bool:
    return aborted in DRIVER_SKIP_ABORTED


def _page_probe_summary(page_probe: dict[str, Any]) -> dict[str, Any]:
    return {
        "verdict": page_probe.get("verdict"),
        "asPage": page_probe.get("asPage"),
        "observed_at": page_probe.get("observed_at"),
        "cdp_reachable": page_probe.get("cdp_reachable"),
        "status": page_probe.get("status"),
        "error": page_probe.get("error"),
    }


def _status_from_page_probe(page_probe: dict[str, Any]) -> Optional[str]:
    explicit = page_probe.get("status")
    if isinstance(explicit, str) and explicit:
        return explicit
    if page_probe.get("cdp_reachable") is False:
        return "CDP_DOWN"
    verdict = page_probe.get("verdict") or ""
    if verdict == "FAILED_CLOSED_CDP":
        return "CDP_DOWN"
    if verdict == "FAILED_CLOSED_NO_FB_TAB":
        return "NO_FB_TAB"
    if verdict == "FAILED_CLOSED_EVAL":
        return "EVAL_ERROR"
    return None


def _closed_from_page_probe(page_probe: dict[str, Any]) -> dict[str, Any]:
    status = _status_from_page_probe(page_probe) or "EVAL_ERROR"
    return {
        "at": _now().isoformat(),
        "ok": False,
        "verdict": page_probe.get("verdict") or f"FAILED_CLOSED_{status}",
        "status": status,
        "asPage": False,
        "asGroupActor": False,
        "cdp_reachable": bool(page_probe.get("cdp_reachable")),
        "error": page_probe.get("error"),
        "reason": page_probe.get("error"),
        "pageProbe": _page_probe_summary(page_probe),
        "staleReuse": False,
    }


def probe_live_context(
    *,
    require_page_actor: bool = False,
    require_page_surface: bool = False,
    require_group: bool = False,
) -> dict[str, Any]:
    """Fresh CDP evaluate — never returns cached prior proof.

    require_page_actor: logged-in actor must be CardScanR Page (home feed OK).
    require_page_surface: URL must be the Page profile, never the home feed.
    """
    from facebook_page_identity import probe_identity
    import cdp_session

    # Always re-probe; do not accept previously stored asPage flags.
    page_probe = probe_identity()
    probe_status = _status_from_page_probe(page_probe)
    if page_probe.get("cdp_reachable") is False or (
        page_probe.get("verdict") in _PROBE_SHORT_CIRCUIT_VERDICTS
    ):
        closed = _closed_from_page_probe(page_probe)
        if probe_status:
            closed["status"] = probe_status
        return closed

    try:
        ctx = cdp_session.evaluate_sync(_CONTEXT_JS)
    except Exception as exc:
        return {
            "at": _now().isoformat(),
            "ok": False,
            "verdict": "FAILED_CLOSED_EVAL",
            "status": "EVAL_ERROR",
            "asPage": False,
            "asGroupActor": False,
            "cdp_reachable": True,
            "error": f"{type(exc).__name__}:{exc}",
            "reason": f"{type(exc).__name__}:{exc}",
            "pageProbe": _page_probe_summary(page_probe),
            "staleReuse": False,
        }

    if not isinstance(ctx, dict):
        return {
            "at": _now().isoformat(),
            "ok": False,
            "verdict": "FAILED_CLOSED_EVAL",
            "status": "EVAL_ERROR",
            "asPage": False,
            "asGroupActor": False,
            "cdp_reachable": True,
            "error": "context_eval_not_object",
            "reason": "context_eval_not_object",
            "pageProbe": _page_probe_summary(page_probe),
            "staleReuse": False,
        }

    page_ids = list(ctx.get("pageIdsFromBoost") or [])
    composer = (ctx.get("composerName") or "").strip().lower()
    comment_as = (ctx.get("commentAsName") or "").strip().lower()
    actor_name = composer or comment_as or None
    actor_is_page = bool(actor_name and actor_name in EXPECTED_PAGE_NAMES)
    page_id_match = EXPECTED_PAGE_ID in page_ids or ctx.get("profileId") == EXPECTED_PAGE_ID
    as_page = bool(
        page_probe.get("asPage")
        or (
            not ctx.get("loginWall")
            and not ctx.get("serviceUnavailable")
            and not ctx.get("emptyShell")
            and actor_is_page
            and (page_id_match or (ctx.get("professionalDashboard") and ctx.get("hasCardScanRNav")))
        )
    )
    as_group_actor = bool(ctx.get("onGroup") and (as_page or actor_is_page or comment_as))

    verdict = "CONTEXT_OK"
    if ctx.get("loginWall"):
        verdict = "FAILED_CLOSED_LOGIN_WALL"
        as_page = False
    elif ctx.get("serviceUnavailable") or ctx.get("emptyShell"):
        verdict = "FAILED_CLOSED_FACEBOOK_UNAVAILABLE"
        as_page = False
    elif require_page_actor and not as_page:
        verdict = "FAILED_CLOSED_IDENTITY"
    elif require_page_surface and (
        ctx.get("onHomeFeed") or not (ctx.get("onPageProfile") or page_id_match)
    ):
        verdict = "FAILED_CLOSED_WRONG_SURFACE"
    elif require_group and not ctx.get("onGroup"):
        verdict = "FAILED_CLOSED_WRONG_SURFACE"
    elif as_page:
        verdict = "LIVE_PAGE_IDENTITY_PROVEN"

    ok = verdict in {"CONTEXT_OK", "LIVE_PAGE_IDENTITY_PROVEN"}
    if require_page_actor and not as_page:
        ok = False
    if require_page_surface and verdict == "FAILED_CLOSED_WRONG_SURFACE":
        ok = False
    if require_group and not ctx.get("onGroup"):
        ok = False

    status: Optional[str] = None
    if as_page and ok:
        status = "ok"
    elif verdict in _VERDICT_DRIVER_ABORTED:
        status = verdict
    elif not as_page and page_probe.get("cdp_reachable") is not False:
        status = "not_page"

    return {
        "at": _now().isoformat(),
        "ok": bool(ok),
        "verdict": verdict,
        "status": status,
        "asPage": bool(as_page),
        "asGroupActor": bool(as_group_actor),
        "cdp_reachable": True,
        "actorName": actor_name,
        "expectedPageId": EXPECTED_PAGE_ID,
        "pageIdMatch": bool(page_id_match),
        "surface": {
            "url": ctx.get("url"),
            "onPageProfile": bool(ctx.get("onPageProfile")),
            "onHomeFeed": bool(ctx.get("onHomeFeed")),
            "onGroup": bool(ctx.get("onGroup")),
            "groupSlugOrId": ctx.get("groupSlugOrId"),
        },
        "evidence": {
            "composerName": ctx.get("composerName"),
            "commentAsName": ctx.get("commentAsName"),
            "pageIdsFromBoost": page_ids[:8],
            "textHead": ctx.get("textHead"),
            "title": ctx.get("title"),
        },
        "pageProbe": _page_probe_summary(page_probe),
        "staleReuse": False,
    }


def require_page_actor() -> dict[str, Any]:
    return probe_live_context(require_page_actor=True)


def summarize_identity(ctx: dict[str, Any]) -> dict[str, Any]:
    page_probe = ctx.get("pageProbe") if isinstance(ctx.get("pageProbe"), dict) else {}
    cdp_reachable = ctx.get("cdp_reachable")
    if cdp_reachable is None:
        cdp_reachable = page_probe.get("cdp_reachable")
    if cdp_reachable is None:
        cdp_reachable = True

    status = ctx.get("status")
    if status is None:
        if ctx.get("asPage"):
            status = "ok"
        elif ctx.get("verdict") == "FAILED_CLOSED_EVAL":
            status = "EVAL_ERROR"
        elif cdp_reachable is False or ctx.get("verdict") == "FAILED_CLOSED_CDP":
            status = "CDP_DOWN"
        elif ctx.get("verdict") == "FAILED_CLOSED_NO_FB_TAB":
            status = "NO_FB_TAB"
        elif ctx.get("verdict") in _VERDICT_DRIVER_ABORTED:
            status = ctx.get("verdict")
        elif not ctx.get("asPage"):
            status = "not_page"

    return {
        "status": status,
        "verdict": ctx.get("verdict"),
        "asPage": ctx.get("asPage"),
        "asGroupActor": ctx.get("asGroupActor"),
        "cdp_reachable": bool(cdp_reachable),
        "actorName": ctx.get("actorName"),
        "pageIdMatch": ctx.get("pageIdMatch"),
        "surface": ctx.get("surface"),
        "reason": ctx.get("reason") or ctx.get("error"),
        "error": ctx.get("error"),
        "pageProbe": page_probe,
        "staleReuse": False,
    }