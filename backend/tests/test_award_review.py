"""中标评审（Award Review）领域测试。

完整复现任务场景：同一运输需求下三份报价
  甲物流 800 元（复核期间被撤回）、甲物流 840 元（新报价）、乙物流 830 元（持续有效），
走一轮评审，验证报价/时效/评分按报价编号可复核、历史可查、
确认派车超时重试幂等、同一需求唯一有效决定（含并发）、调度按回执核对并回传车辆运单。
"""
from __future__ import annotations

import json
import os
from contextlib import closing
from pathlib import Path
import tempfile
import threading
import unittest

from app.seed import SEED_ROWS


class AwardReviewTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        workbench_db = self.dir / "workbench.sqlite3"
        award_db = self.dir / "award.sqlite3"
        os.environ["WORKBENCH_DB"] = str(workbench_db)
        os.environ["AWARD_REVIEW_DB"] = str(award_db)

        from app.store import store, _txn_ctx
        _txn_ctx.set(None)
        store.path = workbench_db
        store.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(store.connect()) as db, db:
            db.execute("DROP TABLE IF EXISTS modules")
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules "
                "(name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [(name, json.dumps(rows, ensure_ascii=False)) for name, rows in SEED_ROWS.items()],
            )

        from app.services.award_review import award_store, AwardReviewService
        award_store.reconfigure(award_db)
        self.award_store = award_store
        self.svc = AwardReviewService()

    def tearDown(self):
        from app.store import _txn_ctx
        _txn_ctx.set(None)
        self.tmp.cleanup()

    # ── 场景搭建 ──────────────────────────────────────────────

    def build_three_quote_scenario(self):
        """返回 (shipment, q_jia_old_800, q_jia_new_840, q_yi_830)。"""
        from app.services.shipment import ShipmentService
        from app.services.carrier import CarrierService
        from app.services.rating import RatingService
        from app.services.bid import BidService

        shipment, missing = ShipmentService().create_entry({
            "货物品名": "评审测试钢材", "起运地": "上海", "目的地": "武汉",
            "要求到达日期": "2027-06-15",
        })
        self.assertEqual(missing, [])
        ShipmentService().run_action(shipment["id"], "发布需求")

        CarrierService().create_entry({"公司名称": "甲物流", "运力规模": "500", "信用评级": "A"})
        CarrierService().create_entry({"公司名称": "乙物流", "运力规模": "300", "信用评级": "B"})
        RatingService().create_entry({
            "承运商": "甲物流", "准时率": "95.0", "完好率": "98.0", "服务评分": "90.0",
        })
        RatingService().create_entry({
            "承运商": "乙物流", "准时率": "88.0", "完好率": "92.0", "服务评分": "85.0",
        })

        bid_svc = BidService()
        q_old, missing = bid_svc.create_entry({
            "承运商": "甲物流", "投标运单": str(shipment["id"]),
            "报价金额": 800.0, "承诺时效": "5", "登记编号": "BID-JIA-800",
        })
        self.assertEqual(missing, [])
        bid_svc.run_action(q_old["id"], "提交报价")
        # 采购员复核 800 元报价时，甲撤回该报价
        bid_svc.run_action(q_old["id"], "撤回记录")
        q_old = bid_svc.get_entry(q_old["id"])
        self.assertEqual(q_old["status"], "已撤回")

        q_new, missing = bid_svc.create_entry({
            "承运商": "甲物流", "投标运单": str(shipment["id"]),
            "报价金额": 840.0, "承诺时效": "4", "登记编号": "BID-JIA-840",
        })
        self.assertEqual(missing, [])
        bid_svc.run_action(q_new["id"], "提交报价")
        q_new = bid_svc.get_entry(q_new["id"])
        self.assertEqual(q_new["status"], "已确认")

        q_yi, missing = bid_svc.create_entry({
            "承运商": "乙物流", "投标运单": str(shipment["id"]),
            "报价金额": 830.0, "承诺时效": "4", "登记编号": "BID-YI-830",
        })
        self.assertEqual(missing, [])
        bid_svc.run_action(q_yi["id"], "提交报价")
        q_yi = bid_svc.get_entry(q_yi["id"])
        self.assertEqual(q_yi["status"], "已确认")

        return shipment, q_old, q_new, q_yi

    def create_one_review(self, shipment, q_old, q_new, q_yi, buyer="采购员周明"):
        return self.svc.create_review(
            shipment_id=shipment["id"],
            quote_nos=[q_old["登记编号"], q_new["登记编号"], q_yi["登记编号"]],
            buyer=buyer,
            note="三份报价跨派车受理窗口的一轮评审",
        )

    def decision_count(self, shipment_id):
        with closing(self.award_store.connect()) as db:
            return db.execute(
                "SELECT COUNT(*) FROM award_decisions WHERE shipment_id=?",
                (str(shipment_id),),
            ).fetchone()[0]


class TestReviewAndTraceability(AwardReviewTestBase):
    def test_one_review_contains_three_quotes_with_scores_and_quote_numbers(self):
        shipment, q_old, q_new, q_yi = self.build_three_quote_scenario()
        review = self.create_one_review(shipment, q_old, q_new, q_yi)

        self.assertEqual(review["review_no"], "AWARD-0001")
        self.assertEqual(review["候选数量"], 3)
        by_no = {c["quote_no"]: c for c in review["candidates"]}
        self.assertEqual(set(by_no), {q_old["登记编号"], q_new["登记编号"], q_yi["登记编号"]})

        old = by_no[q_old["登记编号"]]
        new = by_no[q_new["登记编号"]]
        yi = by_no[q_yi["登记编号"]]

        # 报价、承诺时效原样绑定
        self.assertEqual(old["报价金额"], 800.0)
        self.assertEqual(old["承诺时效"], 5)
        self.assertEqual(old["承运商"], "甲物流")
        self.assertEqual(new["报价金额"], 840.0)
        self.assertEqual(new["承诺时效"], 4)
        self.assertEqual(yi["报价金额"], 830.0)
        self.assertEqual(yi["承诺时效"], 4)

        # 撤回的 800 留痕但不可派车；840/830 可派车
        self.assertFalse(old["可派车"])
        self.assertEqual(old["报价状态"], "已撤回")
        self.assertTrue(new["可派车"])
        self.assertTrue(yi["可派车"])

        # 评分排序：甲840（服务高+时效满分）> 乙830 > 甲800（时效最差）
        self.assertEqual([c["报价编号"] for c in review["candidates"]],
                         [q_new["登记编号"], q_yi["登记编号"], q_old["登记编号"]])
        self.assertEqual(new["排名"], 1)
        self.assertEqual(yi["排名"], 2)
        self.assertEqual(old["排名"], 3)
        self.assertGreater(new["评分"], yi["评分"])
        self.assertGreater(yi["评分"], old["评分"])
        self.assertEqual(review["推荐报价编号"], q_new["登记编号"])

        # 评分可按报价编号独立复算（与评分明细中的复算值一致）
        for cand in review["candidates"]:
            detail = cand["评分明细"]
            self.assertAlmostEqual(cand["评分"], round(detail["复算"], 1), places=1)
            self.assertIn("评分公式", detail)

    def test_score_recomputable_from_quote_number(self):
        shipment, q_old, q_new, q_yi = self.build_three_quote_scenario()
        review = self.create_one_review(shipment, q_old, q_new, q_yi)

        # 按报价编号复核 840 那条
        checked = self.svc.verify_line(review["review_no"], q_new["登记编号"])
        line = checked["quote"]
        self.assertTrue(checked["verifiable"])
        self.assertEqual(line["quote_no"], q_new["登记编号"])
        self.assertEqual(line["amount"], 840.0)
        self.assertEqual(line["lead_time"], 4)
        self.assertEqual(line["score"], review["candidates"][0]["score"])

        # 用报价记录 + 评分模块的同一公式独立复算
        from app.services.rating import RatingService
        rs = RatingService()
        price_min = 800.0
        expected_new = round(
            rs.get_composite_score("甲物流") * 0.40
            + (price_min / 840.0 * 100) * 0.35
            + ((5 - 4) / max(5 - 4, 1) * 100) * 0.25,
            1,
        )
        self.assertEqual(line["score"], expected_new)

        # 按报价记录 id 也能复核
        checked_by_id = self.svc.verify_line(review["review_no"], q_old["id"])
        self.assertEqual(checked_by_id["quote"]["quote_no"], q_old["登记编号"])

        # 不存在的报价编号 → 404 领域错误
        from app.services.award_review import AwardNotFound
        with self.assertRaises(AwardNotFound):
            self.svc.verify_line(review["review_no"], "BID-9999")

    def test_history_reviews_are_listable_and_durable(self):
        shipment, q_old, q_new, q_yi = self.build_three_quote_scenario()
        review = self.create_one_review(shipment, q_old, q_new, q_yi)

        history = self.svc.list_reviews()
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["评审编号"], review["review_no"])
        self.assertEqual(self.svc.list_reviews(shipment["id"])[0]["review_no"],
                         review["review_no"])
        self.assertEqual(self.svc.list_reviews("999999"), [])

        fetched = self.svc.get_review(review["review_no"])
        self.assertEqual(len(fetched["candidates"]), 3)

        # 模拟进程重启：用同一文件重新打开存储，历史评审仍在
        from app.services.award_review import AwardReviewStore, AwardReviewService
        AwardReviewStore(self.dir / "award.sqlite3")
        self.award_store.reconfigure(self.dir / "award.sqlite3")
        again = AwardReviewService().list_reviews()
        self.assertEqual(len(again), 1)
        self.assertEqual(AwardReviewService().get_review(review["review_no"])["review_no"],
                         "AWARD-0001")

    def test_candidate_sheet_shows_live_dispatchability(self):
        shipment, q_old, q_new, q_yi = self.build_three_quote_scenario()
        review = self.create_one_review(shipment, q_old, q_new, q_yi)
        sheet = self.svc.candidate_sheet(review["review_no"])

        self.assertEqual(sheet["可派车报价编号"], [q_new["登记编号"], q_yi["登记编号"]])
        self.assertEqual(sheet["不可派车报价编号"], [q_old["登记编号"]])
        flags = {c["quote_no"]: c["当前可派车"] for c in sheet["candidates"]}
        self.assertFalse(flags[q_old["登记编号"]])
        self.assertTrue(flags[q_new["登记编号"]])
        self.assertTrue(flags[q_yi["登记编号"]])

    def test_auto_collect_only_confirmed_quotes(self):
        shipment, q_old, q_new, q_yi = self.build_three_quote_scenario()
        # 不显式指定报价：自动收录该需求下已确认报价 = 840 与 830
        review = self.svc.create_review(shipment_id=shipment["id"], buyer="采购员")
        nos = {c["quote_no"] for c in review["candidates"]}
        self.assertEqual(nos, {q_new["登记编号"], q_yi["登记编号"]})
        self.assertEqual(review["候选数量"], 2)


class TestDispatchDecisionAndRetry(AwardReviewTestBase):
    def test_withdrawn_quote_cannot_be_confirmed(self):
        from app.services.award_review import AwardConflict
        shipment, q_old, q_new, q_yi = self.build_three_quote_scenario()
        review = self.create_one_review(shipment, q_old, q_new, q_yi)

        with self.assertRaises(AwardConflict) as ctx:
            self.svc.confirm_dispatch(review["review_no"], q_old["登记编号"], operator="采购员周明")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.details["code"], "QUOTE_NOT_DISPATCHABLE")
        self.assertIn(q_new["登记编号"], ctx.exception.details["dispatchable_quote_nos"])

        self.assertIsNone(self.svc.get_decision(review["review_no"]))
        self.assertEqual(self.decision_count(shipment["id"]), 0)

    def test_timeout_retry_by_review_no_returns_same_old_order(self):
        shipment, q_old, q_new, q_yi = self.build_three_quote_scenario()
        review = self.create_one_review(shipment, q_old, q_new, q_yi)
        review_no = review["review_no"]

        # 第一次提交（客户端超时、响应丢失，但服务端已成立）
        first, replayed = self.svc.confirm_dispatch(
            review_no, q_new["登记编号"], operator="采购员周明"
        )
        self.assertFalse(replayed)
        self.assertTrue(first["已成立"])
        self.assertEqual(first["报价编号"], q_new["登记编号"])
        self.assertEqual(first["报价金额"], 840.0)
        self.assertEqual(first["承运商"], "甲物流")
        first_id = first["id"]

        # 超时后按原评审编号重试
        second, replayed_again = self.svc.confirm_dispatch(
            review_no, q_new["登记编号"], operator="采购员周明"
        )
        self.assertTrue(replayed_again)
        self.assertEqual(second["id"], first_id)
        self.assertEqual(second["报价编号"], q_new["登记编号"])

        # 可查询上一笔是否已经成立，旧单记录的是首次选定的 840 报价
        status = self.svc.get_decision(review_no)
        self.assertIsNotNone(status)
        self.assertTrue(status["established"])
        self.assertEqual(status["id"], first_id)
        self.assertEqual(status["quote_no"], q_new["登记编号"])
        self.assertEqual(status["amount"], 840.0)
        self.assertEqual(self.decision_count(shipment["id"]), 1)

        # 重试时改选另一份报价必须被拒绝，旧单不被改写
        from app.services.award_review import AwardConflict
        with self.assertRaises(AwardConflict) as ctx:
            self.svc.confirm_dispatch(review_no, q_yi["登记编号"])
        self.assertEqual(ctx.exception.status_code, 409)
        unchanged = self.svc.get_decision(review_no)
        self.assertEqual(unchanged["quote_no"], q_new["登记编号"])
        self.assertEqual(unchanged["amount"], 840.0)

    def test_one_effective_decision_per_shipment_across_reviews(self):
        from app.services.award_review import AwardConflict
        shipment, q_old, q_new, q_yi = self.build_three_quote_scenario()
        review1 = self.create_one_review(shipment, q_old, q_new, q_yi)
        d1, _ = self.svc.confirm_dispatch(review1["review_no"], q_new["登记编号"])

        # 同一需求的第二轮历史评审仍可出具，但不能再产生有效派车决定
        review2 = self.svc.create_review(
            shipment_id=shipment["id"],
            quote_nos=[q_new["登记编号"], q_yi["登记编号"]],
            buyer="另一个采购员",
        )
        self.assertEqual(review2["review_no"], "AWARD-0002")
        with self.assertRaises(AwardConflict) as ctx:
            self.svc.confirm_dispatch(review2["review_no"], q_yi["登记编号"],
                                       operator="采购员乙")
        self.assertEqual(ctx.exception.details["code"], "SHIPMENT_ALREADY_DISPATCHED")
        self.assertEqual(ctx.exception.details["existing_decision"]["id"], d1["id"])

        # 按运输需求只能查到唯一决定
        current = self.svc.get_decision_for_shipment(shipment["id"])
        self.assertEqual(current["id"], d1["id"])
        self.assertEqual(self.decision_count(shipment["id"]), 1)

    def test_concurrent_buyers_same_review_single_decision(self):
        shipment, q_old, q_new, q_yi = self.build_three_quote_scenario()
        review = self.create_one_review(shipment, q_old, q_new, q_yi)
        results: list[tuple[dict, bool] | Exception] = []
        barrier = threading.Barrier(2)

        def confirm(operator):
            try:
                barrier.wait(timeout=5)
                results.append(self.svc.confirm_dispatch(
                    review["review_no"], q_new["登记编号"], operator=operator))
            except Exception as exc:  # noqa: BLE001 - 收集并发结果
                results.append(exc)

        threads = [threading.Thread(target=confirm, args=(f"采购员{i}",)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(len(results), 2)
        decisions = [r for r in results if isinstance(r, tuple)]
        self.assertEqual(len(decisions), 2)
        ids = {d["id"] for d, _ in decisions}
        self.assertEqual(len(ids), 1, "两个采购员并发确认必须指向同一笔派车决定")
        replayed_flags = sorted(replayed for _, replayed in decisions)
        self.assertEqual(replayed_flags, [False, True], "一笔首次成立、一笔幂等重试")
        self.assertEqual(self.decision_count(shipment["id"]), 1)

    def test_concurrent_confirm_across_reviews_only_one_occupies(self):
        from app.services.award_review import AwardConflict
        shipment, q_old, q_new, q_yi = self.build_three_quote_scenario()
        review1 = self.create_one_review(shipment, q_old, q_new, q_yi, buyer="采购员甲")
        review2 = self.svc.create_review(
            shipment_id=shipment["id"],
            quote_nos=[q_new["登记编号"], q_yi["登记编号"]],
            buyer="采购员乙",
        )
        outcomes: list[object] = []
        barrier = threading.Barrier(2)

        def worker(review_no, quote_no, operator):
            try:
                barrier.wait(timeout=5)
                outcomes.append(("ok", self.svc.confirm_dispatch(review_no, quote_no, operator)))
            except AwardConflict as exc:
                outcomes.append(("conflict", exc))
            except Exception as exc:  # noqa: BLE001
                outcomes.append(("error", exc))

        t1 = threading.Thread(target=worker,
                              args=(review1["review_no"], q_new["登记编号"], "采购员甲"))
        t2 = threading.Thread(target=worker,
                              args=(review2["review_no"], q_yi["登记编号"], "采购员乙"))
        t1.start(); t2.start(); t1.join(timeout=10); t2.join(timeout=10)

        kinds = [o[0] for o in outcomes]
        self.assertEqual(sorted(kinds), ["conflict", "ok"])
        ok_decision = next(o[1][0] for o in outcomes if o[0] == "ok")
        conflict = next(o[1] for o in outcomes if o[0] == "conflict")
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.details["code"], "SHIPMENT_ALREADY_DISPATCHED")
        self.assertEqual(self.decision_count(shipment["id"]), 1)
        self.assertEqual(self.svc.get_decision_for_shipment(shipment["id"])["id"],
                         ok_decision["id"])


class TestDispatcherAcceptance(AwardReviewTestBase):
    def test_acceptance_verifies_receipt_and_returns_vehicle_waybill(self):
        from app.store import store
        shipment, q_old, q_new, q_yi = self.build_three_quote_scenario()
        review = self.create_one_review(shipment, q_old, q_new, q_yi)
        d, _ = self.svc.confirm_dispatch(review["review_no"], q_new["登记编号"],
                                         operator="采购员周明")

        # 承运商与回执不符 → 核对失败
        from app.services.award_review import AwardConflict
        with self.assertRaises(AwardConflict) as ctx:
            self.svc.accept_dispatch(
                review["review_no"], q_new["登记编号"], carrier="乙物流",
                vehicle_no="沪A84066", operator="调度王")
        self.assertEqual(ctx.exception.details["code"], "RECEIPT_VERIFY_FAILED")

        # 报价与派车决定不符（用乙的报价冒接甲的决定）→ 核对失败
        with self.assertRaises(AwardConflict):
            self.svc.accept_dispatch(
                review["review_no"], q_yi["登记编号"], carrier="乙物流",
                vehicle_no="沪B83011", operator="调度王")

        # 正确核对：回执承运商=甲物流、本次报价=840 编号
        result = self.svc.accept_dispatch(
            review["review_no"], q_new["登记编号"], carrier="甲物流",
            vehicle_no="沪A84066", operator="调度王")
        self.assertFalse(result["replayed"])
        self.assertTrue(result["receipt_verified"])
        self.assertEqual(result["车辆编号"], "沪A84066")
        self.assertGreaterEqual(len(result["关联运单"]), 1)
        waybill = result["关联运单"][0]
        self.assertTrue(str(waybill["运单编号"]).startswith("WAYB-"))

        # 调度模块确实生成了已确认调度单，运单关联该调度单
        dispatch_rows = [r for r in store.rows("dispatch") if r.get("车辆编号") == "沪A84066"]
        self.assertEqual(len(dispatch_rows), 1)
        self.assertEqual(dispatch_rows[0]["status"], "已确认")
        self.assertEqual(dispatch_rows[0]["承运商"], "甲物流")
        wb_rows = [r for r in store.rows("waybill")
                   if str(r.get("调度单号")) == str(dispatch_rows[0]["id"])]
        self.assertEqual(len(wb_rows), 1)

        # 重复接单幂等：返回同一车辆与运单，不重复生成
        again = self.svc.accept_dispatch(
            review["review_no"], q_new["登记编号"], carrier="甲物流",
            vehicle_no="沪A84066", operator="调度王")
        self.assertTrue(again["replayed"])
        self.assertEqual([w["运单编号"] for w in again["关联运单"]],
                         [w["运单编号"] for w in result["关联运单"]])
        self.assertEqual(
            len([r for r in store.rows("waybill")
                 if str(r.get("调度单号")) == str(dispatch_rows[0]["id"])]), 1)

        # 同一评审改报另一辆车 → 冲突
        with self.assertRaises(AwardConflict):
            self.svc.accept_dispatch(
                review["review_no"], q_new["登记编号"], carrier="甲物流",
                vehicle_no="沪A99999", operator="调度王")

    def test_acceptance_requires_established_decision(self):
        from app.services.award_review import AwardConflict
        shipment, q_old, q_new, q_yi = self.build_three_quote_scenario()
        review = self.create_one_review(shipment, q_old, q_new, q_yi)
        with self.assertRaises(AwardConflict) as ctx:
            self.svc.accept_dispatch(
                review["review_no"], q_new["登记编号"], carrier="甲物流",
                vehicle_no="沪A84066")
        self.assertEqual(ctx.exception.status_code, 409)

    def test_concurrent_acceptance_does_not_raise(self):
        shipment, q_old, q_new, q_yi = self.build_three_quote_scenario()
        review = self.create_one_review(shipment, q_old, q_new, q_yi)
        self.svc.confirm_dispatch(review["review_no"], q_new["登记编号"])
        results: list[object] = []
        barrier = threading.Barrier(2)

        def accept(operator):
            try:
                barrier.wait(timeout=5)
                results.append(self.svc.accept_dispatch(
                    review["review_no"], q_new["登记编号"], carrier="甲物流",
                    vehicle_no="沪A84066", operator=operator))
            except Exception as exc:  # noqa: BLE001
                results.append(exc)

        threads = [threading.Thread(target=accept, args=(f"调度{i}",)) for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)

        self.assertEqual(len(results), 2)
        self.assertTrue(all(isinstance(r, dict) for r in results),
                        [type(r).__name__ for r in results])
        self.assertEqual(sum(1 for r in results if r.get("replayed") is False), 1)
        with closing(self.award_store.connect()) as db:
            count = db.execute(
                "SELECT COUNT(*) FROM award_acceptances WHERE review_no=?",
                (review["review_no"],)).fetchone()[0]
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
