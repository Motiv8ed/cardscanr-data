from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from worker_bridge import ReviewCommit, OriginalCacheObservation, commit_review
from cardscanr_market_engine.models import MarketPriceRefreshJob

J="00000000-0000-0000-0000-000000000001"
K="00000000-0000-0000-0000-000000000002"
S="00000000-0000-0000-0000-000000000003"
C="00000000-0000-0000-0000-000000000004"
LOCK="2026-12-16T06:00:00Z"
REV="2026-12-16T06:01:00Z"
DUE=datetime(2026,12,17,tzinfo=timezone.utc)
RAW=dict(id=J,price_key_id=K,reason="fixture",priority=1,status="running",attempt_count=1,worker_id="worker-a",locked_at=LOCK)
KEY=SimpleNamespace(id=K,game="pokemon",market_country="au",currency="aud")
CACHE=OriginalCacheObservation(True,dict(price_key_id=K,updated_at=REV))
def request(job=None, key=KEY, cache=CACHE):
    return ReviewCommit.from_worker(job=job or MarketPriceRefreshJob.from_row(RAW),
       price_key=key,staged_snapshot_id=S,original_cache=cache,stale_after=DUE)

def receipt(**changes):
    return dict(job_id=J,price_key_id=K,snapshot_id=S,attempt=1,worker="worker-a",
      locked_at=LOCK,cache_id=C,committed_revision="2026-12-16T06:02:00Z",replayed=False,**{}) | changes

def test_worker_claim_maps_to_sql():
    p=request().params()
    assert p==dict(p_job=J,p_attempt=1,p_worker="worker-a",p_locked_at="2026-12-16T06:00:00+00:00",
      p_key=K,p_snapshot=S,p_expected_revision="2026-12-16T06:01:00+00:00",p_stale_after=DUE.isoformat())

def test_confirmed_missing_cache_means_insert():
    assert request(cache=OriginalCacheObservation(True,None)).params()["p_expected_revision"] is None

@pytest.mark.parametrize("cache",[OriginalCacheObservation(False,None),
    OriginalCacheObservation(True,{}),OriginalCacheObservation(True,dict(price_key_id=K)),
    OriginalCacheObservation(True,dict(price_key_id=S,updated_at=REV))])
def test_missing_or_conflicting_cache_observation(cache):
    with pytest.raises(ValueError):request(cache=cache)

@pytest.mark.parametrize("delta",[dict(status="queued"),dict(worker_id=None),dict(locked_at=None),
    dict(locked_at="2026-12-16T06:00:00"),dict(attempt_count=0),dict(attempt_count=True)])
def test_incomplete_claim(delta):
    raw=RAW|delta
    with pytest.raises(ValueError):request(job=MarketPriceRefreshJob.from_row(raw))

def test_wrong_claim_key():
    job=replace(MarketPriceRefreshJob.from_row(RAW),price_key_id=S)
    with pytest.raises(ValueError):request(job=job)

def test_wrong_market():
    with pytest.raises(ValueError):request(key=SimpleNamespace(id=K,game="pokemon",market_country="us",currency="usd"))

@pytest.mark.parametrize("replayed",[False,True])
def test_valid_receipt_not_verified_sale(replayed):
    tx=Mock(return_value=receipt(replayed=replayed))
    result=commit_review(request(),tx)
    assert result.state=="review_receipt_confirmed" and result.receipt["replayed"]==replayed
    assert not result.verified_price_success
    tx.assert_called_once_with(request().params())

@pytest.mark.parametrize("bad",[None,[],receipt(attempt=2),receipt(snapshot_id=K),receipt(worker="other"),
    receipt(committed_revision=REV),receipt(cache_id=None),receipt(replayed="true"),receipt(locked_at="2026-12-16T06:01:00Z")])
def test_unconfirmed_receipt(bad):
    tx=Mock(return_value=bad)
    result=commit_review(request(),tx)
    assert result.state=="review_finalization_unconfirmed"
    assert result.receipt is None and not result.verified_price_success
    assert tx.call_count==1

def test_timeout_not_retried():
    tx=Mock(side_effect=TimeoutError("lost response"))
    result=commit_review(request(),tx)
    assert result.state=="review_finalization_unconfirmed"
    assert not result.verified_price_success
    assert tx.call_count==1
