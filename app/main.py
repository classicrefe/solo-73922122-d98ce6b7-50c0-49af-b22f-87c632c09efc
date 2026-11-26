"""纸本展品解说场亮灯计划 + 展位册页轮展换页服务。

基础流程：
1. 登记各件纸本展品当天光照额度（POST /exhibits）；
2. 登记当天最多 18 场解说安排（POST /sessions），自动排计划；
3. 登记亮过的场次（POST /lighting-records，不带 amounts）→ 按预计用量记账；
4. 补录/更正实测（同接口带 amounts）→ 最新读数替换原扣量，同事务重排。

轮展换页（同一天同一展位在原页/替换页之间轮展）：
- POST /booth-rotations 选定原页、替换页与初始换页表，POST .../enable 启用；
- PUT /booth-rotations/{booth}/schedule 调整“从某场序起展某页”的换页表，
  与重排结果同事务生效；若会改变已亮场的实际展页则 409 列出冲突场次，
  原换页表与原计划保留；
- 展位预计量/实测量始终沿用原页编号录入：预计量按排定展页占额度，
  已亮场凭上报且与换页表核对一致的“实际展页”扣账；
- 已有场次单列替换页用量时拒绝启用并指出场次；启用后同样退回这类录入；
- GET /sessions 给出各场展页 display_page。
"""
from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, timezone
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query

from .db import connect, init_db, tx
from .planner import EPS, select_optional_sessions
from .rotation import (
    DEFAULT_BOOTH,
    normalize_rules,
    normalize_page_ref,
    reallocate_estimates,
    resolve_page,
)
from .schemas import (
    BoothRotationIn,
    ExhibitIn,
    ExhibitStatus,
    LightingRecordIn,
    PlanItem,
    PlanOut,
    PlanResult,
    ScheduleBody,
    ScheduleRuleIn,
    SessionIn,
    SessionOut,
)

MAX_SESSIONS_PER_DAY = 18
DB_PATH = os.environ.get("APP_DB", "./data/exhibition.db")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today() -> str:
    return date.today().isoformat()


DayParam = Query(default_factory=_today, description="业务日期，缺省为服务器当天")


# ---------------------------------------------------------------- 数据读取

def _load_exhibits(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    rows = conn.execute("SELECT * FROM exhibits ORDER BY code").fetchall()
    return {r["code"]: r for r in rows}


def _usage(conn: sqlite3.Connection, day: str) -> dict[str, float]:
    """当天已用量：按实际扣款展品（轮展时为实际展页）汇总 active 记录。"""
    rows = conn.execute(
        """
        SELECT COALESCE(ra.charge_code, ra.exhibit_code) AS code,
               COALESCE(SUM(ra.amount), 0) AS total
        FROM lighting_records lr
        JOIN record_amounts ra ON ra.record_id = lr.id
        WHERE lr.day = ? AND lr.active = 1
        GROUP BY code
        """,
        (day,),
    ).fetchall()
    return {r["code"]: float(r["total"]) for r in rows}


def _load_rotations(
    conn: sqlite3.Connection, day: str, enabled_only: bool = False
) -> list[dict]:
    sql = "SELECT * FROM booth_rotations WHERE day = ?"
    if enabled_only:
        sql += " AND enabled = 1"
    sql += " ORDER BY booth_code"
    rows = conn.execute(sql, (day,)).fetchall()
    out: list[dict] = []
    for row in rows:
        rot = dict(row)
        rot["enabled"] = bool(rot["enabled"])
        rules = conn.execute(
            "SELECT from_seq, page_code FROM booth_schedule_rules "
            "WHERE day = ? AND booth_code = ? ORDER BY from_seq",
            (day, row["booth_code"]),
        ).fetchall()
        rot["rules"] = [dict(r) for r in rules]
        out.append(rot)
    return out


def _load_rotation(conn: sqlite3.Connection, day: str, booth_code: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM booth_rotations WHERE day = ? AND booth_code = ?",
        (day, booth_code),
    ).fetchone()
    if row is None:
        return None
    rot = dict(row)
    rot["enabled"] = bool(rot["enabled"])
    rules = conn.execute(
        "SELECT from_seq, page_code FROM booth_schedule_rules "
        "WHERE day = ? AND booth_code = ? ORDER BY from_seq",
        (day, booth_code),
    ).fetchall()
    rot["rules"] = [dict(r) for r in rules]
    return rot


def _rotation_out(rot: dict) -> dict:
    rules = [
        {"from_seq": r["from_seq"], "page_code": r["page_code"], "page": r["page_code"]}
        for r in rot["rules"]
    ]
    page_by_seq = {str(seq): resolve_page(rot, seq) for seq in range(1, MAX_SESSIONS_PER_DAY + 1)}
    return {
        "day": rot["day"],
        "booth_code": rot["booth_code"],
        "booth": rot["booth_code"],
        "original_page_code": rot["original_page_code"],
        "original_page": rot["original_page_code"],
        "replacement_page_code": rot["replacement_page_code"],
        "replacement_page": rot["replacement_page_code"],
        "enabled": bool(rot["enabled"]),
        "rules": rules,
        "schedule": rules,
        "page_by_seq": page_by_seq,
    }


def _load_sessions(conn: sqlite3.Connection, day: str) -> list[dict]:
    sessions = conn.execute(
        "SELECT * FROM sessions WHERE day = ? ORDER BY seq", (day,)
    ).fetchall()
    est_rows = conn.execute(
        "SELECT * FROM session_estimates WHERE day = ?", (day,)
    ).fetchall()
    estimates: dict[str, dict[str, float]] = {}
    for r in est_rows:
        estimates.setdefault(r["session_code"], {})[r["exhibit_code"]] = float(r["amount"])

    rotations = _load_rotations(conn, day, enabled_only=True)
    result: list[dict] = []
    for s in sessions:
        raw_est = estimates.get(s["code"], {})
        plan_est, included_pages = reallocate_estimates(raw_est, int(s["seq"]), rotations)
        # 换页表按场序对所有启用展位给出排定展页（无论该场是否录了展位用量）
        schedule_pages = {
            rot["booth_code"]: resolve_page(rot, int(s["seq"])) for rot in rotations
        }
        booth_pages = [
            {
                "booth_code": rot["booth_code"],
                "original_page_code": rot["original_page_code"],
                "replacement_page_code": rot["replacement_page_code"],
                "display_page": schedule_pages[rot["booth_code"]],
                "scheduled_page": schedule_pages[rot["booth_code"]],
                "included": rot["booth_code"] in included_pages,
            }
            for rot in rotations
        ]
        # 主展页：优先 default 展位；单展位场景即该展位按表解析的展页
        primary = schedule_pages.get(DEFAULT_BOOTH)
        if primary is None and schedule_pages:
            primary = next(iter(schedule_pages.values()))
        result.append(
            {
                "code": s["code"],
                "seq": s["seq"],
                "mandatory": bool(s["mandatory"]),
                "estimates": raw_est,
                "plan_estimates": plan_est,
                # 兼容旧键名：display_pages 给出各展位按表排定的展页
                "display_pages": schedule_pages,
                "included_pages": included_pages,
                "schedule_pages": schedule_pages,
                "display_page": primary,
                "booth_pages": booth_pages,
            }
        )
    return result


def _completed_codes(conn: sqlite3.Connection, day: str) -> set[str]:
    rows = conn.execute(
        "SELECT session_code FROM lighting_records WHERE day = ? AND active = 1",
        (day,),
    ).fetchall()
    return {r["session_code"] for r in rows}


def _exhibit_status(
    exhibits: dict[str, sqlite3.Row],
    used: dict[str, float],
    committed: dict[str, float],
) -> list[ExhibitStatus]:
    out = []
    for code, ex in exhibits.items():
        u = used.get(code, 0.0)
        c = committed.get(code, 0.0)
        quota = float(ex["daily_quota"])
        out.append(
            ExhibitStatus(
                code=code,
                name=ex["name"],
                daily_quota=quota,
                used=round(u, 6),
                committed_mandatory=round(c, 6),
                remaining=round(quota - u, 6),
                over_quota=(u + c) > quota + EPS,
            )
        )
    return out


def _mandatory_committed(sessions: list[dict]) -> dict[str, float]:
    """剩余必开场按“排定展页”口径的预计占用。"""
    committed: dict[str, float] = {}
    for s in sessions:
        if s["mandatory"]:
            for code, amount in s["plan_estimates"].items():
                committed[code] = committed.get(code, 0.0) + amount
    return committed


def _plan_out(conn: sqlite3.Connection, plan_row: sqlite3.Row) -> PlanOut:
    items = conn.execute(
        """
        SELECT pi.session_code, pi.kind, s.seq
        FROM plan_items pi JOIN sessions s
          ON s.day = ? AND s.code = pi.session_code
        WHERE pi.plan_id = ? ORDER BY s.seq
        """,
        (plan_row["day"], plan_row["id"]),
    ).fetchall()
    sessions = {s["code"]: s for s in _load_sessions(conn, plan_row["day"])}
    return PlanOut(
        id=plan_row["id"],
        day=plan_row["day"],
        status=plan_row["status"],
        reason=plan_row["reason"],
        items=[
            PlanItem(
                session_code=i["session_code"],
                seq=i["seq"],
                kind=i["kind"],
                display_page=(sessions.get(i["session_code"]) or {}).get("display_page"),
                display_page_code=(sessions.get(i["session_code"]) or {}).get("display_page"),
                scheduled_page=(sessions.get(i["session_code"]) or {}).get("display_page"),
                page=(sessions.get(i["session_code"]) or {}).get("display_page"),
            )
            for i in items
        ],
    )


def _active_plan(conn: sqlite3.Connection, day: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM plans WHERE day = ? AND status = 'active'", (day,)
    ).fetchone()


def _over_quota_list(conn: sqlite3.Connection, day: str) -> list[ExhibitStatus]:
    exhibits = _load_exhibits(conn)
    used = _usage(conn, day)
    completed = _completed_codes(conn, day)
    remaining = [s for s in _load_sessions(conn, day) if s["code"] not in completed]
    committed = _mandatory_committed([s for s in remaining if s["mandatory"]])
    statuses = _exhibit_status(exhibits, used, committed)
    return [st for st in statuses if st.over_quota]


def _plan_snapshot(conn: sqlite3.Connection, day: str) -> PlanResult:
    over = _over_quota_list(conn, day)
    plan = _active_plan(conn, day)
    if over:
        return PlanResult(plan_status="withdrawn", plan=None, over_quota_exhibits=over)
    if plan is not None:
        return PlanResult(
            plan_status="active", plan=_plan_out(conn, plan), over_quota_exhibits=[]
        )
    return PlanResult(plan_status="none", plan=None, over_quota_exhibits=[])


# ---------------------------------------------------------------- 重排

def _replan(conn: sqlite3.Connection, day: str) -> PlanResult:
    """在事务内调用：按当前已用量（实际展页口径）重排当天计划；超额则撤计划。"""
    exhibits = _load_exhibits(conn)
    quotas = {c: float(e["daily_quota"]) for c, e in exhibits.items()}
    used = _usage(conn, day)
    completed = _completed_codes(conn, day)
    remaining = [s for s in _load_sessions(conn, day) if s["code"] not in completed]
    mandatory = [s for s in remaining if s["mandatory"]]
    optional = [s for s in remaining if not s["mandatory"]]

    # 剩余必开场的预计占用（按排定展页归集）
    committed = _mandatory_committed(mandatory)

    status_list = _exhibit_status(exhibits, used, committed)
    over = [st for st in status_list if st.over_quota]

    current = _active_plan(conn, day)
    if over:
        if current is not None:
            conn.execute(
                "UPDATE plans SET status = 'withdrawn', reason = ? WHERE id = ?",
                ("超额撤下: " + ",".join(st.code for st in over), current["id"]),
            )
        return PlanResult(plan_status="withdrawn", plan=None, over_quota_exhibits=over)

    planner_optional = [
        {"code": s["code"], "seq": s["seq"], "estimates": s["plan_estimates"]}
        for s in optional
    ]
    chosen = select_optional_sessions(
        planner_optional,
        {c: used.get(c, 0.0) + committed.get(c, 0.0) for c in quotas},
        quotas,
    )

    if current is not None:
        conn.execute(
            "UPDATE plans SET status = 'superseded', reason = 'replan' WHERE id = ?",
            (current["id"],),
        )
    cur = conn.execute(
        "INSERT INTO plans(day, status, reason, created_at) VALUES (?, 'active', NULL, ?)",
        (day, _now()),
    )
    plan_id = cur.lastrowid
    for s in mandatory:
        conn.execute(
            "INSERT INTO plan_items(plan_id, session_code, kind) VALUES (?, ?, 'mandatory')",
            (plan_id, s["code"]),
        )
    for code in chosen:
        conn.execute(
            "INSERT INTO plan_items(plan_id, session_code, kind) VALUES (?, ?, 'optional')",
            (plan_id, code),
        )
    plan_row = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    return PlanResult(
        plan_status="active",
        plan=_plan_out(conn, plan_row),
        over_quota_exhibits=[],
    )


# ---------------------------------------------------------------- 轮展服务

def _replacement_usage_conflicts(
    conn: sqlite3.Connection, day: str, rot: dict
) -> list[dict]:
    """已有场次/有效记录单列了替换页用量 → 启用冲突。"""
    replacement = rot["replacement_page_code"]
    out: list[dict] = []
    est_rows = conn.execute(
        """
        SELECT session_code, exhibit_code, amount
        FROM session_estimates
        WHERE day = ? AND exhibit_code = ?
        ORDER BY session_code
        """,
        (day, replacement),
    ).fetchall()
    for r in est_rows:
        out.append(
            {
                "source": "session_estimate",
                "session_code": r["session_code"],
                "exhibit_code": r["exhibit_code"],
                "amount": float(r["amount"]),
                "message": f"场次 {r['session_code']} 的预计量已单列替换页 {replacement}",
            }
        )
    rec_rows = conn.execute(
        """
        SELECT lr.session_code AS session_code, ra.amount AS amount, lr.id AS record_id
        FROM lighting_records lr
        JOIN record_amounts ra ON ra.record_id = lr.id
        WHERE lr.day = ? AND lr.active = 1 AND ra.exhibit_code = ?
        ORDER BY lr.session_code
        """,
        (day, replacement),
    ).fetchall()
    for r in rec_rows:
        out.append(
            {
                "source": "lighting_record",
                "session_code": r["session_code"],
                "record_id": r["record_id"],
                "exhibit_code": replacement,
                "amount": float(r["amount"]),
                "message": f"场次 {r['session_code']} 的实测录入已单列替换页 {replacement}",
            }
        )
    return out


def _schedule_conflicts(
    conn: sqlite3.Connection, day: str, rot: dict, new_rules: list[dict]
) -> list[dict]:
    """新换页表会改变哪些已亮场（active 且已登记实际展页）的展页。"""
    rows = conn.execute(
        """
        SELECT rap.record_id AS record_id,
               lr.session_code AS session_code,
               s.seq AS seq,
               rap.actual_page_code AS actual_page_code
        FROM record_actual_pages rap
        JOIN lighting_records lr ON lr.id = rap.record_id
        JOIN sessions s ON s.day = lr.day AND s.code = lr.session_code
        WHERE lr.day = ? AND lr.active = 1 AND rap.booth_code = ?
        ORDER BY s.seq
        """,
        (day, rot["booth_code"]),
    ).fetchall()
    conflicts: list[dict] = []
    for r in rows:
        would = resolve_page(rot, int(r["seq"]), new_rules)
        recorded = r["actual_page_code"]
        if would != recorded:
            conflicts.append(
                {
                    "record_id": r["record_id"],
                    "session_code": r["session_code"],
                    "code": r["session_code"],
                    "seq": r["seq"],
                    "actual_page_code": recorded,
                    "actual_page": recorded,
                    "recorded_page": recorded,
                    "scheduled_page_code": would,
                    "scheduled_page": would,
                    "would_become_page": would,
                    "new_page_code": would,
                    "message": (
                        f"场次 {r['session_code']}（第 {r['seq']} 场）已按 {recorded} 亮灯扣账，"
                        f"改表后将变成 {would}"
                    ),
                }
            )
    return conflicts


def _backfill_actual_pages_locked(
    conn: sqlite3.Connection, day: str, rot: dict
) -> list[dict]:
    """启用时，为启用前已亮但未报实际展页的记录按当前换页表补快照，

    并把原页编号上的扣款账户调整到排定展页，保证“已亮场按实际展页扣账”。
    """
    original = rot["original_page_code"]
    rows = conn.execute(
        """
        SELECT lr.id AS record_id, lr.session_code AS session_code, s.seq AS seq
        FROM lighting_records lr
        JOIN sessions s ON s.day = lr.day AND s.code = lr.session_code
        WHERE lr.day = ? AND lr.active = 1
          AND EXISTS (
              SELECT 1 FROM session_estimates se
              WHERE se.day = lr.day AND se.session_code = lr.session_code
                AND se.exhibit_code = ?
          )
        ORDER BY s.seq
        """,
        (day, original),
    ).fetchall()
    backfilled: list[dict] = []
    for r in rows:
        exists = conn.execute(
            "SELECT 1 FROM record_actual_pages WHERE record_id = ? AND booth_code = ?",
            (r["record_id"], rot["booth_code"]),
        ).fetchone()
        if exists:
            continue
        page = resolve_page(rot, int(r["seq"]))
        conn.execute(
            "INSERT INTO record_actual_pages(record_id, booth_code, actual_page_code)"
            " VALUES (?, ?, ?)",
            (r["record_id"], rot["booth_code"], page),
        )
        conn.execute(
            "UPDATE record_amounts SET charge_code = ? "
            "WHERE record_id = ? AND exhibit_code = ?",
            (page, r["record_id"], original),
        )
        backfilled.append(
            {
                "record_id": r["record_id"],
                "session_code": r["session_code"],
                "actual_page_code": page,
                "actual_page": page,
            }
        )
    return backfilled


def _enable_in_tx(conn: sqlite3.Connection, day: str, booth_code: str) -> dict:
    """必须在 tx() 内调用。"""
    rot = _load_rotation(conn, day, booth_code)
    if rot is None:
        raise HTTPException(404, f"业务日 {day} 不存在展位 {booth_code} 的轮展配置")
    conflicts = _replacement_usage_conflicts(conn, day, rot)
    if conflicts:
        sessions = sorted({c["session_code"] for c in conflicts})
        raise HTTPException(
            status_code=409,
            detail={
                "error": "replacement_page_usage_exists",
                "message": (
                    f"展位 {booth_code} 不能启用轮展：当天已有场次单列替换页 "
                    f"{rot['replacement_page_code']} 的用量，请先更正这些场次/录入"
                ),
                "booth_code": booth_code,
                "original_page_code": rot["original_page_code"],
                "replacement_page_code": rot["replacement_page_code"],
                "sessions": sessions,
                "session_codes": sessions,
                "conflicts": conflicts,
            },
        )
    conn.execute(
        "UPDATE booth_rotations SET enabled = 1, updated_at = ? "
        "WHERE day = ? AND booth_code = ?",
        (_now(), day, booth_code),
    )
    rot = _load_rotation(conn, day, booth_code)
    backfilled = _backfill_actual_pages_locked(conn, day, rot)
    plan_result = _replan(conn, day)
    rot = _load_rotation(conn, day, booth_code)
    return {
        "booth_code": booth_code,
        "enabled": True,
        "backfilled_records": backfilled,
        "plan_result": plan_result,
        "rotation": _rotation_out(rot),
        **_rotation_out(rot),
    }


def _enable_rotation(conn: sqlite3.Connection, day: str, booth_code: str) -> dict:
    rot = _load_rotation(conn, day, booth_code)
    if rot is None:
        raise HTTPException(404, f"业务日 {day} 不存在展位 {booth_code} 的轮展配置")
    if rot["enabled"]:
        return {
            "booth_code": booth_code,
            "enabled": True,
            "already_enabled": True,
            "plan_result": _plan_snapshot(conn, day),
            "rotation": _rotation_out(rot),
            **_rotation_out(rot),
        }
    with tx(conn):
        result = _enable_in_tx(conn, day, booth_code)
    return result


# ---------------------------------------------------------------- 应用工厂

def create_app(db_path: str = DB_PATH) -> FastAPI:
    if db_path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    app = FastAPI(
        title="纸本展品解说场亮灯计划 · 展位册页轮展换页",
        version="1.1.0",
        description=(
            "登记光照额度与解说场次，自动排定可全程亮灯的场次；亮灯记账、实测补录/"
            "更正与重排在同一事务生效。支持同一展位在原页/替换页之间按场序轮展："
            "换页表调整与重排同时生效，预计量按排定展页占额度，已亮场按实际展页扣账。"
        ),
    )
    app.state.db_path = db_path
    init_db(connect(db_path))

    def get_conn():
        conn = connect(app.state.db_path)
        try:
            yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------ 健康检查

    @app.get("/health", tags=["meta"])
    def health():
        return {"status": "ok"}

    @app.get("/", include_in_schema=False)
    def root():
        return {
            "service": "exhibition-lighting",
            "docs": "/docs",
            "health": "/health",
        }

    # ------------------------------------------------------------ 展品

    @app.post("/exhibits", status_code=201, tags=["exhibits"])
    def create_exhibit(body: ExhibitIn, conn=Depends(get_conn)):
        """登记一件纸本展品当天光照额度。"""
        try:
            with tx(conn):
                conn.execute(
                    "INSERT INTO exhibits(code, name, daily_quota) VALUES (?, ?, ?)",
                    (body.code, body.name, body.daily_quota),
                )
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"展品 {body.code} 已存在")
        return {"code": body.code, "name": body.name, "daily_quota": body.daily_quota}

    @app.get("/exhibits", response_model=list[ExhibitStatus], tags=["exhibits"])
    def list_exhibits(day: str = DayParam, conn=Depends(get_conn)):
        """各展品当天额度、已用量（轮展按实际展页归集）与剩余额度。"""
        exhibits = _load_exhibits(conn)
        return _exhibit_status(exhibits, _usage(conn, day), {})

    # ------------------------------------------------------------ 轮展配置

    def _validate_rotation_body(
        conn: sqlite3.Connection,
        day: str,
        body: BoothRotationIn,
        fallback: tuple[str, str] | None = None,
    ) -> tuple[str, str, list[dict]]:
        original = body.original_page_code or (fallback[0] if fallback else None)
        replacement = body.replacement_page_code or (fallback[1] if fallback else None)
        if not original or not replacement:
            raise HTTPException(
                400, "必须指定 original_page_code（原页）与 replacement_page_code（替换页）"
            )
        if original == replacement:
            raise HTTPException(400, "原页与替换页必须是两件不同的册页（展品编码不同）")
        exhibits = _load_exhibits(conn)
        unknown = [c for c in (original, replacement) if c not in exhibits]
        if unknown:
            raise HTTPException(400, f"册页未登记为展品: {unknown}，请先 POST /exhibits")
        tentative = {
            "original_page_code": original,
            "replacement_page_code": replacement,
        }
        rules, errors = normalize_rules(
            [r.model_dump() for r in body.rules], tentative
        )
        if errors:
            raise HTTPException(400, {"error": "invalid_schedule_rules", "errors": errors})
        others = [
            r
            for r in _load_rotations(conn, day)
            if r["booth_code"] != body.booth_code
        ]
        wanted = {original, replacement}
        for rot in others:
            if wanted & {rot["original_page_code"], rot["replacement_page_code"]}:
                raise HTTPException(
                    409,
                    "同一业务日同一件册页不能同时属于两个展位轮展："
                    f"与展位 {rot['booth_code']} 的页编码冲突",
                )
        return original, replacement, rules

    def create_rotation(
        body: BoothRotationIn, day: str = DayParam, conn=Depends(get_conn)
    ):
        """为一个展位选定原页/替换页与初始换页表。

        - 不传 enabled：无“单列替换页用量”冲突时直接启用并排计划；
          有冲突时保留为停用草稿（enabled=false, enable_conflict 指出场次），
          更正后调 POST .../enable。
        - enabled=true：立即启用，若已有场次单列替换页用量则 409 并指出场次。
        - enabled=false：只建草稿。
        """
        original, replacement, rules = _validate_rotation_body(conn, day, body)
        now = _now()
        try:
            with tx(conn):
                conn.execute(
                    "INSERT INTO booth_rotations"
                    "(day, booth_code, original_page_code, replacement_page_code,"
                    " enabled, created_at, updated_at) VALUES (?, ?, ?, ?, 0, ?, ?)",
                    (day, body.booth_code, original, replacement, now, now),
                )
                for r in rules:
                    conn.execute(
                        "INSERT INTO booth_schedule_rules(day, booth_code, from_seq, page_code, created_at)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (day, body.booth_code, r["from_seq"], r["page_code"], now),
                    )
        except sqlite3.IntegrityError:
            raise HTTPException(
                409, f"业务日 {day} 的展位 {body.booth_code} 轮展配置已存在，请改用 PUT 调整"
            )

        if body.enabled is False:
            rot = _load_rotation(conn, day, body.booth_code)
            return {
                "day": day,
                **_rotation_out(rot),
                "plan_result": None,
                "message": "已创建停用草稿；核对后调用 enable 启用",
            }

        if body.enabled is None:
            rot = _load_rotation(conn, day, body.booth_code)
            conflicts = _replacement_usage_conflicts(conn, day, rot)
            if conflicts:
                sessions = sorted({c["session_code"] for c in conflicts})
                return {
                    "day": day,
                    **_rotation_out(rot),
                    "enable_blocked": True,
                    "enable_conflict": {
                        "error": "replacement_page_usage_exists",
                        "sessions": sessions,
                        "session_codes": sessions,
                        "conflicts": conflicts,
                    },
                    "plan_result": None,
                    "message": "已有场次单列替换页用量，暂未启用；请更正后调用 enable",
                }

        # 显式 enabled=true，或缺省且无冲突
        result = _enable_rotation(conn, day, body.booth_code)
        return {"day": day, **result}

    def list_rotations(day: str = DayParam, conn=Depends(get_conn)):
        """当天全部展位轮展配置（含换页表与 1-18 场序解析结果）。"""
        return [_rotation_out(r) for r in _load_rotations(conn, day)]

    def get_rotation(booth_code: str, day: str = DayParam, conn=Depends(get_conn)):
        rot = _load_rotation(conn, day, booth_code)
        if rot is None:
            raise HTTPException(404, f"业务日 {day} 不存在展位 {booth_code} 的轮展配置")
        return {"day": day, **_rotation_out(rot)}

    def enable_rotation_endpoint(
        booth_code: str, day: str = DayParam, conn=Depends(get_conn)
    ):
        """启用轮展：已有场次/有效录入单列替换页用量时 409 并指出场次。"""
        return {"day": day, **_enable_rotation(conn, day, booth_code)}

    def put_schedule(
        booth_code: str,
        body: ScheduleBody | list[ScheduleRuleIn] | None = None,
        day: str = DayParam,
        conn=Depends(get_conn),
    ):
        """整体替换换页表（“从哪个场序起展哪一页”），与重排结果同事务生效。

        若新表会改变任何已亮场（active 记录）核对过的实际展页，返回 409 与
        conflicts 冲突场次清单；原换页表和当前计划均保留不变。
        """
        rot = _load_rotation(conn, day, booth_code)
        if rot is None:
            raise HTTPException(404, f"业务日 {day} 不存在展位 {booth_code} 的轮展配置")

        if body is None:
            raw_rules: list[Any] = []
        elif isinstance(body, list):
            raw_rules = [r.model_dump() if hasattr(r, "model_dump") else r for r in body]
        else:
            raw_rules = [
                r.model_dump() if hasattr(r, "model_dump") else r
                for r in (body.rules or [])
            ]
        rules, errors = normalize_rules(raw_rules, rot)
        if errors:
            raise HTTPException(400, {"error": "invalid_schedule_rules", "errors": errors})

        with tx(conn):
            conflicts = _schedule_conflicts(conn, day, rot, rules)
            if conflicts:
                sessions = sorted({c["session_code"] for c in conflicts})
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "schedule_conflicts_with_lit_sessions",
                        "message": "换页表会改变以下已亮场的展页，已保留原表与原计划",
                        "booth_code": booth_code,
                        "conflicts": conflicts,
                        "sessions": sessions,
                        "session_codes": sessions,
                    },
                )
            conn.execute(
                "DELETE FROM booth_schedule_rules WHERE day = ? AND booth_code = ?",
                (day, booth_code),
            )
            now = _now()
            for r in rules:
                conn.execute(
                    "INSERT INTO booth_schedule_rules"
                    "(day, booth_code, from_seq, page_code, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (day, booth_code, r["from_seq"], r["page_code"], now),
                )
            conn.execute(
                "UPDATE booth_rotations SET updated_at = ? WHERE day = ? AND booth_code = ?",
                (now, day, booth_code),
            )
            if rot["enabled"]:
                plan_result = _replan(conn, day)
            else:
                plan_result = None
            new_rot = _load_rotation(conn, day, booth_code)

        return {
            "day": day,
            **_rotation_out(new_rot),
            "plan_result": plan_result,
            "plan_status": plan_result.plan_status if plan_result else "rotation_disabled",
        }

    def get_schedule(booth_code: str, day: str = DayParam, conn=Depends(get_conn)):
        rot = _load_rotation(conn, day, booth_code)
        if rot is None:
            raise HTTPException(404, f"业务日 {day} 不存在展位 {booth_code} 的轮展配置")
        out = _rotation_out(rot)
        return {"day": day, "booth_code": booth_code, "rules": out["rules"], "schedule": out["rules"], "page_by_seq": out["page_by_seq"]}

    def put_rotation(
        booth_code: str,
        body: BoothRotationIn,
        day: str = DayParam,
        conn=Depends(get_conn),
    ):
        """按路径展位号整体写入/更新轮展配置（REST 风格 PUT）。"""
        body.booth_code = booth_code
        existing = _load_rotation(conn, day, booth_code)
        if existing is None:
            return create_rotation(body, day, conn)  # type: ignore[misc]

        original, replacement, rules = _validate_rotation_body(
            conn,
            day,
            body,
            fallback=(
                existing["original_page_code"],
                existing["replacement_page_code"],
            ),
        )
        lit = conn.execute(
            "SELECT COUNT(*) AS n FROM record_actual_pages rap "
            "JOIN lighting_records lr ON lr.id = rap.record_id "
            "WHERE lr.day = ? AND lr.active = 1 AND rap.booth_code = ?",
            (day, booth_code),
        ).fetchone()["n"]
        if lit and {original, replacement} != {
            existing["original_page_code"],
            existing["replacement_page_code"],
        }:
            raise HTTPException(
                409,
                "该展位已有按实际展页入账的亮灯记录，不能更换原页/替换页；"
                "只能调整换页表",
            )
        # PUT 缺省 enabled 时沿用原状态；显式传 true/false 则切换
        new_enabled = existing["enabled"] if body.enabled is None else bool(body.enabled)
        new_rot = {
            **existing,
            "original_page_code": original,
            "replacement_page_code": replacement,
            "rules": rules,
        }

        with tx(conn):
            if new_enabled:
                # 与 /enable、PUT .../schedule 同样的两道闸门，任一冲突整体回滚，
                # 原页/替换页、原表与原计划都保留
                usage_conflicts = _replacement_usage_conflicts(conn, day, new_rot)
                if usage_conflicts:
                    sessions = sorted({c["session_code"] for c in usage_conflicts})
                    raise HTTPException(
                        409,
                        detail={
                            "error": "replacement_page_usage_exists",
                            "sessions": sessions,
                            "session_codes": sessions,
                            "conflicts": usage_conflicts,
                        },
                    )
                schedule_conflicts = _schedule_conflicts(conn, day, new_rot, rules)
                if schedule_conflicts:
                    sessions = sorted({c["session_code"] for c in schedule_conflicts})
                    raise HTTPException(
                        409,
                        detail={
                            "error": "schedule_conflicts_with_lit_sessions",
                            "conflicts": schedule_conflicts,
                            "sessions": sessions,
                            "session_codes": sessions,
                        },
                    )

            conn.execute(
                "UPDATE booth_rotations SET original_page_code = ?,"
                " replacement_page_code = ?, enabled = ?, updated_at = ? "
                "WHERE day = ? AND booth_code = ?",
                (original, replacement, int(new_enabled), _now(), day, booth_code),
            )
            conn.execute(
                "DELETE FROM booth_schedule_rules WHERE day = ? AND booth_code = ?",
                (day, booth_code),
            )
            for r in rules:
                conn.execute(
                    "INSERT INTO booth_schedule_rules"
                    "(day, booth_code, from_seq, page_code, created_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (day, booth_code, r["from_seq"], r["page_code"], _now()),
                )
            backfilled: list[dict] = []
            if new_enabled and not existing["enabled"]:
                fresh = _load_rotation(conn, day, booth_code)
                backfilled = _backfill_actual_pages_locked(conn, day, fresh)
            # 配置/换页表与重排结果同事务生效；停用时也按原始编号口径重排回去
            plan_result = _replan(conn, day)

        rot = _load_rotation(conn, day, booth_code)
        return {
            "day": day,
            **_rotation_out(rot),
            "backfilled_records": backfilled,
            "plan_result": plan_result,
        }

    # ---- 规范路由（显示在 /docs） ----
    app.add_api_route(
        "/booth-rotations", create_rotation, methods=["POST"],
        status_code=201, tags=["booth-rotation"],
        summary="选定展位原页/替换页与初始换页表",
    )
    app.add_api_route(
        "/booth-rotations", list_rotations, methods=["GET"],
        tags=["booth-rotation"], summary="当天全部展位轮展配置",
    )
    app.add_api_route(
        "/booth-rotations/{booth_code}", get_rotation, methods=["GET"],
        tags=["booth-rotation"], summary="单个展位轮展配置",
    )
    app.add_api_route(
        "/booth-rotations/{booth_code}", put_rotation, methods=["PUT"],
        tags=["booth-rotation"], summary="整体写入/更新展位轮展配置",
    )
    app.add_api_route(
        "/booth-rotations/{booth_code}/enable", enable_rotation_endpoint,
        methods=["POST"], tags=["booth-rotation"],
        summary="启用轮展（单列替换页用量冲突时 409 指出场次）",
    )
    app.add_api_route(
        "/booth-rotations/{booth_code}/schedule", put_schedule,
        methods=["PUT"], tags=["booth-rotation"],
        summary="调整换页表（与重排同时生效；改已亮场展页则 409 列冲突）",
    )
    # 同路径的其它 HTTP 动词兼容（不显示在 /docs，避免 operationId 重复）
    app.add_api_route(
        "/booth-rotations/{booth_code}/enable", enable_rotation_endpoint,
        methods=["PUT"], include_in_schema=False,
    )
    app.add_api_route(
        "/booth-rotations/{booth_code}/schedule", put_schedule,
        methods=["POST", "PATCH"], include_in_schema=False,
    )
    app.add_api_route(
        "/booth-rotations/{booth_code}/schedule", get_schedule,
        methods=["GET"], tags=["booth-rotation"], summary="查看换页表",
    )

    # ---- 兼容性别名（不在 /docs 打扰；命名不同的调用方也能命中） ----
    aliases = [
        ("/rotations", create_rotation, ["POST"], 201),
        ("/rotations", list_rotations, ["GET"], 200),
        ("/booths", create_rotation, ["POST"], 201),
        ("/booths", list_rotations, ["GET"], 200),
        ("/page-rotations", create_rotation, ["POST"], 201),
        ("/page-rotations", list_rotations, ["GET"], 200),
        ("/rotations/{booth_code}", get_rotation, ["GET"], 200),
        ("/rotations/{booth_code}", put_rotation, ["PUT"], 200),
        ("/page-rotations/{booth_code}", get_rotation, ["GET"], 200),
        ("/page-rotations/{booth_code}", put_rotation, ["PUT", "PATCH"], 200),
        ("/booth-rotations/{booth_code}/pages", put_rotation, ["PUT", "POST"], 200),
        ("/booths/{booth_code}/pages", put_rotation, ["PUT", "POST"], 200),
        ("/rotations/{booth_code}/pages", put_rotation, ["PUT", "POST"], 200),
        ("/booth-rotations/{booth_code}/rotation", put_rotation, ["PUT", "POST"], 200),
        ("/rotations/{booth_code}/enable", enable_rotation_endpoint, ["POST", "PUT"], 200),
        ("/booths/{booth_code}/enable", enable_rotation_endpoint, ["POST", "PUT"], 200),
        ("/booth/{booth_code}/enable", enable_rotation_endpoint, ["POST", "PUT"], 200),
        ("/page-rotations/{booth_code}/enable", enable_rotation_endpoint, ["POST", "PUT"], 200),
        ("/rotations/{booth_code}/schedule", put_schedule, ["PUT", "POST", "PATCH"], 200),
        ("/booths/{booth_code}/schedule", put_schedule, ["PUT", "POST", "PATCH"], 200),
        ("/booth/{booth_code}/schedule", put_schedule, ["PUT", "POST", "PATCH"], 200),
        ("/page-rotations/{booth_code}/schedule", put_schedule, ["PUT", "POST", "PATCH"], 200),
        ("/rotations/{booth_code}/schedule", get_schedule, ["GET"], 200),
        ("/booths/{booth_code}/schedule", get_schedule, ["GET"], 200),
        ("/page-rotations/{booth_code}/schedule", get_schedule, ["GET"], 200),
        ("/booth-rotations/{booth_code}/page-changes", put_schedule, ["PUT", "POST"], 200),
        ("/rotations/{booth_code}/page-changes", put_schedule, ["PUT", "POST"], 200),
        ("/booth-rotations/{booth_code}/changes", put_schedule, ["PUT", "POST"], 200),
    ]
    for path, endpoint, methods, code in aliases:
        app.add_api_route(
            path, endpoint, methods=methods, status_code=code,
            include_in_schema=False,
        )

    # 单展位缺省编码（default）的单例式别名
    def get_default_rotation(day: str = DayParam, conn=Depends(get_conn)):
        return get_rotation(DEFAULT_BOOTH, day, conn)

    def enable_default(day: str = DayParam, conn=Depends(get_conn)):
        return enable_rotation_endpoint(DEFAULT_BOOTH, day, conn)

    def put_default_schedule(
        body: ScheduleBody | list[ScheduleRuleIn] | None = None,
        day: str = DayParam, conn=Depends(get_conn),
    ):
        return put_schedule(DEFAULT_BOOTH, body, day, conn)

    def get_default_schedule(day: str = DayParam, conn=Depends(get_conn)):
        return get_schedule(DEFAULT_BOOTH, day, conn)

    def put_default_rotation(
        body: BoothRotationIn, day: str = DayParam, conn=Depends(get_conn)
    ):
        body.booth_code = DEFAULT_BOOTH
        return put_rotation(DEFAULT_BOOTH, body, day, conn)

    singleton = [
        ("/rotation", get_default_rotation, ["GET"], 200),
        ("/rotation", put_default_rotation, ["PUT", "POST"], 200),
        ("/rotation/enable", enable_default, ["POST", "PUT"], 200),
        ("/rotation/schedule", put_default_schedule, ["PUT", "POST", "PATCH"], 200),
        ("/rotation/schedule", get_default_schedule, ["GET"], 200),
    ]
    for path, endpoint, methods, code in singleton:
        app.add_api_route(
            path, endpoint, methods=methods, status_code=code,
            include_in_schema=False,
        )

    # ------------------------------------------------------------ 场次

    @app.post("/sessions", status_code=201, tags=["sessions"])
    def create_sessions(body: list[SessionIn], day: str = DayParam, conn=Depends(get_conn)):
        """批量登记当天解说场次（累计不超过 18 场），登记后自动重排计划。

        轮展启用后，展位用量沿用原页编号填写；estimates 中不得再单列替换页
        编码的用量，否则 400 退回。
        """
        exhibits = _load_exhibits(conn)
        rotations = _load_rotations(conn, day, enabled_only=True)
        if not body:
            raise HTTPException(400, "场次列表不能为空")
        codes = [s.code for s in body]
        seqs = [s.seq for s in body]
        if len(set(codes)) != len(codes):
            raise HTTPException(400, "场次编码重复")
        if len(set(seqs)) != len(seqs):
            raise HTTPException(400, "场次顺序重复")
        for s in body:
            unknown = set(s.estimates) - set(exhibits)
            if unknown:
                raise HTTPException(400, f"场次 {s.code} 引用了未登记的展品: {sorted(unknown)}")
            if any(v < 0 for v in s.estimates.values()):
                raise HTTPException(400, f"场次 {s.code} 预计用量不能为负")
            for rot in rotations:
                if rot["replacement_page_code"] in s.estimates:
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "error": "replacement_page_usage_not_allowed",
                            "message": (
                                f"轮展展位 {rot['booth_code']} 已启用：场次 {s.code} "
                                f"不得单列替换页 {rot['replacement_page_code']} 的用量，"
                                "请并入原页编号填写，系统按排定展页归集"
                            ),
                            "session_code": s.code,
                            "booth_code": rot["booth_code"],
                            "replacement_page_code": rot["replacement_page_code"],
                        },
                    )

        with tx(conn):
            existing = conn.execute(
                "SELECT COUNT(*) AS n FROM sessions WHERE day = ?", (day,)
            ).fetchone()["n"]
            if existing + len(body) > MAX_SESSIONS_PER_DAY:
                raise HTTPException(400, f"当天场次累计不得超过 {MAX_SESSIONS_PER_DAY} 场")
            try:
                for s in body:
                    conn.execute(
                        "INSERT INTO sessions(day, code, seq, mandatory, created_at)"
                        " VALUES (?, ?, ?, ?, ?)",
                        (day, s.code, s.seq, int(s.mandatory), _now()),
                    )
                    for ex_code, amount in s.estimates.items():
                        conn.execute(
                            "INSERT INTO session_estimates(day, session_code, exhibit_code, amount)"
                            " VALUES (?, ?, ?, ?)",
                            (day, s.code, ex_code, amount),
                        )
            except sqlite3.IntegrityError as e:
                raise HTTPException(409, f"场次编码或顺序与已有场次冲突: {e}")
            result = _replan(conn, day)
        return {"day": day, "created": len(body), "plan_result": result}

    @app.get("/sessions", response_model=list[SessionOut], tags=["sessions"])
    def list_sessions(day: str = DayParam, conn=Depends(get_conn)):
        """当天场次列表：状态、是否在计划内，以及各场排定展页 display_page。"""
        sessions = _load_sessions(conn, day)
        completed = _completed_codes(conn, day)
        plan = _active_plan(conn, day)
        in_plan: dict[str, str] = {}
        if plan is not None:
            rows = conn.execute(
                "SELECT session_code, kind FROM plan_items WHERE plan_id = ?", (plan["id"],)
            ).fetchall()
            in_plan = {r["session_code"]: r["kind"] for r in rows}
        return [
            SessionOut(
                code=s["code"],
                seq=s["seq"],
                mandatory=s["mandatory"],
                estimates=s["estimates"],
                status="completed" if s["code"] in completed else "pending",
                in_plan=in_plan.get(s["code"]),
                display_page=s["display_page"],
                display_page_code=s["display_page"],
                scheduled_page=s["display_page"],
                scheduled_page_code=s["display_page"],
                page=s["display_page"],
                shown_page=s["display_page"],
                display_pages=s["display_pages"],
                schedule_pages=s["schedule_pages"],
                planned_estimates={k: round(v, 6) for k, v in s["plan_estimates"].items()},
                booth_pages=s["booth_pages"],
            )
            for s in sessions
        ]

    # ------------------------------------------------------------ 亮灯记录

    @app.post("/lighting-records", status_code=201, tags=["lighting"])
    def create_lighting_record(body: LightingRecordIn, day: str = DayParam, conn=Depends(get_conn)):
        """登记亮过的场次 / 补录、更正实测。

        - 不带 amounts：按该场预计用量记账（kind=estimated）；
        - 带 amounts：按实测读数记账（kind=actual）；
        - 同一场再次登记时，最新读数替换原扣量（旧记录留痕但不再计入）；
        - 含已启用轮展展位的场次必须用 actual_page（或 actual_pages）上报
          **实际展页**，且须与当前换页表一致，否则 4xx/409 不受理；
          用量沿用原页编号填写，扣款记到实际上展的册页（charged_amounts）；
        - amounts 中不得单列替换页编码的用量。
        """
        if body.amounts is not None and any(v < 0 for v in body.amounts.values()):
            raise HTTPException(400, "实测读数不能为负")

        rotations = _load_rotations(conn, day, enabled_only=True)
        session = conn.execute(
            "SELECT * FROM sessions WHERE day = ? AND code = ?", (day, body.session_code)
        ).fetchone()
        if session is None:
            raise HTTPException(404, f"当天不存在场次 {body.session_code}")
        exhibits = _load_exhibits(conn)
        if body.amounts is not None:
            unknown = set(body.amounts) - set(exhibits)
            if unknown:
                raise HTTPException(400, f"读数引用了未登记的展品: {sorted(unknown)}")
            for rot in rotations:
                if rot["replacement_page_code"] in body.amounts:
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "error": "replacement_page_usage_not_allowed",
                            "message": (
                                f"轮展展位 {rot['booth_code']} 已启用：实测录入不得单列替换页 "
                                f"{rot['replacement_page_code']} 的用量；请沿用原页编号 "
                                f"{rot['original_page_code']} 填写并用 actual_page 报实际展页"
                            ),
                            "session_code": body.session_code,
                            "booth_code": rot["booth_code"],
                            "replacement_page_code": rot["replacement_page_code"],
                        },
                    )

        est_codes = {
            r["exhibit_code"]
            for r in conn.execute(
                "SELECT exhibit_code FROM session_estimates WHERE day = ? AND session_code = ?",
                (day, body.session_code),
            ).fetchall()
        }
        amount_keys = set(body.amounts or {})
        contained = [
            rot
            for rot in rotations
            if rot["original_page_code"] in est_codes
            or rot["original_page_code"] in amount_keys
            or (body.booth_code is not None and rot["booth_code"] == body.booth_code)
        ]

        # 补录/更正时若未重复报 actual_page，允许沿用该场上一条有效记录已核对的展页
        prev_active = conn.execute(
            "SELECT id FROM lighting_records "
            "WHERE day = ? AND session_code = ? AND active = 1",
            (day, body.session_code),
        ).fetchone()
        prev_pages: dict[str, str] = {}
        if prev_active is not None:
            for p in conn.execute(
                "SELECT booth_code, actual_page_code FROM record_actual_pages WHERE record_id = ?",
                (prev_active["id"],),
            ).fetchall():
                prev_pages[p["booth_code"]] = p["actual_page_code"]

        actual_page_map: dict[str, str] = {}
        inherited_pages: set[str] = set()
        for rot in contained:
            ref: Any = None
            if body.actual_pages and rot["booth_code"] in body.actual_pages:
                ref = body.actual_pages[rot["booth_code"]]
            elif body.actual_page is not None:
                ref = body.actual_page
            elif rot["booth_code"] in prev_pages:
                ref = prev_pages[rot["booth_code"]]
                inherited_pages.add(rot["booth_code"])
            reported = normalize_page_ref(ref, rot) if ref is not None else None
            if ref is None:
                expected = resolve_page(rot, int(session["seq"]))
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "actual_page_required",
                        "message": (
                            f"场次 {body.session_code} 含轮展展位 {rot['booth_code']}，"
                            f"必须用 actual_page 上报实际展页（按当前换页表应为 {expected}）；"
                            "若为补录更正，也可沿用上一条有效记录已核对的实际展页"
                        ),
                        "session_code": body.session_code,
                        "booth_code": rot["booth_code"],
                        "seq": session["seq"],
                        "expected_page_code": expected,
                        "expected_page": expected,
                        "original_page_code": rot["original_page_code"],
                        "replacement_page_code": rot["replacement_page_code"],
                    },
                )
            if reported is None:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "error": "invalid_actual_page",
                        "message": (
                            f"actual_page 必须是展位 {rot['booth_code']} 的原页 "
                            f"{rot['original_page_code']} 或替换页 "
                            f"{rot['replacement_page_code']}（也可用 original/replacement）"
                        ),
                        "session_code": body.session_code,
                        "booth_code": rot["booth_code"],
                        "actual_page": ref,
                    },
                )
            expected = resolve_page(rot, int(session["seq"]))
            if reported != expected:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": "actual_page_conflict",
                        "message": (
                            f"场次 {body.session_code}（第 {session['seq']} 场）上报实际展页 "
                            f"{reported} 与入账时换页表不一致（应为 {expected}），不受理"
                        ),
                        "session_code": body.session_code,
                        "booth_code": rot["booth_code"],
                        "seq": session["seq"],
                        "actual_page_code": reported,
                        "actual_page": reported,
                        "reported_page": reported,
                        "expected_page_code": expected,
                        "expected_page": expected,
                        "scheduled_page": expected,
                    },
                )
            actual_page_map[rot["booth_code"]] = reported

        with tx(conn):
            prev = conn.execute(
                "SELECT * FROM lighting_records WHERE day = ? AND session_code = ? AND active = 1",
                (day, body.session_code),
            ).fetchone()
            replaced = None
            if prev is not None:
                rows = conn.execute(
                    "SELECT exhibit_code, charge_code, amount FROM record_amounts WHERE record_id = ?",
                    (prev["id"],),
                ).fetchall()
                replaced = {
                    "record_id": prev["id"],
                    "kind": prev["kind"],
                    "amounts": {r["exhibit_code"]: float(r["amount"]) for r in rows},
                    "charged_amounts": {
                        (r["charge_code"] or r["exhibit_code"]): float(r["amount"]) for r in rows
                    },
                }
                conn.execute("UPDATE lighting_records SET active = 0 WHERE id = ?", (prev["id"],))

            if body.amounts is None:
                kind = "estimated"
                rows = conn.execute(
                    "SELECT exhibit_code, amount FROM session_estimates WHERE day = ? AND session_code = ?",
                    (day, body.session_code),
                ).fetchall()
                amounts = {r["exhibit_code"]: float(r["amount"]) for r in rows}
            else:
                kind = "actual"
                amounts = {k: float(v) for k, v in body.amounts.items()}

            charge_for_key = {
                rot["original_page_code"]: actual_page_map[rot["booth_code"]]
                for rot in contained
            }
            charged_amounts: dict[str, float] = {}

            cur = conn.execute(
                "INSERT INTO lighting_records(day, session_code, kind, note, active, created_at)"
                " VALUES (?, ?, ?, ?, 1, ?)",
                (day, body.session_code, kind, body.note, _now()),
            )
            record_id = cur.lastrowid
            for ex_code, amount in amounts.items():
                charge_code = charge_for_key.get(ex_code, ex_code)
                conn.execute(
                    "INSERT INTO record_amounts(record_id, exhibit_code, amount, charge_code)"
                    " VALUES (?, ?, ?, ?)",
                    (record_id, ex_code, amount, charge_code),
                )
                charged_amounts[charge_code] = charged_amounts.get(charge_code, 0.0) + amount
            for booth_code, page_code in actual_page_map.items():
                conn.execute(
                    "INSERT INTO record_actual_pages(record_id, booth_code, actual_page_code)"
                    " VALUES (?, ?, ?)",
                    (record_id, booth_code, page_code),
                )

            plan_result = _replan(conn, day)
            usage = _usage(conn, day)

        primary_actual = actual_page_map.get(DEFAULT_BOOTH)
        if primary_actual is None and actual_page_map:
            primary_actual = next(iter(actual_page_map.values()))
        return {
            "record_id": record_id,
            "day": day,
            "session_code": body.session_code,
            "kind": kind,
            "applied_amounts": amounts,
            "charged_amounts": {k: round(v, 6) for k, v in charged_amounts.items()},
            "actual_page": primary_actual,
            "actual_pages": actual_page_map,
            "actual_page_inherited_from_previous": sorted(inherited_pages),
            "replaced": replaced,
            "usage_after": {k: round(v, 6) for k, v in usage.items()},
            "plan_result": plan_result,
        }

    @app.get("/lighting-records", tags=["lighting"])
    def list_lighting_records(day: str = DayParam, conn=Depends(get_conn)):
        """当天全部亮灯记录（含被替换留痕的旧记录、实际展页与扣款口径）。"""
        records = conn.execute(
            "SELECT * FROM lighting_records WHERE day = ? ORDER BY id", (day,)
        ).fetchall()
        amounts = conn.execute(
            """
            SELECT ra.record_id, ra.exhibit_code, ra.charge_code, ra.amount
            FROM record_amounts ra JOIN lighting_records lr ON lr.id = ra.record_id
            WHERE lr.day = ?
            """,
            (day,),
        ).fetchall()
        by_record: dict[int, dict[str, float]] = {}
        charged_by_record: dict[int, dict[str, float]] = {}
        for r in amounts:
            by_record.setdefault(r["record_id"], {})[r["exhibit_code"]] = float(r["amount"])
            charge = r["charge_code"] or r["exhibit_code"]
            charged_row = charged_by_record.setdefault(r["record_id"], {})
            charged_row[charge] = charged_row.get(charge, 0.0) + float(r["amount"])
        pages = conn.execute(
            """
            SELECT rap.record_id, rap.booth_code, rap.actual_page_code
            FROM record_actual_pages rap JOIN lighting_records lr ON lr.id = rap.record_id
            WHERE lr.day = ?
            """,
            (day,),
        ).fetchall()
        pages_by_record: dict[int, dict[str, str]] = {}
        for p in pages:
            pages_by_record.setdefault(p["record_id"], {})[p["booth_code"]] = p["actual_page_code"]
        return [
            {
                "record_id": r["id"],
                "session_code": r["session_code"],
                "kind": r["kind"],
                "note": r["note"],
                "active": bool(r["active"]),
                "created_at": r["created_at"],
                "amounts": by_record.get(r["id"], {}),
                "charged_amounts": {
                    k: round(v, 6) for k, v in charged_by_record.get(r["id"], {}).items()
                },
                "actual_pages": pages_by_record.get(r["id"], {}),
            }
            for r in records
        ]

    # ------------------------------------------------------------ 计划与总览

    @app.get("/plan/current", response_model=PlanOut | None, tags=["plan"])
    def current_plan(day: str = DayParam, conn=Depends(get_conn)):
        """当前生效的亮灯计划；超额被撤下时为 null。"""
        plan = _active_plan(conn, day)
        return _plan_out(conn, plan) if plan is not None else None

    @app.get("/status", tags=["plan"])
    def status(day: str = DayParam, conn=Depends(get_conn)):
        """当天总览：各展品用量、场次状态、当前计划、超额展品、轮展配置。"""
        exhibits = _load_exhibits(conn)
        used = _usage(conn, day)
        completed = _completed_codes(conn, day)
        sessions = _load_sessions(conn, day)
        remaining = [s for s in sessions if s["code"] not in completed]
        committed = _mandatory_committed([s for s in remaining if s["mandatory"]])
        ex_status = _exhibit_status(exhibits, used, committed)
        plan = _active_plan(conn, day)
        rotations = _load_rotations(conn, day)
        return {
            "day": day,
            "exhibits": ex_status,
            "sessions": [
                {
                    "code": s["code"],
                    "seq": s["seq"],
                    "status": "completed" if s["code"] in completed else "pending",
                    "display_page": s["display_page"],
                    "display_pages": s["display_pages"],
                    "planned_estimates": s["plan_estimates"],
                }
                for s in sessions
            ],
            "booth_rotations": [_rotation_out(r) for r in rotations],
            "plan": _plan_out(conn, plan) if plan is not None else None,
            "over_quota_exhibits": [st for st in ex_status if st.over_quota],
        }

    return app


app = create_app()
