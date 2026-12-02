"""中标评审领域服务。

为同一运输需求（投标运单/shipment）的已确认报价出具一轮中标评审：

* 评审单（评审回执）固化候选报价行：报价编号、承运商、报价金额、承诺时效、
  综合评分及评分明细，评分与报价按报价编号一一绑定、可复核；
* 历史评审持久化保存，可按评审编号/运输需求继续查阅；
* 采购员按评审回执确认派车时，以「评审编号」为幂等键，超时重试返回原决定；
  同一运输需求在 award_decisions.shipment_id 上有唯一约束，
  两个采购员并发确认也只会产生一项有效派车决定；
* 调度按评审回执核对承运商与本次报价后回传已接单车辆，并衔接调度单与电子运单。

存储使用独立 SQLite（env AWARD_REVIEW_DB，默认 runtime/award_review.sqlite3），
报价/承运商/评分等基础数据仍来自 app.store 的业务模块库。
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any

from app.services.carrier import CarrierService
from app.services.rating import RatingService
from app.store import store


class AwardError(Exception):
    """评审业务错误基类，携带建议的 HTTP 状态码与错误码。"""

    status_code = 400
    code = "AWARD_ERROR"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}


class AwardNotFound(AwardError):
    status_code = 404
    code = "AWARD_NOT_FOUND"


class AwardValidation(AwardError):
    status_code = 422
    code = "AWARD_VALIDATION"


class AwardConflict(AwardError):
    status_code = 409
    code = "AWARD_CONFLICT"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class AwardReviewStore:
    """评审、候选行、派车决定、接单回传四张表的持久化存储。"""

    def __init__(self, path: str | Path | None = None):
        self._lock = threading.RLock()
        self.path = Path(
            path or os.environ.get("AWARD_REVIEW_DB", "runtime/award_review.sqlite3")
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def reconfigure(self, path: str | Path) -> None:
        """测试或独立进程场景切换数据库路径并重建表。"""
        with self._lock:
            self.path = Path(path)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def txn(self):
        """BEGIN IMMEDIATE 写事务：并发写在数据库层串行化。"""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with closing(self.connect()) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS award_reviews (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    review_no TEXT NOT NULL UNIQUE,
                    shipment_id TEXT NOT NULL,
                    buyer TEXT NOT NULL DEFAULT '',
                    note TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT '评审完成',
                    created_at TEXT NOT NULL,
                    payload TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS award_review_lines (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    review_no TEXT NOT NULL,
                    quote_id INTEGER,
                    quote_no TEXT NOT NULL,
                    carrier TEXT NOT NULL,
                    amount REAL NOT NULL,
                    lead_time INTEGER NOT NULL,
                    score REAL NOT NULL,
                    rank INTEGER NOT NULL,
                    dispatchable INTEGER NOT NULL DEFAULT 1,
                    quote_status TEXT NOT NULL DEFAULT '',
                    score_detail TEXT NOT NULL,
                    snapshot TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(review_no, quote_no)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS award_decisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    review_no TEXT NOT NULL UNIQUE,
                    shipment_id TEXT NOT NULL UNIQUE,
                    quote_id INTEGER,
                    quote_no TEXT NOT NULL,
                    carrier TEXT NOT NULL,
                    amount REAL NOT NULL,
                    lead_time INTEGER NOT NULL,
                    buyer TEXT NOT NULL DEFAULT '',
                    vehicle_no TEXT NOT NULL DEFAULT '',
                    state TEXT NOT NULL DEFAULT '已成立',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS award_acceptances (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    review_no TEXT NOT NULL UNIQUE,
                    decision_id INTEGER,
                    quote_no TEXT NOT NULL,
                    carrier TEXT NOT NULL,
                    vehicle_no TEXT NOT NULL,
                    operator TEXT NOT NULL DEFAULT '',
                    dispatch_id INTEGER,
                    waybills TEXT NOT NULL DEFAULT '[]',
                    detail TEXT NOT NULL DEFAULT '{}',
                    accepted_at TEXT NOT NULL
                )
                """
            )
            conn.commit()


award_store = AwardReviewStore()


class AwardReviewService:
    """中标评审用例：出具评审、候选复核、幂等派车决定、调度回执接单。"""

    # ── 评审出具 ──────────────────────────────────────────────

    def create_review(
        self,
        shipment_id: str | int,
        quote_nos: list[str | int] | None = None,
        buyer: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        """为运输需求出具一轮中标评审。

        quote_nos 为空时，自动收录该需求下所有「已确认」报价；
        显式传入报价编号（登记编号或报价记录 id）时，按指定报价逐条入评，
        已撤回的报价会保留评分留痕但标记为不可派车。
        """
        shipment_id = str(shipment_id).strip()
        if not shipment_id:
            raise AwardValidation("缺少运输需求编号 shipment_id")

        bids = self._resolve_bids(shipment_id, quote_nos)
        if not bids:
            raise AwardNotFound(
                f"运输需求 {shipment_id} 没有可评审的报价",
                details={"shipment_id": shipment_id},
            )

        scored = self._score_bids(bids)
        now = _now()

        with award_store.txn() as db:
            next_id = db.execute(
                "SELECT COALESCE(MAX(id), 0) + 1 FROM award_reviews"
            ).fetchone()[0]
            review_no = f"AWARD-{next_id:04d}"
            candidates = [self._candidate_from_scored(item, review_no=review_no) for item in scored]
            receipt = {
                "review_no": review_no,
                "评审编号": review_no,
                "shipment_id": shipment_id,
                "运输需求": shipment_id,
                "buyer": buyer or "采购员",
                "采购员": buyer or "采购员",
                "note": note,
                "备注说明": note,
                "status": "评审完成",
                "created_at": now,
                "出具时间": now,
                "candidate_count": len(candidates),
                "候选数量": len(candidates),
                "recommended_quote_no": next(
                    (c["quote_no"] for c in candidates if c["dispatchable"]), None
                ),
                "推荐报价编号": None,
                "candidates": candidates,
                "候选单": candidates,
            }
            if receipt["recommended_quote_no"]:
                receipt["推荐报价编号"] = receipt["recommended_quote_no"]

            db.execute(
                "INSERT INTO award_reviews "
                "(id, review_no, shipment_id, buyer, note, status, created_at, payload) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    next_id,
                    review_no,
                    shipment_id,
                    buyer or "采购员",
                    note,
                    receipt["status"],
                    now,
                    json.dumps(receipt, ensure_ascii=False),
                ),
            )
            for item, cand in zip(scored, candidates):
                bid = item["bid"]
                db.execute(
                    "INSERT INTO award_review_lines "
                    "(review_no, quote_id, quote_no, carrier, amount, lead_time, score, "
                    " rank, dispatchable, quote_status, score_detail, snapshot, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        review_no,
                        int(bid.get("id", 0)),
                        cand["quote_no"],
                        cand["carrier"],
                        float(cand["amount"]),
                        int(cand["lead_time"]),
                        float(cand["score"]),
                        int(cand["rank"]),
                        1 if cand["dispatchable"] else 0,
                        cand["quote_status"],
                        json.dumps(item["detail"], ensure_ascii=False),
                        json.dumps(bid, ensure_ascii=False, default=str),
                        now,
                    ),
                )
        return receipt

    def list_reviews(self, shipment_id: str | int | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM award_reviews"
        params: list[Any] = []
        if shipment_id is not None and str(shipment_id).strip():
            sql += " WHERE shipment_id = ?"
            params.append(str(shipment_id))
        sql += " ORDER BY id DESC"
        with closing(award_store.connect()) as db:
            rows = db.execute(sql, params).fetchall()
        result = []
        for row in rows:
            payload = json.loads(row["payload"])
            result.append(
                {
                    "review_no": row["review_no"],
                    "评审编号": row["review_no"],
                    "shipment_id": row["shipment_id"],
                    "运输需求": row["shipment_id"],
                    "buyer": row["buyer"],
                    "采购员": row["buyer"],
                    "status": row["status"],
                    "created_at": row["created_at"],
                    "出具时间": row["created_at"],
                    "candidate_count": payload.get("candidate_count", 0),
                    "候选数量": payload.get("candidate_count", 0),
                    "recommended_quote_no": payload.get("recommended_quote_no"),
                    "推荐报价编号": payload.get("recommended_quote_no"),
                }
            )
        return result

    def get_review(self, review_no: str) -> dict[str, Any]:
        with closing(award_store.connect()) as db:
            row = db.execute(
                "SELECT payload FROM award_reviews WHERE review_no = ?", (review_no,)
            ).fetchone()
        if row is None:
            raise AwardNotFound(
                f"评审编号 {review_no} 不存在", details={"review_no": review_no}
            )
        return json.loads(row["payload"])

    def verify_line(self, review_no: str, quote_no: str | int) -> dict[str, Any]:
        """按报价编号复核某条评审行：报价快照、评分与评分明细。"""
        review = self.get_review(review_no)
        token = str(quote_no).strip()
        for cand in review["candidates"]:
            if token in (str(cand["quote_no"]), str(cand["quote_id"])):
                return {
                    "review_no": review_no,
                    "评审编号": review_no,
                    "quote": cand,
                    "报价行": cand,
                    "verifiable": True,
                    "message": f"评审 {review_no} 中报价编号 {cand['quote_no']} 的报价与评分可复核",
                }
        raise AwardNotFound(
            f"评审 {review_no} 中找不到报价编号 {token}",
            details={"review_no": review_no, "quote_no": token},
        )

    def candidate_sheet(self, review_no: str) -> dict[str, Any]:
        """可派车候选单：在评审快照基础上叠加报价当前状态（撤回/确认）。"""
        review = self.get_review(review_no)
        live_bids = {int(r.get("id", 0)): r for r in store.rows("bid")}
        candidates = []
        for cand in review["candidates"]:
            current = live_bids.get(int(cand["quote_id"])) if cand.get("quote_id") else None
            current_status = current.get("status") if current else cand["quote_status"]
            currently_dispatchable = current_status == "已确认"
            item = dict(cand)
            item["quote_status_live"] = current_status
            item["报价当前状态"] = current_status
            item["currently_dispatchable"] = currently_dispatchable
            item["当前可派车"] = currently_dispatchable
            candidates.append(item)
        dispatchable = [c for c in candidates if c["currently_dispatchable"]]
        return {
            "review_no": review_no,
            "评审编号": review_no,
            "shipment_id": review["shipment_id"],
            "运输需求": review["shipment_id"],
            "candidates": candidates,
            "候选单": candidates,
            "dispatchable_quote_nos": [c["quote_no"] for c in dispatchable],
            "可派车报价编号": [c["quote_no"] for c in dispatchable],
            "withdrawn_quote_nos": [
                c["quote_no"] for c in candidates if not c["currently_dispatchable"]
            ],
            "不可派车报价编号": [
                c["quote_no"] for c in candidates if not c["currently_dispatchable"]
            ],
        }

    # ── 确认派车（幂等 + 单需求唯一决定）──────────────────────

    def confirm_dispatch(
        self,
        review_no: str,
        quote_no: str | int,
        operator: str = "",
        vehicle_no: str = "",
    ) -> tuple[dict[str, Any], bool]:
        """按评审编号确认派车。

        返回 (decision, replayed)。同一评审编号重复提交（含超时重试）
        返回首次成立的原决定；同一运输需求已有任一有效决定时拒绝新决定。
        """
        review_no = str(review_no).strip()
        token = str(quote_no).strip()
        if not token:
            raise AwardValidation("缺少报价编号 quote_no")

        with award_store.txn() as db:
            review_row = db.execute(
                "SELECT shipment_id, payload FROM award_reviews WHERE review_no=?",
                (review_no,),
            ).fetchone()
            if review_row is None:
                raise AwardNotFound(
                    f"评审编号 {review_no} 不存在", details={"review_no": review_no}
                )
            review = json.loads(review_row["payload"])
            shipment_id = review_row["shipment_id"]

            existing = db.execute(
                "SELECT * FROM award_decisions WHERE review_no=?", (review_no,)
            ).fetchone()
            if existing is not None:
                if str(existing["quote_no"]) != token and str(
                    existing["quote_id"] or ""
                ) != token:
                    raise AwardConflict(
                        f"评审 {review_no} 已按报价编号 {existing['quote_no']} 成立派车决定，"
                        "重试不能改选其他报价",
                        details={
                            "review_no": review_no,
                            "existing_quote_no": existing["quote_no"],
                            "requested_quote_no": token,
                            "decision": self._decision_dict(existing),
                        },
                    )
                return self._decision_dict(existing), True

            line = self._find_line(db, review_no, token)
            if line is None:
                raise AwardNotFound(
                    f"评审 {review_no} 的候选单中找不到报价编号 {token}",
                    details={"review_no": review_no, "quote_no": token},
                )

            # 派车时点的实时有效性：已撤回报价不能占用车辆。
            live = self._live_bid(line["quote_id"], line["quote_no"])
            live_status = live.get("status") if live else line["quote_status"]
            if live_status != "已确认":
                sheet = self.candidate_sheet(review_no)
                raise AwardConflict(
                    f"报价 {line['quote_no']}（{line['carrier']}）当前状态为「{live_status}」，"
                    "已不可派车；请改选候选单中仍有效的报价",
                    details={
                        "code": "QUOTE_NOT_DISPATCHABLE",
                        "quote_no": line["quote_no"],
                        "quote_status": live_status,
                        "dispatchable_quote_nos": sheet["dispatchable_quote_nos"],
                    },
                )

            other = db.execute(
                "SELECT * FROM award_decisions WHERE shipment_id=?", (shipment_id,)
            ).fetchone()
            if other is not None:
                raise AwardConflict(
                    f"运输需求 {shipment_id} 已有有效派车决定 {other['review_no']}/"
                    f"{other['quote_no']}，同一需求只允许一项有效派车决定",
                    details={
                        "code": "SHIPMENT_ALREADY_DISPATCHED",
                        "shipment_id": shipment_id,
                        "existing_decision": self._decision_dict(other),
                    },
                )

            now = _now()
            try:
                cur = db.execute(
                    "INSERT INTO award_decisions "
                    "(review_no, shipment_id, quote_id, quote_no, carrier, amount, "
                    " lead_time, buyer, vehicle_no, state, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        review_no,
                        shipment_id,
                        line["quote_id"],
                        line["quote_no"],
                        line["carrier"],
                        float(line["amount"]),
                        int(line["lead_time"]),
                        operator or review.get("buyer", "采购员"),
                        vehicle_no or "",
                        "已成立",
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError:
                # 并发下唯一约束兜底：重新读出已成立的那一笔。
                row = db.execute(
                    "SELECT * FROM award_decisions WHERE review_no=?", (review_no,)
                ).fetchone()
                if row is not None:
                    return self._decision_dict(row), True
                row = db.execute(
                    "SELECT * FROM award_decisions WHERE shipment_id=?", (shipment_id,)
                ).fetchone()
                if row is not None:
                    raise AwardConflict(
                        "该运输需求的派车决定已由另一采购员确认成立",
                        details={"existing_decision": self._decision_dict(row)},
                    )
                raise
            decision_id = cur.lastrowid
            row = db.execute(
                "SELECT * FROM award_decisions WHERE id=?", (decision_id,)
            ).fetchone()
            return self._decision_dict(row), False

    def get_decision(self, review_no: str) -> dict[str, Any] | None:
        with closing(award_store.connect()) as db:
            row = db.execute(
                "SELECT * FROM award_decisions WHERE review_no=?", (str(review_no).strip(),)
            ).fetchone()
        return self._decision_dict(row) if row else None

    def get_decision_for_shipment(self, shipment_id: str | int) -> dict[str, Any] | None:
        with closing(award_store.connect()) as db:
            row = db.execute(
                "SELECT * FROM award_decisions WHERE shipment_id=? ORDER BY id LIMIT 1",
                (str(shipment_id),),
            ).fetchone()
        return self._decision_dict(row) if row else None

    # ── 调度按回执接单并回传车辆/运单 ─────────────────────────

    def accept_dispatch(
        self,
        review_no: str,
        quote_no: str | int,
        carrier: str,
        vehicle_no: str,
        operator: str = "调度",
    ) -> dict[str, Any]:
        """调度收到评审确认后，按评审回执核对承运商与本次报价，回传车辆与关联运单。"""
        review_no = str(review_no).strip()
        token = str(quote_no).strip()
        carrier = str(carrier or "").strip()
        vehicle_no = str(vehicle_no or "").strip()
        if not carrier:
            raise AwardValidation("缺少承运商 carrier")
        if not vehicle_no:
            raise AwardValidation("缺少已接单车辆编号 vehicle_no")

        decision = self.get_decision(review_no)
        if decision is None:
            raise AwardConflict(
                f"评审 {review_no} 尚无已成立的派车决定，调度不能接单",
                details={"review_no": review_no},
            )

        review = self.get_review(review_no)
        receipt_line = next(
            (
                c
                for c in review["candidates"]
                if str(c["quote_no"]) == token or str(c["quote_id"]) == token
            ),
            None,
        )
        if receipt_line is None:
            raise AwardConflict(
                f"评审回执 {review_no} 中没有报价编号 {token}，核对失败",
                details={
                    "code": "RECEIPT_QUOTE_MISMATCH",
                    "review_no": review_no,
                    "requested_quote_no": token,
                    "receipt_quote_nos": [c["quote_no"] for c in review["candidates"]],
                },
            )

        # 三项核对：报价编号、承运商（回执行）、与派车决定一致。
        mismatches = []
        if receipt_line["carrier"] != carrier:
            mismatches.append(
                f"承运商不一致：评审回执为「{receipt_line['carrier']}」，回传为「{carrier}」"
            )
        if decision["quote_no"] != receipt_line["quote_no"]:
            mismatches.append(
                f"派车决定绑定报价 {decision['quote_no']} 与回执报价 {receipt_line['quote_no']} 不一致"
            )
        if token not in (decision["quote_no"], str(decision.get("quote_id"))):
            mismatches.append(
                f"本次报价 {token} 与派车决定报价 {decision['quote_no']} 不一致"
            )
        if mismatches:
            raise AwardConflict(
                "调度接单核对未通过：" + "；".join(mismatches),
                details={
                    "code": "RECEIPT_VERIFY_FAILED",
                    "review_no": review_no,
                    "receipt": {
                        "quote_no": receipt_line["quote_no"],
                        "carrier": receipt_line["carrier"],
                        "amount": receipt_line["amount"],
                    },
                    "submitted": {"quote_no": token, "carrier": carrier, "vehicle_no": vehicle_no},
                },
            )

        # 重复接单：幂等返回首次回传的车辆与运单，不重复生成运单。
        with closing(award_store.connect()) as db:
            existing = db.execute(
                "SELECT * FROM award_acceptances WHERE review_no=?", (review_no,)
            ).fetchone()
            if existing is not None:
                if existing["vehicle_no"] != vehicle_no:
                    raise AwardConflict(
                        f"评审 {review_no} 已由车辆 {existing['vehicle_no']} 接单，"
                        "不能改报另一辆车",
                        details={"existing_acceptance": self._acceptance_dict(existing)},
                    )
                return {
                    "ok": True,
                    "replayed": True,
                    "message": "该评审回执的接单已登记，返回原接单车辆与关联运单",
                    "review_no": review_no,
                    "acceptance": self._acceptance_dict(existing),
                    "vehicle_no": existing["vehicle_no"],
                    "车辆编号": existing["vehicle_no"],
                    "waybills": json.loads(existing["waybills"]),
                    "关联运单": json.loads(existing["waybills"]),
                }

        # 核对通过：衔接既有调度模块生成调度单与电子运单（提交后副作用）。
        dispatch_entry = self._create_dispatch_and_waybill(decision, vehicle_no, operator)

        waybills = [
            {
                "id": wb.get("id"),
                "waybill_no": wb.get("登记编号"),
                "运单编号": wb.get("登记编号"),
                "dispatch_id": dispatch_entry.get("id"),
                "调度单号": str(dispatch_entry.get("id", "")),
                "调度登记编号": dispatch_entry.get("登记编号") or "",
                "签收状态": wb.get("签收状态"),
            }
            for wb in dispatch_entry.get("_waybills", [])
        ]
        now = _now()
        detail = {
            "receipt_verified": True,
            "核对结果": "承运商与本次报价均与评审回执一致",
            "quote_snapshot": {
                "quote_no": decision["quote_no"],
                "amount": decision["amount"],
                "lead_time": decision["lead_time"],
            },
            "dispatch": {
                "id": dispatch_entry.get("id"),
                "dispatch_no": dispatch_entry.get("登记编号") or f"DISP-{dispatch_entry.get('id'):04d}",
                "调度单号": str(dispatch_entry.get("id", "")),
                "调度登记编号": dispatch_entry.get("登记编号") or "",
            },
        }
        try:
            with award_store.txn() as db:
                cur = db.execute(
                    "INSERT INTO award_acceptances "
                    "(review_no, decision_id, quote_no, carrier, vehicle_no, operator, "
                    " dispatch_id, waybills, detail, accepted_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        review_no,
                        decision["id"],
                        decision["quote_no"],
                        carrier,
                        vehicle_no,
                        operator,
                        dispatch_entry.get("id"),
                        json.dumps(waybills, ensure_ascii=False),
                        json.dumps(detail, ensure_ascii=False),
                        now,
                    ),
                )
                acceptance_id = cur.lastrowid
                row = db.execute(
                    "SELECT * FROM award_acceptances WHERE id=?", (acceptance_id,)
                ).fetchone()
        except sqlite3.IntegrityError:
            # 并发重复接单兜底：唯一约束已被另一接单请求占用，返回其登记结果。
            with closing(award_store.connect()) as db:
                row = db.execute(
                    "SELECT * FROM award_acceptances WHERE review_no=?", (review_no,)
                ).fetchone()
            if row is None:
                raise
            existing = self._acceptance_dict(row)
            return {
                "ok": True,
                "replayed": True,
                "message": "该评审回执的接单已由另一调度请求登记，返回原接单车辆与关联运单",
                "review_no": review_no,
                "acceptance": existing,
                "vehicle_no": existing["vehicle_no"],
                "车辆编号": existing["vehicle_no"],
                "waybills": existing["waybills"],
                "关联运单": existing["waybills"],
                "receipt_verified": True,
                "回执核对": detail["核对结果"],
            }
        return {
            "ok": True,
            "replayed": False,
            "message": "调度已按评审回执核对承运商与本次报价，车辆已接单并生成关联运单",
            "review_no": review_no,
            "acceptance": self._acceptance_dict(row),
            "vehicle_no": vehicle_no,
            "车辆编号": vehicle_no,
            "waybills": waybills,
            "关联运单": waybills,
            "receipt_verified": True,
            "回执核对": detail["核对结果"],
        }

    # ── 内部辅助 ───────────────────────────────────────────────

    def _resolve_bids(
        self, shipment_id: str, quote_nos: list[str | int] | None
    ) -> list[dict[str, Any]]:
        rows = [
            r
            for r in store.rows("bid")
            if str(r.get("投标运单")) == shipment_id
        ]
        if not quote_nos:
            return [r for r in rows if r.get("status") == "已确认"]
        resolved: list[dict[str, Any]] = []
        seen: set[int] = set()
        for token in quote_nos:
            if token is None or str(token).strip() == "":
                raise AwardValidation("报价编号不能为空")
            key = str(token).strip()
            match = next(
                (
                    r
                    for r in rows
                    if (r.get("登记编号") and str(r.get("登记编号")) == key)
                    or str(r.get("id", "")) == key
                ),
                None,
            )
            if match is None:
                available = [f"{r.get('登记编号')}(id={r.get('id')})" for r in rows]
                raise AwardNotFound(
                    f"运输需求 {shipment_id} 下找不到报价编号 {key}",
                    details={"shipment_id": shipment_id, "quote_no": key, "available": available},
                )
            if int(match.get("id", 0)) in seen:
                continue
            seen.add(int(match.get("id", 0)))
            resolved.append(match)
        return resolved

    def _score_bids(self, bids: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """与智能匹配一致的评分口径：服务评分40% + 报价35% + 时效25%，
        归一化区间取本轮评审候选报价集合，保证按报价编号可复算。"""
        rating_svc = RatingService()
        carrier_svc = CarrierService()

        amounts = [float(b.get("报价金额", 0) or 0) for b in bids]
        leads = [int(b.get("承诺时效", 0) or 0) for b in bids]
        price_min = min(amounts) if amounts else 0
        time_min = min(leads) if leads else 0
        time_max = max(leads) if leads else 0
        time_range = max(time_max - time_min, 1)

        scored: list[dict[str, Any]] = []
        for bid in bids:
            carrier_name = str(bid.get("承运商", ""))
            amount = float(bid.get("报价金额", 0) or 0)
            lead_time = int(bid.get("承诺时效", 0) or 0)
            service_score = rating_svc.get_composite_score(carrier_name)
            credit_score = carrier_svc.get_rating_score(carrier_name)
            price_score = (price_min / max(amount, 1)) * 100 if amount > 0 else 0.0
            time_score = ((time_max - lead_time) / time_range) * 100
            score = round(
                service_score * 0.40 + price_score * 0.35 + time_score * 0.25, 1
            )
            detail = {
                "评分公式": "综合评分 = 承运商服务评分×0.40 + 报价得分×0.35 + 时效得分×0.25",
                "承运商": carrier_name,
                "承运商服务评分": service_score,
                "信用评级分": credit_score,
                "报价金额": amount,
                "本轮最低报价": price_min,
                "报价得分": round(price_score, 2),
                "承诺时效": lead_time,
                "本轮时效区间": [time_min, time_max],
                "时效得分": round(time_score, 2),
                "权重": {"服务": 0.40, "报价": 0.35, "时效": 0.25},
                "复算": round(
                    service_score * 0.40 + price_score * 0.35 + time_score * 0.25, 4
                ),
            }
            scored.append({"bid": bid, "score": score, "detail": detail})

        scored.sort(
            key=lambda item: (
                -item["score"],
                float(item["bid"].get("报价金额", 0) or 0),
                int(item["bid"].get("承诺时效", 0) or 0),
                int(item["bid"].get("id", 0) or 0),
            )
        )
        for rank, item in enumerate(scored, start=1):
            item["rank"] = rank
        return scored

    def _candidate_from_scored(self, item: dict[str, Any], *, review_no: str) -> dict[str, Any]:
        bid = item["bid"]
        status = str(bid.get("status", ""))
        quote_no = str(bid.get("登记编号") or f"BID-{int(bid.get('id', 0)):04d}")
        carrier = str(bid.get("承运商", ""))
        amount = float(bid.get("报价金额", 0) or 0)
        lead_time = int(bid.get("承诺时效", 0) or 0)
        score = float(item["score"])
        rank = int(item["rank"])
        return {
            "quote_id": int(bid.get("id", 0) or 0),
            "quote_no": quote_no,
            "报价编号": quote_no,
            "review_no": review_no,
            "评审编号": review_no,
            "carrier": carrier,
            "承运商": carrier,
            "amount": amount,
            "报价金额": amount,
            "lead_time": lead_time,
            "承诺时效": lead_time,
            "score": score,
            "评分": score,
            "rank": rank,
            "排名": rank,
            "quote_status": status,
            "报价状态": status,
            "dispatchable": status == "已确认",
            "可派车": status == "已确认",
            "score_detail": item["detail"],
            "评分明细": item["detail"],
            "bid_snapshot": bid,
            "报价快照": bid,
        }

    @staticmethod
    def _find_line(db: sqlite3.Connection, review_no: str, token: str) -> sqlite3.Row | None:
        return db.execute(
            "SELECT * FROM award_review_lines WHERE review_no=? AND (quote_no=? OR CAST(quote_id AS TEXT)=?)",
            (review_no, token, token),
        ).fetchone()

    @staticmethod
    def _live_bid(quote_id: int | None, quote_no: str) -> dict[str, Any] | None:
        rows = store.rows("bid")
        if quote_id:
            match = next((r for r in rows if int(r.get("id", 0)) == int(quote_id)), None)
            if match:
                return match
        return next((r for r in rows if str(r.get("登记编号", "")) == quote_no), None)

    def _create_dispatch_and_waybill(
        self, decision: dict[str, Any], vehicle_no: str, operator: str
    ) -> dict[str, Any]:
        """复用既有调度模块：登记调度单并下发，自动生成关联电子运单。"""
        from app.services.dispatch import DispatchService

        dispatch_svc = DispatchService()
        departure = datetime.now().strftime("%Y-%m-%d %H:%M")
        entry, missing = dispatch_svc.create_entry(
            {
                "承运商": decision["carrier"],
                "分配运单": decision["shipment_id"],
                "车辆编号": vehicle_no,
                "发车时间": departure,
                "负责人": operator or decision.get("buyer", "调度"),
                "备注说明": (
                    f"中标评审 {decision['review_no']} 回执接单；"
                    f"报价 {decision['quote_no']}（{decision['amount']:g}元）"
                ),
            }
        )
        if missing or entry is None:
            raise AwardConflict(
                f"调度单登记失败：{missing}", details={"decision": decision}
            )
        dispatch_svc.run_action(entry["id"], "下发调度")
        fresh = dispatch_svc.get_entry(entry["id"]) or entry

        waybills = [
            wb
            for wb in store.rows("waybill")
            if str(wb.get("调度单号")) == str(fresh.get("id"))
        ]
        fresh["_waybills"] = waybills
        return fresh

    @staticmethod
    def _decision_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "decision_id": row["id"],
            "review_no": row["review_no"],
            "评审编号": row["review_no"],
            "shipment_id": row["shipment_id"],
            "运输需求": row["shipment_id"],
            "quote_id": row["quote_id"],
            "quote_no": row["quote_no"],
            "报价编号": row["quote_no"],
            "carrier": row["carrier"],
            "承运商": row["carrier"],
            "amount": row["amount"],
            "报价金额": row["amount"],
            "lead_time": row["lead_time"],
            "承诺时效": row["lead_time"],
            "buyer": row["buyer"],
            "采购员": row["buyer"],
            "vehicle_no": row["vehicle_no"],
            "车辆编号": row["vehicle_no"],
            "state": row["state"],
            "决定状态": row["state"],
            "established": row["state"] == "已成立",
            "已成立": row["state"] == "已成立",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _acceptance_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "review_no": row["review_no"],
            "评审编号": row["review_no"],
            "decision_id": row["decision_id"],
            "quote_no": row["quote_no"],
            "报价编号": row["quote_no"],
            "carrier": row["carrier"],
            "承运商": row["carrier"],
            "vehicle_no": row["vehicle_no"],
            "车辆编号": row["vehicle_no"],
            "operator": row["operator"],
            "dispatch_id": row["dispatch_id"],
            "waybills": json.loads(row["waybills"] or "[]"),
            "关联运单": json.loads(row["waybills"] or "[]"),
            "detail": json.loads(row["detail"] or "{}"),
            "accepted_at": row["accepted_at"],
            "接单时间": row["accepted_at"],
        }


award_review_service = AwardReviewService()
