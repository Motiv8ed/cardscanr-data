-- REVIEW PROTOTYPE ONLY. Not a migration. Requires separately approved
-- exact-sale qualification before any production caller can use this path.
-- No change to existing production RPCs.
create schema if not exists pricing_atomic_review;
revoke all on schema pricing_atomic_review from public;
grant usage on schema pricing_atomic_review to service_role;

create table pricing_atomic_review.receipts (
  job_id uuid primary key,
  attempt integer not null,
  worker text not null,
  locked_at timestamptz not null,
  snapshot_id uuid not null unique,
  price_key_id uuid not null,
  cache_id uuid not null,
  committed_revision timestamptz not null,
  expected_revision timestamptz,
  requested_stale_after timestamptz not null
);
revoke all on pricing_atomic_review.receipts from public, anon, authenticated;
grant select, insert on pricing_atomic_review.receipts to service_role;

-- Review-only guard: serialize evidence mutations on the parent snapshot.
-- All evidence writers must use these triggers before this can be deployed.
create function pricing_atomic_review.guard_evidence_mutation() returns trigger
language plpgsql security invoker
set search_path = pg_catalog, public, pricing_atomic_review
as $$
declare sid uuid;
begin
 for sid in select distinct v from unnest(array[
   case when TG_OP <> 'INSERT' then OLD.snapshot_id else null end,
   case when TG_OP <> 'DELETE' then NEW.snapshot_id else null end
 ]) as ids(v) where v is not null order by v
 loop
   perform 1 from public.market_price_snapshots where id=sid for update;
   if not found then raise exception 'evidence_parent_missing'; end if;
   if exists(select 1 from pricing_atomic_review.receipts where snapshot_id=sid)
   then raise exception 'sealed_evidence'; end if;
 end loop;
 if TG_OP='DELETE' then return OLD; end if;
 return NEW;
end;
$$;
create trigger review_guard_evidence before insert or update or delete
on public.market_sold_listing_evidence for each row
execute function pricing_atomic_review.guard_evidence_mutation();

create function pricing_atomic_review.guard_snapshot_mutation() returns trigger
language plpgsql security invoker
set search_path = pg_catalog, public, pricing_atomic_review
as $$
begin
 if exists(select 1 from pricing_atomic_review.receipts where snapshot_id=OLD.id)
 then raise exception 'sealed_snapshot'; end if;
 if TG_OP='DELETE' then return OLD; end if;
 return NEW;
end;
$$;
create trigger review_guard_snapshot before update or delete
on public.market_price_snapshots for each row
execute function pricing_atomic_review.guard_snapshot_mutation();

-- Staged snapshots/evidence are unselected until this transaction succeeds.
-- p_expected_revision=NULL means the caller observed NO cache row, never
-- "ignore the revision". Caller must have retained the original claim lease.
-- This is transport integrity only: persisted evidence is NOT independent
-- paid-price/printing proof. Do not connect to a live collector yet.
create function pricing_atomic_review.commit_au_snapshot(
 p_job uuid, p_attempt integer, p_worker text, p_locked_at timestamptz,
 p_key uuid, p_snapshot uuid, p_expected_revision timestamptz,
 p_stale_after timestamptz
) returns jsonb
language plpgsql security invoker
set search_path = pg_catalog, public, pricing_atomic_review
as $$
declare
 j public.market_price_refresh_jobs%rowtype;
 k public.market_price_keys%rowtype;
 s public.market_price_snapshots%rowtype;
 c public.market_price_cache%rowtype;
 r pricing_atomic_review.receipts%rowtype;
 n bigint;
 distinct_urls bigint;
 bad bigint;
 rev timestamptz;
begin
 if p_job is null or p_key is null or p_snapshot is null or p_attempt is null
    or p_attempt < 1 or nullif(btrim(p_worker),'') is null or p_locked_at is null then
   raise exception 'lease_required';
 end if;
 select * into j from public.market_price_refresh_jobs where id=p_job for update;
 if not found then raise exception 'job_missing'; end if;
 select * into r from pricing_atomic_review.receipts where job_id=p_job;
 if found then
   if r.attempt is distinct from p_attempt or r.worker is distinct from p_worker
      or r.locked_at is distinct from p_locked_at or r.snapshot_id is distinct from p_snapshot
      or r.price_key_id is distinct from p_key
      or r.expected_revision is distinct from p_expected_revision
      or r.requested_stale_after is distinct from p_stale_after
      or j.status is distinct from 'completed'
      or j.created_snapshot_id is distinct from p_snapshot then
      raise exception 'receipt_identity_conflict';
   end if;
   return to_jsonb(r)||jsonb_build_object('replayed',true);
 end if;
 if j.status is distinct from 'running' or j.price_key_id is distinct from p_key
    or j.attempt_count is distinct from p_attempt or j.worker_id is distinct from p_worker
    or j.locked_at is distinct from p_locked_at then raise exception 'lease_conflict'; end if;
 select * into k from public.market_price_keys where id=p_key for update;
 if not found or lower(k.game) is distinct from 'pokemon' or lower(k.market_country) is distinct from 'au'
    or lower(k.currency) is distinct from 'aud' then raise exception 'scope_conflict'; end if;
 select * into c from public.market_price_cache where price_key_id=p_key for update;
 if found then
   if p_expected_revision is null or c.updated_at is distinct from p_expected_revision then
     raise exception 'cache_revision_conflict';
   end if;
 else
   if p_expected_revision is not null then raise exception 'cache_revision_conflict'; end if;
 end if;
 select * into s from public.market_price_snapshots where id=p_snapshot for update;
 if not found or s.price_key_id is distinct from p_key or s.provider is distinct from 'ebay_browser'
    or s.marketplace is distinct from 'EBAY_AU' or s.recommended_price is null
    or s.recommended_price::text in ('NaN','Infinity','-Infinity')
    or s.recommended_price<=0 or s.included_count is null or s.included_count<1 or s.sample_size is distinct from s.included_count
    or s.confidence is null or s.confidence not in ('low','medium','high')
    or s.created_at is null or s.created_at<p_locked_at then raise exception 'snapshot_conflict'; end if;
 if exists(select 1 from public.market_price_refresh_jobs q where q.created_snapshot_id=p_snapshot
           and q.id<>p_job and q.status='completed') then raise exception 'snapshot_already_used'; end if;
 -- Lock included staged rows against updates while validating. This does not
 -- prevent an uncoordinated writer inserting additional evidence later;
 -- staged evidence immutability must be enforced before rollout.
 perform e.id from public.market_sold_listing_evidence e
 where e.snapshot_id=p_snapshot for update;
 select count(*),count(distinct e.listing_url),
 count(*) filter(where e.price_key_id is distinct from p_key
    or e.provider is distinct from 'ebay_browser' or e.marketplace is distinct from 'EBAY_AU'
    or upper(coalesce(e.currency,''))<>'AUD' or e.sold_date is null
    or e.sold_date>s.created_at or e.sold_price is null or e.sold_price<=0
    or e.sold_price::text in ('NaN','Infinity','-Infinity')
    or coalesce(e.listing_url,'') !~ '^https://www\.ebay\.com\.au/itm/[0-9]{9,15}$'
    or coalesce(e.raw_json->>'displayAmountOnly','false')='true'
    or coalesce(e.raw_json->>'candidateSource','')='.srp-results li.su-item-card'
    or coalesce(e.raw_json->>'titleSource','')='su-item-card__title')
 into n,distinct_urls,bad
 from public.market_sold_listing_evidence e
 where e.snapshot_id=p_snapshot and e.included_in_estimate;
 if n<>s.included_count or distinct_urls<>n or bad<>0 then
   raise exception 'evidence_conflict';
 end if;
 rev=clock_timestamp();
 if p_stale_after is null or p_stale_after<=rev then raise exception 'freshness_invalid'; end if;
 if c.id is null then
   insert into public.market_price_cache
   (price_key_id,current_market_price,recommended_price,median_price,low_price,average_price,high_price,
    sample_size,confidence,provider,marketplace,market_country,currency,latest_snapshot_id,
    last_updated_at,stale_after,next_refresh_due_at,refresh_status,last_error_message,updated_at)
   values(p_key,s.recommended_price,s.recommended_price,s.median_price,s.low_price,s.average_price,s.high_price,
     s.sample_size,s.confidence,s.provider,s.marketplace,'AU','AUD',p_snapshot,rev,p_stale_after,p_stale_after,'completed',null,rev)
   returning * into c;
 else
   update public.market_price_cache set
     current_market_price=s.recommended_price,recommended_price=s.recommended_price,
     median_price=s.median_price,low_price=s.low_price,average_price=s.average_price,high_price=s.high_price,
     sample_size=s.sample_size,confidence=s.confidence,provider=s.provider,marketplace=s.marketplace,
     market_country='AU',currency='AUD',latest_snapshot_id=p_snapshot,last_updated_at=rev,
     stale_after=p_stale_after,next_refresh_due_at=p_stale_after,refresh_status='completed',
     last_error_message=null,updated_at=rev
   where id=c.id and updated_at=p_expected_revision returning * into c;
   if not found then raise exception 'cache_revision_conflict'; end if;
 end if;
 update public.market_price_refresh_jobs set status='completed',created_snapshot_id=p_snapshot,
   completed_at=rev,error_message=null,worker_id=null,locked_at=null,updated_at=rev
 where id=p_job and status='running' and attempt_count=p_attempt
   and worker_id=p_worker and locked_at=p_locked_at;
 if not found then raise exception 'lease_conflict'; end if;
 insert into pricing_atomic_review.receipts values(p_job,p_attempt,p_worker,p_locked_at,p_snapshot,p_key,c.id,rev,p_expected_revision,p_stale_after)
 returning * into r;
 return to_jsonb(r)||jsonb_build_object('replayed',false);
end;
$$;
revoke all on function pricing_atomic_review.commit_au_snapshot(uuid,integer,text,timestamptz,uuid,uuid,timestamptz,timestamptz) from public,anon,authenticated;
grant execute on function pricing_atomic_review.commit_au_snapshot(uuid,integer,text,timestamptz,uuid,uuid,timestamptz,timestamptz) to service_role;
