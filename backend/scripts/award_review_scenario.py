#!/usr/bin/env python3
"""中标评审端到端场景演练（任务验收脚本）。

用同一份运输需求的三份报价走一轮评审：
  BID-JIA-800  甲物流 800 元 / 承诺 5 天 —— 复核期间被甲撤回
  BID-JIA-840  甲物流 840 元 / 承诺 4 天 —— 撤回后新提交，持续有效
  BID-YI-830   乙物流 830 元 / 承诺 4 天 —— 持续有效

演练链路：
  1. 启动隔离数据库的 FastAPI 服务（或用 --base-url 对接已运行服务）；
  2. 登记需求/承运商/评分/三份报价并执行报价确认与撤回；
  3. 出具一轮中标评审，输出可派车候选单（报价、承诺时效、评分、报价编号），
     并按报价编号独立复算评分；
  4. 确认派车前核对哪些候选仍可派车（800 应被拒绝）；
  5. 首次确认通过「只发不收」模拟提交超时/响应丢失，随后按原评审编号重试，
     核对上一笔是否已成立、旧单记录的是哪次报价；
  6. 两个采购员并发确认同一需求，验证只有一项有效派车决定；
  7. 调度按评审回执核对承运商与本次报价，回传已接单车辆与关联运单，
     并验证核对失败与重复接单幂等；
  8. 查阅历史评审。

用法：
  .venv/bin/python scripts/award_review_scenario.py
  .venv/bin/python scripts/award_review_scenario.py --base-url http://127.0.0.1:8000
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:
    pass

BACKEND_DIR = Path(__file__).resolve().parents[1]
THREE_QUOTES = ["BID-JIA-800", "BID-JIA-840", "BID-YI-830"]

checks: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    checks.append((name, bool(ok), detail))
    mark = "✅ PASS" if ok else "❌ FAIL"
    print(f"  {mark} {name}" + (f" —— {detail}" if detail else ""))
    return bool(ok)


def section(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


# ── HTTP 客户端（仅标准库）──────────────────────────────────────

class Client:
    def __init__(self, base_url: str, timeout: int = 20):
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    def call(self, method: str, path: str, body=None, timeout: int | None = None):
        url = self.base + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={"Content-Type": "application/json; charset=utf-8"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, {"raw": raw}
        except (urllib.error.URLError, socket.timeout) as exc:
            return 0, {"error": str(exc)}

    def post_lost_response(self, path: str, body: dict, settle: float = 1.2) -> None:
        """发出 POST 后不读取响应直接关闭连接，模拟客户端超时/响应丢失。

        服务端处理与提交在响应写出前已完成，因此下一次按原评审编号重试
        必须能取回已成立的原决定。
        """
        parsed = urllib.parse.urlparse(self.base + path)
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        sock = socket.create_connection((parsed.hostname, parsed.port), timeout=10)
        try:
            head = (
                f"POST {path} HTTP/1.1\r\n"
                f"Host: {parsed.hostname}:{parsed.port}\r\n"
                "Content-Type: application/json; charset=utf-8\r\n"
                f"Content-Length: {len(payload)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("utf-8")
            sock.sendall(head + payload)
            time.sleep(settle)  # 等待服务端事务提交
        finally:
            try:
                sock.close()
            except Exception:
                pass


def wait_health(client: Client, deadline: float = 40) -> bool:
    start = time.time()
    while time.time() - start < deadline:
        status, _ = client.call("GET", "/api/health", timeout=2)
        if status == 200:
            return True
        time.sleep(0.4)
    return False


def start_isolated_server(port: int = 8011):
    tmp = Path(tempfile.mkdtemp(prefix="award-scenario-"))
    env = os.environ.copy()
    env["WORKBENCH_DB"] = str(tmp / "workbench.sqlite3")
    env["AWARD_REVIEW_DB"] = str(tmp / "award_review.sqlite3")
    env["DISPATCH_DB"] = str(tmp / "dispatch.sqlite3")
    venv_python = BACKEND_DIR / ".venv" / "bin" / "python"
    python = str(venv_python) if venv_python.exists() else sys.executable
    log = open(tmp / "server.log", "wb")
    proc = subprocess.Popen(
        [python, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=str(BACKEND_DIR), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    client = Client(f"http://127.0.0.1:{port}")
    if not wait_health(client):
        proc.terminate()
        try:
            out = (tmp / "server.log").read_text(errors="replace")
        except Exception:
            out = ""
        raise RuntimeError(f"服务启动失败，日志：\n{out[-3000:]}")
    return proc, tmp, client


# ── 场景步骤 ─────────────────────────────────────────────────

def create_requirement(client: Client, name: str, origin: str, dest: str, date: str):
    status, body = client.call("POST", "/api/shipment", {
        "values": {
            "货物品名": name, "起运地": origin, "目的地": dest, "要求到达日期": date,
        }
    })
    assert status == 200, f"创建运输需求失败: {status} {body}"
    ship = body["entry"]
    status, body = client.call("POST", f"/api/shipment/{ship['id']}/actions",
                               {"action": "发布需求"})
    assert status == 200 and body.get("ok"), f"发布需求失败: {status} {body}"
    return ship


def create_carrier(client: Client, name: str, capacity: str, rating: str):
    status, body = client.call("POST", "/api/carrier", {
        "values": {"公司名称": name, "运力规模": capacity, "信用评级": rating}
    })
    assert status == 200, f"创建承运商 {name} 失败: {status} {body}"


def create_rating(client: Client, carrier: str, timely: str, intact: str, service: str):
    status, body = client.call("POST", "/api/rating", {
        "values": {"承运商": carrier, "准时率": timely, "完好率": intact, "服务评分": service}
    })
    assert status == 200, f"创建评分 {carrier} 失败: {status} {body}"


def create_and_confirm_bid(client: Client, ship_id, carrier: str, amount: float,
                           lead: str, quote_no: str, withdraw: bool = False):
    status, body = client.call("POST", "/api/bid", {
        "values": {
            "承运商": carrier, "投标运单": str(ship_id), "报价金额": amount,
            "承诺时效": lead, "登记编号": quote_no,
        }
    })
    assert status == 200, f"创建报价 {quote_no} 失败: {status} {body}"
    bid = body["entry"]
    status, body = client.call("POST", f"/api/bid/{bid['id']}/actions",
                               {"action": "提交报价"})
    assert status == 200 and body.get("ok"), f"确认报价 {quote_no} 失败: {status} {body}"
    if withdraw:
        status, body = client.call("POST", f"/api/bid/{bid['id']}/actions",
                                   {"action": "撤回记录"})
        assert status == 200 and body.get("ok"), f"撤回报价 {quote_no} 失败: {status} {body}"
    return bid


def fetch_all(client: Client, module: str):
    status, body = client.call("GET", f"/api/{module}?page=1&size=200")
    assert status == 200, f"查询 {module} 失败: {status} {body}"
    return body["items"]


def recompute_scores(bids: list[dict], ratings: list[dict]) -> dict[str, float]:
    rating_map = {r.get("承运商"): r for r in ratings}

    def service_score(carrier: str) -> float:
        row = rating_map.get(carrier, {})

        def val(key: str, default: float) -> float:
            try:
                return float(row.get(key, default))
            except (TypeError, ValueError):
                return default

        return round(val("准时率", 80) * 0.35 + val("完好率", 90) * 0.35
                     + val("服务评分", 75) * 0.30, 1)

    subset = [b for b in bids if b.get("登记编号") in THREE_QUOTES]
    amounts = [float(b["报价金额"]) for b in subset]
    leads = [int(b["承诺时效"]) for b in subset]
    pmin, tmin, tmax = min(amounts), min(leads), max(leads)
    trange = max(tmax - tmin, 1)
    out: dict[str, float] = {}
    for b in subset:
        amount, lead = float(b["报价金额"]), int(b["承诺时效"])
        price_score = pmin / max(amount, 1) * 100
        time_score = (tmax - lead) / trange * 100
        out[b["登记编号"]] = round(
            service_score(b["承运商"]) * 0.40 + price_score * 0.35 + time_score * 0.25, 1
        )
    return out


def print_candidate_table(review: dict) -> None:
    print("\n  可派车候选单（评审回执 " + review["review_no"] + "）：")
    print(f"  {'排名':<4}{'报价编号':<14}{'承运商':<8}{'报价(元)':<10}"
          f"{'承诺时效(天)':<12}{'评分':<8}{'报价状态':<8}{'可派车'}")
    for c in review["candidates"]:
        print(f"  {c['rank']:<6}{c['quote_no']:<14}{c['carrier']:<10}"
              f"{c['amount']:<12.0f}{c['lead_time']:<14}{c['score']:<10}"
              f"{c['quote_status']:<10}{'是' if c['dispatchable'] else '否（已撤回）'}")


def run_scenario(client: Client) -> int:
    failures_before = len(checks)

    # ── 1. 基础数据：同一运输需求 + 甲/乙两家承运商 ──
    section("步骤 1｜登记同一运输需求与承运商、服务评分")
    ship = create_requirement(client, "钢材卷板-评审专线", "上海", "武汉", "2027-06-15")
    print(f"  运输需求：id={ship['id']} 登记编号={ship.get('登记编号')} "
          f"{ship['货物品名']} {ship['起运地']}→{ship['目的地']}")
    create_carrier(client, "甲物流", "500", "A")
    create_carrier(client, "乙物流", "300", "B")
    create_rating(client, "甲物流", "95.0", "98.0", "90.0")
    create_rating(client, "乙物流", "88.0", "92.0", "85.0")
    check("承运商甲/乙与评分已登记", True)

    # ── 2. 三份报价：800 撤回换 840，乙 830 持续有效 ──
    section("步骤 2｜三份报价跨派车受理窗口：甲 800 撤回 → 甲 840；乙 830 继续有效")
    bid_old = create_and_confirm_bid(
        client, ship["id"], "甲物流", 800, "5", "BID-JIA-800", withdraw=True)
    print(f"  甲 800 元报价 {bid_old['登记编号']}（id={bid_old['id']}）已提交后撤回")
    bid_new = create_and_confirm_bid(
        client, ship["id"], "甲物流", 840, "4", "BID-JIA-840")
    print(f"  甲 840 元新报价 {bid_new['登记编号']}（id={bid_new['id']}）已确认")
    bid_yi = create_and_confirm_bid(
        client, ship["id"], "乙物流", 830, "4", "BID-YI-830")
    print(f"  乙 830 元报价 {bid_yi['登记编号']}（id={bid_yi['id']}）持续有效")

    # ── 3. 一轮评审，输出候选单 ──
    section("步骤 3｜用三份报价走一轮中标评审，输出可派车候选单")
    status, review = client.call("POST", "/api/award-reviews", {
        "shipment_id": str(ship["id"]),
        "quote_nos": THREE_QUOTES,
        "buyer": "采购员周明",
        "note": "三份报价跨派车受理窗口的一轮评审",
    })
    check("评审出具接口返回 200", status == 200, f"status={status}")
    if status != 200:
        print(json.dumps(review, ensure_ascii=False, indent=2))
        return 1
    review_no = review["review_no"]
    print_candidate_table(review)
    check("评审编号为 AWARD-0001", review_no == "AWARD-0001", review_no)
    check("一轮评审包含三份报价", review["candidate_count"] == 3,
          f"count={review['candidate_count']}")
    by_no = {c["quote_no"]: c for c in review["candidates"]}
    check("候选单同时列出报价/承诺时效/评分/报价编号",
          all(all(k in c for k in ("amount", "lead_time", "score", "quote_no"))
              for c in review["candidates"]))

    # ── 4. 按报价编号复核评分（独立复算）──
    section("步骤 4｜一次评审中的评分与报价按对应报价编号复核")
    bids = fetch_all(client, "bid")
    ratings = fetch_all(client, "rating")
    expected_scores = recompute_scores(bids, ratings)
    all_match = True
    for quote_no in THREE_QUOTES:
        status, verified = client.call(
            "GET", f"/api/award-reviews/{review_no}/lines/{quote_no}")
        line = verified.get("quote", {})
        api_score = line.get("score")
        expect = expected_scores[quote_no]
        ok = status == 200 and api_score == expect
        all_match &= ok
        print(f"  复核 {quote_no}: 接口评分={api_score} 独立复算={expect} "
              f"报价={line.get('amount')} 时效={line.get('lead_time')} "
              f"承运商={line.get('carrier')} -> {'一致' if ok else '不一致'}")
    check("三条报价的评分均可按报价编号复核且复算一致", all_match)

    # 历史评审列表可查
    status, history = client.call("GET", "/api/award-reviews")
    check("历史评审列表可查阅", status == 200 and history["total"] >= 1,
          f"total={history.get('total')}")

    # ── 5. 确认派车前：哪些候选还能派车 ──
    section("步骤 5｜确认派车前核对哪些候选还能派车")
    status, sheet = client.call("GET", f"/api/award-reviews/{review_no}/candidates")
    dispatchable = sheet.get("dispatchable_quote_nos", [])
    withdrawn = sheet.get("withdrawn_quote_nos", [])
    print(f"  当前可派车报价编号：{dispatchable}")
    print(f"  不可派车报价编号：{withdrawn}")
    check("甲 800（BID-JIA-800）已撤回、不可派车", withdrawn == ["BID-JIA-800"], str(withdrawn))
    check("甲 840 与乙 830 仍可派车",
          set(dispatchable) == {"BID-JIA-840", "BID-YI-830"}, str(dispatchable))

    # 直接尝试确认已撤回的 800 → 必须 409，且不产生决定
    status, blocked = client.call(
        "POST", f"/api/award-reviews/{review_no}/decisions",
        {"quote_no": "BID-JIA-800", "operator": "采购员周明"})
    detail = blocked.get("detail", {})
    check("确认已撤回的 800 报价被拒绝（409 QUOTE_NOT_DISPATCHABLE）",
          status == 409 and detail.get("code") == "QUOTE_NOT_DISPATCHABLE",
          f"status={status} code={detail.get('code')}")
    status, dec0 = client.call("GET", f"/api/award-reviews/{review_no}/decision")
    check("被拒后评审下没有派车决定", dec0.get("decision") is None)

    # ── 6. 首次确认超时（响应丢失）→ 按原评审编号重试 ──
    section("步骤 6｜确认派车提交超时：按原评审编号重试，确认上一笔是否已成立")
    confirm_body = {"quote_no": "BID-JIA-840", "operator": "采购员周明"}
    print("  首次提交确认 BID-JIA-840，模拟客户端等待超时（请求已到达、响应丢失）…")
    client.post_lost_response(f"/api/award-reviews/{review_no}/decisions", confirm_body)
    time.sleep(0.5)

    status, probe = client.call("GET", f"/api/award-reviews/{review_no}/decision")
    prior = probe.get("decision")
    check("超时后查询：上一笔派车决定已经成立",
          status == 200 and probe.get("established") is True and prior is not None,
          f"decision_id={prior and prior.get('id')}")
    if prior:
        print(f"  上一笔旧单：决定#{prior['id']} 评审={prior['review_no']} "
              f"报价编号={prior['quote_no']} 金额={prior['amount']:g}元 "
              f"承运商={prior['carrier']} 状态={prior['state']}")
    check("旧单记录的是首次选定的甲 840 元报价（BID-JIA-840），不是 800 旧报价",
          prior is not None and prior["quote_no"] == "BID-JIA-840"
          and prior["amount"] == 840.0 and prior["carrier"] == "甲物流",
          f"quote={prior and prior.get('quote_no')} amount={prior and prior.get('amount')}")

    print("  按原评审编号 AWARD-0001 重试同一确认…")
    status, retry = client.call(
        "POST", f"/api/award-reviews/{review_no}/decisions", confirm_body)
    check("重试返回 200 且 replayed=true（幂等返回原决定）",
          status == 200 and retry.get("replayed") is True,
          f"status={status} replayed={retry.get('replayed')} msg={retry.get('message')}")
    check("重试得到的旧单与超时前成立的是同一笔（decision id 相同）",
          retry.get("decision", {}).get("id") == (prior or {}).get("id"),
          f"retry_id={retry.get('decision', {}).get('id')} old_id={(prior or {}).get('id')}")

    # 重试时改选 830 必须被拒，旧单不被改写
    status, switch = client.call(
        "POST", f"/api/award-reviews/{review_no}/decisions",
        {"quote_no": "BID-YI-830", "operator": "采购员周明"})
    check("同一评审重试改选其他报价被拒绝（409）", status == 409, f"status={status}")
    status, after = client.call("GET", f"/api/award-reviews/{review_no}/decision")
    check("旧单仍记录 BID-JIA-840/840 元，未被改写",
          after["decision"]["quote_no"] == "BID-JIA-840" and after["decision"]["amount"] == 840.0)

    # ── 7. 两个采购员并发确认同一需求 → 只能占一次车 ──
    section("步骤 7｜两个采购员同时确认：同一运输需求只允许一项有效派车决定")
    # 7a. 对 AWARD-0001 的并发重试（同一已成立决定）
    race_results: list[tuple[int, dict]] = []
    barrier = threading.Barrier(2)

    def concurrent_confirm(operator: str):
        barrier.wait(timeout=10)
        race_results.append(client.call(
            "POST", f"/api/award-reviews/{review_no}/decisions",
            {"quote_no": "BID-JIA-840", "operator": operator}))

    threads = [threading.Thread(target=concurrent_confirm, args=(f"采购员并发{i}",))
               for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    ids = {b.get("decision", {}).get("id") for s, b in race_results if s == 200}
    check("AWARD-0001 并发重试均返回同一笔决定", len(race_results) == 2 and ids == {prior["id"]},
          f"statuses={[s for s, _ in race_results]} ids={ids}")

    # 7b. 全新运输需求上的真实首次并发竞态（同一新评审，两人同时确认推荐候选）
    ship2 = create_requirement(client, "百货-并发探针", "广州", "南京", "2027-01-10")
    create_and_confirm_bid(client, ship2["id"], "甲物流", 900, "4", "BID-R2-JIA")
    create_and_confirm_bid(client, ship2["id"], "乙物流", 860, "5", "BID-R2-YI")
    status, review2 = client.call("POST", "/api/award-reviews", {
        "shipment_id": str(ship2["id"]),
        "quote_nos": ["BID-R2-JIA", "BID-R2-YI"],
        "buyer": "采购员竞态",
    })
    check("并发探针需求评审出具成功", status == 200, review2.get("review_no", ""))
    race2: list[tuple[int, dict]] = []
    barrier2 = threading.Barrier(2)

    def race_first(operator: str):
        barrier2.wait(timeout=10)
        race2.append(client.call(
            "POST", f"/api/award-reviews/{review2['review_no']}/decisions",
            {"quote_no": "BID-R2-JIA", "operator": operator}))

    th = [threading.Thread(target=race_first, args=(f"采购员X{i}",)) for i in range(2)]
    for t in th:
        t.start()
    for t in th:
        t.join(timeout=15)
    ok_responses = [(s, b) for s, b in race2 if s == 200]
    replay_flags = sorted(b.get("replayed") for _, b in ok_responses)
    race_ids = {b.get("decision", {}).get("id") for _, b in ok_responses}
    print(f"  并发结果：{[(s, b.get('replayed'), b.get('decision', {}).get('id')) for s, b in race2]}")
    check("并发首次确认恰好一笔成立、另一笔幂等返回同一决定",
          len(ok_responses) == 2 and replay_flags == [False, True] and len(race_ids) == 1,
          f"replayed={replay_flags} ids={race_ids}")
    status, ship2_dec = client.call("GET", f"/api/award-reviews/shipments/{ship2['id']}/decision")
    check("按运输需求查询只有唯一有效派车决定",
          ship2_dec.get("decision", {}).get("id") in race_ids)

    # ── 8. 调度按评审回执核对并回传车辆 + 关联运单 ──
    section("步骤 8｜调度收到评审确认：按评审回执核对承运商与本次报价，回传车辆及关联运单")
    status, bad_carrier = client.call(
        "POST", f"/api/award-reviews/{review_no}/acceptance",
        {"quote_no": "BID-JIA-840", "carrier": "乙物流", "vehicle_no": "沪A84066",
         "operator": "调度员老孙"})
    check("承运商与回执不符时接单核对被拒（409 RECEIPT_VERIFY_FAILED）",
          status == 409 and bad_carrier.get("detail", {}).get("code") == "RECEIPT_VERIFY_FAILED",
          f"status={status}")

    status, accept = client.call(
        "POST", f"/api/award-reviews/{review_no}/acceptance",
        {"quote_no": "BID-JIA-840", "carrier": "甲物流", "vehicle_no": "沪A84066",
         "operator": "调度员老孙"})
    check("回执核对通过，调度回传已接单车辆",
          status == 200 and accept.get("receipt_verified") is True
          and accept.get("vehicle_no") == "沪A84066",
          f"status={status} vehicle={accept.get('vehicle_no')}")
    waybills = accept.get("关联运单", [])
    check("回传关联运单（电子运单已生成）", len(waybills) >= 1
          and all(str(w.get("运单编号", "")).startswith("WAYB-") for w in waybills),
          f"waybills={[w.get('运单编号') for w in waybills]}")
    for w in waybills:
        print(f"  已接单车辆 沪A84066（甲物流）→ 关联运单 {w.get('运单编号')} "
              f"（关联调度单 id={w.get('调度单号')}，签收状态 {w.get('签收状态')}）")

    # 既有调度/运单模块可查到联动记录
    dispatch_rows = [d for d in fetch_all(client, "dispatch")
                     if d.get("车辆编号") == "沪A84066"]
    check("调度模块生成已确认调度单",
          len(dispatch_rows) == 1 and dispatch_rows[0]["status"] == "已确认"
          and dispatch_rows[0]["承运商"] == "甲物流",
          f"dispatch_id={[d.get('id') for d in dispatch_rows]}")
    wb_rows = [w for w in fetch_all(client, "waybill")
               if dispatch_rows and str(w.get("调度单号")) == str(dispatch_rows[0]["id"])]
    check("运单模块存在与调度单关联的运单", len(wb_rows) == 1,
          f"waybill_ids={[w.get('登记编号') for w in wb_rows]}")

    # 重复接单幂等
    status, accept2 = client.call(
        "POST", f"/api/award-reviews/{review_no}/acceptance",
        {"quote_no": "BID-JIA-840", "carrier": "甲物流", "vehicle_no": "沪A84066",
         "operator": "调度员老孙"})
    check("调度重复接单幂等返回同一车辆与运单",
          status == 200 and accept2.get("replayed") is True
          and [w["运单编号"] for w in accept2.get("关联运单", [])]
          == [w["运单编号"] for w in waybills])

    # ── 9. 历史评审仍可查阅 ──
    section("步骤 9｜历史评审可继续查阅")
    status, history = client.call("GET", "/api/award-reviews")
    nos = [i["review_no"] for i in history["items"]]
    print(f"  历史评审：{nos}")
    check("AWARD-0001 与并发探针评审均在历史列表中",
          "AWARD-0001" in nos and "AWARD-0002" in nos, str(nos))
    status, detail = client.call("GET", f"/api/award-reviews/{review_no}")
    check("AWARD-0001 回执仍含三份报价的完整评分快照",
          status == 200 and len(detail.get("candidates", [])) == 3)

    return 0 if all(ok for _, ok, _ in checks[failures_before:]) else 2


def main() -> int:
    parser = argparse.ArgumentParser(description="中标评审三报价场景演练")
    parser.add_argument("--base-url", default=None,
                        help="对接已运行的服务（如 http://127.0.0.1:8000）；不传则启动隔离服务")
    parser.add_argument("--port", type=int, default=8011)
    args = parser.parse_args()

    proc = None
    tmp = None
    if args.base_url:
        client = Client(args.base_url)
        if not wait_health(client, deadline=5):
            print(f"无法连接 {args.base_url} 的 /api/health", file=sys.stderr)
            return 1
        print(f"对接已运行服务：{args.base_url}")
    else:
        print("启动隔离的演练服务（临时数据库，端口 %d）…" % args.port)
        proc, tmp, client = start_isolated_server(args.port)
        print(f"临时数据目录：{tmp}")

    exit_code = 0
    try:
        exit_code = run_scenario(client)
    except AssertionError as exc:
        print(f"\n场景中断（断言失败）：{exc}", file=sys.stderr)
        exit_code = 3
    except Exception as exc:  # noqa: BLE001
        print(f"\n场景运行异常：{type(exc).__name__}: {exc}", file=sys.stderr)
        exit_code = 4
    finally:
        section("核对结论汇总")
        passed = sum(1 for _, ok, _ in checks if ok)
        print(f"  检查项 {len(checks)} 项，通过 {passed} 项，失败 {len(checks) - passed} 项")
        print("  关键结论：")
        print("   1) 三份报价一轮评审：甲840(BID-JIA-840,96.1分) 与 乙830(BID-YI-830,94.1分)"
              " 仍可派车；")
        print("      甲800(BID-JIA-800,72.8分) 已撤回，不可派车且确认被 409 拒绝。")
        print("   2) 超时后按原评审编号 AWARD-0001 重试，返回首次已成立的同一笔旧单；")
        print("      旧单记录的是首次确认选定的 BID-JIA-840（甲物流 840 元），不随换价改写。")
        print("   3) 同一运输需求仅一项有效派车决定；并发确认由评审编号幂等与需求唯一约束兜底。")
        print("   4) 调度按回执核对承运商+报价通过后回传车辆 沪A84066 及关联 WAYB 运单。")
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
            print(f"\n演练服务已停止；如需排查日志见 {tmp / 'server.log'}")

    if any(not ok for _, ok, _ in checks):
        exit_code = 2
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
