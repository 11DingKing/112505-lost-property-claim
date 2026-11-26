# 来古村看展失物：拾获 · 核验 · 寄送协同后端

供**拾获点、核验台、寄送经办**共同办理的失物认领后端，纯 Python 3.11 标准库实现，
无第三方依赖。公开物品概况与内部辨识字段严格分开；支持多候选申领、一件物品仅一个
获准申领、自取/邮寄切换、限定物品与方式的托付授权、转运中禁止异地交割、错件拦截闸门、
迟补捡拾卡导致的“两件并一件”拆分与全去向追踪，以及失主回执查询和值班责任查询。

> 联调资料中的物品与旅客均为合成数据。

## 一分钟自检

```sh
python3 -m unittest -v     # 全部单元 / HTTP / 并发 / 网关联动测试
python3 scenario.py        # 启动回执桩并跑完整条 fixture 故事线（含丢回复恢复）
```

启动 HTTP 后端（默认 `127.0.0.1:8000`，`PORT` 环境变量也可指定）：

```sh
python3 app.py --port 8000 --seed-fixtures
# 或： python3 -m lostfound --seed-fixtures
# 或： ./start.sh --with-gateway     # 同时拉起 8765 回执桩并打通 --gateway
```

- `GET /healthz` 健康检查
- `GET /api` 自描述接口目录（所有接口同时支持 `/api/...` 与无前缀 `/...`）
- 可选 `--state-file state.json` 开启原子落盘，重启不丢状态
- 可选 `--gateway http://127.0.0.1:8765` 对接合作方回执网关

## 角色与视图

通过请求头 `X-Role` / `X-Actor-Id`（或查询参数 `as`/`actor`）表明身份。未声明角色时为
本地演练模式；一旦显式以 `site`/`owner` 身份访问核验接口会得到 `403 forbidden_role`。

| 角色 | 能看到 / 能做 |
| --- | --- |
| `site` 拾获/交割点 | 登记物品、记录移送；**只看交割确认**（确认码、公开描述、是否在点、领取人范围），看不到 `secret`/`evidence` |
| `verifier` 核验员 | 内部辨识 `secret`、申领证据、**候选比较视图**；批准 / 请补充 / 冲突复核 / 驳回 |
| `shipper` 寄送经办 | 建包裹、对接承运回执、在途/已到/拦截/退回事实、重发确认 |
| `owner` 申请人 | 建申领、补证、切换取回方式、设托付授权、凭回执查结果 |
| `duty` 值班 | 争议物品“当前谁负责”、标签/物品全链路 `trace`、拆分更正 |

公开投影 `GET /api/items` 与 `GET /api/items/{id}` 默认**不含** `secret`；
`GET /api/items/{id}?view=internal`（或 `X-Role: verifier|duty|admin|shipper`）才返回。

## 核心业务规则 → 实现位置

1. **公开概况 / 内部辨识 / 当前保管方分离**：`LostFoundService.public_item()`
   只输出 `public/holder/custody_state`；`secret` 仅在 `get_item(internal=True)`
   与 `compare_candidates()` 中出现。站点视图 `site_confirmation_view()` 无秘密字段。
2. **多候选 + 证据比较**：`create_claim(candidates=[...], evidence=...)`；
   `compare_candidates()` 逐条列出暗记是否被证据提及、二元组相似度排序（仅提示，
   裁决仍由核验员明确作出）。
3. **一件已确认物品只有一个获准申领**：`approve_claim()` 在 `RLock` 内检查
   `item.approved_claim_id`，竞争失败返回 `409 item_already_has_approved_claim`。
   `ConcurrencyTest` 用 8 线程屏障验证恰好 1 个成功、7 个冲突。
4. **请补充 / 冲突复核**：`request_info()` → `info_requested`，`supplement()` 后回到
   `supplemented`；`flag_conflict_review()` 可把相互冲突的另一申领一并置为
   `conflict_review` 并互挂冲突说明。
5. **自取 ↔ 邮寄**：`set_fulfillment(mode=...)`。切到邮寄会把旧自取码置为
   `superseded`（不能再交割）；承运揽收请求发出/已揽收后方式锁定，需走拦截退回。
6. **托付授权限定物品与方式**：`create_authorization(item_ids, modes, delegate?,
   pickup_point?)`。交割时逐项校验：授权有效、物品在 `item_ids`、`counter` 在
   `modes`、领取人身份、交割点。
7. **转运中禁止异地交割（授权变化也不行）**：`collect_confirmation()` 要求确认码
   `ready` + 请求点 = `pickup_point` + **`item.holder == site`**。物品在
   `shuttle-7`/`courier-a` 或别的中心时一律 `409 item_not_at_pickup_point`。
8. **错件暂停 + 事实保留 + 重发闸门**：`report_wrong_item()` 置 `dispatch_blocked`
   并开争议案件；`apply_stop_receipt()` 对 `{received:true, intercepted:false}`
   **不**放行；`record_carrier_fact()` 追加 `in_transit/arrived/.../returned`，
   只追加不覆盖。只有 `intercepted===true` 或 `returned===true` 才解除闸门
   （事实到达即自动解除，`allow-redispatch` 可再落人工审计）；此前建包裹会得到
   `409 redispatch_blocked`。
9. **迟补捡拾卡 / 两件并一件**：`record_tag_correction()` 保留原标签链与原记录，
   追加不可变更正并可把包裹“实际内件”关联到另一件；`split_merged_record()` 正式
   拆分，原记录标记 `corrected_merged` 且 `split_into=[...]`，历史一条不删。
   `trace(tag=..., item_id=...)` 返回标签链、更正、 lineage 以及**每个实际件**的
   保管链 / 包裹 / 申领 / 当前责任方。
10. **失主回执三桶**：`GET /api/receipts/{receipt_code_or_claim_id}` 的 `bucket`
    为 `pickup_available`（可取）/ `pending_review`（待复核）/ `shipping`
    （托运去向），另有 `pickup_preparing`、`completed`、`closed`；附中文
    `bucket_zh`、交割码或承运包裹/去向/事实。
11. **值班责任查询**：`GET /api/duty/items/{id}/responsibility` 给出
    `responsible_now`（承运中则为 carrier + 包裹 + 最新状态/事实）、未结案件与
    更正关联各件的责任方。
12. **下一批活动登记不被争议阻塞**：`create_batch()` + `register_item(batch_id=...)`，
    争议只锁相关物品的批准/交割/重发，不设全局锁。

## 主要 HTTP 接口

```text
批次/物品
  POST /api/batches                         {"id":"batch-2","name":"..."}
  GET  /api/batches
  POST /api/items                           登记 {id?,public,secret,site,tag?,batch_id?}
  GET  /api/items?batch_id=                 公开清单（无 secret）
  GET  /api/items/{id}[?view=internal]
  GET  /api/match?q=灰色布包&location=东门   失主按概况/大概位置找相似公开件
  POST /api/items/{id}/move                 保管移送 {to,from?,minute?}
  POST /api/tags/{tag}/move                 按标签移送（fixture custody 消息）

申领/核验
  POST /api/claims                          {id?,actor,candidates[],evidence,...}
  GET  /api/claims[?status=&item_id=]       核验视角
  GET  /api/claims/{id}/comparison          证据 vs 各候选 secret 比较
  GET  /api/verification/board?item_id=      多申领冲突线索并排比较板
  POST /api/claims/{id}/approve             {item_id,reason?}
  POST /api/claims/{id}/request-info        {questions}
  POST /api/claims/{id}/conflict            {reason,conflicting_claim_id?}
  POST /api/claims/{id}/reject              {reason}
  POST /api/claims/{id}/supplement          {text}
  POST /api/claims/{id}/fulfillment         {mode:counter|courier,at?,address?}

授权/交割
  POST /api/authorizations                  {grantor?,claim_id?,delegate?,item_ids,modes}
  GET  /api/authorizations/{id}
  POST /api/authorizations/{id}/revoke
  GET  /api/sites/{site}/confirmations      拾获点交割清单（无核验细节）
  GET  /api/handovers/{code}
  POST /api/handovers/{code}/collect        {site,collector?,authorization_id?}

寄送/拦截
  POST /api/shipments                       {id?,claim_id|item_id,carrier,destination}
  GET  /api/shipments/{id}
  POST /api/shipments/{id}/collect          对接网关 collect-parcel；或 body {"receipt":{...}}
  POST /api/shipments/{id}/stop             对接网关 stop-parcel；或 body {"receipt":{...}}
  POST /api/shipments/{id}/wrong-item       {reporter,note?,minute?}
  POST /api/shipments/{id}/facts            {kind:in_transit|arrived|delivered|intercepted|returned,...}
  POST /api/shipments/{id}/allow-redispatch

更正/追踪/值班/回执
  POST /api/corrections/tag                 {tag,correction,actual_item_id,shipment_id?}
  POST /api/items/{id}/split                {actual_items:[{item_id?|public,secret,site}...]}
  GET  /api/trace?tag=tag-11 或 &item_id=thing-11
  GET  /api/duty/items/{id}/responsibility
  GET  /api/duty/cases?open=1
  GET  /api/receipts/{code}

联调播种
  POST /api/admin/seed-fixtures
  POST /api/admin/replay                    幂等：按 cursor 回放 events.ndjson
```

错误统一为 `{"error":"<code>","message":"...","details":{...}}`，常见状态：
`404 not_found/receipt_not_found`、`409 item_already_has_approved_claim /
item_not_at_pickup_point / fulfillment_locked_in_transit / redispatch_blocked /
shipment_already_active`、`403 forbidden_role / authorization_*`、`422 ...`。

## 与合成台账的完整故事线（`python3 scenario.py`）

1. 播种 `thing-11`（竹片扣两枚，site-east，tag-11）、`thing-12`（木扣与绿布签，hub-west）
   与 `claim-1 guest-u`、`claim-2 guest-v`。
2. 回放消息：tag-11 `site-east→shuttle-7`；claim-1 先要求 hub-west 自取，再改邮寄并给
   授权 `a-8`；guest-u 报告 `different_item`（先暂存，建单揽收后按 minute=25 补放）；
   迟补捡拾卡 `tag-11 attached_to_other_package, actual_item=thing-12`。
3. 核验比较把 claim-1 指向 thing-11，批准 claim-1→thing-11、claim-2→thing-12；
   第三个申领同件批准被 `409` 拒绝。
4. 建 `parcel-7` / `courier-a` 并调 `collect-parcel`：回执桩对该操作首次**断连丢回复**，
   `ReceiptClient` 用同一 `reference` 经 `GET /v1/receipts/<ref>` 找回归执
   `{picked:true,holder:courier-a}`，不会产生第二个 reference 或重复揽收。
5. `stop-parcel` 回执 `{received:true,intercepted:false}`：暂停标记保留，但重发闸门
   仍关闭，`allow-redispatch` 返回 `409 redispatch_blocked`；随后追加的在途/已到事实
   一直保留。
6. 捡拾卡更正把 parcel-7 实际内件标为 thing-12；经办人再据实物核对把 thing-11 落回
   hub-west（追加，不抹掉误记的承运链）。`trace tag=tag-11` 同时给出 thing-11/12 去向；
   值班查询：thing-12 当前责任方 `courier-a`，thing-11 当前责任方 `hub-west`。
7. 补授权 `auth-v-mom` 让家人代 claim-2 取 thing-12，仍因实物在 courier 处而被
   `item_not_at_pickup_point` 拒绝。
8. 承运商给出真正的 `returned:true` 后闸门解除，可建 `parcel-7b` 补寄；下一批活动
   `batch-next-am` 的登记、批准、正常交割全程不受争议影响。

## 代码结构

```text
app.py                     HTTP 启动入口（参数 / PORT / --gateway / --state-file）
main.py / backend.py       常见命名的兼容入口
scenario.py                自启回执桩的端到端验收剧本
start.sh                   一键启动（可选 --with-gateway）
lostfound/
  service.py               LostFoundService：状态机、全部业务不变量、RLock 事务
  receipts.py              ReceiptClient（丢回复恢复/幂等重试）+ GatewayOrchestrator
  replay.py                fixtures 台账播种 + events.ndjson 按 cursor 幂等回放
  server.py                ThreadingHTTPServer JSON/HTTP 适配与角色投影
  golden.py                与 fixture 一致的可执行验收剧本
test_fixture_gateway.py    原回执桩测试（保持通过）
test_lostfound_service.py  领域规则 + 8 线程并发批准 + 持久化
test_lostfound_http.py     HTTP 路由 / 状态码 / 视图隔离
test_lostfound_scenario.py 真实 FixtureGateway 丢回复 + 幂等引用测试
fixtures/                  registers.json / events.ndjson / receipts.json
fixture_gateway.py         合作方回执模拟网关
```

---

## 附：本地联调回执网关（原有协议）

`fixtures/registers.json` 提供演练台账，`fixtures/events.ndjson` 提供各端送达的独立
消息，`fixtures/receipts.json` 提供合作方模拟回执。事件游标为送达顺序；业务发生时点
以消息内容中的 `minute` 为准。整套资料均为合成数据。

```sh
python3 -m unittest -v
python3 fixture_gateway.py --port 8765
```

`GET /v1/registers` 返回台账。用 `GET /v1/events?after=0&limit=50` 读取一页消息，后续页
将上一页的 `next_cursor` 作为 `after`。每条消息有 `cursor`、`source`、`minute` 及原业务
记录 `payload`。

对端发送协议为 `POST /v1/receipts`，正文提供 `reference`、`operation`、`recipient`，
三个字段均为字符串。需要配对的操作与接收方见回执示例文件。返回对象含 `reference` 和对端
`receipt`。若条目设置 `lost_reply`，首次调用被记录后连接断开；本后端的 `ReceiptClient`
会用同一 reference 通过 `GET /v1/receipts/<reference>` 恢复。相同编号和内容可重试，编号
被另一个操作使用时返回 `409`。

联调进程运行期间保存回执记录。需要试读其他台账、消息与回执时，可通过 `--fixtures` 指向
另一组同名资料文件。合作方只返回模拟事实，业务办理功能由本后端负责。
