-- Read-only consistency audit; an anomaly is not proof of a race.
-- Only current positive AU/AUD eBay cache rows, no user identifiers.
with target as materialized (
 select c.price_key_id,c.latest_snapshot_id,c.current_market_price,
 c.recommended_price,c.last_updated_at,c.refresh_status,c.last_error_message,
 c.marketplace,c.provider,s.id as snapshot_id,s.price_key_id as snapshot_key,
 s.recommended_price as snapshot_price,s.included_count,s.provider as snapshot_provider,
 s.marketplace as snapshot_marketplace,s.created_at as snapshot_created_at
 from public.market_price_cache c
 left join public.market_price_snapshots s on s.id=c.latest_snapshot_id
 where lower(c.market_country)='au' and lower(c.currency)='aud'
 and c.provider='ebay_browser' and c.current_market_price>0
), evidence as (
 select e.snapshot_id,count(*) filter(where e.included_in_estimate) as included,
 count(distinct e.listing_url) filter(where e.included_in_estimate and nullif(btrim(e.listing_url),'') is not null) as distinct_urls,
 count(*) filter(where e.included_in_estimate and e.price_key_id<>t.price_key_id) as wrong_key
 from public.market_sold_listing_evidence e join target t on t.snapshot_id=e.snapshot_id
 group by e.snapshot_id
), latest_job as (
 select distinct on (j.price_key_id) j.price_key_id,j.created_snapshot_id,j.completed_at
 from public.market_price_refresh_jobs j join target t on t.price_key_id=j.price_key_id
 where j.status='completed' and j.created_snapshot_id is not null
 order by j.price_key_id,j.completed_at desc nulls last,j.id desc
)
select statement_timestamp() as audited_at,count(*) as positive_au_ebay_cache_rows,
 count(*) filter(where t.snapshot_id is null) as missing_snapshot,
 count(*) filter(where t.snapshot_id is not null and t.snapshot_key<>t.price_key_id) as wrong_snapshot_key,
 count(*) filter(where t.snapshot_id is not null and t.current_market_price is distinct from t.snapshot_price) as price_snapshot_difference,
 count(*) filter(where t.snapshot_id is not null and t.recommended_price is distinct from t.snapshot_price) as recommended_snapshot_difference,
 count(*) filter(where t.snapshot_id is not null and (t.snapshot_provider is distinct from t.provider or t.snapshot_marketplace is distinct from t.marketplace)) as provider_marketplace_difference,
 count(*) filter(where t.snapshot_id is not null and coalesce(e.included,0)<>t.included_count) as included_count_difference,
 count(*) filter(where coalesce(e.wrong_key,0)>0) as wrong_evidence_key,
 count(*) filter(where coalesce(e.included,0)<>coalesce(e.distinct_urls,0)) as missing_or_duplicate_included_urls,
 count(*) filter(where j.created_snapshot_id is not null and j.created_snapshot_id is distinct from t.latest_snapshot_id) as latest_completed_job_snapshot_difference,
 count(*) filter(where t.refresh_status='failed') as positive_price_with_failed_refresh
from target t left join evidence e on e.snapshot_id=t.snapshot_id
left join latest_job j on j.price_key_id=t.price_key_id;
