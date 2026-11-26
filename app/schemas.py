"""请求/响应模型（带 Swagger 示例，方便从 /docs 直接演示）。"""
from __future__ import annotations

from typing import Any

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


class ExhibitIn(BaseModel):
    code: str = Field(min_length=1, max_length=64, examples=["scroll-a"])
    name: str = Field(min_length=1, max_length=200, examples=["山水画卷 A"])
    daily_quota: float = Field(ge=0, examples=[100.0], description="当天光照额度（如 lux·h）")


class SessionIn(BaseModel):
    code: str = Field(min_length=1, max_length=64, examples=["S1"])
    seq: int = Field(ge=1, le=18, examples=[1], description="场次顺序 1-18")
    mandatory: bool = Field(default=False, examples=[True], description="是否必开灯")
    estimates: dict[str, float] = Field(
        default_factory=dict,
        examples=[{"page-orig": 10.0}],
        description="全程亮灯对每件展品的预计用量，键为展品编码；"
        "轮展展位沿用原页编号填写，系统按排定展页归集额度",
    )


class LightingRecordIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    session_code: str = Field(min_length=1, examples=["S3"])
    amounts: dict[str, float] | None = Field(
        default=None,
        examples=[{"page-orig": 12.0}],
        description="实测读数，沿用原页编号；缺省表示按该场预计用量记账",
    )
    note: str | None = Field(default=None, examples=["补录：换页后实测"])
    actual_page: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "actual_page", "actual_page_code", "actual_display_page",
            "display_page", "shown_page", "shown_page_code",
            "reported_page", "page_code", "page",
        ),
        examples=["page-repl"],
        description="该场展位实际所展册页编码（或 original/replacement、原页/替换页）；"
        "含轮展展位的场次必填，且须与当前换页表一致",
    )
    actual_pages: dict[str, str] | None = Field(
        default=None,
        description="多个展位时按 booth_code 指定实际展页",
    )
    booth_code: str | None = Field(
        default=None, description="展位编码（单展位时可省略，默认 default）"
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_actual_page_dict(cls, data: Any) -> Any:
        if isinstance(data, dict):
            ap = data.get("actual_page")
            if isinstance(ap, dict):
                data = dict(data)
                data["actual_page"] = ap.get("code") or ap.get("page_code") or ap.get("page")
        return data


class ScheduleRuleIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_seq: int = Field(
        ge=1,
        le=18,
        validation_alias=AliasChoices(
            "from_seq", "seq", "start_seq", "start_sequence",
            "from_sequence", "since_seq", "from",
        ),
        examples=[3],
        description="从第几场序起",
    )
    page_code: str = Field(
        min_length=1,
        validation_alias=AliasChoices(
            "page_code", "page", "to", "to_page", "target", "target_page",
            "target_page_code", "display_page",
        ),
        examples=["page-repl"],
        description="该场序起展哪一页：册页编码，或 original/replacement（原页/替换页）",
    )


class ScheduleBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    rules: list[ScheduleRuleIn] | None = Field(
        default_factory=list,
        validation_alias=AliasChoices(
            "rules", "schedule", "page_changes", "changes",
            "change_table", "items",
        ),
        description="换页表；空表表示全天展原页",
    )


class BoothRotationIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    booth_code: str = Field(
        default="default",
        min_length=1,
        max_length=64,
        validation_alias=AliasChoices(
            "booth_code", "booth_id", "booth", "code", "stand_code"
        ),
        examples=["booth-1"],
    )
    original_page_code: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "original_page_code", "original_page", "original",
            "source_page_code", "source_page", "primary_page_code",
        ),
        examples=["page-orig"],
        description="原页编码（已登记展品）；展位预计量/实测量沿用此编号填写。"
        "PUT 调整时可省略，沿用已登记的两页",
    )
    replacement_page_code: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "replacement_page_code", "replacement_page", "replacement",
            "replace_page_code", "alternate_page_code", "alternative_page_code",
        ),
        examples=["page-repl"],
        description="替换页编码（已登记展品）；PUT 调整时可省略",
    )
    enabled: bool | None = Field(
        default=None,
        description="是否立即启用；缺省时无冲突即启用，有“单列替换页用量”冲突则建为停用草稿",
    )
    rules: list[ScheduleRuleIn] = Field(
        default_factory=list,
        validation_alias=AliasChoices(
            "rules", "schedule", "page_changes", "changes", "change_table"
        ),
        examples=[[{"from_seq": 3, "page_code": "page-repl"}]],
        description="初始换页表，可稍后用 PUT .../schedule 调整",
    )

    @model_validator(mode="before")
    @classmethod
    def _unwrap_nested_pages(cls, data: Any) -> Any:
        """兼容 {"pages": {"original_page_code": ..., "replacement_page_code": ...}}。"""
        if not isinstance(data, dict):
            return data
        data = dict(data)
        nested = None
        for key in ("pages", "page_pair", "rotation_pages"):
            if isinstance(data.get(key), dict):
                nested = data[key]
                break
        if nested:
            for target, choices in (
                ("original_page_code", ("original_page_code", "original_page", "original")),
                ("replacement_page_code", ("replacement_page_code", "replacement_page", "replacement")),
            ):
                if data.get(target) is None:
                    for c in choices:
                        if nested.get(c) is not None:
                            data[target] = nested[c]
                            break
        return data


class SessionOut(BaseModel):
    code: str
    seq: int
    mandatory: bool
    estimates: dict[str, float]
    status: str  # completed / pending
    in_plan: str | None  # mandatory / optional / None
    # 轮展相关（无轮展时 display_page 为 None）
    display_page: str | None = None
    display_page_code: str | None = None  # display_page 的同义字段
    scheduled_page: str | None = None  # display_page 的别名
    scheduled_page_code: str | None = None
    page: str | None = None  # 同上，兼容不同命名
    shown_page: str | None = None
    display_pages: dict[str, str] = Field(default_factory=dict)
    schedule_pages: dict[str, str] = Field(
        default_factory=dict, description="每个启用展位按场序解析出的排定展页（含不含该展位用量的场次）"
    )
    planned_estimates: dict[str, float] = Field(
        default_factory=dict, description="按排定展页重新归集后的预计量（占额度口径）"
    )
    booth_pages: list[dict[str, Any]] = Field(default_factory=list)


class ExhibitStatus(BaseModel):
    code: str
    name: str
    daily_quota: float
    used: float
    committed_mandatory: float
    remaining: float
    over_quota: bool


class PlanItem(BaseModel):
    session_code: str
    seq: int
    kind: str  # mandatory / optional
    display_page: str | None = None
    display_page_code: str | None = None
    scheduled_page: str | None = None
    page: str | None = None


class PlanOut(BaseModel):
    id: int
    day: str
    status: str
    reason: str | None
    items: list[PlanItem]


class PlanResult(BaseModel):
    plan_status: str  # active / withdrawn
    plan: PlanOut | None
    over_quota_exhibits: list[ExhibitStatus]
