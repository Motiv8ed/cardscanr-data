-- Review-only extension. Install after atomic.sql in an isolated database.
-- A sparse or failed check is never a successful price update.
create table pricing_atomic_review.check_receipts (
 job_id uuid primary key,
 attempt integer not null,
 worker text not null,
 locked_at timestamptz not null,
 price_key_id uuid not null,
 outcome text not null check(outcome in ('sparse','failed')),
 reason text not null,
 expected_revision timestamptz,
 cache_id uuid,
 committed_at timestamptz not null,
 next_due timestamptz not null
);
revoke all on pricing_atomic_review.check_receipts from public,anon,authenticated;
grant select,insert on pricing_atomic_review.check_receipts to service_role;

create function pricing_atomic_review.finalize_au_check(
 p_job uuid,p_attempt integer,p_worker text,p_locked_at timestamptz,
 p_key uuid,p_expected_revision timestamptz,p_outcome text,p_reason text,
 p_next_due timestamptz
) returns jsonb
language plpgsql security invoker
set search_path=pg_catalog,public,pricing_atomic_review
as $$
declare
 j public.market_price_refresh_jobs%rowtype;
 k public.market_price_keys%rowtype;
 c public.market_price_cache%rowtype;
 r pricing_atomic_review.check_receipts%rowtype;
 rev timestamptz;
 reason text;
 terminal_status text;
begin
 if p_job is null or p_key is null or p_attempt is null or p_attempt<1
    or nullif(btrim(p_worker),'') is null or p_locked_at is null then
   raise exception 'lease_required';
 end if;
 if p_outcome is null or p_outcome not in ('sparse','failed')
    or nullif(btrim(p_reason),'') is null or length(p_reason)>1000
    or p_next_due is null then raise exception 'check_input_invalid'; end if;
 reason=p_reason;
 terminal_status=case when p_outcome='sparse' then 'cancelled' else 'failed' end;
 select * into j from public.market_price_refresh_jobs where id=p_job for update;
 if not found then raise exception 'job_missing'; end if;
 if exists(select 1 from pricing_atomic_review.receipts where job_id=p_job) then
   raise exception 'successful_receipt_exists';
 end if;
 select * into r from pricing_atomic_review.check_receipts where job_id=p_job;
 if found then
   if r.attempt is distinct from p_attempt or r.worker is distinct from p_worker
      or r.locked_at is distinct from p_locked_at or r.price_key_id is distinct from p_key
      or r.outcome is distinct from p_outcome or r.reason is distinct from reason
      or r.expected_revision is distinct from p_expected_revision or r.next_due is distinct from p_next_due
      or j.status is distinct from terminal_status or j.created_snapshot_id is not null then
     raise exception 'check_receipt_conflict';
   end if;
   return to_jsonb(r)||jsonb_build_object('replayed',true);
 end if;
 if j.status is distinct from 'running' or j.price_key_id is distinct from p_key
    or j.attempt_count is distinct from p_attempt or j.worker_id is distinct from p_worker
    or j.locked_at is distinct from p_locked_at or j.created_snapshot_id is not null then
   raise exception 'lease_conflict';
 end if;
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
 rev=clock_timestamp();
 if p_next_due<=rev then raise exception 'next_due_invalid'; end if;
 if c.id is not null then
   -- Do not update any selected price, provenance, confidence or successful
   -- freshness. Check status is bookkeeping only, not a success receipt.
   update public.market_price_cache set
     refresh_status=case when p_outcome='sparse' then 'completed' else 'failed' end,
     last_error_message=reason,next_refresh_due_at=p_next_due,updated_at=rev
   where id=c.id and updated_at=p_expected_revision returning * into c;
   if not found then raise exception 'cache_revision_conflict'; end if;
 end if;
 -- No cache row is created if the original observation was absent.
 update public.market_price_refresh_jobs set status=terminal_status,
   completed_at=rev,error_message=reason,worker_id=null,locked_at=null,updated_at=rev
 where id=p_job and status='running' and attempt_count=p_attempt
   and worker_id=p_worker and locked_at=p_locked_at;
 if not found then raise exception 'lease_conflict'; end if;
 insert into pricing_atomic_review.check_receipts
 values(p_job,p_attempt,p_worker,p_locked_at,p_key,p_outcome,reason,p_expected_revision,c.id,rev,p_next_due)
 returning * into r;
 return to_jsonb(r)||jsonb_build_object('replayed',false);
end;
$$;
revoke all on function pricing_atomic_review.finalize_au_check(uuid,integer,text,timestamptz,uuid,timestamptz,text,text,timestamptz) from public,anon,authenticated;
grant execute on function pricing_atomic_review.finalize_au_check(uuid,integer,text,timestamptz,uuid,timestamptz,text,text,timestamptz) to service_role;
