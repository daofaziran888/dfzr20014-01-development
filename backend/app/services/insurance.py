"""货值保险领域服务：货主为运单投保，保费 = 货值金额 × 保费费率。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class InsuranceService(BaseModuleService):
    MODULE = "insurance"
    ENTITY = "投保记录"
    OPERATION_TERM = "确认投保"
    ACTION_HOLD = None
    LIST_FIELDS = ["运单号", "货值金额", "保费费率", "保单号", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["运单号", "货值金额", "保费费率"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认投保": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        try:
            amount = float(values.get("货值金额", 0))
            if amount <= 0:
                return "货值金额必须大于0"
        except (ValueError, TypeError):
            return "货值金额必须为有效数字"
        try:
            rate = float(values.get("保费费率", 0))
            if rate <= 0 or rate > 10:
                return "保费费率必须在0-10之间"
        except (ValueError, TypeError):
            return "保费费率必须为有效数字"
        return None

    def compute_premium(self, declared_value: float, rate: float) -> float:
        """计算保费 = 货值 × 费率(‰) ÷ 1000。"""
        return round(declared_value * rate / 1000.0, 2)

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        declared = float(values.get("货值金额", 0))
        rate = float(values.get("保费费率", 0))
        premium = self.compute_premium(declared, rate)
        entry["保单号"] = f"INS-{entry['id']:08d}"
        existing_note = entry.get("备注说明") or ""
        entry["备注说明"] = existing_note + f" 保费:{premium}元" if existing_note else f"保费:{premium}元"
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []