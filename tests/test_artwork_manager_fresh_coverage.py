"""Offline tests for artwork recovery coordinator: no network or live data writes."""
from __future__ import annotations

import argparse
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import run_en_jp_image_independence_gap_pipeline as manager


def snapshot(missing=0, missing_local=0):
    return {
        "totalCards": 4, "en": {"total": 2}, "ja": {"total": 2},
        "hostedCount": 4 - missing, "missingCount": missing,
        "localMasterCount": 4 - missing_local,
        "missingMasterCount": missing_local, "missingDisplayCount": 0,
        "hashMismatchCount": 0, "duplicateCanonicalCount": 0,
        "emptyCanonicalCount": 0, "duplicatePublicUrlCount": 0,
        "duplicateHostedKeyCount": 0,
        "gates": {"all_hosted_cdn": not missing, "no_duplicate_canonicals": True,
                  "no_empty_canonicals": True, "master_covers_all": not missing_local,
                  "hashes_match": True, "no_duplicate_cdn_mappings": True,
                  "cdn_reachable": True},
        "allGatesPassed": not (missing or missing_local),
    }


def fresh(s):
    return s, manager.assess(s)


def args(**kw):
    return argparse.Namespace(**{"limit": 100, "report_only": False,
                                 "apply": False, "upload": False, **kw})


class FreshArtworkTests(unittest.TestCase):
    def test_missing_snapshot_is_not_complete(self):
        for s in ({}, None, {"totalCards": 0}):
            with self.subTest(s=s), self.assertRaises(ValueError):
                manager.assess(s)

    def test_empty_language_fails(self):
        s = snapshot()
        s["en"]["total"] = 0
        with self.assertRaises(ValueError):
            manager.assess(s)

    def test_bad_count_fails(self):
        for value in (-1, True, "4", 5):
            s = snapshot()
            s["hostedCount"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                manager.assess(s)

    def test_missing_or_inconsistent_gates_fail(self):
        s = snapshot()
        del s["gates"]["hashes_match"]
        with self.assertRaises(ValueError):
            manager.assess(s)
        s = snapshot()
        s["allGatesPassed"] = False
        with self.assertRaises(ValueError):
            manager.assess(s)

    def test_binding_presence_is_not_render_verification(self):
        s = manager.assess(snapshot())
        self.assertEqual(s["status"], "local_coverage_complete")
        self.assertFalse(s["publicRenderVerified"])

    def test_hosted_but_missing_master_not_complete(self):
        self.assertEqual(manager.assess(snapshot(missing_local=1))["status"],
                         "local_master_gaps")

    def test_identity_conflict_blocks_resolver(self):
        s = snapshot(missing=1)
        s["duplicateCanonicalCount"] = 1
        s["gates"]["no_duplicate_canonicals"] = False
        with patch.object(manager, "fresh_snapshot", return_value=fresh(s)), \
             patch.object(manager, "run") as run:
            summary = {"steps": []}
            self.assertEqual(manager.orchestrate(args(), summary), 2)
            self.assertEqual(summary["status"], "identity_conflict")
            run.assert_not_called()

    def test_report_only_does_not_acquire(self):
        with patch.object(manager, "fresh_snapshot", return_value=fresh(snapshot(1))), \
             patch.object(manager, "run") as run:
            self.assertEqual(manager.orchestrate(args(report_only=True), {"steps": []}), 2)
            run.assert_not_called()

    def test_partial_acquisition_cannot_report_complete(self):
        with patch.object(manager, "fresh_snapshot", side_effect=[
            fresh(snapshot(2, 2)), fresh(snapshot(1, 1))
        ]), patch.object(manager, "run", return_value=0) as run:
            summary = {"steps": []}
            self.assertEqual(manager.orchestrate(args(), summary), 2)
            self.assertEqual(summary["status"], "binding_gaps")
            self.assertEqual(summary["newBindings"], 1)
            self.assertEqual(summary["newLocalMasters"], 1)
            self.assertEqual(run.call_count, 1)
            self.assertIn("--skip-hosted", run.call_args.args[0])

    def test_complete_requires_regression_after_work(self):
        with patch.object(manager, "fresh_snapshot", side_effect=[
            fresh(snapshot(1, 1)), fresh(snapshot())
        ]), patch.object(manager, "run", side_effect=[0, 1]):
            summary = {"steps": []}
            self.assertEqual(manager.orchestrate(args(), summary), 1)
            self.assertEqual(summary["status"], "regression_failed")

    def test_resolver_failure_no_apply(self):
        with patch.object(manager, "fresh_snapshot", return_value=fresh(snapshot(1))), \
             patch.object(manager, "run", return_value=7) as run:
            summary = {"steps": []}
            self.assertEqual(manager.orchestrate(args(upload=True, apply=True), summary), 7)
            self.assertEqual(summary["status"], "resolve_failed")
            self.assertEqual(run.call_count, 1)

    def test_fresh_snapshot_does_not_read_old_report(self):
        with patch.object(manager, "verify", return_value={"summary": snapshot(2)}) as verify:
            _, s = manager.fresh_snapshot()
            self.assertEqual(s["missingBindings"], 2)
            verify.assert_called_once_with(check_cdn=False, cdn_workers=1, hash_master=False)

    def test_failed_detection_writes_failure_receipt(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(manager, "REPORT", Path(tmp)), \
             patch.object(manager, "fresh_snapshot", side_effect=ValueError("bad input")), \
             patch.object(manager, "write_summary") as write:
            self.assertEqual(manager.main(["--report-only"]), 2)
            self.assertEqual(write.call_args.args[0]["status"], "snapshot_or_pipeline_failed")

    def test_concurrent_run_does_not_replace_receipt(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(manager, "REPORT", Path(tmp)):
            lock = manager.FileLock(str(Path(tmp) / "en_jp_gap_pipeline.lock"))
            with lock, patch.object(manager, "fresh_snapshot") as verify:
                self.assertEqual(manager.main(["--report-only"]), 2)
                verify.assert_not_called()


if __name__ == "__main__":
    unittest.main()
