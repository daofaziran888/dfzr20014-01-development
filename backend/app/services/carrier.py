"""承运商库领域服务：管理承运商资料与准入审核，信用评级影响后续匹配评分。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class CarrierService(BaseModuleService):
    MODULE = "carrier"
    ENTITY = "承运商"
    OPERATION_TERM = "准入审核"
    ACTION_HOLD = None
    LIST_FIELDS = ["公司名称", "运力规模", "信用评级", "合作状态", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["公司名称", "运力规模", "信用评级"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"准入审核": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    VALID_RATINGS = {"A", "B", "C", "D"}

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        rating = str(values.get("信用评级", "")).strip().upper()
        if rating and rating not in self.VALID_RATINGS:
            return f"信用评级必须为{'、'.join(sorted(self.VALID_RATINGS))}之一"
        return None

    def get_rating_score(self, carrier_name: str) -> float:
        """返回承运商的信用评级分数：A=95, B=80, C=65, D=50。"""
        rows = store.rows(self.MODULE)
        for row in rows:
            if row.get("公司名称") == carrier_name:
                rating = str(row.get("信用评级", "D")).strip().upper()
                return {"A": 95.0, "B": 80.0, "C": 65.0, "D": 50.0}.get(rating, 50.0)
        return 50.0

    def get_capacity(self, carrier_name: str) -> int:
        """返回承运商运力规模（吨），默认 0。"""
        rows = store.rows(self.MODULE)
        for row in rows:
            if row.get("公司名称") == carrier_name:
                try:
                    return int(row.get("运力规模", 0))
                except (ValueError, TypeError):
                    return 0
        return 0