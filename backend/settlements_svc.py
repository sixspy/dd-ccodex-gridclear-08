"""结算流水：正式须已封存快照；支持草案与升正。

gridclear-08（路径甲）：草案升正单写口。
升正在同一事务内先抢「草案升正卡位」行锁、再核验本时段已封存快照，
任一不满足则整事务回滚，正式结算零脏增；绝不新增影子结算写口。
"""
from __future__ import annotations

import json
import sqlite3
import time

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from auth import AuthHeader, require_dispatcher
from db import connect, now_iso, sealed_snapshot_for_period, write_audit

router = APIRouter(tags=["settlements"])

# 草案升正单写口卡位键（按交割时段分册），争用痕只落 row_locks/审计，不落正式结算栏
PROMOTE_LOCK_PREFIX = "草案升正卡位:period:"

# 卡位持有窗口内的延迟缝：生产为 0；并发测试可注入，以稳定复现抢锁冲突
PROMOTE_CONTENTION_DELAY = 0.0


class FormalPostIn(BaseModel):
    period_id: int


class DraftIn(BaseModel):
    period_id: int
    unit_code: str
    energy_mwh: float
    price_yuan_mwh: float


class PromoteIn(BaseModel):
    period_id: int


def _amount(energy: float, price: float) -> float:
    return round(energy * price, 2)


def _promote_lock_key(period_id: int) -> str:
    return f"{PROMOTE_LOCK_PREFIX}{period_id}"


def _promotion_eligibility(conn: sqlite3.Connection) -> dict[str, bool]:
    """服务端可升正判定：时段须同时存在草案与本时段已封存快照。

    供结算流水页渲染，避免把无封存快照的草案映成可升正假绿。
    """
    rows = conn.execute(
        """SELECT dp.id AS period_id,
                  EXISTS(
                    SELECT 1 FROM settlement_entries se
                    WHERE se.period_id=dp.id AND se.entry_kind='draft'
                  ) AS has_draft,
                  EXISTS(
                    SELECT 1 FROM clearing_snapshots cs
                    WHERE cs.period_id=dp.id AND cs.snapshot_status='sealed'
                  ) AS has_seal
           FROM delivery_periods dp"""
    ).fetchall()
    eligible: dict[str, bool] = {}
    for r in rows:
        # 仅对出现过草案/结算的时段给出判定；草案升正后自然回落 false，而非缺键
        eligible[str(r["period_id"])] = bool(r["has_draft"] and r["has_seal"])
    return eligible


@router.get("/api/settlements/ledger")
def ledger(authorization: AuthHeader):
    from auth import require_user

    require_user(authorization)
    with connect() as conn:
        rows = conn.execute(
            """SELECT se.*, dp.period_code, md.trade_date
               FROM settlement_entries se
               JOIN delivery_periods dp ON dp.id=se.period_id
               JOIN market_days md ON md.id=dp.market_day_id
               ORDER BY se.id DESC LIMIT 200"""
        ).fetchall()
        promotion_eligible = _promotion_eligibility(conn)
    return {"items": [dict(r) for r in rows], "promotion_eligible": promotion_eligible}


@router.post("/api/settlements/draft")
def draft_settlement(body: DraftIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    amt = _amount(body.energy_mwh, body.price_yuan_mwh)
    with connect() as conn:
        if not conn.execute(
            "SELECT id FROM delivery_periods WHERE id=?", (body.period_id,)
        ).fetchone():
            raise HTTPException(404, "交割时段不存在")
        cur = conn.execute(
            """INSERT INTO settlement_entries(period_id,unit_code,energy_mwh,price_yuan_mwh,
               amount_yuan,entry_kind,snapshot_id,created_at,created_by)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                body.period_id,
                body.unit_code,
                body.energy_mwh,
                body.price_yuan_mwh,
                amt,
                "draft",
                None,
                now_iso(),
                user,
            ),
        )
        write_audit(conn, user, "结算草案", f"period:{body.period_id}", {"id": cur.lastrowid})
        conn.commit()
    return {"id": cur.lastrowid, "entry_kind": "draft", "amount_yuan": amt}


@router.post("/api/settlements/promote")
def promote_drafts(body: PromoteIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    lock_key = _promote_lock_key(body.period_id)

    # 1) 单写口卡位：独立短事务原子抢占。并发败者在此唯一约束冲突，
    #    不会被库级写锁串行化后误判为「无草案」，争用痕只落 row_locks/审计。
    gate = connect()
    try:
        gate.execute(
            """INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds)
               VALUES (?,?,?,?)""",
            (lock_key, user, now_iso(), 300),
        )
        gate.commit()
    except sqlite3.IntegrityError:
        gate.rollback()
        gate.close()
        with connect() as audit_conn:
            holder = audit_conn.execute(
                "SELECT holder FROM row_locks WHERE lock_key=?", (lock_key,)
            ).fetchone()
            write_audit(
                audit_conn,
                user,
                "争用失败",
                lock_key,
                {"holder": holder["holder"] if holder else None},
            )
            audit_conn.commit()
        raise HTTPException(409, "草案升正卡位被占用，请勿重复升正")
    gate.close()

    # 卡位持有窗口延迟缝（生产为 0），供并发测试稳定复现争用
    if PROMOTE_CONTENTION_DELAY:
        time.sleep(PROMOTE_CONTENTION_DELAY)

    # 2) 抢到卡位后，在同一写事务内核验封存快照并把草案号绑定到快照正式行
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        sealed = sealed_snapshot_for_period(conn, body.period_id)
        if not sealed:
            conn.rollback()
            _release_slot(lock_key, user)
            raise HTTPException(409, "无已封存出清快照，不可升正")

        drafts = conn.execute(
            """SELECT id, unit_code, energy_mwh, price_yuan_mwh, amount_yuan
               FROM settlement_entries WHERE period_id=? AND entry_kind='draft'""",
            (body.period_id,),
        ).fetchall()
        if not drafts:
            conn.rollback()
            _release_slot(lock_key, user)
            raise HTTPException(404, "无可升正草案")

        promoted = 0
        for d in drafts:
            # 3) 草案号与快照号同册绑定：formal 行必须落在封存快照所属时段
            conn.execute(
                """UPDATE settlement_entries SET entry_kind='formal', snapshot_id=?, created_by=?
                   WHERE id=? AND period_id=? AND entry_kind='draft'""",
                (sealed["id"], user, d["id"], sealed["period_id"]),
            )
            promoted += 1

        # 同事务可断言：每个新 formal 行的 snapshot_id 都指向该封存快照
        bound = conn.execute(
            """SELECT COUNT(*) c FROM settlement_entries
               WHERE period_id=? AND entry_kind='formal' AND snapshot_id=?""",
            (body.period_id, sealed["id"]),
        ).fetchone()["c"]
        if bound < promoted:
            conn.rollback()
            _release_slot(lock_key, user)
            raise HTTPException(409, "草案号与快照号错位，升正已撤销")

        write_audit(
            conn,
            user,
            "草案升正",
            f"period:{body.period_id}",
            {"count": promoted, "snapshot_id": sealed["id"], "lock_key": lock_key},
        )
        conn.commit()
    except HTTPException:
        raise
    except sqlite3.OperationalError as exc:
        conn.rollback()
        _release_slot(lock_key, user)
        raise HTTPException(409, f"草案升正卡位争用，请重试: {exc}") from exc
    except Exception:
        # 兜底：任何意外都先回滚并释放卡位，绝不留残锁或半升正
        conn.rollback()
        _release_slot(lock_key, user)
        raise
    finally:
        conn.close()

    # 升正提交成功后释放卡位，该时段后续新草案仍可再次升正
    _release_slot(lock_key, user)
    return {"promoted": promoted, "snapshot_id": sealed["id"]}


def _release_slot(lock_key: str, holder: str) -> None:
    with connect() as rel:
        rel.execute(
            "DELETE FROM row_locks WHERE lock_key=? AND holder=?", (lock_key, holder)
        )
        rel.commit()


@router.post("/api/settlements/post_formal")
def post_formal(body: FormalPostIn, authorization: AuthHeader):
    user = require_dispatcher(authorization)
    with connect() as conn:
        sealed = sealed_snapshot_for_period(conn, body.period_id)
        if not sealed:
            raise HTTPException(409, "未封存边际出清快照，禁止正式结算回写")

        before = conn.execute(
            """SELECT COUNT(*) c, COALESCE(SUM(energy_mwh),0) e
               FROM settlement_entries WHERE period_id=? AND entry_kind='formal'""",
            (body.period_id,),
        ).fetchone()

        detail = json.loads(sealed["detail_json"])
        slices = detail.get("slices") or []
        if not slices:
            raise HTTPException(400, "封存快照无出清段")

        inserted = 0
        for sl in slices:
            energy = float(sl["cleared_mwh"])
            price = float(sealed["marginal_price"])
            conn.execute(
                """INSERT INTO settlement_entries(period_id,unit_code,energy_mwh,price_yuan_mwh,
                   amount_yuan,entry_kind,snapshot_id,created_at,created_by)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    body.period_id,
                    sl["unit_code"],
                    energy,
                    price,
                    _amount(energy, price),
                    "formal",
                    sealed["id"],
                    now_iso(),
                    user,
                ),
            )
            inserted += 1

        after = conn.execute(
            """SELECT COUNT(*) c, COALESCE(SUM(energy_mwh),0) e
               FROM settlement_entries WHERE period_id=? AND entry_kind='formal'""",
            (body.period_id,),
        ).fetchone()

        write_audit(
            conn,
            user,
            "正式结算入账",
            f"period:{body.period_id}",
            {"inserted": inserted, "snapshot_id": sealed["id"]},
        )
        conn.commit()

    return {
        "inserted": inserted,
        "formal_rows_before": before["c"],
        "formal_rows_after": after["c"],
        "formal_mwh_before": before["e"],
        "formal_mwh_after": after["e"],
        "snapshot_id": sealed["id"],
    }
