# 物流承运商招标调度服务

货主发布运输需求，承运商参与竞标报价，系统根据报价时效和运力评分自动匹配中标方并生成调度指令，衔接电子运单和签收对账。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

## 中标评审（带评审依据的派车环节）

采购员不再只拿到推荐承运商：可对**同一运输需求的报价**出具一轮「中标评审」，生成可派车候选单，每行列出报价编号、承运商、报价金额、承诺时效、综合评分与评分明细；评分口径与智能匹配一致（承运商服务评分 40% + 报价 35% + 时效 25%，归一化区间取本轮候选集合），并按报价编号逐行绑定、可复核。评审单持久化在 `backend/runtime/award_review.sqlite3`，历史评审可随时查阅。

核心接口（前缀 `/api/award-reviews`，请求/响应同时接受中英文键）：

```sh
# 出具一轮评审：不传 quote_nos 时自动收录该需求全部「已确认」报价；
# 显式传入报价编号（登记编号 BID-xxxx 或报价记录 id）可把撤回的旧报价也留痕入评
curl -X POST http://127.0.0.1:8000/api/award-reviews -H 'Content-Type: application/json' -d '{
  "shipment_id": "4",
  "quote_nos": ["BID-JIA-800", "BID-JIA-840", "BID-YI-830"],
  "buyer": "采购员周明"
}'
curl http://127.0.0.1:8000/api/award-reviews/AWARD-0001                 # 评审回执 + 候选单
curl http://127.0.0.1:8000/api/award-reviews/AWARD-0001/candidates      # 叠加报价当前状态：哪些仍可派车
curl http://127.0.0.1:8000/api/award-reviews/AWARD-0001/lines/BID-JIA-840  # 按报价编号复核评分
curl http://127.0.0.1:8000/api/award-reviews                            # 历史评审列表

# 采购员按原评审编号确认派车（幂等：超时后用同一评审编号重试，返回首次成立的旧单）
curl -X POST http://127.0.0.1:8000/api/award-reviews/AWARD-0001/decisions \
  -H 'Content-Type: application/json' -d '{"quote_no":"BID-JIA-840","operator":"采购员周明"}'
curl http://127.0.0.1:8000/api/award-reviews/AWARD-0001/decision       # 超时后确认上一笔是否已成立

# 调度按评审回执核对承运商与本次报价，回传已接单车辆并生成关联运单
curl -X POST http://127.0.0.1:8000/api/award-reviews/AWARD-0001/acceptance \
  -H 'Content-Type: application/json' \
  -d '{"quote_no":"BID-JIA-840","carrier":"甲物流","vehicle_no":"沪A84066","operator":"调度员老孙"}'
```

业务约束：同一运输需求在派车决定上有唯一约束（`award_decisions.shipment_id UNIQUE`），两个采购员并发确认也只有一项有效派车决定，落败方收到 409；同一评审编号重复提交（含超时重试）幂等返回原决定，且旧单永久记录首次选定的报价编号/金额，不随承运商换价改写；已撤回报价确认派车返回 409 `QUOTE_NOT_DISPATCHABLE`；接单核对承运商/报价与回执不符返回 409 `RECEIPT_VERIFY_FAILED`。

三份报价（甲 800 撤回后改报 840、乙 830 持续有效）的完整验收演练（自动起隔离服务、模拟超时丢响应、并发抢单、回执接单）：

```sh
make scenario          # 等价于 cd backend && .venv/bin/python scripts/award_review_scenario.py
```


```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。
