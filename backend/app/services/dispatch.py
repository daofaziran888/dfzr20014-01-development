"""调度指令领域服务：货源匹配后下发调度，action完成后自动生成电子运单。"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class DispatchService(BaseModuleService):
    MODULE = "dispatch"
    ENTITY = "调度单"
    OPERATION_TERM = "下发调度"
    ACTION_HOLD = None
    LIST_FIELDS = ["承运商", "分配运单", "车辆编号", "发车时间", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["承运商", "分配运单", "车辆编号", "发车时间"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"下发调度": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _cross_module_side_effect(self, entry: dict[str, Any], action: str) -> None:
        if action == "下发调度" and entry.get("status") == "已确认":
            self._generate_waybill_and_tracking(entry)

    def _generate_waybill_and_tracking(self, dispatch_entry: dict[str, Any]) -> None:
        departure = dispatch_entry.get("发车时间", datetime.now().strftime("%Y-%m-%d %H:%M"))
        try:
            dep_dt = datetime.strptime(str(departure), "%Y-%m-%d %H:%M")
        except ValueError:
            dep_dt = datetime.now()
        eta = dep_dt + timedelta(hours=48)

        with store.edit("waybill"):
            wb_rows = store.rows("waybill")
            wb_id = max((int(r.get("id", 0)) for r in wb_rows), default=0) + 1
            waybill = {
                "id": wb_id,
                "调度单号": str(dispatch_entry.get("id", "")),
                "实际装车时间": departure,
                "预计到达": eta.strftime("%Y-%m-%d %H:%M"),
                "签收状态": "未签收",
                "登记编号": f"WAYB-{wb_id:04d}",
                "负责人": dispatch_entry.get("负责人", ""),
                "生效版本": "v1",
                "备注说明": f"调度单{dispatch_entry.get('id')}自动生成",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
            }
            wb_rows.append(waybill)