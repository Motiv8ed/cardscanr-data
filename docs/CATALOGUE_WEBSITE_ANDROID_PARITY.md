# Website and Android catalogue parity

English and Japanese website listings should be represented in the corresponding
Android catalogue packs. Destination-specific artwork policies and optional
Japanese downloads are separate from identity coverage. A missing artwork link
does not imply a missing card, and an existing base card does not prove a foil,
stamp, or other physical printing is installed.

## Check two exact release inputs

Use a sealed website candidate's full static `dist` and the EN/JA SQLite files
whose SHA-256 hashes match the candidate or active Android pack manifest. Japan
is `jp` in website files and `ja` in app descriptors. Canonical IDs are not
rewritten.

```sh
python tools/check_catalogue_surface_parity.py \
  --website-dist /sealed/website/dist \
  --app-manifest /sealed/app/catalogue.packs.manifest.json \
  --en-pack /sealed/app/en.sqlite --ja-pack /sealed/app/ja.sqlite \
  --report /sealed/evidence/catalogue-surface-parity.json
```

The report distinguishes exact identity coverage, missing physical IDs, website
artwork placeholders, and app-only IDs. It is not a subtraction of the manifest
counts. An unmatched exact ID can still be represented under a verified legacy
alias; it is not a confirmed missing printing until reconciled. Do not delete
app-only records. If an independently reviewed alias is necessary, pass a
`--crosswalk` JSON array of `websiteId`, `appCanonicalBaseId`, and a short
`evidence` string. Same-name or superficially similar collector numbers alone
are not evidence.

## Release sequence

1. Keep verified card identities and approved assets in the shared catalogue
   source. Materialize the website and Android outputs from the same release
   input rather than scraping one output to populate the other.
2. During backlog catch-up, put the proposed new website identities in a JSON
   array and pass it as `--required-website-ids`. An omitted new identity fails
   the check. Once the backlog is reconciled, add `--require-parity` for every
   release. Exit 2 means a required identity is absent; exit 1 means the inputs
   are invalid.
3. Test the sealed website and Android outputs independently, including exact
   collector numbers, printed-language aliases, actual pack install/lookup, and
   placeholder behavior. Do not loosen the app's artwork gate to make a parity
   check pass. Where a metadata-only app row cannot yet be represented, retain the
   release hold with the exact affected IDs and fix that policy or renderer
   separately.
4. Keep the active rollback receipts for both publication paths. Automate the
   release gate only once the build paths take the same source input; this
   checker is offline and does not deploy, switch endpoints, or delete records.

## Build both outputs from one source

Run `tools/build_shared_catalogue_release.py` with the reviewed monolithic
canonical SQLite snapshot, its exact SHA-256, the checked-out website
`build_catalogue_shards.py`, a fresh local output folder, and a release ID.
The Android builder consumes the source directly. The website adapter projects
those same identities and printed values (including Japanese native names and
explicit physical printing IDs) into the format the existing website builder
expects. A matching identity report is required before the local receipt is
written. This tool does not publish anything.

For a full candidate, provide the exact sealed website floor via
`--existing-website` and the active mobile floor via `--existing-app-manifest`,
`--existing-en-pack` and `--existing-ja-pack`. These reject any drop from
existing surfaces, including currently app-only printings. A small preview can
omit the baseline flags, but its receipt is never approval to replace the live
catalogues. If the canonical snapshot contains several physical rows under one
base ID, stop and model those separately rather than collapsing them.
