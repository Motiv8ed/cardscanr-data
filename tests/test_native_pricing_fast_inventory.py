from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from cardscanr_market_engine import native_windows_pricing_browser as browser


def fixture(monkeypatch, *, rows=None):
    row=SimpleNamespace(status="LISTEN",laddr=SimpleNamespace(ip="127.0.0.1",port=9232),pid=42)
    ps=Mock(CONN_LISTEN="LISTEN");ps.net_connections.return_value=[row] if rows is None else rows
    process=Mock();process.create_time.return_value=123.;process.is_running.return_value=True;process.exe.return_value=r"C:\chrome.exe";process.cmdline.return_value=[r"C:\chrome.exe","--flag"]
    from contextlib import nullcontext
    process.oneshot.side_effect=nullcontext;ps.Process.return_value=process
    monkeypatch.setattr(browser,"_process_session",lambda pid:1)
    return ps,process,row


def test_fast_inventory_fresh_complete_identity(monkeypatch):
    ps,process,row=fixture(monkeypatch)
    inventory=browser._native_inventory(ps)
    assert inventory=={"listeners":[{"address":"127.0.0.1","port":9232,"pid":42}],"processes":[{"pid":42,"session":1,"executable":r"C:\chrome.exe","argv":[r"C:\chrome.exe","--flag"]}]}
    assert ps.net_connections.call_count==2
    assert all(c.kwargs=={"kind":"tcp"} for c in ps.net_connections.call_args_list)
    row.laddr.ip="0.0.0.0"
    assert browser._native_inventory(ps)["listeners"][0]["address"]=="0.0.0.0"


def test_fast_inventory_reports_both_families_and_multiple_owners(monkeypatch):
    ps,_,row=fixture(monkeypatch)
    ps.net_connections.return_value=[row,SimpleNamespace(status="LISTEN",laddr=SimpleNamespace(ip="::1",port=9232),pid=43)]
    assert {x["pid"] for x in browser._native_inventory(ps)["listeners"]}=={42,43}


def test_fast_inventory_rejects_missing_pid(monkeypatch):
    ps,_,row=fixture(monkeypatch);row.pid=None
    with pytest.raises(RuntimeError,match="PID unavailable"):browser._native_inventory(ps)


def test_fast_inventory_rejects_replaced_process(monkeypatch):
    ps,proc,_=fixture(monkeypatch);proc.create_time.side_effect=[123.,124.]
    with pytest.raises(RuntimeError,match="process changed"):browser._native_inventory(ps)


def test_fast_inventory_rejects_listener_change(monkeypatch):
    ps,_,row=fixture(monkeypatch);ps.net_connections.side_effect=[[row],[]]
    with pytest.raises(RuntimeError,match="inventory changed"):browser._native_inventory(ps)


def test_fast_inventory_access_failure_propagates(monkeypatch):
    ps,proc,_=fixture(monkeypatch);proc.cmdline.side_effect=PermissionError("denied")
    with pytest.raises(PermissionError):browser._native_inventory(ps)


def test_no_listener_is_not_fabricated(monkeypatch):
    ps,_,_=fixture(monkeypatch,rows=[])
    assert browser._native_inventory(ps)=={"listeners":[],"processes":[]}
