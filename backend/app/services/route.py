"""线路规划领域服务：管理固定运输线路，线路数据用于计算运单里程和预估时效。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class RouteService(BaseModuleService):
    MODULE = "route"
    ENTITY = "固定线路"
    OPERATION_TERM = "维护线路"
    ACTION_HOLD = None
    LIST_FIELDS = ["起点城市", "终点城市", "标准里程", "常规时效", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["起点城市", "终点城市", "标准里程"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"维护线路": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def get_route_info(self, origin: str, destination: str) -> dict[str, Any] | None:
        """根据起止点查找已确认的线路信息，返回标准里程和常规时效。"""
        rows = store.rows(self.MODULE)
        for row in rows:
            if row.get("起点城市") == origin and row.get("终点城市") == destination and row.get("status") == "已确认":
                return row
        return None

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        try:
            mileage = float(values.get("标准里程", 0))
            if mileage <= 0:
                return "标准里程必须大于0"
        except (ValueError, TypeError):
            return "标准里程必须为有效数字"
        return None