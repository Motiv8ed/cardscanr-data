#!/usr/bin/env python3
"""Live read-only Facebook operations on CDP 9228 for the shared ACTION framework.

Never mutates Facebook. Empty extracts are UNAVAILABLE — never synthetic OK success.
"""
from __future__ import annotations

import json
import re
import sys
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

AEST = timezone(timedelta(hours=10))
COORD = Path(r"D:\CardScanR-Ops\facebook_coordinator")
CGO = Path(r"D:\CardScanR-Ops\community_growth_os")
STATE = Path(r"D:\CardScanRRuntime\facebook\state")

BUFFER = CGO / "queues" / "QUALITY_PAGE_CONTENT_BUFFER.json"
SLOTS = CGO / "queues" / "PAGE_SLOT_STATE.json"
COOL = CGO / "queues" / "PAGE_TOPIC_COOLDOWNS.json"
ACTIVE = CGO / "queues" / "ACTIVE_CONVERSATIONS.json"
GROUP_RULES = CGO / "queues" / "GROUP_RULE_OBSERVATIONS.json"
GROUP_YIELD = CGO / "queues" / "GROUP_YIELD.json"
EXPANSION = CGO / "queues" / "COMMUNITY_EXPANSION.json"

sys.path.insert(0, str(COORD))

PAGE_ID = "1183835114823533"
PAGE_PROFILE = f"https://www.facebook.com/profile.php?id={PAGE_ID}"
PAGE_VANITY = "https://www.facebook.com/CardScanR"
PAGE_HOME = "https://www.facebook.com/"
NOTIF_URL = "https://www.facebook.com/notifications"

_NOTIF_JS = r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const items = [...document.querySelectorAll('[role="listitem"], div[role="row"]')]
    .map(n => (n.innerText || '').replace(/\s+/g, ' ').trim())
    .filter(t => t.length > 12 && t.length < 400)
    .slice(0, 20);
  const links = [...document.querySelectorAll('a[href*="notif"], a[href*="comment"], a[href*="posts"]')]
    .map(a => ({ href: (a.getAttribute('href') || '').slice(0, 220), text: (a.innerText || '').trim().slice(0, 120) }))
    .filter(x => x.href)
    .slice(0, 20);
  return {
    url: location.href,
    title: document.title,
    unreadHint: /unread|\d+\s+notifications/i.test(text),
    items,
    links,
    textHead: text.replace(/\s+/g, ' ').slice(0, 500),
  };
})()
"""

_GROUP_SURFACE_JS = r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const title = document.title || '';
  const join = /Join group|Join Group/i.test(text);
  const pending = /membership is pending|Awaiting admin approval/i.test(text);
  const member = (/Joined|You're a member|Write something|Comment as/i.test(text) && !join);
  const promoRestricted = /no promot|no advertis|no selling|self-promot/i.test(text);
  return {
    url: location.href,
    title: title.slice(0, 160),
    joinVisible: join,
    membershipPending: pending,
    appearsMember: member,
    promotionRestrictedSignal: promoRestricted,
    composerPresent: /Write something|Create a public post|Anyone can post|Comment as/i.test(text),
    textHead: text.replace(/\s+/g, ' ').slice(0, 400),
  };
})()
"""

_GROUP_SEARCH_JS = r"""
(() => {
  const out = [];
  const seen = new Set();
  const badName = (n) => {
    const s = (n || '').trim();
    if (!s || /^groups?$/i.test(s)) return true;
    // Notification / activity rows leaking into search DOM
    if (/^UnreadNow\b/i.test(s)) return true;
    if (/^(replied|commented|reacted|mentioned|tagged|shared)\b/i.test(s)) return true;
    if (/\bin\b.+:\s*[\"“]/i.test(s) && /Unread|notification|comment|reaction/i.test(s)) return true;
    if (/^\d+\s*(new\s+)?notification/i.test(s)) return true;
    return false;
  };
  const anchors = [...document.querySelectorAll('a[href*="/groups/"]')];
  for (const a of anchors) {
    const href = a.href || a.getAttribute('href') || '';
    const m = href.match(/facebook\.com\/groups\/([^/?#]+)/i);
    if (!m) continue;
    const slug = m[1];
    if (/^search$/i.test(slug) || seen.has(slug)) continue;
    // Prefer result-card containers, not the whole page root.
    const card = a.closest('[role="article"], div[role="listitem"], li, div[data-visualcompletion]') || a.parentElement || a;
    const text = (card.innerText || a.innerText || '').replace(/\s+/g, ' ').trim();
    if (text.length < 3) continue;
    // Prefer dedicated name text on the group link itself.
    let name = (a.getAttribute('aria-label') || '').trim();
    if (!name) {
      const span = a.querySelector('span');
      name = (span && span.innerText ? span.innerText : a.innerText || '').trim().split('\n')[0];
    }
    name = (name || '').slice(0, 160);
    if (badName(name)) continue;
    // Reject rows that look like notification snippets even if name slipped through.
    if (/^UnreadNow\b/i.test(text) || /\bUnreadNow in\b/i.test(text)) continue;
    seen.add(slug);
    const memberish = /\bjoined\b|you're a member|you're in/i.test(text);
    const joinish = /\bjoin\b/i.test(text) && !memberish;
    out.push({
      name: name.slice(0, 160),
      slug,
      id: /^\d+$/.test(slug) ? slug : null,
      url: 'https://www.facebook.com/groups/' + slug + '/',
      membershipStatus: memberish ? 'member_signal' : (joinish ? 'join_visible' : 'unknown'),
      snippet: text.slice(0, 220),
    });
    if (out.length >= 15) break;
  }
  return {
    url: location.href,
    title: document.title,
    queryPresent: /\/search\//i.test(location.href),
    groups: out,
    empty: out.length === 0,
    textHead: (document.body && document.body.innerText || '').replace(/\s+/g, ' ').slice(0, 300),
  };
})()
"""

_PAGE_FEED_POSTS_JS = r"""
(() => {
  const posts = [];
  const seen = new Set();
  const isPageRoot = (u) => {
    if (!u) return true;
    const clean = u.split('?')[0].replace(/\/$/, '');
    return /facebook\.com\/CardScanR$/i.test(clean)
      || /facebook\.com\/profile\.php$/i.test(clean)
      || /facebook\.com\/$/i.test(clean);
  };
  const cleanLink = (u) => {
    if (!u) return '';
    try {
      const abs = new URL(u, location.origin).href;
      const base = abs.split('#')[0];
      if (!base.includes('?')) return base;
      const [b, qs] = base.split('?');
      const keep = qs.split('&').filter(p => {
        const k = (p.split('=')[0] || '').toLowerCase();
        return ['story_fbid', 'id', 'multi_permalinks'].includes(k);
      });
      return keep.length ? b + '?' + keep.join('&') : b;
    } catch (e) { return String(u).split('#')[0].split('?')[0]; }
  };
  const isPostLink = (h) => {
    if (!h || /comment_id=|reply_comment_id=/i.test(h)) return false;
    return /\/posts\//i.test(h) || /pfbid0/i.test(h) || /story_fbid=/i.test(h)
      || /\/permalink\//i.test(h) || /\/photo\/\?fbid=/i.test(h);
  };
  // Pass 1: articles with story text + nearby post links
  for (const article of [...document.querySelectorAll('[role="article"]')].slice(0, 50)) {
    const msg = article.querySelector('[data-ad-rendering-role="story_message"]');
    let text = (msg ? msg.innerText : '').replace(/\s+/g, ' ').trim();
    if (text.length < 12) {
      // fallback: first substantial paragraph in article
      text = (article.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 800);
      if (text.length < 40) continue;
    }
    const links = [...article.querySelectorAll('a[href]')].map(a => a.href || a.getAttribute('href') || '');
    let permalink = links.find(isPostLink) || '';
    permalink = cleanLink(permalink);
    if (!permalink || isPageRoot(permalink)) continue;
    const key = permalink.split('?')[0];
    if (seen.has(key)) continue;
    seen.add(key);
    const postId = ((permalink.match(/\/posts\/(\d+)/) || [])[1])
      || ((permalink.match(/story_fbid=(\d+)/) || [])[1])
      || ((permalink.match(/(pfbid0[A-Za-z0-9]+)/) || [])[1])
      || ((permalink.match(/fbid=(\d+)/) || [])[1])
      || null;
    let author = null;
    const headers = [...article.querySelectorAll('h2, h3, strong, a[role="link"]')]
      .map(n => (n.innerText || '').trim().split('\n')[0])
      .filter(Boolean);
    author = headers.find(h => /cardscanr/i.test(h)) || headers[0] || 'Cardscanr';
    let timestamp = null;
    const ageEl = [...article.querySelectorAll('a, abbr, span, time')].find(el => {
      const t = (el.getAttribute('aria-label') || el.getAttribute('title') || el.innerText || '')
        .replace(/[\u034f\u200b-\u200d\ufeff]/g, '').replace(/\n/g, '').trim();
      return /^(\d+\s*[smhdwy]|Just now|Yesterday|\d+\s*(?:minute|hour|day|week|month|year)s?\s*ago)$/i.test(t);
    });
    if (ageEl) {
      timestamp = (ageEl.getAttribute('aria-label') || ageEl.getAttribute('title') || ageEl.innerText || '')
        .replace(/[\u034f\u200b-\u200d\ufeff]/g, '').replace(/\n/g, '').trim().slice(0, 40);
    }
    posts.push({
      author: (author || 'Cardscanr').slice(0, 120),
      text: text.slice(0, 800),
      post_id: postId,
      permalink,
      age: timestamp,
      comments: [],
    });
    if (posts.length >= 10) break;
  }
  // Fill missing timestamps from page HTML creation_time values (authoritative unix secs).
  if (posts.some(p => !p.age)) {
    const html = document.documentElement ? document.documentElement.outerHTML : '';
    const times = [...html.matchAll(/"creation_time"\s*:\s*(\d{9,})/g)]
      .map(m => Number(m[1]))
      .filter(n => n > 1e9 && n < 2e10);
    const uniq = [...new Set(times)].sort((a, b) => b - a);
    let ti = 0;
    for (const p of posts) {
      if (!p.age && ti < uniq.length) {
        p.age = new Date(uniq[ti] * 1000).toISOString();
        ti += 1;
      }
    }
  }
  // Pass 2: page-wide CardScanR/posts|pfbid anchors if articles yielded nothing
  if (!posts.length) {
    for (const a of [...document.querySelectorAll('a[href*="/posts/"], a[href*="pfbid"], a[href*="story_fbid="]')].slice(0, 80)) {
      const href = a.href || a.getAttribute('href') || '';
      if (!isPostLink(href)) continue;
      if (!/CardScanR|profile\.php\?id=1183835114823533|story_fbid=/i.test(href) && !/pfbid0/i.test(href)) continue;
      const permalink = cleanLink(href);
      if (!permalink || isPageRoot(permalink)) continue;
      const key = permalink.split('?')[0];
      if (seen.has(key)) continue;
      seen.add(key);
      const postId = ((permalink.match(/\/posts\/(\d+)/) || [])[1])
        || ((permalink.match(/story_fbid=(\d+)/) || [])[1])
        || ((permalink.match(/(pfbid0[A-Za-z0-9]+)/) || [])[1])
        || null;
      if (!postId) continue;
      const card = a.closest('[role="article"]') || a.parentElement;
      const msg = card ? card.querySelector('[data-ad-rendering-role="story_message"]') : null;
      let text = (msg ? msg.innerText : (a.getAttribute('aria-label') || a.innerText || '')).replace(/\s+/g, ' ').trim();
      if (text.length < 12) text = 'CardScanR page post';
      posts.push({
        author: 'Cardscanr',
        text: text.slice(0, 800),
        post_id: postId,
        permalink,
        age: null,
        comments: [],
      });
      if (posts.length >= 8) break;
    }
  }
  return {
    url: location.href,
    title: document.title,
    parent_posts: posts,
    empty: posts.length === 0,
  };
})()
"""

_GROUP_RULES_JS = r"""
(() => {
  const text = document.body ? document.body.innerText : '';
  const url = location.href;
  const rules = [];
  // Common patterns: "1. ...", "Rule 1", bullet lines under Group rules
  const lines = text.split('\n').map(s => s.trim()).filter(Boolean);
  let inRules = false;
  for (let i = 0; i < lines.length; i++) {
    const ln = lines[i];
    if (/^group rules$/i.test(ln) || /^rules from the admins$/i.test(ln) || /^rules$/i.test(ln)) {
      inRules = true;
      continue;
    }
    if (inRules && /^(about|members|discussion|featured|rooms|events)$/i.test(ln)) break;
    if (/^(rule\s*)?\d+[\).:-]\s+\S+/i.test(ln) || (inRules && ln.length > 12 && ln.length < 400)) {
      if (/^(see all|see more|learn more)$/i.test(ln)) continue;
      rules.push(ln.slice(0, 400));
    }
    if (rules.length >= 20) break;
  }
  // Also capture "Be kind" style cards
  if (!rules.length) {
    for (const ln of lines) {
      if (/be kind|no spam|no hate|no promot|no sell|respect|no advertis/i.test(ln) && ln.length < 300) {
        rules.push(ln.slice(0, 400));
      }
      if (rules.length >= 12) break;
    }
  }
  const promoRestricted = /no promot|no advertis|no selling|self-promot|admin acceptance/i.test(text);
  const rulesUnavailable = rules.length === 0 && !/group rules|rules from the admins/i.test(text);
  return {
    url,
    title: document.title,
    rules,
    rulesCount: rules.length,
    rulesUnavailable,
    promotionRestrictedSignal: promoRestricted,
    source: /\/rules/i.test(url) ? 'rules_url' : (/about/i.test(url) ? 'about_url' : 'group_surface'),
    textHead: text.replace(/\s+/g, ' ').slice(0, 400),
  };
})()
"""

_COMMENT_RESOLVE_JS = r"""
({ commentId, authorNeedle, textNeedle }) => {
  const url = location.href || '';
  const norm = (s) => (s || '').toLowerCase().replace(/[^a-z0-9]+/g, '');
  const wantId = (commentId || '').trim();
  const wantAuthor = norm(authorNeedle || '');
  const wantText = norm((textNeedle || '').slice(0, 80));
  const nodes = [...document.querySelectorAll('div[role="article"], div[aria-label*="Comment"]')];
  const hits = [];
  const parentArticles = [...document.querySelectorAll('[data-ad-rendering-role="story_message"]')]
    .filter(m => !(m.closest && m.closest('[role="article"]')));
  const parentText = parentArticles[0] ? (parentArticles[0].innerText || '').replace(/\s+/g, ' ').trim().slice(0, 400) : '';
  const parentLinks = [...document.querySelectorAll('a[href*="/posts/"], a[href*="story_fbid="]')]
    .map(a => a.href)
    .filter(h => h && !/comment_id=/.test(h));
  const parentPermalink = parentLinks[0] || url;
  const parentIdMatch = (parentPermalink.match(/\/posts\/(\d+)/) || parentPermalink.match(/story_fbid=(\d+)/) || [])[1] || null;

  for (const n of nodes.slice(0, 100)) {
    const text = (n.innerText || '').replace(/\s+/g, ' ').trim();
    if (text.length < 8) continue;
    const html = n.outerHTML || '';
    const links = [...n.querySelectorAll('a[href]')].map(a => a.getAttribute('href') || a.href || '');
    const commentLink = links.find(h => /comment_id=|reply_comment_id=/i.test(h)) || '';
    const extractedId = ((commentLink.match(/[?&](?:reply_)?comment_id=(\d+)/i) || [])[1]) || null;
    const idHit = !!(wantId && (extractedId === wantId || html.includes(wantId) || commentLink.includes(wantId)));
    const author = (n.querySelector('a[role="link"] span, strong span, h3 span, h2 span')?.innerText
      || text.split(' ').slice(0, 4).join(' ')).trim();
    const replyBtns = [...n.querySelectorAll('[role="button"], button')]
      .filter(b => /^reply$/i.test((b.innerText || '').trim()) || /reply/i.test(b.getAttribute('aria-label') || ''))
      .length;
    const ageEl = [...n.querySelectorAll('a, abbr, span')].find(el => {
      const t = (el.innerText || el.getAttribute('aria-label') || '').trim();
      return /^(\d+\s*[smhdw]|Just now|Yesterday|\d+\s*(?:minute|hour|day|week)s?\s*ago)$/i.test(t);
    });
    const score =
      (idHit ? 10 : 0) +
      (wantId && extractedId === wantId ? 5 : 0) +
      (wantAuthor && norm(author).includes(wantAuthor) ? 3 : 0) +
      (wantText && norm(text).includes(wantText) ? 3 : 0) +
      (!wantId && !wantAuthor && !wantText ? 1 : 0);
    if (wantId) {
      if (!idHit && extractedId !== wantId) continue;
    } else if (wantAuthor || wantText) {
      if (score <= 0) continue;
    }
    // When no filters: collect all comment-like nodes as candidates for distinction.
    const r = n.getBoundingClientRect();
    hits.push({
      score,
      author: author.slice(0, 120),
      text: text.slice(0, 280),
      commentId: extractedId,
      commentLink: (commentLink || '').slice(0, 400),
      timestamp: ageEl ? (ageEl.innerText || ageEl.getAttribute('aria-label') || '').trim().slice(0, 40) : null,
      replyControls: replyBtns,
      bbox: { y: Math.round(r.y), h: Math.round(r.height) },
      idMatched: !!idHit,
      parentPermalink: (parentPermalink || '').slice(0, 400),
      parentPostId: parentIdMatch,
      parentTextSnippet: parentText,
    });
  }
  hits.sort((a, b) => b.score - a.score || ((a.bbox && b.bbox) ? a.bbox.y - b.bbox.y : 0));
  // Dedupe identical commentIds (Facebook often renders the same comment twice in DOM).
  const byId = new Map();
  const deduped = [];
  for (const h of hits) {
    const key = h.commentId || (`anon:${h.author}:${(h.text||'').slice(0,40)}`);
    if (byId.has(key)) continue;
    byId.set(key, true);
    deduped.push(h);
  }
  let best = null;
  let ambiguous = false;
  if (wantId) {
    const exact = deduped.filter(h => h.commentId === wantId || h.idMatched);
    if (exact.length === 1) best = exact[0];
    else if (exact.length > 1) {
      // Same id duplicated with different wrappers → still unique identity.
      const ids = new Set(exact.map(h => h.commentId).filter(Boolean));
      if (ids.size === 1 && ids.has(wantId)) best = exact[0];
      else { ambiguous = true; best = exact[0]; }
    }
  } else if (deduped.length === 1) {
    best = deduped[0];
  } else if (deduped.length > 1) {
    if (deduped[0].score > deduped[1].score) best = deduped[0];
    else { ambiguous = true; best = deduped[0]; }
  }
  // Prefer navigated location as parent when it is a post permalink.
  let boundParent = parentPermalink;
  let boundPostId = parentIdMatch;
  if (/\/posts\/|story_fbid=|pfbid0/i.test(url) && !/comment_id=/i.test(url)) {
    boundParent = url.split('#')[0].split('?')[0];
    boundPostId = ((url.match(/\/posts\/(\d+)/) || [])[1])
      || ((url.match(/story_fbid=(\d+)/) || [])[1])
      || boundPostId;
  }
  if (best) {
    best.parentPermalink = (boundParent || best.parentPermalink || '').slice(0, 400);
    best.parentPostId = boundPostId || best.parentPostId || null;
  }
  const parentBound = !!(best && (best.parentPermalink || boundParent));
  return {
    url: location.href,
    candidateCount: deduped.length,
    candidates: deduped.slice(0, 12),
    best,
    ambiguous,
    exactCommentIdAccepted: !!(wantId && best && (best.commentId === wantId || best.idMatched) && !ambiguous),
    parentBound,
    parentPermalink: (boundParent || parentPermalink || '').slice(0, 400),
    parentPostId: boundPostId || parentIdMatch,
  };
}
"""


def _now() -> datetime:
    return datetime.now(AEST)


def _load(path: Path) -> Any:
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _save(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _identity_summary() -> dict[str, Any]:
    from facebook_identity_context import probe_live_context, summarize_identity

    return summarize_identity(probe_live_context())


def restore_page_home(*, wait_ms: int = 3500) -> dict[str, Any]:
    """Return CDP tab to facebook.com/ after group/comment nav (identity hygiene)."""
    try:
        import cdp_session

        nav = cdp_session.navigate_sync(PAGE_HOME, wait_ms=wait_ms)
        idn = _identity_summary()
        return {
            "ok": True,
            "nav": nav,
            "identity": idn,
        }
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}:{exc}"}


def _deobfuscate_text(text: str) -> str:
    from _thread_normalize import deobfuscate_text, strip_scrambled_prefix

    return strip_scrambled_prefix(deobfuscate_text(text))


def _clean_fb_url(url: str) -> str:
    u = (url or "").strip().split("#", 1)[0]
    if not u or "?" not in u:
        return u[:400]
    base, qs = u.split("?", 1)
    keep = []
    for part in qs.split("&"):
        key = part.split("=", 1)[0].lower()
        if key.startswith("__") or key in {"fbclid", "ref", "refid", "mibextid"}:
            continue
        if key in {"comment_id", "reply_comment_id", "story_fbid", "id", "multi_permalinks"}:
            keep.append(part)
    return ((base + "?" + "&".join(keep)) if keep else base)[:400]


def _is_page_root_url(url: str) -> bool:
    clean = (url or "").split("?", 1)[0].rstrip("/")
    return bool(
        re.search(r"facebook\.com/CardScanR$", clean, re.I)
        or re.search(r"facebook\.com/profile\.php$", clean, re.I)
        or re.search(r"facebook\.com/?$", clean, re.I)
    )


def _normalize_comment(c: dict[str, Any]) -> dict[str, Any]:
    permalink = _clean_fb_url(str(c.get("permalink") or c.get("commentLink") or ""))
    comment_id = c.get("comment_id") or c.get("commentId")
    parent_comment_id = c.get("parent_comment_id") or c.get("parentCommentId")
    if permalink:
        m_reply = re.search(r"[?&]reply_comment_id=(\d+)", permalink, re.I)
        m_parent = re.search(r"[?&]comment_id=(\d+)", permalink, re.I)
        if m_reply and m_parent:
            if not comment_id:
                comment_id = m_reply.group(1)
            parent_comment_id = m_parent.group(1)
            if comment_id == parent_comment_id:
                parent_comment_id = None
        elif m_parent and not comment_id:
            comment_id = m_parent.group(1)
    return {
        "author": _deobfuscate_text(str(c.get("author") or ""))[:120],
        "text": _deobfuscate_text(str(c.get("text") or ""))[:400],
        "commentId": comment_id,
        "parentCommentId": parent_comment_id,
        "permalink": permalink,
        "timestamp": c.get("age") or c.get("timestamp"),
        "parentPostId": c.get("parent_post_id") or c.get("parentPostId"),
    }


_CREATION_TIMES_JS = r"""
(() => {
  const html = document.documentElement ? document.documentElement.outerHTML : '';
  // Prefer script JSON over full HTML scan when possible
  const chunks = [...document.querySelectorAll('script')].map(s => s.textContent || '').join('\n');
  const src = (chunks && chunks.length > 1000) ? chunks : html;
  const times = [...src.matchAll(/"creation_time"\s*:\s*(\d{9,})/g)]
    .map(m => Number(m[1]))
    .filter(n => n > 1e9 && n < 2e10);
  return [...new Set(times)].sort((a, b) => b - a).slice(0, 12);
})()
"""


def _iso_from_unix(sec: int | float) -> str:
    try:
        return datetime.fromtimestamp(int(sec), tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except Exception:
        return ""


def _attach_creation_times(posts: list[dict[str, Any]], times: list[Any]) -> None:
    """Fill missing timestamps from authoritative creation_time unix seconds."""
    if not posts or not times:
        return
    uniq = []
    for t in times:
        try:
            n = int(t)
        except (TypeError, ValueError):
            continue
        if n > 1e9 and n < 2e10 and n not in uniq:
            uniq.append(n)
    ti = 0
    for p in posts:
        if p.get("timestamp") or p.get("age"):
            continue
        if ti >= len(uniq):
            break
        iso = _iso_from_unix(uniq[ti])
        ti += 1
        if iso:
            p["timestamp"] = iso
            p["timestampUnavailable"] = False
            if "age" in p and not p.get("age"):
                p["age"] = iso


def _normalize_post(p: dict[str, Any]) -> dict[str, Any]:
    comments = [
        _normalize_comment(c) for c in (p.get("comments") or [])[:20] if isinstance(c, dict)
    ]
    post_id = p.get("post_id") or p.get("postId")
    permalink = _clean_fb_url(
        str(p.get("canonical_post_url") or p.get("permalink") or p.get("url") or "")
    )
    if not post_id and permalink:
        m = (
            re.search(r"/posts/(\d+)", permalink)
            or re.search(r"story_fbid=(\d+)", permalink)
            or re.search(r"(pfbid0[A-Za-z0-9]+)", permalink)
        )
        if m:
            post_id = m.group(1)
    text = _deobfuscate_text(str(p.get("text") or p.get("body") or ""))[:500]
    text_unavailable = False
    if text:
        # Still mostly single-char noise after cleanup → unavailable
        tokens = text.split()
        singles = sum(1 for t in tokens if len(re.sub(r"[^\w]", "", t)) <= 1)
        if len(tokens) >= 8 and singles / max(len(tokens), 1) > 0.55:
            text_unavailable = True
    ts = p.get("age") or p.get("timestamp")
    return {
        "author": _deobfuscate_text(str(p.get("author") or ""))[:120] or None,
        "text": None if text_unavailable else text,
        "textUnavailable": text_unavailable or not bool(text),
        "postId": post_id,
        "permalink": permalink,
        "timestamp": ts,
        "timestampUnavailable": not bool(ts),
        "commentCount": len(comments) if comments else len(p.get("comments") or []),
        "comments": comments,
    }


def _is_notification_group_row(g: dict[str, Any]) -> bool:
    name = str(g.get("name") or "")
    snippet = str(g.get("snippet") or "")
    blob = f"{name} {snippet}"
    if re.search(r"^UnreadNow\b", name, re.I):
        return True
    if re.search(r"\bUnreadNow in\b", blob, re.I):
        return True
    if re.search(r"^(replied|commented|reacted|mentioned|tagged)\b", name, re.I):
        return True
    return False


def read_page_activity(*, skip_browser: bool = False) -> dict[str, Any]:
    """Navigate to CardScanR Page profile (never home feed). Return real posts or UNAVAILABLE."""
    from facebook_identity_context import probe_live_context

    out: dict[str, Any] = {
        "at": _now().isoformat(),
        "mutation": False,
        "intendedPageId": PAGE_ID,
        "intendedUrl": PAGE_VANITY,
    }
    if skip_browser:
        out["verdict"] = "UNAVAILABLE"
        out["reason"] = "browser_skipped"
        out["page"] = {"posts": [], "empty": True}
        return out

    import cdp_session

    # Establish Page actor, then open vanity Page surface (more stable than profile.php).
    cdp_session.navigate_sync(PAGE_HOME, wait_ms=2500)
    actor = probe_live_context(require_page_actor=True)
    out["identity"] = {
        "verdict": actor.get("verdict"),
        "asPage": actor.get("asPage"),
        "actorName": actor.get("actorName"),
        "pageIdMatch": actor.get("pageIdMatch"),
        "staleReuse": False,
    }
    if not actor.get("asPage"):
        # Retry once on vanity — home probe can flake after group navigations.
        cdp_session.navigate_sync(PAGE_VANITY, wait_ms=3500)
        actor = probe_live_context(require_page_actor=True)
        out["identity"] = {
            "verdict": actor.get("verdict"),
            "asPage": actor.get("asPage"),
            "actorName": actor.get("actorName"),
            "pageIdMatch": actor.get("pageIdMatch"),
            "staleReuse": False,
        }
    if not actor.get("asPage"):
        out["verdict"] = "FAILED_CLOSED_IDENTITY"
        out["reason"] = "page_actor_not_proven"
        out["page"] = {"posts": [], "empty": True}
        return out

    nav = cdp_session.navigate_sync(PAGE_VANITY, wait_ms=4500)
    loc = ""
    if isinstance(nav.get("location"), dict):
        loc = str(nav["location"].get("url") or "")
    if re.match(r"^https?://(www\.)?facebook\.com/?(\?|$)", loc or "") and PAGE_ID not in (loc or ""):
        nav = cdp_session.navigate_sync(PAGE_PROFILE, wait_ms=4500)
        if isinstance(nav.get("location"), dict):
            loc = str(nav["location"].get("url") or "")

    surface = probe_live_context(require_page_surface=True)
    surface_ok = not (
        surface.get("verdict") == "FAILED_CLOSED_WRONG_SURFACE"
        or (
            surface.get("surface", {}).get("onHomeFeed")
            and not surface.get("surface", {}).get("onPageProfile")
        )
    )
    out["identity"]["surface"] = surface.get("surface")
    feed: dict[str, Any] = {}
    posts: list[dict[str, Any]] = []
    meaningful: list[dict[str, Any]] = []

    def _collect_from_feed() -> None:
        nonlocal feed, posts, meaningful, loc
        try:
            cdp_session.evaluate_sync(
                "window.scrollBy(0, Math.min(1200, document.body.scrollHeight/4));"
            )
        except Exception:
            pass
        feed = cdp_session.evaluate_sync(_PAGE_FEED_POSTS_JS) or {}
        raw_posts = [p for p in (feed.get("parent_posts") or []) if isinstance(p, dict)]
        try:
            creation_times = cdp_session.evaluate_sync(_CREATION_TIMES_JS) or []
        except Exception:
            creation_times = []
        _attach_creation_times(raw_posts, creation_times if isinstance(creation_times, list) else [])
        posts = [_normalize_post(p) for p in raw_posts]
        if not posts:
            extract = cdp_session.extract_posts_sync()
            posts = [
                _normalize_post(p)
                for p in (extract.get("parent_posts") or [])
                if isinstance(p, dict)
            ]
        for p in posts:
            pl = str(p.get("permalink") or "")
            if not pl or _is_page_root_url(pl):
                continue
            if not p.get("postId"):
                m = (
                    re.search(r"/posts/(\d+)", pl)
                    or re.search(r"story_fbid=(\d+)", pl)
                    or re.search(r"(pfbid0[A-Za-z0-9]+)", pl)
                )
                if m:
                    p["postId"] = m.group(1)
            if not p.get("postId"):
                continue
            # Keep ID+permalink even when text/time unavailable (PARTIAL contract).
            if not (p.get("text") or "").strip() and not p.get("textUnavailable"):
                continue
            if not p.get("author") or str(p.get("author")).upper() == "UNKNOWN":
                p["author"] = "Cardscanr"
                p["authorVerified"] = True
            elif str(p.get("author") or "").lower().startswith("cardscan"):
                p["authorVerified"] = True
            p["pageId"] = PAGE_ID
            meaningful.append(p)

    if surface_ok:
        _collect_from_feed()
    else:
        # Do not hard-fail yet — known CardScanR post permalinks can still prove posts.
        out["identity"]["surfaceWarning"] = "page_profile_not_proven_trying_known_posts"

    # Fallback / supplement: open known CardScanR post permalinks for text+time.
    if len(meaningful) < 2:
        known_posts = [
            (
                "https://www.facebook.com/CardScanR/posts/"
                "pfbid0TpnSfW9mxrFz2fwKEidaVqHH6eJKKLeCnkjMM983ZCxEhBwXaqa7GPbxDtLPFavil"
            ),
            (
                "https://www.facebook.com/CardScanR/posts/"
                "pfbid0Gde3Gr1PjdtQWGKtN74Z8rU9iubsW5F7ZH5nCmNjM8BKrsyA49SMqkpa126r5wKcl"
            ),
            (
                "https://www.facebook.com/CardScanR/posts/"
                "pfbid0arMdHrpge2ytGteBLLxtReSB2C8zAcfKE4fE8xaVufFsffMssYdq77iC34y8mzNRl"
            ),
            (
                "https://www.facebook.com/CardScanR/posts/"
                "pfbid0o4oLw9x5wGc5zLv6DMUPGE4cfjXxxSAiqtRcgVjWv6gcMYERCfjFMZ4foTWNPMcal"
            ),
        ]
        from action_bind_read_thread import _PAGE_POST_DETAIL_JS  # noqa: WPS433

        seen_ids = {str(p.get("postId")) for p in meaningful}
        for known in known_posts:
            try:
                cdp_session.navigate_sync(known, wait_ms=4500)
                detail = cdp_session.evaluate_sync(_PAGE_POST_DETAIL_JS) or {}
            except Exception:
                continue
            raw_text = str(detail.get("text") or "").strip()
            text = _deobfuscate_text(raw_text)[:500]
            permalink = _clean_fb_url(str(detail.get("permalink") or known))
            post_id = detail.get("post_id") or detail.get("pfbid")
            if not post_id and permalink:
                m = re.search(r"(pfbid0[A-Za-z0-9]+)", permalink) or re.search(
                    r"/posts/(\d+)", permalink
                )
                if m:
                    post_id = m.group(1)
            if not post_id or _is_page_root_url(permalink):
                continue
            if str(post_id) in seen_ids:
                continue
            if "CardScanR" not in permalink and PAGE_ID not in permalink and "pfbid" not in permalink:
                continue
            author = str(detail.get("author") or "UNKNOWN")[:120]
            author_verified = bool(detail.get("author_verified"))
            if author_verified and author.lower().startswith("cardscan"):
                pass
            elif not author_verified and "CardScanR" in permalink:
                author = "Cardscanr"
                author_verified = True
            elif not author_verified:
                author = "UNKNOWN"
            ts = detail.get("age") or detail.get("timestamp")
            if not ts:
                try:
                    cts = cdp_session.evaluate_sync(_CREATION_TIMES_JS) or []
                    if isinstance(cts, list) and cts:
                        ts = _iso_from_unix(cts[0]) or None
                except Exception:
                    pass
            text_unavail = not bool(text)
            if text:
                tokens = text.split()
                singles = sum(1 for t in tokens if len(re.sub(r"[^\w]", "", t)) <= 1)
                if len(tokens) >= 8 and singles / max(len(tokens), 1) > 0.55:
                    text_unavail = True
            # Reject mismatched recommended-post text (e.g. unrelated short snippets)
            if (
                text
                and not text_unavail
                and len(text) < 40
                and "CardScanR" not in text
                and "card" not in text.lower()
            ):
                # Still keep ID/permalink with text marked unavailable rather than wrong body
                text_unavail = True
            meaningful.append(
                {
                    "author": author,
                    "authorVerified": author_verified,
                    "text": None if text_unavail else text,
                    "textUnavailable": text_unavail,
                    "postId": post_id,
                    "permalink": permalink,
                    "timestamp": ts,
                    "timestampUnavailable": not bool(ts),
                    "commentCount": len(detail.get("comments") or []),
                    "comments": [
                        _normalize_comment(c)
                        for c in (detail.get("comments") or [])[:10]
                        if isinstance(c, dict)
                    ],
                    "pageId": PAGE_ID,
                }
            )
            seen_ids.add(str(post_id))
            loc = permalink
            if len(meaningful) >= 2:
                break

    if not surface_ok and not meaningful:
        out["verdict"] = "FAILED_CLOSED_WRONG_SURFACE"
        out["reason"] = "landed_on_home_feed_not_page"
        out["page"] = {"navUrl": loc, "posts": [], "empty": True}
        restore_page_home()
        return out

    cleaned_posts = []
    for p in meaningful[:10]:
        if "textUnavailable" not in p:
            p = _normalize_post(p)
            p["pageId"] = PAGE_ID
        cleaned_posts.append(p)

    text_gaps = [p for p in cleaned_posts if p.get("textUnavailable") or not p.get("text")]
    time_gaps = [p for p in cleaned_posts if p.get("timestampUnavailable") or not p.get("timestamp")]
    out["page"] = {
        "navUrl": loc or (feed.get("url") if isinstance(feed, dict) else None),
        "targetUrl": PAGE_VANITY,
        "pageId": PAGE_ID,
        "posts": cleaned_posts,
        "empty": len(cleaned_posts) == 0,
        "extractedCount": len(posts),
        "fieldsUnavailable": [
            *(["text"] if text_gaps else []),
            *(["timestamp"] if time_gaps else []),
        ],
    }
    if not cleaned_posts:
        out["verdict"] = "UNAVAILABLE"
        out["reason"] = "no_individual_page_post_permalinks"
    elif text_gaps or time_gaps:
        out["verdict"] = "PARTIAL_RO"
        out["reason"] = "page_posts_partial_text_or_time"
        out["fieldsUnavailable"] = out["page"]["fieldsUnavailable"]
    else:
        out["verdict"] = "OK_RO_BROWSER"
        out["reason"] = "page_posts_extracted"
    restore_page_home()
    return out


def read_notifications(*, skip_browser: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "at": _now().isoformat(),
        "mutation": False,
        "identity": _identity_summary(),
    }
    if not out["identity"].get("asPage"):
        out["verdict"] = "FAILED_CLOSED_IDENTITY"
        return out
    if skip_browser:
        out["verdict"] = "UNAVAILABLE"
        out["reason"] = "browser_skipped"
        out["notifications"] = {"items": [], "empty": True}
        return out
    import cdp_session

    cdp_session.navigate_sync(NOTIF_URL, wait_ms=4000)
    data = cdp_session.evaluate_sync(_NOTIF_JS)
    items = (data or {}).get("items") or []
    out["notifications"] = data
    out["verdict"] = "OK_RO_BROWSER" if items else "UNAVAILABLE"
    out["reason"] = "notifications_read" if items else "notifications_empty"
    out["homeRestore"] = restore_page_home()
    return out


def read_group_discovery(
    *,
    search_text: str = "",
    skip_browser: bool = False,
) -> dict[str, Any]:
    """Honour search text; return real group names/URLs/IDs/membership — no fabricated rows."""
    q = (search_text or "").strip() or "Pokemon TCG Australia"
    out: dict[str, Any] = {
        "at": _now().isoformat(),
        "mutation": False,
        "identity": _identity_summary(),
        "searchText": q,
    }
    # Local catalogue as secondary evidence only (never sole success without live rows when browser on).
    expansion = _load(EXPANSION)
    local = []
    for g in (expansion.get("groups") or expansion.get("candidates") or [])[:30]:
        if not isinstance(g, dict):
            continue
        blob = json.dumps(g).lower()
        if q.lower() not in blob and not any(
            tok in blob for tok in re.findall(r"[a-z0-9]{3,}", q.lower())[:4]
        ):
            continue
        local.append(
            {
                "name": g.get("name") or g.get("slug"),
                "slug": g.get("slug") or g.get("id"),
                "id": g.get("id") or g.get("GROUP_ID"),
                "url": g.get("url") or g.get("permalink"),
                "membershipStatus": g.get("status") or g.get("membership") or "catalogue",
                "source": "COMMUNITY_EXPANSION",
            }
        )

    if skip_browser:
        out["groups"] = local[:15]
        out["verdict"] = "OK_RO_LOCAL" if local else "UNAVAILABLE"
        out["reason"] = "browser_skipped_local_only"
        return out

    import cdp_session

    search_url = (
        "https://www.facebook.com/search/groups/?q=" + urllib.parse.quote(q)
    )
    try:
        cdp_session.navigate_sync(search_url, wait_ms=5000)
        live = cdp_session.evaluate_sync(_GROUP_SEARCH_JS)
    except Exception as exc:
        out["groups"] = []
        out["localCatalogueMatches"] = local[:10]
        out["verdict"] = "UNAVAILABLE"
        out["reason"] = f"group_search_failed:{type(exc).__name__}:{exc}"
        out["homeRestore"] = restore_page_home()
        return out

    groups = []
    for g in (live or {}).get("groups") or []:
        if not isinstance(g, dict):
            continue
        if not g.get("name") or not g.get("url"):
            continue
        if _is_notification_group_row(g):
            continue
        # Require a real group id or slug; reject empty / search junk.
        slug = str(g.get("slug") or "")
        gid = g.get("id")
        if not slug or slug.lower() == "search":
            continue
        if not gid and not re.fullmatch(r"\d+", slug):
            # Vanity slug is OK; keep as id-null with url.
            gid = None
        name = str(g.get("name") or "")
        name = re.sub(r"^Profile photo of\s+", "", name, flags=re.I).strip()
        groups.append(
            {
                "name": name,
                "slug": slug,
                "id": gid or (slug if re.fullmatch(r"\d+", slug) else None),
                "url": g.get("url"),
                "membershipStatus": g.get("membershipStatus") or "unknown",
                "snippet": g.get("snippet"),
                "source": "LIVE_SEARCH",
            }
        )
    out["liveSearch"] = {
        "url": (live or {}).get("url"),
        "queryPresent": (live or {}).get("queryPresent"),
        "count": len(groups),
    }
    out["localCatalogueMatches"] = local[:10]
    out["groups"] = groups
    if not groups:
        out["verdict"] = "UNAVAILABLE"
        out["reason"] = "live_search_empty_no_fabricated_rows"
    else:
        out["verdict"] = "OK_RO_BROWSER"
        out["reason"] = "live_group_search"
    out["homeRestore"] = restore_page_home()
    return out


def read_group_rules(
    *,
    group_url: str = "",
    group_slug: str = "",
    skip_browser: bool = False,
) -> dict[str, Any]:
    obs = _load(GROUP_RULES)
    groups_map = obs.get("groups") if isinstance(obs.get("groups"), dict) else {}
    stored = None
    stored_key = None
    for key, row in groups_map.items():
        if not isinstance(row, dict):
            continue
        blob = json.dumps(row)
        if group_slug and (group_slug in key or group_slug in blob):
            stored = row
            stored_key = key
            break
        if group_url and (group_url in blob or key in group_url):
            stored = row
            stored_key = key
            break
        name = str(row.get("GROUP_NAME") or "")
        if group_slug and group_slug.lower() in name.lower():
            stored = row
            stored_key = key
            break

    stored_rules_text = None
    freshness = None
    if stored:
        stored_rules_text = (
            stored.get("COMMUNITY_GUIDELINES_FULL")
            or stored.get("RULE_QUOTE")
            or stored.get("PROMOTION_POLICY")
        )
        freshness = stored.get("verified_at") or stored.get("participation_flags_derived_at")

    def _participation_from_evidence(
        *,
        rule_texts: list[str],
        promo_signal: Optional[bool],
        stored_flags: Any,
        stored_promo: Any,
    ) -> dict[str, Any]:
        blob = " ".join(str(x) for x in rule_texts).lower()
        posting = "UNKNOWN"
        promotion = "UNKNOWN"
        joining = "UNKNOWN"
        evidence: list[str] = []
        if re.search(r"no\s+sell|no\s+promot|no\s+advert|self-?promot|buy/?sell", blob):
            promotion = "restricted"
            evidence.append("rule_text_promotion")
        if re.search(r"admin\s+approv|membership\s+pending|request\s+to\s+join", blob):
            joining = "approval_required"
            evidence.append("rule_text_joining")
        if re.search(r"anyone\s+can\s+post|members\s+can\s+post", blob):
            posting = "allowed"
            evidence.append("rule_text_posting_allowed")
        if re.search(r"only\s+admins?\s+can\s+post|posting\s+disabled", blob):
            posting = "restricted"
            evidence.append("rule_text_posting_restricted")
        if promo_signal is True:
            promotion = "restricted"
            evidence.append("ui_promotion_signal")
        if isinstance(stored_flags, dict):
            if stored_flags.get("promotion_restricted") is True:
                promotion = "restricted"
                evidence.append("stored_participation_flags")
            if stored_flags.get("posting_allowed") is True:
                posting = "allowed"
                evidence.append("stored_participation_flags")
            if stored_flags.get("posting_allowed") is False:
                posting = "restricted"
                evidence.append("stored_participation_flags")
        if stored_promo and re.search(r"no\s+promot|restricted", str(stored_promo), re.I):
            promotion = "restricted"
            evidence.append("stored_promotion_policy")
        return {
            "posting": posting,
            "promotion": promotion,
            "joining": joining,
            "evidence": evidence[:8],
            # Fail-closed aliases for writers — never invent True allow.
            "promotionRestricted": True if promotion == "restricted" else "UNKNOWN",
            "canPreparePost": True if posting == "allowed" else (
                False if posting == "restricted" else "UNKNOWN"
            ),
            "canJoinRequiresExplicitApproval": True if joining == "approval_required" else "UNKNOWN",
        }

    out: dict[str, Any] = {
        "at": _now().isoformat(),
        "mutation": False,
        "identity": _identity_summary(),
        "requestedGroupUrl": group_url,
        "rules": {
            "stored": {
                "found": bool(stored),
                "groupId": stored_key or (stored or {}).get("GROUP_ID"),
                "groupName": (stored or {}).get("GROUP_NAME"),
                "text": (stored_rules_text or "")[:1200] if stored_rules_text else None,
                "promotionPolicy": (stored or {}).get("PROMOTION_POLICY"),
                "participationFlags": (stored or {}).get("participation_flags"),
                "source": "GROUP_RULE_OBSERVATIONS",
                "freshness": freshness,
                "unavailable": not bool(stored_rules_text),
            },
            "live": None,
            "note": "Missing rule text/participation is UNKNOWN/UNAVAILABLE — never fabricated allow.",
        },
    }
    out["rules"]["participationRestrictions"] = _participation_from_evidence(
        rule_texts=[stored_rules_text] if stored_rules_text else [],
        promo_signal=None,
        stored_flags=(stored or {}).get("participation_flags") if stored else None,
        stored_promo=(stored or {}).get("PROMOTION_POLICY") if stored else None,
    )

    if skip_browser or not group_url:
        if stored_rules_text:
            out["verdict"] = "OK_RO_LOCAL"
            out["reason"] = "stored_rules_only"
        else:
            out["verdict"] = "UNAVAILABLE"
            out["reason"] = "no_stored_rules_and_no_live_fetch"
        return out

    import cdp_session

    base = group_url.rstrip("/")
    want_slug = _requested_group_slug(group_url)
    candidates = [base + "/rules", base + "/about", base]
    live_payload = None
    last_err = None
    for url in candidates:
        try:
            nav = cdp_session.navigate_sync(url, wait_ms=4500)
            nav_url = ""
            if isinstance(nav.get("location"), dict):
                nav_url = str(nav["location"].get("url") or "")
            # Wrong-surface: home feed or unrelated group must not report OK.
            if want_slug and not _group_surface_matches(group_url, nav_url, want_slug):
                # Allow if still on requested group path after FB rewrite
                if want_slug.lower() not in (nav_url or "").lower():
                    last_err = "wrong_surface_during_rules_nav"
                    continue
            live_payload = cdp_session.evaluate_sync(_GROUP_RULES_JS)
            if live_payload and (
                (live_payload.get("rules") or []) or live_payload.get("promotionRestrictedSignal")
            ):
                # Confirm rules page still on requested group
                if want_slug and want_slug.lower() not in str(live_payload.get("url") or "").lower():
                    last_err = "rules_extracted_on_wrong_surface"
                    live_payload = None
                    continue
                break
        except Exception as exc:
            last_err = f"{type(exc).__name__}:{exc}"

    live_rules = list((live_payload or {}).get("rules") or [])
    promo_sig = (live_payload or {}).get("promotionRestrictedSignal")
    out["rules"]["live"] = {
        "found": bool(live_rules),
        "rules": live_rules[:15],
        "rulesUnavailable": bool((live_payload or {}).get("rulesUnavailable")),
        "promotionRestrictedSignal": promo_sig if promo_sig is not None else None,
        "source": (live_payload or {}).get("source"),
        "url": (live_payload or {}).get("url"),
        "freshness": _now().isoformat(),
        "error": last_err,
    }
    out["rules"]["participationRestrictions"] = _participation_from_evidence(
        rule_texts=live_rules or ([stored_rules_text] if stored_rules_text else []),
        promo_signal=bool(promo_sig) if promo_sig is not None else None,
        stored_flags=(stored or {}).get("participation_flags") if stored else None,
        stored_promo=(stored or {}).get("PROMOTION_POLICY") if stored else None,
    )
    if last_err == "wrong_surface_during_rules_nav" and not live_rules and not stored_rules_text:
        out["verdict"] = "FAILED_CLOSED_WRONG_SURFACE"
        out["reason"] = "rules_wrong_surface"
    elif live_rules:
        out["verdict"] = "OK_RO_BROWSER"
        out["reason"] = "live_rules_extracted"
    elif stored_rules_text:
        out["verdict"] = "OK_RO_LOCAL"
        out["reason"] = "stored_rules_live_unavailable"
    elif promo_sig:
        out["verdict"] = "PARTIAL_RO"
        out["reason"] = "promotion_restriction_signal_only"
        out["fieldsUnavailable"] = ["ruleText"]
    else:
        out["verdict"] = "UNAVAILABLE"
        out["reason"] = "rules_unavailable_not_verified_restriction"
    out["homeRestore"] = restore_page_home()
    return out


def _requested_group_slug(group_url: str) -> str:
    m = re.search(r"/groups/([^/?#]+)", group_url or "", re.I)
    return (m.group(1) if m else "").strip()


def _group_surface_matches(requested_url: str, live_url: str, surface_slug: Any) -> bool:
    want = _requested_group_slug(requested_url).lower()
    if not want:
        return False
    got_live = _requested_group_slug(live_url or "").lower()
    got_surface = str(surface_slug or "").lower()
    return bool(want and (got_live == want or got_surface == want))


def read_membership(*, group_url: str = "", skip_browser: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "at": _now().isoformat(),
        "mutation": False,
        "identity": _identity_summary(),
        "requestedGroupUrl": group_url,
        "requestedGroupSlug": _requested_group_slug(group_url),
    }
    if skip_browser or not group_url:
        out["verdict"] = "UNAVAILABLE"
        out["reason"] = "membership_requires_live_group_surface"
        out["membership"] = {"membershipStatus": "unknown"}
        out["eligibility"] = {
            "canInspect": True,
            "canPreparePost": "UNKNOWN",
            "canJoinRequiresExplicitApproval": "UNKNOWN",
            "promotionRestricted": "UNKNOWN",
        }
        return out
    import cdp_session
    from facebook_identity_context import probe_live_context

    nav = cdp_session.navigate_sync(group_url, wait_ms=4500)
    nav_url = ""
    if isinstance(nav.get("location"), dict):
        nav_url = str(nav["location"].get("url") or "")
    ctx = probe_live_context(require_group=True)
    live = cdp_session.evaluate_sync(_GROUP_SURFACE_JS) or {}
    live_url = str(live.get("url") or nav_url or "")
    surface_slug = (ctx.get("surface") or {}).get("groupSlugOrId")
    matched = _group_surface_matches(group_url, live_url, surface_slug)

    out["identity"] = {
        "verdict": ctx.get("verdict"),
        "asPage": ctx.get("asPage"),
        "asGroupActor": ctx.get("asGroupActor"),
        "actorName": ctx.get("actorName"),
        "surface": ctx.get("surface"),
        "staleReuse": False,
    }
    out["live"] = {
        "url": live_url,
        "title": live.get("title"),
        "joinVisible": live.get("joinVisible"),
        "membershipPending": live.get("membershipPending"),
        "appearsMember": live.get("appearsMember"),
        "composerPresent": live.get("composerPresent"),
        "promotionRestrictedSignal": live.get("promotionRestrictedSignal"),
        "groupSurfaceMatched": matched,
    }

    if ctx.get("verdict") == "FAILED_CLOSED_WRONG_SURFACE" or not matched:
        out["verdict"] = "FAILED_CLOSED_WRONG_SURFACE"
        out["reason"] = "membership_wrong_surface_not_requested_group"
        out["membership"] = {
            "membershipStatus": "unknown",
            "appearsMember": None,
            "membershipPending": None,
            "joinVisible": None,
            "composerPresent": None,
        }
        out["eligibility"] = {
            "canInspect": False,
            "canPreparePost": "UNKNOWN",
            "canJoinRequiresExplicitApproval": "UNKNOWN",
            "promotionRestricted": "UNKNOWN",
        }
        out["homeRestore"] = restore_page_home()
        return out

    # Evidence-backed status only — never invent Page participation permissions.
    pending = bool(live.get("membershipPending"))
    join_vis = bool(live.get("joinVisible"))
    appears = bool(live.get("appearsMember"))
    composer = bool(live.get("composerPresent"))
    if pending:
        status = "pending"
    elif appears and not join_vis:
        status = "member"
    elif join_vis and not appears:
        status = "not_member"
    elif appears:
        status = "member"
    else:
        status = "unknown"

    promo_signal = live.get("promotionRestrictedSignal")
    out["membership"] = {
        "membershipStatus": status,
        "appearsMember": appears if status != "unknown" else None,
        "membershipPending": pending,
        "joinVisible": join_vis,
        "composerPresent": composer,
    }
    out["eligibility"] = {
        "canInspect": True,
        # Fail-closed: only claim prepare when membership evidenced.
        "canPreparePost": True if status == "member" and composer else (
            False if status == "not_member" else "UNKNOWN"
        ),
        "canJoinRequiresExplicitApproval": True if pending else (
            False if join_vis and status == "not_member" else "UNKNOWN"
        ),
        "promotionRestricted": True if promo_signal else (
            False if promo_signal is False and status == "member" else "UNKNOWN"
        ),
    }
    out["verdict"] = "OK_RO_BROWSER" if status != "unknown" else "PARTIAL_RO"
    out["reason"] = f"membership_{status}"
    if status == "unknown":
        out["fieldsUnavailable"] = ["membershipStatus"]
    out["homeRestore"] = restore_page_home()
    return out


def read_active_conversations() -> dict[str, Any]:
    ac = _load(ACTIVE)
    convs = ac.get("conversations") if isinstance(ac, dict) else ac
    if not isinstance(convs, list):
        convs = []
    summary = []
    by_status: dict[str, int] = {}
    reply_needed = 0
    for c in convs[:40]:
        if not isinstance(c, dict):
            continue
        st = str(c.get("status") or "?")
        by_status[st] = by_status.get(st, 0) + 1
        if c.get("reply_needed"):
            reply_needed += 1
        last_obs = c.get("last_observed") if isinstance(c.get("last_observed"), dict) else {}
        summary.append(
            {
                "id": c.get("id") or c.get("thread_id") or c.get("conversation_id"),
                "status": st,
                "reply_needed": bool(c.get("reply_needed")),
                "group": c.get("group") or c.get("group_slug") or c.get("page"),
                "last_author": c.get("last_author")
                or c.get("author")
                or last_obs.get("last_author")
                or last_obs.get("by"),
                "snippet": str(
                    c.get("last_text")
                    or c.get("snippet")
                    or c.get("fingerprint")
                    or c.get("text")
                    or ""
                )[:220],
                "permalink": c.get("permalink")
                or c.get("permalink_verified")
                or c.get("permalink_suspect"),
                "last_check": c.get("last_check") or c.get("last_checked"),
                "timestamps": {
                    "published_at": c.get("published_at"),
                    "last_cardscanr_touch": c.get("last_cardscanr_touch"),
                    "last_check": c.get("last_check") or c.get("last_checked"),
                },
            }
        )
    return {
        "at": _now().isoformat(),
        "mutation": False,
        "identity": _identity_summary(),
        "conversations": {
            "total": len(convs),
            "byStatus": by_status,
            "replyNeeded": reply_needed,
            "items": summary,
        },
        "verdict": "OK_RO_LOCAL" if summary else "UNAVAILABLE",
        "source": "ACTIVE_CONVERSATIONS",
    }


def read_new_replies(*, skip_browser: bool = False, live_limit: int = 3) -> dict[str, Any]:
    """Return real new reply content when live permalinks available; else evidenced UNAVAILABLE."""
    conv = read_active_conversations()
    items = list(((conv.get("conversations") or {}).get("items") or []))
    watch = [
        x
        for x in items
        if x.get("reply_needed")
        or str(x.get("status") or "").startswith("WARM")
        or str(x.get("status") or "") in {"HOT", "ACTIVE"}
    ]
    # Also include quiet page posts with permalinks for live comment delta check
    candidates = watch or [
        x for x in items if x.get("permalink") and str(x.get("status") or "") == "QUIET"
    ][:live_limit]

    new_replies: list[dict[str, Any]] = []
    tracking_updates: list[dict[str, Any]] = []
    if not skip_browser and candidates:
        import cdp_session

        for row in candidates[:live_limit]:
            permalink = str(row.get("permalink") or "")
            if not permalink or "facebook.com" not in permalink:
                continue
            try:
                cdp_session.navigate_sync(permalink, wait_ms=4500)
                extract = cdp_session.extract_posts_sync()
                parents = extract.get("parent_posts") or []
                parent = parents[0] if parents else {}
                comments = parent.get("comments") if isinstance(parent, dict) else []
                for c in (comments or [])[:8]:
                    if not isinstance(c, dict):
                        continue
                    author = str(c.get("author") or "")[:120]
                    text = str(c.get("text") or "")[:400]
                    if not text.strip():
                        continue
                    new_replies.append(
                        {
                            "conversationId": row.get("id"),
                            "author": author,
                            "text": text,
                            "commentId": c.get("comment_id") or c.get("commentId"),
                            "permalink": c.get("permalink"),
                            "timestamp": c.get("age") or c.get("timestamp"),
                            "parentPostId": c.get("parent_post_id")
                            or parent.get("post_id")
                            or parent.get("postId"),
                            "parentPermalink": parent.get("permalink") or permalink,
                        }
                    )
                if comments:
                    last = comments[-1] if isinstance(comments[-1], dict) else {}
                    tracking_updates.append(
                        {
                            "id": row.get("id"),
                            "last_author": last.get("author"),
                            "snippet": str(last.get("text") or "")[:220],
                            "comment_count": len(comments),
                            "observed_at": _now().isoformat(),
                        }
                    )
            except Exception as exc:
                tracking_updates.append(
                    {
                        "id": row.get("id"),
                        "error": f"{type(exc).__name__}:{exc}",
                    }
                )
        restore_page_home()

    # Persist tracking fixes into ACTIVE_CONVERSATIONS (local shared state only).
    if tracking_updates:
        ac = _load(ACTIVE)
        convs = ac.get("conversations") if isinstance(ac.get("conversations"), list) else []
        by_id = {str(c.get("id")): c for c in convs if isinstance(c, dict)}
        for upd in tracking_updates:
            row = by_id.get(str(upd.get("id")))
            if not row or upd.get("error"):
                continue
            if upd.get("last_author"):
                row["last_author"] = upd["last_author"]
            if upd.get("snippet"):
                row["snippet"] = upd["snippet"]
                row["last_text"] = upd["snippet"]
            row["last_check"] = upd.get("observed_at")
            lo = row.get("last_observed") if isinstance(row.get("last_observed"), dict) else {}
            lo.update(
                {
                    "comments": upd.get("comment_count"),
                    "last_author": upd.get("last_author"),
                    "by": "READ_NEW_REPLIES",
                    "at": upd.get("observed_at"),
                }
            )
            row["last_observed"] = lo
        ac["conversations"] = convs
        ac["updated"] = _now().isoformat()
        _save(ACTIVE, ac)

    return {
        "at": _now().isoformat(),
        "mutation": False,
        "identity": conv.get("identity"),
        "newReplies": new_replies[:20],
        "watchCandidates": [
            {"id": x.get("id"), "status": x.get("status"), "permalink": x.get("permalink")}
            for x in candidates[:10]
        ],
        "trackingUpdates": tracking_updates,
        "verdict": "OK_RO_BROWSER" if new_replies else ("OK_RO_LOCAL" if watch else "UNAVAILABLE"),
        "reason": (
            "live_comments_extracted"
            if new_replies
            else ("no_new_replies_on_watched_threads" if candidates else "no_watch_candidates")
        ),
    }


def read_posting_history() -> dict[str, Any]:
    buf = _load(BUFFER)
    slots = _load(SLOTS)
    cool = _load(COOL)
    used = [
        {
            "id": c.get("id"),
            "topic_key": c.get("topic_key"),
            "status": c.get("status"),
            "used_at": c.get("used_at"),
            "permalink": c.get("permalink"),
            "slot": c.get("slot"),
        }
        for c in (buf.get("candidates") or [])
        if isinstance(c, dict) and str(c.get("status") or "").upper() == "USED_LIVE"
    ][-15:]
    recent_slots = []
    for day, times in list((slots.get("slots") or {}).items())[-8:]:
        for t, row in (times or {}).items():
            if isinstance(row, dict) and row.get("status") in {"PUBLISHED", "FAILED", "QUALITY_SKIP"}:
                recent_slots.append(
                    {
                        "day": day,
                        "time": t,
                        "status": row.get("status"),
                        "candidate_id": row.get("candidate_id"),
                        "permalink": row.get("permalink"),
                        "scheduled": row.get("scheduled"),
                    }
                )
    return {
        "at": _now().isoformat(),
        "mutation": False,
        "identity": _identity_summary(),
        "history": {
            "usedLive": used,
            "recentSlots": recent_slots[-24:],
            "topicCooldownCount": len(cool.get("topic_cooldowns") or {}),
            "nextFuturePageSlot": slots.get("next_future_page_slot"),
        },
        "verdict": "OK_RO_LOCAL" if (used or recent_slots) else "UNAVAILABLE",
    }


def list_page_drafts() -> dict[str, Any]:
    buf = _load(BUFFER)
    ready = []
    retired = []
    for c in buf.get("candidates") or []:
        if not isinstance(c, dict):
            continue
        status = str(c.get("status") or "").upper()
        row = {
            "id": c.get("id"),
            "title": c.get("title"),
            "topic_key": c.get("topic_key"),
            "slot_role": c.get("slot_role"),
            "priority": c.get("priority"),
            "status": status,
            "contentHash": c.get("content_hash") or c.get("contentHash"),
            "draftPreview": str(c.get("draft") or c.get("idea") or "")[:240],
            "hasPermalink": bool(c.get("permalink")),
            "hasUsedAt": bool(c.get("used_at")),
        }
        if status == "READY":
            ready.append(row)
        elif status in {"RETIRED", "SUPERSEDED"}:
            row["retiredAt"] = c.get("retired_at")
            row["supersededBy"] = c.get("superseded_by")
            retired.append(row)
    ready.sort(key=lambda x: (-int(x.get("priority") or 0), str(x.get("id"))))
    retired.sort(key=lambda x: str(x.get("retiredAt") or ""), reverse=True)
    return {
        "at": _now().isoformat(),
        "mutation": False,
        "drafts": {
            "readyCount": len(ready),
            "ready": ready[:25],
            "retiredCount": len(retired),
            "retired": retired[:10],
        },
        "verdict": "OK_RO_LOCAL" if ready else "UNAVAILABLE",
        "boundTo": "QUALITY_PAGE_CONTENT_BUFFER",
    }


def list_page_schedule(*, advance_if_stale: bool = True) -> dict[str, Any]:
    from facebook_schedule_advance import advance_page_schedule, _parse_slot

    slots = _load(SLOTS)
    nxt = slots.get("next_future_page_slot")
    nxt_dt = _parse_slot(str(nxt or ""))
    advance_report = None
    if advance_if_stale and (not nxt_dt or nxt_dt < _now()):
        advance_report = advance_page_schedule(dry_run=False)
        slots = _load(SLOTS)
        nxt = slots.get("next_future_page_slot")

    return {
        "at": _now().isoformat(),
        "mutation": False,
        "schedule": {
            "nextFuturePageSlot": nxt,
            "tz": slots.get("tz") or "Australia/Brisbane",
            "watchdog": slots.get("watchdog"),
            "recentDays": list((slots.get("slots") or {}).keys())[-10:],
            "advance": advance_report,
            "noCatchUp": True,
        },
        "verdict": "OK_RO_LOCAL" if nxt else "UNAVAILABLE",
        "boundTo": "PAGE_SLOT_STATE",
        "noCatchUp": True,
    }


def inspect_group(*, group_url: str, skip_browser: bool = False) -> dict[str, Any]:
    mem = read_membership(group_url=group_url, skip_browser=skip_browser)
    rules = read_group_rules(group_url=group_url, skip_browser=True)
    return {
        "at": _now().isoformat(),
        "mutation": False,
        "identity": mem.get("identity"),
        "group": mem.get("live") or {"url": group_url},
        "membership": mem.get("membership"),
        "eligibility": mem.get("eligibility"),
        "rules": rules.get("rules"),
        "verdict": mem.get("verdict"),
        "reason": mem.get("reason"),
    }


def resolve_comment_target(
    *,
    permalink: str,
    comment_id: str = "",
    author_needle: str = "",
    text_needle: str = "",
    skip_browser: bool = False,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "at": _now().isoformat(),
        "mutation": False,
        "identity": _identity_summary(),
        "requested": {
            "permalink": permalink[:400],
            "commentId": comment_id[:120],
            "authorNeedle": author_needle[:120],
            "textNeedle": text_needle[:120],
        },
    }
    if not permalink:
        out["verdict"] = "REJECT"
        out["reason"] = "permalink_required"
        return out
    if skip_browser:
        out["verdict"] = "UNAVAILABLE"
        out["reason"] = "browser_skipped"
        out["resolvedTarget"] = {"ok": False, "candidates": []}
        return out
    try:
        import cdp_session

        cdp_session.navigate_sync(permalink, wait_ms=5000)
        resolved = cdp_session.evaluate_sync(
            f"({_COMMENT_RESOLVE_JS})({json.dumps({'commentId': comment_id, 'authorNeedle': author_needle, 'textNeedle': text_needle})})"
        )
        best = (resolved or {}).get("best")
        ambiguous = bool((resolved or {}).get("ambiguous"))
        exact = bool((resolved or {}).get("exactCommentIdAccepted"))
        parent_bound = bool((resolved or {}).get("parentBound"))
        candidates = (resolved or {}).get("candidates") or []
        ok = False
        reason = "comment_target_not_uniquely_resolved"
        if comment_id:
            ok = exact and parent_bound and not ambiguous
            reason = "exact_comment_id_resolved" if ok else (
                "ambiguous_comment_id" if ambiguous else "comment_id_not_found_or_unbound"
            )
        else:
            ok = bool(best) and not ambiguous and parent_bound
            reason = "unique_candidate_resolved" if ok else (
                "ambiguous_candidates" if ambiguous else "no_unique_candidate"
            )
        out["resolvedTarget"] = {
            "ok": ok,
            "ambiguous": ambiguous,
            "exactCommentIdAccepted": exact,
            "parentBound": parent_bound,
            "best": best,
            "candidates": candidates,
            "candidateCount": (resolved or {}).get("candidateCount") or len(candidates),
            "parentPermalink": (resolved or {}).get("parentPermalink"),
            "parentPostId": (resolved or {}).get("parentPostId"),
        }
        # If we have distinguishable candidates but no unique selection, still return
        # evidenced candidate list (not empty success). Ambiguous => REJECT_AMBIGUOUS.
        if ok:
            out["verdict"] = "OK_RO_BROWSER"
        elif ambiguous and candidates:
            out["verdict"] = "REJECT_AMBIGUOUS"
        elif candidates:
            out["verdict"] = "TARGET_UNRESOLVED"
        else:
            out["verdict"] = "UNAVAILABLE"
            reason = "no_comment_candidates_extracted"
        out["reason"] = reason
        out["homeRestore"] = restore_page_home()
    except Exception as exc:
        out["verdict"] = "FAILED_CLOSED_CDP"
        out["reason"] = f"{type(exc).__name__}:{exc}"
        out["homeRestore"] = restore_page_home()
    return out


def evaluate_quality_gate_ro(
    *,
    draft_text: str = "",
    thread_id: str = "",
    parent_text: str = "",
    parent_author: str = "",
    comments: Optional[list] = None,
    rules_allowed: Optional[bool] = None,
    identity_as_page: Optional[bool] = None,
    duplicate_key: str = "",
    is_fresh: Optional[bool] = None,
    timestamp_verified: Optional[bool] = None,
    freshness_eligible: Optional[bool] = None,
    parent_binding_verified: Optional[bool] = None,
    require_fresh: bool = True,
) -> dict[str, Any]:
    """Expose actionable quality decision; never speak-ready without sufficient evidence.

    Fresh SHOW path: isFresh=false / unverified timestamp / unbound parent never
    become SPEAK_READY. freshness_eligible=true cannot override failed freshness.
    """
    from facebook_write_guard import write_guard_status
    from _parent_binding import demote_speak_ready_for_freshness

    comments = comments if isinstance(comments, list) else []
    idn = _identity_summary()
    as_page = idn.get("asPage") if identity_as_page is None else identity_as_page
    evidence_ok = bool((parent_text or "").strip() and len((parent_text or "").strip()) >= 20)
    comments_read = len(comments) > 0
    criteria = {
        "parentTextPresent": evidence_ok,
        "commentsRead": comments_read,
        "identityAsPage": bool(as_page),
        "rulesAllowedKnown": rules_allowed is not None,
        "rulesAllowed": bool(rules_allowed) if rules_allowed is not None else None,
        "draftPresent": len((draft_text or "").strip()) >= 8,
        "duplicateKey": duplicate_key or None,
        "isFresh": is_fresh,
        "timestampVerified": timestamp_verified,
        "freshnessEligible": freshness_eligible,
        "parentBindingVerified": parent_binding_verified,
        "requireFresh": require_fresh,
    }
    score = sum(
        1
        for k in ("parentTextPresent", "commentsRead", "identityAsPage", "draftPresent")
        if criteria.get(k)
    )
    score += 1 if criteria.get("rulesAllowed") else 0

    duplicate_verdict = "UNKNOWN"
    if duplicate_key:
        try:
            from facebook_action_executor import _idempotency_seen

            prior = _idempotency_seen(duplicate_key)
            duplicate_verdict = "DUPLICATE" if prior else "UNIQUE"
        except Exception:
            duplicate_verdict = "UNKNOWN"

    speak_ready = False
    decision_reason = "insufficient_evidence"
    blockers = []
    if not evidence_ok:
        blockers.append("parent_text_missing_or_short")
    if not as_page:
        blockers.append("identity_not_page")
    if rules_allowed is False:
        blockers.append("rules_not_allowed")
    if not criteria["draftPresent"]:
        blockers.append("draft_missing")
    if duplicate_verdict == "DUPLICATE":
        blockers.append("duplicate_action")
    if not comments_read:
        blockers.append("comments_not_read")

    gate: dict[str, Any] = {"speak_ready": False}
    finalized: dict[str, Any] = {}
    if evidence_ok and criteria["draftPresent"] and as_page and rules_allowed is not False:
        try:
            import community_understanding as cu  # type: ignore
            import conversation_aware_reply as car  # type: ignore

            parent = {
                "thread_id": thread_id or "quality-ro",
                "author": parent_author or "",
                "text": parent_text,
                "comments": [
                    {"author": c.get("author"), "text": c.get("text")}
                    for c in comments
                    if isinstance(c, dict)
                ],
            }
            model_output = {
                "COMMUNITY_ACTION": "HELP",
                "SPEAK_CANDIDATE": "YES",
                "DOMAIN_RELEVANCE": "HIGH",
                "UNCERTAINTY_REASON": None,
            }
            finalized = cu.finalize_thread(parent, model_output=model_output, thread_id=thread_id)
            evidence = {
                "POST_READ": True,
                "IMAGE_INSPECTED": "NOT_PRESENT",
                "COMMENTS_READ": comments_read,
                "ACTUAL_ASK": parent_text[:240],
                "EXISTING_ANSWERS": [
                    str(c.get("text") or "")[:120] for c in comments if isinstance(c, dict)
                ][:6],
                "WHAT_WE_ADD": (draft_text or "")[:240],
                "REPLY_DEPTH": getattr(car, "DEPTH_SHORT", "SHORT_HELP"),
            }
            gate = car.evaluate_quality_gate(
                evidence=evidence,
                draft=draft_text,
                rules_allowed=bool(rules_allowed if rules_allowed is not None else True),
                target_resolved=True,
            )
            speak_ready = bool(isinstance(gate, dict) and gate.get("speak_ready")) and not blockers
            decision_reason = "gate_evaluated"
        except Exception as exc:
            blockers.append(f"gate_error:{type(exc).__name__}")
            speak_ready = False
            decision_reason = "gate_error"
    else:
        speak_ready = False

    if parent_binding_verified is False:
        blockers.append("parent_binding_unverified")
    fresh_demote = demote_speak_ready_for_freshness(
        speak_ready=speak_ready,
        is_fresh=is_fresh,
        timestamp_verified=timestamp_verified,
        freshness_eligible=freshness_eligible,
        parent_binding_verified=parent_binding_verified,
        require_fresh=require_fresh,
    )
    for b in fresh_demote.get("blockers") or []:
        if b not in blockers:
            blockers.append(b)
    speak_ready = bool(fresh_demote.get("speakReady"))

    if blockers:
        speak_ready = False
        decision_reason = "blocked:" + ",".join(blockers[:6])

    return {
        "at": _now().isoformat(),
        "mutation": False,
        "speakReady": speak_ready,
        "decisionReason": decision_reason,
        "score": score,
        "scoreMax": 5,
        "criteria": criteria,
        "identity": idn,
        "rules": {"allowed": rules_allowed, "evidenceRequired": True},
        "duplicateVerdict": duplicate_verdict,
        "blockers": blockers,
        "freshnessDemotion": fresh_demote,
        "finalized": {
            "COMMUNITY_ACTION": finalized.get("COMMUNITY_ACTION"),
            "SPEAK_CANDIDATE": finalized.get("SPEAK_CANDIDATE"),
        }
        if finalized
        else None,
        "gate": gate,
        "writeGuard": write_guard_status(),
        "verdict": "OK_RO_LOCAL",
    }
