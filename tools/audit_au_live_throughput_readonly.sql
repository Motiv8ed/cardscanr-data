-- Read-only AU pricing throughput and evidence rejection audit.
-- Completed jobs and saved snapshots are NOT independent exact-paid-sale proof.
with windows as (
 select '1h' as period,interval '1 hour' as lookback
 union all select '24h',interval '24 hours'
), jobs as (
 select w.period,j.id,j.status,j.price_key_id,j.created_snapshot_id,j.completed_at,
 s.id as snap_id,s.provider,s.marketplace,s.recommended_price,c.latest_snapshot_id
 from windows w join public.market_price_refresh_jobs j
 on j.completed_at>=statement_timestamp()-w.lookback
 join public.market_price_keys k on k.id=j.price_key_id
 left join public.market_price_snapshots s on s.id=j.created_snapshot_id and s.price_key_id=j.price_key_id
 left join public.market_price_cache c on c.price_key_id=j.price_key_id
 where lower(k.market_country)='au' and lower(k.currency)='aud'
)
select w.period,count(j.id) as terminal_jobs,
 count(j.id) filter(where j.status='completed') as completed_jobs,
 count(j.id) filter(where j.status='failed') as failed_jobs,
 count(j.id) filter(where j.status='cancelled') as cancelled_jobs,
 count(j.id) filter(where j.status='completed' and j.provider='ebay_browser' and j.marketplace='EBAY_AU' and j.recommended_price>0) as positive_ebay_snapshots,
 count(distinct j.price_key_id) filter(where j.status='completed' and j.provider='ebay_browser' and j.marketplace='EBAY_AU' and j.recommended_price>0 and j.latest_snapshot_id=j.snap_id) as distinct_current_snapshot_keys,
 max(j.completed_at) as last_terminal_at
from windows w left join jobs j on j.period=w.period group by w.period order by w.period;

select coalesce(e.rejection_reason,'(none)') as reason,e.included_in_estimate,count(*) as rows
from public.market_sold_listing_evidence e join public.market_price_keys k on k.id=e.price_key_id
where lower(k.market_country)='au' and lower(k.currency)='aud'
and e.provider='ebay_browser' and e.created_at>=statement_timestamp()-interval '24 hours'
group by 1,2 order by count(*) desc;
