"""Persistent, private artwork job evidence ledger (no publication authority)."""
import sqlite3
from contextlib import closing
from datetime import datetime, timezone

STAGES = ("verified", "downloaded", "hosted", "bound", "web_rendered", "android_rendered")
REQUIRES = {"verified": (), "downloaded": ("verified",),
            "hosted": ("downloaded",), "bound": ("hosted",),
            "web_rendered": ("bound",), "android_rendered": ("bound",)}


class ArtworkLedger:
    def __init__(self, path):
        self.path = str(path)
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS artwork_evidence (
                identity TEXT NOT NULL, revision TEXT NOT NULL,
                stage TEXT NOT NULL, evidence TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                PRIMARY KEY(identity, revision, stage))""")

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def record(self, identity, revision, stage, evidence):
        """Record evidence from a trusted adapter, never inferred from job exit."""
        if stage not in STAGES:
            raise ValueError("unknown_stage")
        if any(not isinstance(v, str) or not v.strip()
               for v in (identity, revision, evidence)):
            raise ValueError("missing_evidence")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            rows = dict(db.execute(
                "SELECT stage,evidence FROM artwork_evidence WHERE identity=? AND revision=?",
                (identity, revision)))
            if not all(s in rows for s in REQUIRES[stage]):
                raise ValueError("missing_prerequisite")
            if stage in rows:
                if rows[stage] != evidence:
                    raise ValueError("conflicting_evidence")
                return False
            db.execute("INSERT INTO artwork_evidence VALUES (?,?,?,?,?)",
                       (identity, revision, stage, evidence,
                        datetime.now(timezone.utc).isoformat()))
            return True

    def status(self, identity, revision):
        with closing(self.connect()) as db:
            rows = dict(db.execute(
                "SELECT stage,evidence FROM artwork_evidence WHERE identity=? AND revision=?",
                (identity, revision)))
        return {"stages": {s: s in rows for s in STAGES},
                "complete": all(s in rows for s in STAGES),
                "evidence": rows}
