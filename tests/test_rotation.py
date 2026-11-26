"""展位册页轮展 / 换页表 / 实际展页扣账 的端到端测试。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

DAY = "2026-11-27"
OTHER_DAY = "2026-11-28"
ORIG = "page-orig"
REPL = "page-repl"


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "rotation.db"))
    with TestClient(app) as c:
        yield c


def make_pages(client: TestClient, orig_quota=100.0, repl_quota=25.0):
    assert client.post("/exhibits", json={"code": ORIG, "name": "原页", "daily_quota": orig_quota}).status_code == 201
    assert client.post("/exhibits", json={"code": REPL, "name": "替换页", "daily_quota": repl_quota}).status_code == 201


def make_five_sessions(client: TestClient):
    """S1 必开，S2-S5 可选；每场展位预计量 10，全部沿用原页编号。"""
    sessions = [
        {"code": "S1", "seq": 1, "mandatory": True, "estimates": {ORIG: 10}},
        {"code": "S2", "seq": 2, "mandatory": False, "estimates": {ORIG: 10}},
        {"code": "S3", "seq": 3, "mandatory": False, "estimates": {ORIG: 10}},
        {"code": "S4", "seq": 4, "mandatory": False, "estimates": {ORIG: 10}},
        {"code": "S5", "seq": 5, "mandatory": False, "estimates": {ORIG: 10}},
    ]
    r = client.post(f"/sessions?day={DAY}", json=sessions)
    assert r.status_code == 201, r.text


def enable_rotation(client: TestClient, rules=None, booth="booth-1"):
    body = {
        "booth_code": booth,
        "original_page_code": ORIG,
        "replacement_page_code": REPL,
        "enabled": True,
        "rules": rules if rules is not None else [{"from_seq": 3, "page_code": REPL}],
    }
    r = client.post(f"/booth-rotations?day={DAY}", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def pages_by_session(client: TestClient):
    rows = client.get(f"/sessions?day={DAY}").json()
    return {s["code"]: s["display_page"] for s in rows}


# ---------------------------------------------------------------- 配置/展示

def test_create_rotation_and_display_pages_before_first_switch(client):
    make_pages(client)
    make_five_sessions(client)
    enable_rotation(client, rules=[{"from_seq": 3, "page_code": REPL}])
    pages = pages_by_session(client)
    # 第 3 场起展替换页；首次换页前（S1/S2）展原页
    assert pages == {"S1": ORIG, "S2": ORIG, "S3": REPL, "S4": REPL, "S5": REPL}
    sessions = client.get(f"/sessions?day={DAY}").json()
    by_code = {s["code"]: s for s in sessions}
    # 预计量仍按原页编号填写
    assert by_code["S3"]["estimates"] == {ORIG: 10.0}
    # 占额度口径已归集到排定展页
    assert by_code["S3"]["planned_estimates"] == {REPL: 10.0}
    assert by_code["S1"]["planned_estimates"] == {ORIG: 10.0}
    # 别名同值
    assert by_code["S3"]["scheduled_page"] == REPL
    assert by_code["S3"]["page"] == REPL
    assert by_code["S3"]["display_pages"] == {"booth-1": REPL}


def test_empty_schedule_means_original_all_day(client):
    make_pages(client)
    make_five_sessions(client)
    enable_rotation(client, rules=[])
    assert set(pages_by_session(client).values()) == {ORIG}


def test_role_words_accepted_in_rules_and_actual_page(client):
    make_pages(client)
    make_five_sessions(client)
    # 规则用角色名 replacement
    enable_rotation(client, rules=[{"from_seq": 2, "page": "replacement"}])
    assert pages_by_session(client)["S2"] == REPL
    # actual_page 也用角色名
    r = client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S2", "actual_page": "替换页"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["actual_page"] == REPL


# ---------------------------------------------------------------- 额度/排计划

def test_estimate_occupies_scheduled_page_quota(client):
    make_pages(client, orig_quota=100, repl_quota=25)
    make_five_sessions(client)
    body = enable_rotation(client)
    optional = [i["session_code"] for i in body["plan_result"]["plan"]["items"] if i["kind"] == "optional"]
    # 必开 S1 占原页 10；S2 原页 10 可排；S3/S4/S5 各占替换页 10，
    # 替换页额度 25 最多容纳两场，同数量优先靠前 → S3/S4
    assert optional == ["S2", "S3", "S4"]
    # 计划项也带展页
    items = {i["session_code"]: i for i in body["plan_result"]["plan"]["items"]}
    assert items["S3"]["display_page"] == REPL


def test_valid_schedule_change_replans_and_takes_effect_atomically(client):
    make_pages(client, orig_quota=100, repl_quota=25)
    make_five_sessions(client)
    enable_rotation(client)
    # 先点亮 S3（替换页），阻止把 S3 改回原页
    r = client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S3", "actual_page": REPL},
    )
    assert r.status_code == 201, r.text
    plan_before = client.get(f"/plan/current?day={DAY}").json()
    old_plan_id = plan_before["id"]

    # 合法改表：S3 仍为替换页（已亮场不变），S5 从替换页改回原页
    r = client.put(
        f"/booth-rotations/booth-1/schedule?day={DAY}",
        json={"rules": [{"from_seq": 3, "page_code": REPL}, {"from_seq": 5, "page_code": ORIG}]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["plan_result"]["plan_status"] == "active"
    # S5 回到原页后，替换页只剩 S4 占用，可选场变为 S2/S4/S5（最多 3 可选）
    optional = [
        i["session_code"]
        for i in r.json()["plan_result"]["plan"]["items"]
        if i["kind"] == "optional"
    ]
    assert optional == ["S2", "S4", "S5"]
    assert pages_by_session(client)["S5"] == ORIG
    # 旧计划被 supersede，新计划生效
    plan_after = client.get(f"/plan/current?day={DAY}").json()
    assert plan_after["id"] != old_plan_id


# ---------------------------------------------------------------- 启用冲突

def test_enable_rejected_when_existing_session_separately_lists_replacement(client):
    make_pages(client)
    # 已有场次同时单列了替换页用量
    r = client.post(
        f"/sessions?day={OTHER_DAY}",
        json=[{"code": "X1", "seq": 1, "estimates": {ORIG: 5, REPL: 7}}],
    )
    assert r.status_code == 201, r.text
    # 先建停用草稿
    r = client.post(
        f"/booth-rotations?day={OTHER_DAY}",
        json={
            "booth_code": "b1",
            "original_page_code": ORIG,
            "replacement_page_code": REPL,
            "enabled": False,
        },
    )
    assert r.status_code == 201
    # 启用被拒，指出场次
    r = client.post(f"/booth-rotations/b1/enable?day={OTHER_DAY}")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "X1" in detail["sessions"]
    assert any(c["session_code"] == "X1" for c in detail["conflicts"])
    # 仍为停用，计划未受轮展影响
    rot = client.get(f"/booth-rotations/b1?day={OTHER_DAY}").json()
    assert rot["enabled"] is False


def test_create_with_implicit_enable_persists_draft_and_reports_conflict(client):
    make_pages(client)
    client.post(
        f"/sessions?day={OTHER_DAY}",
        json=[{"code": "X9", "seq": 2, "estimates": {REPL: 3}}],
    )
    # 不传 enabled：创建成功但因冲突未启用
    r = client.post(
        f"/booth-rotations?day={OTHER_DAY}",
        json={"original_page_code": ORIG, "replacement_page_code": REPL},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["enabled"] is False
    assert "X9" in body["enable_conflict"]["sessions"]
    # 随后显式启用仍 409
    assert client.post(f"/booth-rotations/default/enable?day={OTHER_DAY}").status_code == 409


def test_after_enable_replacement_line_entries_are_rejected(client):
    make_pages(client)
    make_five_sessions(client)
    enable_rotation(client)
    # 新场次预计量单列替换页 → 退回
    r = client.post(
        f"/sessions?day={DAY}",
        json=[{"code": "S6", "seq": 6, "estimates": {ORIG: 10, REPL: 4}}],
    )
    assert r.status_code == 400
    assert REPL in r.text and "S6" in r.text
    # 亮灯实测量单列替换页 → 退回
    r = client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S1", "amounts": {REPL: 5}, "actual_page": ORIG},
    )
    assert r.status_code == 400
    # 被拒后没有产生任何记录
    recs = client.get(f"/lighting-records?day={DAY}").json()
    assert recs == []


# ---------------------------------------------------------------- 亮灯校验/扣账

def test_lighting_requires_actual_page(client):
    make_pages(client)
    make_five_sessions(client)
    enable_rotation(client)
    r = client.post(f"/lighting-records?day={DAY}", json={"session_code": "S3"})
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert detail["error"] == "actual_page_required"
    assert detail["expected_page_code"] == REPL


def test_lighting_rejects_page_mismatch_with_table(client):
    make_pages(client)
    make_five_sessions(client)
    enable_rotation(client)
    # S3 按表应展替换页，却上报原页 → 409 不受理
    r = client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S3", "actual_page": ORIG},
    )
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "actual_page_conflict"
    assert detail["expected_page_code"] == REPL
    assert detail["actual_page_code"] == ORIG
    assert "S3" in detail["message"]
    # 未入账：已用量仍为 0
    ex = {e["code"]: e for e in client.get(f"/exhibits?day={DAY}").json()}
    assert ex[ORIG]["used"] == 0 and ex[REPL]["used"] == 0


def test_estimated_lighting_charges_actual_page(client):
    make_pages(client)
    make_five_sessions(client)
    enable_rotation(client)
    # S3 不带 amounts：按预计量 10，但扣到实际展页 REPL
    r = client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S3", "actual_page": REPL},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["kind"] == "estimated"
    assert body["applied_amounts"] == {ORIG: 10.0}
    assert body["charged_amounts"] == {REPL: 10.0}
    assert body["usage_after"] == {REPL: 10.0}
    ex = {e["code"]: e for e in client.get(f"/exhibits?day={DAY}").json()}
    assert ex[REPL]["used"] == 10.0
    assert ex[ORIG]["used"] == 0.0


def test_actual_entry_and_correction_charge_reported_page(client):
    make_pages(client)
    make_five_sessions(client)
    enable_rotation(client)
    # 补录实测：沿用原页编号填 12，实际展替换页 → REPL 扣 12
    r = client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S4", "amounts": {ORIG: 12}, "actual_page": REPL},
    )
    assert r.status_code == 201, r.text
    assert r.json()["charged_amounts"] == {REPL: 12.0}
    assert r.json()["usage_after"] == {REPL: 12.0}
    # 更正为 8，仍报替换页 → 替换原扣量
    r = client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S4", "amounts": {ORIG: 8}, "actual_page": REPL},
    )
    assert r.status_code == 201
    body = r.json()
    assert body["replaced"]["amounts"] == {ORIG: 12.0}
    assert body["usage_after"] == {REPL: 8.0}
    records = client.get(f"/lighting-records?day={DAY}").json()
    assert len(records) == 2
    active = [r for r in records if r["active"]]
    assert active[0]["charged_amounts"] == {REPL: 8.0}
    assert active[0]["actual_pages"] == {"booth-1": REPL}


def test_correction_without_actual_page_inherits_verified_page(client):
    make_pages(client)
    make_five_sessions(client)
    enable_rotation(client)
    # 首次亮灯必须报实际展页
    assert client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S3", "actual_page": REPL},
    ).status_code == 201
    # 补录只发 amounts（基线风格），不重复报 actual_page → 沿用已核对的 REPL
    r = client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S3", "amounts": {ORIG: 11}},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["charged_amounts"] == {REPL: 11.0}
    assert body["actual_pages"] == {"booth-1": REPL}
    assert body["actual_page_inherited_from_previous"] == ["booth-1"]
    assert body["usage_after"] == {REPL: 11.0}


def test_original_side_session_charges_original(client):
    make_pages(client)
    make_five_sessions(client)
    enable_rotation(client)
    r = client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S1", "amounts": {ORIG: 7}, "actual_page": ORIG},
    )
    assert r.status_code == 201
    assert r.json()["charged_amounts"] == {ORIG: 7.0}
    assert r.json()["usage_after"] == {ORIG: 7.0}


# ---------------------------------------------------------------- 改表冲突

def test_schedule_change_conflict_lists_sessions_and_keeps_table_and_plan(client):
    make_pages(client)
    make_five_sessions(client)
    enable_rotation(client)
    # S3 报替换页入账；S4 也报替换页入账
    for s in ("S3", "S4"):
        r = client.post(
            f"/lighting-records?day={DAY}",
            json={"session_code": s, "actual_page": REPL},
        )
        assert r.status_code == 201, r.text
    plan_before = client.get(f"/plan/current?day={DAY}").json()

    # 新表 from_seq=4 起替换页：S3 将从 REPL 变成 ORIG → 冲突
    r = client.put(
        f"/booth-rotations/booth-1/schedule?day={DAY}",
        json={"rules": [{"from_seq": 4, "page_code": REPL}]},
    )
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "schedule_conflicts_with_lit_sessions"
    codes = set(detail["sessions"])
    assert "S3" in codes
    # S4 仍为替换页，不冲突
    conflict_codes = {c["session_code"] for c in detail["conflicts"]}
    assert conflict_codes == {"S3"}
    c0 = detail["conflicts"][0]
    assert c0["actual_page_code"] == REPL and c0["scheduled_page_code"] == ORIG

    # 原表保留：仍是第 3 场起替换页
    sched = client.get(f"/booth-rotations/booth-1/schedule?day={DAY}").json()
    assert [(x["from_seq"], x["page_code"]) for x in sched["rules"]] == [(3, REPL)]
    # 原计划保留（id 不变）
    plan_after = client.get(f"/plan/current?day={DAY}").json()
    assert plan_after["id"] == plan_before["id"]
    # 场次展页不变
    assert pages_by_session(client)["S3"] == REPL


def test_conflict_response_when_multiple_lit_sessions_would_change(client):
    make_pages(client)
    make_five_sessions(client)
    enable_rotation(client, rules=[{"from_seq": 2, "page_code": REPL}])
    for s in ("S2", "S3"):
        assert client.post(
            f"/lighting-records?day={DAY}",
            json={"session_code": s, "actual_page": REPL},
        ).status_code == 201
    # 改成全天原页：两场都冲突
    r = client.put(
        f"/booth-rotations/booth-1/schedule?day={DAY}",
        json={"rules": []},
    )
    assert r.status_code == 409
    assert set(r.json()["detail"]["sessions"]) == {"S2", "S3"}


# ---------------------------------------------------------------- 别名/总览

def test_singleton_and_rotation_aliases_work(client):
    make_pages(client)
    # /rotation 缺省展位
    r = client.put(
        f"/rotation?day={DAY}",
        json={
            "original_page_code": ORIG,
            "replacement_page_code": REPL,
            "enabled": True,
            "rules": [{"from_seq": 2, "page": REPL}],
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["booth_code"] == "default"
    r = client.put(f"/rotation/schedule?day={DAY}", json={"rules": []})
    assert r.status_code == 200, r.text
    # 先设一条非空规则，再用 GET 读取：GET 不得清空换页表
    r = client.put(
        f"/rotation/schedule?day={DAY}",
        json={"rules": [{"from_seq": 3, "page_code": REPL}]},
    )
    assert r.status_code == 200
    g = client.get(f"/rotation/schedule?day={DAY}")
    assert g.status_code == 200
    assert [x["from_seq"] for x in g.json()["rules"]] == [3]
    g2 = client.get(f"/rotation/schedule?day={DAY}")
    assert [x["from_seq"] for x in g2.json()["rules"]] == [3]
    # /rotations 复数别名也能查
    r = client.get(f"/rotations?day={DAY}")
    assert r.status_code == 200
    assert r.json()[0]["booth_code"] == "default"


def test_status_includes_rotation_and_session_pages(client):
    make_pages(client)
    make_five_sessions(client)
    enable_rotation(client)
    status = client.get(f"/status?day={DAY}").json()
    assert len(status["booth_rotations"]) == 1
    pages = {s["code"]: s["display_page"] for s in status["sessions"]}
    assert pages["S3"] == REPL


def test_health_and_docs(client):
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    assert "/booth-rotations" in spec["paths"]
    assert "/lighting-records" in spec["paths"]


def test_put_item_url_with_rules_only_keeps_pages(client):
    make_pages(client)
    make_five_sessions(client)
    enable_rotation(client)
    # PUT /booth-rotations/{code} 只给 rules，省略两页编码 → 沿用已登记的页
    r = client.put(
        f"/booth-rotations/booth-1?day={DAY}",
        json={"rules": [{"from_seq": 2, "page_code": REPL}]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["original_page_code"] == ORIG
    assert pages_by_session(client)["S1"] == ORIG
    assert pages_by_session(client)["S2"] == REPL


def test_display_page_resolves_by_seq_even_without_booth_estimate(client):
    make_pages(client)
    # 一场不含原页用量的场次（只有其它... 这里直接无 estimates）
    r = client.post(
        f"/sessions?day={DAY}",
        json=[{"code": "T1", "seq": 4, "mandatory": False, "estimates": {}}],
    )
    assert r.status_code == 201, r.text
    enable_rotation(client)
    rows = {s["code"]: s for s in client.get(f"/sessions?day={DAY}").json()}
    # 换页表按场序对每场给出展页
    assert rows["T1"]["display_page"] == REPL
    assert rows["T1"]["schedule_pages"] == {"booth-1": REPL}
    assert rows["T1"]["booth_pages"][0]["included"] is False
    # 不含展位用量：亮灯无需报实际展页
    r = client.post(f"/lighting-records?day={DAY}", json={"session_code": "T1"})
    assert r.status_code == 201, r.text


def test_put_item_url_rules_only_conflict_also_preserves(client):
    make_pages(client)
    make_five_sessions(client)
    enable_rotation(client)
    assert client.post(
        f"/lighting-records?day={DAY}",
        json={"session_code": "S3", "actual_page": REPL},
    ).status_code == 201
    plan_before = client.get(f"/plan/current?day={DAY}").json()
    # 经 PUT /booth-rotations/{code} 下发改表，同样必须冲突拒绝、保留原表/原计划
    r = client.put(
        f"/booth-rotations/booth-1?day={DAY}",
        json={"rules": [{"from_seq": 4, "page_code": REPL}]},
    )
    assert r.status_code == 409
    assert "S3" in r.json()["detail"]["sessions"]
    sched = client.get(f"/booth-rotations/booth-1/schedule?day={DAY}").json()
    assert [(x["from_seq"], x["page_code"]) for x in sched["rules"]] == [(3, REPL)]
    assert client.get(f"/plan/current?day={DAY}").json()["id"] == plan_before["id"]


def test_booth_id_alias_and_page_path_alias(client):
    make_pages(client)
    # booth_id 字段别名 + /page-rotations 路径别名
    r = client.post(
        f"/page-rotations?day={DAY}",
        json={
            "booth_id": "b-x",
            "original_page": ORIG,
            "replacement_page": REPL,
            "enabled": True,
            "schedule": [{"start_seq": 2, "target": REPL}],
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["booth_code"] == "b-x"
    got = client.get(f"/page-rotations/b-x?day={DAY}").json()
    assert got["rules"][0]["from_seq"] == 2
