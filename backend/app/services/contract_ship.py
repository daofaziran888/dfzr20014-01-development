"""承运合同领域服务：货主与承运商签订框架合同，合同单价作为结算依据。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class ContractShipService(BaseModuleService):
    MODULE = "contract_ship"
    ENTITY = "框架合同"
    OPERATION_TERM = "签订合同"
    ACTION_HOLD = None
    LIST_FIELDS = ["承运商", "合同期限", "运费单价", "结算方式", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["承运商", "合同期限", "运费单价"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"签订合同": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    SETTLEMENT_MODES = {"月结", "季结", "次结", "预付"}

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        mode = str(values.get("结算方式", "")).strip()
        if mode and mode not in self.SETTLEMENT_MODES:
            return f"结算方式必须为{'、'.join(sorted(self.SETTLEMENT_MODES))}之一"
        try:
            price = float(str(values.get("运费单价", "0")).replace("元/吨", "").replace("元", "").strip())
            if price <= 0:
                return "运费单价必须大于0"
        except (ValueError, TypeError):
            return "运费单价必须为有效数字"
        return None

    def get_unit_price(self, carrier_name: str) -> float:
        """返回指定承运商的合同运费单价（元/吨）。"""
        rows = store.rows(self.MODULE)
        for row in rows:
            if row.get("承运商") == carrier_name and row.get("status") == "已确认":
                try:
                    return float(str(row.get("运费单价", "0")).replace("元/吨", "").replace("元", "").strip())
                except (ValueError, TypeError):
                    return 0.0
        return 0.0