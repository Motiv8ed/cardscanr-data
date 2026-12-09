import json
import subprocess
from types import SimpleNamespace

import pytest

from scripts.report_ebay_pricing_health import (
    _count_python_workers,
    _logical_python_worker_pids,
)

VENV = r"D:\CardScanR\.venv\Scripts\python.exe"
BASE = r"C:\Python314\python.exe"
WORKER = "python workers/market_price_worker.py"


def row(pid, parent_pid, exe, command=WORKER):
    return {
        "ProcessId": pid,
        "ParentProcessId": parent_pid,
        "ExecutablePath": exe,
        "CommandLine": command,
    }


def test_windows_redirector_and_interpreter_are_one_worker():
    assert _logical_python_worker_pids([row(11, 1, VENV), row(12, 11, BASE)]) == [12]


def test_two_independent_worker_pairs_remain_duplicates():
    rows = [row(11, 1, VENV), row(12, 11, BASE), row(21, 1, VENV), row(22, 21, BASE)]
    assert _logical_python_worker_pids(rows) == [12, 22]


@pytest.mark.parametrize(
    "parent, child",
    [
        (row(11, 1, BASE), row(12, 11, BASE)),
        (row(11, 1, VENV), row(12, 11, VENV)),
        (row(11, 1, VENV), row(12, 11, BASE, WORKER + " --once")),
        (row(11, 1, None), row(12, 11, BASE)),
        (row(11, 1, VENV), row(12, 1, BASE)),
        (row(11, 1, VENV, ""), row(12, 11, BASE, "")),
    ],
)
def test_ambiguous_relationships_do_not_hide_workers(parent, child):
    assert _logical_python_worker_pids([parent, child]) == [11, 12]


def test_matching_sibling_children_are_still_two_workers():
    rows = [row(11, 1, VENV), row(12, 11, BASE), row(13, 11, BASE)]
    assert _logical_python_worker_pids(rows) == [12, 13]


@pytest.mark.parametrize(
    "payload, expected",
    [(row(12, 11, BASE), [12]), ([row(11, 1, VENV), row(12, 11, BASE)], [12]), (None, [])],
)
def test_process_json_count(monkeypatch, payload, expected):
    def run(command, **kwargs):
        assert "ParentProcessId" in command[-1]
        assert "ConvertTo-Json" in command[-1]
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload))
    monkeypatch.setattr(subprocess, "run", run)
    assert _count_python_workers("workers/market_price_worker.py") == expected


def test_process_probe_failure_is_not_healthy(monkeypatch):
    monkeypatch.setattr(
        subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout=json.dumps(row(12, 11, BASE))),
    )
    assert _count_python_workers("workers/market_price_worker.py") == []
