"""Verified base-card aliases, deliberately separate from physical printing IDs."""
from __future__ import annotations
import json
from pathlib import Path

RELATIVE = Path("catalog/pokemon/en/verified_base_aliases.json")

def load_verified_base_aliases(catalogue_root: Path) -> dict[str, dict]:
    path = catalogue_root / RELATIVE
    if not path.exists():
        return {}
    doc = json.loads(path.read_text(encoding="utf-8"))
    if doc.get("schemaVersion") != "verified-base-alias-v1" or doc.get("scope") != "base_card_only" or doc.get("physicalPrintingEquivalence") is not False:
        raise ValueError("Unexpected alias registry contract")
    out = {}
    for row in doc["aliases"]:
        old, target = row["legacyBaseId"], row["canonicalBaseId"]
        if (row.get("language") != "en" or row.get("physicalPrintingEquivalence") is not False
            or row.get("decision") != "preferred_base_record"
            or not old.startswith("pokemon|en|" + row["legacySetId"] + "|")
            or not target.startswith("pokemon|en|" + row["canonicalSetId"] + "|")
            or old == target or old in out):
            raise ValueError("Invalid base alias: " + old)
        out[old] = row
    if any(row["canonicalBaseId"] in out for row in out.values()):
        raise ValueError("Alias chains forbidden")
    if any(row["legacyBaseId"] in out for row in doc.get("exceptions", [])):
        raise ValueError("Excluded printing cannot be a base alias")
    return out

def install_verified_base_aliases(conn, catalogue_root: Path) -> int:
    """Keep legacy IDs resolvable even if their source row is not in a new index.
    Never change cards, physical IDs, FTS names or ownership references.
    """
    count = 0
    for old, edge in load_verified_base_aliases(catalogue_root).items():
        target = edge["canonicalBaseId"]
        row = conn.execute(
            "SELECT language,set_id,collector_number,canonical_english_name,rarity FROM cards WHERE canonical_base_id=?",
            (target,),
        ).fetchone()
        if row is None:
            continue
        if tuple(row) != ("en", edge["canonicalSetId"], edge["canonicalNumber"], edge["canonicalName"], edge["canonicalRarity"]):
            raise ValueError("Canonical alias evidence changed: " + target)
        conn.execute("INSERT OR IGNORE INTO card_aliases(canonical_base_id,alias,normalized_alias,alias_kind) VALUES(?,?,?,?)",
                     (target,old,old.casefold(),"verified_base_id"))
        count += 1
    return count

def resolve_verified_base_id(conn, legacy_id: str) -> str | None:
    """Base catalogue lookup only. Never use for physical or owned-item identity."""
    rows = conn.execute("SELECT canonical_base_id FROM card_aliases WHERE alias_kind='verified_base_id' AND alias=?", (legacy_id,)).fetchall()
    if len(rows)>1:
        raise ValueError("Ambiguous legacy base ID")
    return rows[0][0] if rows else None
