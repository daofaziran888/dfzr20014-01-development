"""催单提醒领域服务：货主对超时未完成的运单发出催办，关联被催运单并累计催办次数。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class UrgeService(BaseModuleService):
    MODULE = "urge"
    ENTITY = "催办记录"
    OPERATION_TERM = "发出催办"
    ACTION_HOLD = None
    LIST_FIELDS = ["被催运单", "催办原因", "催办次数", "处置结果", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["被催运单", "催办原因"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"发出催办": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    URGE_REASONS = {"超时未发车", "在途延迟", "未及时签收", "对账未回", "其他"}

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        reason = str(values.get("催办原因", "")).strip()
        if reason and reason not in self.URGE_REASONS:
            valid_str = "、".join(sorted(self.URGE_REASONS))
            return f"催办原因必须为{valid_str}之一"
        return None

    def _on_created(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        """自动累计催办次数：读取该运单已有催办记录数。"""
        rows = store.rows(self.MODULE)
        waybill = str(values.get("被催运单", ""))
        count = sum(1 for r in rows if str(r.get("被催运单")) == waybill and r.get("status") != "已撤回")
        entry["催办次数"] = str(count + 1)