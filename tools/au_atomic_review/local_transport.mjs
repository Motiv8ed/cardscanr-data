// Test-only local stdio transport. Fixed synthetic data, no network or live database.
import { PGlite } from '@electric-sql/pglite';
import { readFile } from 'node:fs/promises';
import { createInterface } from 'node:readline';
const db = new PGlite();
const key='00000000-0000-0000-0000-000000000001';
const job='00000000-0000-0000-0000-000000000002';
const snap='00000000-0000-0000-0000-000000000003';
const lease='2026-01-01T00:00:00Z', revision='2026-01-02T00:00:00Z';
await db.exec(await readFile(new URL('./fixture.sql',import.meta.url),'utf8'));
await db.exec(await readFile(new URL('./atomic.sql',import.meta.url),'utf8'));
await db.exec(await readFile(new URL('./check_finalize.sql',import.meta.url),'utf8'));
const checkArgs=['p_job','p_attempt','p_worker','p_locked_at','p_key','p_expected_revision','p_outcome','p_reason','p_next_due'];
const args=['p_job','p_attempt','p_worker','p_locked_at','p_key','p_snapshot','p_expected_revision','p_stale_after'];
async function state(){
  const read=async table=>(await db.query('select to_jsonb(t) as row from '+table+' t')).rows.map(r=>r.row);
  return {cache:await read('market_price_cache'),jobs:await read('market_price_refresh_jobs'),receipts:await read('pricing_atomic_review.receipts'),check_receipts:await read('pricing_atomic_review.check_receipts')};
}
async function seed(existing){
  await db.exec('truncate pricing_atomic_review.check_receipts,pricing_atomic_review.receipts,market_sold_listing_evidence,market_price_refresh_jobs,market_price_cache,market_price_snapshots,market_price_keys');
  await db.query("insert into market_price_keys values($1,'pokemon','au','aud')",[key]);
  await db.query("insert into market_price_refresh_jobs(id,price_key_id,status,attempt_count,worker_id,locked_at) values($1,$2,'running',1,'worker-a',$3)",[job,key,lease]);
  await db.query("insert into market_price_snapshots(id,price_key_id,provider,marketplace,recommended_price,sample_size,included_count,confidence,created_at) values($1,$2,'ebay_browser','EBAY_AU',21,2,2,'medium',$3)",[snap,key,revision]);
  for(let i=0;i<2;i++)await db.query("insert into market_sold_listing_evidence(price_key_id,snapshot_id,provider,marketplace,currency,sold_date,sold_price,listing_url,included_in_estimate) values($1,$2,'ebay_browser','EBAY_AU','AUD',$3,21,$4,true)",[key,snap,lease,'https://www.ebay.com.au/itm/12345678901'+i]);
  if(existing)await db.query("insert into market_price_cache(price_key_id,current_market_price,recommended_price,updated_at,reference_price) values($1,10,10,$2,7)",[key,revision]);
  return state();
}
async function command(msg){
  switch(msg.op){
    case 'seed':return seed(msg.existing===true);
    case 'state':return state();
    case 'newer_cache':
      await db.exec("update market_price_cache set current_market_price=99,updated_at=clock_timestamp()+interval '1 second'");
      return state();
    case 'reclaim':
      await db.exec("update market_price_refresh_jobs set attempt_count=2,worker_id='worker-b',locked_at=clock_timestamp()");
      return state();
    case 'display_only':
      await db.exec("update market_sold_listing_evidence set raw_json='{\"displayAmountOnly\":true}'");
      return state();
    case 'fail_finalize':
      await db.exec("create function public.test_fail_finalize() returns trigger language plpgsql as $$begin raise exception 'synthetic finalize failure'; end;$$; create trigger test_fail before update on market_price_refresh_jobs for each row execute function public.test_fail_finalize()");
      return true;
    case 'check':{
      if(!msg.params || Object.keys(msg.params).length!==checkArgs.length || checkArgs.some(k=>!Object.hasOwn(msg.params,k)))throw Error('invalid check parameter shape');
      await db.exec('set role service_role');
      try{
        const r=await db.query('select pricing_atomic_review.finalize_au_check($1,$2,$3,$4,$5,$6,$7,$8,$9) as receipt',checkArgs.map(k=>msg.params[k]));
        return r.rows[0].receipt;
      }finally{await db.exec('reset role')}
    }
    case 'commit':{
      if(!msg.params || Object.keys(msg.params).length!==args.length || args.some(k=>!Object.hasOwn(msg.params,k)))throw Error('invalid parameter shape');
      await db.exec('set role service_role');
      try{
        const r=await db.query('select pricing_atomic_review.commit_au_snapshot($1,$2,$3,$4,$5,$6,$7,$8) as receipt',args.map(k=>msg.params[k]));
        return r.rows[0].receipt;
      }finally{await db.exec('reset role')}
    }
    default:throw Error('unknown operation');
  }
}
process.stdout.write(JSON.stringify({ready:true})+'\n');
const input=createInterface({input:process.stdin,crlfDelay:Infinity});
try{
  for await(const line of input){
    try{const result=await command(JSON.parse(line));process.stdout.write(JSON.stringify({ok:true,result})+'\n')}
    catch(err){process.stdout.write(JSON.stringify({ok:false,error:String(err.message)})+'\n')}
  }
}finally{await db.close()}
