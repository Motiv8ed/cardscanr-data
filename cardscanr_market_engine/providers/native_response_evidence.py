"""Privacy-bounded observations of an already loaded native pricing document.

Navigation Timing is not proof of permitted marketplace access. Missing,
cached, redirected, cross-origin or service-worker responses remain ambiguous.
This module has no I/O, browser control, retry or gate mutation.
"""
from urllib.parse import urlsplit

SCHEMA = "native_au_response_observation_v1"
REFUSALS = frozenset({"EBAY_AUTH_REQUIRED", "CHALLENGE_REQUIRED", "TEMPORARY_EBAY_SERVER_FAILURE"})
CHECKS = ("sameDocument", "networkTransfer", "noRedirect", "noServiceWorker", "topLevel")


def _canonical_au(url):
    try:
        u = urlsplit(url)
        return u.scheme == "https" and u.netloc == "www.ebay.com.au"
    except (ValueError, TypeError, AttributeError):
        return False


def _status(value):
    return value if type(value) is int and 100 <= value <= 599 else None


def _classification(code, status, qualified):
    if code in {"CHALLENGE_REQUIRED", "EBAY_AUTH_REQUIRED"}:
        return "ACCESS_REVIEW_REQUIRED"
    if status in {401, 403, 429} and qualified:
        return "ACCESS_OR_RATE_LIMIT_RESPONSE"
    if qualified and status in {500, 502, 503, 504}:
        return "SERVER_ERROR_RESPONSE_OBSERVED"
    return "AMBIGUOUS_ERROR_REVIEW_REQUIRED"


def observe_response(state, code):
    state = state if isinstance(state, dict) else {}
    observation = state.get("responseObservation")
    observation = observation if isinstance(observation, dict) else {}
    facts = {key: observation.get(key) is True for key in CHECKS}
    status = _status(observation.get("status"))
    au = _canonical_au(state.get("url", ""))
    qualified = bool(au and status is not None and all(facts.values()))
    code = code if code in REFUSALS else "UNKNOWN"
    return {"schema": SCHEMA, "refusalCode": code, "canonicalAU": au,
            "responseStatus": status, **facts, "qualifiedObservation": qualified,
            "classification": _classification(code, status, qualified),
            "automaticResumeAllowed": False}


def safe_response_observation(raw):
    """Rebuild the exact compact observation; reject malformed or conflicting input."""
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        return None
    code = raw.get("refusalCode")
    if not isinstance(code, str) or code not in REFUSALS:
        return None
    if any(type(raw.get(k)) is not bool for k in (*CHECKS, "canonicalAU", "qualifiedObservation", "automaticResumeAllowed")):
        return None
    status = _status(raw.get("responseStatus"))
    if status is None and raw.get("responseStatus") is not None:
        return None
    facts = {k: raw[k] for k in CHECKS}
    qualified = bool(raw["canonicalAU"] and status is not None and all(facts.values()))
    rebuilt = {"schema": SCHEMA, "refusalCode": code, "canonicalAU": raw["canonicalAU"],
               "responseStatus": status, **facts, "qualifiedObservation": qualified,
               "classification": _classification(code, status, qualified),
               "automaticResumeAllowed": False}
    return rebuilt if raw == rebuilt else None
