"""运输需求领域服务：货主发布运输需求，后续可衔接竞价与调度。"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ShipmentService(BaseModuleService):
    MODULE = "shipment"
    ENTITY = "运单"
    OPERATION_TERM = "发布需求"
    ACTION_HOLD = None
    LIST_FIELDS = ["货物品名", "起运地", "目的地", "要求到达日期", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["货物品名", "起运地", "目的地", "要求到达日期"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"发布需求": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        arrival = values.get("要求到达日期")
        if arrival:
            try:
                d = datetime.strptime(str(arrival), "%Y-%m-%d").date() if isinstance(arrival, str) else arrival
                if isinstance(d, date) and d <= date.today():
                    return "要求到达日期必须晚于今天"
            except (ValueError, TypeError):
                return "要求到达日期格式错误，应为YYYY-MM-DD"
        return None