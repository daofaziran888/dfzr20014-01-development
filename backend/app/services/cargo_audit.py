"""货物核查领域服务：发车前核验货物品名、数量和包装，核查通过后才能发车。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class CargoAuditService(BaseModuleService):
    MODULE = "cargo_audit"
    ENTITY = "核查记录"
    OPERATION_TERM = "通过核查"
    ACTION_HOLD = None
    LIST_FIELDS = ["运单号", "品名对照", "数量核对", "包装状况", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["运单号", "品名对照", "数量核对"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"通过核查": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    PACKAGE_STATUSES = {"完好", "破损", "异常"}

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        pkg = str(values.get("包装状况", "")).strip()
        if pkg and pkg not in self.PACKAGE_STATUSES:
            valid_str = "、".join(sorted(self.PACKAGE_STATUSES))
            return f"包装状况必须为{valid_str}之一"
        try:
            qty = int(values.get("数量核对", 0))
            if qty <= 0:
                return "数量核对必须大于0"
        except (ValueError, TypeError):
            return "数量核对必须为有效整数"
        return None