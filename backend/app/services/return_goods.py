"""回单退回领域服务：收货人退回货物登记，处理退货后标记原运单异常。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ReturnGoodsService(BaseModuleService):
    MODULE = "return_goods"
    ENTITY = "退货记录"
    OPERATION_TERM = "处理退货"
    ACTION_HOLD = None
    LIST_FIELDS = ["原运单号", "退货原因", "退货数量", "处理意见", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["原运单号", "退货原因", "退货数量"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"处理退货": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    RETURN_REASONS = {"质量问题", "数量不符", "规格错误", "运输损坏", "其他"}

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        reason = str(values.get("退货原因", "")).strip()
        if reason and reason not in self.RETURN_REASONS:
            valid_str = "、".join(sorted(self.RETURN_REASONS))
            return f"退货原因必须为{valid_str}之一"
        try:
            qty = int(values.get("退货数量", 0))
            if qty <= 0:
                return "退货数量必须大于0"
        except (ValueError, TypeError):
            return "退货数量必须为有效整数"
        return None

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str) -> None:
        """处理退货后标记原运单异常。"""
        if action == "处理退货" and entry.get("status") == "已确认":
            waybill_id = str(entry.get("原运单号", ""))
            with store.edit("waybill"):
                waybill_rows = store.rows("waybill")
                for wb in waybill_rows:
                    if str(wb.get("id", "")) == waybill_id:
                        wb["abnormal"] = True
                        break