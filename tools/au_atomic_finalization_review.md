# Atomic AU pricing finalization — review contract (not a migration)
 
Production inspection, 2026-12-16 UTC: the existing complete_market_price_refresh_job function updates the job then upserts cache provenance without a snapshot/revision predicate. The existing fail_market_price_refresh_job function also updates cache status without a lease/revision predicate. The current Python runner writes snapshot, evidence and cache separately before calling completion. The database already has unique cache price_key_id and a partial unique index limiting queued/running jobs to one per key. Thus the credible stale writer includes an expired/reclaimed attempt or another cache writer, not two normally admitted independent active jobs.

## Proposed transaction boundary
 
Replace the AU writer's cache upsert + completion calls with one service-only transaction; stage snapshot and evidence first without changing selected cache. A staged snapshot is not a completed receipt. Never fall back to the unguarded RPC after a new-path conflict or timeout.
 
1. Lock the job row, verify running status, expected price_key_id, attempt_count, worker_id and locked_at (all lease values must have been captured when the job was claimed). A job ID alone is insufficient after reclaim. Reject absent lease proof.
2. Lock its price key and check AU/AUD and permitted Pokémon scope; then lock existing cache row. Check the original updated_at revision, or explicitly expect absence for a first-ever write. A unique-key insertion conflict is a stale-write failure, not an upsert opportunity. Revalidate revision at commit. All participating writers must follow the same lock order or retry safe transaction failures.
3. Validate staged snapshot's key, provider, market, positive finite recommended amount, included sample count and actual included evidence rows. Match canonical listing IDs and direct links; require the separately reviewed exact-printing and paid-price proof contract. Database joins alone do not prove those facts. No display-only evidence can qualify. No currency fallback. Reject a snapshot associated with another completed job.
4. Write price and provenance together, using a server-generated revision, explicitly defined source fields, and a single consistent successful-price timestamp. Preserve unrelated reference-price data. Update the same still-owned job to completed in this transaction. Return the committed cache and job identifiers/revision; no second cache-mutating completion call.
5. For sparse/failed outcomes, use a separate same-lease/revision guarded transaction that only changes check bookkeeping. Missing cache remains missing; do not promote failure to success or overwrite a newer refresh. Preserve existing selected price and success freshness.
6. A retry of the same committed job/attempt/snapshot must return an existing completion receipt without mutating cache; a different attempt/snapshot must not claim it. After transport timeout, read committed receipt/job/cache relationship before retry. Staged unselected snapshots are not successes and require a separately reviewed retention policy.
 
## Acceptance tests (not executed yet)
 
- Existing row successful commit, first-ever row successful commit, same-identity retry.
- Stale cache revision, first-ever concurrent insert, reclaim with same job ID but different attempt/worker/lock, wrong key/snapshot, missing or duplicate evidence, wrong currency, display-only evidence.
- Simulated failure between cache and job writes rolls back both; timeout after commit returns prior receipt without changing a newer selected cache.
- Concurrent failure/empty outcome cannot change newer selected price, snapshot, freshness, check status or next due time.
- Service-only grant: anon and authenticated cannot call; no secrets in client; existing non-AU consumers unaffected.
 
No migration has been generated or applied. Run PostgreSQL integration tests with synthetic data, inspect actual function grants and all cache writers, and verify full branch CI before any live activation. Do not invoke the existing unsafe complete/fail functions to test this on production.
 
## Read-only production baseline
 
At 07:23:54 UTC the current positive AU/AUD ebay_browser cache had 424 rows: no missing or wrong-key snapshot, price/recommended-price difference, included-count difference, wrong evidence key, duplicate/missing included URLs, or latest completed-job snapshot difference. One row has a null cache marketplace while its snapshot says EBAY_AU. 21 positive-price rows have failed refresh status; this alone does not prove a race. The snapshot is a point-in-time consistency check, not an exact paid-sale or concurrency proof.
