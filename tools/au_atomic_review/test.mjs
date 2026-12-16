// Offline synthetic PostgreSQL (PGlite 0.3.16). Never connect to production.
import {PGlite} from '@electric-sql/pglite';
import {readFile} from 'node:fs/promises';
import assert from 'node:assert/strict';
const db=new PGlite();
const schema=await readFile(new URL('./fixture.sql',import.meta.url),'utf8');
await db.exec(schema);
await db.exec(await readFile(new URL('./atomic.sql',import.meta.url),'utf8'));
const key='00000000-0000-0000-0000-000000000001',job='00000000-0000-0000-0000-000000000002',snap='00000000-0000-0000-0000-000000000003';
const lease='2026-01-01T00:00:00Z',revision='2026-01-02T00:00:00Z',due='2099-01-01T00:00:00Z';
let passes=0;
async function seed(existing=true){
 await db.exec('truncate pricing_atomic_review.receipts,market_sold_listing_evidence,market_price_refresh_jobs,market_price_cache,market_price_snapshots,market_price_keys');
 await db.query("insert into market_price_keys values($1,'pokemon','au','aud')",[key]);
 await db.query("insert into market_price_refresh_jobs(id,price_key_id,status,attempt_count,worker_id,locked_at) values($1,$2,'running',1,'worker-a',$3)",[job,key,lease]);
 await db.query("insert into market_price_snapshots(id,price_key_id,provider,marketplace,recommended_price,sample_size,included_count,confidence,created_at) values($1,$2,'ebay_browser','EBAY_AU',21,2,2,'medium',$3)",[snap,key,revision]);
 for(let i=0;i<2;i++)await db.query("insert into market_sold_listing_evidence(price_key_id,snapshot_id,provider,marketplace,currency,sold_date,sold_price,listing_url,included_in_estimate) values($1,$2,'ebay_browser','EBAY_AU','AUD',$3,21,$4,true)",[key,snap,lease,'https://www.ebay.com.au/itm/12345678901'+i]);
 if(existing)await db.query("insert into market_price_cache(price_key_id,current_market_price,recommended_price,updated_at,reference_price) values($1,10,10,$2,7)",[key,revision]);
}
async function commit(overrides={}){
 const args={job,attempt:1,worker:'worker-a',lease,key,snap,revision,due,...overrides};
 const r=await db.query('select pricing_atomic_review.commit_au_snapshot($1,$2,$3,$4,$5,$6,$7,$8) as receipt',Object.values(args));
 return r.rows[0].receipt;
}
async function row(){return (await db.query('select * from market_price_cache')).rows[0]}
async function expectFail(name,fn,pattern){await assert.rejects(fn,pattern);console.log('PASS '+name);passes++;}
await seed();let receipt=await commit();assert.equal(receipt.replayed,false);assert.equal(Number((await row()).current_market_price),21);assert.equal(Number((await row()).reference_price),7);assert.equal((await db.query('select status from market_price_refresh_jobs')).rows[0].status,'completed');console.log('PASS atomic existing');passes++;
await db.exec("update market_price_cache set current_market_price=99,updated_at=clock_timestamp()");let before=await row();assert.equal((await commit()).replayed,true);assert.deepEqual(await row(),before);console.log('PASS idempotent retry preserves newer cache');passes++;
await expectFail('sealed evidence update',()=>db.exec("update market_sold_listing_evidence set sold_price=1"),/sealed_evidence/);
await expectFail('sealed evidence delete',()=>db.exec("delete from market_sold_listing_evidence"),/sealed_evidence/);
await expectFail('sealed evidence insert',()=>db.exec("insert into market_sold_listing_evidence(price_key_id,snapshot_id,provider,marketplace,currency,sold_date,sold_price,listing_url,included_in_estimate) select price_key_id,snapshot_id,provider,marketplace,currency,sold_date,sold_price,'https://www.ebay.com.au/itm/999999999999',true from market_sold_listing_evidence limit 1"),/sealed_evidence/);
await expectFail('sealed snapshot update',()=>db.exec("update market_price_snapshots set recommended_price=1"),/sealed_snapshot/);
await expectFail('sealed snapshot delete',()=>db.exec("delete from market_price_snapshots"),/sealed_snapshot/);
assert.deepEqual(await row(),before);
await expectFail('retry different lease',()=>commit({attempt:2}),/receipt_identity_conflict/);
await expectFail('retry different original revision',()=>commit({revision:lease}),/receipt_identity_conflict/);
await expectFail('retry different freshness request',()=>commit({due:'2098-01-01T00:00:00Z'}),/receipt_identity_conflict/);
assert.deepEqual(await row(),before);
await seed(false);await commit({revision:null});assert.equal((await commit({revision:null})).replayed,true);
await expectFail('retry first insert with nonnull revision',()=>commit(),/receipt_identity_conflict/);
await seed(false);await commit({revision:null});assert.equal(Number((await row()).current_market_price),21);console.log('PASS first insert');passes++;
await seed();before=await row();await expectFail('first insert conflict',()=>commit({revision:null}),/cache_revision_conflict/);assert.deepEqual(await row(),before);
await expectFail('stale revision',()=>commit({revision:lease}),/cache_revision_conflict/);assert.deepEqual(await row(),before);
await db.exec("update market_price_refresh_jobs set attempt_count=2,worker_id='worker-b'");await expectFail('reclaimed job',()=>commit(),/lease_conflict/);assert.deepEqual(await row(),before);
await seed();await expectFail('missing lease',()=>commit({worker:''}),/lease_required/);
await seed();await db.exec("update market_sold_listing_evidence set raw_json='{\"displayAmountOnly\":true}'");await expectFail('display-only hold',()=>commit(),/evidence_conflict/);
await seed();await db.exec("update market_sold_listing_evidence set listing_url='https://www.ebay.com.au/itm/123456789010'");await expectFail('duplicate listing',()=>commit(),/evidence_conflict/);
await seed();await db.exec("update market_sold_listing_evidence set currency='USD'");await expectFail('wrong currency',()=>commit(),/evidence_conflict/);
await seed();await db.exec("delete from market_sold_listing_evidence where id=(select id from market_sold_listing_evidence limit 1)");await expectFail('missing evidence',()=>commit(),/evidence_conflict/);
await seed();await db.exec("update market_price_snapshots set marketplace='EBAY_US'");await expectFail('wrong marketplace',()=>commit(),/snapshot_conflict/);
await seed();before=await row();
await db.exec("create function public.test_fail_finalize() returns trigger language plpgsql as $$begin raise exception 'synthetic finalize failure'; end;$$; create trigger test_fail before update on market_price_refresh_jobs for each row execute function public.test_fail_finalize()");
await expectFail('rollback after cache write',()=>commit(),/synthetic finalize failure/);assert.deepEqual(await row(),before);assert.equal((await db.query('select count(*) as n from pricing_atomic_review.receipts')).rows[0].n,0);assert.equal((await db.query('select status from market_price_refresh_jobs')).rows[0].status,'running');await db.exec('drop trigger test_fail on market_price_refresh_jobs; drop function public.test_fail_finalize()');
for(const role of ['anon','authenticated']){await db.exec('set role '+role);try{await expectFail(role+' denied',()=>commit(),/permission denied/)}finally{await db.exec('reset role')}}
await db.exec('set role service_role');try{await commit();console.log('PASS service role');passes++}finally{await db.exec('reset role')}
console.log('PASS_COUNT='+passes);await db.close();
