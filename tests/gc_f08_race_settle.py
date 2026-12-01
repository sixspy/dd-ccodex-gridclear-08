"""gridclear-08 争用链路：两路并发抢「草案升正卡位」，禁止无锁双成。

只记结算升正争用痕（row_locks / 审计），正式结算栏不得因争用落双份。
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db

P6_PRESSURE_TARGET = 120  # P6 压迫目标 > 110


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc08_race.db")
    init_db()
    yield


def _auth(c: TestClient) -> dict:
    tok = c.post(
        "/api/login", json={"username": "dispatcher", "password": "grid123"}
    ).json()["token"]
    return {"Authorization": "Bearer " + tok}


def _ready_period(c: TestClient, h: dict) -> int:
    pid = c.get("/api/market/periods", headers=h).json()["items"][0]["id"]
    c.post(
        "/api/settlements/draft",
        headers=h,
        json={
            "period_id": pid,
            "unit_code": "U-TH-01",
            "energy_mwh": 12.0,
            "price_yuan_mwh": 290.0,
        },
    )
    c.post(f"/api/gates/{pid}/close", headers=h)
    run = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    ).json()
    assert c.post(f"/api/snapshots/{run['snapshot_id']}/seal", headers=h).status_code == 200
    return pid


def _promote() -> tuple[int, dict]:
    c = TestClient(app)
    h = _auth(c)
    pid = c.get("/api/market/periods", headers=h).json()["items"][0]["id"]
    r = c.post("/api/settlements/promote", headers=h, json={"period_id": pid})
    return r.status_code, (r.json() if r.headers.get("content-type", "").startswith("application/json") else {})


def test_concurrent_promote_single_winner_no_double_formal(monkeypatch):
    """双请求同抢一个时段的升正卡位：恰好一胜（200）一败（409），formal 不双份。"""
    import settlements_svc

    monkeypatch.setattr(settlements_svc, "PROMOTE_CONTENTION_DELAY", 0.5)
    setup = TestClient(app)
    h = _auth(setup)
    pid = _ready_period(setup, h)

    barrier = threading.Barrier(2)
    results: list[tuple[int, dict]] = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        status, body = _promote()
        with lock:
            results.append((status, body))

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(worker), pool.submit(worker)]
        [f.result() for f in futs]

    statuses = sorted(s for s, _ in results)
    assert statuses == [200, 409], results

    with connect() as conn:
        formal = conn.execute(
            "SELECT COUNT(*) c FROM settlement_entries WHERE period_id=? AND entry_kind='formal'",
            (pid,),
        ).fetchone()["c"]
        drafts = conn.execute(
            "SELECT COUNT(*) c FROM settlement_entries WHERE period_id=? AND entry_kind='draft'",
            (pid,),
        ).fetchone()["c"]
        # 正式结算栏禁落双份
        assert formal == 1
        assert drafts == 0
        # 卡位痕迹键位固定为「草案升正卡位」；成功提交后主动释放、无残留
        lock_rows = conn.execute(
            "SELECT lock_key, holder FROM row_locks WHERE lock_key=?",
            (f"草案升正卡位:period:{pid}",),
        ).fetchall()
        assert len(lock_rows) == 0
        # 争用痕持久落在审计册，正式结算栏禁落
        contention = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='争用失败' AND target=?",
            (f"草案升正卡位:period:{pid}",),
        ).fetchone()["c"]
        assert contention == 1


def test_p6_pressure_no_snapshot_never_creates_formal():
    """P6 压迫（>110 次并发升正）：无封存快照下正式结算始终零增、无锁泄漏式双成。"""
    setup = TestClient(app)
    h = _auth(setup)
    pid = setup.get("/api/market/periods", headers=h).json()["items"][0]["id"]
    setup.post(
        "/api/settlements/draft",
        headers=h,
        json={
            "period_id": pid,
            "unit_code": "U-TH-01",
            "energy_mwh": 5.0,
            "price_yuan_mwh": 300.0,
        },
    )
    # 刻意不封存快照

    outcomes: list[int] = []
    olock = threading.Lock()

    def hammer():
        c = TestClient(app)
        hh = _auth(c)
        r = c.post("/api/settlements/promote", headers=hh, json={"period_id": pid})
        with olock:
            outcomes.append(r.status_code)

    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(lambda _: hammer(), range(P6_PRESSURE_TARGET)))

    assert len(outcomes) == P6_PRESSURE_TARGET
    assert P6_PRESSURE_TARGET > 110
    # 全部拒写，无一例 200 假升正
    assert set(outcomes) == {409}, {s: outcomes.count(s) for s in set(outcomes)}
    with connect() as conn:
        formal = conn.execute(
            "SELECT COUNT(*) c FROM settlement_entries WHERE period_id=? AND entry_kind='formal'",
            (pid,),
        ).fetchone()["c"]
        assert formal == 0
        drafts = conn.execute(
            "SELECT entry_kind FROM settlement_entries WHERE period_id=?", (pid,)
        ).fetchall()
        assert all(r["entry_kind"] == "draft" for r in drafts)
