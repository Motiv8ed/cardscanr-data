-- READ ONLY: conservative AU evidence audit; not a verified-sale classifier.
-- Run as an authorized operator. The result contains aggregate counts only.
-- All time boundaries derive from one statement snapshot. To replay, replace
-- statement_timestamp() with the recorded UTC as_of value against a frozen DB copy.
-- Never treat mutable production queries as an immutable historical export.
WITH bounds AS (
  SELECT statement_timestamp() AS as_of
), evidence AS (
  SELECT e.id, e.snapshot_id, e.price_key_id, e.raw_json, e.sold_date,
         e.created_at, e.sold_price, e.condition_text, e.listing_url,
         k.variant AS key_variant, k.condition AS key_condition,
         k.physical_printing_id, k.language
  FROM public.market_sold_listing_evidence e
  JOIN public.market_price_keys k ON k.id=e.price_key_id
  CROSS JOIN bounds b
  WHERE e.created_at >= b.as_of - interval '24 hours'
    AND e.created_at < b.as_of
    AND lower(e.currency)='aud' AND lower(k.currency)='aud'
    AND lower(k.market_country)='au'
    AND e.provider='ebay_browser' AND e.included_in_estimate IS TRUE
), screened AS (
  SELECT *,
    coalesce(raw_json->>'collector_number_match_quality'='full',false) AS full_number,
    coalesce(raw_json->>'variant_match'='true',false) AS variant_match,
    coalesce(raw_json->>'set_match_quality' IN ('set_name','set_code','set_code_hint')
      AND raw_json->>'set_code_conflict'='false',false) AS set_supported,
    coalesce(sold_date IS NOT NULL AND sold_date<=created_at AND sold_price>0,false) AS dated_positive,
    coalesce(nullif(trim(condition_text),'') IS NOT NULL,false) AS condition_present,
    coalesce(nullif(trim(physical_printing_id),'') IS NOT NULL,false) AS canonical_id_present,
    coalesce(lower(trim(key_variant)) NOT IN ('unknown','raw','unreviewed','unspecified',''),false) AS variant_resolved,
    coalesce(lower(trim(key_condition)) NOT IN ('unknown','raw','unreviewed','unspecified',''),false) AS condition_resolved,
    coalesce(lower(trim(language)) NOT IN ('unknown','unspecified',''),false) AS language_resolved,
    coalesce(raw_json->>'priceSource'='fallback',false) AS fallback_extraction,
    coalesce(raw_json->>'likely_pick_your_card'='false' AND raw_json->>'likely_bundle_lot'='false'
      AND raw_json->>'priceRangeListing'='false',false) AS single_listing_screen,
    coalesce(raw_json->>'item_id' ~ '^[0-9]{9,15}$'
      AND raw_json->>'sourceListingId'='ebay-'||(raw_json->>'item_id')
      AND listing_url='https://www.ebay.com.au/itm/'||(raw_json->>'item_id')
      AND listing_url=raw_json->>'normalized_listing_url',false) AS canonical_au_url
  FROM evidence
), scored AS (
  SELECT *, full_number AND variant_match AND set_supported AND dated_positive
    AND condition_present AND canonical_id_present AND variant_resolved
    AND condition_resolved AND language_resolved AND single_listing_screen
    AND canonical_au_url AS basic_screen_candidate
  FROM screened
), snapshot_screen AS (
  SELECT snapshot_id, bool_and(basic_screen_candidate) AS all_rows_screened,
    count(*) AS included_rows,
    count(DISTINCT raw_json->>'item_id') AS distinct_listing_ids
  FROM scored GROUP BY snapshot_id
)
SELECT b.as_of,
  (SELECT count(*) FROM scored) AS included_rows,
  (SELECT count(*) FROM scored WHERE full_number) AS full_number,
  (SELECT count(*) FROM scored WHERE variant_match) AS variant_match,
  (SELECT count(*) FROM scored WHERE set_supported) AS set_supported,
  (SELECT count(*) FROM scored WHERE dated_positive) AS dated_positive,
  (SELECT count(*) FROM scored WHERE condition_present) AS condition_text_present,
  (SELECT count(*) FROM scored WHERE canonical_id_present) AS canonical_id_present,
  (SELECT count(*) FROM scored WHERE NOT variant_resolved) AS variant_unresolved,
  (SELECT count(*) FROM scored WHERE NOT condition_resolved) AS condition_unresolved,
  (SELECT count(*) FROM scored WHERE fallback_extraction) AS fallback_extraction,
  (SELECT count(*) FROM scored WHERE canonical_au_url) AS canonical_au_url,
  (SELECT count(*) FROM scored WHERE basic_screen_candidate) AS basic_screen_candidates,
  (SELECT count(*) FROM snapshot_screen WHERE all_rows_screened AND included_rows=distinct_listing_ids
     AND snapshot_id IS NOT NULL) AS snapshot_screen_candidates,
  -- Positive diagnostic flags are NOT independent identity, sold-price, permission,
  -- or durable-write proof. This audit cannot award any verified success.
  0 AS independently_verified_successes
FROM bounds b;
