"""履约考核领域服务：综合运力评分、异常事件、签收时效对承运商进行周期性考核。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.services.rating import RatingService
from app.services.incident import IncidentService
from app.store import store


class PerformanceService(BaseModuleService):
    MODULE = "performance"
    ENTITY = "考核报告"
    OPERATION_TERM = "审定考核"
    ACTION_HOLD = None
    LIST_FIELDS = ["考核周期", "承运商", "综合得分", "奖惩建议", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["考核周期", "承运商", "综合得分"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"审定考核": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def evaluate_carrier(self, carrier_name: str, period: str) -> dict[str, Any] | None:
        """基于运力评分和异常事件计算承运商综合性考核得分并生成报告。"""
        rating_svc = RatingService()
        incident_svc = IncidentService()

        rating_score = rating_svc.get_composite_score(carrier_name)
        # Check incident count for all waybills
        waybill_rows = store.rows("waybill")
        total_incidents = 0
        for wb in waybill_rows:
            total_incidents += incident_svc.count_incidents(wb.get("id", 0))

        # Composite = rating 70% - incident penalty (max 30% deduction)
        incident_penalty = min(total_incidents * 3, 30)
        composite = round(rating_score * 0.70 + (100 - incident_penalty) * 0.30, 1)

        reward = ""
        if composite >= 90:
            reward = "建议续签并上调合同单价5%"
        elif composite >= 75:
            reward = "维持现有合作"
        elif composite >= 60:
            reward = "约谈整改，暂缓新单分配"
        else:
            reward = "建议终止合作"

        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            entry_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            entry = {
                "id": entry_id,
                "考核周期": period,
                "承运商": carrier_name,
                "综合得分": composite,
                "奖惩建议": reward,
                "登记编号": f"PERF-{entry_id:04d}",
                "负责人": "系统",
                "生效版本": "v1",
                "备注说明": f"评分配置:评分配置{rating_score} 异常:{total_incidents}条",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
            }
            rows.append(entry)
            return entry