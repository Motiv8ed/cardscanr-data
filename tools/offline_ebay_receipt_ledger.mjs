/** Offline fixture prototype; no I/O. Not production instrumentation.
 * Run: node --input-type=module -e "import {selfTest} from './tools/offline_ebay_receipt_ledger.mjs'; console.log(selfTest())"
 * Inject only a sealed, complete, immutable read-only export. An equal token is
 * necessary, not proof of trusted or complete source history. Fail closed on
 * missing exact relationships. approvedExactSoldSingle and completionProven
 * are normalized fixture inputs, not fields from live infrastructure. Do not
 * infer them from completed status, included comps or permissive match flags.
 */
import {createHash} from "node:crypto";
const fields=["setCode","fullNumber","language","variant","condition","physicalPrintingId"];
const validText=x=>typeof x==="string"&&x.trim()===x&&x.length>0;
const validIdentity=x=>!!x&&fields.every(f=>validText(x[f])&&!["unknown","unreviewed","raw","unspecified"].includes(x[f].toLowerCase()));
const sameIdentity=(a,b)=>validIdentity(a)&&validIdentity(b)&&fields.every(f=>a[f]===b[f]);
const validListing=(id,url)=>validText(id)&&/^\d{9,15}$/.test(id)&&typeof url==="string"&&url==="https://www.ebay.com.au/itm/"+id;
// Production persists ebay-<item_id>; never infer a sale or identity from a URL.
export function normalizePersistedAuListing(row){
 const raw=row?.raw_json, id=raw?.item_id, url=row?.listing_url;
 if(!validListing(id,url)||raw.sourceListingId!=="ebay-"+id||raw.normalized_listing_url!==url)return null;
 return {sourceListingId:id,listingUrl:url};
}
const canonical=x=>Array.isArray(x)?"["+x.map(canonical).join(",")+"]":x!==null&&typeof x==="object"?"{"+Object.keys(x).sort().map(k=>JSON.stringify(k)+":"+canonical(x[k])).join(",")+"}":JSON.stringify(x);
const digest=x=>createHash("sha256").update(canonical(x)).digest("hex");
const order=(a,b)=>a.at-b.at||(a.id<b.id?-1:a.id>b.id?1:0);
const windowRows=(rows,from,to)=>rows.filter(x=>(from===undefined||x.at>=from)&&(to===undefined||x.at<to)).sort(order);
// expectedManifest must come from an independently trusted, immutable export
// control channel, never from the page reader. Hashes bind content, not provenance.
function orderedPageReader(read, {snapshotToken, expectedManifest, limit=200, maxPages=5000}) {
 if(!snapshotToken || expectedManifest?.snapshotToken!==snapshotToken || !Number.isSafeInteger(limit)||limit<1||!Number.isSafeInteger(maxPages)||maxPages<1)throw Error("missing stable export identity");
 return function collect(table, {from,to}={}) {
  let cursor=null, seen=new Set(), rows=[];
  for(let n=0;n<maxPages;n++){
   const p=read({table,snapshotToken,from,to,after:cursor,limit});
   if(!p || p.snapshotToken!==snapshotToken || !Array.isArray(p.rows) || p.rows.length>limit || typeof p.hasMore!=="boolean")throw Error("incomplete or unstable export:"+table);
   if(p.hasMore&&!p.rows.length)throw Error("empty continuing page:"+table);
   for(const r of p.rows){
    if(typeof r.id!=="string"||!r.id||!Number.isSafeInteger(r.at)||r.at<0||seen.has(r.id)||cursor&&(r.at<cursor.at||r.at===cursor.at&&r.id<=cursor.id))throw Error("invalid sorted cursor:"+table);
    if(from!==undefined&&r.at<from||to!==undefined&&r.at>=to)throw Error("page escapes window:"+table);
    seen.add(r.id); rows.push(r);cursor={at:r.at,id:r.id};
   }
   if(!p.hasMore){
    const m=expectedManifest.tables?.[table];
    if(!m||m.from!==(from??null)||m.to!==(to??null)||m.count!==rows.length||m.sha256!==digest(rows))throw Error("incomplete or altered sealed export:"+table);
    return rows;
   }
  }
  throw Error("incomplete export page cap:"+table);
 }
}
export function adapt(read, cfg) {
 const {start,end,snapshotToken}=cfg;
 if(!Number.isSafeInteger(start)||start<0||!Number.isSafeInteger(end)||start>=end)throw Error("bad report window");
 const collect=orderedPageReader(read,cfg);
 const finished=collect("completed_jobs",{from:start,to:end});
 const receipt=collect("receipts",{to:end});
 const marker=collect("submission_events",{to:end});
 const capture=collect("captures",{to:end});
 const snapshots=collect("snapshots",{to:end});
 const comps=collect("evidence",{to:end});
 const keys=collect("price_keys",{to:end});
 const readbacks=collect("cache_readbacks",{to:end});
 const ownership=collect("owned_keys",{to:end});
 const idx=(rr,id)=>{let m=new Map;for(let r of rr){let k=r[id];if(!k)continue;m.set(k,m.has(k)?null:r)}return m};
 const rm=idx(receipt,"jobId"), em=idx(marker,"attemptId"), cm=idx(capture,"attemptId"), sm=idx(snapshots,"id");
 const km=idx(keys,"id"), bm=idx(readbacks,"jobId");
 const bySnap=new Map, prior=new Map, refreshed=new Set, hourly=new Map, rejected=Object.create(null), accepted=[], attempts=new Set(), captures=new Set();
 const allSubmissions=marker.filter(x=>x.at>=start&&x.event==="SEARCH_SUBMISSION_STARTED");
 if(allSubmissions.some(x=>!validText(x.attemptId)||!em.get(x.attemptId)))throw Error("ambiguous submission history");
 for(const x of marker)if(x.at>=start&&x.event==="SEARCH_SUBMISSION_STARTED"&&x.market==="AU"&&x.currency==="AUD"&&em.get(x.attemptId))attempts.add(x.attemptId);
 for(const x of capture)if(x.at>=start&&x.authoritative&&x.soldVerified&&attempts.has(x.attemptId)&&cm.get(x.attemptId)&&em.get(x.attemptId)?.priceKeyId===x.priceKeyId)captures.add(x.attemptId);
 for(const e of comps)if(e.included_in_estimate===true){let a=bySnap.get(e.snapshot_id)??[];a.push(e);bySnap.set(e.snapshot_id,a);}
 const established = (s, e) => e.snapshot_id===s.id&&e.price_key_id===s.price_key_id&&e.provider==="ebay_browser"&&e.currency==="AUD"&&Number.isSafeInteger(e.raw_json?.soldAt)&&e.raw_json.soldAt>=0&&e.raw_json.soldAt<=s.at&&e.at<=s.at&&validListing(e.raw_json?.sourceListingId,e.raw_json?.listingUrl)&&sameIdentity(km.get(s.price_key_id)?.identity,e.raw_json?.identity)&&km.get(s.price_key_id)?.marketCountry==="AU"&&km.get(s.price_key_id)?.currency==="AUD"&&e.raw_json?.approvedExactSoldSingle===true&&e.raw_json?.marketCountry==="AU"&&typeof e.sold_price==="number"&&Number.isFinite(e.sold_price)&&e.sold_price>0;
 for(const s of snapshots)if(s.at<start&&s.provider==="ebay_browser"&&s.marketCountry==="AU"&&s.currency==="AUD"&&s.completionProven===true){let ids=prior.get(s.price_key_id)??new Set;for(const e of bySnap.get(s.id)??[])if(established(s,e))ids.add(e.raw_json.sourceListingId);prior.set(s.price_key_id,ids);}
 // A single listing ID cannot support different price keys. Reject all
 // implicated receipts, including the first, rather than choosing by job order.
 const listingKeys=new Map();
 for(const s of snapshots){
  if(s.provider!=="ebay_browser"||s.marketCountry!=="AU"||s.currency!=="AUD")continue;
  for(const e of bySnap.get(s.id)??[]){
   if(!established(s,e))continue;
   const id=e.raw_json.sourceListingId;
   if(!listingKeys.has(id))listingKeys.set(id,new Set());
   listingKeys.get(id).add(s.price_key_id);
  }
 }
 const countedSnapshots=new Set;
 for(const j of finished){
  let r=rm.get(j.id), e=em.get(r?.attemptId), c=cm.get(r?.attemptId), s=sm.get(j.created_snapshot_id), deny=k=>rejected[k]=(rejected[k]??0)+1;
  if(j.status!=="completed"||!s||!r||r.snapshotId!==j.created_snapshot_id||r.priceKeyId!==j.price_key_id||s.price_key_id!==j.price_key_id){deny("missing_exact_snapshot_receipt");continue;}
  if(!e||e.event!=="SEARCH_SUBMISSION_STARTED"||!c||!(e.at<=c.at&&c.at<=s.at&&s.at<=r.at&&r.at<=j.at)||e.priceKeyId!==j.price_key_id||c.priceKeyId!==j.price_key_id||c.jobId!==j.id||e.market!=="AU"||e.currency!=="AUD"||!c.authoritative||!c.soldVerified){deny("missing_current_sold_capture_trace");continue;}
  const b=bm.get(j.id);
  if(!b||b.cacheRowId!==r.cacheRowId||b.priceKeyId!==j.price_key_id||b.snapshotId!==s.id||b.at<s.at||b.at>r.at||b.provider!=="ebay_browser"||b.marketCountry!=="AU"||b.currency!=="AUD"||b.recommendedPrice!==s.recommended_price||b.verifiedSuccessFreshness!==s.at){deny("missing_durable_cache_readback");continue;}
  if(s.provider!=="ebay_browser"||s.marketCountry!=="AU"||s.currency!=="AUD"||r.marketCountry!=="AU"||r.sourceCurrency!=="AUD"||r.currency!=="AUD"||r.fallbackLevel!==0||r.evidenceType!=="completed_sale"||!r.cacheRowId||!["UPDATED_FROM_EBAY","UNCHANGED_FROM_EBAY"].includes(r.outcomeClass)||r.verifiedSuccessFreshness!==s.at||!(Number.isFinite(s.recommended_price)&&s.recommended_price>0)||r.recommendedPrice!==s.recommended_price||countedSnapshots.has(s.id)){deny("not_a_durable_au_ebay_write");continue;}
  const rows=bySnap.get(s.id)??[], ids=new Set(rows.map(e=>e.raw_json?.sourceListingId)), prev=prior.get(j.price_key_id)??new Set;
  if(!rows.length||ids.size!==rows.length||s.included_count!==rows.length||r.includedCount!==rows.length||!rows.every(x=>established(s,x))||![...ids].some(id=>!prev.has(id))){deny("unqualified_or_replayed_evidence");continue;}
  if([...ids].some(id=>listingKeys.get(id)?.size!==1)){deny("listing_shared_across_price_keys");continue;}
  countedSnapshots.add(s.id);for(const id of ids)prev.add(id);prior.set(j.price_key_id,prev);
  accepted.push({jobId:j.id,snapshotId:s.id,priceKeyId:j.price_key_id,committedAt:j.at,outcome:r.outcomeClass});
  const bucket=Math.floor((j.at-start)/3600000);
  if(!hourly.has(bucket))hourly.set(bucket,new Set());
  hourly.get(bucket).add(j.price_key_id);
  refreshed.add(j.price_key_id);
 }
 const byAccount=new Map();
 for(const o of ownership){
  if(!validText(o.accountRef)||!validText(o.ownedRef))throw Error("invalid ownership export");
  let a=byAccount.get(o.accountRef);
  if(!a){a={owned:new Set(),mapped:new Set(),refreshed:new Set()};byAccount.set(o.accountRef,a);}
  if(a.owned.has(o.ownedRef))throw Error("duplicate owned identity");
  a.owned.add(o.ownedRef);
  const k=km.get(o.priceKeyId);
  if(k&&k.marketCountry==="AU"&&k.currency==="AUD"&&sameIdentity(k.identity,o.identity)){
   a.mapped.add(o.ownedRef);
   if(refreshed.has(k.id))a.refreshed.add(o.ownedRef);
  }
 }
 return {searchSubmissions:attempts.size,allMarketSearchSubmissions:allSubmissions.length,verifiedCaptures:captures.size,durablePriceReceipts:accepted.length,distinctPriceKeys:refreshed.size,hours:Array.from({length:Math.ceil((end-start)/3600000)},(_,i)=>hourly.get(i)?.size??0),ownedCoverage:[...byAccount].map(([accountRef,a])=>({accountRef,owned:a.owned.size,mapped:a.mapped.size,refreshed:a.refreshed.size})),accepted,rejected};
}
function fixture(n=1){
 const data=Object.fromEntries(["completed_jobs","receipts","submission_events","captures","snapshots","evidence","price_keys","cache_readbacks","owned_keys"].map(x=>[x,[]]));
 for(let i=0;i<n;i++){
 const k=`k${i}`,id=String(i).padStart(5,"0"),s=`s${id}`,j=`j${id}`,a=`a${id}`;
 const identity={setCode:"set",fullNumber:id+"/3000",language:"en",variant:"reverse_holo",condition:"near_mint",physicalPrintingId:"printing"+id};
 const listingId=String(100000000000+i);
 data.price_keys.push({id:k,at:0,marketCountry:"AU",currency:"AUD",identity});
 data.cache_readbacks.push({id:"b"+id,at:4,jobId:j,priceKeyId:k,snapshotId:s,cacheRowId:"cache"+id,provider:"ebay_browser",marketCountry:"AU",currency:"AUD",recommendedPrice:10,verifiedSuccessFreshness:4});
 data.owned_keys.push({id:"o"+id,at:0,accountRef:"synthetic-dev",ownedRef:"owned"+id,priceKeyId:k,identity});
 data.completed_jobs.push({at:5,id:j,price_key_id:k,created_snapshot_id:s,status:"completed"});
 data.receipts.push({at:5,id:`r${id}`,jobId:j,attemptId:a,priceKeyId:k,snapshotId:s,marketCountry:"AU",sourceCurrency:"AUD",currency:"AUD",fallbackLevel:0,evidenceType:"completed_sale",cacheRowId:`cache${id}`,outcomeClass:"UPDATED_FROM_EBAY",verifiedSuccessFreshness:4,includedCount:1,recommendedPrice:10});
 data.submission_events.push({at:2,id:a,attemptId:a,market:"AU",currency:"AUD",priceKeyId:k,event:"SEARCH_SUBMISSION_STARTED"});
 data.captures.push({at:3,id:`c${id}`,attemptId:a,authoritative:true,soldVerified:true,jobId:j,priceKeyId:k});
 data.snapshots.push({at:4,id:s,price_key_id:k,provider:"ebay_browser",marketCountry:"AU",currency:"AUD",recommended_price:10,included_count:1});
 data.evidence.push({at:4,id:`e${id}`,snapshot_id:s,price_key_id:k,included_in_estimate:true,provider:"ebay_browser",currency:"AUD",sold_price:12,raw_json:{soldAt:1,sourceListingId:listingId,listingUrl:"https://www.ebay.com.au/itm/"+listingId,identity,approvedExactSoldSingle:true,marketCountry:"AU"}});
 }
 return data;
}
const reader=data=>q=>{let v=data[q.table].filter(x=>(q.from===undefined||x.at>=q.from)&&(q.to===undefined||x.at<q.to)&&(!q.after||x.at>q.after.at||x.at===q.after.at&&x.id>q.after.id)).sort((a,b)=>a.at-b.at||(a.id<b.id?-1:a.id>b.id?1:0));return {snapshotToken:q.snapshotToken,rows:v.slice(0,q.limit),hasMore:v.length>q.limit};}
;

function fixtureConfig(data,cfg){
 const tables=Object.fromEntries(Object.entries(data).map(([table,rows])=>{
 const from=table==="completed_jobs"?cfg.start:null,to=cfg.end;
 const selected=windowRows(rows,from??undefined,to);
 return [table,{from,to,count:selected.length,sha256:digest(selected)}];
 }));
 return {...cfg,expectedManifest:{snapshotToken:cfg.snapshotToken,tables}};
}
export function selfTest(){
 const cfg={start:1,end:99,snapshotToken:"sealed-fixture",limit:2};
 const cases=[];const check=(k,v)=>{if(!v)throw Error(k);cases.push(k)};
 const result=(n,mut)=>{const data=fixture(n);mut?.(data);return adapt(reader(data),fixtureConfig(data,cfg))};
 const large=fixture(2405);const scale=adapt(reader(large),fixtureConfig(large,{...cfg,limit:113}));
 check("2,405 tied timestamps paginated",scale.distinctPriceKeys===2405&&scale.verifiedCaptures===2405&&scale.searchSubmissions===2405);
 check("exact page size",result(4).distinctPriceKeys===4);
 check("no same-key fallback",result(1,x=>delete x.completed_jobs[0].created_snapshot_id).distinctPriceKeys===0);
 check("no marker",result(1,x=>x.submission_events=[]).distinctPriceKeys===0);
 check("no capture",result(1,x=>x.captures=[]).distinctPriceKeys===0);
 check("wrong capture job",result(1,x=>x.captures[0].jobId="other").distinctPriceKeys===0);
 check("wrong currency",result(1,x=>x.receipts[0].sourceCurrency="USD").distinctPriceKeys===0);
 check("no exact match",result(1,x=>x.evidence[0].raw_json.approvedExactSoldSingle=false).distinctPriceKeys===0);
 check("future sold date",result(1,x=>x.evidence[0].raw_json.soldAt=99).distinctPriceKeys===0);
 check("unchanged price with new sale",result(1,x=>x.receipts[0].outcomeClass="UNCHANGED_FROM_EBAY").distinctPriceKeys===1);
 check("old sale replay",result(1,x=>{let s=x.snapshots[0],e=x.evidence[0];x.snapshots.unshift({...s,id:"past",at:0,completionProven:true});x.evidence.unshift({...e,id:"p",snapshot_id:"past",at:0,raw_json:{...e.raw_json,soldAt:0}})}).distinctPriceKeys===0);
 const throws=(fn,msg)=>{try{fn();return false}catch(e){return String(e).includes(msg)}};
 const small=fixture(3),rd=reader(small),sealed=fixtureConfig(small,cfg);
 check("empty continuing page",throws(()=>adapt(q=>({...rd(q),rows:[],hasMore:true}),sealed),"empty continuing page"));
 check("changed seal",throws(()=>adapt(q=>({...rd(q),snapshotToken:"different"}),sealed),"unstable"));
 check("stale cursor",throws(()=>adapt(q=>rd({...q,after:null}),sealed),"invalid sorted cursor"));
 check("incomplete history on page limit",throws(()=>adapt(rd,{...sealed,maxPages:1}),"page cap"));
 check("late receipt rejected",result(1,x=>x.receipts[0].at=90).durablePriceReceipts===0);
 check("negative sold timestamp rejected",result(1,x=>x.evidence[0].raw_json.soldAt=-1).durablePriceReceipts===0);
 check("blank listing ID rejected",result(1,x=>x.evidence[0].raw_json.sourceListingId="   ").durablePriceReceipts===0);
 check("non-eBay link rejected",result(1,x=>x.evidence[0].raw_json.listingUrl="https://example.com/itm/100000000000").durablePriceReceipts===0);
 check("arbitrary cache row rejected",result(1,x=>x.receipts[0].cacheRowId="made-up").durablePriceReceipts===0);
 check("missing cache readback rejected",result(1,x=>x.cache_readbacks=[]).durablePriceReceipts===0);
 check("wrong variant rejected",result(1,x=>x.evidence[0].raw_json.identity={...x.evidence[0].raw_json.identity,variant:"holo"}).durablePriceReceipts===0);
 check("unknown condition rejected",result(1,x=>x.price_keys[0].identity={...x.price_keys[0].identity,condition:"unknown"}).durablePriceReceipts===0);
 check("missing identity rejected",result(1,x=>delete x.evidence[0].raw_json.identity).durablePriceReceipts===0);
 check("owned coverage counted",result(2).ownedCoverage[0].refreshed===2);
 check("unmapped ownership retained in denominator",result(1,x=>x.owned_keys[0].priceKeyId="missing").ownedCoverage[0].mapped===0);
 check("premature terminal rejected",throws(()=>adapt(q=>({...rd(q),hasMore:false}),sealed),"sealed export"));
 check("changed row content rejected",throws(()=>adapt(q=>{const p=rd(q);return q.table==="receipts"?{...p,rows:p.rows.map(x=>({...x,recommendedPrice:11}))}:p},sealed),"sealed export"));
 check("missing trusted manifest rejected",throws(()=>adapt(rd,cfg),"stable export"));
 const id="100000000000",url="https://www.ebay.com.au/itm/"+id;
 const row={listing_url:url,raw_json:{item_id:id,sourceListingId:"ebay-"+id,normalized_listing_url:url}};
 check("persisted eBay ID normalized",normalizePersistedAuListing(row)?.sourceListingId===id);
 check("mismatched persisted ID rejected",normalizePersistedAuListing({...row,raw_json:{...row.raw_json,sourceListingId:"ebay-100000000001"}})===null);
 check("mismatched normalized URL rejected",normalizePersistedAuListing({...row,raw_json:{...row.raw_json,normalized_listing_url:url+"?other"}})===null);
 check("missing numeric item ID rejected",normalizePersistedAuListing({...row,raw_json:{...row.raw_json,item_id:null}})===null);
 check("lookalike hostname rejected",normalizePersistedAuListing({...row,listing_url:"https://www.ebay.com.au.example/itm/"+id})===null);
 check("same listing across price keys rejects both",result(2,x=>{const a=x.evidence[0].raw_json,b=x.evidence[1].raw_json;b.sourceListingId=a.sourceListingId;b.listingUrl=a.listingUrl;}).durablePriceReceipts===0);
 return cases;
}
