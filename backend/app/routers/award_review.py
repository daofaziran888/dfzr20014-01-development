"""中标评审接口：出具评审回执、候选复核、幂等派车确认、调度回执接单。

路径前缀 /api/award-reviews。请求体同时接受英文键与中文业务键
（quote_no / 报价编号、carrier / 承运商 等），响应同时携带两套字段，
便于按报价编号复核与外部脚本对接。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, AliasChoices

from app.services.award_review import AwardError, award_review_service

router = APIRouter(prefix="/api/award-reviews", tags=["中标评审"])


class ReviewCreatePayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    shipment_id: str | int = Field(
        validation_alias=AliasChoices("shipment_id", "运输需求", "投标运单", "运单")
    )
    quote_nos: list[str | int] | None = Field(
        default=None,
        validation_alias=AliasChoices("quote_nos", "报价编号", "报价编号列表"),
    )
    buyer: str = Field(
        default="采购员",
        validation_alias=AliasChoices("buyer", "operator", "采购员", "负责人"),
    )
    note: str = Field(default="", validation_alias=AliasChoices("note", "remark", "备注说明"))


class DispatchConfirmPayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    quote_no: str | int = Field(
        validation_alias=AliasChoices("quote_no", "quote_id", "报价编号")
    )
    operator: str = Field(
        default="采购员",
        validation_alias=AliasChoices("operator", "buyer", "采购员", "确认人"),
    )
    vehicle_no: str = Field(
        default="",
        validation_alias=AliasChoices("vehicle_no", "vehicle", "车辆编号", "车辆"),
    )


class AcceptancePayload(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    quote_no: str | int = Field(
        validation_alias=AliasChoices("quote_no", "quote_id", "报价编号")
    )
    carrier: str = Field(validation_alias=AliasChoices("carrier", "承运商", "承运商名称"))
    vehicle_no: str = Field(
        validation_alias=AliasChoices("vehicle_no", "vehicle", "车辆编号", "已接单车辆")
    )
    operator: str = Field(
        default="调度",
        validation_alias=AliasChoices("operator", "dispatcher", "调度员", "负责人"),
    )


def _raise(error: AwardError) -> None:
    raise HTTPException(
        status_code=error.status_code,
        detail={"code": error.code, "message": error.message, **error.details},
    )


@router.post("")
def create_review(payload: ReviewCreatePayload) -> dict[str, Any]:
    """为同一运输需求的报价出具一轮中标评审，返回评审回执与可派车候选单。"""
    try:
        receipt = award_review_service.create_review(
            shipment_id=payload.shipment_id,
            quote_nos=payload.quote_nos,
            buyer=payload.buyer,
            note=payload.note,
        )
    except AwardError as exc:
        _raise(exc)
    return {
        "ok": True,
        "message": (
            f"中标评审 {receipt['review_no']} 已出具，"
            f"候选 {receipt['candidate_count']} 条报价，"
            f"推荐可派车报价 {receipt.get('recommended_quote_no') or '无'}"
        ),
        **receipt,
    }


@router.get("")
def list_reviews(shipment_id: str | None = None) -> dict[str, Any]:
    """历史评审列表，可按运输需求过滤；历史评审可继续查阅。"""
    items = award_review_service.list_reviews(shipment_id)
    return {"ok": True, "total": len(items), "items": items}


@router.get("/shipments/{shipment_id}/decision")
def shipment_decision(shipment_id: str) -> dict[str, Any]:
    """查询某运输需求当前唯一有效的派车决定。"""
    decision = award_review_service.get_decision_for_shipment(shipment_id)
    if decision is None:
        return {"ok": True, "shipment_id": shipment_id, "decision": None,
                "message": "该运输需求尚无有效派车决定"}
    return {"ok": True, "shipment_id": shipment_id, "decision": decision}


@router.get("/{review_no}")
def get_review(review_no: str) -> dict[str, Any]:
    """查阅评审回执：全部候选报价、承诺时效、评分与报价编号绑定关系。"""
    try:
        receipt = award_review_service.get_review(review_no)
    except AwardError as exc:
        _raise(exc)
    return {"ok": True, **receipt}


@router.get("/{review_no}/candidates")
def review_candidates(review_no: str) -> dict[str, Any]:
    """可派车候选单（叠加报价当前状态，核对哪些候选仍可派车）。"""
    try:
        sheet = award_review_service.candidate_sheet(review_no)
    except AwardError as exc:
        _raise(exc)
    return {"ok": True, **sheet}


@router.get("/{review_no}/lines/{quote_no}")
def verify_quote_line(review_no: str, quote_no: str) -> dict[str, Any]:
    """按对应报价编号复核该次评审中的报价与评分。"""
    try:
        result = award_review_service.verify_line(review_no, quote_no)
    except AwardError as exc:
        _raise(exc)
    return {"ok": True, **result}


@router.post("/{review_no}/decisions")
def confirm_dispatch(review_no: str, payload: DispatchConfirmPayload) -> dict[str, Any]:
    """采购员按评审编号确认派车。

    以评审编号幂等：超时后用同一评审编号重试，返回首次成立的原决定；
    同一运输需求仅允许一项有效派车决定，并发确认由数据库唯一约束兜底。
    """
    try:
        decision, replayed = award_review_service.confirm_dispatch(
            review_no=review_no,
            quote_no=payload.quote_no,
            operator=payload.operator,
            vehicle_no=payload.vehicle_no,
        )
    except AwardError as exc:
        _raise(exc)
    if replayed:
        message = (
            f"评审 {review_no} 的派车决定此前已成立（报价 {decision['quote_no']}），"
            "本次为重试，返回原决定，未重复占车"
        )
    else:
        message = (
            f"评审 {review_no} 派车决定已成立：{decision['carrier']} "
            f"报价 {decision['quote_no']}（{decision['amount']:g}元）"
        )
    return {"ok": True, "replayed": replayed, "already_established": True,
            "message": message, "decision": decision}


@router.get("/{review_no}/decision")
def get_dispatch_decision(review_no: str) -> dict[str, Any]:
    """超时重投后查询原评审的派车决定是否已经成立。"""
    decision = award_review_service.get_decision(review_no)
    if decision is None:
        return {"ok": True, "review_no": review_no, "established": False,
                "decision": None, "message": "该评审尚无派车决定"}
    return {"ok": True, "review_no": review_no, "established": True,
            "already_established": True, "decision": decision,
            "message": f"上一笔派车决定已成立，记录报价编号 {decision['quote_no']}"}


@router.post("/{review_no}/acceptance")
def accept_dispatch(review_no: str, payload: AcceptancePayload) -> dict[str, Any]:
    """调度收到评审确认后，按评审回执核对承运商与本次报价，回传车辆及关联运单。"""
    try:
        result = award_review_service.accept_dispatch(
            review_no=review_no,
            quote_no=payload.quote_no,
            carrier=payload.carrier,
            vehicle_no=payload.vehicle_no,
            operator=payload.operator,
        )
    except AwardError as exc:
        _raise(exc)
    return result
