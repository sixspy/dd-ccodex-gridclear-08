#!/usr/bin/env python3
"""race_gc_f08_settle_up — gridclear-08 并发双请求脚本。

对同一交割时段并发发起两次「草案升正」，断言「草案升正卡位」单写口：
  - 恰好一个请求 200 成功，另一个 409 卡位冲突；
  - 正式结算栏只有一份 formal，禁止无锁双成/双影。

用法：
  python -I scripts/race_gc_f08_settle_up.py [base_url] [period_id]
默认 base_url=http://127.0.0.1:8000，period_id 取首个时段。
脚本自身只做 HTTP 调用，不读取任何不可信落盘数据。
"""
from __future__ import annotations

import concurrent.futures
import json
import sys
import urllib.error
import urllib.request

DEFAULT_URL = "http://127.0.0.1:8000"


def _request(base: str, method: str, path: str, token: str | None = None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base.rstrip("/") + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw or "{}")
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def _login(base: str) -> str:
    status, body = _request(
        base, "POST", "/api/login",
        body={"username": "dispatcher", "password": "grid123"},
    )
    assert status == 200, body
    return body["token"]


def main(base: str = DEFAULT_URL, period_id: int | None = None) -> int:
    token = _login(base)
    if period_id is None:
        status, body = _request(base, "GET", "/api/market/periods", token)
        assert status == 200, body
        period_id = body["items"][0]["id"]
    pid = int(period_id)

    base_status, base_led = _request(base, "GET", "/api/settlements/ledger", token)
    assert base_status == 200, base_led
    formal_before = len(
        [it for it in base_led["items"] if it["period_id"] == pid and it["entry_kind"] == "formal"]
    )

    def fire(_):
        # 每个线程独立登录，避免共享令牌状态
        tok = _login(base)
        return _request(
            base, "POST", "/api/settlements/promote", tok, {"period_id": pid}
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(fire, range(2)))

    statuses = sorted(s for s, _ in results)
    print("period_id:", pid)
    print("promote responses:", results)
    print("statuses(sorted):", statuses)

    # 不变量：两路抢同一「草案升正卡位」，禁止无锁双成 —— 恰好一个 200。
    # 败者 409=真撞卡位（留争用痕）；404=被串行化后草案已消费，同样不得双成。
    success = [s for s in statuses if s == 200]
    losers = [s for s in statuses if s != 200]
    single_winner = len(success) == 1 and losers and all(
        s in (409, 404) for s in losers
    )

    # 正式结算栏核对：本轮仅允许新增一份 formal（按成功返回的快照号过滤），禁止双影。
    # 注意：不同轮次会各自累积，故只比对本轮基数前后的增量。
    led_status, led = _request(base, "GET", "/api/settlements/ledger", token)
    assert led_status == 200, led
    formal_after = [
        it for it in led["items"]
        if it["period_id"] == pid and it["entry_kind"] == "formal"
    ]
    no_double_shadow = len(formal_after) == formal_before + 1
    print("formal rows before/after round:", formal_before, "->", len(formal_after))

    mode = "card-slot 409 contention" if 409 in losers else "serialized 404 after consume"
    ok = single_winner and no_double_shadow
    print("contention mode:", mode)
    print("RESULT:", "PASS no double promotion" if ok else "FAIL double promotion")
    return 0 if ok else 1


if __name__ == "__main__":
    base_arg = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_URL
    pid_arg = int(sys.argv[2]) if len(sys.argv) > 2 else None
    raise SystemExit(main(base_arg, pid_arg))
