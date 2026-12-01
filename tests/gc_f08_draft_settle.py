"""gridclear-08 主链路（路径甲）：草案结算无封存快照不得升正。

夹具「无封存快照却升正结算草案」：
  1. 未封存任何出清快照时一键升正 -> 必须 409，正式结算零脏增；
  2. 仅存在试算快照（不可封存）时升正 -> 同样拒写；
  3. 草案号与快照号错位（异时段）不得借册升正；
  4. 封存齐套后升正 -> formal 行与封存快照号同事务可断言、不重影。
"""
from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import app
from db import connect, init_db


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc08_draft.db")
    init_db()
    yield


def _auth(c: TestClient, user: str = "dispatcher", password: str = "grid123") -> dict:
    tok = c.post("/api/login", json={"username": user, "password": password}).json()[
        "token"
    ]
    return {"Authorization": "Bearer " + tok}


def _periods(c: TestClient, h: dict) -> list[dict]:
    return c.get("/api/market/periods", headers=h).json()["items"]


def _make_draft(c: TestClient, h: dict, pid: int, unit: str = "U-TH-01") -> int:
    resp = c.post(
        "/api/settlements/draft",
        headers=h,
        json={
            "period_id": pid,
            "unit_code": unit,
            "energy_mwh": 10.0,
            "price_yuan_mwh": 300.0,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["id"]


def _formal_rows(pid: int) -> list:
    with connect() as conn:
        return conn.execute(
            "SELECT * FROM settlement_entries WHERE period_id=? AND entry_kind='formal'",
            (pid,),
        ).fetchall()


def _seal_a_snapshot(c: TestClient, h: dict, pid: int) -> int:
    c.post(f"/api/gates/{pid}/close", headers=h)
    run = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    ).json()
    snap_id = run["snapshot_id"]
    seal = c.post(f"/api/snapshots/{snap_id}/seal", headers=h)
    assert seal.status_code == 200, seal.text
    return snap_id


def test_promote_without_sealed_snapshot_is_rejected_and_zero_formal():
    """复现夹具：无封存快照却升正结算草案 —— 必须整笔失败、正式结算无脏增。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _periods(c, h)[0]["id"]
    draft_id = _make_draft(c, h, pid)

    before = len(_formal_rows(pid))
    resp = c.post("/api/settlements/promote", headers=h, json={"period_id": pid})

    assert resp.status_code == 409, resp.text
    # 正式区零脏增
    assert len(_formal_rows(pid)) == before
    with connect() as conn:
        row = conn.execute(
            "SELECT entry_kind, snapshot_id FROM settlement_entries WHERE id=?",
            (draft_id,),
        ).fetchone()
        # 草案保持草案、不得被静默改成 formal
        assert row["entry_kind"] == "draft"
        assert row["snapshot_id"] is None


def test_trial_only_snapshot_cannot_back_promotion():
    """只有试算快照（永不可封存）时，升正仍须拒写正式结算。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _periods(c, h)[0]["id"]
    _make_draft(c, h, pid)
    trial = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "trial"},
    )
    assert trial.status_code == 200
    assert c.post(
        "/api/snapshots/" + str(trial.json()["snapshot_id"]) + "/seal", headers=h
    ).status_code == 409

    resp = c.post("/api/settlements/promote", headers=h, json={"period_id": pid})
    assert resp.status_code == 409
    assert len(_formal_rows(pid)) == 0


def test_concurrent_promote_single_write_port_blocks_second_request(monkeypatch):
    """甲路单写口：并发两升正请求不得双成，败者须 409 卡位冲突，正式区不双影。"""
    import settlements_svc

    monkeypatch.setattr(settlements_svc, "PROMOTE_CONTENTION_DELAY", 0.5)
    c = TestClient(app)
    h = _auth(c)
    pid = _periods(c, h)[0]["id"]
    _make_draft(c, h, pid, unit="U-TH-01")
    snap_id = _seal_a_snapshot(c, h, pid)

    barrier = threading.Barrier(2)
    outcomes: list[int] = []
    olock = threading.Lock()

    def fire():
        cc = TestClient(app)
        hh = _auth(cc)
        barrier.wait()
        r = cc.post("/api/settlements/promote", headers=hh, json={"period_id": pid})
        with olock:
            outcomes.append(r.status_code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(fire), pool.submit(fire)]
        [f.result() for f in futs]

    assert sorted(outcomes) == [200, 409], outcomes
    with connect() as conn:
        formal = conn.execute(
            "SELECT COUNT(*) c, MIN(snapshot_id) mn, MAX(snapshot_id) mx FROM settlement_entries WHERE period_id=? AND entry_kind='formal'",
            (pid,),
        ).fetchone()
        assert formal["c"] == 1
        assert formal["mn"] == formal["mx"] == snap_id


def test_promote_without_sealed_snapshot_leaves_no_lock_and_no_audit():
    """甲路：无快照升正整事务失败，连「草案升正卡位」争用痕与升正审计都不得残留。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _periods(c, h)[0]["id"]
    _make_draft(c, h, pid)

    resp = c.post("/api/settlements/promote", headers=h, json={"period_id": pid})
    assert resp.status_code == 409

    with connect() as conn:
        locks = conn.execute(
            "SELECT COUNT(*) c FROM row_locks WHERE lock_key=?",
            (f"草案升正卡位:period:{pid}",),
        ).fetchone()["c"]
        assert locks == 0
        promote_audits = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='草案升正'"
        ).fetchone()["c"]
        assert promote_audits == 0


def test_promote_holds_card_slot_for_binding_then_releases_after_commit():
    """甲路：升正在同事务内核验封存并把 formal 行绑定到封存快照号，提交后释放卡位。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _periods(c, h)[0]["id"]
    draft_id = _make_draft(c, h, pid, unit="U-TH-01")
    snap_id = _seal_a_snapshot(c, h, pid)

    resp = c.post("/api/settlements/promote", headers=h, json={"period_id": pid})
    assert resp.status_code == 200, resp.text
    assert resp.json()["snapshot_id"] == snap_id

    with connect() as conn:
        # 草案号 -> 快照正式行：同事务绑定可断言
        row = conn.execute(
            "SELECT entry_kind, snapshot_id FROM settlement_entries WHERE id=?",
            (draft_id,),
        ).fetchone()
        assert row["entry_kind"] == "formal"
        assert row["snapshot_id"] == snap_id
        snap = conn.execute(
            "SELECT period_id, snapshot_status FROM clearing_snapshots WHERE id=?",
            (snap_id,),
        ).fetchone()
        assert snap["snapshot_status"] == "sealed"
        assert snap["period_id"] == pid
        audit = conn.execute(
            "SELECT detail_json FROM audit_logs WHERE action='草案升正' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert f'"snapshot_id": {snap_id}' in audit["detail_json"]


def test_sealed_snapshot_of_other_period_cannot_promote_draft():
    """草案号与快照号错位：B 时段封存的快照不得拿来给 A 时段草案升正。"""
    c = TestClient(app)
    h = _auth(c)
    periods = _periods(c, h)
    pid_a, pid_b = periods[0]["id"], periods[1]["id"]
    _make_draft(c, h, pid_a)
    # 只在 B 时段封存
    sealed_b = _seal_a_snapshot(c, h, pid_b)
    assert sealed_b > 0

    resp = c.post("/api/settlements/promote", headers=h, json={"period_id": pid_a})
    assert resp.status_code == 409
    assert len(_formal_rows(pid_a)) == 0


def test_promote_after_seal_binds_snapshot_id_in_one_transaction_no_double_shadow():
    """封存齐套后升正：formal 行必须带本时段封存快照号，且无重复双影。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _periods(c, h)[0]["id"]
    draft_id = _make_draft(c, h, pid, unit="U-TH-01")
    snap_id = _seal_a_snapshot(c, h, pid)

    resp = c.post("/api/settlements/promote", headers=h, json={"period_id": pid})
    assert resp.status_code == 200, resp.text
    assert resp.json()["promoted"] == 1
    assert resp.json()["snapshot_id"] == snap_id

    with connect() as conn:
        row = conn.execute(
            "SELECT entry_kind, snapshot_id FROM settlement_entries WHERE id=?",
            (draft_id,),
        ).fetchone()
        # 草案号与快照正式行同事务可断言
        assert row["entry_kind"] == "formal"
        assert row["snapshot_id"] == snap_id
        snap = conn.execute(
            "SELECT period_id, snapshot_status FROM clearing_snapshots WHERE id=?",
            (snap_id,),
        ).fetchone()
        assert snap["period_id"] == pid
        assert snap["snapshot_status"] == "sealed"
        # 同一草案只允许一行 formal，禁止双影
        dup = conn.execute(
            """SELECT COUNT(*) c FROM settlement_entries
               WHERE period_id=? AND unit_code='U-TH-01' AND entry_kind='formal'""",
            (pid,),
        ).fetchone()["c"]
        assert dup == 1

    # 已无草案，再次升正应 404 而非再插 formal
    again = c.post("/api/settlements/promote", headers=h, json={"period_id": pid})
    assert again.status_code == 404
    assert len(_formal_rows(pid)) == 1
