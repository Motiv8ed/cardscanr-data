/** Offline fixture prototype; no I/O. Not production instrumentation.
 * Run: node --input-type=module -e "import {selfTest} from './tools/offline_ebay_receipt_ledger.mjs'; console.log(selfTest())"
 * Inject only a sealed, complete, immutable read-only export. An equal token is
 * necessary, not proof of trusted or complete source history. Fail closed on
 * missing exact relationships. approvedExactSoldSingle and completionProven
 * are normalized fixture inputs, not fields from live infrastructure. Do not
 * infer them from completed status, included comps or permissive match flags.
 */
function orderedPageReader(read, {snapshotToken, limit=200, maxPages=5000}) {
 if(!snapshotToken || !Number.isSafeInteger(limit)||limit<1)throw Error("missing stable export identity");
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
   if(!p.hasMore)return rows;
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
 const idx=(rr,id)=>{let m=new Map;for(let r of rr){let k=r[id];if(!k)continue;m.set(k,m.has(k)?null:r)}return m};
 const rm=idx(receipt,"jobId"), em=idx(marker,"attemptId"), cm=idx(capture,"attemptId"), sm=idx(snapshots,"id");
 const bySnap=new Map, prior=new Map, refreshed=new Set, hourly=new Map, rejected={}, accepted=[], attempts=new Set(), captures=new Set;
 for(const x of marker)if(x.at>=start&&x.event==="SEARCH_SUBMISSION_STARTED"&&x.market==="AU"&&x.currency==="AUD"&&em.get(x.attemptId))attempts.add(x.attemptId);
 for(const x of capture)if(x.at>=start&&x.authoritative&&x.soldVerified&&attempts.has(x.attemptId)&&cm.get(x.attemptId)&&em.get(x.attemptId)?.priceKeyId===x.priceKeyId)captures.add(x.attemptId);
 for(const e of comps)if(e.included_in_estimate===true){let a=bySnap.get(e.snapshot_id)??[];a.push(e);bySnap.set(e.snapshot_id,a);}
 const established = (s, e) => e.snapshot_id===s.id&&e.price_key_id===s.price_key_id&&e.provider==="ebay_browser"&&e.currency==="AUD"&&Number.isSafeInteger(e.raw_json?.soldAt)&&e.raw_json.soldAt<=s.at&&!!e.raw_json?.sourceListingId&&e.raw_json?.approvedExactSoldSingle===true&&e.raw_json?.marketCountry==="AU"&&typeof e.sold_price==="number"&&Number.isFinite(e.sold_price)&&e.sold_price>0;
 for(const s of snapshots)if(s.at<start&&s.provider==="ebay_browser"&&s.marketCountry==="AU"&&s.currency==="AUD"&&s.completionProven===true){let ids=prior.get(s.price_key_id)??new Set;for(const e of bySnap.get(s.id)??[])if(established(s,e))ids.add(e.raw_json.sourceListingId);prior.set(s.price_key_id,ids);}
 const countedSnapshots=new Set;
 for(const j of finished){
  let r=rm.get(j.id), e=em.get(r?.attemptId), c=cm.get(r?.attemptId), s=sm.get(j.created_snapshot_id), deny=k=>rejected[k]=(rejected[k]??0)+1;
  if(j.status!=="completed"||!s||!r||r.snapshotId!==j.created_snapshot_id||r.priceKeyId!==j.price_key_id||s.price_key_id!==j.price_key_id){deny("missing_exact_snapshot_receipt");continue;}
  if(!e||e.event!=="SEARCH_SUBMISSION_STARTED"||!c||!(e.at<=c.at&&c.at<=s.at&&s.at<=j.at)||e.priceKeyId!==j.price_key_id||c.priceKeyId!==j.price_key_id||c.jobId!==j.id||e.market!=="AU"||e.currency!=="AUD"||!c.authoritative||!c.soldVerified){deny("missing_current_sold_capture_trace");continue;}
  if(s.provider!=="ebay_browser"||s.marketCountry!=="AU"||s.currency!=="AUD"||r.marketCountry!=="AU"||r.sourceCurrency!=="AUD"||r.currency!=="AUD"||r.fallbackLevel!==0||r.evidenceType!=="completed_sale"||!r.cacheRowId||!["UPDATED_FROM_EBAY","UNCHANGED_FROM_EBAY"].includes(r.outcomeClass)||r.verifiedSuccessFreshness!==s.at||!(Number.isFinite(s.recommended_price)&&s.recommended_price>0)||r.recommendedPrice!==s.recommended_price||countedSnapshots.has(s.id)){deny("not_a_durable_au_ebay_write");continue;}
  const rows=bySnap.get(s.id)??[], ids=new Set(rows.map(e=>e.raw_json?.sourceListingId)), prev=prior.get(j.price_key_id)??new Set;
  if(!rows.length||ids.size!==rows.length||s.included_count!==rows.length||r.includedCount!==rows.length||!rows.every(x=>established(s,x))||![...ids].some(id=>!prev.has(id))){deny("unqualified_or_replayed_evidence");continue;}
  countedSnapshots.add(s.id);for(const id of ids)prev.add(id);prior.set(j.price_key_id,prev);
  accepted.push({jobId:j.id,snapshotId:s.id,priceKeyId:j.price_key_id,committedAt:j.at,outcome:r.outcomeClass});
  if(!refreshed.has(j.price_key_id)){const bucket=Math.floor((j.at-start)/3600000);hourly.set(bucket,(hourly.get(bucket)??0)+1);refreshed.add(j.price_key_id);}
 }
 return {searchSubmissions:attempts.size,verifiedCaptures:captures.size,durablePriceReceipts:accepted.length,distinctPriceKeys:refreshed.size,hours:Array.from({length:Math.ceil((end-start)/3600000)},(_,i)=>hourly.get(i)??0),accepted,rejected};
}
function fixture(n=1){
 const data=Object.fromEntries(["completed_jobs","receipts","submission_events","captures","snapshots","evidence"].map(x=>[x,[]]));
 for(let i=0;i<n;i++){
 const k=`k${i}`,id=String(i).padStart(5,"0"),s=`s${id}`,j=`j${id}`,a=`a${id}`;
 data.completed_jobs.push({at:5,id:j,price_key_id:k,created_snapshot_id:s,status:"completed"});
 data.receipts.push({at:5,id:`r${id}`,jobId:j,attemptId:a,priceKeyId:k,snapshotId:s,marketCountry:"AU",sourceCurrency:"AUD",currency:"AUD",fallbackLevel:0,evidenceType:"completed_sale",cacheRowId:`cache${id}`,outcomeClass:"UPDATED_FROM_EBAY",verifiedSuccessFreshness:4,includedCount:1,recommendedPrice:10});
 data.submission_events.push({at:2,id:a,attemptId:a,market:"AU",currency:"AUD",priceKeyId:k,event:"SEARCH_SUBMISSION_STARTED"});
 data.captures.push({at:3,id:`c${id}`,attemptId:a,authoritative:true,soldVerified:true,jobId:j,priceKeyId:k});
 data.snapshots.push({at:4,id:s,price_key_id:k,provider:"ebay_browser",marketCountry:"AU",currency:"AUD",recommended_price:10,included_count:1});
 data.evidence.push({at:4,id:`e${id}`,snapshot_id:s,price_key_id:k,included_in_estimate:true,provider:"ebay_browser",currency:"AUD",sold_price:12,raw_json:{soldAt:1,sourceListingId:`listing${id}`,approvedExactSoldSingle:true,marketCountry:"AU"}});
 }
 return data;
}
const reader=data=>q=>{let v=data[q.table].filter(x=>(q.from===undefined||x.at>=q.from)&&(q.to===undefined||x.at<q.to)&&(!q.after||x.at>q.after.at||x.at===q.after.at&&x.id>q.after.id)).sort((a,b)=>a.at-b.at||(a.id<b.id?-1:a.id>b.id?1:0));return {snapshotToken:q.snapshotToken,rows:v.slice(0,q.limit),hasMore:v.length>q.limit};}
;

export function selfTest(){
 const cfg={start:1,end:99,snapshotToken:"sealed-fixture",limit:2};
 const cases=[];const check=(k,v)=>{if(!v)throw Error(k);cases.push(k)};
 const result=(n,mut)=>{const data=fixture(n);mut?.(data);return adapt(reader(data),cfg)};
 const scale=adapt(reader(fixture(2405)),{...cfg,limit:113});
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
 const rd=reader(fixture(3));
 check("empty continuing page",throws(()=>adapt(q=>({...rd(q),rows:[],hasMore:true}),cfg),"empty continuing page"));
 check("changed seal",throws(()=>adapt(q=>({...rd(q),snapshotToken:"different"}),cfg),"unstable"));
 check("stale cursor",throws(()=>adapt(q=>rd({...q,after:null}),cfg),"invalid sorted cursor"));
 check("incomplete history on page limit",throws(()=>adapt(rd,{...cfg,maxPages:1}),"page cap"));
 return cases;
}
