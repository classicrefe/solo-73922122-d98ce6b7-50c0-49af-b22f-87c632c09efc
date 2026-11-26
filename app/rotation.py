"""展位轮展 / 换页表的纯领域逻辑（不依赖 FastAPI，便于单测）。

规则：
- 一个展位在两件已登记册页之间轮展：原页（original）与替换页（replacement）；
- 换页表由若干“从 from_seq 场序起展 page_code”的规则组成；
- 场序早于第一条换页规则时展原页（首次换页前展原页）；
- 展位用量沿用原页编号录入；排计划时按排定展页重新归集预计量，
  已亮场则按上报且核对一致的实际展页扣账。
"""
from __future__ import annotations

from typing import Any

# 允许用角色名代替具体册页编码
ROLE_ALIASES: dict[str, str] = {
    "original": "original",
    "orig": "original",
    "primary": "original",
    "source": "original",
    "原页": "original",
    "原件": "original",
    "replacement": "replacement",
    "replace": "replacement",
    "alternate": "replacement",
    "alternative": "replacement",
    "second": "replacement",
    "repl": "replacement",
    "替换页": "replacement",
    "替代页": "replacement",
    "换页": "replacement",
}

DEFAULT_BOOTH = "default"


def normalize_page_ref(ref: Any, rotation: dict) -> str | None:
    """把“册页编码 / original / replacement / 原页 / 替换页”统一成册页编码。

    无法识别或不属于该展位两页时返回 None。
    rotation 需含 original_page_code / replacement_page_code。
    """
    if ref is None:
        return None
    if isinstance(ref, dict):
        ref = ref.get("code") or ref.get("page_code") or ref.get("page")
    ref = str(ref).strip()
    original = rotation["original_page_code"]
    replacement = rotation["replacement_page_code"]
    if ref == original:
        return original
    if ref == replacement:
        return replacement
    role = ROLE_ALIASES.get(ref.lower()) if ref.isascii() else ROLE_ALIASES.get(ref)
    if role == "original":
        return original
    if role == "replacement":
        return replacement
    return None


def resolve_page(rotation: dict, seq: int, rules: list[dict] | None = None) -> str:
    """按换页表解析某场序应展的册页编码；首次换页前为原页。"""
    page = rotation["original_page_code"]
    table = rotation.get("rules", []) if rules is None else rules
    for rule in sorted(table, key=lambda r: r["from_seq"]):
        if seq >= int(rule["from_seq"]):
            page = rule["page_code"]
        else:
            break
    return page


def normalize_rules(
    raw_rules: list[Any], rotation: dict
) -> tuple[list[dict], list[dict]]:
    """校验并规范化换页规则。

    返回 (rules, errors)：rules 为 [{from_seq, page_code}]（按 from_seq 升序），
    errors 为可直接回给调用方的结构化错误。
    """
    rules: list[dict] = []
    errors: list[dict] = []
    seen_seq: set[int] = set()
    for i, item in enumerate(raw_rules):
        if not isinstance(item, dict):
            errors.append({"index": i, "message": "规则必须是对象"})
            continue
        from_seq = item.get("from_seq", item.get("seq"))
        page_ref = item.get("page_code", item.get("page"))
        try:
            from_seq = int(from_seq)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            errors.append({"index": i, "message": "from_seq 必须是 1-18 的场序"})
            continue
        if not 1 <= from_seq <= 18:
            errors.append({"index": i, "from_seq": from_seq, "message": "from_seq 必须在 1-18 之间"})
            continue
        if from_seq in seen_seq:
            errors.append({"from_seq": from_seq, "message": "同一场序只能有一条换页规则"})
            continue
        seen_seq.add(from_seq)
        page_code = normalize_page_ref(page_ref, rotation)
        if page_code is None:
            errors.append(
                {
                    "from_seq": from_seq,
                    "page": page_ref,
                    "message": "换页目标必须是该展位的原页或替换页",
                }
            )
            continue
        rules.append({"from_seq": from_seq, "page_code": page_code})
    rules.sort(key=lambda r: r["from_seq"])
    return rules, errors


def reallocate_estimates(
    estimates: dict[str, float],
    seq: int,
    rotations: list[dict],
) -> tuple[dict[str, float], dict[str, str]]:
    """把按原页编号录入的展位预计量重归集到排定展页。

    返回 (plan_estimates, display_pages)：
    - plan_estimates：用于占额度/排计划的预计量（原页键被挪到排定展页键）；
    - display_pages：{booth_code: 排定展页编码}，仅含该场次实际包含的展位
      （以预计量中出现原页编号为准）。
    """
    plan_estimates = dict(estimates)
    display_pages: dict[str, str] = {}
    for rot in rotations:
        original = rot["original_page_code"]
        if original not in estimates:
            continue
        target = resolve_page(rot, seq)
        amount = plan_estimates.pop(original, 0.0)
        # 正常数据下 target 不会与其它行撞键；撞键时合并以保证额度不丢
        plan_estimates[target] = plan_estimates.get(target, 0.0) + amount
        display_pages[rot["booth_code"]] = target
    return plan_estimates, display_pages
