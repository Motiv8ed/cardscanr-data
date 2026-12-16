"""Exercise actual Python claim mapping against the real SQL review transaction.
Uses a local child process with an in-memory PGlite database, never Supabase.
"""
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import json
import subprocess
import pytest
from cardscanr_market_engine.models import MarketPriceRefreshJob
from worker_bridge import OriginalCacheObservation, ReviewCommit, commit_review

KEY="00000000-0000-0000-0000-000000000001"
JOB="00000000-0000-0000-0000-000000000002"
SNAP="00000000-0000-0000-0000-000000000003"
DUE=datetime(2099,1,1,tzinfo=timezone.utc)
PRICE_KEY=SimpleNamespace(id=KEY,game="pokemon",market_country="au",currency="aud")


class LocalTransaction:
    def __init__(self):
        self.p=subprocess.Popen(["node",str(Path(__file__).with_name("local_transport.mjs"))],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True,encoding="utf-8")
        self.calls=0
        assert json.loads(self.p.stdout.readline())=={"ready":True}

    def send(self,op,**kwargs):
        self.p.stdin.write(json.dumps({"op":op,**kwargs})+"\n")
        self.p.stdin.flush()
        response=json.loads(self.p.stdout.readline())
        if not response["ok"]:
            raise RuntimeError(response["error"])
        return response["result"]

    def commit(self,params):
        self.calls+=1
        return self.send("commit",params=params)

    def close(self):
        self.p.stdin.close()
        try:
            assert self.p.wait(timeout=10)==0
        finally:
            if self.p.poll() is None:
                self.p.kill()
                self.p.wait()
            self.p.stdout.close()


@pytest.fixture
def local():
    db=LocalTransaction()
    try:
        yield db
    finally:
        db.close()


def build(state):
    raw=state["jobs"][0] | {"reason":"fixture","priority":1}
    job=MarketPriceRefreshJob.from_row(raw)
    row=state["cache"][0] if state["cache"] else None
    return ReviewCommit.from_worker(job=job,price_key=PRICE_KEY,staged_snapshot_id=SNAP,
        original_cache=OriginalCacheObservation(True,row),stale_after=DUE)


@pytest.mark.parametrize("existing",[True,False])
def test_real_sql_worker_commit(local,existing):
    before=local.send("seed",existing=existing)
    req=build(before)
    result=commit_review(req,local.commit)
    assert result.state=="review_receipt_confirmed"
    assert not result.verified_price_success
    assert result.receipt["replayed"] is False
    after=local.send("state")
    c,j,r=after["cache"][0],after["jobs"][0],after["receipts"][0]
    assert c["current_market_price"]==21 and c["latest_snapshot_id"]==SNAP
    assert j["status"]=="completed" and j["created_snapshot_id"]==SNAP
    assert c["updated_at"]==c["last_updated_at"]==j["completed_at"]==r["committed_revision"]
    assert c["id"]==result.receipt["cache_id"]
    if existing:
        assert c["reference_price"]==7
    assert local.calls==1


def test_lost_response_after_commit_then_explicit_receipt_replay(local):
    req=build(local.send("seed",existing=True))
    def lose(params):
        local.commit(params)
        raise TimeoutError("synthetic lost response")
    result=commit_review(req,lose)
    assert result.state=="review_finalization_unconfirmed"
    assert local.calls==1
    assert local.send("state")["jobs"][0]["status"]=="completed"
    newer=local.send("newer_cache")
    replay=commit_review(req,local.commit)
    assert replay.state=="review_receipt_confirmed" and replay.receipt["replayed"] is True
    assert not replay.verified_price_success
    assert local.calls==2
    assert local.send("state")==newer


@pytest.mark.parametrize("op",["newer_cache","reclaim","display_only"])
def test_rejected_worker_does_not_change_selected_price(local,op):
    req=build(local.send("seed",existing=True))
    before=local.send(op)
    result=commit_review(req,local.commit)
    assert result.state=="review_finalization_unconfirmed"
    assert not result.verified_price_success
    assert local.send("state")==before
    assert local.calls==1


def test_actual_sql_rollback_through_worker(local):
    before=local.send("seed",existing=True)
    req=build(before)
    local.send("fail_finalize")
    result=commit_review(req,local.commit)
    assert result.state=="review_finalization_unconfirmed"
    assert not result.verified_price_success
    assert local.send("state")==before
    assert local.calls==1
