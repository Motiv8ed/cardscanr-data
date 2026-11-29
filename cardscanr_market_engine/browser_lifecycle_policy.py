"""Cold-start vs inter-card browser lifecycle policy (no eBay contact).

COLD_START: before Card 1 — unexpected live eBay top-level pages fail closed.
INTER_CARD: after a healthy terminal card — the expected prior pricing page may remain.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
import re
from urllib.parse import parse_qs, unquote, urlparse

from .marketplace_gate_url import is_ebay_marketplace_gate_url, is_marketplace_gate_page

RUNTIME_COLD_START = "COLD_START"
RUNTIME_INTER_CARD = "INTER_CARD"

HEALTHY_PRIOR_VERDICTS = frozenset(
    {
        "PASS_PRICE_UPDATED",
        "PASS_PRICE_UNCHANGED",
        "SAFE_NO_NEW_EXACT_EVIDENCE",
    }
)

# Documented production strategy: accept expected prior Sold page at readiness;
# production search may still call go_ebay_home as search-surface prep (existing).
INTER_CARD_STRATEGY = "REUSE_SAME_TAB"

REASON_EXPECTED_PRIOR = "INTER_CARD_EXPECTED_PRIOR_TARGET"
REASON_UNKNOWN_EBAY = "INTER_CARD_UNKNOWN_EBAY_TARGET"
REASON_MULTIPLE_TOP = "INTER_CARD_MULTIPLE_TOP_LEVEL_EBAY_TARGETS"
REASON_NOT_CORRELATED = "INTER_CARD_PRIOR_TARGET_NOT_CORRELATED"
REASON_CONTINUATION_TAB = "INTER_CARD_CONTINUATION_TAB"
REASON_PRIOR_NOT_TERMINAL = "INTER_CARD_PRIOR_CARD_NOT_TERMINAL"
REASON_CHALLENGE = "INTER_CARD_CHALLENGE_TARGET"
REASON_COLD_UNEXPECTED = "COLD_START_UNEXPECTED_EBAY_TARGET"
REASON_AUXILIARY_OK = "AUXILIARY_TARGET_NON_BLOCKING"


@dataclass
class PriorCardContext:
    job_id: str | None = None
    attempt_id: str | None = None
    price_key_id: str | None = None
    fingerprint: str | None = None
    target_id: str | None = None
    final_url: str | None = None
    query: str | None = None
    x11_sold_state_verified: bool = False
    capture_correlated: bool = False
    card_verdict: str | None = None
    market: str | None = None
    currency: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "jobId": self.job_id,
            "attemptId": self.attempt_id,
            "priceKeyId": self.price_key_id,
            "fingerprint": self.fingerprint,
            "targetId": self.target_id,
            "finalUrl": self.final_url,
            "query": self.query,
            "x11SoldStateVerified": self.x11_sold_state_verified,
            "captureCorrelated": self.capture_correlated,
            "cardVerdict": self.card_verdict,
            "market": self.market,
            "currency": self.currency,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> PriorCardContext | None:
        if not isinstance(data, dict) or not data:
            return None
        return cls(
            job_id=_s(data.get("jobId") or data.get("job_id")),
            attempt_id=_s(data.get("attemptId") or data.get("attempt_id")),
            price_key_id=_s(data.get("priceKeyId") or data.get("price_key_id")),
            fingerprint=_s(data.get("fingerprint")),
            target_id=_s(data.get("targetId") or data.get("target_id")),
            final_url=_s(data.get("finalUrl") or data.get("final_url") or data.get("url")),
            query=_s(data.get("query")),
            x11_sold_state_verified=bool(data.get("x11SoldStateVerified") or data.get("x11_sold_state_verified")),
            capture_correlated=bool(data.get("captureCorrelated") or data.get("capture_correlated")),
            card_verdict=_s(data.get("cardVerdict") or data.get("card_verdict")),
            market=_s(data.get("market")),
            currency=_s(data.get("currency")),
        )


@dataclass
class ClassifiedTarget:
    target_id: str | None
    type: str
    url: str
    title: str
    top_level: bool
    origin_class: str
    belongs_to_expected_previous_card: bool
    blocking: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "targetId": self.target_id,
            "type": self.type,
            "url": self.url,
            "title": self.title,
            "topLevel": self.top_level,
            "originClass": self.origin_class,
            "belongsToExpectedPreviousCard": self.belongs_to_expected_previous_card,
            "blocking": self.blocking,
            "reason": self.reason,
        }


@dataclass
class TargetPolicyResult:
    ok: bool
    mode: str
    reason_codes: list[str] = field(default_factory=list)
    classified: list[ClassifiedTarget] = field(default_factory=list)
    expected_prior_accepted: bool = False
    top_level_ebay_count: int = 0
    strategy: str = INTER_CARD_STRATEGY

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "mode": self.mode,
            "reasonCodes": list(self.reason_codes),
            "classified": [c.to_dict() for c in self.classified],
            "expectedPriorAccepted": self.expected_prior_accepted,
            "topLevelEbayCount": self.top_level_ebay_count,
            "strategy": self.strategy,
        }


def _s(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def hostname_of(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return ""
    return host


def normalize_marketplace_hostname(host: str | None) -> str:
    """Treat www.ebay.com.au and ebay.com.au as the same marketplace identity."""
    h = (host or "").lower().strip()
    if h.startswith("www."):
        h = h[4:]
    return h


def is_ebay_marketplace_host(host: str) -> bool:
    h = normalize_marketplace_hostname(host)
    roots = (
        "ebay.com",
        "ebay.com.au",
        "ebay.co.uk",
        "ebay.ca",
        "ebay.de",
        "ebay.fr",
        "ebay.it",
        "ebay.es",
    )
    return any(h == root or h.endswith("." + root) for root in roots)


def is_challenge_url(url: str, title: str = "") -> bool:
    """Gate pages (host/path) and exact whole-document titles; not card-name substrings."""
    return is_marketplace_gate_page(url, title=title)


def origin_class_for(url: str, *, cdp_type: str) -> str:
    host = hostname_of(url)
    low = (url or "").lower()
    if not url or low.startswith("about:blank") or low.startswith("chrome://") or low.startswith("devtools://"):
        return "blank_or_browser"
    if cdp_type in {"iframe", "worker", "service_worker", "shared_worker", "browser", "other"}:
        if "doubleclick." in host or "googlesyndication." in host or "googleadservices." in host:
            return "advertising"
    if "doubleclick." in host or host.endswith(".fls.doubleclick.net") or "googlesyndication." in host:
        return "advertising"
    if is_challenge_url(url):
        return "ebay_challenge" if is_ebay_marketplace_host(host) or "ebay." in unquote(url).lower() else "challenge"
    if is_ebay_marketplace_host(host):
        return "ebay_marketplace"
    # Query-string mention of ebay.com must NOT make ads into marketplace pages.
    return "auxiliary"


def is_top_level_browser_page(cdp_type: str, url: str, origin_class: str) -> bool:
    t = (cdp_type or "page").lower()
    if t != "page":
        return False
    if origin_class in {"advertising", "blank_or_browser", "auxiliary"}:
        return False
    return True


def prior_context_is_healthy_terminal(prior: PriorCardContext | None) -> bool:
    if prior is None:
        return False
    if str(prior.card_verdict or "") not in HEALTHY_PRIOR_VERDICTS:
        return False
    if not prior.x11_sold_state_verified:
        return False
    if not prior.capture_correlated and not prior.target_id and not prior.final_url:
        return False
    return True


def prior_target_id_present(raw_targets: list[dict[str, Any]], prior: PriorCardContext | None) -> bool:
    if prior is None or not prior.target_id:
        return False
    expected = prior.target_id.upper()
    for item in raw_targets or []:
        if not isinstance(item, dict):
            continue
        tid = _s(item.get("id") or item.get("targetId"))
        if tid and tid.upper() == expected:
            return True
    return False


def normalize_ebay_search_query(query: str | None) -> str:
    """Normalize eBay _nkw / job query strings (case, whitespace, +, %20, hyphen only)."""
    text = unquote(str(query or "")).replace("+", " ").replace("%20", " ")
    text = text.replace("-", " ")
    return re.sub(r"\s+", " ", text).strip().lower()


def _ebay_au_sch_url_base_ok(url: str) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    parsed = urlparse(raw)
    if (parsed.scheme or "").lower() != "https":
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host != "ebay.com.au":
        return False
    return "/sch/" in (parsed.path or "")


def ebay_au_sch_sold_query_contract_ok(url: str) -> bool:
    """Sold-listings continuation requires exactly one LH_Sold=1 on AU /sch/ (no LH_Complete deep-link)."""
    if not _ebay_au_sch_url_base_ok(url):
        return False
    parsed = urlparse(str(url or "").strip())
    query = parse_qs(parsed.query, keep_blank_values=True)
    lh_keys = [k for k in query if k.lower() == "lh_sold"]
    if len(lh_keys) != 1:
        return False
    lh_sold_vals = [str(v) for v in query[lh_keys[0]]]
    if len(lh_sold_vals) != 1 or lh_sold_vals[0] != "1":
        return False
    nkw_vals = query.get("_nkw") or []
    if len(nkw_vals) != 1:
        return False
    return bool(normalize_ebay_search_query(nkw_vals[0]))


def ebay_au_sch_nkw(url: str) -> str | None:
    if not ebay_au_sch_sold_query_contract_ok(url):
        return None
    values = parse_qs(urlparse(str(url or "").strip()).query, keep_blank_values=False).get("_nkw") or []
    return normalize_ebay_search_query(values[0])


def ordinary_search_matches_job_query(query: str | None, url: str, market: str) -> bool:
    """Confirm the *pre-sold* results page only; never authorize price evidence."""
    hosts = {"AU": "ebay.com.au", "US": "ebay.com", "GB": "ebay.co.uk", "CA": "ebay.ca"}
    expected_host = hosts.get(market)
    if not expected_host:
        return False
    try:
        parsed = urlparse(str(url or "").strip())
        host = (parsed.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if (parsed.scheme != "https" or host != expected_host or parsed.username
                or parsed.password or parsed.port not in (None, 443)
                or parsed.path != "/sch/i.html"):
            return False
        values = parse_qs(parsed.query, keep_blank_values=True)
        nkw = values.get("_nkw", [])
        if len(nkw) != 1 or any(k.lower() == "_nkw" and k != "_nkw" for k in values):
            return False
        expected = normalize_ebay_search_query(query)
        return bool(expected and normalize_ebay_search_query(nkw[0]) == expected)
    except (ValueError, TypeError):
        return False


def url_matches_job_query(query: str | None, url: str) -> bool:
    """True when ebay.com.au sold /sch/ _nkw equals the normalized current query."""
    nkw = ebay_au_sch_nkw(url)
    if not nkw:
        return False
    job_nkw = normalize_ebay_search_query(query)
    if not job_nkw:
        return False
    return nkw == job_nkw


def correlates_to_prior(target: dict[str, Any], prior: PriorCardContext) -> bool:
    tid = _s(target.get("id") or target.get("targetId"))
    url = str(target.get("url") or "")
    if prior.target_id and tid and tid.upper() == prior.target_id.upper():
        return True
    if prior.final_url and url:
        pu = urlparse(prior.final_url)
        tu = urlparse(url)
        if normalize_marketplace_hostname(pu.hostname) != normalize_marketplace_hostname(tu.hostname):
            return False
        prior_nkw = ebay_au_sch_nkw(prior.final_url)
        live_nkw = ebay_au_sch_nkw(url)
        if prior_nkw and live_nkw and prior_nkw == live_nkw:
            return True
    return False


def classify_cdp_targets(
    raw_targets: list[dict[str, Any]],
    *,
    mode: str,
    prior: PriorCardContext | None = None,
) -> list[ClassifiedTarget]:
    mode = (mode or RUNTIME_COLD_START).upper()
    prior_ok = prior_context_is_healthy_terminal(prior)
    out: list[ClassifiedTarget] = []
    for item in raw_targets or []:
        if not isinstance(item, dict):
            continue
        cdp_type = str(item.get("type") or "page").lower()
        url = str(item.get("url") or "")
        title = str(item.get("title") or "")
        tid = _s(item.get("id") or item.get("targetId"))
        origin = origin_class_for(url, cdp_type=cdp_type)
        top = is_top_level_browser_page(cdp_type, url, origin)
        belongs = bool(prior and prior_ok and top and origin == "ebay_marketplace" and correlates_to_prior(item, prior))
        blocking = False
        reason = REASON_AUXILIARY_OK
        if origin == "ebay_challenge" or (top and is_challenge_url(url, title)):
            blocking = True
            reason = REASON_CHALLENGE if mode == RUNTIME_INTER_CARD else REASON_COLD_UNEXPECTED
        elif top and origin == "ebay_marketplace":
            if mode == RUNTIME_COLD_START:
                blocking = True
                reason = REASON_COLD_UNEXPECTED
            elif belongs:
                blocking = False
                reason = REASON_EXPECTED_PRIOR
            else:
                blocking = True
                reason = REASON_UNKNOWN_EBAY if prior_ok else REASON_NOT_CORRELATED
        elif origin == "advertising" or not top:
            blocking = False
            reason = REASON_AUXILIARY_OK
        out.append(
            ClassifiedTarget(
                target_id=tid,
                type=cdp_type,
                url=url,
                title=title,
                top_level=top,
                origin_class=origin,
                belongs_to_expected_previous_card=belongs,
                blocking=blocking,
                reason=reason,
            )
        )
    return out


def evaluate_runtime_targets(
    raw_targets: list[dict[str, Any]],
    *,
    mode: str,
    prior: PriorCardContext | None = None,
    current_query: str | None = None,
    prior_handoff_stale: bool = False,
) -> TargetPolicyResult:
    mode = (mode or RUNTIME_COLD_START).upper()
    if mode not in {RUNTIME_COLD_START, RUNTIME_INTER_CARD}:
        mode = RUNTIME_COLD_START
    classified = classify_cdp_targets(raw_targets, mode=mode, prior=prior)
    prior_ok = prior_context_is_healthy_terminal(prior)
    reasons: list[str] = []
    top_ebay = [c for c in classified if c.top_level and c.origin_class == "ebay_marketplace"]
    challenges = [c for c in classified if c.reason == REASON_CHALLENGE or c.origin_class == "ebay_challenge"]
    expected = [c for c in classified if c.belongs_to_expected_previous_card]

    if challenges:
        reasons.append(REASON_CHALLENGE)
    if mode == RUNTIME_COLD_START:
        if top_ebay:
            reasons.append(REASON_COLD_UNEXPECTED)
    else:
        if not prior_context_is_healthy_terminal(prior):
            if top_ebay:
                reasons.append(REASON_PRIOR_NOT_TERMINAL)
        elif len(top_ebay) > 1:
            # One expected + extras unknown.
            unknown = [c for c in top_ebay if not c.belongs_to_expected_previous_card]
            if unknown:
                reasons.append(REASON_MULTIPLE_TOP)
            if not expected:
                reasons.append(REASON_NOT_CORRELATED)
        elif len(top_ebay) == 1:
            lone = top_ebay[0]
            if expected:
                pass
            elif url_matches_job_query(current_query, lone.url):
                # Tab already shows this job's sold search (retry after partial nav, etc.).
                for row in classified:
                    if row.top_level and row.origin_class == "ebay_marketplace":
                        row.blocking = False
                        row.reason = REASON_CONTINUATION_TAB
            elif (
                prior_handoff_stale
                and not prior_target_id_present(raw_targets, prior)
                and correlates_to_prior(
                    {"id": lone.target_id, "url": lone.url},
                    prior,
                )
            ):
                for row in classified:
                    if row.top_level and row.origin_class == "ebay_marketplace":
                        row.blocking = False
                        row.belongs_to_expected_previous_card = True
                        row.reason = REASON_CONTINUATION_TAB
            else:
                if prior_handoff_stale and top_ebay:
                    reasons.append(REASON_COLD_UNEXPECTED)
                else:
                    reasons.append(REASON_UNKNOWN_EBAY)
                    reasons.append(REASON_NOT_CORRELATED)
        # zero top-level ebay is also OK for INTER_CARD (already reset)

    # Mark blocking flags consistently for multiples.
    if REASON_MULTIPLE_TOP in reasons:
        for c in classified:
            if c.top_level and c.origin_class == "ebay_marketplace" and not c.belongs_to_expected_previous_card:
                c.blocking = True
                c.reason = REASON_UNKNOWN_EBAY

    ok = not reasons
    return TargetPolicyResult(
        ok=ok,
        mode=mode,
        reason_codes=sorted(set(reasons)),
        classified=classified,
        expected_prior_accepted=bool(expected) and ok and mode == RUNTIME_INTER_CARD,
        top_level_ebay_count=len(top_ebay),
        strategy=INTER_CARD_STRATEGY,
    )


def extra_inter_card_ebay_target_ids(policy: TargetPolicyResult) -> list[str]:
    """Unknown extra marketplace tabs that can be closed while keeping the prior Sold tab."""
    if policy is None or str(policy.mode or "").upper() != RUNTIME_INTER_CARD:
        return []
    expected_present = any(
        c.belongs_to_expected_previous_card and c.top_level for c in policy.classified
    )
    if not expected_present:
        return []
    ids: list[str] = []
    for classified in policy.classified:
        if (
            classified.top_level
            and classified.origin_class == "ebay_marketplace"
            and not classified.belongs_to_expected_previous_card
            and classified.target_id
        ):
            ids.append(classified.target_id)
    return ids


OWNED_OUTCOME_TO_CARD_VERDICT = {
    "UPDATED_FROM_EBAY": "PASS_PRICE_UPDATED",
    "UNCHANGED_FROM_EBAY": "PASS_PRICE_UNCHANGED",
    "CHECKED_NO_NEW_EXACT_EVIDENCE": "SAFE_NO_NEW_EXACT_EVIDENCE",
    # Sold verified + capture but never had a price to retain — browser terminal is still healthy.
    "NO_PRICE_EVER_FOUND": "SAFE_NO_NEW_EXACT_EVIDENCE",
}


def prior_from_healthy_job_result(result: dict[str, Any] | None) -> PriorCardContext | None:
    """Build a healthy-terminal prior from a production worker/job result payload."""
    if not isinstance(result, dict) or not result:
        return None
    outcome = str(result.get("ownedDailyOutcome") or result.get("outcomeClass") or "").strip()
    verdict = OWNED_OUTCOME_TO_CARD_VERDICT.get(outcome)
    if not verdict:
        return None
    capture = result.get("currentJobCapture") if isinstance(result.get("currentJobCapture"), dict) else {}
    desktop = result.get("desktopNav") if isinstance(result.get("desktopNav"), dict) else {}
    if not desktop:
        diagnostics = result.get("providerDiagnostics")
        nested = diagnostics.get("diagnostics") if isinstance(diagnostics, dict) else None
        if isinstance(nested, dict) and isinstance(nested.get("desktopNav"), dict):
            desktop = nested.get("desktopNav")  # type: ignore[assignment]
        elif isinstance(diagnostics, dict) and isinstance(diagnostics.get("desktopNav"), dict):
            desktop = diagnostics.get("desktopNav")  # type: ignore[assignment]
    identity = result.get("identity") if isinstance(result.get("identity"), dict) else {}
    prior = PriorCardContext(
        job_id=_s(result.get("jobId") or capture.get("jobId")),
        attempt_id=_s(result.get("attemptId") or capture.get("attemptId")),
        price_key_id=_s(result.get("priceKeyId") or capture.get("priceKeyId")),
        fingerprint=_s(result.get("fingerprint") or capture.get("fingerprint") or identity.get("fingerprint")),
        target_id=_s(capture.get("targetId") or desktop.get("targetId")),
        final_url=_s(desktop.get("url") or result.get("finalUrl") or result.get("url")),
        query=_s(
            desktop.get("queryExpected")
            or desktop.get("query")
            or identity.get("query")
            or result.get("query")
        ),
        x11_sold_state_verified=bool(
            result.get("x11SoldStateVerified")
            or desktop.get("SOLD_STATE_VERIFIED")
            or desktop.get("x11SoldStateVerified")
        ),
        capture_correlated=bool(capture.get("targetId") or desktop.get("url") or capture.get("correlated")),
        card_verdict=verdict,
        market=_s(
            result.get("marketCountry")
            or result.get("market")
            or identity.get("market")
        ),
        currency=_s(result.get("currency") or identity.get("currency")),
    )
    if not prior.final_url and isinstance(result.get("providerDiagnostics"), dict):
        nested = result["providerDiagnostics"].get("diagnostics")
        if isinstance(nested, dict) and isinstance(nested.get("desktopNav"), dict):
            prior.final_url = _s(nested["desktopNav"].get("url")) or prior.final_url
            prior.query = prior.query or _s(nested["desktopNav"].get("queryExpected"))
    if not prior.market:
        prior.market = prior_market_of(prior)
    if not prior.currency and prior.fingerprint:
        parts = str(prior.fingerprint).split("|")
        if len(parts) >= 2:
            prior.currency = parts[-1].upper() or None
    if not prior_context_is_healthy_terminal(prior):
        return None
    return prior


def prior_from_card_report(report: dict[str, Any] | None) -> PriorCardContext | None:
    """Build PriorCardContext from a reliability card JSON report."""
    if not isinstance(report, dict):
        return None
    capture = report.get("capture") if isinstance(report.get("capture"), dict) else {}
    nav = report.get("navigation") if isinstance(report.get("navigation"), dict) else {}
    job = report.get("job") if isinstance(report.get("job"), dict) else {}
    identity = report.get("identity") if isinstance(report.get("identity"), dict) else {}
    desktop = nav.get("desktopNav") if isinstance(nav.get("desktopNav"), dict) else {}
    return PriorCardContext(
        job_id=_s(job.get("jobId") or capture.get("jobId")),
        attempt_id=_s(report.get("attemptId") or capture.get("attemptId") or job.get("attemptId")),
        price_key_id=_s(
            (report.get("selection") or {}).get("priceKeyId")
            if isinstance(report.get("selection"), dict)
            else None
        )
        or _s(capture.get("priceKeyId") or identity.get("priceKeyId")),
        fingerprint=_s(capture.get("fingerprint") or identity.get("fingerprint")),
        target_id=_s(capture.get("targetId")),
        final_url=_s(nav.get("finalUrl") or desktop.get("url")),
        query=_s(identity.get("query")),
        x11_sold_state_verified=bool(
            nav.get("x11SoldStateVerified")
            or desktop.get("SOLD_STATE_VERIFIED")
            or job.get("x11SoldStateVerified")
        ),
        capture_correlated=bool(capture.get("correlated")),
        card_verdict=_s(report.get("cardVerdict")),
        market=_s(identity.get("market") or job.get("market") or job.get("marketCountry")),
        currency=_s(identity.get("currency") or job.get("currency")),
    )


def prior_market_of(prior: PriorCardContext | None) -> str | None:
    if prior is None:
        return None
    market = _s(prior.market)
    if market:
        return market.upper()
    host = hostname_of(prior.final_url or "")
    if host.startswith("www."):
        host = host[4:]
    host_to_market = {
        "ebay.com.au": "AU",
        "ebay.com": "US",
        "ebay.co.uk": "GB",
        "ebay.ca": "CA",
    }
    return host_to_market.get(host)


def required_runtime_mode(
    *,
    next_market: str,
    prior: PriorCardContext | None,
) -> str:
    """INTER_CARD only when the prior healthy terminal card is the same market."""
    nxt = str(next_market or "").strip().upper()
    prev = prior_market_of(prior)
    if not nxt:
        return RUNTIME_COLD_START
    if prev is None:
        return RUNTIME_COLD_START
    if prev != nxt:
        return RUNTIME_COLD_START
    if not prior_context_is_healthy_terminal(prior):
        return RUNTIME_COLD_START
    return RUNTIME_INTER_CARD


__all__ = [
    "HEALTHY_PRIOR_VERDICTS",
    "INTER_CARD_STRATEGY",
    "PriorCardContext",
    "RUNTIME_COLD_START",
    "RUNTIME_INTER_CARD",
    "TargetPolicyResult",
    "classify_cdp_targets",
    "correlates_to_prior",
    "prior_target_id_present",
    "normalize_ebay_search_query",
    "ebay_au_sch_nkw",
    "url_matches_job_query",
    "evaluate_runtime_targets",
    "extra_inter_card_ebay_target_ids",
    "hostname_of",
    "required_runtime_mode",
    "prior_market_of",
    "origin_class_for",
    "prior_context_is_healthy_terminal",
    "prior_from_card_report",
    "prior_from_healthy_job_result",
    "OWNED_OUTCOME_TO_CARD_VERDICT",
]
