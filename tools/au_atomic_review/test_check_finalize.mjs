// Offline PGlite 0.3.16; synthetic records only.
import {PGlite} from '@electric-sql/pglite';
import {readFile} from 'node:fs/promises';
import assert from 'node:assert/strict';
const db=new PGlite();
for(const f of ['fixture.sql','atomic.sql','check_finalize.sql'])await db.exec(await readFile(new URL(f,import.meta.url),'utf8'));
const key='00000000-0000-0000-0000-000000000001',job='00000000-0000-0000-0000-000000000002',snap='00000000-0000-0000-0000-000000000003';
const lease='2026-01-01T00:00:00Z',revision='2026-01-02T00:00:00Z',due='2099-01-01T00:00:00Z';
let passes=0;
const pass=n=>{console.log('PASS '+n);passes++};
async function seed(existing=true){
 await db.exec('truncate pricing_atomic_review.check_receipts,pricing_atomic_review.receipts,market_sold_listing_evidence,market_price_refresh_jobs,market_price_cache,market_price_snapshots,market_price_keys');
 await db.query("insert into market_price_keys values($1,'pokemon','au','aud')",[key]);
 await db.query("insert into market_price_refresh_jobs(id,price_key_id,status,attempt_count,worker_id,locked_at) values($1,$2,'running',1,'worker-a',$3)",[job,key,lease]);
 await db.query("insert into market_price_snapshots(id,price_key_id,provider,marketplace,recommended_price,sample_size,included_count,confidence,created_at) values($1,$2,'ebay_browser','EBAY_AU',21,2,2,'medium',$3)",[snap,key,revision]);
 for(let i=0;i<2;i++)await db.query("insert into market_sold_listing_evidence(price_key_id,snapshot_id,provider,marketplace,currency,sold_date,sold_price,listing_url,included_in_estimate) values($1,$2,'ebay_browser','EBAY_AU','AUD',$3,21,$4,true)",[key,snap,lease,'https://www.ebay.com.au/itm/12345678901'+i]);
 if(existing)await db.query("insert into market_price_cache(price_key_id,current_market_price,recommended_price,updated_at,reference_price,last_updated_at,stale_after,latest_snapshot_id,confidence,sample_size) values($1,10,10,$2,7,$2,$3,$4,'medium',5)",[key,revision,due,snap]);
}
async function finish(overrides={}){
 const a={job,attempt:1,worker:'worker-a',lease,key,revision,outcome:'sparse',reason:'no exact evidence',due,...overrides};
 return (await db.query('select pricing_atomic_review.finalize_au_check($1,$2,$3,$4,$5,$6,$7,$8,$9) as receipt',Object.values(a))).rows[0].receipt;
}
const state=async()=>{const tables=['market_price_cache','market_price_refresh_jobs','pricing_atomic_review.check_receipts','pricing_atomic_review.receipts'];return Promise.all(tables.map(async t=>(await db.query('select to_jsonb(x) as row from '+t+' x')).rows.map(r=>r.row)))};
async function reject(name,overrides,pattern){const before=await state();await assert.rejects(()=>finish(overrides),pattern);assert.deepEqual(await state(),before);pass(name)}
for(const outcome of ['sparse','failed']){
 await seed();const before=await state();const r=await finish({outcome});const after=await state();
 assert.equal(r.replayed,false);assert.equal(after[1][0].status,outcome==='sparse'?'cancelled':'failed');
 for(const [k,v] of Object.entries(before[0][0]))if(!['refresh_status','last_error_message','next_refresh_due_at','updated_at'].includes(k))assert.deepEqual(after[0][0][k],v,k);
 assert.equal(after[3].length,0);assert.equal(after[2].length,1);pass(outcome+' retains price provenance');
 await db.exec("update market_price_cache set current_market_price=99,updated_at=clock_timestamp()+interval '1 second'");
 const newer=await state();assert.equal((await finish({outcome})).replayed,true);assert.deepEqual(await state(),newer);pass(outcome+' replay preserves newer cache');
}
for(const outcome of ['sparse','failed']){
 await seed(false);const r=await finish({revision:null,outcome});const s=await state();assert.equal(r.cache_id,null);assert.equal(s[0].length,0);assert.equal(s[3].length,0);pass(outcome+' absent cache not inserted');
}
await seed();await reject('stale revision',{revision:lease},/cache_revision_conflict/);
await reject('unexpected cache',{revision:null},/cache_revision_conflict/);
await seed(false);await reject('deleted cache',{},/cache_revision_conflict/);
await seed();await db.exec("update market_price_refresh_jobs set attempt_count=2,worker_id='worker-b'");await reject('reclaimed worker',{},/lease_conflict/);
await seed();await reject('missing lease',{worker:''},/lease_required/);
await reject('invalid outcome',{outcome:'completed'},/check_input_invalid/);
await reject('past due',{due:lease},/next_due_invalid/);
await seed();await finish();await reject('replay outcome mismatch',{outcome:'failed'},/check_receipt_conflict/);
await reject('replay reason mismatch',{reason:'different'},/check_receipt_conflict/);
await seed();await db.query('select pricing_atomic_review.commit_au_snapshot($1,$2,$3,$4,$5,$6,$7,$8)',[job,1,'worker-a',lease,key,snap,revision,due]);await reject('successful receipt cannot be failed',{},/successful_receipt_exists/);
await seed();await db.exec("create function public.test_fail_finalize() returns trigger language plpgsql as $$begin raise exception 'synthetic finalize failure'; end;$$; create trigger test_fail before update on market_price_refresh_jobs for each row execute function public.test_fail_finalize()");
await reject('rollback on job failure',{},/synthetic finalize failure/);
await db.exec('drop trigger test_fail on market_price_refresh_jobs;drop function public.test_fail_finalize()');
for(const role of ['anon','authenticated']){await db.exec('set role '+role);try{await assert.rejects(()=>finish(),/permission denied/);pass(role+' denied')}finally{await db.exec('reset role')}}
await db.exec('set role service_role');try{await finish();pass('service role allowed')}finally{await db.exec('reset role')}
console.log('PASS_COUNT='+passes);await db.close();
