"""运力评分领域服务：综合准时率、完好率、服务评价计算承运商得分，被匹配和考核模块调用。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class RatingService(BaseModuleService):
    MODULE = "rating"
    ENTITY = "评分记录"
    OPERATION_TERM = "更新评分"
    ACTION_HOLD = None
    LIST_FIELDS = ["承运商", "准时率", "完好率", "服务评分", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["承运商", "准时率", "完好率"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"更新评分": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        for field in ["准时率", "完好率"]:
            try:
                val = float(values.get(field, 0))
                if val < 0 or val > 100:
                    return f"{field}必须在0-100之间"
            except (ValueError, TypeError):
                return f"{field}必须为有效数字"
        return None

    def get_composite_score(self, carrier_name: str) -> float:
        """综合评分 = 准时率×0.35 + 完好率×0.35 + 服务评分×0.30。"""
        rows = store.rows(self.MODULE)
        for row in rows:
            if row.get("承运商") == carrier_name:
                timely = self._safe_float(row.get("准时率", 80))
                intact = self._safe_float(row.get("完好率", 90))
                service = self._safe_float(row.get("服务评分", 75))
                return round(timely * 0.35 + intact * 0.35 + service * 0.30, 1)
        return 80.0

    def _safe_float(self, value: Any) -> float:
        try:
            return float(value)
        except (ValueError, TypeError):
            return 80.0