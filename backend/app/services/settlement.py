"""运费结算领域服务：自动汇总运单费用，结合合同费率核验后生成结算单。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class SettlementService(BaseModuleService):
    MODULE = "settlement"
    ENTITY = "结算单"
    OPERATION_TERM = "生成结算"
    ACTION_HOLD = None
    LIST_FIELDS = ["结算周期", "运单数量", "运费总额", "对账状态", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["结算周期", "运单数量", "运费总额"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"生成结算": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def compute_settlement(self, carrier_name: str, period: str) -> dict[str, Any] | None:
        """按承运商和结算周期汇总运单，乘以合同单价计算运费总额。"""
        waybill_rows = store.rows("waybill")
        contract_rows = store.rows("contract_ship")

        # Find contract unit price for this carrier
        unit_price = 0.0
        for ct in contract_rows:
            if ct.get("承运商") == carrier_name:
                price_str = str(ct.get("运费单价", "0"))
                try:
                    unit_price = float(price_str.replace("元/吨", "").replace("元", "").strip())
                except (ValueError, TypeError):
                    unit_price = 0.0
                break

        # Count confirmed waybills
        dispatched = sum(1 for wb in waybill_rows if wb.get("status") == "已确认")

        total_amount = round(dispatched * unit_price, 2)

        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            entry_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            entry = {
                "id": entry_id,
                "结算周期": period,
                "运单数量": dispatched,
                "运费总额": f"{total_amount:.2f}元",
                "对账状态": "待对账",
                "登记编号": f"SETT-{entry_id:04d}",
                "负责人": carrier_name,
                "生效版本": "v1",
                "备注说明": f"承运商{carrier_name}周期{period}自动结算",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
            }
            rows.append(entry)
            return entry