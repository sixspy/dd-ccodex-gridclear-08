"""gridclear-08 假绿链路：结算流水页不得把无封存快照的草案映成「可升正」假绿。

假绿分属不同服务（结算服务的可升正判定 + 前端流水页按钮），
与主链路的整笔拒写是两处独立缺陷，故独立成红，禁止单点救齐。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import app
from db import init_db


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc08_mirage.db")
    init_db()
    yield


def _auth(c: TestClient) -> dict:
    tok = c.post(
        "/api/login", json={"username": "dispatcher", "password": "grid123"}
    ).json()["token"]
    return {"Authorization": "Bearer " + tok}


def _periods(c: TestClient, h: dict) -> list[dict]:
    return c.get("/api/market/periods", headers=h).json()["items"]


def _draft(c: TestClient, h: dict, pid: int) -> None:
    r = c.post(
        "/api/settlements/draft",
        headers=h,
        json={
            "period_id": pid,
            "unit_code": "U-TH-01",
            "energy_mwh": 8.0,
            "price_yuan_mwh": 320.0,
        },
    )
    assert r.status_code == 200


def test_ledger_marks_period_not_promotable_without_sealed_snapshot():
    """无封存快照：流水页可升正判定必须为 false，按钮不许呈现可点假绿。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _periods(c, h)[0]["id"]
    _draft(c, h, pid)

    resp = c.get("/api/settlements/ledger", headers=h)
    assert resp.status_code == 200
    data = resp.json()
    assert data["promotion_eligible"].get(str(pid)) is False


def test_ledger_marks_period_promotable_only_with_seal_and_draft():
    """封存齐套且仍有草案：可升正才为 true；升正后回落到 false。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _periods(c, h)[0]["id"]
    _draft(c, h, pid)

    c.post(f"/api/gates/{pid}/close", headers=h)
    run = c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "formal"},
    ).json()
    c.post(f"/api/snapshots/{run['snapshot_id']}/seal", headers=h)

    eligible = c.get("/api/settlements/ledger", headers=h).json()[
        "promotion_eligible"
    ]
    assert eligible.get(str(pid)) is True

    promoted = c.post("/api/settlements/promote", headers=h, json={"period_id": pid})
    assert promoted.status_code == 200
    after = c.get("/api/settlements/ledger", headers=h).json()[
        "promotion_eligible"
    ]
    assert after.get(str(pid)) is False


def test_trial_snapshot_keeps_period_not_promotable():
    """试算快照不构成封存，可升正判定保持 false。"""
    c = TestClient(app)
    h = _auth(c)
    pid = _periods(c, h)[0]["id"]
    _draft(c, h, pid)
    c.post(
        "/api/clearings/run",
        headers=h,
        json={"period_id": pid, "run_mode": "trial"},
    )
    eligible = c.get("/api/settlements/ledger", headers=h).json()[
        "promotion_eligible"
    ]
    assert eligible.get(str(pid)) is False
