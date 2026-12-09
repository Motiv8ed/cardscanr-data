import hashlib
import json
from datetime import date

import pytest

from cardscanr_market_engine.ebay_scale import set_sweep_modern_audit as m

PAIRS = [(25, "Pikachu"), (55, "Golduck"), (80, "Slowbro"), (54, "Psyduck")]
CAT = {"setId": "sv3pt5", "language": "en", "cards": [
    {"collectorNumber": str(n), "canonicalBaseId": name, "name": name, "language": "en"}
    for n, name in PAIRS
]}
DAY = date(2026, 12, 4)


def row(ident, title, price="AU $4.00", stamp="Sold 3 Dec 2026", modern=True, extra=""):
    cls = "s-card" if modern else "s-item"
    return (f'<li class="{cls}"><div class="{cls}__caption"><span>{stamp}</span></div>'
            f'<a href="/itm/{100000000000+ident}"><div class="{cls}__title"><span>{title}</span></div></a>'
            f'<span class="{cls}__price"><span>{price}</span></span>{extra}</li>')


def title(n, name):
    return f"{name} {n:03d}/165 Pokemon 151 English Non Holo"


def test_four_exact_singles_and_rejects_ranges_mixed_cards_and_non_sold():
    data = "".join(row(2 * i + j, title(n, name), modern=not j)
                   for i, (n, name) in enumerate(PAIRS) for j in range(2))
    data += row(20, title(25, "Pikachu"), price="AU $2.00 to AU $7.00")
    data += row(21, title(55, "Golduck") + " Choose your card")
    data += row(22, title(55, "Golduck"), stamp="")
    data += row(23, title(80, "Slowbro"), extra="<span>Best Offer accepted</span>")
    data += row(24, title(80, "Slowbro").replace("English", ""))
    data += row(25, title(80, "Slowbro"), price="US $4.00")
    data += row(26, title(80, "Bulbasaur"))
    result = m.audit([(data, DAY)], CAT)
    assert result["qualifyingPrintingsPerPage"] == [4]
    assert result["uniqueStrictSaleIds"] == 8
    assert result["mode"] == "OFFLINE_NO_WRITES"


def test_duplicate_sale_does_not_become_a_second_comparable():
    card = title(25, "Pikachu")
    capture = (row(1, card) + row(1, card), DAY)
    assert m.audit([capture, capture], CAT)["qualifyingPrintingsAcrossPages"] == 0
    other = (row(1, card, "AU $5.00") + row(2, card), DAY)
    result = m.audit([capture, other], CAT)
    assert result["qualifyingPrintingsPerPage"] == [0, 0]
    assert result["qualifyingPrintingsAcrossPages"] == 0
    assert result["conflictingListingIds"] == 1


def test_receipt_requires_digested_ordinary_au_sold_capture(tmp_path):
    meta = tmp_path / "saved.json"
    html = meta.with_suffix(".html")
    html.write_bytes(b"<html></html>")
    proof = {"captureOrigin": "LIVE_BROWSER_CAPTURE", "captureTimestampUtc": "2026-12-03T23:12:45Z",
             "targetUrl": "https://www.ebay.com.au/sch/i.html?_nkw=Pokemon+151&LH_Sold=1",
             "sha256": hashlib.sha256(html.read_bytes()).hexdigest()}
    meta.write_text(json.dumps(proof))
    assert m.read_capture(meta)[1] == DAY
    html.write_bytes(b"modified")
    with pytest.raises(ValueError, match="digest"):
        m.read_capture(meta)
    proof["targetUrl"] = "https://www.ebay.com.au/sch/i.html?_nkw=Pokemon+151"
    meta.write_text(json.dumps(proof))
    with pytest.raises(ValueError, match="Sold"):
        m.read_capture(meta)
