from dataclasses import replace
from urllib.parse import parse_qs,urlsplit
import pytest
from cardscanr_market_engine.models import MarketPriceKey,ProviderRequest
from cardscanr_market_engine.marketplaces import resolve_marketplace_config
from cardscanr_market_engine.providers.query_builder import build_provider_search_queries

def request(variant="reverse_holo",country="AU",currency="AUD",language="en",number="125/197",condition="near_mint"):
    market=resolve_marketplace_config(market_country=country,currency=currency,marketplace="ebay")
    key=MarketPriceKey(id="fixture",game="pokemon",card_name="Charizard ex",normalized_card_name="charizard ex",
        set_name="Obsidian Flames",set_code="sv03",collector_number=number,language=language,variant=variant,
        condition=condition,market_country=country.lower(),currency=currency.lower(),fingerprint="fixture",raw={})
    return ProviderRequest(price_key=key,market_country=market.market_country,currency=market.currency,
        marketplace=market.marketplace,provider_marketplace_id=market.provider_marketplace_id,
        provider_domain=market.provider_domain,search_locale=market.search_locale,display_name=market.display_name,market_config=market)

@pytest.mark.parametrize("variant,term",[("holo","holo"),("reverse_holo","reverse holo")])
def test_explicit_finish_on_first_exact_au_query(variant,term):
    q=build_provider_search_queries(request(variant=variant),max_attempts=1)
    assert len(q)==1
    assert q[0].query_text==f"Charizard ex 125/197 obsidian flames {term} Pokemon"
    assert q[0].diagnostics["auPrecisionFinishFirst"] is True
    assert q[0].diagnostics["usesVariantTerm"] is True
    assert not q[0].exclude_terms
    params=parse_qs(urlsplit(q[0].search_url).query)
    assert params["_nkw"]==[q[0].query_text]
    assert "LH_Sold" not in params and "LH_Complete" not in params

@pytest.mark.parametrize("kwargs",[
    dict(variant="non_holo"),dict(variant="raw"),dict(condition="psa_10"),
    dict(country="US",currency="USD"),dict(country="GB",currency="GBP"),dict(number="125"),
])
def test_other_queries_keep_legacy_primary(kwargs):
    q=build_provider_search_queries(request(**kwargs),max_attempts=1)[0]
    assert " holo " not in f" {q.query_text} "
    assert q.diagnostics["auPrecisionFinishFirst"] is False

def test_japanese_query_unchanged():
    q=build_provider_search_queries(request(language="jp"),max_attempts=1)[0]
    assert q.query_source=="japanese_canonical_set_number"
    assert "Japanese" in q.query_text and "reverse holo" in q.query_text
    assert "auPrecisionFinishFirst" not in q.diagnostics

def test_no_additional_query_attempts():
    q=build_provider_search_queries(request())
    assert [x.query_source for x in q]==["name_number_set_unquoted","set_code_unquoted","broad_number_unquoted","variant_unquoted","quoted_precision_fallback"]
    assert all(not x.exclude_terms for x in q)
    assert [x.query_index for x in q]==list(range(len(q)))
