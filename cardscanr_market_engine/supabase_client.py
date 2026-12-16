from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import re
from typing import Any

import requests

from .models import MarketPriceKey, MarketPriceRefreshJob
from .job_lease import (
    DEFAULT_STALE_LOCK_MINUTES,
    may_recover_running_lease,
    recovery_action_for_running_job,
)

UUID_PATTERN = re.compile(r"^[0-9a-fA-F-]{1,64}$")
MAX_ERROR_BODY_CHARS = 4000
# Hosted PostgREST caps a response at 1000 rows (db-max-rows) and rejects GET
# URLs somewhere between ~24 KB and ~28 KB with HTTP 400. Stay under 8 KB and
# at most 150 ids per `in.(...)` filter (150 UUIDs encode to ~6.2 KB).
POSTGREST_MAX_ROWS = 1000
MAX_GET_URL_LENGTH = 8000
MAX_IN_FILTER_CHUNK = 150
# Columns a reconfirmed reference row may touch. Price, currency, provider,
# and last_updated_at (price last changed) are intentionally absent.
FRESHNESS_PATCH_COLUMNS = frozenset({"stale_after", "next_refresh_due_at", "updated_at"})
# Same length as https://<20-char-ref>.supabase.co. Used only to budget URL
# size when a caller has not set supabase_url.
DEFAULT_POSTGREST_BUDGET_ORIGIN = "https://xxxxxxxxxxxxxxxxxxxx.supabase.co"


def prepared_get_url(base_url: str, table: str, params: dict[str, Any]) -> str:
    prepared = requests.Request(
        "GET",
        f"{base_url.rstrip('/')}/rest/v1/{table}",
        params=params,
    ).prepare()
    url = prepared.url
    if not url:
        raise RuntimeError(f"failed to prepare PostgREST URL for {table}")
    return url


def in_filter_params(base_params: dict[str, Any], column: str, ids: list[str]) -> dict[str, Any]:
    params = dict(base_params)
    params[column] = "in.(" + ",".join(ids) + ")"
    params["limit"] = str(len(ids))
    return params


def _id_url_weight(value: str) -> int:
    return len(requests.utils.quote(str(value), safe="-_.~"))


def chunk_ids_for_in_filter(
    ids: list[str],
    *,
    table: str,
    base_params: dict[str, Any],
    column: str,
    base_url: str,
    max_url_length: int = MAX_GET_URL_LENGTH,
    max_chunk: int = MAX_IN_FILTER_CHUNK,
) -> list[list[str]]:
    """Split ids so each `column=in.(...)` GET stays under max_url_length."""
    if not ids:
        return []
    cap = max(1, min(int(max_chunk), POSTGREST_MAX_ROWS, len(ids)))
    longest = max(ids, key=_id_url_weight)

    def _fits(count: int) -> bool:
        probe = [longest] * count
        url = prepared_get_url(base_url, table, in_filter_params(base_params, column, probe))
        return len(url) < int(max_url_length)

    if not _fits(1):
        raise ValueError("one ID exceeds the PostgREST GET URL budget")
    low = 1
    high = cap
    width = 1
    while low <= high:
        mid = (low + high) // 2
        if _fits(mid):
            width = mid
            low = mid + 1
        else:
            high = mid - 1
    return [ids[index : index + width] for index in range(0, len(ids), width)]


def fetch_rows_in_chunks(
    fetch_page: Callable[[dict[str, Any]], list[dict[str, Any]]],
    *,
    table: str,
    base_params: dict[str, Any],
    column: str,
    ids: list[str],
    base_url: str,
    max_url_length: int = MAX_GET_URL_LENGTH,
    max_chunk: int = MAX_IN_FILTER_CHUNK,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for chunk in chunk_ids_for_in_filter(
        ids,
        table=table,
        base_params=base_params,
        column=column,
        base_url=base_url,
        max_url_length=max_url_length,
        max_chunk=max_chunk,
    ):
        page = fetch_page(in_filter_params(base_params, column, chunk))
        if not isinstance(page, list):
            raise TypeError(f"PostgREST {table} chunk must be a list")
        rows.extend(page)
    return rows


def content_range_total(header: str | None) -> int | None:
    """Parse the total from a PostgREST ``Content-Range`` header (``*/N`` or ``a-b/N``)."""
    if not header:
        return None
    text = str(header).strip()
    if "/" not in text:
        return None
    total = text.rsplit("/", 1)[-1].strip()
    if total == "*":
        return None
    try:
        return int(total)
    except ValueError:
        return None


def patch_rows_in_chunks(
    patch_page: Callable[[dict[str, Any]], int],
    *,
    table: str,
    column: str,
    ids: list[str],
    base_url: str,
    base_params: dict[str, Any] | None = None,
    max_url_length: int = MAX_GET_URL_LENGTH,
    max_chunk: int = MAX_IN_FILTER_CHUNK,
) -> int:
    """PATCH one payload across ids so each request URL stays under max_url_length.

    PostgREST puts the ``in.(...)`` filter in the query string for PATCH as well
    as GET, so the GET URL budget is the right limit for these updates.

    ``patch_page`` must return the number of rows actually updated (for example
    from ``Prefer: count=exact`` / ``Content-Range``), not the submitted chunk size.
    """
    if not ids:
        return 0
    params_base = dict(base_params or {})
    updated = 0
    for chunk in chunk_ids_for_in_filter(
        list(ids),
        table=table,
        base_params=params_base,
        column=column,
        base_url=base_url,
        max_url_length=max_url_length,
        max_chunk=max_chunk,
    ):
        params = in_filter_params(params_base, column, chunk)
        # PATCH + limit without order is PGRST109 on PostgREST 10-12.
        # The in.(...) filter already bounds the affected IDs.
        params.pop("limit", None)
        updated += int(patch_page(params))
    return updated


def iter_paged_rows(
    fetch_page: Callable[[dict[str, Any]], list[dict[str, Any]]],
    *,
    base_params: dict[str, Any],
    max_rows: int,
    page_size: int = POSTGREST_MAX_ROWS,
) -> list[dict[str, Any]]:
    """Read up to max_rows using limit/offset so a 1000-row cap cannot truncate the scan."""
    target = max(0, int(max_rows))
    if target == 0:
        return []
    size = max(1, min(int(page_size), POSTGREST_MAX_ROWS, target))
    rows: list[dict[str, Any]] = []
    offset = 0
    while len(rows) < target:
        request_limit = min(size, target - len(rows))
        params = dict(base_params)
        params["limit"] = str(request_limit)
        params["offset"] = str(offset)
        page = fetch_page(params)
        if not isinstance(page, list):
            raise TypeError("PostgREST page must be a list")
        if not page:
            break
        rows.extend(page)
        # Stop only on an empty page. Project Max Rows may be below page_size,
        # so a short page is not proof that the scan is finished.
        offset += len(page)
    return rows[:target]


def _iso_or_none(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone().isoformat().replace("+00:00", "Z")


def _response_body_for_error(response: requests.Response) -> str:
    try:
        text = response.text
    except Exception:
        return "<unavailable>"
    if len(text) > MAX_ERROR_BODY_CHARS:
        return text[:MAX_ERROR_BODY_CHARS] + "...<truncated>"
    return text


def _payload_keys(payload: dict[str, Any]) -> list[str]:
    return sorted(str(key) for key in payload.keys())


class SupabaseRpcError(requests.HTTPError):
    def __init__(self, *, rpc_name: str, response: requests.Response, payload: dict[str, Any]) -> None:
        self.rpc_name = rpc_name
        self.status_code = response.status_code
        self.response_body = _response_body_for_error(response)
        self.payload_keys = _payload_keys(payload)
        message = (
            f"Supabase RPC '{rpc_name}' failed with status_code={self.status_code}; "
            f"response_body={self.response_body!r}; payload_keys={self.payload_keys}"
        )
        super().__init__(message, response=response)


class SupabaseMarketEngineClient:
    def __init__(self, *, supabase_url: str, service_role_key: str, timeout_seconds: int = 30) -> None:
        self.supabase_url = supabase_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.session = requests.Session()
        self.session.headers.update(
            {
                "apikey": service_role_key,
                "Authorization": f"Bearer {service_role_key}",
                "Content-Type": "application/json",
            }
        )

    def _rpc(self, name: str, payload: dict[str, Any]) -> Any:
        response = self.session.post(
            f"{self.supabase_url}/rest/v1/rpc/{name}",
            json=payload,
            headers={"Prefer": "return=representation"},
            timeout=self.timeout_seconds,
        )
        if response.status_code >= 400:
            raise SupabaseRpcError(rpc_name=name, response=response, payload=payload)
        return response.json()

    def _table_get(self, table: str, *, params: dict[str, Any]) -> list[dict[str, Any]]:
        response = self.session.get(
            f"{self.supabase_url}/rest/v1/{table}",
            params=params,
            timeout=self.timeout_seconds,
        )
        response.raise_for_status()
        return list(response.json())

    def _budget_base_url(self) -> str:
        url = str(getattr(self, "supabase_url", "") or "").strip().rstrip("/")
        return url or DEFAULT_POSTGREST_BUDGET_ORIGIN

    def _table_get_paged(
        self,
        table: str,
        *,
        params: dict[str, Any],
        max_rows: int,
        page_size: int = POSTGREST_MAX_ROWS,
    ) -> list[dict[str, Any]]:
        return iter_paged_rows(
            lambda page_params: self._table_get(table, params=page_params),
            base_params=params,
            max_rows=max_rows,
            page_size=page_size,
        )

    def _table_get_in_chunks(
        self,
        table: str,
        *,
        params: dict[str, Any],
        column: str,
        ids: list[str],
        max_url_length: int = MAX_GET_URL_LENGTH,
        max_chunk: int = MAX_IN_FILTER_CHUNK,
    ) -> list[dict[str, Any]]:
        return fetch_rows_in_chunks(
            lambda page_params: self._table_get(table, params=page_params),
            table=table,
            base_params=params,
            column=column,
            ids=list(ids),
            base_url=self._budget_base_url(),
            max_url_length=max_url_length,
            max_chunk=max_chunk,
        )

    def _table_post(
        self,
        table: str,
        payload: dict[str, Any] | list[dict[str, Any]],
        *,
        prefer: str = "return=representation",
        on_conflict: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if on_conflict:
            params["on_conflict"] = on_conflict
        response = self.session.post(
            f"{self.supabase_url}/rest/v1/{table}",
            params=params,
            json=payload,
            headers={"Prefer": prefer},
            timeout=self.timeout_seconds,
        )
        response.raise_for_status()
        data = response.json()
        if isinstance(data, list):
            return data
        return [data]

    def _table_patch(
        self,
        table: str,
        payload: dict[str, Any],
        *,
        params: dict[str, Any],
        prefer: str = "return=representation",
    ) -> list[dict[str, Any]]:
        response = self.session.patch(
            f"{self.supabase_url}/rest/v1/{table}",
            params=params,
            json=payload,
            headers={"Prefer": prefer},
            timeout=self.timeout_seconds,
        )
        response.raise_for_status()
        if response.status_code == 204 or not response.content:
            return []
        data = response.json()
        if isinstance(data, list):
            return data
        if data is None:
            return []
        return [data]

    def _table_patch_affected_count(
        self,
        table: str,
        payload: dict[str, Any],
        *,
        params: dict[str, Any],
        prefer: str = "return=minimal,count=exact",
    ) -> int:
        """PATCH rows and return the exact affected count from Content-Range."""
        response = self.session.patch(
            f"{self.supabase_url}/rest/v1/{table}",
            params=params,
            json=payload,
            headers={"Prefer": prefer},
            timeout=self.timeout_seconds,
        )
        response.raise_for_status()
        total = content_range_total(
            response.headers.get("Content-Range") or response.headers.get("content-range")
        )
        if total is None:
            raise RuntimeError(f"PostgREST PATCH for {table} missing Content-Range count")
        return total

    def claim_jobs(
        self,
        *,
        worker_id: str,
        max_jobs: int,
        market_country: str | None = None,
    ) -> list[MarketPriceRefreshJob]:
        market = str(market_country or "").strip().upper()
        if market:
            rows = self._rpc(
                "claim_market_price_refresh_jobs_for_market",
                {
                    "p_worker_id": worker_id,
                    "p_max_jobs": max_jobs,
                    "p_market_country": market,
                },
            )
        else:
            rows = self._rpc(
                "claim_market_price_refresh_jobs",
                {"p_worker_id": worker_id, "p_max_jobs": max_jobs},
            )
        if not isinstance(rows, list):
            raise ValueError("claim_market_price_refresh_jobs returned unexpected payload shape")
        for index, row in enumerate(rows):
            if not isinstance(row, dict):
                raise ValueError(f"claimed job row at index {index} is not an object")
            if "id" not in row or "price_key_id" not in row:
                raise ValueError(f"claimed job row missing required fields at index {index}")
        return [MarketPriceRefreshJob.from_row(row) for row in rows]

    def get_price_key(self, price_key_id: str) -> MarketPriceKey:
        rows = self._table_get(
            "market_price_keys",
            params={"id": f"eq.{price_key_id}", "select": "*", "limit": 1},
        )
        if not rows:
            raise LookupError(f"Market price key not found: {price_key_id}")
        if "id" not in rows[0] or "fingerprint" not in rows[0]:
            raise ValueError(f"Market price key row missing required fields for id: {price_key_id}")
        return MarketPriceKey.from_row(rows[0])

    def get_or_create_price_key(
        self,
        *,
        game: str,
        card_name: str,
        normalized_card_name: str,
        set_name: str,
        set_code: str,
        collector_number: str,
        language: str,
        variant: str,
        condition: str,
        market_country: str,
        currency: str,
        fingerprint: str,
        canonical_name_en: str | None = None,
        original_name_ja: str | None = None,
        aliases: list[str] | None = None,
    ) -> str:
        key_id = self._rpc(
            "get_or_create_market_price_key",
            {
                "p_game": game,
                "p_card_name": card_name,
                "p_normalized_card_name": normalized_card_name,
                "p_set_name": set_name,
                "p_set_code": set_code,
                "p_collector_number": collector_number,
                "p_language": language,
                "p_variant": variant,
                "p_condition": condition,
                "p_market_country": market_country,
                "p_currency": currency,
                "p_fingerprint": fingerprint,
                "p_canonical_name_en": canonical_name_en,
                "p_original_name_ja": original_name_ja,
                "p_aliases": aliases or [],
            },
        )
        if not key_id:
            raise ValueError("get_or_create_market_price_key returned an empty id")
        return str(key_id)

    def enqueue_refresh_job(
        self,
        *,
        price_key_id: str,
        reason: str,
        priority: int,
        dedupe_key: str | None = None,
    ) -> dict[str, Any]:
        row = self._rpc(
            "enqueue_market_price_refresh",
            {
                "p_price_key_id": price_key_id,
                "p_reason": reason,
                "p_priority": priority,
                "p_requested_by_user_id": None,
                "p_dedupe_key": dedupe_key,
            },
        )
        if isinstance(row, list):
            if not row:
                raise ValueError("enqueue_market_price_refresh returned an empty list")
            row = row[0]
        if not isinstance(row, dict):
            raise ValueError("enqueue_market_price_refresh returned unexpected payload shape")
        if "id" not in row or "status" not in row:
            raise ValueError("enqueue_market_price_refresh returned row missing id/status")
        return row

    def request_market_price_refresh(
        self,
        *,
        game: str,
        card_name: str,
        normalized_card_name: str,
        set_name: str,
        set_code: str,
        collector_number: str,
        language: str,
        variant: str,
        condition: str,
        market_country: str,
        currency: str,
        fingerprint: str,
        reason: str = "live_ebay_write_smoke",
        force_refresh: bool = False,
        canonical_name_en: str | None = None,
        original_name_ja: str | None = None,
        aliases: list[str] | None = None,
    ) -> dict[str, Any]:
        result = self._rpc(
            "request_market_price_refresh",
            {
                "p_game": game,
                "p_card_name": card_name,
                "p_normalized_card_name": normalized_card_name,
                "p_set_name": set_name,
                "p_set_code": set_code,
                "p_collector_number": collector_number,
                "p_language": language,
                "p_variant": variant,
                "p_condition": condition,
                "p_market_country": market_country,
                "p_currency": currency,
                "p_fingerprint": fingerprint,
                "p_reason": reason,
                "p_force_refresh": force_refresh,
                "p_canonical_name_en": canonical_name_en,
                "p_original_name_ja": original_name_ja,
                "p_aliases": aliases or [],
            },
        )
        if not isinstance(result, dict):
            raise ValueError("request_market_price_refresh returned unexpected payload shape")
        return result

    def get_market_price_bundle(self, *, fingerprint: str, evidence_limit: int = 50) -> dict[str, Any] | None:
        bundle = self._rpc(
            "get_market_price_bundle",
            {"p_fingerprint": fingerprint, "p_evidence_limit": evidence_limit},
        )
        if bundle is None:
            return None
        if not isinstance(bundle, dict):
            raise ValueError("get_market_price_bundle returned unexpected payload shape")
        return bundle

    def list_missing_cache_keys(
        self,
        *,
        limit: int,
        min_popularity_score: int = 0,
        min_inventory_count: int = 0,
    ) -> list[dict[str, Any]]:
        """Return price keys that have no market_price_cache row.

        PostgREST anti-join must filter the embed itself (`market_price_cache=is.null`).
        Filtering `market_price_cache.price_key_id=is.null` incorrectly returns keys that
        already have cache rows (empty embed because no row has a null PK/FK).
        """
        rows = self._table_get(
            "market_price_keys",
            params={
                "select": (
                    "id,fingerprint,market_country,currency,popularity_score,inventory_count,last_seen_at,"
                    "market_price_cache!left(price_key_id,marketplace)"
                ),
                "market_price_cache": "is.null",
                "popularity_score": f"gte.{max(0, min_popularity_score)}",
                "inventory_count": f"gte.{max(0, min_inventory_count)}",
                "order": "last_seen_at.desc.nullslast,updated_at.desc",
                "limit": max(1, min(limit * 2, 1000)),
            },
        )
        missing: list[dict[str, Any]] = []
        for row in rows:
            embed = row.get("market_price_cache")
            if embed in (None, [], {}):
                missing.append(row)
            if len(missing) >= max(1, min(limit, 1000)):
                break
        return missing

    def list_stale_cache_keys(
        self,
        *,
        stale_before_iso: str,
        limit: int,
        min_popularity_score: int = 0,
        min_inventory_count: int = 0,
    ) -> list[dict[str, Any]]:
        rows = self._table_get(
            "market_price_cache",
            params={
                "select": (
                    "price_key_id,stale_after,current_market_price,recommended_price,last_updated_at,marketplace,"
                    "market_price_keys!inner(id,fingerprint,market_country,currency,popularity_score,inventory_count,last_seen_at)"
                ),
                "stale_after": f"lt.{stale_before_iso}",
                "market_price_keys.popularity_score": f"gte.{max(0, min_popularity_score)}",
                "market_price_keys.inventory_count": f"gte.{max(0, min_inventory_count)}",
                "order": "stale_after.asc",
                "limit": max(1, min(limit, 1000)),
            },
        )
        normalized: list[dict[str, Any]] = []
        for row in rows:
            key = row.get("market_price_keys")
            if isinstance(key, list):
                key = key[0] if key else None
            if not isinstance(key, dict):
                continue
            normalized.append(
                {
                    "id": key.get("id"),
                    "fingerprint": key.get("fingerprint"),
                    "popularity_score": key.get("popularity_score"),
                    "inventory_count": key.get("inventory_count"),
                    "last_seen_at": key.get("last_seen_at"),
                    "market_country": key.get("market_country"),
                    "currency": key.get("currency"),
                    "marketplace": row.get("marketplace"),
                    "stale_after": row.get("stale_after"),
                    "current_market_price": row.get("current_market_price"),
                    "recommended_price": row.get("recommended_price"),
                    "last_updated_at": row.get("last_updated_at"),
                }
            )
        return normalized

    def list_cache_refresh_candidates(
        self,
        *,
        limit: int,
        min_popularity_score: int = 0,
        min_inventory_count: int = 0,
        due_before_iso: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return cache rows that need refresh: missing price, failed, or overdue."""
        now_iso = due_before_iso or _iso_or_none(datetime.now(timezone.utc))
        fetch_limit = max(1, min(limit, 1000))
        select = (
            "price_key_id,stale_after,next_refresh_due_at,current_market_price,recommended_price,"
            "last_updated_at,marketplace,refresh_status,last_error_message,provider,display_price_source,"
            "verification_required,verification_reason,reference_price,reference_provider,"
            "market_price_keys!inner(id,fingerprint,market_country,currency,popularity_score,inventory_count,"
            "last_seen_at,language,game,card_name,normalized_card_name,set_name,set_code,collector_number,variant,condition)"
        )
        base_params = {
            "select": select,
            "market_price_keys.popularity_score": f"gte.{max(0, min_popularity_score)}",
            "market_price_keys.inventory_count": f"gte.{max(0, min_inventory_count)}",
            "limit": fetch_limit,
        }
        queries = [
            {
                **base_params,
                "current_market_price": "is.null",
                "or": f"(next_refresh_due_at.is.null,next_refresh_due_at.lte.{now_iso})",
                "order": "last_updated_at.asc.nullsfirst",
            },
            {
                **base_params,
                "refresh_status": "eq.failed",
                "or": f"(next_refresh_due_at.is.null,next_refresh_due_at.lte.{now_iso})",
                "order": "last_updated_at.asc.nullsfirst",
            },
            {
                **base_params,
                "next_refresh_due_at": f"lte.{now_iso}",
                "order": "next_refresh_due_at.asc.nullsfirst",
            },
            {
                **base_params,
                "next_refresh_due_at": "is.null",
                "stale_after": f"lte.{now_iso}",
                "order": "stale_after.asc.nullsfirst",
            },
            {
                **base_params,
                "next_refresh_due_at": "is.null",
                "stale_after": "is.null",
                "order": "last_updated_at.asc.nullsfirst",
            },
        ]
        by_id: dict[str, dict[str, Any]] = {}
        for params in queries:
            for row in self._table_get("market_price_cache", params=params):
                key = row.get("market_price_keys")
                if isinstance(key, list):
                    key = key[0] if key else None
                if not isinstance(key, dict):
                    continue
                key_id = str(key.get("id") or "").strip()
                if not key_id or key_id in by_id:
                    continue
                by_id[key_id] = {
                    "id": key.get("id"),
                    "fingerprint": key.get("fingerprint"),
                    "popularity_score": key.get("popularity_score"),
                    "inventory_count": key.get("inventory_count"),
                    "last_seen_at": key.get("last_seen_at"),
                    "market_country": key.get("market_country"),
                    "currency": key.get("currency"),
                    "language": key.get("language"),
                    "game": key.get("game"),
                    "card_name": key.get("card_name"),
                    "normalized_card_name": key.get("normalized_card_name"),
                    "set_name": key.get("set_name"),
                    "set_code": key.get("set_code"),
                    "collector_number": key.get("collector_number"),
                    "variant": key.get("variant"),
                    "condition": key.get("condition"),
                    "marketplace": row.get("marketplace"),
                    "stale_after": row.get("stale_after"),
                    "next_refresh_due_at": row.get("next_refresh_due_at"),
                    "current_market_price": row.get("current_market_price"),
                    "recommended_price": row.get("recommended_price"),
                    "last_updated_at": row.get("last_updated_at"),
                    "refresh_status": row.get("refresh_status"),
                    "last_error_message": row.get("last_error_message"),
                    "provider": row.get("provider"),
                    "display_price_source": row.get("display_price_source"),
                    "verification_required": row.get("verification_required"),
                    "verification_reason": row.get("verification_reason"),
                    "reference_price": row.get("reference_price"),
                    "reference_provider": row.get("reference_provider"),
                }
                if len(by_id) >= fetch_limit:
                    break
            if len(by_id) >= fetch_limit:
                break

        def _sort_key(item: dict[str, Any]) -> tuple[int, float]:
            has_price = item.get("current_market_price") is not None
            failed = str(item.get("refresh_status") or "").lower() == "failed"
            due = item.get("next_refresh_due_at") or item.get("stale_after") or ""
            rank = 0 if not has_price else 1 if failed else 2
            try:
                due_ts = datetime.fromisoformat(str(due).replace("Z", "+00:00")).timestamp()
            except Exception:
                due_ts = float("inf")
            return (rank, due_ts)

        return sorted(by_id.values(), key=_sort_key)[:fetch_limit]

    def list_international_fallback_candidates(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Return null-price keys for international fallback (ignores local refresh cooldown)."""
        fetch_limit = max(1, min(limit, 200))
        rows = self._table_get(
            "market_price_cache",
            params={
                "select": (
                    "price_key_id,current_market_price,display_price_source,provider,"
                    "verification_required,next_refresh_due_at,stale_after,last_error_message,"
                    "market_price_keys!inner(id,fingerprint,market_country,currency,language,game,"
                    "card_name,normalized_card_name,set_name,set_code,collector_number,variant,condition)"
                ),
                "current_market_price": "is.null",
                "limit": str(fetch_limit),
            },
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            key = row.get("market_price_keys")
            if isinstance(key, list):
                key = key[0] if key else None
            if not isinstance(key, dict):
                continue
            out.append(
                {
                    "id": key.get("id"),
                    "fingerprint": key.get("fingerprint"),
                    "market_country": key.get("market_country"),
                    "currency": key.get("currency"),
                    "language": key.get("language"),
                    "game": key.get("game"),
                    "card_name": key.get("card_name"),
                    "normalized_card_name": key.get("normalized_card_name"),
                    "set_name": key.get("set_name"),
                    "set_code": key.get("set_code"),
                    "collector_number": key.get("collector_number"),
                    "variant": key.get("variant"),
                    "condition": key.get("condition"),
                    "current_market_price": row.get("current_market_price"),
                    "display_price_source": row.get("display_price_source"),
                    "provider": row.get("provider"),
                    "verification_required": row.get("verification_required"),
                    "next_refresh_due_at": row.get("next_refresh_due_at"),
                    "stale_after": row.get("stale_after"),
                    "last_error_message": row.get("last_error_message"),
                }
            )
        return out

    def count_refresh_queue_depth(self) -> int:
        """Count queued+running refresh jobs for scheduler watermarks."""
        rows = self._table_get(
            "market_price_refresh_jobs",
            params={
                "select": "id",
                "status": "in.(queued,running)",
                "limit": "1000",
            },
        )
        return len(rows)

    def get_cache_row(self, *, price_key_id: str) -> dict[str, Any] | None:
        rows = self._table_get(
            "market_price_cache",
            params={
                "select": (
                    "price_key_id,current_market_price,recommended_price,next_refresh_due_at,"
                    "stale_after,latest_snapshot_id,confidence,sample_size,refresh_status,"
                    "display_price_source,provider,verification_required,reference_price,reference_provider,"
                    "last_updated_at,updated_at,last_error_message,source_market_country,source_currency,"
                    "source_price,fx_rate,fx_rate_timestamp"
                ),
                "price_key_id": f"eq.{price_key_id}",
                "limit": "1",
            },
        )
        return rows[0] if rows else None

    def get_active_jobs_for_keys(self, *, price_key_ids: list[str]) -> dict[str, dict[str, Any]]:
        clean_ids = [
            value.strip()
            for value in price_key_ids
            if str(value).strip() and UUID_PATTERN.fullmatch(value.strip()) is not None
        ]
        if not clean_ids:
            return {}
        in_filter = "(" + ",".join(clean_ids) + ")"
        rows = self._table_get(
            "market_price_refresh_jobs",
            params={
                "select": "id,price_key_id,status,priority,requested_at,reason",
                "status": "in.(queued,running)",
                "price_key_id": f"in.{in_filter}",
                "order": "requested_at.asc",
                "limit": min(len(clean_ids), 1000),
            },
        )
        active: dict[str, dict[str, Any]] = {}
        for row in rows:
            key_id = str(row.get("price_key_id", "")).strip()
            if key_id and key_id not in active:
                active[key_id] = row
        return active

    def list_recent_user_demand_jobs(self, *, hours: int = 168) -> list[dict[str, Any]]:
        """Rolling user-origin refresh requests (not owned_daily engine enqueues)."""
        since = datetime.now(timezone.utc) - timedelta(hours=max(1, int(hours)))
        rows = self._table_get(
            "market_price_refresh_jobs",
            params={
                "select": "id,price_key_id,reason,requested_at,status,requested_by_user_id",
                "requested_at": f"gte.{since.isoformat().replace('+00:00', 'Z')}",
                "order": "requested_at.desc",
                "limit": "5000",
            },
        )
        return [row for row in rows if isinstance(row, dict)]

    def claim_specific_refresh_job(self, *, job_id: str, worker_id: str) -> MarketPriceRefreshJob | None:
        if UUID_PATTERN.fullmatch(str(job_id).strip()) is None:
            raise ValueError("job_id must be a UUID")
        rows = self._table_patch(
            "market_price_refresh_jobs",
            {
                "status": "running",
                "worker_id": worker_id,
                "locked_at": _iso_or_none(datetime.now().astimezone()),
                "started_at": _iso_or_none(datetime.now().astimezone()),
                "error_message": None,
            },
            params={"id": f"eq.{job_id}", "status": "eq.queued", "select": "*"},
        )
        if not rows:
            return None
        return MarketPriceRefreshJob.from_row(rows[0])

    def get_refresh_job(self, *, job_id: str) -> MarketPriceRefreshJob | None:
        rows = self._table_get(
            "market_price_refresh_jobs",
            params={"id": f"eq.{job_id}", "select": "*", "limit": 1},
        )
        return MarketPriceRefreshJob.from_row(rows[0]) if rows else None

    def count_live_scheduler_jobs_today(self) -> int:
        today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        rows = self._table_get(
            "market_price_refresh_jobs",
            params={
                "select": "id",
                "reason": "eq.live_ebay_scheduler",
                "requested_at": f"gte.{_iso_or_none(today)}",
                "limit": 1000,
            },
        )
        return len(rows)

    def insert_snapshot(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._table_post("market_price_snapshots", payload)[0]

    def insert_evidence(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not rows:
            return []
        return self._table_post("market_sold_listing_evidence", rows)

    def upsert_cache(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._table_post(
            "market_price_cache",
            payload,
            prefer="resolution=merge-duplicates,return=representation",
            on_conflict="price_key_id",
        )[0]

    def extend_reference_cache_freshness(
        self,
        *,
        price_key_ids: list[str],
        payload: dict[str, Any],
        guard_params: dict[str, Any] | None = None,
        max_url_length: int = MAX_GET_URL_LENGTH,
        max_chunk: int = MAX_IN_FILTER_CHUNK,
    ) -> int:
        """Extend freshness for many cache rows without rewriting price columns.

        ``payload`` must include ``stale_after`` and may only include
        ``stale_after``, ``next_refresh_due_at``, and ``updated_at``. Ids that
        share that payload are PATCHed with ``price_key_id=in.(...)`` chunks
        whose URLs stay under 8 KB.

        ``guard_params`` are additional PostgREST filters applied at write time
        so a delayed batch cannot overwrite a row that became verified,
        pending, or otherwise ineligible after the start-of-run snapshot.
        """
        if not price_key_ids:
            return 0
        refused = sorted(set(payload) - FRESHNESS_PATCH_COLUMNS)
        if refused or "stale_after" not in payload:
            raise ValueError(
                "reference freshness patch must set stale_after and may only set "
                f"{sorted(FRESHNESS_PATCH_COLUMNS)}; refused={refused or ['missing stale_after']}"
            )

        def _patch(params: dict[str, Any]) -> int:
            return self._table_patch_affected_count(
                "market_price_cache",
                payload,
                params=params,
                prefer="return=minimal,count=exact",
            )

        return patch_rows_in_chunks(
            _patch,
            table="market_price_cache",
            column="price_key_id",
            ids=list(price_key_ids),
            base_url=self._budget_base_url(),
            base_params=dict(guard_params or {}),
            max_url_length=max_url_length,
            max_chunk=max_chunk,
        )

    def complete_job(
        self,
        *,
        job_id: str,
        snapshot_id: str,
        cache_updated_at: datetime,
        stale_after: datetime,
        next_refresh_due_at: datetime,
    ) -> dict[str, Any]:
        return self._rpc(
            "complete_market_price_refresh_job",
            {
                "p_job_id": job_id,
                "p_snapshot_id": snapshot_id,
                "p_cache_updated_at": _iso_or_none(cache_updated_at),
                "p_stale_after": _iso_or_none(stale_after),
                "p_next_refresh_due_at": _iso_or_none(next_refresh_due_at),
            },
        )

    def fail_job(
        self,
        *,
        job_id: str,
        error_message: str,
        retryable: bool = True,
        retry_delay_minutes: int = 15,
        max_attempts: int = 3,
    ) -> dict[str, Any]:
        return self._rpc(
            "fail_market_price_refresh_job",
            {
                "p_job_id": job_id,
                "p_error_message": error_message[:1000],
                "p_retryable": bool(retryable),
                "p_retry_delay_minutes": max(1, int(retry_delay_minutes)),
                "p_max_attempts": max(1, int(max_attempts)),
            },
        )

    def release_refresh_job(
        self,
        *,
        job_id: str,
        reason: str = "budget_deferred",
    ) -> dict[str, Any]:
        """Return a claimed running job to queued without failing the price row."""
        now = _iso_or_none(datetime.now(timezone.utc))
        rows = self._table_get(
            "market_price_refresh_jobs",
            params={"id": f"eq.{job_id}", "status": "eq.running", "select": "*", "limit": 1},
        )
        if not rows:
            raise LookupError(f"running refresh job not found for id {job_id}") from None
        row = rows[0]
        attempt = max(0, int(row.get("attempt_count") or 1) - 1)
        price_key_id = str(row.get("price_key_id") or "").strip()
        updated = self._table_patch(
            "market_price_refresh_jobs",
            {
                "status": "queued",
                "worker_id": None,
                "locked_at": None,
                "started_at": None,
                "attempt_count": attempt,
                "error_message": (reason or "released")[:1000],
                "updated_at": now,
            },
            params={"id": f"eq.{job_id}", "status": "eq.running", "select": "*"},
        )
        if not updated:
            raise LookupError(f"running refresh job not found for id {job_id}") from None
        if price_key_id:
            self._table_patch(
                "market_price_cache",
                {"refresh_status": "queued", "updated_at": now},
                params={"price_key_id": f"eq.{price_key_id}", "select": "price_key_id"},
            )
        return updated[0]

    def cancel_job(
        self,
        *,
        job_id: str,
        reason: str = "cancelled",
    ) -> dict[str, Any]:
        """Mark a running job cancelled without failing the cache row.

        Used for intentional no-ops such as skipped_already_fresh so they are
        not counted as fleet failures.
        """
        try:
            return self._rpc(
                "cancel_market_price_refresh_job",
                {
                    "p_job_id": job_id,
                    "p_reason": (reason or "cancelled")[:1000],
                },
            )
        except Exception:
            rows = self._table_patch(
                "market_price_refresh_jobs",
                {
                    "status": "cancelled",
                    "completed_at": _iso_or_none(datetime.now(timezone.utc)),
                    "error_message": (reason or "cancelled")[:1000],
                    "worker_id": None,
                    "locked_at": None,
                    "updated_at": _iso_or_none(datetime.now(timezone.utc)),
                },
                params={"id": f"eq.{job_id}", "status": "eq.running", "select": "*"},
            )
            if not rows:
                raise LookupError(f"running refresh job not found for id {job_id}") from None
            return rows[0]

    def mark_cache_local_runtime_failure(
        self,
        *,
        price_key_id: str,
        error_message: str,
        market_country: str | None = None,
        currency: str | None = None,
    ) -> dict[str, Any]:
        """Record a local/X11 infrastructure failure without P2 card-band escalation.

        Updates observability (last_error_message, updated_at) but does NOT set
        refresh_status=failed. Verified freshness / selected price are untouched.
        """
        payload: dict[str, Any] = {
            "price_key_id": price_key_id,
            "last_error_message": (error_message or "")[:1000] or None,
            "updated_at": _iso_or_none(datetime.now(timezone.utc)),
        }
        if market_country:
            payload["market_country"] = str(market_country).upper()
        if currency:
            payload["currency"] = str(currency).upper()
        return self.upsert_cache(payload)

    def mark_cache_failure(
        self,
        *,
        price_key_id: str,
        error_message: str,
        next_refresh_due_at: datetime,
        market_country: str | None = None,
        currency: str | None = None,
    ) -> dict[str, Any]:
        """Record a failed attempt without clearing last-known-good price."""
        # Merge-duplicates upsert: only patch failure fields. Never write $0 /
        # null current_market_price here — that would erase provenance.
        payload: dict[str, Any] = {
            "price_key_id": price_key_id,
            "refresh_status": "failed",
            "last_error_message": (error_message or "")[:1000] or None,
            "next_refresh_due_at": _iso_or_none(next_refresh_due_at),
            "updated_at": _iso_or_none(datetime.now(timezone.utc)),
        }
        if market_country:
            payload["market_country"] = str(market_country).upper()
        if currency:
            payload["currency"] = str(currency).upper()
        return self.upsert_cache(payload)

    def mark_cache_checked_no_new_evidence(
        self,
        *,
        price_key_id: str,
        next_refresh_due_at: datetime,
        expected_cache: dict[str, Any],
        market_country: str | None = None,
        currency: str | None = None,
        outcome_message: str = "CHECKED_NO_NEW_EXACT_EVIDENCE",
    ) -> dict[str, Any]:
        """Record a successful sparse-market check without touching selected price provenance.

        Updates attempt/check bookkeeping (updated_at, next_refresh_due_at, refresh_status)
        but never rewrites current_market_price, last_updated_at, sample_size, or snapshot.
        """
        # Compare against the revision read before the provider request.
        # Refuse absent revisions rather than silently weakening the predicate.
        revision = str(expected_cache.get("updated_at") or "").strip()
        if not revision:
            raise RuntimeError("retained_price_cache_revision_missing")
        try:
            stamp = datetime.fromisoformat(revision.replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                raise ValueError("timezone required")
        except ValueError as exc:
            raise RuntimeError("retained_price_cache_revision_invalid") from exc
        payload: dict[str, Any] = {
            "refresh_status": "completed",
            "last_error_message": (outcome_message or "CHECKED_NO_NEW_EXACT_EVIDENCE")[:1000],
            "next_refresh_due_at": _iso_or_none(next_refresh_due_at),
            "updated_at": _iso_or_none(datetime.now(timezone.utc)),
        }
        # Do not upsert or modify identity/currency on a bookkeeping-only check.
        # The positive-price predicate is evaluated atomically by the database.
        # A missing/deleted/nonpositive row must not be silently recreated.
        params = {
            "price_key_id": f"eq.{price_key_id}",
            "current_market_price": "gt.0",
            "updated_at": f"eq.{revision}",
        }
        rows = self._table_patch("market_price_cache", payload, params=params)
        if len(rows) != 1:
            raise RuntimeError("retained_price_cache_revision_conflict")
        return rows[0]



    def record_provider_sync_run(
        self,
        *,
        provider: str,
        status: str,
        counters: dict[str, Any],
        duration_ms: int,
    ) -> dict[str, Any]:
        payload = {
            "provider": provider,
            "finished_at": _iso_or_none(datetime.now(timezone.utc)),
            "status": status,
            "keys_scanned": int(counters.get("keysScanned") or 0),
            "keys_matched": int(counters.get("keysMatched") or 0),
            "keys_updated": int(counters.get("keysUpdated") or 0),
            "keys_unchanged": int(counters.get("keysUnchanged") or 0),
            "keys_quarantined": int(counters.get("keysQuarantined") or 0),
            "keys_unresolved": int(counters.get("keysUnresolved") or 0),
            "keys_ambiguous": int(counters.get("keysAmbiguous") or 0),
            "verification_enqueued": int(counters.get("verificationEnqueued") or 0),
            "errors": int(counters.get("errors") or 0),
            "duration_ms": int(duration_ms),
            "bulk_keys_per_hour": counters.get("bulkKeysPerHour"),
            "diagnostics_json": counters,
        }
        rows = self._table_post("market_price_provider_sync_runs", payload)
        return rows[0] if rows else payload

    def count_recent_same_failures(
        self,
        *,
        price_key_id: str,
        error_message: str,
        lookback_hours: int = 168,
    ) -> int:
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max(1, int(lookback_hours)))
        rows = self._table_get(
            "market_price_refresh_jobs",
            params={
                "select": "id,error_message,status,completed_at",
                "price_key_id": f"eq.{price_key_id}",
                "status": "eq.failed",
                "completed_at": f"gte.{_iso_or_none(cutoff)}",
                "order": "completed_at.desc",
                "limit": "50",
            },
        )
        needle = (error_message or "").strip().lower()
        count = 0
        for row in rows:
            message = str(row.get("error_message") or "").strip().lower()
            if needle and needle in message:
                count += 1
            elif not needle and message:
                count += 1
        return count

    def recover_abandoned_refresh_jobs(
        self,
        *,
        stale_after_minutes: int = DEFAULT_STALE_LOCK_MINUTES,
        max_jobs: int = 25,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Fail running jobs whose lock is older than the stale threshold.

        Live (non-stale) running leases are never stolen. Recovery marks the job
        failed/retryable so the printing remains due — never completed/fresh.
        """
        current = now or datetime.now(timezone.utc)
        try:
            rows = self._rpc(
                "recover_abandoned_market_price_refresh_jobs",
                {
                    "p_stale_after_minutes": max(15, int(stale_after_minutes)),
                    "p_max_jobs": max(1, min(int(max_jobs), 100)),
                },
            )
        except SupabaseRpcError as exc:
            # Fallback for environments that have not applied the recovery RPC yet.
            if exc.status_code != 404:
                raise
            stuck = self._table_get(
                "market_price_refresh_jobs",
                params={
                    "select": "id,price_key_id,status,locked_at,started_at,worker_id,reason",
                    "status": "eq.running",
                    "order": "locked_at.asc.nullsfirst",
                    "limit": max(1, min(int(max_jobs), 100)),
                },
            )
            recovered: list[dict[str, Any]] = []
            for row in stuck:
                job_id = str(row.get("id") or "").strip()
                if not job_id:
                    continue
                action = recovery_action_for_running_job(
                    status=str(row.get("status") or ""),
                    locked_at=row.get("locked_at"),
                    started_at=row.get("started_at"),
                    now=current,
                    stale_after_minutes=int(stale_after_minutes),
                )
                if action != "fail_stale_running":
                    continue
                if not may_recover_running_lease(
                    status=str(row.get("status") or ""),
                    locked_at=row.get("locked_at"),
                    started_at=row.get("started_at"),
                    now=current,
                    stale_after_minutes=int(stale_after_minutes),
                ):
                    continue
                recovered.append(
                    self.fail_job(
                        job_id=job_id,
                        error_message="abandoned_stale_lock:worker_lock_exceeded_threshold",
                    )
                )
            return recovered
        if rows is None:
            return []
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
        if isinstance(rows, dict):
            return [rows]
        return []

    def list_owned_market_pricing_targets(
        self,
        *,
        include_zero_owners: bool = False,
    ) -> dict[str, Any]:
        payload = self._rpc(
            "list_owned_market_pricing_targets",
            {"p_include_zero_owners": bool(include_zero_owners)},
        )
        if not isinstance(payload, dict):
            raise ValueError("list_owned_market_pricing_targets returned unexpected payload")
        return payload

    def sync_owned_market_price_keys(self) -> dict[str, Any]:
        payload = self._rpc("sync_owned_market_price_keys", {})
        if not isinstance(payload, dict):
            raise ValueError("sync_owned_market_price_keys returned unexpected payload")
        return payload

    def owned_price_health_report(self) -> dict[str, Any]:
        payload = self._rpc("owned_price_health_report", {})
        if not isinstance(payload, dict):
            raise ValueError("owned_price_health_report returned unexpected payload")
        return payload

    @staticmethod
    def _fingerprint_lookup_candidates(fingerprint: str) -> list[str]:
        """Return exact + collector-case variants for legacy fingerprint mismatches.

        Owned SQL fingerprints upper-case collector numbers (GG30) while some
        historical ``market_price_keys.fingerprint`` rows store lower-case (gg30).
        Exact equality joins then miss the cache and falsely classify P0_NEVER_PRICED.
        """
        fp = str(fingerprint or "").strip()
        if not fp:
            return []
        parts = fp.split("|")
        out: list[str] = [fp]
        if len(parts) >= 4:
            collector = parts[3]
            for alt in {collector.lower(), collector.upper()}:
                if alt == collector:
                    continue
                cloned = list(parts)
                cloned[3] = alt
                out.append("|".join(cloned))
        # Preserve order, unique
        seen: set[str] = set()
        ordered: list[str] = []
        for item in out:
            if item not in seen:
                seen.add(item)
                ordered.append(item)
        return ordered

    def ensure_market_price_key_from_owned_target(self, target: dict[str, Any]) -> str:
        fingerprint = str(target.get("fingerprint") or "").strip()
        if not fingerprint:
            raise ValueError("owned target missing fingerprint")
        for candidate in self._fingerprint_lookup_candidates(fingerprint):
            existing = self._table_get(
                "market_price_keys",
                params={"select": "id,fingerprint", "fingerprint": f"eq.{candidate}", "limit": "1"},
            )
            if existing:
                return str(existing[0]["id"])
        return self.get_or_create_price_key(
            game="pokemon",
            card_name=str(target.get("card_name") or ""),
            normalized_card_name=str(target.get("card_name") or "").strip().lower().replace(" ", "_"),
            set_name=str(target.get("set_name") or ""),
            set_code=str(target.get("set_id") or ""),
            collector_number=str(target.get("collector_number") or ""),
            language=str(target.get("language") or "en"),
            variant=str(target.get("variant") or "raw"),
            condition=str(target.get("condition") or "raw"),
            market_country=str(target.get("market_country") or "au"),
            currency=str(target.get("currency") or "aud"),
            fingerprint=fingerprint,
        )

    def enrich_owned_target_from_cache(self, target: dict[str, Any]) -> dict[str, Any]:
        """Attach market_price_key_id + cache price fields for scheduler classification.

        When the RPC left-join misses a legacy fingerprint case variant, the target
        arrives as P0_NEVER_PRICED with null price even though a verified cache row
        exists for the exact printing identity. Resolve the key and overlay cache.
        """
        enriched = dict(target)
        key_id = str(enriched.get("market_price_key_id") or enriched.get("price_key_id") or "").strip()
        if not key_id:
            try:
                key_id = str(self.ensure_market_price_key_from_owned_target(enriched) or "").strip()
            except Exception:
                key_id = ""
        if not key_id:
            return enriched
        enriched["market_price_key_id"] = key_id
        cache = self.get_cache_row(price_key_id=key_id) or {}
        if not cache:
            return enriched
        # Never invent a price; only copy authoritative cache fields when present.
        if cache.get("current_market_price") is not None:
            enriched["current_market_price"] = cache.get("current_market_price")
        if cache.get("last_updated_at") is not None:
            enriched["last_updated_at"] = cache.get("last_updated_at")
        if cache.get("refresh_status") is not None:
            enriched["refresh_status"] = cache.get("refresh_status")
        if cache.get("next_refresh_due_at") is not None:
            enriched["next_refresh_due_at"] = cache.get("next_refresh_due_at")
        if cache.get("stale_after") is not None:
            enriched["stale_after"] = cache.get("stale_after")
        if cache.get("display_price_source") is not None:
            enriched["display_price_source"] = cache.get("display_price_source")
        if cache.get("provider") is not None:
            enriched["provider"] = cache.get("provider")
        if cache.get("reference_price") is not None:
            enriched["reference_price"] = cache.get("reference_price")
        if cache.get("reference_provider") is not None:
            enriched["reference_provider"] = cache.get("reference_provider")
        enriched["cache_enrichment_applied"] = True
        enriched["resolved_key_fingerprint"] = None
        try:
            key = self.get_price_key(price_key_id=key_id)
            enriched["resolved_key_fingerprint"] = getattr(key, "fingerprint", None)
        except Exception:
            pass
        return enriched

    def upsert_pipeline_heartbeat(
        self,
        *,
        component: str,
        worker_id: str,
        state: str,
        meta: dict[str, Any] | None = None,
        version: str | None = None,
    ) -> dict[str, Any] | None:
        payload = {
            "component": str(component).strip()[:64],
            "worker_id": str(worker_id or "unknown").strip()[:128],
            "state": str(state).strip()[:64],
            "version": (str(version).strip()[:128] if version else None),
            "last_heartbeat_at": _iso_or_none(datetime.now(timezone.utc)),
            "meta": meta or {},
            "updated_at": _iso_or_none(datetime.now(timezone.utc)),
        }
        try:
            rows = self._table_post(
                "market_price_pipeline_heartbeats",
                payload,
                prefer="resolution=merge-duplicates,return=representation",
                on_conflict="component",
            )
        except requests.HTTPError as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in {404, 42}:
                return None
            # Table may not exist yet before migration; do not break scheduling.
            if status == 400:
                body = ""
                try:
                    body = (exc.response.text or "").lower()  # type: ignore[union-attr]
                except Exception:
                    body = ""
                if "market_price_pipeline_heartbeats" in body or "could not find" in body:
                    return None
            raise
        return rows[0] if rows else None
