# Verified new expansion import — first implementation

The artwork-link queue deliberately cannot create canonical cards. This tool stages an entirely new numbered expansion from the verified integration bundle without changing the live Vault. It does not replace the normal canonical catalogue writer or the website/Android release gates.

## Run on the authorized Windows machine

```powershell
python -m unittest tests.test_stage_verified_expansion -v
python tools/stage_verified_expansion.py --vault "<existing Vault SQLite>" --bundle "<private artwork-integration-candidate folder>" --output "<new private sibling candidate directory>"
```

The bundle contains integration-manifest.json, vault-delta-private.sqlite and preview-assets. The original image files remain under the sibling artwork-private-review directory. The importer verifies original and derivative hashes, evidence, EN/JP-to-EN/JA mapping, exact numbered identities and complete numbered rosters; it refuses collisions, existing sets, rights escalation, schema drift and incomplete rosters. All writes go into a temporary private candidate, atomically renamed only after checks. The source Vault is read-only; discarding the candidate is rollback. Replays fail closed rather than duplicate records. Existing relative image references still point to the original Vault tree; **do not activate the candidate database as a replacement**. New references point to private-new-images within the candidate.

## Next release increments

1. Execute the regression suite and dry-run the real verified bundle on the PC, record baseline/added counts and verify old records unchanged.
2. Build a canonical metadata-only release overlay using the actual repository registry/authority/physical-printing contracts, checking aliases across all existing sets and comparing the complete search index against the live baseline. Do not mark extra print variants or incomplete source metadata complete. Preserve source authority and distinct physical printing identity. This is a separate implementation, not provided by this snapshot tool.
3. Add owner-authorized canonical creation to the NEXUS runtime with signed bounded manifests, single-writer coordination, backups, transaction and rollback receipts. Do not repurpose the existing link-only importer or bypass rights controls.
4. Only after independent review, eligible artwork publication and normal release checks, publish coherent website indexes, binder registry, and Android packs with versioned manifests and live canaries. Repair the Pages checkout configuration through the supported runtime path.
5. Extend release discovery to recurring EN/JP source checks, deduplicated checkpoints and new-set alerts. Never treat a source listing as a successful production import.

This implementation is intentionally private-only. It contains no real images, customer data, source credentials, local machine paths, or production publishing logic.
