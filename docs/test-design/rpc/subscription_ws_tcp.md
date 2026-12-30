# CKB RPC 实时订阅模块（`Subscription`: `subscribe` / `unsubscribe` — WS / TCP × 6 Topic 含 `log`）源码级黑盒测试分析文档

> **用例定位**：原子点末列列出实际 pytest 节点、参数及关键断言；同一行的各个分支共同验证该点。[读取与校验](../verify-ckb-py.md#case-links)。存量审计和 FG 规划不是当前用例清单。

> **文档性质**：终版组合接口黑盒测试分析卡（`docs/test-design/rpc/subscription_ws_tcp.md`），对应 `gpBlockchain/ckb-py-integration-test` Issue `#60`（`[5.A][Analysis]`；Parent: `#19`），严格对齐 [`docs/test-design/methodology.md`](../methodology.md) 标准 7 模块结构与已合入样板卡 [`get_transaction.md`](./get_transaction.md)、[`send_transaction.md`](./send_transaction.md)、[`chain_miner_and_mutators.md`](./chain_miner_and_mutators.md)。  
> **覆盖接口（2 个 JSON-RPC 方法 × 6 个 Topic × 3 种传输通道）**：
> - **`Subscription` 模块注册方法（2 个）**：`subscribe(topic)`、`unsubscribe(id)`（由单个 `#[rpc(pub_sub(notify = "subscribe", unsubscribe = "unsubscribe"))]` 宏展开注册）
> - **全部 6 个 Topic（`util/jsonrpc-types/src/subscription.rs`）**：`new_tip_header`、`new_tip_block`、`new_transaction`、`proposed_transaction`、`rejected_transaction`、**`log`（存量 0 覆盖专项）**
> - **3 种传输通道边界**：HTTP POST（`rpc.listen_address` 与 `rpc.ws_listen_address` 的 POST 路由）、WebSocket（`rpc.ws_listen_address` GET Upgrade）、行分隔 TCP（`rpc.tcp_listen_address` `LinesCodec`）
> **分析日期**：2026-12-23  
> **所属状态域**：**域 5（实时订阅域 `SUB`）**（顶层域总图见 [`docs/test-design/domains/subscription.md`](../domains/subscription.md)；强联动域 1 `CHAIN`、域 2 `POOL` 与 `Debug` 日志热更新）  
> **挂钩跨接口不变量**：`INV-SUB-01`、`INV-SUB-02`、`INV-SUB-03`、`INV-SUB-04`、`INV-SUB-05`、`INV-SUB-06`、`INV-CHAIN-01`、`INV-CHAIN-02`、`INV-POOL-02`、`INV-POOL-03`、`INV-POOL-05`  
> **挂钩黄金闭环**：`E2E-01`、`E2E-02`、`E2E-03`、`E2E-04`、`E2E-05`  
> **严格溯源**：全文全部模块开关、传输层分叉、`subscription_id` 编码、双重 JSON 序列化、6 Topic 触发/静默边界、`log` 过滤规则、背压/Lag 机制与配置项均直接逐行核验自冻结源码基线 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a`、`jsonrpc-utils 0.6.0`、`jsonrpc-utils-macros 0.3.0` 与目标测试仓库真实文件。

---

## 1. 接口契约与源码基线

### 1.1 源码与测试仓库基线

| 仓库 / 依赖来源 | 分支 / 标签 / 版本 | Commit SHA / 校验 | 用途与核验范围 |
| --- | --- | --- | --- |
| `nervosnetwork/ckb`（公开基线） | `develop`（`v0.211.0` 主干） | `81a97850650efb68620ae9796b52d5b3c56fd60a` | `rpc/src/module/subscription.rs`、`rpc/src/server.rs`、`rpc/src/service_builder.rs`、`notify/src/lib.rs`、`util/jsonrpc-types/src/subscription.rs`、`util/app-config/src/configs/{rpc,notify}.rs`、`util/logger-service/src/lib.rs`、`chain/src/verify.rs`、`tx-pool/src/{pool,process,callback}.rs`、`shared/src/shared_builder.rs`、`rpc/src/module/debug.rs` |
| `jsonrpc-utils` / `jsonrpc-utils-macros` | `0.6.0` / `0.3.0` | `Cargo.lock:4037-4062` | `pub_sub.rs`（`Session` / `generate_id` / `PublishMsg` / `add_pub_sub`）、`stream.rs`（`StreamServerConfig` / `serve_stream_sink`）、`axum_utils.rs`（`handle_jsonrpc_ws`）、宏展开代码生成 |
| `nervosnetwork/ckb-py-integration-test`（存量起点基线） | `0.211.0` | `64c34a248d2e5559f2cd06260df44e1ee9725efb` | 存量 `test_cases/replace_rpc/`、`test_cases/ws/`、`framework/test_node.py`、`framework/rpc.py` 审计基线 |
| `gpBlockchain/ckb-py-integration-test`（当前落仓基线） | `rewrite/blackbox-v2` | `70bf536` | 统一方法论、域 2 `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py` 中 `TcpJsonRpcClient`/`WsJsonRpcClient` 与交叉订阅校验核验基线 |

> **注**：下文未特别标注仓库的源码路径均指 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a`；标注 `jsonrpc-utils 0.6.0` / `jsonrpc-utils-macros 0.3.0` 的路径均核验自其精确锁定版本。

---

### 1.2 RPC 模块归属、开关、传输层与五大核心源码纠偏

> **【五大颠覆性源码纠偏（必须作为黑盒断言真值，严禁沿用过时文档或直觉）】**
> 1. **`Subscription` 模块禁用时返回 `-32601 Method not found`，绝不返回 `-4 RPCModuleIsDisabled`！**  
>    与其他 9 个使用 `set_rpc_module_methods!` 宏注册禁用占位方法的模块不同，`ServiceBuilder::enable_subscription`（`rpc/src/service_builder.rs:253-263`）仅有 `if self.config.subscription_enable() { ... }` 而**无 `else { self.update_disabled_methods("Subscription", meta_io); }` 分支**！当 `rpc.modules` 不含 `"Subscription"`（注意 `resource/ckb.toml:187` 的 `integration` 模板默认**不含** `"Subscription"`）时，任何通道调用 `subscribe`/`unsubscribe` 均返 **`-32601`**！
> 2. **HTTP POST 调用 `subscribe` 与 `unsubscribe` 存在严重非对称！**  
>    HTTP handler（`rpc/src/server.rs:258,287`）传入 `T::default()` 即 `Option::<Session>::None`：
>    - `subscribe`（`jsonrpc-utils 0.6.0/src/pub_sub.rs:156`）**先检 `session.ok_or_else(Error::method_not_found)?`，早于 `params.parse()`** → HTTP POST 调用 `subscribe` 无论参数是否合法，**一律短路返 `-32601`**！
>    - `unsubscribe`（`pub_sub.rs:201-206`）**先执行 `let (id,): (String,) = params.parse()?;`，再检 `if let Some(session) = session`** → HTTP POST 传合法单 string（哪怕是活跃 WS/TCP 的 `sub_id`）**不报错而返回 `{"result": false}`**；传非 string/缺参/多参则先报 **`-32602`**！
> 3. **`subscription_id` 格式与 `params.result` 编码均与官方文档矛盾！**  
>    - `subscription_id`（`pub_sub.rs:25-31`）是 `rand::random::<[u8; 16]>()` 生成的 **`"0x"` + 32 位随机小写 hex（固定 34 字符，`^0x[0-9a-f]{32}$`）**，绝非 `rpc/README.md:5178-5182` 所写的 `"0x0"` 或数字 `0`！
>    - 推送载荷（`rpc/src/module/subscription.rs:206-207` + `pub_sub.rs:46-59,223`）经 `serde_json::to_string(&msg)` 后又传给 `PublishMsg::result(&json_string)` 再次序列化为 JSON 字符串——因此 **`params.result` 恒为双重编码的 JSON String（`"{\"version\":...}"`），绝非 `rpc/README.md:5222` 所示的 JSON Object**！客户端必须二次 `json.loads`！
> 4. **第 6 个 Topic 名称是 `"log"`（单数），绝非注释中的 `"logs"`！**  
>    `util/jsonrpc-types/src/subscription.rs:4-19` 定义 `#[serde(rename_all = "snake_case")] pub enum Topic { ..., Log }` → 仅接受 `"log"`；`rpc/src/module/subscription.rs:63` 与 `rpc/README.md:5207` 的 `logs` 属拼写错误，传入 `"logs"` 必返 `-32602`！
> 5. **多块 Reorg 跳过中间分叉块推送 + TCP 双重 JSON 膨胀触发 >2 MiB 客户端解码器溢出风险！**
>    - `chain/src/verify.rs:332-409` 仅在 `new_best_block == true` 时调用 `notify_new_block(block)`：多块分叉重组中，总难度尚未反超旧主链的中间新分叉块走 `else`（侧链分支）不推送，仅最终反超的新 tip 块推送 1 次；
>    - `rpc/src/server.rs:165,182-188` 对 TCP `FramedRead` 与 `FramedWrite` 均构造 `LinesCodec::new_with_max_length(2 * 1024 * 1024)`；真节点实测 `285-tx`、`586,316 B` 满块经 hex 2× 膨胀再叠加双重 JSON `\"` 转义后 `new_tip_block` 推送行达 **`2,172,126 B`（> 2 MiB = `2,097,152 B`）**。实证 `tokio_util::codec::LinesCodec::encode` 忽略 `max_length`、仅 `Decoder::decode` 拦截入站 >2 MiB（`SUB-SC-05`），故服务端照常写出 >2 MiB 行，对所有遵循 2 MiB 行上限的下游 TCP 客户端解码器构成溢出断连风险！

| RPC 方法名 | 所属 `rpc.modules` | 源码定义与宏展开位置 | 默认 `ckb.toml` 是否启用 | 读写属性 | HTTP POST 行为 | WebSocket (`ws_listen_address`) | TCP (`tcp_listen_address`) |
| --- | --- | --- | --- | :---: | --- | --- | --- |
| **`subscribe`** | **`Subscription`** | `rpc/src/module/subscription.rs:189-190,214-239`；`jsonrpc-utils 0.6.0/src/pub_sub.rs:149-195` | 默认/`dev` 启用；`integration` 模板**未启用**（`resource/ckb.toml:185-187`） | `Stream`（注册双工推送） | **恒返 `-32601`**（先判 `session == None`，早于参数解析） | 支持（`channel_size=8, pipeline_size=4, keep_alive=true` 19s Ping / 60s Idle Close） | 支持（`LinesCodec` 入站 2 MiB 上限 / 出站不限长，`channel_size=4, pipeline_size=4, keep_alive=false`） |
| **`unsubscribe`** | **`Subscription`** | `rpc/src/module/subscription.rs:189`；`jsonrpc-utils 0.6.0/src/pub_sub.rs:196-217` | 同上（随 `subscribe` 同步注册/缺席） | `Stream`（注销会话订阅） | 合法单 string 参返 **`false`**；非法参数返 **`-32602`** | 支持（仅同 `session_id` 活跃 `sub_id` 返 `true`，其余合法 string 返 `false`） | 支持（同 WS） |

- **端口监听与配置陷阱**：
  - `rpc.ws_listen_address`（`Option<String>`，默认 `None`，`util/app-config/src/configs/rpc.rs:38-39`）：启用后复用了 `RpcServer::start_server(..., enable_websocket=true)`（`rpc/src/server.rs:70-78,97-154`），因此**同时监听 HTTP POST JSON-RPC（含 `rpc_batch_limit` 与 Axum 2 MiB Body 限制）、`GET /ping`（返回 `200 "pong"`）以及 `GET /` / `GET /{*path}` WebSocket Upgrade**。
  - `rpc.tcp_listen_address`（`Option<String>`，默认 `None`，`configs/rpc.rs:33-34`）：启用后运行行分隔 JSON-RPC 2.0 TCP 服务（`server.rs:80-88,156-202`），不支持 HTTP 或 WebSocket 升级。
  - **绑定失败静默吞错**：`listen_address` 绑定失败 `.unwrap()` 直接崩溃；`ws_listen_address` 与 `tcp_listen_address` 经 `local_addr.ok()` 静默吞错（`server.rs:75,85`），节点继续运行但对应端口无监听。
  - **Batch 限流不对称**：`rpc.rpc_batch_limit` 仅在 HTTP `handle_jsonrpc`（`server.rs:275-282`）校验；WS 与 TCP 经 `jsonrpc-utils 0.6.0/src/stream.rs:151-154` 直接调用 `rpc.handle_request`，**完全不受 `rpc_batch_limit` 限制**。
  - **废弃开关**：两方法均无 `deprecated.` 前缀，`rpc.enable_deprecated_rpc` 无拦截影响。

---

### 1.3 底层完整调用链与事件扇出管线

```text
[入站传输层 -> 会话建立 -> 方法分发]
1. HTTP POST (listen_address 或 ws_listen_address POST):
   rpc/src/server.rs:218-299 handle_jsonrpc<Option<Session>>
     ├─ Axum DefaultBodyLimit = 2 MiB -> 413 Payload Too Large (rpc.max_request_body_size 未挂载)
     ├─ 非 UTF-8 / 畸形 JSON -> -32700 Parse error
     ├─ Batch: calls.len() > JSONRPC_BATCH_LIMIT -> -32602 Invalid params
     └─ io.handle_call(call, None)  [Session = None!]
          ├─ Subscription 未启用 -> 未注册方法 -> -32601 Method not found (绝非 -4!)
          ├─ subscribe(...)      -> pub_sub.rs:156 session.ok_or_else(method_not_found)? -> -32601 (早于 params.parse!)
          └─ unsubscribe(...)    -> pub_sub.rs:201 params.parse::<(String,)>()? (-32602) -> L205 session=None -> Ok(false)

2. WebSocket (ws_listen_address GET Upgrade):
   rpc/src/server.rs:103-113 -> jsonrpc-utils/src/axum_utils.rs:51-77 handle_jsonrpc_ws
     ├─ StreamServerConfig: channel_size=8, pipeline_size=4, keep_alive=true (ping=19s, dead_timer=60s), shutdown=exit_rx
     ├─ 读端 filter_map: Message::Text -> Str, Message::Pong -> Pong; Binary/Ping/Close(non-err) -> None (忽略)
     └─ serve_stream_sink (stream.rs:123-202): 分配全局递增 AtomicU64 session.id + mpsc::channel(8)
          ├─ result_stream = stream.map(|msg| rpc.handle_request(&msg, Some(session))).buffer_unordered(4)  [绕过 rpc_batch_limit!]
          └─ tokio::select! { biased; RPC响应优先写 sink; 次之 rx.recv() 推送订阅帧; 次之 19s Ping / 60s dead_timer / shutdown }

3. 行分隔 TCP (tcp_listen_address):
   rpc/src/server.rs:156-202 start_tcp_server
     ├─ LinesCodec::new_with_max_length(2 * 1024 * 1024)  [仅 Decoder::decode 拦截入站 >2 MiB 断连；Encoder::encode 忽略 max_length]
     ├─ StreamServerConfig: channel_size=4, pipeline_size=4, keep_alive=false (永不发心跳/无空闲断开), shutdown=exit_rx
     └─ serve_stream_sink (同 WS，分配独立 session.id + mpsc::channel(4)，绕过 rpc_batch_limit)

[Pub/Sub 注册与退订生命周期 (jsonrpc-utils 0.6.0/src/pub_sub.rs:139-231)]
• subscribe(params, Some(session)):
    1. id = generate_id() -> "0x" + hex::encode(rand::random::<[u8; 16]>()) [固定 34 字节小写随机 hex]
    2. pubsub.subscribe(params): 宏生成 let (topic,): (Topic,) = params.parse()?; (-32602)
    3. SubscriptionRpcImpl::subscribe(topic) (subscription.rs:214-239):
         rx = <topic_sender>.subscribe()  [broadcast::channel(NOTIFY_CHANNEL_SIZE = 128)]
         async_stream: Ok(msg) => yield msg; Err(RecvError::Lagged(cnt)) => error!(...) 继续循环; Err(Closed) => break
    4. tokio::spawn 转发任务:
         tokio::select! { biased;
           Some(msg) = stream.next() => format_msg(&id, "\"subscribe\"", msg) -> session.raw_tx.send(msg).await (Err=>break)
           _ = session.raw_tx.closed() => break  [客户端断连自动清理!]
         } -> subscriptions.lock().remove(&(session.id, id))
    5. subscriptions.insert((session.id, id.clone()), handle) -> Ok(Value::String(id))
• unsubscribe(params, Some(session)):
    1. let (id,): (String,) = params.parse()?; (-32602)
    2. subscriptions.lock().remove(&(session.id, id)): 命中 => handle.abort(), Ok(true); 未命中 => Ok(false)

[上游 5 路事件源 -> NotifyService (notify/src/lib.rs) -> SubscriptionRpcImpl (subscription.rs:260-321)]
  (A) chain/src/verify.rs:400-402 (仅 new_best_block==true; 侧链/重复块/truncate 均不触发!)
        -> NotifyController::notify_new_block(block) [mpsc(128) .send().await]
        -> NotifyService::handle_notify_new_block [mpsc(128) .send().await + new_block_notify_script]
        -> SubscriptionRpcImpl select! 同步顺序发送:
             ① publiser_send!(HeaderView, block.header(), new_tip_header_sender)
             ② publiser_send!(BlockView, block, new_tip_block_sender)
  (B) tx-pool/src/process.rs:1039-1040 (_submit_entry Fresh|Gap, 含 readd_detached_tx / process_orphan_tx)
        -> callbacks.call_pending -> shared_builder.rs:559-566 -> notify_new_transaction [mpsc(128), send_timeout(300ms)]
        -> publiser_send!(PoolTransactionEntry, tx_entry, new_transaction_sender)
  (C) tx-pool/src/process.rs:1041 (预提案直入 Proposed) & 1100 (_update_tx_pool_for_reorg 仅 mine_mode==true)
        -> callbacks.call_proposed -> shared_builder.rs:569-573 -> notify_proposed_transaction [mpsc(128), send_timeout(300ms)]
        -> publiser_send!(PoolTransactionEntry, tx_entry, proposed_transaction_sender)
  (D) 7 处 callbacks.call_reject (pool.rs:246,262,283,320; process.rs:152,237,1098,1112):
        RBF替换/链上双花/Reorg header_dep失效/Expiry/Full/Invalidated/Proposed-Gap重验失败
        (⚠️ send_transaction 同步直接拒收 / remove_transaction / clear_tx_pool / Reorg 冲突静默丢弃均不走此处!)
        -> shared_builder.rs:576-601 (先写 recent_reject 再 notify_reject_transaction) [mpsc(128), send_timeout(300ms)]
        -> publiser_send!((PoolTransactionEntry, PoolTransactionReject), ..., new_reject_transaction_sender)
  (E) ckb-bin/src/subcommand/run.rs:36-40 注入 NotifyController -> util/logger-service/src/lib.rs:220-228
        LogWriter 线程: 仅当 is_match == true (匹配主 logger filter; 与 extra_logger 严格隔离; 与 stdout/file/color 独立)
        -> notifier.notify_log(LogEntry { level, message: original_message, date, target }) [全程 try_send 非阻塞丢弃!]
        -> convert_log_entry -> publiser_send!(ckb_jsonrpc_types::LogEntry, ..., log_sender)
```

---

### 1.4 完整入参契约表

| RPC 方法 | 参数序号 | 参数名 | Rust 源码类型 | 必填性 | Serde / 解析规则与合法值集合 |
| --- | :-: | --- | --- | :-: | --- |
| **`subscribe`** | 0 | `topic` | `ckb_jsonrpc_types::Topic`（`util/jsonrpc-types/src/subscription.rs:6-19`） | **必填**（无 `Option`） | `params.parse::<(Topic,)>()`（仅接受单元素 JSON Array）；`#[serde(rename_all = "snake_case")]`，精确 6 变体：`"new_tip_header"`、`"new_tip_block"`、`"new_transaction"`、`"proposed_transaction"`、`"rejected_transaction"`、`"log"` |
| **`unsubscribe`** | 0 | `id` | `String`（`jsonrpc-utils 0.6.0/src/pub_sub.rs:201`） | **必填**（无 `Option`） | `params.parse::<(String,)>()`（仅接受单元素 JSON Array，元素必须为 JSON `string`）；**不校验 hex 格式**，直接作为 HashMap 键 `(session_id, id)` 精确比对 |

---

### 1.5 完整出参与推送帧 Schema 表

#### （1）RPC 直接响应 Schema

| RPC 方法 | 成功返回 Rust 类型 | JSON 线编码契约 | 典型失败错误码 |
| --- | --- | --- | --- |
| **`subscribe`** | `String`（`pub_sub.rs:192`） | `"0x"` + 32 位小写随机十六进制字符（总长固定 34，正则 `^0x[0-9a-f]{32}$`） | `-32601`（模块禁用或 HTTP 无 Session）；`-32602`（参数个数/结构/枚举非法）；`-32700`（畸形 JSON） |
| **`unsubscribe`** | `bool`（`pub_sub.rs:205,214`） | `true`（仅同连接命中活跃 `sub_id`）或 `false`（重复退订 / 不存在 ID / 跨连接 ID / HTTP 无 Session） | `-32601`（模块禁用）；`-32602`（参数个数/结构/非 string 类型）；`-32700`（畸形 JSON） |

#### （2）异步推送通知帧外层 Schema（全部 6 Topic 统一）

由 `jsonrpc-utils 0.6.0/src/pub_sub.rs:220-231` 拼接生成（JSON-RPC 2.0 Notification，**不含 `"id"` 键**）：

```json
{
  "jsonrpc": "2.0",
  "method": "subscribe",
  "params": {
    "subscription": "0x<32_lowercase_hex_chars>",
    "result": "<JSON-serialized string of Topic payload>"
  }
}
```

#### （3）6 个 Topic 解码后内层 Payload Schema（`json.loads(frame["params"]["result"])`）

| Topic 枚举值 | 源码 Rust 序列化类型 | 解码后 JSON 根类型与精确键集合 | 关键字段与可空性规则 | 独立 HTTP RPC 对账入口 |
| --- | --- | --- | --- | --- |
| **`"new_tip_header"`** | `ckb_jsonrpc_types::HeaderView`（`blockchain.rs:822-828`） | JSON Object，固定 **12 键**（`#[serde(flatten)]` 展平 `Header` + `hash`）：`version`, `compact_target`, `timestamp`, `number`, `epoch`, `parent_hash`, `transactions_root`, `proposals_hash`, `extra_hash`, `dao`, `nonce`, `hash` | 全键非空、无 `skip_serializing_if`；全为严格小写 `0x` hex | `get_header(hash)`、`get_header_by_number(number)`、`get_tip_header("0x1")` |
| **`"new_tip_block"`** | `ckb_jsonrpc_types::BlockView`（`blockchain.rs:1043-1062`） | JSON Object，4 必填键 + 1 条件键：`header` (`HeaderView`), `uncles` (`Vec<UncleBlockView>`), `transactions` (`Vec<TransactionView>`), `proposals` (`Vec<ProposalShortId>`), `extension` (`Option<JsonBytes>`) | `extension` 标注 `#[serde(default, skip_serializing_if = "Option::is_none")]`——为 `None` 时**缺键**，有值时为 `0x` 偶数位小写 hex | `get_block(hash, "0x2", false)`、`get_block_by_number(number, "0x2", false)` |
| **`"new_transaction"`** | `ckb_jsonrpc_types::PoolTransactionEntry`（`pool.rs:88-99`） | JSON Object，固定 **5 键**：`transaction` (`TransactionView`), `cycles` (`Uint64`), `size` (`Uint64`), `fee` (`Capacity`/`Uint64`), `timestamp` (`Uint64`, ms) | 全键非空、无 `skip_serializing_if`；`size == len(molecule_tx) + 4` | `get_raw_tx_pool(true).pending[h]`、`get_transaction(h, "0x2", false)`、`get_pool_tx_detail_info(h)` |
| **`"proposed_transaction"`** | `ckb_jsonrpc_types::PoolTransactionEntry`（`pool.rs:88-99`） | 同上，固定 **5 键**：`transaction`, `cycles`, `size`, `fee`, `timestamp` | 同上；`timestamp` 保持交易首次入池毫秒时间戳 | `get_raw_tx_pool(true).proposed[h]`、`get_transaction(h, "0x2", false)` |
| **`"rejected_transaction"`** | `(PoolTransactionEntry, PoolTransactionReject)`（`subscription.rs:304-306`, `pool.rs:294-332`） | JSON **2 元数组** `[entry, reject]`：`entry` 为固定 5 键 `PoolTransactionEntry`；`reject` 为固定 **2 键** `{"type": "<Variant>", "description": "<String>"}`（`#[serde(tag = "type", content = "description")]`） | `reject.type` 精确枚举（实际可能触发的 7 种池内回调变体：`RBFRejected` / `Resolve` / `Verification` / `Expiry` / `Full` / `Invalidated` / `Malformed`） | `get_transaction(h, "0x2", false).tx_status`（`status == "rejected"` 且 `json.loads(reason) == reject`） |
| **`"log"`** | `ckb_jsonrpc_types::LogEntry`（`subscription.rs:23-48`） | JSON Object，固定 **4 键**：`message` (`String`), `level` (`LogLevel`), `target` (`String`), `date` (`String`) | 无 `skip_serializing_if`；`level ∈ {"error","warn","info","debug","trace"}`；`date` 为 UTC `YYYY-MM-DD HH:MM:SS.mmm +00:00`；`message` 无 ANSI 颜色转义码 | 节点 `logs/run.log` 对应行与触发动作的链/RPC 状态 |

---

## 2. 入参逐字段边界分析表（维度 1：1-wise BVA + 协议帧 + 单错隔离）

严格套用 `docs/test-design/methodology.md` 2.1 节 CKB 7 类通用类型边界字典、单错隔离原则与跨层校验优先级，共 **24 个原子测试点**（`SUB-IN-01` ~ `SUB-IN-24`）。

### 2.1 协议层帧边界、HTTP 非对称与传输层入口（`SUB-IN-01` ~ `SUB-IN-06`）

| 原子 ID | 测试维度 / 场景 | 构造输入（单错隔离） | 精确预期结果与源码依据 | 优先级 | pytest 用例与参数 → 断言锚点 |
| :-: | --- | --- | --- | :-: | --- |
| `SUB-IN-01` | WS/TCP 畸形 JSON、非 UTF-8 与 WS 非文本帧 | ① WS 发畸形 JSON `"{bad"`、截断 JSON；② WS 发 `Message::Binary(b"...")` 与客户端 `Message::Ping`；③ TCP 发畸形 JSON 行 `"{bad\n"`、空行 `"\n"` 与非 UTF-8 字节 `b"\xff\xfe\n"` | ① WS 畸形 JSON 返 `-32700 Parse error` 且连接保持存活；② WS `Binary` 被 `axum_utils.rs:69` 静默忽略无回包、连接存活；③ TCP 畸形 JSON 返 `-32700` 连接存活，非 UTF-8 触发 `LinesCodec` 解码错并关闭该 TCP 连接（不影响其他连接） | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_01_malformed_json_non_utf8_and_ws_non_text_frames` → `assert_jsonrpc_error(-32700)` |
| `SUB-IN-02` | JSON-RPC 2.0 协议字段边界（`jsonrpc`/`method`/`id`） | 经 WS 与 TCP 分别发：① 缺 `method` / `jsonrpc="1.0"`；② 未知方法 `"sub_invalid"`；③ 无 `id` 的 Notification `{"jsonrpc":"2.0","method":"subscribe","params":["new_tip_header"]}`；④ `id` 分别为整数 `0`/`42`、字符串 `"req-1"`、`null` | ① 返 `-32600 Invalid Request`（`ServiceBuilder::new` 设 `Compatibility::V2`，`service_builder.rs:51`）；② 返 `-32601`；③ Notification 不回响应帧；④ 合法请求按原样回显对应类型的 `id` | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_02_jsonrpc2_protocol_field_boundaries` `[ws]` `[tcp]` → `assert_jsonrpc_error(-32600)` |
| `SUB-IN-03` | 三端口错误协议访问与 `/ping` 路由边界 | ① 向 `listen_address`（HTTP 端口）发 `GET /` 及 WebSocket Upgrade 握手；② 向 `ws_listen_address` 发无 Upgrade 头普通 `GET /` 与 `GET /ping`；③ 向 `tcp_listen_address` 发 HTTP `POST /` 报文与 WS Upgrade 握手 | ① HTTP 端口 `GET` / WS 握手返 `405 Method Not Allowed`（`"Used HTTP Method is not allowed. POST or OPTIONS is required"`，`server.rs:211-216`）；② WS 端口无 Upgrade `GET /` 返 `400/426`，`GET /ping` 返 `200 "pong"`（`server.rs:122,206-208`）；③ TCP 端口按行解析 HTTP 请求行返 `-32700` | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_03_three_port_wrong_protocol_and_ping_route` → `'POST or OPTIONS is required' in http_get.text` |
| `SUB-IN-04` | **HTTP POST 调用 `subscribe` 短路 `-32601`** | 分别向 `listen_address` 与 `ws_listen_address` 发 HTTP POST：① `subscribe(["new_tip_header"])`（合法）；② `subscribe(["log"])`；③ `subscribe(["invalid_topic"])`；④ `subscribe([])`；⑤ `subscribe([123])` | **全部 5 组一律返 JSON-RPC `-32601` (`Method not found`)**！证明 `pub_sub.rs:156` 在 `params.parse()` 之前先判 `session == None` 直接短路（`FIND-SUB-02`） | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_04_http_post_subscribe_short_circuits_method_not_found` `[valid_header_topic-http_port]` `[valid_header_topic-ws_port_http]` `[valid_log_topic-http_port]` `[valid_log_topic-ws_port_http]` `[invalid_topic_name-http_port]` `[invalid_topic_name-ws_port_http]` `[empty_params-http_port]` `[empty_params-ws_port_http]` `[non_string_param-http_port]` `[non_string_param-ws_port_http]` → `assert_jsonrpc_error(-32601)` |
| `SUB-IN-05` | **HTTP POST 调用 `unsubscribe` 非对称真值** | 先在 WS/TCP 建活订阅获 `sub_id_live`，再向 `listen_address` 与 `ws_listen_address` 发 HTTP POST：① `unsubscribe([sub_id_live])`；② `unsubscribe(["0x0"])`；③ `unsubscribe([])`；④ `unsubscribe([123])` | ①② 返 HTTP 200 **`{"jsonrpc":"2.0","result":false,"id":...}`**（**不报错**！且 WS/TCP 侧 `sub_id_live` 仍持续推送）；③④ 先在 `pub_sub.rs:201` 参数解析失败返 **`-32602`**（`FIND-SUB-02`） | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_05_http_post_unsubscribe_asymmetric_truth` `[ws]` `[tcp]` → `assert_jsonrpc_error(-32602)` |
| `SUB-IN-06` | WS / TCP 端口常规 RPC 复用与 Batch 帧基础合法性 | ① 在 `ws_listen_address` 用 HTTP POST 调 `get_tip_block_number` 与 `ping`；② 在已建立 WS/TCP 连接上交替发常规 RPC（`ping`/`get_tip_block_number`）与 `subscribe`/`unsubscribe`；③ 发合法 2 元素 Batch `[subscribe, ping]` | ① WS 端口 POST 正常返回与 HTTP 端口一致结果；② 同一 WS/TCP 连接可自由混跑常规 RPC 与订阅流；③ Batch 逐项返回 JSON 数组含合法 `sub_id` 与 `"pong"` | P1 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_06_ws_tcp_regular_rpc_multiplexing_and_batch` → `assert_jsonrpc_result(ws_http.call_full('ping', [])) == 'pong'` |

---

### 2.2 `subscribe(topic)` 入参边界（`SUB-IN-07` ~ `SUB-IN-16`）

| 原子 ID | 测试维度 / 参数边界 | 构造输入（经 WS 与 TCP 双通道验证） | 精确预期结果与源码依据 | 优先级 | pytest 用例与参数 → 断言锚点 |
| :-: | --- | --- | --- | :-: | --- |
| `SUB-IN-07` | 枚举合法全集（6 / 6 Topic 穷举） | 依次传入全部 6 个合法枚举：`"new_tip_header"`、`"new_tip_block"`、`"new_transaction"`、`"proposed_transaction"`、`"rejected_transaction"`、**`"log"`** | WS 与 TCP 全部 6 个均返回合法 `sub_id`（`^0x[0-9a-f]{32}$`），无一报错（`util/jsonrpc-types/src/subscription.rs:6-19`） | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_07_subscribe_all_six_valid_topics` `[ws]` `[tcp]` → `client.unsubscribe(sub_id) is True` |
| `SUB-IN-08` | 缺省 `params` 与空数组 `[]` | ① 省略 `"params"` 键（`Params::None`）；② `"params": []` | `params.parse::<(Topic,)>()` 失败 → WS/TCP 均返 **`-32602 Invalid params`**（`jsonrpc-utils-macros 0.3.0/src/lib.rs:357`） | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_08_subscribe_missing_and_empty_params` `[ws]` `[tcp]` → `assert_jsonrpc_error(-32602)` |
| `SUB-IN-09` | 多余位置参数（严格定长检验） | ① `["new_tip_header", "new_tip_block"]`；② `["new_tip_header", null]`；③ `["log", 1]` | `subscribe` 无尾部 `Option` 参数，走 `params.parse::<(Topic,)>()` 元组定长校验 → 全部返 **`-32602`**（区别于含 `Option` 的 RPC 静默忽略） | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_09_subscribe_extra_positional_params` `[params0-ws]` `[params0-tcp]` `[params1-ws]` `[params1-tcp]` `[params2-ws]` `[params2-tcp]` → `assert_jsonrpc_error(-32602)` |
| `SUB-IN-10` | `Params::Map` 命名对象传参 | ① `{"topic": "new_tip_header"}`；② `{"topic": "log"}`；③ `{}` | `jsonrpc_core::Params::parse` 对元组 `(Topic,)` 拒绝 `Params::Map` → 全部返 **`-32602`** | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_10_subscribe_params_map_rejected` `[params0-ws]` `[params0-tcp]` `[params1-ws]` `[params1-tcp]` `[params2-ws]` `[params2-tcp]` → `assert_jsonrpc_error(-32602)` |
| `SUB-IN-11` | **文档拼写陷阱 `"logs"` 与大小写变体** | ① **`"logs"`**（`subscription.rs:63` 与 `rpc/README.md:5207` 拼写错）；② `"NewTipHeader"`、`"NEW_TIP_HEADER"`、`"Log"`、`"LOG"`、`"New_Tip_Header"` | `#[serde(rename_all = "snake_case")]` 严格精确匹配 → 全部返 **`-32602`**，错误消息列出期望的 6 个小写 snake_case 变体（锁定 `FIND-SUB-06`） | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_11_subscribe_doc_typo_logs_and_case_variants` `[logs-ws]` `[logs-tcp]` `[NewTipHeader-ws]` `[NewTipHeader-tcp]` `[NEW_TIP_HEADER-ws]` `[NEW_TIP_HEADER-tcp]` `[Log-ws]` `[Log-tcp]` `[LOG-ws]` `[LOG-tcp]` `[New_Tip_Header-ws]` `[New_Tip_Header-tcp]` → `assert_jsonrpc_error(-32602)` |
| `SUB-IN-12` | 未知枚举、空串、连字符与前后空白 | `""`、`"unknown"`、`"new-tip-header"`、`" new_tip_header"`、`"new_tip_header "`、`"log\n"`、`"new_tip_header\t"` | 全部返 **`-32602`**，不得做 trim 或连字符归一化 | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_12_subscribe_unknown_empty_hyphen_and_whitespace` `[ws]` `[tcp]` → `assert_jsonrpc_error(-32602)` |
| `SUB-IN-13` | 非字符串 JSON 类型 | `[null]`、`[0]`、`[1]`、`[true]`、`[false]`、`[[]]`、`[{}]` | 全部返 **`-32602`**（`invalid type: ..., expected variant identifier`） | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_13_subscribe_non_string_json_types` `[None-ws]` `[None-tcp]` `[0-ws]` `[0-tcp]` `[1-ws]` `[1-tcp]` `[True-ws]` `[True-tcp]` `[False-ws]` `[False-tcp]` `[bad_value5-ws]` `[bad_value5-tcp]` `[bad_value6-ws]` `[bad_value6-tcp]` → `assert_jsonrpc_error(-32602)` |
| `SUB-IN-14` | 超长非法 `topic` 字符串（抗 DoS） | `["a" * 10_240]`、`["log" + "x" * 102_400]` | 快速返 **`-32602`**，无 OOM/延迟抖动，同一连接随后发 `subscribe(["new_tip_header"])` 正常成功 | P1 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_14_subscribe_oversized_topic_dos_resilience` `[ws]` `[tcp]` → `assert_jsonrpc_error(-32602)` |
| `SUB-IN-15` | 控制字符 / NUL / 非 ASCII Unicode 串 | `["log\u0000"]`、`["new_tip_header\r"]`、`["日志"]`、`["🚀"]` | 全部返 **`-32602`**，连接存活 | P1 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_15_subscribe_control_nul_and_unicode_chars` `[ws]` `[tcp]` → `assert_jsonrpc_error(-32602)` |
| `SUB-IN-16` | **`subscribe` 跨层校验优先级哨兵（`P` 链）** | 组合冲突输入：① HTTP POST + 非法参数 `[123]`；② WS 畸形 JSON + 非法方法名；③ WS 合法 JSON + `Params::Map` 内嵌非法 topic；④ WS 多参 `["bad_topic", "extra"]` | 严格锁定次序：模块禁用 `-32601`（见 `SUB-CFG-01`）> HTTP 无 Session `-32601` > JSON 解析 `-32700` > `Params` 形态/长度 `-32602` > `Topic` 枚举反序列化 `-32602` | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_16_subscribe_cross_layer_precedence_sentinel` → `assert_jsonrpc_error(-32601)` |

---

### 2.3 `unsubscribe(id)` 入参边界（`SUB-IN-17` ~ `SUB-IN-24`）

| 原子 ID | 测试维度 / 参数边界 | 构造输入（经 WS 与 TCP 双通道验证） | 精确预期结果与源码依据 | 优先级 | pytest 用例与参数 → 断言锚点 |
| :-: | --- | --- | --- | :-: | --- |
| `SUB-IN-17` | 合法 `String` 形态边界（含非 hex / 空串 / 边界 hex） | ① 活跃 `sub_id`；② `""`（空串）；③ `"0x0"`；④ `"0x"` + 32 个 `0`；⑤ `"0x"` + 32 个 `f`；⑥ `"not-a-hex-id"`；⑦ `"0x" + "a"*64` | `pub_sub.rs:201` 仅反序列化为 `String` 不做 hex 校验：① 返 **`true`**；②~⑦ 均**不报 `-32602`**，查表未命中统一返 **`false`** | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_17_unsubscribe_valid_string_shape_boundaries` `[ws]` `[tcp]` → `client.unsubscribe(active_id) is True` |
| `SUB-IN-18` | 缺省 `params` 与空数组 `[]` | ① 省略 `"params"` 键；② `"params": []` | `params.parse::<(String,)>()` 失败 → WS/TCP 均返 **`-32602`** | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_18_unsubscribe_missing_and_empty_params` `[ws]` `[tcp]` → `assert_jsonrpc_error(-32602)` |
| `SUB-IN-19` | 多余位置参数 | ① `[sub_id, "extra"]`；② `[sub_id, null]`；③ `["0x0", "0x1"]` | 严格定长单参元组 → 返 **`-32602`**，且已存在的活跃 `sub_id` **不被取消** | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_19_unsubscribe_extra_positional_params` `[ws]` `[tcp]` → `assert_jsonrpc_error(-32602)` |
| `SUB-IN-20` | `Params::Map` 命名对象传参 | ① `{"id": sub_id}`；② `{"subscription": sub_id}`；③ `{}` | 拒绝 `Params::Map` → 返 **`-32602`**，原活跃 `sub_id` **不被取消** | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_20_unsubscribe_params_map_rejected` `[ws]` `[tcp]` → `assert_jsonrpc_error(-32602)` |
| `SUB-IN-21` | **非字符串类型（锁定文档数字 `0` 历史误导）** | `[null]`、`[0]`（对照 `rpc/README.md:5180` 错例）、`[42]`、`[true]`、`[false]`、`[[]]`、`[{}]` | 全部返 **`-32602`**（`invalid type: ..., expected a string`），原活跃订阅不受影响 | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_21_unsubscribe_non_string_types_and_numeric_zero_regression` `[ws]` `[tcp]` → `assert_jsonrpc_error(-32602)` |
| `SUB-IN-22` | 超长字符串 `id`（抗 DoS） | `["0x" + "a" * 10_240]`、`["0x" + "b" * 102_400]` | 合法 `String` 查表未命中快速返 **`false`**，无 OOM/卡死，连接与既有活跃订阅完好 | P1 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_22_unsubscribe_oversized_id_dos_resilience` `[ws]` `[tcp]` → `client.unsubscribe(sub_id) is True` |
| `SUB-IN-23` | 真实活跃 `sub_id` 的大小写与空白变体 | 获取真实活跃 `sub_id`（小写 `0x...`），依次传：`[sub_id.upper()]`、`["0x" + sub_id[2:].upper()]`、`[" " + sub_id]`、`[sub_id + " "]`、`[sub_id[2:]]`（去 `0x`） | `HashMap<(u64, String), JoinHandle>` 逐字节精确键匹配 → 全部返 **`false`**，且原活跃 `sub_id` 仍继续接收推送 | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_23_unsubscribe_active_id_case_and_whitespace_variants` `[ws]` `[tcp]` → `client.unsubscribe(sub_id) is True` |
| `SUB-IN-24` | **`unsubscribe` 跨层校验优先级哨兵（`P` 链）** | 组合冲突输入：① HTTP POST + 非法参数 `[0]` / `[]`；② HTTP POST + 合法不存在串 `["nope"]`；③ WS 畸形 JSON；④ WS 多参 `[sub_id, 123]` | 严格锁定次序（与 `subscribe` 顺序相反！）：模块禁用 `-32601`（见 `SUB-CFG-01`）> JSON 解析 `-32700` > `params.parse::<(String,)>()` `-32602` > HTTP 无 Session 返 `false` > `(session_id, id)` 精确查表返 `true`/`false` | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_in_24_unsubscribe_cross_layer_precedence_sentinel` → `assert_jsonrpc_error(-32602)` |

---

## 3. 出参逐字段状态分析表、真值矩阵与独立 Oracle（维度 2）

共 **22 个原子测试点**（`SUB-OUT-01` ~ `SUB-OUT-22`）。

### 3.1 6 Topic × 节点事件源完整二维真值矩阵

> **读法**：`✓` = 必推送且与对应 HTTP RPC 逐字段一致；`✗` = 源码核实**严格静默不推送**；`△` = 条件触发（见表内标注）。

| 节点业务事件 / 触发动作 | `new_tip_header` | `new_tip_block` | `new_transaction` | `proposed_transaction` | `rejected_transaction` | `log`（主 filter 命中） | 源码精确依据 |
| --- | :-: | :-: | :-: | :-: | :-: | :-: | --- |
| 主链正常出块（`submit_block`/`generate_block`/`generate_block_with_template`/`process_block_without_verify` 推进 tip） | **`✓`** | **`✓`** | `✗` | `△`（若 `mine_mode` 且有池 tx 跨 `closest`） | `△`（若有池 tx 冲突/过期/满池） | **`✓`**（`info!("block: ...")`） | `chain/src/verify.rs:363,400-402`；`process.rs:1069-1121` |
| 提交侧链块 / 叔块（`new_best_block == false`） | **`✗`** | **`✗`** | `✗` | `✗` | `✗` | **`✓`**（`info!("[verify block] uncle: ...")`） | `chain/src/verify.rs:409-430` |
| 重复提交已确认主链块（`ext.verified == Some(true)`） | **`✗`** | **`✗`** | `✗` | `✗` | `✗` | `△`（debug 日志） | `chain/src/verify.rs:219-231` |
| `truncate(target_tip_hash)` 回滚主链 | **`✗`** | **`✗`** | `✗` | `✗` | `✗`（`clear_pool` 不调 `call_reject`） | `△` | `chain/src/verify.rs:867-907`；`process.rs:924-938` |
| 多块 Reorg（旧链 10 → 新分叉 11'、12'、13'） | **`△`**（仅推反超的 **13'**，跳过 11'、12'） | **`△`**（同左，仅推 **13'**） | **`△`**（回池有效 tx 经 `readd_detached_tx` 入 `Fresh`/`Gap`） | **`△`**（回池且在新提案窗口内 tx） | **`△`**（`header_dep` 失效 & 池内双花 tx；回滚冲突旧块 tx 静默**不推**） | **`✓`**（`[verify block] new best block`） | `chain/src/verify.rs:332-409`；`pool.rs:240-264`；`process.rs:885-922` |
| `send_transaction` 入 `Pending` / `Gap` | `✗` | `✗` | **`✓`** | **`✗`** | `✗` | `△`（debug） | `process.rs:1039-1040` |
| `send_transaction` 预提案 tx 直接入 `Proposed` | `✗` | `✗` | **`✗`** | **`✓`** | `✗` | `△`（debug） | `process.rs:1041` |
| `send_transaction` 同步直接拒收（低费率/脚本错/`512_001B`/`outputs_validator`/`Duplicated`） | `✗` | `✗` | **`✗`** | **`✗`** | **`✗`**（从未入池！） | `△` | `process.rs:406-431` |
| `test_tx_pool_accept` / `estimate_cycles`（预检零副作用） | `✗` | `✗` | **`✗`** | **`✗`** | **`✗`** | `△` | `process.rs:390-404` |
| RBF 成功替换池内交易及其后代链（含替换 `Proposed`） | `✗` | `✗` | **`✓`**（新 tx） | `△`（若新 tx 处提案窗口） | **`✓`**（旧 tx + 全子孙 `RBFRejected`） | `△`（debug） | `process.rs:142-143,225-238` |
| 满池 `max_tx_pool_size` 驱逐 / `expiry_hours=0` 过期 / `cell_ref_parents` 失效 | `✗` | `✗` | `△`（若新 tx 入池） | `✗` | **`✓`**（`Full` / `Expiry` / `Invalidated`） | `△`（debug） | `pool.rs:268-326`；`process.rs:147-153` |
| `remove_transaction` / `clear_tx_pool` | `✗` | `✗` | **`✗`** | **`✗`** | **`✗`**（不调 `call_reject`！） | `△` | `process.rs:445-460,924-938` |
| 孤儿交易入 `Orphan` → 随后补父交易触发 `process_orphan_tx` | `✗` | `✗` | 入孤儿 **`✗`**；补父唤醒 **`✓`** | `✗` | `✗` | `△` | `process.rs:877-883` |
| `Debug::update_main_logger` / `set_extra_logger` | `✗` | `✗` | `✗` | `✗` | `✗` | 主 filter 命中 **`✓`**；仅 extra 命中 **`✗`** | `util/logger-service/src/lib.rs:220-249,252-292` |

---

### 3.2 跨接口一致性 Oracle 清单（挂钩 `INV-SUB-01` ~ `INV-SUB-06`）

| 挂钩不变量 | 对账参与接口 | 独立真值 Oracle 断言规则 |
| :-: | --- | --- |
| **`INV-SUB-01`** | `subscribe(new_tip_header / new_tip_block / new_transaction / proposed_transaction / rejected_transaction)` ↔ `get_header` / `get_block` / `get_raw_tx_pool(true)` / `get_transaction` / `get_pool_tx_detail_info` | 解码后 `HeaderView == get_header(hash)`；`BlockView == get_block(hash, "0x2", false)`；`PoolTransactionEntry` 的 `transaction`/`cycles`/`size`/`fee`/`timestamp` 与 `get_raw_tx_pool(true)` & `get_transaction(h, "0x2", false)` 逐单位相等；`rejected_transaction` 二元组 `[entry, reject]` 中 `reject == json.loads(get_transaction(h).tx_status.reason)` |
| **`INV-SUB-02`** | `subscribe` 帧格式 + `new_tip_header` ↔ `new_tip_block` | 外层固定 3 键 `{"jsonrpc":"2.0","method":"subscribe","params":{"subscription":sub_id,"result":<str>}}`（无 `id`）；同块 `header` 与 `block.header` 1:1 严格一致；侧链/重复块/`truncate` 零推送 |
| **`INV-SUB-03`** | 同/跨连接 `subscribe` / `unsubscribe` / 断连 | `(session_id, sub_id)` 严格隔离；单连接多 Topic 与同 Topic 重复订阅各获独立 34 字符 `sub_id`；退订仅对本连接活跃 ID 返 `true` 且停止推送；重复/跨连接/不存在/HTTP 退订恒返 `false` |
| **`INV-SUB-04`** | WebSocket ↔ TCP ↔ HTTP 跨传输对照 | 正常负载（行长 < 2 MiB）下 WS 与 TCP 6 Topic 事件流与解码字段 100% 等价；精确锁定传输差异（HTTP `-32601`/`false`、TCP 2 MiB 行长上限与 `keep_alive=false`、WS 19s/60s `keep_alive=true`、WS/TCP 绕过 `rpc_batch_limit`） |
| **`INV-SUB-05`** | `subscribe("log")` ↔ `update_main_logger` / `set_extra_logger` / `[logger]` | 固定 4 键 `LogEntry`（`message`/`level`/`target`/`date` UTC 毫秒正则），`message` 无 ANSI 码；严格受主 filter 控制（支持热更新），与 `stdout`/`file`/`color` 独立，与 `extra_logger` 隔离 |
| **`INV-SUB-06`** | 慢消费者订阅连接 ↔ 并行健康连接 ↔ 节点业务接口 | 慢消费者超 `NOTIFY_CHANNEL_SIZE(128)` 仅触发自身 `Lagged` 跳帧恢复，不断连、不阻塞并行健康连接、不阻塞出块/入池/日志线程 |

---

### 3.3 出参逐字段原子测试点表（`SUB-OUT-01` ~ `SUB-OUT-22`）

| 原子 ID | 验证对象与维度 | 测试步骤与样本构造 | 精确预期结果与独立 Oracle | 挂钩不变量 | 优先级 | pytest 用例与参数 → 断言锚点 |
| :-: | --- | --- | --- | :-: | :-: | --- |
| `SUB-OUT-01` | `subscription_id` 格式、长度与随机唯一性 | 经 WS 与 TCP 分别连续调用 `subscribe(["new_tip_header"])` 各 5 次（共 10 次） | 每次返回 `str`，严格匹配 `^0x[0-9a-f]{32}$`（固定 34 字节小写 hex，非 `"0x0"` 递增）；10 个 ID 两两互不相等（`pub_sub.rs:25-31`） | `INV-SUB-02` | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_out_01_subscription_id_format_length_and_uniqueness` → `assert_subscription_id` |
| `SUB-OUT-02` | 推送帧外层 Schema 与双重 JSON 编码契约 | 触发任意 6 Topic 推送帧，检查原始 JSON 帧结构 | 顶层精确键集 `{"jsonrpc", "method", "params"}`（**无 `"id"`**），`jsonrpc == "2.0"`，`method == "subscribe"`；`params` 精确键集 `{"subscription", "result"}`；`params["subscription"] == sub_id`；**`isinstance(params["result"], str)`** 且 `json.loads(params["result"])` 成功（`subscription.rs:206-207`, `pub_sub.rs:223`） | `INV-SUB-02` | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_out_02_push_envelope_schema_and_double_json_contract` `[ws]` `[tcp]` → `set(raw_frame.keys()) == {'jsonrpc', 'method', 'params'}` |
| `SUB-OUT-03` | `unsubscribe` 返回值与副作用闭环 | WS 与 TCP 分别执行：① 订阅 `new_tip_header` → 挖块确认收到推送；② 首次 `unsubscribe([sub_id])`；③ 再挖块确认静默；④ 再次 `unsubscribe([sub_id])`；⑤ 再次 `subscribe(["new_tip_header"])` 获 `sub_id_2` → 挖块确认恢复推送 | ① 收到 1 条推送；② 返 `true`；③ 在超时窗口内无该 `sub_id` 推送；④ 返 `false`（不报错）；⑤ `sub_id_2 != sub_id` 且正常收到新块推送 | `INV-SUB-03` | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_out_03_unsubscribe_return_value_and_side_effect_loop` `[ws]` `[tcp]` → `client.unsubscribe(sub_id_2) is True` |
| `SUB-OUT-04` | `new_tip_header` 12 键 Schema 与线编码 | 订阅 `new_tip_header` 后挖 1 块，解码 `params.result` | 精确 12 键无漏键无多键：`version`/`compact_target`/`timestamp`/`number`/`epoch`/`nonce` 为合法小写 `Uint*`（无冗余前导零）；`parent_hash`/`transactions_root`/`proposals_hash`/`extra_hash`/`dao`/`hash` 为合法 66 字符小写 `H256` | `INV-SUB-01` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_header_and_block_1to1_schema_and_http_reconcile` → `_wait_and_reconcile` |
| `SUB-OUT-05` | `new_tip_header` ↔ HTTP RPC 逐字段强一致对账 | 连续挖 3 块（含普通块与含交易块），对每条 `new_tip_header` 推送立即回查 HTTP `get_header(h["hash"])`、`get_header_by_number(h["number"])` 与最后一块 `get_tip_header("0x1")` | 逐字段完全相等（`pushed_header == http_header`），高度严格递增 `tip+1, tip+2, tip+3`，`parent_hash` 链式衔接 | `INV-SUB-01`<br>`INV-CHAIN-01` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_header_and_block_1to1_schema_and_http_reconcile` → `client.get_tip_header('0x1') == last_hdr` |
| `SUB-OUT-06` | `new_tip_header` 静默边界（侧链 / 重复块 / `truncate`） | 订阅 `new_tip_header` 后依次执行：① `submit_block` 重复提交当前 tip 块；② `submit_block` 提交同高度侧链/叔块（`new_best_block=false`）；③ `truncate` 回退 1 块；④ 再 `generate_block` 产新块作为哨兵 | ①②③ 均严格零推送（哨兵块到达前收集队列为空）；④ 哨兵块精准推送 1 条 `new_tip_header`（`chain/src/verify.rs:219,409-430,867-907`） | `INV-SUB-02` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_header_and_block_silent_boundaries_and_process_without_verify` → `pair.expect_silent` + `_assert_header_block_push` |
| `SUB-OUT-07` | `new_tip_block` Schema 完整性与 `extension` 可选键行为 | 分别产出：① 空块（无 extension、仅 cellbase）；② 含普通交易、提案与合法 32B `extension` 的非空块 | ① 精确 4 键 `{"header","uncles","transactions","proposals"}`（`extension` 因 `skip_serializing_if = "Option::is_none"` **不存在**），`len(transactions) == 1`；② 精确 5 键含 `"extension"` 且与提交值逐字节相等，`transactions`/`proposals` 全字段线编码合法 | `INV-SUB-01` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_new_tip_block_empty_and_nonempty_with_extension_reconcile` → `set(pushed_ext.keys()) == {'header', 'uncles', 'transactions', 'proposals', 'extension'}` + `pushed_ext['extension'] == expected_ext` |
| `SUB-OUT-08` | `new_tip_block` ↔ HTTP `get_block` 强一致对账 | 对上述空块与含交易/提案/extension 非空块，将解码后的 `new_tip_block` 与 HTTP `get_block(hash, "0x2", false)` 及 `get_block_by_number(num, "0x2", false)` 逐字段比对 | `pushed_block == http_block` 100% 深度相等；且块内非 cellbase 交易与 `get_transaction(tx_hash, "0x2", false)` 及 `get_block(hash, "0x2", true).cycles` 对齐 | `INV-SUB-01`<br>`INV-CHAIN-02` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_new_tip_block_empty_and_nonempty_with_extension_reconcile` → `client.get_block_by_number(pushed_ext['header']['number'], '0x2', False) == pushed_ext` |
| `SUB-OUT-09` | 同块 `new_tip_header` ↔ `new_tip_block` 1:1 联动与顺序 | 单连接同时订阅 `new_tip_header` 与 `new_tip_block`，连续挖 3 块 | 每块严格各收 1 条 header 与 1 条 block，且 `pushed_header == pushed_block["header"]`；核验同一 `select!` 分支（`subscription.rs:293-295`）稳定无遗漏 | `INV-SUB-02` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_header_and_block_1to1_schema_and_http_reconcile` → `assert_header_block_pair` |
| `SUB-OUT-10` | `new_tip_block` 静默边界与 `process_block_without_verify` 触发 | 订阅 `new_tip_block` 依次执行：重复块、侧链块、`truncate`、`process_block_without_verify`（推进主链） | 前 3 者严格零推送；`process_block_without_verify` 推进主链时因经 `verify.rs:400-402` 正常推送 1 条 `new_tip_block` 且与 `get_block` 一致 | `INV-SUB-02` | P1 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_header_and_block_silent_boundaries_and_process_without_verify` → `pair.expect_silent` + `_assert_header_block_push` |
| `SUB-OUT-11` | `new_transaction` 5 键 Schema 与独立数学公式 Oracle | 订阅 `new_transaction`，提交精确计算 `fee` 与 `serialized_size_in_block` 的合法 secp256k1 交易，解码推送 | 固定 5 键 `{"transaction","cycles","size","fee","timestamp"}`；独立核验：`int(fee,16) == Σinputs - Σoutputs`、`int(size,16) == len(molecule_tx) + 4`、`cycles == estimate_cycles(tx).cycles`、`timestamp` 为合理毫秒 UTC | `INV-SUB-01` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_new_and_proposed_transaction_oracle_dual_paths_and_window_expiry` → `_wait_and_reconcile` |
| `SUB-OUT-12` | `new_transaction` ↔ Pool/Chain HTTP RPC 强一致对账 | 收到 `new_transaction` 推送后立即查询 `get_raw_tx_pool(true)`、`get_transaction(h, "0x2", false)`、`get_pool_tx_detail_info(h)` | `pushed.transaction == get_tx.transaction`；`pushed.cycles == raw.cycles == get_tx.cycles`；`pushed.size == raw.size`；`pushed.fee == raw.fee == get_tx.fee`；`pushed.timestamp == raw.timestamp == detail.timestamp == get_tx.time_added_to_pool` | `INV-SUB-01`<br>`INV-POOL-02` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_new_and_proposed_transaction_oracle_dual_paths_and_window_expiry` → `_assert_new_tx_math_oracle` |
| `SUB-OUT-13` | `new_transaction` 触发与静默全边界（含预提案直入与孤儿唤醒） | 订阅 `new_transaction` + `proposed_transaction`，依次执行：① 常规 tx 入 `Pending`；② 刚含提案块中 tx 入 `Gap`；③ 已跨 `closest` 预提案 tx 直接提交进 `Proposed`；④ 重复提交 `-1107`、同步失败 tx、`test_tx_pool_accept`、`estimate_cycles`；⑤ 孤儿 tx 入 `Orphan` 后再补父 tx | ①② 推 `new_transaction`；③ **仅推 `proposed_transaction`，绝不推 `new_transaction`**（`process.rs:1041`）；④ 全静默；⑤ 入 `Orphan` 静默，补父唤醒入池时推 `new_transaction` | `INV-SUB-01` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_new_transaction_triggers_silent_boundaries_and_orphan_wakeup` → `assert_jsonrpc_error(-1107)` |
| `SUB-OUT-14` | `proposed_transaction` 双触发路径与 HTTP RPC 对账 | ① 路径 A：常规 `Pending` tx 被提案并推进越过 `proposal_window.closest`；② 路径 B：先挖提案块跨窗口再提交原交易直入 `Proposed` | 两条路径均精确推送 1 条 `proposed_transaction`（5 键 `PoolTransactionEntry`），与 `get_raw_tx_pool(true).proposed[h]` 及 `get_transaction(h, "0x2", false)` 逐单位相等（路径 A 的 `timestamp` 等于初始入池 `new_transaction.timestamp`） | `INV-SUB-01`<br>`INV-POOL-02` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_new_and_proposed_transaction_oracle_dual_paths_and_window_expiry` → `_wait_and_reconcile` + `_assert_proposed_hashes_since` |
| `SUB-OUT-15` | `proposed_transaction` `Gap` 静默与窗口过期回退重推边界 | 构造提案窗口推进：① tx 被打包进提案但未越过 `closest`（处 `Gap`）；② 越过 `closest`（进 `Proposed`）；③ 持续挖空块越过 `farthest` 使 tx 退回 `Pending`；④ 再次提案并越过 `closest` | ① `Gap` 态不推 `proposed_transaction`；② 首次进入 `Proposed` 推 1 条；③ 过期退回 `Pending` 不推 `new_transaction` 也不推 `rejected_transaction`；④ 再次进入 `Proposed` 重新推送 1 条 `proposed_transaction` | `INV-SUB-01` | P1 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_new_and_proposed_transaction_oracle_dual_paths_and_window_expiry` → `prop1['timestamp'] == orig_ts` + `prop2['timestamp'] == orig_ts` |
| `SUB-OUT-16` | `rejected_transaction` 二元组 Schema 与 `recent_reject` 对账 | 构造池内交易被 RBF 替换，解码 `rejected_transaction` 推送 `[entry, reject]` 并查 HTTP `get_transaction(old_h, "0x2", false)` | 根为长度 2 的 JSON Array：`entry` 为完整 5 键 `PoolTransactionEntry`（与原入池 `new_transaction` 逐字段一致）；`reject` 为 `{"type": "RBFRejected", "description": ...}` 且 `reject == json.loads(get_tx["tx_status"]["reason"])` | `INV-SUB-01`<br>`INV-POOL-05` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_rejected_transaction_silent_counterexamples_and_rbf_reconcile` → `rej_obj['type'] == 'RBFRejected'` + `tx_new.tx_hash in rej_obj['description']` |
| `SUB-OUT-17` | `rejected_transaction` 全回调拒绝原因覆盖 | 分别构造 5 类池内移出回调：① RBF 替换（`RBFRejected`）；② 链上新块通过 `submit_block` 打包双花冲突交易（`Resolve`）；③ `expiry_hours=0` 满 10ms+1 块过期（`Expiry`）；④ 小 `max_tx_pool_size` 满池驱逐低费率 tx（`Full`）；⑤ 祖先 `cell_ref` 消费失效（`Invalidated`） | 全部 5 类均推送对应 `[PoolTransactionEntry, PoolTransactionReject]`，其中 `reject.type` 精确为 `"RBFRejected"` / `"Resolve"` / `"Expiry"` / `"Full"` / `"Invalidated"`，且每笔均与 `get_transaction` 的 `rejected` 理由一致 | `INV-SUB-01`<br>`INV-POOL-05` | P1 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_rejected_transaction_all_five_callback_reasons` → `_wait_and_reconcile` |
| `SUB-OUT-18` | `rejected_transaction` 关键静默反例（绝不误推） | 订阅 `rejected_transaction`，依次执行：① 同步低费率拒收 `-1104`；② 同步脚本失败 `-302`；③ 同步 `-1102` `outputs_validator`；④ 同步重复提交 `-1107`；⑤ 对池内 tx 执行 `remove_transaction`；⑥ 对池内 tx 执行 `clear_tx_pool`；⑦ 最后发 RBF 替换作为哨兵 | ①~⑥ 全部**严格零推送**（哨兵到达前未收到任何非哨兵拒绝事件），⑦ 仅收到哨兵交易的 `RBFRejected`（`process.rs:406-460,924-938`） | `INV-SUB-01`<br>`INV-POOL-05` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_rejected_transaction_silent_counterexamples_and_rbf_reconcile` → `_trigger_six_silent_reject_counterexamples` |
| `SUB-OUT-19` | **`log` Topic `LogEntry` 4 键 Schema 与纯文本无 ANSI 校验** | 节点主 filter 含 `info` 且 `color = true`，订阅 `"log"` 后挖 1 块触发日志，解码 `params.result` | 固定 4 键 `{"message", "level", "target", "date"}`：`level ∈ {"error","warn","info","debug","trace"}`；`date` 严格匹配 `^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} \+00:00$`；`target` 为非空模块路径串；`message` 为原始消息文本且**不含 `\x1b[` ANSI 颜色转义码**（`logger-service/src/lib.rs:222-227,429-457`） | `INV-SUB-05` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_log_topic_schema_no_ansi_and_verify_block_reconcile` → `_wait_and_reconcile` |
| `SUB-OUT-20` | **`log` Topic 确定性事件触发与业务对账** | 订阅 `"log"`，调用 `generate_block` 产出高度 `N`、哈希 `H` 的新块，过滤接收到的 `log` 推送 | 必收到 `target == "ckb_chain::verify"`、`level == "info"` 且 `message` 精确包含 `f"block: {N}, hash: {H}"`（`chain/src/verify.rs:363-371`）；且与 `get_tip_header()` 高度/哈希完全一致 | `INV-SUB-05` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_log_topic_schema_no_ansi_and_verify_block_reconcile` → `log_entry['level'] == 'info'` + `f'block: {block_num}, hash: {block_hash}' in log_entry['message']` |
| `SUB-OUT-21` | **`log` Topic 与 `Debug::update_main_logger` 热过滤联动** | 在同一活跃 `"log"` 订阅下，依次调 `update_main_logger`：① `{"filter": "off"}` → 挖块；② `{"filter": "error"}` → 挖块（`info` 级不推）；③ `{"filter": "info"}` → 挖块（`info` 级恢复）；④ `{"filter": "debug"}` → 发交易（出现 `level == "debug"` 日志） | ①② 期间均不推送 `info` 级 `"block: ..."` 日志；③ 立即恢复推送 `info` 级块日志；④ 立即出现 `level == "debug"` 推送，全程无需重启节点（`logger-service/src/lib.rs:252-260,297-301`） | `INV-SUB-05` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_log_topic_hot_update_main_logger_filtering` → `info_log['level'] == 'info'` |
| `SUB-OUT-22` | **`log` Topic 与 `extra_logger` 隔离及 `stdout`/`file`/`color` 独立性** | ① 主 filter 设 `"error"`，调 `set_extra_logger("sub_probe", {"filter": "info"})` → 挖块；② 恢复主 filter `"info"`，调 `update_main_logger({"to_stdout": false, "to_file": false, "color": false})` → 挖块；③ 再切 `color: true` → 挖块 | ① 仅匹配 `extra_logger` 的 `info` 日志写入 `sub_probe.log`，**绝不推送给 `"log"` 订阅者**（`lib.rs:220-249`）；② `to_stdout=false, to_file=false` 下 `"log"` 仍正常推送块日志；③ `color=true/false` 推送的 `message` 均无 ANSI 转义码 | `INV-SUB-05` | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_log_topic_extra_logger_isolation_and_output_independence` → `'error' not in cleanup_resp` |

---

## 4. 参数联动、尺度极值、状态流转与配置联动矩阵

### 4.0 参数联动邻接矩阵（维度 3：4 步剪枝漏斗）

#### 4.0.1 源码级依赖邻接矩阵（`Ø / S / M / P`）

| 维度 \ 维度 | `topic` / `id` | 传输通道 (`HTTP`/`WS`/`TCP`) | 会话 `session_id` | 链 / 池状态 & `mine_mode` | `rpc.modules` (`Subscription`) | `[logger]` 主 filter | `rpc_batch_limit` / `LinesCodec` |
| --- | :-: | :-: | :-: | :-: | :-: | :-: | :-: |
| **`topic` / `id`** | — | **`P`**（`subscribe` 先检 Session；`unsubscribe` 先检参数） | **`S`**（`(session_id, id)` 复合键） | **`S`**（6 Topic 各自订阅上游事件源） | **`P`**（禁用先返 `-32601`） | **`S`**（仅 `topic=="log"` 耦合） | **`S`**（大块 `new_tip_block` 撞 TCP 2 MiB） |
| **传输通道** | **`P`** | — | **`M`**（HTTP 无 Session 遮蔽订阅能力） | **`Ø`**（正常负载下事件源与通道正交） | **`P`** | **`Ø`** | **`S`**（仅 HTTP 检 batch_limit；仅 TCP 有 2 MiB 行长；仅 WS 有 60s keepalive） |
| **会话 `session_id`** | **`S`** | **`M`** | — | **`Ø`** | **`P`** | **`Ø`** | **`S`**（慢连接 `raw_tx` 独立隔离） |
| **链 / 池状态 & `mine_mode`** | **`S`** | **`Ø`** | **`Ø`** | — | **`M`**（禁用时不注册上游 `NotifyController`） | **`S`**（区块/池事件产出主日志） | **`S`**（满块/大交易体积触发传输极值） |
| **`rpc.modules`** | **`P`** | **`P`** | **`P`** | **`M`** | — | **`Ø`** | **`P`** |
| **`[logger]` 主 filter** | **`S`** | **`Ø`** | **`Ø`** | **`S`** | **`Ø`** | — | **`S`**（高日志率叠加 `Lagged` 产生自激 `error!`） |
| **`rpc_batch_limit` / `LinesCodec`** | **`S`** | **`S`** | **`S`** | **`S`** | **`P`** | **`S`** | — |

#### 4.0.2 `S / M / P` 双边界碰撞哨兵表（Step 4 定向补强）

| 碰撞编号 | 耦合关系 | 碰撞边界组合（两边同时取极值） | 源码预期真值 | 承接原子点 |
| :-: | :-: | --- | --- | :-: |
| 1 | `P`（非对称优先级） | HTTP POST × `subscribe([123])` vs HTTP POST × `unsubscribe([123])` | 前者先判 `session==None` 返 **`-32601`**；后者先 `params.parse` 返 **`-32602`** | `SUB-IN-04`, `SUB-IN-05`, `SUB-IN-16`, `SUB-IN-24` |
| 2 | `P`（模块禁用） | `Subscription` 移除 × WS 合法 `subscribe(["new_tip_header"])` × 合法 `unsubscribe(["0x0"])` | 均返 **`-32601`**（非 `-4`），证明 `enable_subscription` 无禁用占位注册 | `SUB-CFG-01` |
| 3 | `S`（尺度 × 传输） | `285-tx 586,316 B` 满块 × `new_tip_block` 双重 JSON 转义 × WS & TCP 同屏订阅 | 推送行 `2,172,126 B > 2 MiB`：实证 `LinesCodec::encode` 忽略 `max_length`（仅入站 `Decoder::decode` 拦截），WS/TCP 均完整送达且与 `get_block` 一致，构成下游 2 MiB 客户端解码器溢出风险 | `SUB-SC-04` |
| 4 | `S`（状态 × 主题） | 预提案交易 × 已越 `proposal_window.closest` × 同连订阅 `new_transaction` + `proposed_transaction` | 仅推 `proposed_transaction`，不推 `new_transaction` | `SUB-OUT-13`, `SUB-OUT-14` |
| 5 | `M`（配置 × 主题） | 无 `[block_assembler]`（`mine_mode=false`）× 池内交易已被主链提案跨 `closest` | 不推 `proposed_transaction`，其余 5 Topic 正常 | `SUB-CFG-12` |
| 6 | `M`（日志隔离） | 主 `filter="off"` × `set_extra_logger("probe", {"filter":"trace"})` × 订阅 `"log"` | `"log"` Topic 严格零推送，证明 `is_match` 遮蔽 `extras` | `SUB-OUT-22`, `SUB-CFG-11` |
| 7 | `S`（会话 × 退订） | 同连接重复订阅同 Topic 2 次（`id1`, `id2`）× 另一连接尝试退订 `id1` × 本连接退订 `id1` 后再重复退订 `id1` | 跨连接返 `false`（两者仍推）→ 本连接首退 `id1` 返 `true`（仅 `id2` 推）→ 本连接重退 `id1` 返 `false` | `SUB-ST-02`, `SUB-ST-03` |
| 8 | `S`（背压 × 隔离） | 慢连接暂停读并超 128 条触发 `Lagged` × 同节点并行健康连接订阅同 Topic | 慢连接丢旧续新不断连；健康连接 0 丢包、0 延迟抖动 | `SUB-SC-06` |

---

### 4.1 尺度、容量极值与背压专项（维度 4：`SUB-SC-01` ~ `SUB-SC-07`）

共 **7 个原子测试点**（`SUB-SC-01` ~ `SUB-SC-07`），每条显式标注样本 Producer 与撑大来源。

| 原子 ID | 尺度档位与目标规格 | 样本 Producer 与撑大来源 | 核心核验点与精确源码预期 | 优先级 | pytest 用例与参数 → 断言锚点 |
| :-: | --- | --- | --- | :-: | --- |
| `SUB-SC-01` | **池上限临界交易 `512_000 B`**（精确相等） | `send_transaction`；覆盖 `outputs_data` 与 `witnesses` 两种撑大来源 | 交易入池 → WS 与 TCP 同时接收完整 `new_transaction`（~1.05 MB 双重编码行，未超 2 MiB）、提案后接收 `proposed_transaction`、RBF 替换后接收 `rejected_transaction`；逐字节与 `get_transaction` / `get_raw_tx_pool(true)` 一致（`size == "0x7d000"`） | P1 | - [x] `test_cases/subscription_v2/test_sub_reorg_scale_and_backpressure.py::test_sub_sc_01_tx_512kb_boundary_ws_and_tcp_reconciled` `[outputs_data]` `[witnesses]` → `rej_entry['size'] == hex(TX_SIZE_LIMIT)` |
| `SUB-SC-02` | **池上限超限交易 `512_001 B`**（临界 + 1B） | `send_transaction`（`outputs_data` 撑大至 `512_001 B`） | `send_transaction` 在 `non_contextual_verify` 提前返 `-1110`；WS 与 TCP 均**严格不推送** `new_transaction` 或 `rejected_transaction`（用后续正常哨兵交易确认无滞留） | P1 | - [x] `test_cases/subscription_v2/test_sub_reorg_scale_and_backpressure.py::test_sub_sc_02_tx_512001b_rejected_sync_silent_on_ws_and_tcp` → `serialized_size_in_block(tx_over) == TX_SIZE_LIMIT + 1` + `assert_jsonrpc_error(-1110)` + `_assert_hash_absent_from_tx_pushes` |
| `SUB-SC-03` | **单大交易满块（~550–596 KB 夹缝大交易）** | **`submit_block`**（绕过交易池直接随块提交 1 笔 ~550 KB `outputs_data` 大交易，总块 `<= 597_000 B`） | 单笔大 `outputs_data` 仅 1 个长 hex 串，双重 JSON 转义新增引号极少（总行长 ~1.15 MB < 2 MiB）：验证 WS 与 TCP 均完整收到 `new_tip_block` 与 `new_tip_header`，与 `get_block(hash, "0x2", false)` 逐字段完全一致 | P1 | - [x] `test_cases/subscription_v2/test_sub_reorg_scale_and_backpressure.py::test_sub_sc_03_single_large_tx_full_block_under_2mib_ws_tcp_parity` → `_reconcile_pair_block` |
| `SUB-SC-04` | **多交易满块（`285-tx 586,316 B`）出站超 2 MiB 溢出风险 vs `597_001 B` 超限块** | **`submit_block`**（① 构造 `285-tx`（每笔 50 `cell_deps`）满块 `586,316 B <= 597_000 B`，因大量 JSON 键与引号经 `PublishMsg::result(&json_string)` 二次转义 `\"` 使单条 `new_tip_block` 行达 **`2,172,126 B > 2_097_152 B`**；② 构造 `597_001 B` 超限块） | ① **锁定 `FIND-SUB-03`**：实证 `tokio_util::codec::LinesCodec::encode` 忽略 `max_length`、仅入站 `Decoder::decode` 强制 2 MiB 断连（`SUB-SC-05`），故服务端照常将 `> 2 MiB` 行完整写入 WS 与 TCP 且均与 `get_block` 逐笔一致，对所有遵循 2 MiB 上限的下游 TCP 客户端解码器构成溢出风险；② `597_001 B` 块被共识拒收（`-3`），WS/TCP 对 `new_tip_header` 与 `new_tip_block` 均严格零推送 | P1 | - [x] `test_cases/subscription_v2/test_sub_reorg_scale_and_backpressure.py::test_sub_sc_04_multi_tx_597kb_block_tcp_2mib_wire_overflow_and_597001b_rejected` → `wire_bytes > TWO_MIB_LIMIT` + `_assert_oversize_597001b_block_silent` |
| `SUB-SC-05` | **入站请求帧 2 MiB 上限对抗** | 直接经 TCP 发送 `> 2 MiB` 超长单行 JSON；对照 HTTP 端口 `> 2 MiB` POST | TCP 超过 `2 * 1024 * 1024` 字节行长时 `FramedRead` 报 `MaxLineLengthExceeded` 并关闭该 TCP 连接，不影响节点与其他订阅连接；HTTP 端口返 `413 Payload Too Large` | P1 | - [x] `test_cases/subscription_v2/test_sub_reorg_scale_and_backpressure.py::test_sub_sc_05_inbound_2mib_frame_limit_tcp_and_http_413` → `tcp_victim.wait_closed(timeout=10.0)` + `http_resp.status_code == 413` |
| `SUB-SC-06` | **慢消费者背压与 `NOTIFY_CHANNEL_SIZE (128)` Lag 恢复** | 同节点启连接 A（慢消费者，订阅 `new_tip_header` 或 `log` 后停止读取）与连接 B（健康消费者，实时消费）；快速触发 >150 条推送（连续出块或高频 `debug` 日志）超过 `broadcast::channel(128)` + `raw_tx(4/8)` | 连接 B 零丢包实时接收全部事件；节点业务线程不阻塞、不崩溃；连接 A 恢复读取后经历 `RecvError::Lagged(cnt)`（`subscription.rs:230-232`）跳过旧消息并继续收到最新事件，**连接 A 保持存活不断开**（`INV-SUB-06`） | P1 | - [x] `test_cases/subscription_v2/test_sub_reorg_scale_and_backpressure.py::test_sub_sc_06_slow_consumer_lag_recovery_and_healthy_isolation` → `_assert_burst_received_zero_drop` |
| `SUB-SC-07` | **多连接高并发扇出与批量退订资源回收** | 同时建立 60 个连接（30 WS + 30 TCP），混合订阅 6 Topic → 连续挖 3 块 + 发 3 笔交易 → 半数执行 `unsubscribe`，半数直接关闭套接字 → 再挖 1 块并新建连接订阅 | 活跃期 60 连接 100% 收到对应推送且零串话；退订/断连后零残留推送、节点无 fd/内存异常、新建订阅响应正常（以可控轻量规模替代旧 `test_websocket.py` 10,000 连接爆 fd 用例） | P2 | - [x] `test_cases/subscription_v2/test_sub_reorg_scale_and_backpressure.py::test_sub_sc_07_60_connections_6_topic_fanout_and_cleanup` → `_assert_fanout_tx_phase_settled` |

---

### 4.2 状态流转、会话隔离、Reorg、RBF 与多传输层（维度 5：`SUB-ST-01` ~ `SUB-ST-13`）

共 **13 个原子测试点**（`SUB-ST-01` ~ `SUB-ST-13`）。

| 原子 ID | 场景类别 | 测试步骤与前置条件 | 精确预期结果与源码依据 | 优先级 | pytest 用例与参数 → 断言锚点 |
| :-: | --- | --- | --- | :-: | --- |
| `SUB-ST-01` | 单连接 6 Topic 并发订阅与精准路由 | 在单个 WS 连接（及单个 TCP 连接）内连续订阅全部 6 个 Topic，获 6 个互异 `sub_id` → 依次触发发交易、提案、RBF 替换、挖块 → 退订 `new_tip_header` → 再挖 1 块 | 全部 6 类推送均携带各自精确 `params.subscription`，互不串话；退订 `new_tip_header` 后仅不再收到 header，其余 5 Topic（含 `new_tip_block` 与 `log`）继续正常到达（`INV-SUB-03`） | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_st_01_single_connection_six_topics_routing` `[ws-1]` `[tcp-2]` → `window_counts['new_tip_header'] == window_counts['new_tip_block'] >= 1` |
| `SUB-ST-02` | 同连接同 Topic 重复订阅与独立退订 | 在同一连接对 `new_tip_header` 调用 `subscribe` 2 次获 `sub_id_1`, `sub_id_2` → 挖 1 块 → `unsubscribe([sub_id_1])` → 再挖 1 块 → `unsubscribe([sub_id_2])` → 再挖 1 块 | `sub_id_1 != sub_id_2`；首块收到 2 条相同 `HeaderView`（分别带两 ID）；退订 `sub_id_1` 返 `true` 后第二块仅收 `sub_id_2` 1 条；退订 `sub_id_2` 返 `true` 后第三块零推送 | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_st_02_same_connection_duplicate_topic_independent_unsubscribe` `[ws]` `[tcp]` → `sub_id_1 != sub_id_2` |
| `SUB-ST-03` | 跨连接会话隔离（WS↔WS、TCP↔TCP、WS↔TCP） | 连接 A 订阅 `new_tip_header` 获 `sub_id_A`；连接 B 尝试 `unsubscribe([sub_id_A])`；挖 1 块 | 连接 B 必返 **`false`**（`pub_sub.rs:208` 键含 `session_id`），连接 A 完好收到新块推送；验证同协议双连接与 WS/TCP 跨协议均严格隔离（`INV-SUB-03`） | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_st_03_cross_connection_session_isolation` `[ws-ws]` `[tcp-tcp]` `[ws-tcp]` `[tcp-ws]` → `other.unsubscribe(sub_id_a) is False` |
| `SUB-ST-04` | 客户端正常关闭与异常断连（RST）自动清理 | 连接 A 订阅全部 6 Topic，连接 B 订阅 `new_tip_header` → 分别用正常 WS Close / TCP FIN 与 `SO_LINGER(1, 0)` 强制 RST 断开连接 A → 连续挖 3 块并观察节点日志与连接 B | `session.raw_tx.closed()` 在 `pub_sub.rs:180-185` 触发转发任务自动退出并清理 HashMap；连接 B 零受扰、正常收到全部 3 块；节点无 panic 或错误风暴（`INV-SUB-03`） | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_st_04_normal_and_abrupt_disconnect_auto_cleanup` `[ws-normal]` `[tcp-normal]` `[tcp-rst]` → `sub_asserter.reconcile_header` |
| `SUB-ST-05` | WS 与 TCP 全 6 Topic 同步行为一致性对账 | 同一节点同时用 WS 与 TCP 分别订阅全部 6 个 Topic，依次驱动发交易、提案、RBF 替换、挖块、热切日志 | 6 个 Topic 下 WS 与 TCP 收到的事件序列一一对应，解码后的 JSON 对象逐字段 100% 相等（`INV-SUB-04`） | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_ws_and_tcp_full_six_topic_synchronized_parity` → `_wait_and_reconcile` |
| `SUB-ST-06` | `biased;` 响应优先序与 `pipeline_size=4` 帧交错复用 | 连接先订阅高频 `log`（`filter="debug"`），同时连续管线发送 4 条 RPC（`subscribe`/`get_tip_block_number`/`unsubscribe`/`ping`） | `subscribe` 响应帧必先于该新订阅的首条推送到达（`stream.rs:162-189` `biased;`）；按 `id` 复用解包全部 4 条响应无丢帧、无粘包、无 JSON 撕裂 | P0 | - [x] `test_cases/subscription_v2/test_sub_protocol_and_session.py::test_sub_st_06_biased_response_priority_and_pipeline_interleaving` `[ws]` `[tcp]` → `assert_subscription_id` |
| `SUB-ST-07` | RBF 替换含子孙链的精确计数、内容与全视图对账 | 订阅 `new_transaction` + `rejected_transaction` → 构造池内父子链 `A -> B` → 用高费率 `A'` 替换 `A` | 校验 `rejected_transaction` 精确推送 2 条（`A` 与 `B`，均为 `RBFRejected("replaced by tx <A'>")`）且 `new_transaction` 精确推送 1 条（`A'`），零重复、零缺失；`process_rbf`（`process.rs:142,237`）早于 `_submit_entry`（L143）触发回调，因 `NotifyController::handle.spawn` 与 `tokio::select!` 跨 Topic 推送允许交错到达（见 §7.8），同 Topic 内 WS/TCP 顺序与载荷 100% 一致，且与 `get_transaction` / `get_raw_tx_pool(true)` 全对账（`INV-SUB-01`, `INV-POOL-03`） | P0 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_rbf_descendant_chain_eviction_and_full_view_reconcile` → `_wait_and_reconcile` |
| `SUB-ST-08` | **双节点受控 Reorg 推送真相（跳过中间分叉块）** | 双节点同步至高度 10 后断连：节点 A 挖 11、12；节点 B 挖 11'、12'、13'；在节点 A 订阅 `new_tip_header` + `new_tip_block` 后重连触发重组 | 节点 A 验证 11'、12' 时总难度未超旧 tip 12，走侧链分支**零推送**；仅 13' 触发 `new_best_block=true` 时**推送 1 条 `new_tip_header(13')` + 1 条 `new_tip_block(13')`**（**锁定 `FIND-SUB-05`**，且与重组后 `get_tip_header` / `get_block` 逐字段一致） | P1 | - [x] `test_cases/subscription_v2/test_sub_reorg_scale_and_backpressure.py::test_sub_st_08_dual_node_reorg_skips_intermediate_fork_blocks` → `node_b.client.get_tip_header()['hash'] == common_ancestor` |
| `SUB-ST-09` | **Reorg 期间 4 类交易池事件推送矩阵** | 在上述双节点 Reorg 中预设 4 笔交易：① `tx_readd`（在 A 块 11 确认、与 B 无冲突）；② `tx_conflict_detached`（在 A 块 11 确认、其输入在 B 块 11' 被双花）；③ `tx_header_dep`（在 A 池内且 `header_dep == hash(A_11)`）；④ `tx_pool_conflict`（在 A 池内且输入在 B 块 11' 被双花）；订阅 A 的 3 个 tx Topic | 重组后精确验证：① `tx_readd` 经 `readd_detached_tx` 回池并重新推送 `new_transaction`（或 `proposed_transaction`）；② `tx_conflict_detached` 静默丢弃**绝不推 `rejected_transaction`**；③ `tx_header_dep` 推送 `rejected_transaction(Resolve)`；④ `tx_pool_conflict` 推送 `rejected_transaction(Resolve)` | P1 | - [x] `test_cases/subscription_v2/test_sub_reorg_scale_and_backpressure.py::test_sub_st_09_dual_node_reorg_four_tx_pool_events_matrix` → `asserter_a.reconcile_pool_tx` |
| `SUB-ST-10` | 节点优雅关闭（`SIGTERM`）与重启非持久性 | 节点存在活跃 WS 与 TCP 订阅（获 `sub_id_ws`, `sub_id_tcp`）→ 优雅发送 `SIGTERM` 停止节点 → 重启节点 | 节点在合理期限内干净退出不卡死，WS/TCP 端口释放，客户端观测到连接关闭（EOF / Close 帧）；重启后历史订阅不持久化，重连用旧 `sub_id_*` 调 `unsubscribe` 返 `false`，重新 `subscribe` 正常恢复推送 | P1 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_graceful_sigterm_shutdown_and_restart_non_persistence` → `_verify_restarted_sub_node` |
| `SUB-ST-11` | **WS `keep_alive`（19s Ping / 60s Idle Close）vs TCP 长空闲** | ① WS 客户端订阅后主动拦截不回复 Pong、不发任何帧，持续监听；② 另一 WS 客户端正常自动回复 Pong 静默 65s；③ TCP 客户端静默 65s 后挖块 | ① 约 19s 收到服务端 Ping 帧（payload `b"ping"`），约 60s（`StreamServerConfig::default().keep_alive_duration`，`stream.rs:34-35,190-195`）服务端主动关闭连接；② 正常回 Pong 的 WS 65s+ 持续保活并收到新块；③ TCP（`keep_alive=false`）65s+ 不断开且收到新块 | P2 | - [x] `test_cases/subscription_v2/test_sub_config_and_keepalive.py::test_sub_st_11_ws_keepalive_ping_idle_close_vs_tcp_long_idle` → `_assert_ws_no_pong_closes_near_60s` |
| `SUB-ST-12` | **WS / TCP 绕过 `rpc.rpc_batch_limit` 传输层差异** | 配置 `rpc_batch_limit = 2` 启动节点：向 HTTP POST（含 `ws_listen_address` POST）、WS 帧、TCP 行帧分别发送 3 元素 Batch 请求（含 `subscribe` + `ping` + `get_tip_block_number`） | HTTP POST 返 `-32602`（`"batch size is too large, expect it less than: 2"`，`server.rs:275-282`）；**WS 与 TCP 均完整执行全部 3 条并返回 3 元素结果数组**（`stream.rs:151-154`，锁定 `FIND-SUB-07`） | P1 | - [x] `test_cases/subscription_v2/test_sub_config_and_keepalive.py::test_sub_cfg_07_and_st_12_rpc_batch_limit_vs_ws_tcp_bypass` → `_assert_batch_subscribe_bypass` |
| `SUB-ST-13` | 高并发读写与动态订阅/退订/断连竞态 | 线程 1 持续挖块 + 发/替换交易；线程 2–4 高频循环建连→`subscribe`→收帧→`unsubscribe`/断连；同时保持 1 个 WS + 1 个 TCP 长连接持续监听 | 全程零 panic、零 `-1` 内部错误；长连接收到的全部块高度连续无遗漏、每个 JSON 帧完整无撕裂、无跨连接错投 | P1 | - [x] `test_cases/subscription_v2/test_sub_topics_and_reconcile.py::test_high_concurrency_read_write_and_dynamic_churn_race` → `_assert_consecutive_stream_integrity` |

---

### 4.3 `ckb.toml` 配置项联动矩阵（维度 6：`SUB-CFG-01` ~ `SUB-CFG-12`，Layer 1 挂钩）

共 **12 个原子测试点**（`SUB-CFG-01` ~ `SUB-CFG-12`）。

| 原子 ID | `ckb.toml` 配置项 | 测试配置组合 | 精确预期行为与源码依据 | Layer 1 挂钩 | 优先级 | pytest 用例与参数 → 断言锚点 |
| :-: | --- | --- | --- | --- | :-: | --- |
| `SUB-CFG-01` | `rpc.modules` 移除 `"Subscription"` | `modules = ["Net", "Pool", "Miner", "Chain", "Stats", "IntegrationTest"]`（不含 `"Subscription"`），同时启用 `ws_listen_address` 与 `tcp_listen_address` | **锁定 `FIND-SUB-01`**：WS、TCP、HTTP 调用 `subscribe` 与 `unsubscribe` **全部返 `-32601 Method not found`（绝非 `-4`！）**；WS/TCP 上常规 RPC（如 `get_tip_block_number`、`ping`）仍正常工作（`service_builder.rs:253-263`） | `[rpc].modules` | P0 | - [x] `test_cases/subscription_v2/test_sub_config_and_keepalive.py::test_sub_cfg_01_disabled_subscription_module_returns_32601` → `assert_jsonrpc_error(-32601)` |
| `SUB-CFG-02` | `rpc.ws_listen_address` 默认 `None` vs 启用 | ① 不配置 `ws_listen_address`；② 配置 `ws_listen_address = "127.0.0.1:<port>"` | ① 不监听任何 WS 端口；② 正常监听 WS Upgrade 与 HTTP POST / `GET /ping`，日志打印 `"Listen WebSocket RPCServer on address: ..."`（`server.rs:70-78`） | `[rpc].ws_listen_address` | P1 | - [x] `test_cases/subscription_v2/test_sub_config_and_keepalive.py::test_sub_cfg_02_ws_listen_address_default_none_vs_enabled` → `assert_jsonrpc_result(none_node.client.call_full('ping', [])) == 'pong'` |
| `SUB-CFG-03` | `rpc.tcp_listen_address` 默认 `None` vs 启用 | ① 不配置 `tcp_listen_address`；② 配置 `tcp_listen_address = "127.0.0.1:<port>"` | ① 不监听任何 TCP 端口；② 正常监听行分隔 TCP JSON-RPC，日志打印 `"Listen TCP RPCServer on address: ..."`（`server.rs:80-88`） | `[rpc].tcp_listen_address` | P1 | - [x] `test_cases/subscription_v2/test_sub_config_and_keepalive.py::test_sub_cfg_03_tcp_listen_address_default_none_vs_enabled` → `_assert_subscribe_unsubscribe_basic` |
| `SUB-CFG-04` | 单通道独立启用（仅 WS 无 TCP / 仅 TCP 无 WS） | ① 仅配 `ws_listen_address`（省略 `tcp_listen_address`）；② 仅配 `tcp_listen_address`（省略 `ws_listen_address`） | 两种配置均可独立启动并订阅全部 6 Topic，互不依赖（同步规避旧 `framework/test_node.py:240-242` 缺键 `KeyError` 缺陷） | `[rpc]` 端口解耦 | P1 | - [x] `test_cases/subscription_v2/test_sub_config_and_keepalive.py::test_sub_cfg_04_single_channel_and_dual_channel_all_six_topics` → `_assert_all_six_topics_live` |
| `SUB-CFG-05` | **WS / TCP 端口冲突静默降级** | 预先用本地临时 socket 占用目标端口，再分别配置为 `ws_listen_address` / `tcp_listen_address` 启动 CKB 节点 | **锁定 `FIND-SUB-04`**：与 `listen_address` 冲突直接崩溃退出不同，节点**启动成功且 HTTP RPC 正常工作**，但被冲突的 WS/TCP 端口不可用（`server.rs:75,85` `.ok()` 吞错） | `[rpc]` 端口错误处理 | P1 | - [x] `test_cases/subscription_v2/test_sub_config_and_keepalive.py::test_sub_cfg_05_ws_tcp_port_conflict_silent_degradation` → `_assert_subscribe_unsubscribe_basic` |
| `SUB-CFG-06` | `rpc.enable_deprecated_rpc` (`false` vs `true`) | 分别在 `false`（默认）与 `true` 下经 WS/TCP 调用 `subscribe` 与 `unsubscribe` | 两方法无 `deprecated.` 前缀，两种取值下行为完全一致，均不受 `-2 Deprecated` 影响（`service_builder.rs:269-286`） | `[rpc].enable_deprecated_rpc` | P1 | - [x] `test_cases/subscription_v2/test_sub_config_and_keepalive.py::test_sub_cfg_06_enable_deprecated_rpc_does_not_affect_subscription` → `_assert_subscribe_unsubscribe_basic` |
| `SUB-CFG-07` | `rpc.rpc_batch_limit` 与三通道联动 | 配置 `rpc_batch_limit = 2`（对比默认 `None`） | `listen_address` 与 `ws_listen_address` 的 HTTP POST 均对 3 元素 Batch 返 `-32602`；WS 帧与 TCP 行帧均放行 3 元素 Batch（`server.rs:53-55,275-282`） | `[rpc].rpc_batch_limit` | P1 | - [x] `test_cases/subscription_v2/test_sub_config_and_keepalive.py::test_sub_cfg_07_and_st_12_rpc_batch_limit_vs_ws_tcp_bypass` → `assert_jsonrpc_error(-32602)` |
| `SUB-CFG-08` | `[notify].notify_tx_timeout` 临界与非法下界 | ① 设 `99` / `0` 启动节点；② 设 `100`（合法下界）与 `5000` 启动节点 | ① 启动阶段 TOML 反序列化失败，报错 `"a value at least 100"` 并以非零退出码退出（`configs/notify.rs:15-16,31-46`）；② 正常启动并正常推送 `new_transaction` / `proposed_transaction` / `rejected_transaction` | `[notify].notify_tx_timeout` | P1 | - [x] `test_cases/subscription_v2/test_sub_config_and_keepalive.py::test_sub_cfg_08_notify_tx_timeout_bounds_and_tx_topics` → `_assert_notify_startup_rejected` |
| `SUB-CFG-09` | `[notify].new_block_notify_script` + `script_timeout` 与订阅协同 | ① `script_timeout = 99` 验证启动拒收；② `script_timeout = 100` + 配置轻量回调脚本记录入参 block hash，并同时订阅 WS `new_tip_block` → 挖块；③ 配置慢脚本超时（`sleep 1` > `100ms`）→ 挖块 | ① `script_timeout < 100` 启动报错退出；② 脚本收到的 `argv[1]` 与 `new_tip_block` 推送的 `header.hash` 100% 相等；③ 脚本触发超时告警（`notify/src/lib.rs:262-277`）但**不阻塞/不影响 WS/TCP `new_tip_block` 推送** | `[notify].new_block_notify_script`<br>`[notify].script_timeout` | P1 | - [x] `test_cases/subscription_v2/test_sub_config_and_keepalive.py::test_sub_cfg_09_notify_block_script_and_script_timeout` → `_assert_notify_startup_rejected` |
| `SUB-CFG-10` | `[logger].filter` 与 `CKB_LOG` 环境变量优先级联动 | ① `[logger].filter = "off"` 且无 `CKB_LOG`；② `[logger].filter = "off"` 但注入环境变量 `CKB_LOG="info"`；③ `[logger].filter = "error,ckb_chain=info"` | ① `log` Topic 零推送；② **`CKB_LOG` 覆盖 `ckb.toml`**（`logger-service/src/lib.rs:155-161`），恢复推送 `info` 块日志；③ 仅推 `ckb_chain` 的 `info` 与全局 `error` 日志 | `[logger].filter`<br>`CKB_LOG` | P1 | - [x] `test_cases/subscription_v2/test_sub_config_and_keepalive.py::test_sub_cfg_10_logger_filter_and_ckb_log_env_precedence` → `_assert_log_silent_for_block` |
| `SUB-CFG-11` | `[logger]` `log_to_stdout`/`log_to_file`/`color` 与静态 `[logger.extra.*]` 隔离 | 配置 `filter = "error"`, `log_to_stdout = false`, `log_to_file = false`, `color = true`, `[logger.extra.probe] filter = "info"`；启动后订阅 `"log"` → 挖块 → 再调 `update_main_logger({"filter": "info"})` → 挖块 | 首次挖块：`probe.log` 有记录但 `"log"` 订阅**零推送**；热改主 filter 后：尽管 `log_to_stdout=false, log_to_file=false`，`"log"` 仍正常推送且无 ANSI 颜色码（`logger-service/src/lib.rs:220-249`） | `[logger]` 全开关 | P2 | - [x] `test_cases/subscription_v2/test_sub_config_and_keepalive.py::test_sub_cfg_11_logger_output_switches_and_static_extra_logger_isolation` → `_assert_log_silent_for_block` + `not run_log.exists() and tip_hash not in _read_text(node.log_path)` |
| `SUB-CFG-12` | 无 `[block_assembler]`（`mine_mode = false`）节点模式联动 | 移除 `[block_assembler]`（保留 `IntegrationTest` 用 `generate_block_with_template` 或 `submit_block` 推进链），订阅全部 6 Topic：发交易 → 手工打包提案块跨 `closest` | `new_tip_header`/`new_tip_block`/`new_transaction`/`rejected_transaction`/`log` 全部正常；但普通池内交易因 `_update_tx_pool_for_reorg` 跳过 `if mine_mode`（`process.rs:1069`）而**不触发 `proposed_transaction`**（锁定 `FIND-SUB-08`） | `[block_assembler]` | P2 | - [x] `test_cases/subscription_v2/test_sub_config_and_keepalive.py::test_sub_cfg_12_no_block_assembler_silences_proposed_transaction` → `assert_jsonrpc_error(-4)` |

> **本节数量精确核对**：
> - 第 2 节：共 **24 个** 原子测试点（`SUB-IN-01` ~ `SUB-IN-24`）；
> - 第 3 节：共 **22 个** 原子测试点（`SUB-OUT-01` ~ `SUB-OUT-22`）；
> - 第 4.1 节：共 **7 个** 原子测试点（`SUB-SC-01` ~ `SUB-SC-07`）；
> - 第 4.2 节：共 **13 个** 原子测试点（`SUB-ST-01` ~ `SUB-ST-13`）；
> - 第 4.3 节：共 **12 个** 原子测试点（`SUB-CFG-01` ~ `SUB-CFG-12`）；
> - **全文合计：`24 + 22 + 7 + 13 + 12 = 78` 个原子测试点**。

---

## 5. `ckb-py-integration-test` 存量覆盖审计（Gap Analysis）

### 5.1 存量测试文件盘点与质量诊断

对存量基线 `64c34a248d2e5559f2cd06260df44e1ee9725efb` 与当前 `rewrite/blackbox-v2`（`70bf536`）全仓检索后，涉订阅相关文件共 **6 个测试文件 + 2 个框架文件**（注意：`test_cases/ws/test_ws_port.py` 实为 **P2P 网络层 WebSocket 监听 `/ws`** 测试，属域 4 `NET`，与 `Subscription` RPC 无关！）：

| 文件路径 | 分类 | 实际覆盖范围 | 关键缺陷与重构诊断 |
| --- | :---: | --- | --- |
| `test_cases/replace_rpc/test_sub_telnet_with_websocket.py` | 弱断言旧测试 | 尝试经 TCP/WS 订阅前 5 个 Topic（**缺 `log`**） | ① `test_02_sub_new_tip_block`（L82-111）与 `test_05_reject_tx`（L190-244）**完全零 `assert`**（断言被注释）；② `test_03`/`test_04` 仅比较 `len(str)` 长度，从未反序列化 JSON 或对账 HTTP RPC；③ 使用 Python 3.13 已移除的 `telnetlib` 与易发生半包竞态的 `read_very_eager()`；④ 预挖 100 块 + 硬编码端口 `18116`/`18124` + `time.sleep(3)` |
| `test_cases/replace_rpc/test_telnet.py` | 弱断言旧测试 | TCP 100 连接、30s 空闲循环、跨协议拒连、停节点、`unsubscribe` 冒烟 | ① `test_link_time_max` 含 30 次 `time.sleep(1)` 且**零断言**；② `test_unsubscribe` 仅查 `"true" in data` 且仅测 TCP 单次有效退订，未测重复/不存在/跨连接/非法类型；③ 预挖 100 块 + 硬编码端口 + 调 `lsof` 外部命令 |
| `test_cases/replace_rpc/test_websocket.py` | 高危慢测试 | WS 10,000 连接、300s 保持连接、WS 端口 HTTP POST、停节点 | ① `test_link_count_max` 打开 **10,000** 个连接极易打爆 `ulimit -n`；② `test_link_time_max` 循环 300 次 `time.sleep(1)`（**单用例耗时 > 5 分钟**！）；③ `test_rpc` **零断言** |
| `test_cases/replace_rpc/test_rpc.py` | 弱断言旧测试 | HTTP 端口拒绝 WS 握手（405）与 TCP 订阅 | 未测试 HTTP POST 调用 `subscribe`/`unsubscribe` 的 `-32601`/`false` 非对称行为；`test_01_with_error_2` 存在 `"" in msg` 恒真断言 Bug |
| `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py` | 新域 2 交叉覆盖 | `STX-ST-13` 用清洁 `WsJsonRpcClient`/`TcpJsonRpcClient` 验证 WS `new_transaction` 与 TCP RBF `rejected_transaction` | 良好起点，但两客户端 `call_full()` 尚无**异步推送与同步响应帧分流器（Demultiplexer）**，在活跃订阅连接（尤其高频 `log`）上调用 `unsubscribe` 易将推送帧误读为响应帧 |
| `test_cases/ws/test_ws_port.py` | **非域 5（域 4 P2P）** | 测试 `[network].listen_addresses` 的 `/ip4/.../tcp/.../ws` P2P 传输 | 不属 `Subscription` RPC 域，保留归属域 4 `NET` |
| `framework/test_node.py` & `framework/rpc.py` | 框架封装瓶颈 | `subscribe_telnet`/`subscribe_websocket`、`RPCClient.subscribe` | ① `test_node.py:416-417` 检查 `ckb_tcp_listen_address` 却报错 `"not set ckb_ws_listen_address"`；② L240-242/283-285 单配 WS 无 TCP 直接 `KeyError`；③ 依赖废弃 `telnetlib`，丢弃 `sub_id`，不支持 `unsubscribe` 与 `log`；④ `rpc.py:246` 缺 `unsubscribe` |

---

### 5.2 全量 78 原子测试点存量 Gap 精确统计表

| 维度类别 | ID 范围 | 原子点总数 | 存量已覆盖 | 存量部分覆盖 | 存量未覆盖 | 部分覆盖明细与主要缺口摘要 |
| --- | --- | :-: | :-: | :-: | :-: | --- |
| **入参 & 协议帧（`IN`）** | `SUB-IN-01` ~ `SUB-IN-24` | **24** | 0 | **4** | **20** | 部分覆盖：`SUB-IN-03`, `06`, `07`, `17`；缺口：HTTP POST `subscribe` `-32601` / `unsubscribe` `false` 非对称、`log` Topic、`"logs"` 拼写陷阱、全 7 类参数边界与校验优先级 |
| **出参 & 6 Topic 真值（`OUT`）** | `SUB-OUT-01` ~ `SUB-OUT-22` | **22** | 0 | **6** | **16** | 部分覆盖：`SUB-OUT-03`, `04`, `07`, `11`, `14`, `16`；缺口：**`log` Topic 4 点全 0 覆盖**、34 字节随机 `sub_id` 与双重 JSON 契约、全 HTTP RPC 逐字段强一致对账、全部静默反例与全拒绝原因矩阵 |
| **尺度极值 & 背压（`SC`）** | `SUB-SC-01` ~ `SUB-SC-07` | **7** | 0 | **1** | **6** | 部分覆盖：`SUB-SC-07`；缺口：`512KB`/`512_001B` 交易、`550KB`/`597KB` 满块撞破 TCP 2 MiB 行长限制、`NOTIFY_CHANNEL_SIZE=128` 慢消费 `Lagged` 恢复 |
| **状态、Reorg & 传输（`ST`）** | `SUB-ST-01` ~ `SUB-ST-13` | **13** | 0 | **2** | **11** | 部分覆盖：`SUB-ST-05`, `10`；缺口：单连多/重复订阅、跨连接隔离、断连清理、RBF 子孙顺序、双节点 Reorg 跳过中间块与 4 类池事件、WS 60s Keepalive、Batch 限流绕过、并发竞态 |
| **配置联动（`CFG`）** | `SUB-CFG-01` ~ `SUB-CFG-12` | **12** | 0 | **2** | **10** | 部分覆盖：`SUB-CFG-02`, `03`；缺口：`Subscription` 禁用 `-32601`、单通道独立、端口冲突静默降级、`[notify]` `at_least_100` 与脚本协同、`[logger]` 优先级/隔离、无 `[block_assembler]` 模式 |
| **合计** | **`SUB-*` 全量** | **78** | **0 (0.0%)** | **15 (19.2%)** | **63 (80.8%)** | 算术核验：`24+22+7+13+12 = 78`；`0 + 15 + 63 = 78`；`0.0% + 19.2% + 80.8% = 100.0%` |

---

### 5.3 测试框架轻量扩展建议（供 `5.B.0` 落地）

1. **提取并升级双工帧分流客户端 `framework/subscription_client.py`**（替代废弃 `telnetlib` 与脆弱的 `read_very_eager()`）：
   - 基于 Python 标准库 `socket`（TCP 行缓冲 `makefile("rb")`）与 `websocket-client`（WS），均内置**响应/推送分流缓冲器**：
     - `call_full(method, params, req_id)` 循环读帧时，将遇到的通知帧（`frame.get("method") == "subscribe"` 且无 `"id"`）自动暂存至内部 `deque`，直至读到匹配 `req_id` 的 RPC 响应帧——彻底根治高频 `log` 订阅下调 `unsubscribe` 串帧问题；
     - `recv_notification(timeout, sub_id=None)` 优先消费 `deque` 缓冲，再按 deadline 读取套接字，支持零盲等条件等待 `wait_notification(predicate, timeout)`；
     - 暴露 `send_raw(raw_bytes_or_str)` 与 `close_abrupt()`（`SO_LINGER` RST）及 WS 底层帧控制（验证 Ping/Pong 与 Binary 忽略）。
2. **建设域 5 专属多视图对账器 `framework/subscription_asserter.py`**（严格遵循 `.pylintrc` `max-args=5`, `max-line-length=100`）：
   - 封装 `assert_sub_id_format`、`decode_push_frame`（强制双重 JSON 校验）、`reconcile_header`、`reconcile_block`、`reconcile_pool_entry`、`reconcile_rejected_entry`、`assert_log_entry` 等可复用断言，自动核验 `INV-SUB-01` ~ `INV-SUB-06`。

---

## 6. 去重合并、夹具复用与分级回归方案

### 6.1 存量耗时诊断与压缩原理

- 存量 `test_cases/replace_rpc/` 4 个文件重复预挖 **400 块** + 硬编码 **333+ 秒 `time.sleep`** + **10,000 WS 连接**，总耗时超过 **8–10 分钟**，却仅实现不到 20% 的弱/部分覆盖且 `log` Topic 为 0%。
- 按「相同 `ckb.toml` 配置 + 共享单节点轻夹具（预挖 **15 块**，冷启 ~2–3s）+ 线性业务状态机一鱼多吃」策略，将全部 **78 个原子测试点** 无损压缩为 **4 个黄金共享夹具组（`FG-SUB-01` ~ `FG-SUB-04`）**，其中全部 **L0 Smoke（52 点，66.7%）仅需 1 次单节点启停，耗时压至 ~15–22 秒**！

### 6.2 合并场景组表（`FG-SUB-01` ~ `FG-SUB-04`，78 / 78 双向精确映射）

| 场景组 ID | 黄金夹具名称与拓扑 | 核心执行编排 | 主归属原子点精确列表（唯一主归属） | 点数 | 回归分级 | 预估耗时 |
| --- | --- | --- | --- | :-: | :-: | :-: |
| **`FG-SUB-01`** | **`GoldenSubSingleNodeFixture`**（1 节点，默认配置 + WS + TCP + Debug + IntegrationTest，预挖 15 块；每测试模块独立 `module`-scope 实例） | `@pytest.mark.parametrize` 毫秒级批跑全部协议帧、HTTP 非对称（`-32601`/`false`/`-32602`）、`subscribe`/`unsubscribe` 7 类入参边界、校验优先级哨兵、`sub_id` 随机格式、双重 JSON 契约、退订真值、单连多/重复订阅、跨连接隔离、断连清理与 `pipeline_size=4` 帧交错 | `SUB-IN-01`~`24` (24)、`SUB-OUT-01`~`03` (3)、`SUB-ST-01`~`04`, `06` (5) | **32** | **L0 (32)** | ~8–12s |
| **`FG-SUB-02`** | **`GoldenSubSingleNodeFixture`**（独立 `module`-scope 15 块热节点；L1 末尾追加 1 次轻量池配置切换与停机重启） | 一条线性状态机驱动全 6 Topic（含 `log` 热过滤与 `extra_logger` 隔离）× WS/TCP 同屏双端对账 + HTTP `get_header`/`get_block`/`get_raw_tx_pool`/`get_transaction` 强一致回查 + 全静默反例 + RBF 子孙链精确计数与全视图对账；L1 追加全 5 类 `rejected_transaction` 原因、优雅关闭重启与并发竞态 | `SUB-OUT-04`~`22` (19)、`SUB-ST-05`, `07`, `10`, `13` (4) | **23** | **L0 (20) + L1 (3)** | L0 ~10s<br>L1 +18s |
| **`FG-SUB-03`** | **`GoldenSubScaleAndReorgFixture`**（1–2 节点，预挖 15 块，含 `submit_block` 大块构造器） | ① 双节点分叉一次覆盖 Reorg 跳过中间块 + 4 类池事件矩阵；② `512KB`/`512_001B` 交易 + `550KB` 单大 tx 满块 + `285-tx 586,316 B` 满块双重 JSON 出站行 `2,172,126 B > 2 MiB`（`LinesCodec::encode` 忽略 `max_length`，构成下游客户端 2 MiB 溢出风险）+ 入站 2 MiB 对抗 + `NOTIFY_CHANNEL_SIZE(128)` 慢消费 `Lagged` 恢复；L2 追加 60 连接多 Topic 扇出压测 | `SUB-SC-01`~`07` (7)、`SUB-ST-08`, `09` (2) | **9** | **L1 (8) + L2 (1)** | L1 ~25s<br>L2 +12s |
| **`FG-SUB-04`** | **`IsolatedSubConfigFixture`**（轻量 0–10 块按兼容度聚合为 4 组配置切换） | ① 模块禁用（`-32601`）+ 单通道独立（仅 WS / 仅 TCP）+ 端口冲突静默降级；② `rpc_batch_limit=2` 三通道对照 + `enable_deprecated_rpc=true`；③ `[notify]` `notify_tx_timeout` / `script_timeout` 99 拒收 & 100 合法 + `new_block_notify_script` 协同；④ `[logger]` `CKB_LOG` 覆盖 / `stdout=false,file=false` / 静态 `extra` 隔离 + L2 无 `[block_assembler]` 模式 + L2 WS 60s `keep_alive` 保活/断开 | `SUB-CFG-01`~`12` (12)、`SUB-ST-11`, `12` (2) | **14** | **L1 (11) + L2 (3)** | L1 ~22s<br>L2 +75s |
| **合计** | **3 类共享夹具 / 4 个场景组** | **零遗漏、零重复计数 100% 双射** | **全部 `SUB-IN/OUT/SC/ST/CFG`** | **78** | **L0 52 / L1 +22 / L2 +4** | **L0 ≤ 22s** |

> **算术精确核对（`explain-the-number`）**：
> - 按场景组加总：`32 (FG-SUB-01) + 23 (FG-SUB-02) + 9 (FG-SUB-03) + 14 (FG-SUB-04) = 78`；
> - 按六维类别加总：`24 (IN) + 22 (OUT) + 7 (SC) + 13 (ST) + 12 (CFG) = 78`；
> - 按回归级别加总：`52 (L0) + 22 (L1 增量) + 4 (L2 增量) = 78`。

---

### 6.3 L0 / L1 / L2 三级回归分层与耗时预算

| 回归级别 | 触发时机 | 覆盖原子点明细 | 增量点数 | 累计覆盖数（占比） | 节点启停数 | 预估总耗时 |
| --- | --- | --- | :-: | :---: | :-: | :-: |
| **L0 Smoke**（PR 门禁） | 每次 PR 提交 / 合并前 | `FG-SUB-01` 全量（32）+ `FG-SUB-02` 默认节点核心快路径（20：`SUB-OUT-04..16,18..22`、`SUB-ST-05,07`） | **+52** | **52 / 78 (66.7%)** | **2 次**（每测试模块独立 `module`-scope 15 块热节点） | **~15–22s** |
| **L1 Core**（发版必跑） | Release / RC / 主干回归 | L0 全部（52）+ `FG-SUB-02` L1 余项（3：`SUB-OUT-17`、`SUB-ST-10,13`）+ `FG-SUB-03` 核心（8：`SUB-SC-01..06`、`SUB-ST-08,09`）+ `FG-SUB-04` 配置核心（11：`SUB-CFG-01..10`、`SUB-ST-12`） | **+22** | **74 / 78 (94.9%)** | **~7 次轻量启停** | **~60–90s** |
| **L2 Full**（全量 / 夜间） | Nightly 全量回归 | L1 全部（74）+ `FG-SUB-03` 60 连接扇出（1：`SUB-SC-07`）+ `FG-SUB-04` 深度隔离与 WS 60s Keepalive（3：`SUB-CFG-11,12`、`SUB-ST-11`） | **+4** | **78 / 78 (100.0%)** | **+2 次启停** | **~145–180s**（含物理 60s Keepalive 窗口） |

---

## 7. 源码与文档差异、规格模糊点与风险提示

1. **【严重契约差 `FIND-SUB-01`】`Subscription` 模块禁用返 `-32601` 而非 `-4`**：`rpc/src/service_builder.rs:253-263` 缺少 `else { self.update_disabled_methods("Subscription", meta_io); }`，与其它 9 个模块（`Chain`/`Pool`/`Miner`/`Net`/`Stats`/`Experiment`/`IntegrationTest`/`Debug`/`Terminal`）禁用返 `-4` 的行为完全不一致；测试断言必须锁定 `-32601`，并建议向上游反馈是否对齐为 `-4`。
2. **【隐蔽非对称 `FIND-SUB-02`】HTTP POST 调用 `subscribe` vs `unsubscribe` 校验序相反**：`jsonrpc-utils 0.6.0/src/pub_sub.rs:156` 先判 `session` 使 HTTP `subscribe` 恒返 `-32601`，而 L201-206 先解析参数再判 `session` 使 HTTP `unsubscribe` 对合法串返 `false`（不报错）、对非法参返 `-32602`。
3. **【高危尺度溢出 `FIND-SUB-03`】`285-tx 586,316 B` 满块经双重 JSON 转义使出站 TCP 行达 `2,172,126 B > 2 MiB`**：`rpc/src/server.rs:165` 为 TCP 读写两端均构造 `LinesCodec::new_with_max_length(2 * 1024 * 1024)`，实证 `tokio_util::codec::LinesCodec::encode` 忽略 `max_length`、仅 `Decoder::decode` 拦截入站 >2 MiB；而 `subscription.rs:206-207` 的双重 JSON 字符串序列化将内层 JSON 全部 `"` 转义为 `\"`，令 `285-tx 586,316 B` 合法满块的 `new_tip_block` 出站行膨胀至 `2,172,126 B`（超过 2 MiB），服务端照常发出超长行从而对所有遵循 2 MiB 行长上限的下游 TCP 客户端解码器构成溢出断连风险，建议向 CKB 上游登记。
4. **【静默启动降级 `FIND-SUB-04`】WS / TCP 端口绑定失败不终止节点**：`rpc/src/server.rs:70-88` 的 `.ok()` 吞掉端口冲突错误；运维或测试若意外端口冲突，节点日志虽可能有后台 panic/error 但进程仍正常对外服务 HTTP RPC，测试夹具必须始终使用动态空闲端口并显式校验 WS/TCP 端口可达。
5. **【Reorg 事件语义 `FIND-SUB-05`】多块重组仅推送最终反超的新 Tip 块**：`chain/src/verify.rs:332-409` 不推送被回滚块也不补推总难度未反超旧链的中间新分叉块；外部索引器/钱包仅依赖 `new_tip_header`/`new_tip_block` 订阅流时，必须检测到 `pushed.parent_hash != local_tip_hash` 后通过 HTTP `get_header`/`get_block` 回溯至共同祖先。
6. **【官方文档多处过时 `FIND-SUB-06`】`rpc/README.md` 存在 4 处直接错误**：① 枚举名误写为 `logs`（实为 `log`）；② `sub_id` 误写为 `"0x0"` / 数字 `0`（实为 34 字符随机 `"0x<32hex>"`）；③ `params.result` 误写为 JSON Object（实为双重编码 JSON String）；④ 未阐明 `rejected_transaction` 仅覆盖已入池后的 `call_reject` 移出而不覆盖同步拒收与手动移除。
7. **【`log` Topic 滞后自激风险 `FIND-SUB-09`】**：慢消费者触发 `RecvError::Lagged(cnt)` 时，`subscription.rs:231` 打印 `error!("subscription lagged error: {:?}", cnt)`；若主过滤器启用了 `error` 级别，该错误日志自身会再次注入 `log` 广播通道。测试 `SUB-SC-06` 在验证 `log` 滞后恢复时需用明确边界与超时控制，避免无限消费滞后告警。
8. **【跨 Topic 并发顺序边界】**：`NotifyController` 对每个事件独立 `handle.spawn` 发送 mpsc，且 `SubscriptionRpcImpl` 用 `tokio::select!` 竞争读取 5 个 receiver（`subscription.rs:292-318`），因此**单 Topic 内保序，同一 `block` 内 `header` 先于 `block` 发入各自通道，但跨 Topic 并发到达客户端的相对先后无严格锁步保证**——测试断言必须基于独立事件匹配（`wait_notification`）而非脆弱的跨 Topic 严格相邻下标假设。
9. **【存量测试高危雷区 `FIND-SUB-10`】**：严禁在 `5.B` 中继续依赖 Python 3.13 已移除的 `telnetlib`、`read_very_eager()` 非阻塞半包读取、`time.sleep(300)` 或 10,000 连接压测，全部收口迁移至 `framework/subscription_client.py` 与 `test_cases/subscription_v2/`。
