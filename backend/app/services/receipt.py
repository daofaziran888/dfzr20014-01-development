"""签收回执领域服务：收货人确认签收，签收后自动更新运单签收状态。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ReceiptService(BaseModuleService):
    MODULE = "receipt"
    ENTITY = "签收单"
    OPERATION_TERM = "确认签收"
    ACTION_HOLD = None
    LIST_FIELDS = ["运单号", "收货人", "签收时间", "异常备注", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["运单号", "收货人", "签收时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认签收": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str) -> None:
        """确认签收后更新运单签收状态。"""
        if action == "确认签收" and entry.get("status") == "已确认":
            waybill_id = str(entry.get("运单号", ""))
            with store.edit("waybill"):
                waybill_rows = store.rows("waybill")
                for wb in waybill_rows:
                    if str(wb.get("id", "")) == waybill_id:
                        wb["签收状态"] = "已签收"
                        if entry.get("异常备注"):
                            wb["异常备注"] = entry.get("异常备注", "")
                            wb["abnormal"] = True
                        break