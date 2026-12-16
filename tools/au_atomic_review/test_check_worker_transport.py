"""Worker routing and actual SQL check transaction; fixed synthetic fixtures only."""
from unittest.mock import Mock
import pytest
from test_worker_sql_transport import local, build, PRICE_KEY, DUE
from cardscanr_market_engine.models import MarketPriceRefreshJob
from worker_bridge import OriginalCacheObservation, ReviewCheck, route_review

def check_request(state,outcome="sparse"):
    job=MarketPriceRefreshJob.from_row(state["jobs"][0]|{"reason":"fixture","priority":1})
    row=state["cache"][0] if state["cache"] else None
    return ReviewCheck.from_worker(job=job,price_key=PRICE_KEY,
        original_cache=OriginalCacheObservation(True,row),outcome=outcome,
        reason="no exact evidence" if outcome=="sparse" else "temporary provider failure",
        next_due=DUE)

def send(local,req):
    check=Mock(side_effect=lambda params:local.send("check",params=params))
    commit=Mock(side_effect=AssertionError("must not change to price write"))
    result=route_review(req,commit_transport=commit,check_transport=check)
    check.assert_called_once_with(req.params())
    commit.assert_not_called()
    return result

@pytest.mark.parametrize("outcome",["sparse","failed"])
@pytest.mark.parametrize("existing",[True,False])
def test_actual_check_transaction(local,outcome,existing):
    before=local.send("seed",existing=existing)
    req=check_request(before,outcome)
    result=send(local,req)
    after=local.send("state")
    assert result.state=="review_check_confirmed" and not result.verified_price_success
    assert after["jobs"][0]["status"]==("cancelled" if outcome=="sparse" else "failed")
    assert len(after["check_receipts"])==1 and after["receipts"]==[]
    if existing:
        for k,v in before["cache"][0].items():
            if k not in ("refresh_status","last_error_message","next_refresh_due_at","updated_at"):
                assert after["cache"][0][k]==v
    else:
        assert after["cache"]==[]

def test_lost_check_response_and_replay(local):
    req=check_request(local.send("seed",existing=True))
    def lose(params):
        local.send("check",params=params)
        raise TimeoutError("synthetic lost reply")
    check=Mock(side_effect=lose)
    commit=Mock()
    result=route_review(req,commit_transport=commit,check_transport=check)
    assert result.state=="review_finalization_unconfirmed"
    check.assert_called_once();commit.assert_not_called()
    newer=local.send("newer_cache")
    replay=send(local,req)
    assert replay.receipt["replayed"] is True
    assert local.send("state")==newer

@pytest.mark.parametrize("op",["newer_cache","reclaim"])
def test_conflicted_check(local,op):
    req=check_request(local.send("seed",existing=True))
    before=local.send(op)
    assert send(local,req).state=="review_finalization_unconfirmed"
    assert local.send("state")==before

def test_check_cannot_follow_success(local):
    before=local.send("seed",existing=True)
    req=check_request(before)
    check=Mock()
    result=route_review(build(before),commit_transport=local.commit,check_transport=check)
    check.assert_not_called()
    assert result.state=="review_receipt_confirmed"
    after=local.send("state")
    assert send(local,req).state=="review_finalization_unconfirmed"
    assert local.send("state")==after

def test_failed_check_transaction_rollback(local):
    before=local.send("seed",existing=True)
    req=check_request(before,"failed")
    local.send("fail_finalize")
    assert send(local,req).state=="review_finalization_unconfirmed"
    assert local.send("state")==before

@pytest.mark.parametrize("field,value",[("outcome","failed"),("reason","other"),("cache_id",None),
    ("expected_revision",None),("next_due","2026-01-03T00:00:00Z"),("replayed","false")])
def test_bad_receipt_is_unconfirmed(local,field,value):
    req=check_request(local.send("seed",existing=True))
    def bad(params):
        return local.send("check",params=params)|{field:value}
    check=Mock(side_effect=bad);commit=Mock()
    result=route_review(req,commit_transport=commit,check_transport=check)
    assert result.state=="review_finalization_unconfirmed" and not result.verified_price_success
    check.assert_called_once();commit.assert_not_called()
