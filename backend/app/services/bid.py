"""竞价报价领域服务：承运商对运单提交报价，报价金额与承诺时效将用于后续智能匹配。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class BidService(BaseModuleService):
    MODULE = "bid"
    ENTITY = "报价记录"
    OPERATION_TERM = "提交报价"
    ACTION_HOLD = None
    LIST_FIELDS = ["承运商", "投标运单", "报价金额", "承诺时效", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["承运商", "投标运单", "报价金额", "承诺时效"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"提交报价": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        try:
            amount = float(values.get("报价金额", 0))
            if amount <= 0:
                return "报价金额必须大于0"
        except (ValueError, TypeError):
            return "报价金额必须为有效数字"
        try:
            lead_time = int(values.get("承诺时效", 0))
            if lead_time <= 0:
                return "承诺时效必须大于0"
        except (ValueError, TypeError):
            return "承诺时效必须为有效整数（天）"
        carrier_name = str(values.get("承运商", "")).strip()
        if carrier_name:
            carrier_rows = store.rows("carrier")
            if not any(r.get("公司名称") == carrier_name for r in carrier_rows):
                return f"承运商「{carrier_name}」不存在"
        return None

    def get_bids_for_shipment(self, shipment_id: int) -> list[dict[str, Any]]:
        """返回对指定运单的所有已确认报价。"""
        rows = store.rows(self.MODULE)
        return [
            r for r in rows
            if str(r.get("投标运单")) == str(shipment_id) and r.get("status") == "已确认"
        ]