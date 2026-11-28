import json, sys, time, urllib.parse
from datetime import datetime, timedelta, timezone
sys.path.insert(0, r"D:\CardScanR-Ops\facebook_coordinator")
sys.path.insert(0, r"D:\CardScanR-Ops\community_growth_os\discovery_recall")
import facebook_browser_lease as L
OWNER="rule_verification"; AEST=timezone(timedelta(hours=10)); DEADLINE=time.time()+8*60
BS="asset_id=1183835114823533&business_id=1592030125910145"
PAGE=[("profile","https://www.facebook.com/CardScanR"),
 ("post","https://www.facebook.com/CardScanR/posts/pfbid03gH4VcBs7Ltxtcrmf9YzEtShU3rEZd77Znbi1v4bL2zeeVchGhKhzhQ6C4X9HVjBl"),
 ("bs_posts","https://business.facebook.com/latest/posts/published_posts?"+BS),
 ("bs_overview","https://business.facebook.com/latest/insights/overview?"+BS)]
GRP=[("bs_scheduled","https://business.facebook.com/latest/posts/scheduled_posts?"+BS),("bs_home","https://business.facebook.com/latest/home?"+BS)]
RUN="GROK-MONITOR-RO-"+datetime.now(AEST).strftime("%Y%m%d-%H%M")
out={"run":RUN,"started":datetime.now(AEST).isoformat(),"reads":[]}
pre=L.status()
if pre.get("active") or pre.get("FACEBOOK_WRITE_IN_PROGRESS"):
    print(json.dumps({"aborted":"lease_busy","owner":pre.get("OWNER")})); sys.exit(0)
L.acquire(OWNER,purpose="live_facebook",routine="page_monitor_readonly_0700",run_id=RUN)
if L.status().get("OWNER")!=OWNER: print("not granted"); sys.exit(0)
MAIN=r"""(() => { const m=document.querySelector('[role="main"]')||document.body;
  const units=Array.from(m.querySelectorAll('[role="feed"] > div, [role="article"]')).filter(u=>!u.parentElement.closest('[role="article"]')).map(u=>{
    const ids=new Set(); for(const a of u.querySelectorAll('a[href]')){const h=a.href;const x=h.match(/groups\/[^/]+\/(?:posts|permalink)\/(\d+)/)||h.match(/set=gm\.(\d+)/);if(x)ids.add(x[1]);}
    return {ids:Array.from(ids).slice(0,3), text:(u.innerText||'').replace(/\u034f/g,'').slice(0,3500)};}).filter(u=>u.text.replace(/\s/g,'').length>30).slice(0,8);
  const al=Array.from(document.querySelectorAll('[aria-label]')).map(e=>e.getAttribute('aria-label')).filter(t=>/reaction|comment|share|follower|view|reach/i.test(t||'')).slice(0,40);
  return {url:location.href, title:document.title, ariaLabels:al, units, text:(m.innerText||document.body.innerText||'').replace(/\u034f/g,'').slice(0,12000)}; })()"""
_SKIP_RESTORE_ABORTED = frozenset({"CDP_DOWN", "NO_FB_TAB", "EVAL_ERROR"})
skip_restore = False
try:
    import facebook_ops_reads as ops, cdp_session
    out["identityStart"]=ops._identity_summary()
    if not out["identityStart"].get("asPage"):
        out["aborted"]=out["identityStart"].get("status") or "not_page"
        skip_restore = out["aborted"] in _SKIP_RESTORE_ABORTED
        raise SystemExit
    for k,u in PAGE+GRP:
        if time.time()>DEADLINE: out["truncatedAt"]=k; break
        try:
            cdp_session.navigate_sync(u, wait_ms=7000 if k.startswith("bs_") else 5000)
            out["reads"].append({"k":k,"u":u,"r":cdp_session.evaluate_sync(MAIN)})
        except Exception as e: out["reads"].append({"k":k,"u":u,"err":repr(e)[:200]})
except SystemExit: pass
finally:
    if not skip_restore:
        try: out["homeRestore"]=ops.restore_page_home().get("ok"); out["identityEnd"]=ops._identity_summary()
        except Exception as e: out["homeErr"]=repr(e)[:200]
    out["release"]=L.release(OWNER).get("released"); out["finished"]=datetime.now(AEST).isoformat()
    open(r"D:\workspace\_grok_ops_20261018\grok_monitor_20261018_0700.json","w",encoding="utf-8").write(json.dumps(out,ensure_ascii=False,indent=1,default=str))
    print("WROTE",RUN,out["finished"],out["release"],len(out["reads"]),out.get("aborted"),out.get("truncatedAt"))

