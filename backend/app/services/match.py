"""智能匹配领域服务：综合承运商信用评级 × 报价 × 时效，自动生成匹配结果与综合评分。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.services.carrier import CarrierService
from app.services.bid import BidService
from app.services.rating import RatingService
from app.store import store


class MatchService(BaseModuleService):
    MODULE = "match"
    ENTITY = "匹配结果"
    OPERATION_TERM = "确认匹配"
    ACTION_HOLD = None
    LIST_FIELDS = ["推荐承运商", "综合评分", "报价排名", "匹配时间", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["推荐承运商", "综合评分", "报价排名"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认匹配": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def run_matching(self, shipment_id: int) -> dict[str, Any] | None:
        """对指定运单执行智能匹配，综合信用评级(40%)+报价(35%)+时效(25%)计算评分。"""
        bid_svc = BidService()
        carrier_svc = CarrierService()
        rating_svc = RatingService()

        bids = bid_svc.get_bids_for_shipment(shipment_id)
        if not bids:
            return None

        scored = []
        for bid in bids:
            carrier_name = bid.get("承运商", "")
            rating_score = rating_svc.get_composite_score(carrier_name)
            carrier_credit = carrier_svc.get_rating_score(carrier_name)

            bid_amount = float(bid.get("报价金额", 999999))
            lead_time = int(bid.get("承诺时效", 999))

            price_min = min(float(b.get("报价金额", 999999)) for b in bids)
            time_min = min(int(b.get("承诺时效", 999)) for b in bids)
            time_max = max(int(b.get("承诺时效", 1)) for b in bids)

            price_score = (price_min / max(bid_amount, 1)) * 100 if bid_amount > 0 else 0
            time_range = max(time_max - time_min, 1)
            time_score = ((time_max - lead_time) / time_range) * 100

            composite = (rating_score * 0.40) + (price_score * 0.35) + (time_score * 0.25)
            scored.append((carrier_name, round(composite, 1), bid_amount, lead_time, bid))

        scored.sort(key=lambda x: x[1], reverse=True)

        with store.edit(self.MODULE):
            rows = store.rows(self.MODULE)
            entry_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
            best = scored[0]
            entry = {
                "id": entry_id,
                "推荐承运商": best[0],
                "综合评分": best[1],
                "报价排名": f"1/{len(scored)}",
                "匹配时间": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "登记编号": f"MATCH-{entry_id:04d}",
                "负责人": "系统",
                "生效版本": "v1",
                "备注说明": f"自动匹配运单{shipment_id}，候选{len(scored)}家承运商",
                "status": "草稿",
                "pending": True,
                "abnormal": False,
            }
            rows.append(entry)
            return entry