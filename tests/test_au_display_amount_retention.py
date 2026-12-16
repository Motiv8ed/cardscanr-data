"""No-network tests of AU display-only hold and retained price bookkeeping."""
from datetime import datetime, timezone
from dataclasses import replace
from unittest.mock import Mock
import pytest
from cardscanr_market_engine.models import MarketPriceKey, SoldComp
from cardscanr_market_engine.filters import filter_comps
from cardscanr_market_engine.supabase_client import SupabaseMarketEngineClient

NOW=datetime(2026,12,16,tzinfo=timezone.utc)
KEY=MarketPriceKey("key","pokemon","Charizard","charizard","Base Set","base1",
                  "4/102","en","holo","near_mint","au","aud","fixture",{})
COMP=SoldComp("ebay-123456789010","English Charizard Base Set 4/102 Holo Pokemon Card",
              12.,0.,12.,"AUD",NOW,"https://www.ebay.com.au/itm/123456789010","Near Mint",{})

@pytest.mark.parametrize("raw",[
    {"displayAmountOnly":True},
    {"candidateSource":".srp-results li.su-item-card"},
    {"titleSource":"su-item-card__title"},
    {"displayAmountOnly":True,"paidAmountVerified":True},
])
def test_unverified_modern_au_is_not_a_valuation(raw):
    result=filter_comps(KEY,[replace(COMP,raw_metadata=raw)])[0]
    assert not result.included_in_estimate
    assert result.rejection_reason=="au_display_amount_unverified"

def test_legacy_comparable_unchanged():
    assert filter_comps(KEY,[COMP])[0].included_in_estimate

def fake_client(rows):
    c=object.__new__(SupabaseMarketEngineClient)
    c._table_patch=Mock(return_value=rows)
    c.upsert_cache=Mock(side_effect=AssertionError("must not upsert"))
    return c

def check(c):
    return c.mark_cache_checked_no_new_evidence(price_key_id="key",next_refresh_due_at=NOW,
                                               market_country="au",currency="aud",
                                               expected_cache={"updated_at":"2026-12-01T00:00:00Z"})

def test_existing_price_and_provenance_not_written():
    prior={"current_market_price":21.0,"recommended_price":21.0,"latest_snapshot_id":"old",
           "last_updated_at":"2026-11-30T00:00:00Z","stale_after":"2026-12-01T00:00:00Z",
           "confidence":"medium","sample_size":5,"market_country":"au","currency":"aud"}
    c=fake_client([prior])
    assert check(c)==prior
    table,payload=c._table_patch.call_args.args
    assert table=="market_price_cache"
    assert set(payload)=={"refresh_status","last_error_message","next_refresh_due_at","updated_at"}
    assert c._table_patch.call_args.kwargs["params"]=={"price_key_id":"eq.key","current_market_price":"gt.0",
                                                       "updated_at":"eq.2026-12-01T00:00:00Z"}
    c.upsert_cache.assert_not_called()

@pytest.mark.parametrize("rows",[[],[{"id":"a"},{"id":"b"}]])
def test_missing_or_ambiguous_cache_row_fails_closed(rows):
    c=fake_client(rows)
    with pytest.raises(RuntimeError,match="retained_price_cache_revision_conflict"):
        check(c)
    c.upsert_cache.assert_not_called()

@pytest.mark.parametrize("revision",[None,"","not-a-date","2026-12-01"])
def test_missing_or_invalid_revision_does_not_write(revision):
    c=fake_client([])
    with pytest.raises(RuntimeError,match="retained_price_cache_revision_"):
        c.mark_cache_checked_no_new_evidence(price_key_id="key",next_refresh_due_at=NOW,
                                             expected_cache={"updated_at":revision})
    c._table_patch.assert_not_called()
    c.upsert_cache.assert_not_called()

def test_old_check_cannot_patch_new_revision():
    c=fake_client([])
    stored={"updated_at":"2026-12-02T00:00:00Z","current_market_price":99.0,
            "latest_snapshot_id":"new","next_refresh_due_at":"2026-12-03T00:00:00Z"}
    before=dict(stored)
    def patch(table,payload,*,params):
        assert table=="market_price_cache"
        if params["updated_at"]!="eq."+stored["updated_at"]:
            return []
        stored.update(payload)
        return [stored]
    c._table_patch.side_effect=patch
    with pytest.raises(RuntimeError,match="revision_conflict"):
        check(c)
    assert stored==before

def test_finalize_conflict_is_not_success_or_cache_failure():
    from cardscanr_market_engine.job_runner import MarketPriceJobRunner
    from cardscanr_market_engine.models import MarketPriceRefreshJob
    c=fake_client([])
    c.cancel_job=Mock()
    c.fail_job=Mock()
    c.mark_cache_failure=Mock()
    r=object.__new__(MarketPriceJobRunner)
    r.client=c
    r.logger=lambda *_:None
    j=MarketPriceRefreshJob(id="job",price_key_id="key",reason="test",priority=1,
                            status="running",attempt_count=1)
    result=r._finalize_retained_price_check(job=j,price_key=KEY,
                  prior_cache={"updated_at":"2026-12-01T00:00:00Z"},next_due=NOW)
    assert result["status"]=="failed"
    assert result["ownedDailyOutcome"]=="FINALIZE_TIMEOUT_SAFE"
    assert result["cacheRetentionFinalized"] is False
    c.cancel_job.assert_not_called()
    c.fail_job.assert_not_called()
    c.mark_cache_failure.assert_not_called()

def test_cancel_failure_is_not_reported_as_success():
    from cardscanr_market_engine.job_runner import MarketPriceJobRunner
    from cardscanr_market_engine.models import MarketPriceRefreshJob
    c=fake_client([{"current_market_price":21.0}])
    c.cancel_job=Mock(side_effect=RuntimeError("cancel failed"))
    c.fail_job=Mock()
    c.mark_cache_failure=Mock()
    r=object.__new__(MarketPriceJobRunner)
    r.client=c
    r.logger=lambda *_:None
    j=MarketPriceRefreshJob(id="job",price_key_id="key",reason="test",priority=1,
                            status="running",attempt_count=1)
    result=r._finalize_retained_price_check(job=j,price_key=KEY,
                   prior_cache={"updated_at":"2026-12-01T00:00:00Z"},next_due=NOW)
    assert result["status"]=="failed"
    assert result["jobFinalizationConfirmed"] is False
    c.fail_job.assert_not_called()
    c.mark_cache_failure.assert_not_called()
