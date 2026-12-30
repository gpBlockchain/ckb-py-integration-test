# CKB RPC `get_transaction` 源码级黑盒测试分析文档

> **用例定位**：原子点末列列出实际 pytest 节点、参数及关键断言；同一行的各个分支共同验证该点。[读取与校验](../verify-ckb-py.md#case-links)。存量审计和 FG 规划不是当前用例清单。

> **文档性质**：终版单接口黑盒测试分析卡（`docs/test-design/rpc/get_transaction.md`），作为 `gpBlockchain/ckb-py-integration-test`（`rewrite/blackbox-v2`）全量 RPC 黑盒测试分析的首张样板文档。  
> **分析日期**：2026-12-23  
> **所属状态域**：**域 2（交易池与拒绝域 `POOL`）× 域 1（规范链与区块域 `CHAIN`）交叉接口**  
> **挂钩跨接口不变量**：`INV-POOL-01`、`INV-POOL-02`、`INV-POOL-03`、`INV-POOL-04`、`INV-POOL-05`、`INV-CHAIN-01`、`INV-CHAIN-02`、`INV-CHAIN-03`  
> **挂钩黄金闭环**：`E2E-01`、`E2E-02`、`E2E-03`、`E2E-04`、`E2E-05`  
> **严格溯源**：本文全部字段名、枚举值、错误码、默认配置、序列化行为、尺度上限及状态机逻辑均直接核验自冻结源码基线与目标仓库文件。

---

## 1. 接口契约与源码基线

### 1.1 源码与测试仓库基线

| 仓库 / 来源 | 分支 / 标签 | Commit SHA | 用途与差异说明 |
| --- | --- | --- | --- |
| `nervosnetwork/ckb`（公开基线） | `develop` | `81a97850650efb68620ae9796b52d5b3c56fd60a` | 主源码核验基线（全部源码路径与行号均核验自该精确提交） |
| `nervosnetwork/ckb-private`（发版对照） | `v0.211.0-rc8` / `v0.211.0` | `9875bbdb0483d483a423cbf9a54d9289d5940921` / `4ca7333fb4f6d05aac73a8aa6e295f1316f72576` | 交叉比对确认：`rpc/src/module/chain.rs` 中 `get_transaction` 及其辅助函数实现与公开 `develop` **完全一致**；`util/jsonrpc-types/src/pool.rs` 存在增量差异：`v0.211.0` 新增 `Reject::ExcessiveVerifyTime` 与 `is_verification_interrupted()`，在转换为 `PoolTransactionReject` 时不写入 `recent_reject`（对应 `get_transaction` 保持 `unknown`） |
| `nervosnetwork/ckb-py-integration-test`（目标落地仓基线） | `0.211.0`（即 `gpBlockchain/ckb-py-integration-test:rewrite/blackbox-v2` 起点） | `64c34a248d2e5559f2cd06260df44e1ee9725efb` | 存量测试覆盖审计与夹具设计目标基线 |
| `nervosnetwork/ckb-py-integration-test`（默认分支对照） | `main` | `9adeb1601280dc63b6c5c93ae0a821de08c5e5f0` | 与 `0.211.0` 仅差 1 个兼容测试文件 `test_cases/node_compatible/test_v204_v209_v210_current_compatible.py`，`rpc/`、`feature/`、`tx_pool_refactor/`、`framework/rpc.py` 均一致 |
| `ckb-acceptance-tests`（跨仓去重参考） | `gpBlockchain/docs-rpc-get-transaction` | `bbeb310ccecf24b44358d740605caf0fb7e5748b` | 跨仓去重参考：`suites/rpc/chain/tests/node_chain_rpc.rs`（`RPC-CH-04` L711-739、`RPC-CH-05` L930-956）已验证 committed 交易在 `verbosity=2` 与 `verbosity=0`（`only_committed=true`）下的 `JsonBytes` 全小写线编码与严格 `Transaction` molecule 解码；`suites/tx-pool/stats/tests/node_verify_time_budget.rs` 仅将 `get_transaction` 用作 `Unknown`/`Committed` 辅助断言 |

> **注**：下文未特别标注仓库的源码路径均指 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a`；涉及 `jsonrpc-utils-macros` 的参数解析宏核验自 `Cargo.lock:4056-4058` 锁定的 `jsonrpc-utils-macros 0.3.0`（`src/lib.rs:311-358`）；HTTP Server 核验自 `Cargo.lock:256-259` 锁定的 `axum 0.8.9`。

---

### 1.2 RPC 模块归属、开关与传输层

- **方法名**：`get_transaction`（`rpc/src/module/chain.rs:656-662`）
- **模块归属**：`Module::Chain`（`util/app-config/src/configs/rpc.rs:9`，通过 `ServiceBuilder::enable_chain` 挂载：`rpc/src/service_builder.rs:56-59`）。
- **模块开关**：
  - 默认 `resource/ckb.toml:185-188` 启用 `Chain`。
  - 若 `rpc.modules` 不包含 `"Chain"`，`ServiceBuilder::update_disabled_methods`（`rpc/src/service_builder.rs:289-303`）会注册一个恒返回错误的同步方法，**在任何入参反序列化之前**即返回错误码 `-4`（`RPCError::RPCModuleIsDisabled`，`rpc/src/error.rs:51,249-263`），消息为：
    `"RPCModuleIsDisabled: This RPC method is in the module \`Chain\`. Please modify \`rpc.modules\` in ckb.toml and restart the ckb node to enable it."`
- **废弃开关（`enable_deprecated_rpc`）**：`get_transaction` 方法名不带 `"deprecated."` 前缀（`rpc/src/service_builder.rs:25,272-286`），**非废弃接口**，不受 `rpc.enable_deprecated_rpc` 影响。
- **支持传输与批量/体长限制**：
  - HTTP `POST /`（或任意路径 `/{*path}`，`rpc/src/server.rs:111-121`；`GET` 返回 `405 Method Not Allowed`，L211-216）；请求体在 `axum 0.8.9` 默认 `DefaultBodyLimit` 下限制为 **2 MiB**（`rpc/src/server.rs:119-129,218-221` 未将 `rpc.max_request_body_size` 挂载为 `DefaultBodyLimit` 层，见第 7 节）；
  - 可选 WebSocket（`rpc.ws_listen_address`，`rpc/src/server.rs:70-78`）与行分隔 TCP（`rpc.tcp_listen_address`，`rpc/src/server.rs:80-88,156-202`，`LinesCodec::new_with_max_length(2 * 1024 * 1024)` 硬编码单行 **2 MiB** 上限，L165）；
  - Batch 请求受 `rpc.rpc_batch_limit` 限制（`rpc/src/server.rs:53-55,274-282`），超限时返回 `-32602`（`Invalid params`），消息含 `"batch size is too large, expect it less than: <limit>"`。

---

### 1.3 底层完整调用链

```text
HTTP/WS/TCP 请求
  │
  ▼ (1) 传输与 JSON-RPC 帧解析: rpc/src/server.rs:119-129,165,218-298 (handle_jsonrpc)
  │     - HTTP body > Axum DefaultBodyLimit (2 MiB) -> 413 Payload Too Large (未绑定 rpc.max_request_body_size)
  │     - TCP 单行 > LinesCodec 2 MiB -> 行解码错误/断连 (L165)
  │     - 非 UTF-8 / 非法 JSON / 非法 Request 对象 -> -32700 Parse error (L231-255)
  │     - Batch 长度 > rpc_batch_limit -> -32602 Invalid params (L275-282)
  │     - Single/Batch 逐条交由 MetaIoHandler::handle_call
  │
  ▼ (2) 模块开关与参数反序列化:
  │     - 若 Chain 未启用 -> 直接返回 -4 RPCModuleIsDisabled (service_builder.rs:289-303)
  │     - #[rpc(openrpc)] 生成的参数解析 (jsonrpc-utils-macros 0.3.0 src/lib.rs:323-353):
  │         • 仅接受 Params::Array 或 Params::None；Params::Map 返回 -32602
  │         • 依次 arr.next() 解析 tx_hash (必填 H256)、verbosity (可选 Option<Uint32>)、only_committed (可选 Option<bool>)
  │         • 注意：不校验多余第 4+ 位置参数（静默忽略）
  │
  ▼ (3) 业务逻辑入口: rpc/src/module/chain.rs:1750-1781 (ChainRpcImpl::get_transaction)
  │     - verbosity 默认值 DEFAULT_GET_TRANSACTION_VERBOSITY_LEVEL = 2 (chain.rs:1629,1757-1759)
  │     - only_committed 默认值 false (chain.rs:1761)
  │     - 分支分发 (chain.rs:1763-1780):
  │         • verbosity == 0 -> get_transaction_verbosity2(...) -> ResponseFormatInnerType::Hex
  │         • verbosity == 1 -> get_transaction_verbosity1(...) -> ResponseFormatInnerType::Json
  │         • verbosity == 2 -> get_transaction_verbosity2(...) -> ResponseFormatInnerType::Json
  │         • 其他 u32 值    -> Err(RPCError::invalid_params("invalid verbosity level")) (-32602)
  │
  ▼ (4) 查询优先级管道 (chain.rs:2184-2280):
  │     [阶段 A: 规范主链存储快照 Snapshot]
  │       • verbosity=1: snapshot.get_transaction_info(&tx_hash) (store/src/store.rs:307-313, 查 COLUMN_TRANSACTION_INFO)
  │       • verbosity=0/2: snapshot.get_transaction_with_info(&tx_hash) (store/src/store.rs:316-342)
  │           - 若 freezer 启用且 0 < block_number < freezer.number()，从 Freezer 读盘并校验 block_hash/tx_hash (L321-336)
  │           - 否则读 COLUMN_BLOCK_BODY (L337-341)
  │       • 命中后计算 cycles (chain.rs:2192-2202, 2240-2250):
  │           - tx_info.is_cellbase() (index == 0) -> None
  │           - 否则查 snapshot.get_block_ext(&block_hash).cycles.get(index.saturating_sub(1))
  │       • 返回 TransactionWithStatus::with_committed(tx_opt, block_number, block_hash, index as u32, cycles, None)
  │         (fee / min_replace_fee / time_added_to_pool 恒为 None)
  │
  │     [阶段 B: only_committed 短路]
  │       • 若 only_committed == true -> 直接返回 TransactionWithStatus::with_unknown()，不访问 tx_pool
  │
  │     [阶段 C: TxPool 查询] (tx-pool/src/service.rs:880-953)
  │       • verbosity=1 -> tx_pool.get_tx_status(tx_hash) -> Message::GetTxStatus (L880-915)
  │           - 查 tx_pool.pool_map.get_by_tx_hash(&hash) (先用 ProposalShortId 再校验完整 tx_hash, pool_map.rs:143-147)
  │           - Status::Proposed -> (TxStatus::Proposed, Some(entry.cycles))
  │           - Status::Pending | Status::Gap -> (TxStatus::Pending, Some(entry.cycles))
  │           - 未命中则查 tx_pool.recent_reject.get(&hash) (5-shard RocksDB TTL, recent_reject.rs:69-74)
  │               • Some(json_str) -> (TxStatus::Rejected(json_str), None)
  │               • None 或 recent_reject 未开启 -> (TxStatus::Unknown, None)
  │           - 回到 chain.rs:2230 用 TransactionWithStatus::omit_transaction(tx_status, cycles) 封装
  │             (**transaction / time_added_to_pool / fee / min_replace_fee 全部置 None**)
  │       • verbosity=0/2 -> tx_pool.get_transaction_with_status(tx_hash) -> Message::GetTransactionWithStatus (L916-953)
  │           - 命中 pool_map:
  │               • Status::Proposed -> (TxStatus::Proposed, min_replace_fee = None)
  │               • Status::Pending | Status::Gap -> (TxStatus::Pending, tx_pool.min_replace_fee(entry))
  │               • 返回 with_status(Some(tx), entry.cycles, entry.timestamp, tx_status, Some(entry.fee), min_replace_fee)
  │           - 未命中 pool_map -> 查 recent_reject -> with_rejected(record) 或 with_unknown()
  │       • (通道发送/DB 读错 -> -1 CKBInternalError, chain.rs:2219-2228, 2268-2277)
  │
  ▼ (5) 响应序列化: util/jsonrpc-types/src/blockchain.rs:571-614
        - TransactionWithStatusResponse::from(tws, Json | Hex)
        - 无 #[serde(skip_serializing_if)]，所有顶层与 tx_status 字段恒定输出（None 序列化为 JSON null）
```

---

### 1.4 完整入参契约

函数签名（`rpc/src/module/chain.rs:657-662`）：
```rust
fn get_transaction(
    &self,
    tx_hash: H256,
    verbosity: Option<Uint32>,
    only_committed: Option<bool>,
) -> Result<TransactionWithStatusResponse>;
```

| 位置 | 参数名 | Rust / JSON 类型 | 是否必填 | 默认值（省略或 `null` 时） | 序列化 / 校验规则（源码依据） |
| --- | --- | --- | --- | --- | --- |
| 0 | `tx_hash` | `H256`（JSON string） | **必填** | 无 | `0x`（小写）前缀 + 精确 64 位十六进制字符（32 字节），允许大小写 `0-9a-fA-F`（`util/fixed-hash/core/src/serde.rs:37-59` + `std_str.rs:26-37`） |
| 1 | `verbosity` | `Option<Uint32>`（JSON string \| `null`） | 可选 | `2`（`chain.rs:1629,1757-1759`） | `0x` 前缀十六进制无符号 32 位整数，禁止冗余前导零（除 `"0x0"` 外不得以 `"0x0..."` 开头，`util/jsonrpc-types/src/uints.rs:56-79`）；业务层仅允许值 `0`、`1`、`2`（`chain.rs:1763-1780`） |
| 2 | `only_committed` | `Option<bool>`（JSON boolean \| `null`） | 可选 | `false`（`chain.rs:1761`） | 标准 JSON 布尔 `true` / `false` 或 `null`；为 `true` 时只查规范主链 `Snapshot`，不查交易池与 `recent_reject` |

---

### 1.5 完整出参 Schema（`TransactionWithStatusResponse`）

定义位于 `util/jsonrpc-types/src/blockchain.rs:571-647` 与 `util/jsonrpc-types/src/lib.rs:79-99`。所有结构体均**未标注** `#[serde(skip_serializing_if)]`，因此 JSON 对象键集合恒定。

| 字段路径 | Rust 类型 | JSON 类型 | 可空性 | 格式 / 枚举值 / 语义说明 |
| --- | --- | --- | --- | --- |
| `transaction` | `Option<ResponseFormat<TransactionView>>` | `object` \| `string` \| `null` | 可为 `null` | `verbosity=2` 且状态为 `pending`/`proposed`/`committed` 时为 `TransactionView` 对象；`verbosity=0` 且处于上述三态时为 `0x` 前缀全小写偶数位 hex 编码的 molecule `packed::Transaction` 字符串；`verbosity=1` 或状态为 `unknown`/`rejected` 时恒为 `null` |
| `transaction.hash` | `H256` | `string` | 非空（对象存在时） | 仅 `verbosity=2` 存在；`0x` + 64 位全小写 hex（`faster_hex::serialize`） |
| `transaction.version` | `Version` (`Uint32`) | `string` | 非空 | 交易版本号，如 `"0x0"` |
| `transaction.cell_deps` | `Vec<CellDep>` | `array` | 非空 | 元素含 `out_point: { tx_hash: H256, index: Uint32 }` 与 `dep_type: "code" \| "dep_group"` |
| `transaction.header_deps` | `Vec<H256>` | `array` | 非空 | 依赖区块头哈希数组 |
| `transaction.inputs` | `Vec<CellInput>` | `array` | 非空 | 元素含 `previous_output: { tx_hash: H256, index: Uint32 }` 与 `since: Uint64` |
| `transaction.outputs` | `Vec<CellOutput>` | `array` | 非空 | 元素含 `capacity: Capacity (Uint64)`、`lock: Script`、`type: Option<Script>`（`Script` 含 `code_hash: H256`, `hash_type: "data"\|"type"\|"data1"\|"data2"`, `args: JsonBytes`） |
| `transaction.outputs_data` | `Vec<JsonBytes>` | `array` | 非空 | 空字节严格为 `"0x"`，非空为 `^0x([0-9a-f]{2})+$` |
| `transaction.witnesses` | `Vec<JsonBytes>` | `array` | 非空 | 同 `outputs_data` |
| `cycles` | `Option<Cycle>` (`Uint64`) | `string` \| `null` | 可为 `null` | `0x` 前缀小写无冗余前导零 hex 整数；`pending`/`proposed` 与普通块非 cellbase `committed` 时有值；cellbase、genesis 全部交易、`unknown`、`rejected` 时为 `null` |
| `time_added_to_pool` | `Option<Uint64>` | `string` \| `null` | 可为 `null` | 交易进入 tx-pool 的 Unix 毫秒时间戳（`unix_time_as_millis()`，`tx-pool/src/component/entry.rs:48-50`）；仅 `verbosity ∈ {0, 2}` 且状态为 `pending`/`proposed` 时有值 |
| `fee` | `Option<Capacity>` (`Uint64`) | `string` \| `null` | 可为 `null` | 交易手续费（单位 Shannon）；仅 `verbosity ∈ {0, 2}` 且状态为 `pending`/`proposed` 时有值；**`committed` 恒为 `null`** |
| `min_replace_fee` | `Option<Capacity>` (`Uint64`) | `string` \| `null` | 可为 `null` | RBF 最小替换费（单位 Shannon）；仅 `verbosity ∈ {0, 2}`、状态为 `pending`（含内部 `Gap`）、开启 RBF（`min_rbf_rate > min_fee_rate`）且求和未溢出时有值 |
| `tx_status` | `TxStatus` | `object` | **非空** | 交易状态对象，固定含以下 5 个键 |
| `tx_status.status` | `Status` | `string` | **非空** | 严格枚举 5 值（`#[serde(rename_all = "lowercase")]`，`blockchain.rs:618-632`）：`"pending"` \| `"proposed"` \| `"committed"` \| `"unknown"` \| `"rejected"` |
| `tx_status.block_number` | `Option<BlockNumber>` (`Uint64`) | `string` \| `null` | 可为 `null` | 仅 `committed` 时有值（规范链块高度，创世块为 `"0x0"`） |
| `tx_status.block_hash` | `Option<H256>` | `string` \| `null` | 可为 `null` | 仅 `committed` 时有值（规范链块哈希） |
| `tx_status.tx_index` | `Option<Uint32>` | `string` \| `null` | 可为 `null` | 仅 `committed` 时有值（交易在块内从 `"0x0"` 开始的下标，cellbase 为 `"0x0"`） |
| `tx_status.reason` | `Option<String>` | `string` \| `null` | 可为 `null` | 仅 `rejected` 时有值；值为**序列化后的 JSON 字符串**（非嵌套 JSON 对象！），反序列化后符合 `PoolTransactionReject` 的 `{"type": "<Variant>", "description": "<Display文本>"}`（`tx-pool/src/component/recent_reject.rs:58-60`、`util/jsonrpc-types/src/pool.rs:294-355`） |

`PoolTransactionReject` 的全部 `type` 枚举值（`util/jsonrpc-types/src/pool.rs:296-332`）：`LowFeeRate`、`ExceededMaximumAncestorsCount`、`ExceededTransactionSizeLimit`、`Full`、`Duplicated`（注：`should_recorded() == false`，正常路径不会落库）、`Malformed`、`DeclaredWrongCycles`、`Resolve`、`Verification`、`Expiry`、`RBFRejected`、`Invalidated`。

---

## 2. 入参逐字段边界分析表

> 共 **26 个** 原子测试点（`GT-IN-01` ~ `GT-IN-26`）。除明确注明外，均以真实节点已存在的 committed/pending 合法交易哈希（记为 `<VALID_TX>`）或全零哈希（记为 `<ZERO_HASH>`）构造请求，严格遵守单错隔离原则。

| 测试点 ID | 目标字段 / 层级 | 输入构造（JSON-RPC `params` 或 HTTP body） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `GT-IN-01` | JSON-RPC 协议层 | 畸形 JSON body（如 `{"jsonrpc":"2.0",`）或非法 UTF-8 字节流 | 帧解析异常 | HTTP 200 JSON-RPC 错误，code `-32700`（`Parse error`）（`rpc/src/server.rs:231-255`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_01_malformed_json_and_utf8` `[truncated_json]` `[empty_body]` `[invalid_utf8]` → `http_resp.status_code == 200` + `assert_jsonrpc_error(-32700)` |
| `GT-IN-02` | JSON-RPC 协议层 | `params` 为非法标量类型（如 `"params": "0x..."` 或 `"params": 123`） | 请求对象无效 | JSON 合法但请求无效，返回 `-32600`（`Invalid request`），区别于畸形 JSON 的 `-32700` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_02_scalar_params_rejected` `[str_params-0x0000000000000000000000000000000000000000000000000000000000000000]` `[int_params-123]` `[bool_params-True]` → `assert_jsonrpc_error(-32600)` |
| `GT-IN-03` | JSON-RPC 协议层 | `params: []` 以及完全省略 `params` 字段（`Params::None`） | 缺必填参数 | code `-32602`，message 精确匹配 `"Missing required parameter \`tx_hash\`"`（`jsonrpc-utils-macros 0.3.0 src/lib.rs:328,337`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_03_missing_tx_hash` `[empty_list-params0]` `[omit_params-params1]` → `assert_jsonrpc_error(-32602)` |
| `GT-IN-04` | JSON-RPC 协议层 | `params: {"tx_hash": "<VALID_TX>"}`（JSON-RPC 2.0 命名对象参数） | 不支持的 `Params::Map` | code `-32602`，message 精确匹配 `"Invalid params: invalid type map, expect an array or null"`（`jsonrpc-utils-macros 0.3.0 src/lib.rs:329`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_04_params_map_rejected` → `assert_jsonrpc_error(-32602)` |
| `GT-IN-05` | JSON-RPC 协议层 | `params: ["<VALID_TX>", "0x2", false, "extra_4th_arg"]`（多余第 4 位置参数） | 协议边界（宏实现行为锁定） | **成功返回**正常 `TransactionWithStatusResponse`（`jsonrpc-utils-macros 0.3.0 src/lib.rs:323-353` 对含尾部 `Option` 的方法仅消费前 3 项，静默忽略多余位置参数；若未来升级宏改为严格拒绝 `-32602`，此用例作为回归哨兵） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_05_extra_4th_positional_arg_ignored` → `result['tx_status']['status'] == 'committed'` + `result['transaction']['hash'] == params_env.committed_tx_hash` |
| `GT-IN-06` | `tx_hash` (`H256`) | `params: ["<VALID_TX_LOWERCASE>"]`（标准 `0x` + 64 位全小写 hex） | 合法基线 | 成功返回匹配交易，响应 `transaction.hash` 为全小写 `0x` + 64 hex | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_06_valid_lowercase_tx_hash` → `result['transaction']['hash'] == params_env.committed_tx_hash` |
| `GT-IN-07` | `tx_hash` (`H256`) | `params: ["0x" + VALID_TX[2:].upper()]` 及大小写混合 hex | 合法等价类（大小写不敏感） | `faster_hex::hex_decode_array` 接受大写 `A-F`（`util/fixed-hash/core/src/std_str.rs:33`），查询命中同一笔交易，且返回响应中的 `transaction.hash` 规范为**全小写** | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_07_uppercase_and_mixed_case_tx_hash` → `result['transaction']['hash'] == lower_hash` |
| `GT-IN-08` | `tx_hash` (`H256`) | `params: ["0x" + "0"*64]`（全零 32 字节合法哈希） | 合法下边界 | 通过 `H256` 校验，返回成功响应 `tx_status.status == "unknown"`（不报错、不返回 `null`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_08_all_zero_hash_lower_bound` → `result['tx_status']['status'] == 'unknown'` |
| `GT-IN-09` | `tx_hash` (`H256`) | 缺 `0x` 前缀（64 位纯 hex）、大写前缀 `"0X" + 64 hex`、仅 `"0x"`、空字符串 `""` | 格式异常（前缀/长度<=2） | code `-32602`，message 含 `"Invalid parameter for \`tx_hash\`: invalid format, expected a 0x-prefixed hex string with 64 digits"`（`util/fixed-hash/core/src/serde.rs:42-47`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_09_tx_hash_format_errors` `[no_0x_prefix]` `[upper_0X_prefix]` `[only_0x]` `[empty_str]` → `assert_jsonrpc_error(-32602)` |
| `GT-IN-10` | `tx_hash` (`H256`) | `0x` + 63 位 hex（少 1 位）、`0x` + 62 位 hex（少 1 字节）、`0x` + 65 位 hex（多 1 位）、`0x` + 66 位 hex（多 1 字节） | 长度边界（64±1 / 64±2） | code `-32602`，message 含 `"Invalid parameter for \`tx_hash\`: invalid length "` 与 `"expected a 0x-prefixed hex string with 64 digits"`（`serde.rs:49-51`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_10_tx_hash_length_boundaries` `[len_62]` `[len_63]` `[len_65]` `[len_66]` → `assert_jsonrpc_error(-32602)` |
| `GT-IN-11` | `tx_hash` (`H256`) | `0x` + 64 字符但含非 hex 字符（如末尾 `'g'`、中间空格 `' '`、负号 `'-'`、非 ASCII 字符） | 非法字符 | code `-32602`，message 含 `"Invalid parameter for \`tx_hash\`: invalid hex bytes: InvalidCharacter"`（`serde.rs:53-58` + `std_str.rs:14-21`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_11_tx_hash_invalid_chars` `[trailing_g]` `[inner_space]` `[inner_minus]` `[non_ascii]` → `assert_jsonrpc_error(-32602)` |
| `GT-IN-12` | `tx_hash` (`H256`) | `params: [null]`、`params: [0]`、`params: [true]`、`params: [{}]`、`params: [[]]` | 错误 JSON 类型 | code `-32602`，message 含 `"Invalid parameter for \`tx_hash\`: invalid type:"` 与 `"expected a 0x-prefixed hex string with 64 digits"` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_12_tx_hash_wrong_json_types` `[null-None]` `[int-0]` `[bool-True]` `[dict-bad_val3]` `[list-bad_val4]` → `assert_jsonrpc_error(-32602)` |
| `GT-IN-13` | `verbosity` (`Option<Uint32>`) | 省略（`[tx_hash]`）与显式 `null`（`[tx_hash, null]`、`[tx_hash, null, null]`） | 缺省等价类 | 均等价于 `verbosity = 2`（`DEFAULT_GET_TRANSACTION_VERBOSITY_LEVEL = 2`，`chain.rs:1629,1757-1759`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_13_verbosity_default_equivalence` → `res == explicit` |
| `GT-IN-14` | `verbosity` (`Option<Uint32>`) | `params: [tx_hash, "0x0"]`、`[tx_hash, "0x1"]`、`[tx_hash, "0x2"]`（仅 2 参，省略第 3 参） | 合法枚举全集 + 2 参调用 | 分别走 `verbosity = 0 / 1 / 2` 分支，且省略的第 3 参默认 `only_committed = false` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_14_verbosity_valid_enum_two_args` → `res_v1['transaction'] is None and res_v1['fee'] is None and (res_v1['cycles'] is not None)` |
| `GT-IN-15` | `verbosity` (`Option<Uint32>`) | `params: [tx_hash, "0x3"]`、`[tx_hash, "0xa"]`、`[tx_hash, "0xA"]`、`[tx_hash, "0xffffffff"]`（`u32::MAX`） | 合法 `Uint32` 但业务越界 | 通过 serde 反序列化，命中 `chain.rs:1779` -> code `-32602`，message 精确为 `"InvalidParams: invalid verbosity level"` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_15_verbosity_out_of_range` `[0x3]` `[0xa]` `[0xA]` `[0xffffffff]` → `assert_jsonrpc_error(-32602)` |
| `GT-IN-16` | `verbosity` (`Option<Uint32>`) | `params: [tx_hash, "0x100000000"]`（`u32::MAX + 1`） | `u32` 整数溢出 | serde 阶段拦截 -> code `-32602`，message 含 `"Invalid Uint32 0x100000000: number too large to fit in target type"`（`util/jsonrpc-types/src/uints.rs:76-78`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_16_verbosity_u32_overflow` `[0x100000000]` `[0xffffffffffffffff]` → `assert_jsonrpc_error(-32602)` |
| `GT-IN-17` | `verbosity` (`Option<Uint32>`) | `params: [tx_hash, "0x00"]`、`[tx_hash, "0x01"]`、`[tx_hash, "0x02"]` | 冗余前导零边界 | code `-32602`，message 含 `"Invalid Uint32 "` 与 `"with redundant leading zeros"`（`uints.rs:68-74`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_17_verbosity_leading_zeros` `[0x00]` `[0x01]` `[0x02]` → `assert_jsonrpc_error(-32602)` |
| `GT-IN-18` | `verbosity` (`Option<Uint32>`) | `params: [tx_hash, "0"]`、`[tx_hash, "2"]`、`[tx_hash, "0x"]`、`[tx_hash, ""]`、`[tx_hash, "0X2"]`、`[tx_hash, "-0x1"]` | 缺 `0x` 前缀 / 长度 < 3 | code `-32602`，message 含 `"without \`0x\` prefix"`（`uints.rs:61-67`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_18_verbosity_missing_prefix` `[0]` `[2]` `[0x]` `[]` `[0X2]` `[-0x1]` → `assert_jsonrpc_error(-32602)` |
| `GT-IN-19` | `verbosity` (`Option<Uint32>`) | `params: [tx_hash, "0x-1"]`、`[tx_hash, "0xg"]`、`[tx_hash, "0x 1"]` | 合法前缀但非法数字/负号 | code `-32602`，message 含 `"Invalid Uint32 "` 与 `"invalid digit found in string"`（`uints.rs:76-78`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_19_verbosity_invalid_digits` `[0x-1]` `[0xg]` `[0x 1]` → `assert_jsonrpc_error(-32602)` |
| `GT-IN-20` | `verbosity` (`Option<Uint32>`) | `params: [tx_hash, "0x+1"]` | Rust `from_str_radix` 正号边界 | **已知 Rust stdlib 行为**：`u32::from_str_radix("+1", 16)` 返回 `Ok(1)`（`uints.rs:76`），当前实现会将其视为 `verbosity = 1` 而非报错（见第 7 节规格确认项） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_20_verbosity_rust_plus_sign` `[0x+1]` → `plus_resp == v1_resp` |
| `GT-IN-21` | `verbosity` (`Option<Uint32>`) | `params: [tx_hash, 0]`、`[tx_hash, 2]`、`[tx_hash, -1]`、`[tx_hash, true]`、`[tx_hash, {}]`、`[tx_hash, []]` | 错误 JSON 类型（含裸数字） | code `-32602`，message 含 `"Invalid parameter for \`verbosity\`: invalid type:"` 与 `"expected a hex-encoded, 0x-prefixed Uint32"`（`uints.rs:51-53,122`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_21_verbosity_wrong_json_types` `[0]` `[2]` `[-1]` `[True]` `[bad_type4]` `[bad_type5]` → `assert_jsonrpc_error(-32602)` |
| `GT-IN-22` | `only_committed` (`Option<bool>`) | 省略（1 参/2 参）、显式 `null`、`false`、`true` | 合法全集 | `null`/省略与 `false` 行为完全等价；`true` 仅查规范链，非 committed 状态均返回 `unknown` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_22_only_committed_valid_values` → `oc_pending['tx_status']['status'] == 'unknown'` |
| `GT-IN-23` | `only_committed` (`Option<bool>`) | `params: [tx_hash, null, "true"]`、`[tx_hash, null, "false"]`、`[tx_hash, null, 0]`、`[tx_hash, null, 1]`、`[tx_hash, null, []]`、`[tx_hash, null, {}]` | 错误 JSON 类型 | code `-32602`，message 含 `"Invalid parameter for \`only_committed\`: invalid type:"` 与 `"expected a boolean"` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_23_only_committed_wrong_types` `[str_true-true]` `[str_false-false]` `[int_zero-0]` `[int_one-1]` `[empty_list-bad_bool4]` `[empty_dict-bad_bool5]` `[empty_string-]` → `assert_jsonrpc_error(-32602)` |
| `GT-IN-24` | 多参错误校验顺序 | (a) `["bad_hash", "0x99", "bad_bool"]`（三参全错）<br>(b) `["<UNKNOWN_HASH>", "0x3", true]`（`only_committed=true` + 越界 `verbosity`） | 校验短路优先级 | (a) 按位置从左到右解析，优先报 `tx_hash` 错误（`jsonrpc-utils-macros` 顺序解析）；(b) `verbosity` 越界校验在 `only_committed` 查询之前（`chain.rs:1763-1780`），仍返回 `-32602` `"InvalidParams: invalid verbosity level"`，而非返回 `unknown` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_24_multi_param_validation_order` → `assert_jsonrpc_error(-32602)` |
| `GT-IN-25` | `tx_hash` (`H256`) | `params: ["0x" + "f"*64]` 及全大写 `["0x" + "F"*64]`（全 F 32 字节上边界哈希） | 合法上边界 | 满足 `b.len() == 66 && &b[0..2] == b"0x"` 且 `H256::from_str` 解析为 `[0xff; 32]`（`util/fixed-hash/core/src/serde.rs:41-58`）；返回成功响应 `tx_status.status == "unknown"`，所有可空字段为 `null` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_25_all_ff_upper_bound_hash` `[0xffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff]` `[0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF]` → `result['tx_status']['status'] == 'unknown'` |
| `GT-IN-26` | `tx_hash` (`H256`) | (a) 前导空白 `" 0x" + "a"*64`；<br>(b) 尾随空白 `"0x" + "a"*64 + " "` 与 `"0x" + "a"*64 + "\n"`；<br>(c) 10KB 超长字符串 `"0x" + "a"*10240` | 空白字符与超长串抗 DoS 边界 | (a) `&b[0..2] != b"0x"` 命中 `serde.rs:42-47` -> `-32602`，message 含 `"Invalid parameter for \`tx_hash\`: invalid format, expected a 0x-prefixed hex string with 64 digits"`；<br>(b) 命中 `serde.rs:49-51` -> `-32602`，message 含 `"Invalid parameter for \`tx_hash\`: invalid length 65, expected a 0x-prefixed hex string with 64 digits"`；<br>(c) O(1) 长度检查命中 `serde.rs:49-51` -> `-32602`，message 含 `"invalid length 10240"`，无内存/CPU 异常放大 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_in_26_tx_hash_whitespace_and_10kb_dos` `[leading_space]` `[trailing_space]` `[trailing_newline]` `[oversized_10kb]` → `assert_jsonrpc_error(-32602)` |

---

## 3. 出参逐字段状态分析表与三维真值矩阵

### 3.1 完整三维真值矩阵：`链/池状态 × verbosity (0 / 1 / 2) × only_committed (false / true)`

> **阅读约定**：
> - 所有表项中 `null` 表示 JSON 中**显式存在该键且值为 `null`**（`TransactionWithStatusResponse` 与 `TxStatus` 无 `skip_serializing_if`）。
> - `HexTx` = `0x` 前缀全小写偶数位 hex 编码的 molecule `packed::Transaction` 字节串，须满足 `^0x([0-9a-f]{2})+$` 且可经 `packed::Transaction::from_slice` 严格解码回原交易。
> - `JsonTx` = `TransactionView` 对象（含 `hash` + `Transaction` 全部 7 字段，且全部 `JsonBytes` 字段满足空字节 `"0x"`、非空全小写偶数位 hex）。
> - `MinRbf` = `sum(entry.fee, all_descendants.fee) + floor(min_rbf_rate * tx_size / 1000)`（单位 Shannon，见 `tx-pool/src/pool.rs:86-127` 与 `util/types/src/core/fee_rate.rs:34-37`），其中 `tx_size = tx.data().serialized_size_in_block()`，**注意 `min_rbf_rate.fee` 直接用 `tx.size` 而非 `weight`**；若 `safe_add` 发生 `u64` 溢出则返回 `None`（`pool.rs:115-126`）。
> - **`only_committed = true` 统一规则**：对所有**非 `committed`** 状态（`unknown` / `pending` / `gap` / `proposed` / `rejected` / `orphan` / `verify_queue` / `fork-only`），无论 `verbosity = 0 / 1 / 2`，`get_transaction` 在阶段 B 直接短路返回 `TransactionWithStatus::with_unknown()`（全部字段为 `null`，`tx_status.status = "unknown"`）；仅对规范主链 `committed` 状态，其返回结果与 `only_committed = false` **逐字节完全一致**。

| 序号 | 链 / 池真实状态 | `only_committed` | `verbosity` | `transaction` | `cycles` | `time_added_to_pool` | `fee` | `min_replace_fee` | `tx_status.status` | `block_number` / `block_hash` / `tx_index` | `tx_status.reason` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| S1 | **Unknown**：从未提交 / 已 `remove_transaction` / 已 `clear_tx_pool` / `orphan` 池 / `verify_queue` / 仅在侧链块 / `recent_reject` 已驱逐或未开启 | `false` / `true` | `0` / `1` / `2` | `null` | `null` | `null` | `null` | `null` | `"unknown"` | 全 `null` | `null` |
| S2 | **Pending（普通单交易，RBF 开启：`min_rbf_rate > min_fee_rate`）** | `false` | `2` | `JsonTx` | `0x<cycles>` | `0x<ts_ms>` | `0x<fee>` | `0x<MinRbf>`（`fee + floor(min_rbf_rate * tx_size / 1000)`） | `"pending"` | 全 `null` | `null` |
| S2' | 同 S2 | `false` | `0` | `HexTx` | `0x<cycles>` | `0x<ts_ms>` | `0x<fee>` | `0x<MinRbf>` | `"pending"` | 全 `null` | `null` |
| S2'' | 同 S2 | `false` | `1` | `null` | `0x<cycles>` | **`null`** | **`null`** | **`null`** | `"pending"` | 全 `null` | `null` |
| S2''' | 同 S2 | `true` | `0` / `1` / `2` | `null` | `null` | `null` | `null` | `null` | `"unknown"` | 全 `null` | `null` |
| S3 | **Pending（RBF 关闭：`min_rbf_rate <= min_fee_rate`）** | `false` | `2` / `0` | `JsonTx` / `HexTx` | `0x<cycles>` | `0x<ts_ms>` | `0x<fee>` | **`null`** | `"pending"` | 全 `null` | `null` |
| S3' | 同 S3 | `false` | `1` | `null` | `0x<cycles>` | `null` | `null` | `null` | `"pending"` | 全 `null` | `null` |
| S4 | **Pending（有子孙依赖链：父 A 被子 B 通过 `input` 或 `cell_dep` 依赖，RBF 开启）** | `false` | `2` / `0` | `JsonTx` / `HexTx` | `0x<cycles>` | `0x<ts_ms>` | `0x<A.fee>` | `0x<A.fee + Σdesc.fee + floor(min_rbf_rate * A.size / 1000)>`（随子孙增删动态变化；溢出则 `null`） | `"pending"` | 全 `null` | `null` |
| S5 | **Gap（已被块提案但尚未满 `proposal_window.closest`，`mine_mode=true`）** | `false` | `2` / `0` | `JsonTx` / `HexTx` | `0x<cycles>` | `0x<ts_ms>` | `0x<fee>` | **`0x<MinRbf>`（非 `null`！）** | **`"pending"`**（对外折叠为 `pending`，`get_pool_tx_detail_info` 为 `"gap"`） | 全 `null` | `null` |
| S5' | 同 S5 | `false` | `1` | `null` | `0x<cycles>` | `null` | `null` | `null` | `"pending"` | 全 `null` | `null` |
| S6 | **Proposed（进入 proposal window `[closest, farthest]`）** | `false` | `2` / `0` | `JsonTx` / `HexTx` | `0x<cycles>` | `0x<ts_ms>`（沿用入池时间） | `0x<fee>` | **`null`**（`service.rs:927-928`） | `"proposed"` | 全 `null` | `null` |
| S6' | 同 S6 | `false` | `1` | `null` | `0x<cycles>` | **`null`** | **`null`** | `null` | `"proposed"` | 全 `null` | `null` |
| S6'' | 同 S6 | `true` | `0` / `1` / `2` | `null` | `null` | `null` | `null` | `null` | `"unknown"` | 全 `null` | `null` |
| S7 | **Proposed 超出窗口回退 Pending（`remove_by_detached_proposal`，`pool.rs:330-353`）** | `false` | `2` / `0` | `JsonTx` / `HexTx` | `0x<cycles>` | `0x<原ts_ms>`（保留原 entry.timestamp） | `0x<fee>` | 恢复为 `0x<MinRbf>`（若 RBF 开启） | `"pending"` | 全 `null` | `null` |
| S8 | **Committed（普通块 `number >= 1` 非 cellbase，`tx_index >= 1`）** | `false` / `true` | `2` / `0` | `JsonTx` / `HexTx` | `0x<block_ext.cycles[index-1]>` | **`null`** | **`null`** | **`null`** | `"committed"` | `0x<num>` / `0x<blk_hash>` / `0x<index>`（`>= "0x1"`） | `null` |
| S8' | 同 S8 | `false` / `true` | `1` | **`null`** | `0x<block_ext.cycles[index-1]>` | `null` | `null` | `null` | `"committed"` | 同 S8 | `null` |
| S9 | **Committed（普通块 `number >= 1` cellbase，`tx_index == 0`）** | `false` / `true` | `2` / `0` / `1` | `JsonTx` / `HexTx` / `null` | **`null`**（`is_cellbase()` 短路） | `null` | `null` | `null` | `"committed"` | `0x<num>` / `0x<blk_hash>` / `"0x0"` | `null` |
| S10 | **Committed（Genesis 创世块 `number == 0`：`tx_index == 0` cellbase 及 `tx_index >= 1` 系统脚本部署交易）** | `false` / `true` | `2` / `0` / `1` | `JsonTx` / `HexTx` / `null` | **`null`**（`tx_index==0` 因 cellbase；**`tx_index>=1` 因 `store/src/db.rs:182` 初始化 `BlockExt.cycles = Some(vec![])`**！） | `null` | `null` | `null` | `"committed"` | `"0x0"` / `0x<genesis_hash>` / `"0x0"` 或 `"0x1"`... | `null` |
| S11 | **Rejected（在 `recent_reject` 中且不在规范链/交易池中）** | `false` | `0` / `1` / `2` | `null` | `null` | `null` | `null` | `null` | `"rejected"` | 全 `null` | JSON 字符串 `'{"type":"<Variant>","description":"<msg>"}'` |
| S11' | 同 S11 | `true` | `0` / `1` / `2` | `null` | `null` | `null` | `null` | `null` | **`"unknown"`** | 全 `null` | **`null`** |
| S12-A | **Reorg 后：原 committed 普通交易无冲突，不在新链提案窗口** | `false` | `2` / `0` | `JsonTx` / `HexTx` | `0x<cycles>` | **`0x<新ts_ms>`**（`readd_detached_tx` 经 `TxEntry::new` 刷新） | `0x<fee>` | `0x<MinRbf>`（若 RBF 开启） | `"pending"` | 全 `null` | `null` |
| S12-B | **Reorg 后：原 committed 普通交易无冲突，但 `ProposalShortId` 在新链 proposal window** | `false` | `2` / `0` | `JsonTx` / `HexTx` | `0x<cycles>` | `0x<新ts_ms>` | `0x<fee>` | `null` | `"proposed"` | 全 `null` | `null` |
| S12-C | **Reorg 后：原 committed 普通交易与新主链冲突（输入已死/费率不符/验证失败）** | `false` | `0` / `1` / `2` | `null` | `null` | `null` | `null` | `null` | **`"unknown"`**（`readd_detached_tx` 静默跳过，**不写 `recent_reject`**，`process.rs:896-920`） | 全 `null` | `null` |
| S12-D | **Reorg 后：原 committed 区块 cellbase 交易** | `false` | `0` / `1` / `2` | `null` | `null` | `null` | `null` | `null` | `"unknown"`（`process.rs:824` `skip(1)` 不回池） | 全 `null` | `null` |
| S12-E | **Reorg 后：原 committed 交易被新主链重新打包确认（新块/新高度/新索引）** | `false` / `true` | `2` / `0` / `1` | `JsonTx` / `HexTx` / `null` | `0x<cycles>` | `null` | `null` | `null` | `"committed"` | **更新为新主链** `block_number`/`block_hash`/`tx_index` | `null` |
| S12-F | **Reorg 后：原池内交易的 `header_dep` 指向被回滚区块** | `false` | `0` / `1` / `2` | `null` | `null` | `null` | `null` | `null` | **`"rejected"`**（`resolve_conflict_header_dep` 触发 `call_reject`） | 全 `null` | `'{"type":"Resolve","description":"Resolve failed OutPoint(InvalidHeader(...))"}'` |

---

### 3.2 跨接口一致性 Oracle 清单（挂钩 `INV-POOL-*` 与 `INV-CHAIN-*`）

| 挂钩不变量 ID | 校验维度 | 交叉比对 RPC 接口 | 必须满足的精确不变量 |
| --- | --- | --- | --- |
| **`INV-CHAIN-01`** | 区块头与主链哈希一致 | `get_block_hash(block_number)` / `get_header_by_number(block_number)` | `get_block_hash(tx_status.block_number) == tx_status.block_hash == header.hash` |
| **`INV-CHAIN-02`** | 交易体、索引与周期数（Committed） | `get_block(block_hash, "0x2", true)` / `get_block_by_number(block_number, "0x2", true)` | `block.transactions[tx_index]` 与 `get_transaction(tx_hash, "0x2").transaction` 全字段相等；对普通块 `tx_index >= 1`：`block_with_cycles.cycles[tx_index - 1] == get_transaction(tx_hash).cycles`；`tx_index == 0` 或 genesis 块时 `cycles == null` |
| **`INV-CHAIN-03`** | 侧链隔离 | `get_fork_block(fork_hash)` | 侧链独有交易在 `get_fork_block` 中存在，但 `get_transaction(tx_hash)` 严格返回 `"unknown"` |
| **`INV-POOL-01`** | 交易池统计一致性 | `tx_pool_info()` / `get_raw_tx_pool(true)` | `tx_pool_info` 的 `pending`/`proposed`/`total_tx_size`/`total_tx_cycles` 与 `get_raw_tx_pool(true)` 逐笔汇总一致，池中每笔交易在 `get_transaction` 中均可查到对应非 `unknown` 态 |
| **`INV-POOL-02`** | 池内状态、费率、周期与时间戳 | `get_raw_tx_pool(true)` / `get_pool_tx_detail_info(tx_hash)` / `estimate_cycles(tx)` | `entry_status ∈ {"pending", "gap"}` <-> `tx_status.status == "pending"`；`entry_status == "proposed"` <-> `tx_status.status == "proposed"`；`orphan > 0` 时孤儿 tx 返回 `"unknown"`；`fee`/`cycles`/`time_added_to_pool` 与 `get_raw_tx_pool(true)`/`get_pool_tx_detail_info`/`estimate_cycles` 严格相等 |
| **`INV-POOL-03`** | `min_replace_fee` 独立计算 | `tx_pool_info()` + `get_raw_tx_pool(true)` + `get_transaction(tx_hash, "0x0")` | 用 `verbosity=0` 解码字节长度 + 4 字节（`serialized_size_in_block` = `raw_tx_bytes.len() + 4`，或直接取 `raw_tx_pool[pending][tx_hash].size`）与 `tx_pool_info().min_rbf_rate` 独立算 `sum(self + descendants fee) + floor(min_rbf_rate * size / 1000)`，与 `min_replace_fee` 逐 Shannon 相等 |
| **`INV-POOL-04`** | 预检与实操一致性 | `test_tx_pool_accept(tx)` / `send_transaction(tx)` | `test_tx_pool_accept` 返回的 `cycles`/`fee` 与实际 `send_transaction` 入池后 `get_transaction` 返回的 `cycles`/`fee` 完全一致 |
| **`INV-POOL-05`** | 拒绝落库与非落库边界 | `send_transaction` / `remove_transaction` / `clear_tx_pool` | 经 `after_process` 且 `should_recorded() == true` 的拒绝在 `get_transaction` 体现为 `"rejected"` + 合法 JSON `reason`；`Duplicated`、`non_contextual_verify` 提前拒绝、`remove_transaction`、`clear_tx_pool`、Reorg 冲突静默丢弃均不污染 `recent_reject` |

---

### 3.3 出参逐字段原子测试点表

> 共 **22 个** 原子测试点（`GT-OUT-01` ~ `GT-OUT-22`）。

| 测试点 ID | 目标字段 / 行为 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `GT-OUT-01` | 顶层与 `tx_status` Schema 完整性 | 在 `unknown`、`pending`、`proposed`、`committed`、`rejected` 五种状态下分别检查原始 JSON 响应键集合 | 顶层精确包含 6 键：`transaction`, `cycles`, `time_added_to_pool`, `tx_status`, `fee`, `min_replace_fee`；`tx_status` 精确包含 5 键：`status`, `block_number`, `block_hash`, `tx_index`, `reason`；缺失值必须显式为 `null`，不得漏键 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_single_tx_lifecycle_and_verbosity_matrix` → `assert_tx_verbosity_triplet` |
| `GT-OUT-02` | `transaction` (`verbosity=2`) | 查询 `pending`/`proposed`/`committed` 交易（含空与 65/66B `args`/`outputs_data`/`witnesses` 及 `type=null`/非空 `type`） | 返回 `TransactionView` 对象，`hash` 与入参一致（全小写），全部子字段与提交交易及 `get_block` 一致；空 `JsonBytes` 严格为 `"0x"`，非空严格为全小写偶数位 `^0x([0-9a-f]{2})+$` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_single_tx_lifecycle_and_verbosity_matrix` → `view['transaction'] == {**tx_dict, 'hash': tx_hash}` + `block['transactions'][int(status['tx_index'], 16)] == view['transaction']` |
| `GT-OUT-03` | `transaction` (`verbosity=0`) | 查询 `pending`/`proposed`/`committed` 交易的 `verbosity="0x0"` | `result.transaction` 为 `0x` 前缀全小写偶数位 hex 字符串；独立 molecule `Transaction` 解码后字节与原交易逐字节一致，且 `calc_tx_hash() == tx_hash`；且 `cycles`/`time_added_to_pool`/`fee`/`min_replace_fee`/`tx_status` 与 `verbosity=2` **完全一致** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_single_tx_lifecycle_and_verbosity_matrix` → `client.get_transaction(tx_hash, '0x0', False)['transaction'] == '0x' + pack_transaction(tx_dict).hex()` + `assert_tx_verbosity_triplet`<br>- [x] `test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py::test_real_node_pure_python_tx_full_lifecycle` → `client.get_transaction(rpc_hash, '0x0', False)['transaction'] == expected_raw_hex` |
| `GT-OUT-04` | `transaction` 及池元数据 (`verbosity=1`) | 对 `pending`、`proposed`、`committed` 交易分别调用 `verbosity="0x1"` | `transaction` 恒为 `null`；**`pending`/`proposed` 下 `time_added_to_pool`、`fee`、`min_replace_fee` 亦全部为 `null`**（`TransactionWithStatus::omit_transaction`），但 `cycles` 与 `tx_status` 保持完整准确 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_single_tx_lifecycle_and_verbosity_matrix` → `assert_tx_views_reconciled` |
| `GT-OUT-05` | `cycles`（普通交易全生命周期） | 跟踪同一笔普通交易 `pending -> proposed -> committed` | 三态均返回非空 `0x` hex，且与 `estimate_cycles`、`get_raw_tx_pool(true)` 及 `get_block(..., with_cycles=true)` 的对应项严格相等（`INV-CHAIN-02`/`INV-POOL-02`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_single_tx_lifecycle_and_verbosity_matrix` → `_assert_single_tx_stages` |
| `GT-OUT-06` | `cycles`（普通块 cellbase） | 查询高度 `>= 1` 区块的 cellbase 交易（`tx_index = "0x0"`） | `tx_status.status == "committed"`、`tx_index == "0x0"`、`block_number`/`block_hash` 正确，且 `cycles == null` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_cold_start_genesis_and_pool_ready` → `cb1_triplet['0x2']['tx_status']['block_number'] == '0x1'` |
| `GT-OUT-07` | `cycles`（Genesis 创世块全部交易） | 查询高度 `0` 创世块的 cellbase（`tx_index = "0x0"`）与非 cellbase 系统脚本部署交易（`tx_index = "0x1"`） | 两者均 `status == "committed"`、`block_number == "0x0"`、`block_hash == genesis_hash`、`tx_index` 分别为 `"0x0"`/`"0x1"`，且**两者 `cycles` 均为 `null`**（核验 `BlockExt.cycles = Some(vec![])` 行为） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_cold_start_genesis_and_pool_ready` → `triplet['0x2']['cycles'] is None` |
| `GT-OUT-08` | `time_added_to_pool` | 查询 `pending` -> `proposed` -> `committed` 的时间戳变化 | `pending` 时为合法 Unix 毫秒时间戳（与系统时间接近）且严格等于 `get_raw_tx_pool(true)` 和 `get_pool_tx_detail_info` 的 `timestamp`；进入 `proposed` 后保持不变；`committed` 后变为 `null` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_single_tx_lifecycle_and_verbosity_matrix` → `int(snap_s.tx_views[rpc_hash]['time_added_to_pool'], 16) == ts_pending` |
| `GT-OUT-09` | `fee` | 构造明确已知手续费（`sum(inputs) - sum(outputs)`）的交易，跟踪 `pending -> proposed -> committed` | `pending` 与 `proposed` 在 `verbosity=0/2` 下严格等于精确手续费（与 `get_raw_tx_pool(true)` 一致）；`committed` 后变为 `null` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_single_tx_lifecycle_and_verbosity_matrix` → `assert_tx_views_reconciled` |
| `GT-OUT-10` | `min_replace_fee`（单交易精确公式） | 在默认 RBF 开启节点提交单笔 `pending` 交易 | `min_replace_fee == fee + floor(min_rbf_rate * tx_size_in_block / 1000)`，逐 Shannon 精确相等（用 `get_raw_tx_pool(true)` 的 `size` 与 `tx_pool_info().min_rbf_rate` 独立验算，`INV-POOL-03`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_single_tx_lifecycle_and_verbosity_matrix` → `int(snap_p.tx_views[rpc_hash]['min_replace_fee'], 16) == calc_min_replace_fee(tx_meta[0], 0, tx_meta[1], int(info_after['min_rbf_rate'], 16))` |
| `GT-OUT-11` | `min_replace_fee`（祖先/子孙链动态更新） | 先发父交易 A，再发消费 A 输出的子交易 B 及通过 `cell_dep` 依赖 A 的子交易 C；随后移除 C | 发 B/C 后 A 的 `min_replace_fee` 精确等于 `A.fee + B.fee + C.fee + floor(min_rbf_rate * A.size / 1000)`；B/C 各自的 `min_replace_fee` 仅含自身 fee；`remove_transaction(C)` 后 A 的 `min_replace_fee` 回落扣除 `C.fee` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_ancestor_dag_sort_rank_and_weight_formulas` → `int(assert_pool_snapshot_consistent(client).tx_views[hashes[0]]['min_replace_fee'], 16) == rbf_before - 8000` |
| `GT-OUT-12` | `min_replace_fee`（`Gap` vs `Proposed` 切换） | 挖矿使交易的 `ProposalShortId` 刚进区块 proposals（处于 `Gap`，`pool_tx_detail_info.entry_status == "gap"`），再挖矿使其进入 `Proposed` | `Gap` 阶段：`tx_status.status == "pending"` 且 **`min_replace_fee` 仍非 `null`**；进入 `Proposed` 后：`tx_status.status == "proposed"`、`fee != null`、**`min_replace_fee == null`** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_single_tx_lifecycle_and_verbosity_matrix` → `(snap_s.tx_views[rpc_hash]['min_replace_fee'] is None) is expect_mrbf_null` |
| `GT-OUT-13` | `tx_status.block_number` & `block_hash` & `tx_index`（多交易区块） | 单区块内打包 `>= 3` 笔非 cellbase 交易，逐笔查询 | 同一区块所有交易 `block_hash`/`block_number` 相同且与 `get_block_by_number` 一致；`tx_index` 严格从 `"0x0"`（cellbase）递增至 `"0x1"`, `"0x2"`, `"0x3"` 并与 `block.transactions` 数组下标逐一对应 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preproposed_gap_proposed_expiry_and_multi_tx_block` → `_verify_multi_tx_block_commit` |
| `GT-OUT-14` | `tx_status = unknown`（未见过交易） | 查询随机生成的不存在 32 字节 hash | `status == "unknown"`，其余所有可空字段均为 `null` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_cold_start_genesis_and_pool_ready` → `assert_tx_verbosity_triplet` |
| `GT-OUT-15` | `tx_status = unknown`（主动移除与清池） | 对 `pending` 交易执行 `remove_transaction(tx_hash)`；另对一批 `pending`/`proposed` 交易执行 `clear_tx_pool()` | 两者均导致交易变为 `"unknown"`（**而非 `"rejected"`**，`reason == null`）；且 `clear_tx_pool()` **不会清除**此前已写入 `recent_reject` 的 `"rejected"` 记录 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_remove_clear_dirty_template_revival_and_8_point_reconcile` → `_verify_remove_states_and_dirty_template` + `_verify_clear_tx_pool_and_resubmit` + `_assert_recent_reject`<br>- [x] `test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py::test_real_node_parent_child_live_cells_and_multi_output_rbf` → `assert_block_template_consistent` + `assert_tx_verbosity_triplet` |
| `GT-OUT-16` | `tx_status = unknown`（`orphan` 孤儿池与 `verify_queue`） | 通过多节点同步/交易广播使缺失父交易的子交易停留在 `orphan` 池（`tx_pool_info().orphan >= 1`），调用 `get_transaction` | 返回 `status == "unknown"`（`GetTransactionWithStatus` 不查 `orphan` / `verify_queue`）；补发父交易唤醒后才变为 `"pending"` | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_orphan_pool_isolation_clear_remove_and_wakeup` → `assert_tx_verbosity_triplet` + `_assert_orphan_wakeup_and_reconcile` |
| `GT-OUT-17` | `tx_status = rejected`（RBF 被替换及连带后代） | 用更高费率新交易替换池中交易 A（A 含子交易 A_child） | A 与 A_child 均变为 `status == "rejected"`、`transaction == null`、`cycles == null`、`fee == null`、`min_replace_fee == null`、`time_added_to_pool == null`；`reason` 可 `json.loads` 解析出 `type == "RBFRejected"` 且 `description` 含新交易 hash | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_rbf_lifecycle_rules_proposed_and_conflicts_cache` → `_verify_rbf_descendants_and_multi_conflict`<br>- [x] `test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py::test_real_node_parent_child_live_cells_and_multi_output_rbf` → `pool_asserter.assert_inv_pool_05_reject_boundary` |
| `GT-OUT-18` | `tx_status = rejected`（链上块双花 / 消费 `cell_dep`） | 池内存在交易 T1（消费 UTXO X）与 T2（以 UTXO Y 为 `cell_dep`）；通过直接提交区块将冲突交易上链消费 X 与 Y | T1 与 T2 均变为 `status == "rejected"`，`reason` JSON 解析为 `type == "Resolve"` 且 `description` 含 `Dead`（`pool_map.rs:328-355`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_input_validation_resolve_verify_and_reject_recording` → `_verify_inputs_and_onchain_double_spend` |
| `GT-OUT-19` | `tx_status = rejected`（提交即被拒：`LowFeeRate` / `Verification` / `Malformed` / `Resolve`） | 通过 `send_transaction` 或 `send_test_transaction` 提交低费率、脚本超 cycles/失败、cellbase-like 或输入已死交易（被拒报错后），再用 `get_transaction` 查询 | 凡经 `after_process` 且 `should_recorded() == true` 的拒绝均写入 `recent_reject`：`get_transaction` 返回 `status == "rejected"` 且 `reason` JSON 的 `type` 分别匹配 `"LowFeeRate"` / `"Verification"` / `"Resolve"`（注：`non_contextual_verify` 阶段直接返回 Err 的 `Malformed`/`ExceededTransactionSizeLimit` 不会经过 `after_process`，因而 `get_transaction` 为 `"unknown"`，须在用例中区分验证） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_input_validation_resolve_verify_and_reject_recording` → `_verify_fee_and_committed_resend` + `_verify_witnesses` + `_verify_inputs_and_onchain_double_spend` + `_verify_capacity_and_stage_splits` + `_assert_recent_reject` |
| `GT-OUT-20` | `tx_status` 反例：`Duplicated` 与 `v0.211.0` CPU 超时拒绝不写 `recent_reject` | (a) 对已在池中的交易重复 `send_transaction`（报 `-1107` `Duplicated`）；(b) `v0.211.0` 下触发 `ExcessiveVerifyTime` | (a) 原池中交易状态不受污染仍为 `pending`/`proposed`，移除后再查仍为 `unknown` 而非 `rejected`（`Reject::Duplicated.should_recorded() == false`）；(b) `v0.211.0` 下 CPU 预算拒绝不写 `recent_reject`，保持 `unknown` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l1_duplicated_no_recent_reject_and_batch_chain` → `assert_jsonrpc_error(-1107)` + `_assert_recent_reject` |
| `GT-OUT-21` | `only_committed = true` 过滤全覆盖 | 对处于 `pending`、`gap`、`proposed`、`rejected`、`unknown` 的交易传入 `only_committed = true`（配 `verbosity = 0 / 1 / 2`） | 全部返回 `status == "unknown"`，所有可空字段为 `null`（特别注意 `rejected` 交易的 `reason` 亦被屏蔽为 `null`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_single_tx_lifecycle_and_verbosity_matrix` → `assert_tx_verbosity_triplet` + `_assert_single_tx_stages` |
| `GT-OUT-22` | 非规范侧链交易隔离 | 构造同高度或更低总难度的合法侧链块（含侧链独有交易 `tx_fork`），先经 `get_fork_block` 确认已入库，再查 `get_transaction(tx_fork)`（`only_committed = false / true`） | 均返回 `status == "unknown"`（`COLUMN_TRANSACTION_INFO` 仅索引规范主链，`INV-CHAIN-03`） | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_dual_node_side_chain_and_reorg_six_states` → `tx_fork.tx_hash in [tx['hash'] for tx in fork_resp['transactions']]` + `assert_tx_verbosity_triplet` |

---

## 4. 参数联动、尺度边界、状态流转与 `ckb.toml` 配置联动矩阵

### 4.0 参数联动邻接矩阵（`Ø / S / M / P`）与双边界碰撞表

#### 4.0.1 源码级 5 因子邻接矩阵

考察影响 `get_transaction` 行为的全部 5 个核心因子：`tx_hash`、`verbosity`、`only_committed`、`链/池状态（Chain/Pool State）`、`min_rbf_rate / min_fee_rate（RBF 配置）`。

| 因子 | `tx_hash` | `verbosity` | `only_committed` | `链/池状态` | `min_rbf_rate / min_fee_rate` |
| --- | --- | --- | --- | --- | --- |
| **`tx_hash`** | — | **`P`**（位置 0 先于位置 1 反序列化） | **`P`**（位置 0 先于位置 2 反序列化） | **`S`**（哈希定位规范链/池/拒绝表中的唯一条目） | **`Ø`**（完全独立，剪枝） |
| **`verbosity`** | **`P`** | — | **`P` / `M`**（`verbosity` 越界校验早于 `only_committed` 短路；`verbosity=1` 与 `only_committed=true` 均抑制池元数据输出） | **`S` / `M`**（`verbosity=0/2` 控制 `HexTx`/`JsonTx`；`verbosity=1` 在 `pending`/`proposed` 态隐式遮蔽 `fee`/`min_replace_fee`/`time_added_to_pool`） | **`M`**（`verbosity=1` 直接走 `GetTxStatus` 遮蔽 `min_replace_fee`，跳过 `tx_pool.min_replace_fee()` 计算） |
| **`only_committed`** | **`P`** | **`P` / `M`** | — | **`M`**（`only_committed=true` 在阶段 B 直接短路所有非 `committed` 态，包括屏蔽 `rejected.reason`） | **`M`**（`only_committed=true` 跳过阶段 C 池查询，完全遮蔽 RBF 配置影响） |
| **`链/池状态`** | **`S`** | **`S` / `M`** | **`M`** | — | **`S`**（仅 `Status::Pending`/`Status::Gap` 计算 `min_replace_fee`；`Proposed`/`Committed`/`Rejected`/`Unknown` 恒 `null`） |
| **`min_rbf_rate / min_fee_rate`** | **`Ø`** | **`M`** | **`M`** | **`S`** | — |

#### 4.0.2 非独立对组合策略与双边界碰撞（Boundary × Boundary）表

- **剪枝结论**：`tx_hash × (min_rbf_rate/min_fee_rate)` 为 `Ø`，无需乘积；核心 3 维 `(状态 × verbosity × only_committed)` 枚举空间有限，在 3.1 节与 `GT-ST-12` 中实施 **100% 笛卡尔积全覆盖**。
- **`S / M / P` 定向双边界碰撞清单**：

| 碰撞编号 | 关系类型 | 双边界碰撞组合 | 源码依据与预期真值 | 落地关联测试点 |
| --- | --- | --- | --- | --- |
| `COL-01` | `P` + `S` | `tx_hash = 0x00..00`（下边界）或 `0xff..ff`（上边界）× `verbosity = null` × `only_committed = null` | `H256` 极值 + 双可选参显式 `null`（等价 `verbosity=2, only_committed=false`），正常返回 `"unknown"` 全 `null` 对象 | `GT-IN-08`、`GT-IN-25`、`GT-IN-13`、`GT-IN-22` |
| `COL-02` | `P` | `tx_hash = <UNKNOWN_HASH>` × `verbosity = "0x3"`（最小越界）× `only_committed = true` | `chain.rs:1763-1780` 先校验 `verbosity` 后查存储，必须返回 `-32602 "InvalidParams: invalid verbosity level"`，不得被 `only_committed=true` 吞掉而返回 `"unknown"` | `GT-IN-24` |
| `COL-03` | `M` | `verbosity = "0x1"` × `Status::Pending / Gap / Proposed`（含 RBF 开启）× `only_committed = false` | `chain.rs:2218-2230` 走 `omit_transaction`，将 `transaction`/`fee`/`min_replace_fee`/`time_added_to_pool` 全部遮蔽为 `null`，但保留 `cycles` | `GT-OUT-04`、`GT-ST-12` |
| `COL-04` | `M` | `only_committed = true` × `Status::Rejected`（`recent_reject` 中存在 `reason`）× `verbosity = 0/1/2` | `chain.rs:2214-2216,2263-2265` 在阶段 B 直接短路返回 `with_unknown()`，遮蔽 `tx_status.reason` 为 `null` | `GT-OUT-21`、`GT-ST-12` |
| `COL-05` | `S` | `min_rbf_rate == min_fee_rate`（RBF 临界相等）× `Status::Pending` × `verbosity = 0 / 2` | `pool.rs:81-83` 判定 `min_rbf_rate > min_fee_rate` 为 `false`，`fee != null` 但 `min_replace_fee == null` | `GT-CFG-04` |
| `COL-06` | `S`（溢出边界） | 高 fee 祖先/子孙链累加 `replaced_sum_fee + extra_rbf_fee > u64::MAX` × RBF 开启 × `Status::Pending` | `pool.rs:109-126` 经 `Capacity::safe_add` 溢出后记录 `error!` 日志并**优雅降级返回 `min_replace_fee == null`**（不 panic、不报 `-1`）。注：`u64::MAX ≈ 1.84 × 10^19` shannons（约 184B CKB），超过默认 dev 链初始发行量，黑盒 E2E 仅在自定义 dev Chain Spec 注入超高容量创世 Cell 时可触发（作为 L2 可选专项或对照 Rust 单测锁定） | 关联 `GT-OUT-11`（注记于第 7 节） |

---

### 4.1 Tx Size & Block Size 尺度边界专项（`GT-SC-*`）

> 共 **5 个** 原子测试点（`GT-SC-01` ~ `GT-SC-05`）。严格对照 CKB 常数：`TRANSACTION_SIZE_LIMIT = 512_000`（`util/types/src/core/tx_pool.rs:309`）、`MAX_BLOCK_BYTES = 597_000`（`spec/src/consensus.rs:72-83`）、`MAX_BLOCK_PROPOSALS_LIMIT = 1_500`（`spec/src/consensus.rs:89`）。

| 测试点 ID | 尺度维度 | Producer（样本生产入口） | 撑大来源与精确构造 | 预期行为与源码核验依据 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `GT-SC-01` | **池上限临界大交易**<br>`tx_size == 512_000 B` | `send_transaction` | 精确构造 `tx.data().serialized_size_in_block() == 512_000` 的合法交易（按需分别覆盖 `outputs_data` 撑大与 `witnesses`/多 `inputs`/`outputs`/`deps` 撑大变体），附带足额 `fee >= floor(min_fee_rate * 512_000 / 1000)` | 1. `send_transaction` 通过 `non_contextual_verify`（`tx-pool/src/util.rs:70-76`，`512_000 <= 512_000`）成功入池；<br>2. 在 `pending` 与打包上链 `committed` 两态下分别调用 `get_transaction(tx_hash, "0x0" / "0x1" / "0x2")`：响应完整无截断、`verbosity=0` molecule 解码逐字节一致；<br>3. `pending` 时 `min_replace_fee == fee + floor(min_rbf_rate * 512_000 / 1000)` 逐 Shannon 精确相等（`INV-POOL-03`） | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_512kb_boundary_and_five_bloat_sources` → `serialized_size_in_block(tx_dict) == TX_SIZE_LIMIT` + `assert_tx_verbosity_triplet` |
| `GT-SC-02` | **池上限超限交易**<br>`tx_size == 512_001 B` | `send_transaction` | 在 `GT-SC-01` 基础上增加 1 字节载荷，使 `serialized_size_in_block() == 512_001` | 1. `send_transaction` 在 `non_contextual_verify`（`tx-pool/src/util.rs:71-76`）被拒，返回错误码 `-1110`（`PoolRejectedTransactionBySizeLimit`，`rpc/src/error.rs:113,191-193`）；<br>2. 因在 `tx-pool/src/process.rs:412` 提前返回，不经过 `after_process`，**不写入 `recent_reject`** -> 随后调用 `get_transaction` 返回 **`status == "unknown"`**（`reason == null`，`INV-POOL-05`） | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_512001b_and_597001b_size_rejection_boundaries` → `assert_jsonrpc_error(-1110)` + `TxPoolAsserter(client).assert_inv_pool_05_reject_boundary` |
| `GT-SC-03` | **共识与池上限夹缝大交易**<br>`512_000 < tx_size < 597_000`（~550KB）及 **Reorg 回滚** | **`submit_block`**（绕过交易池） | 构造两笔 ~550KB 夹缝交易经 `submit_block` 直接上链（块总大小 `<= 597_000` 通过 `BlockBytesVerifier`，`verification/src/block_verifier.rs:325-330`）：<br>• **T_gap_high**：足额手续费（`fee >= min_fee_rate.fee(tx_size)`）且 `cycles <= max_tx_verify_cycles`；<br>• **T_gap_low**：零/低手续费（`fee < min_fee_rate.fee(tx_size)`）<br>先验证两笔上链后 `get_transaction` 均返回 `"committed"`（`verbosity=0/1/2` 无截断），再通过更长不含两笔交易的主链触发 **Reorg** | **【灰盒源码实证真值】**核验 `tx-pool/src/process.rs:885-922`：`readd_detached_tx` **未调用 `non_contextual_verify` / `TRANSACTION_SIZE_LIMIT` 校验**，仅依次执行 `resolve_tx`（L896）-> `check_tx_fee`（L897）-> `verify_rtx(max_tx_verify_cycles)`（L903-911）-> `_submit_entry`（L914，`pool_map.rs:208-229`）：<br>1. **T_gap_low** 在 `check_tx_fee` 失败被静默丢弃（不写 `recent_reject`）-> Reorg 后 `get_transaction(T_gap_low)` 变为 **`"unknown"`**；<br>2. **T_gap_high** 绕过 `512_000B` 池上限进入 `tx_pool` -> Reorg 后 `get_transaction(T_gap_high)` 变为 **`"pending"`**（或 `"proposed"`）；随后优雅重启节点，`load_persisted_data`（`tx-pool/src/service.rs:444-452`）经 `submit_local_tx` -> `non_contextual_verify` 最终拒收该超限交易 -> 重启后变为 **`"unknown"`**（该 Reorg 绕过行为已登记至第 7 节规格风险项！） | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_550kb_gap_tx_reorg_bypass_restart_and_fee_stats` → `assert_tx_verbosity_triplet`<br>- [x] `test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py::test_real_node_sized_tx_outputs_data_and_witnesses_secp256k1` → `client.get_transaction(large_hash, '0x0', True)['transaction'] == '0x' + pack_transaction(tx_550k).hex()` |
| `GT-SC-04` | **满块、高 `tx_index` 与满提案**<br>`MAX_BLOCK_BYTES = 597_000` & `MAX_BLOCK_PROPOSALS_LIMIT = 1_500` | `submit_block` / `generate_block` | (a) 构造空块（仅 cellbase）、单大交易满块（~550KB）与**数百/近千笔小交易贴近 `597_000 B` 的满块**（如 800–950 笔小交易）；另构造 `597_001 B` 超限块对照；<br>(b) 构造含精确 `1_500` 个 proposals 的区块（`block_verifier.rs:297-304`） | (a) 满块上链后抽查首/中/尾高 `tx_index`（如 `"0x0"`, `"0x1"`, `"0x180"`, `"0x300+"`）：`tx_index` 严格连续递增，且每笔非 cellbase 交易的 `get_transaction.cycles == get_block(block_hash, "0x2", true).cycles[tx_index - 1]`（`INV-CHAIN-02`）；`597_001 B` 超限块被拒，块内交易在 `get_transaction` 中保持 `"unknown"`；<br>(b) `1_500` proposals 块成功推进目标交易状态进入 `gap`/`proposed` | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_full_block_high_tx_index_proposals_and_pool_batch_scale` → `_verify_full_block_and_oversize_rejection` |
| `GT-SC-05` | **大 `witnesses`/`outputs_data` 交易 × RPC 传输体上限与 Batch 边界** | `send_transaction` / `submit_block` | 构造大 `witnesses`（~500KB，注意 `witnesses` 不改变 `tx_hash` 但计入 `serialized_size_in_block` 且在 JSON 中 hex 2× 膨胀至 ~1.0MB+）与大 `outputs_data` 交易；分别在 HTTP/WS/TCP 下查单笔 `get_transaction(verbosity=0/2)`，并构造超 2 MiB 的 `get_transaction` Batch 请求及修改 `rpc.max_request_body_size` 对照 | 1. 单笔 `512_000 B` 交易经 HTTP/WS/TCP 的 `get_transaction(verbosity=0)`（约 1.03MB JSON < 2 MiB）完整返回且三传输层一致；<br>2. **【源码实证陷阱】**`rpc/src/server.rs:119-129` 迁移 `axum 0.8.9` 后未绑定 `rpc.max_request_body_size`，HTTP 实际由 Axum 默认 `DefaultBodyLimit` = **2 MiB** 拦截至 HTTP `413 Payload Too Large`；TCP 由 `LinesCodec::new_with_max_length(2 * 1024 * 1024)`（`server.rs:165`）限制单行 **2 MiB**。测试用例须显式验证 2 MiB 实测边界并标注 `rpc.max_request_body_size` 配置失效风险（见第 7 节） | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_rpc_2mib_body_limit_across_http_ws_and_tcp` → `_verify_512kb_three_transports` |

---

### 4.2 跨状态转换、优先级、持久性与多传输层测试点（`GT-ST-*`）

> 共 **12 个** 原子测试点（`GT-ST-01` ~ `GT-ST-12`）。

| 测试点 ID | 场景类别 | 前置与触发动作 | 预期结果（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `GT-ST-01` | 提案窗口过期回退 | 交易被某块提出进入 `proposed`，后续连续出空块（不打包该交易）直至超过 `proposal_window.farthest`（dev 链为 `10` 块） | `remove_by_detached_proposal`（`pool.rs:330-353`）将交易（及其后代）退回 `pending`：`tx_status.status` 由 `"proposed"` 变回 `"pending"`，`min_replace_fee` 重新变为非 `null`，`time_added_to_pool` 保留原值 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preproposed_gap_proposed_expiry_and_multi_tx_block` → `snap_exp.details[hash_1]['entry_status'] == 'pending'` |
| `GT-ST-02` | 状态查找优先级覆盖（`rejected -> pending -> committed`） | 先让交易 T 因低费率或冲突进入 `recent_reject`（验证 `status == "rejected"`）；随后解除条件（或因池满驱逐后重新提交同一笔合法交易 T）使其入池并最终打包上链 | 再次入池后：`pool_map` 优先于 `recent_reject`，`get_transaction(T)` 返回 `"pending"`（`reason == null`）；上链后：`Snapshot` 优先于 `pool_map`/`recent_reject`，返回 `"committed"`（即使 `recent_reject` DB 中旧记录尚未过期） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_remove_clear_dirty_template_revival_and_8_point_reconcile` → `_assert_recent_reject` + `assert_tx_views_reconciled` |
| `GT-ST-03` | Reorg-A：已确认普通交易回滚回 `pending` | 节点 A 确认普通交易 T（记录旧 `block_hash`/`block_number`/`time_added_to_pool`），节点 B 挖出更长不含 T（且未提案 T）的主链并同步触发重组 | 重组后 `get_transaction(T)` 变为 `status == "pending"`，`block_hash`/`block_number`/`tx_index` 全为 `null`，`fee`/`min_replace_fee` 恢复，且 `time_added_to_pool` 刷新为**大于重组前的新时间戳**（`process.rs:913`） | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_dual_node_side_chain_and_reorg_six_states` → `tx_a_ts_after > chain_a.added_ts_before[0]` |
| `GT-ST-04` | Reorg-B：已确认普通交易回滚回 `proposed` | 同上，但更长链 B 的区块已包含 T 的 `ProposalShortId` 且处于 B 链的 proposal window 内 | 重组后 `get_transaction(T)` 直接变为 `status == "proposed"`，`min_replace_fee == null`，`fee != null`（`process.rs:896,991-998`） | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_dual_node_side_chain_and_reorg_six_states` → `tx_b_ts_after > chain_a.added_ts_before[1]` |
| `GT-ST-05` | Reorg-C：已确认普通交易回滚后与新主链冲突 | 节点 A 确认交易 T1（消费 UTXO X），节点 B 在更长主链上确认双花交易 T2（同样消费 UTXO X），同步触发重组 | T2 变为 `"committed"`；T1 经 `readd_detached_tx` 解析失败被静默跳过（不写 `recent_reject`），`get_transaction(T1)` 变为 **`"unknown"`**（`reason == null`，`process.rs:896-920`） | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_dual_node_side_chain_and_reorg_six_states` → `asserter_a.assert_inv_pool_05_reject_boundary` |
| `GT-ST-06` | Reorg-D：已确认块 cellbase 回滚 | 触发包含块 H_A 的链重组，查询被回滚块 H_A 的 cellbase 交易 | `detach_block` 删除 `COLUMN_TRANSACTION_INFO` 且 `process.rs:824` `skip(1)` 不回池 -> `get_transaction(cellbase_A)` 变为 **`"unknown"`** | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_dual_node_side_chain_and_reorg_six_states` → `assert_tx_verbosity_triplet` |
| `GT-ST-07` | Reorg-E：已确认交易在新主链不同块/位置重新确认 | 原链 A 在块 `(N, hash_A, idx=1)` 确认 T；更长链 B 在块 `(N+1, hash_B, idx=2)` 确认同一笔 T，同步触发重组 | 重组后 `get_transaction(T)` 保持 `"committed"`，但 `block_hash == hash_B`、`block_number == N+1`、`tx_index == "0x2"` 全部更新为新主链值 | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_dual_node_side_chain_and_reorg_six_states` → `tx_e_status['tx_index'] == '0x2'` |
| `GT-ST-08` | Reorg-F：池内交易的 `header_dep` 指向被回滚块 | 在链 A 上向交易池提交以 `hash_A` 为 `header_dep` 的 `pending` 交易 T_dep，随后节点 B 更长链触发重组回滚 `hash_A` | `resolve_conflict_header_dep`（`pool.rs:240-248`、`pool_map.rs:290-315`）将 T_dep 移出并记录 `recent_reject` -> `get_transaction(T_dep)` 变为 **`"rejected"`**，`reason` JSON 解析为 `type == "Resolve"` 且 `description` 含 `InvalidHeader` | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_dual_node_side_chain_and_reorg_six_states` → `'InvalidHeader' in hdep_reason['description']` |
| `GT-ST-09` | 优雅重启持久性（`persisted_data` + `recent_reject`） | 节点保有 `pending` 交易 T_p、`committed` 交易 T_c、`rejected` 交易 T_r，正常 stop 后重启节点 | 重启后：T_c 仍为 `"committed"`；T_p 经 `load_persisted_data` 重新入池仍为 `"pending"`（`time_added_to_pool` 刷新为重启后时间，`service.rs:444-455`）；T_r 因 `recent_reject` 为持久化 RocksDB 仍为 `"rejected"` 且 `reason` 不变 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l1_graceful_restart_persistence_and_pool_ready` → `p2_after['tx_status']['status'] == 'pending'` + `r1_after['tx_status']['status'] == 'rejected'` |
| `GT-ST-10` | JSON-RPC Batch 混合请求 | 单次 Batch 请求混合：合法 `committed`（`verbosity=2`）、合法 `pending`（`verbosity=0`）、非法 `tx_hash`、越界 `verbosity="0x3"` | 返回与请求等长 JSON 数组，正常项返回各自 `result`，异常项各自返回 `-32602` `error` 且互不干扰，ID 一一对应（`rpc/src/server.rs:284-296`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_st_10_batch_mixed_requests` → `assert_jsonrpc_error(-32602)` |
| `GT-ST-11` | 跨传输层一致性（HTTP vs WebSocket vs TCP） | 启用 `ws_listen_address` 与 `tcp_listen_address`，对同一批 `committed`/`pending`/`unknown`/`rejected` 交易及非法参数分别经 HTTP、WS、TCP 调用 `get_transaction` | 三种传输通道返回的 JSON `result` 与 `error`（code/message）完全一致（`rpc/src/server.rs:59-88`） | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_http_ws_tcp_parity_get_transaction` → `result['tx_status']['status'] == expected_status` + `assert_jsonrpc_error(-32602)` |
| `GT-ST-12` | `verbosity` × `only_committed` 全 6 组合回归矩阵 | 在单状态机下对 `unknown`、`pending`、`gap`、`proposed`、`committed(normal/cellbase/genesis)`、`rejected` 执行 `(0,1,2) × (false,true)` 全笛卡尔积校验 | 100% 匹配 3.1 节三维真值矩阵表 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_cold_start_genesis_and_pool_ready` → `assert_tx_verbosity_triplet`<br>- [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_single_tx_lifecycle_and_verbosity_matrix` → `assert_tx_verbosity_triplet` + `_assert_single_tx_stages` + `_assert_recent_reject` |

---

### 4.3 `ckb.toml` 配置项联动矩阵（`GT-CFG-*`）

> 共 **13 个** 原子测试点（`GT-CFG-01` ~ `GT-CFG-13`），并标明与 **Layer 1 配置层测试** 的合并挂钩点。

| 测试点 ID | `ckb.toml` 配置项 | 默认值（源码依据） | 影响机制（源码行号） | 测试构造与预期行为 | Layer 1 配置层挂钩点 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- | --- |
| `GT-CFG-01` | `rpc.modules` | 含 `"Chain"`（`resource/ckb.toml:185-188`） | 缺少 `"Chain"` 时走 `update_disabled_methods`（`service_builder.rs:56-59,289-303`） | 从 `rpc.modules` 移除 `"Chain"`，分别用合法与非法参数调用 `get_transaction` -> **均直接返回 `-4`（`RPCModuleIsDisabled`）**，且消息提示修改 `rpc.modules` | 可挂钩 Layer 1 `rpc.modules` 开关矩阵 | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_disable_chain_module_returns_minus_4` → `_assert_disabled_module_calls` + `assert_jsonrpc_error(-4)` + `'rpc.modules' in err['message']` |
| `GT-CFG-02` | `rpc.enable_deprecated_rpc` | `false`（`configs/rpc.rs:55`, `resource/ckb.toml:196`） | `get_transaction` 无 `"deprecated."` 前缀（`service_builder.rs:272-286`） | 在 `enable_deprecated_rpc = false`（默认）与 `true` 下调用均正常可用，不受 `-2`（`Deprecated`）影响 | 合并进默认节点测试，无需单独启节点 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_gt_cfg_02_not_affected_by_deprecated_rpc_disabled` → `result['tx_status']['status'] == 'committed'`<br>- [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_deprecated_rpc_enabled_counterpart_parity` → `tx_view['tx_status']['status'] == 'pending'` |
| `GT-CFG-03` | `rpc.rpc_batch_limit` | `None`（不限，`configs/rpc.rs:45`） | `calls.len() > *batch_size` 返回 `-32602`（`server.rs:53-55,275-282`） | 设 `rpc_batch_limit = 5`：5 条 `get_transaction` 批量请求成功；6 条返回 `-32602` 且消息含 `"batch size is too large, expect it less than: 5"` | 挂钩已有 `test_cases/config/test_rpc_batch_limit.py` | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_rpc_batch_limit_across_queries_and_ops` → `_send_batch_and_check_limit` |
| `GT-CFG-04` | `tx_pool.min_fee_rate` & `tx_pool.min_rbf_rate`（关闭 RBF） | `1000` / `1500` shannons/KW（`legacy/tx_pool.rs:10-12`） | `enable_rbf() = min_rbf_rate > min_fee_rate`（`pool.rs:81-83,87-89`） | 分别测试 `min_rbf_rate == min_fee_rate`（边界相等！）与 `min_rbf_rate < min_fee_rate`：提交 `pending` 交易后 `fee != null` 但 **`min_replace_fee == null`**；双花冲突不再替换而是报 `Resolve(Dead)` 拒绝 | 挂钩已有 `test_cases/tx_pool_refactor/test_00_rbf_config.py`（补齐 `==` 边界） | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupARbfDisabled::test_rbf_disabled_equal_and_less_than_min_fee_rate` → `self._verify_rbf_disabled_get_tx` |
| `GT-CFG-05` | `tx_pool.min_rbf_rate`（定制高值） | `1500` | `extra_rbf_fee = min_rbf_rate.fee(tx.size)`（`pool.rs:102-103`） | 设 `min_fee_rate = 1000`, `min_rbf_rate = 5000`：提交 `pending` 交易，验证 `min_replace_fee == fee + floor(5000 * tx_size / 1000)`；按 `min_replace_fee - 1` 替换失败（`PoolRejectedRBF`），按精确 `min_replace_fee` 替换成功且旧交易变 `rejected` | 挂钩 Layer 1 `tx_pool.min_rbf_rate` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupBHighFeeAndRbf::test_high_min_rbf_rate_exact_formula_and_replacement` → `assert_jsonrpc_error(-1111)` |
| `GT-CFG-06` | `tx_pool.min_fee_rate`（低费率拒收落库） | `1000` | `check_tx_fee` 返回 `Reject::LowFeeRate` -> `after_process` 写入 `recent_reject`（`util.rs:48-55`, `process.rs:552-554`） | 设 `min_fee_rate = 5000`，提交费率 2000 的交易（报错 `-1104`），随后 `get_transaction` 返回 `status == "rejected"`，`reason` JSON `type == "LowFeeRate"` | 挂钩 Layer 1 `tx_pool.min_fee_rate` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupBHighFeeAndRbf::test_high_min_fee_rate_low_fee_rejected_recorded` → `assert_jsonrpc_error(-1104)` |
| `GT-CFG-07` | `tx_pool.max_tx_pool_size` | `180_000_000`（`legacy/tx_pool.rs:20`） | `limit_size` 按 `EvictKey` 优先驱逐 `Pending -> Gap -> Proposed` 并调用 `call_reject(Reject::Full)`（`pool.rs:289-326`） | 设极小 `max_tx_pool_size`（如仅容 2 笔交易），先发低费率交易再发高费率交易挤出前者 -> 被挤出交易 `get_transaction` 返回 `status == "rejected"`，`reason` JSON `type == "Full"` | 挂钩已有 `test_cases/tx_pool_refactor/test_12_send_tx_when_tx_pool_limit.py` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupCFullPoolShrinkAndExpiry::test_full_pool_eviction_priority_and_preflight_divergence` → `self._assert_evicted_full` |
| `GT-CFG-08` | `tx_pool.expiry_hours` | `12`（`legacy/tx_pool.rs:18`） | `expiry = expiry_hours as u64 * 3_600_000`；`remove_expired` 在新块触发，检查 `now_ms.saturating_sub(ts) > expiry`（`pool.rs:57,268-285`） | **E2E 秒级技巧**：设 `expiry_hours = 0`（`expiry = 0ms`），发一笔 `pending` 交易，等待 `> 10ms` 后挖 1 个空块触发 `_update_tx_pool_for_reorg` -> `remove_expired` 立即驱逐，交易变为 `status == "rejected"`，`reason` JSON `type == "Expiry"` | 挂钩 Layer 1 `tx_pool.expiry_hours` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupCFullPoolShrinkAndExpiry::test_custom_recent_reject_restart_and_expiry_hours_zero` → `env.asserter.assert_inv_pool_05_reject_boundary` |
| `GT-CFG-09` | `tx_pool.keep_rejected_tx_hashes_count` | `10_000_000`（`legacy/tx_pool.rs:57-59`） | `total_keys_num > count_limit` 时 `shrink()` 随机清空 5 个 shard 中 1 个（`recent_reject.rs:9,62-65,100-109`） | 设 `keep_rejected_tx_hashes_count = 5`，制造 ~30 笔被拒交易触发多次 `shrink()` -> 验证至少部分早期被拒交易从 `"rejected"` 退化为 `"unknown"`（注意 5-shard 随机删除特性，断言"存在退化为 unknown 且总保留数显著下降"，而非固定 FIFO 第 1 笔） | 挂钩 Layer 1 `tx_pool.keep_rejected_tx_hashes_count` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupCFullPoolShrinkAndExpiry::test_recent_reject_five_shard_shrink` → `assert_jsonrpc_error(-1104)` |
| `GT-CFG-10` | `tx_pool.recent_reject` & `keep_rejected_tx_hashes_days` | 默认 `<data_dir>/tx_pool/recent_reject`；`7` 天（下限钳制 `max(1, days)`，`pool.rs:715-716`） | (1) 自定义路径正常持久化；(2) **源码陷阱**：`recent_reject = ""` 会被 `TxPoolConfig::adjust` 重写为默认路径（`configs/tx_pool.rs:130-135`），不会禁用；仅当路径无法作为 RocksDB 目录打开（如指向一个已有普通文件）时 `build_recent_reject` 返回 `None`（`pool.rs:723-729`） | (a) 设自定义子目录路径，验证重启后 `rejected` 记录保留；(b) 将 `recent_reject` 指向一个只读/普通文件，验证节点仍可启动（日志报错降级为 `None`），被拒交易查询返回 `"unknown"` 而非 `"rejected"`；(c) `keep_rejected_tx_hashes_days` 24h 下限在 E2E 仅做配置加载烟测（不实等 24h） | 挂钩 Layer 1 `tx_pool.recent_reject` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupCFullPoolShrinkAndExpiry::test_custom_recent_reject_restart_and_expiry_hours_zero` → `custom_dir.is_dir()` + `env.asserter.assert_inv_pool_05_reject_boundary`<br>- [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupDRecentRejectDegradation::test_recent_reject_empty_string_trap_and_sync_cycles_bypass` → `default_rr.is_dir()`<br>- [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupDRecentRejectDegradation::test_recent_reject_regular_file_degradation` → `'Failed to open the recent reject database' in node_log` |
| `GT-CFG-11` | `tx_pool.max_tx_verify_cycles` | `70_000_000`（`resource/ckb.toml:210`） | 影响异步验证/重放上限；超限触发 `Reject::Verification(ExceededMaximumCycles)` 写入 `recent_reject`（注：同步 `send_transaction` 用 `consensus.max_block_cycles()`，`process.rs:725`；`send_test_transaction`/异步 `verify_queue` 与 `readd_detached_tx` 用 `max_tx_verify_cycles`，`process.rs:891`、`service.rs:590`） | 调低 `max_tx_verify_cycles` 后经异步通道提交超 cycles 交易 -> `get_transaction` 返回 `"rejected"`，`reason` 含 `ExceededMaximumCycles` | 挂钩已有 `test_cases/contracts/test_exceeded_maximum_cycles.py` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupAVerifyCyclesAndQueue::test_async_exceeded_maximum_cycles_rejected` → `reason_obj['type'] == 'Verification'` |
| `GT-CFG-12` | `[block_assembler]`（有无挖矿配置） | `None`（未配置时 `mine_mode = false`） | `_update_tx_pool_for_reorg` 仅在 `if mine_mode`（`block_assembler.is_some()`）时将池中 `Pending -> Gap -> Proposed` 推进（`process.rs:814,1069-1115`） | 节点 B 不配置 `[block_assembler]`，从节点 A 同步已提交交易与新块：观察节点 B 上交易在被某块提案后，`get_transaction` 是否保持 `"pending"` 直至被块打包后直接跳变 `"committed"`（与带 `block_assembler` 的节点 A 进入 `"proposed"` 形成对照） | 挂钩 Layer 1 `block_assembler` 开关 | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_non_mining_node_skips_proposed_and_clear_pool_succeeds` → `cli_b.get_transaction(hash_1, '0x2', False)['tx_status']['status'] == 'pending'` |
| `GT-CFG-13` | `store.freezer_enable` | `false`（`store/src/store.rs:321-336`、`configs/store.rs:20`） | 启用 freezer 后，`0 < block_number < freezer.number()` 的历史交易从 Freezer 冷存储回读（`store.rs:321-336`） | 启用 `store.freezer_enable = true` 并推进足够区块使早期区块冻结（或复用于 freezer 专项测试），对已冻结区块的普通交易与 cellbase 调用 `get_transaction`（`verbosity = 0 / 1 / 2`，`only_committed = true / false`），验证结果与未冻结行为完全一致 | 挂钩 Layer 1 `store.freezer_enable` | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_freezer_enabled_get_transaction_consistency` → `post_pair == pre_pair` + `TxPoolAsserter(client).assert_inv_chain_02_block_cycles` |

> **附注（`tx_pool.max_ancestors_count`）**：虽然 `resource/ckb.toml:211` 写了 `max_ancestors_count = 25`，但 `util/app-config/src/legacy/tx_pool.rs:16,129` 在反序列化转换时强制 `cmp::max(1_000, max_ancestors_count)`，因此无法通过配置小值（如 `5`）低成本触发 `ExceededMaximumAncestorsCount` / `Invalidated`；该路径已由 `test_cases/tx_pool_refactor/test_03_tx_pool_limit.py` 与 `test_11_issue4363.py` 在 1000+ 链长下专项覆盖，不建议在常规 RPC 回归中重复构造 1000+ 链。

---

## 5. `ckb-py-integration-test` 存量覆盖审计（Gap Analysis）

### 5.1 存量文件盘点（区分「实质性语义断言」vs「轮询/取数辅助工具」）

经对 `nervosnetwork/ckb-py-integration-test@0.211.0`（`64c34a248d2e5559f2cd06260df44e1ee9725efb`）全仓检索 `get_transaction`，共 27 个测试文件出现调用，分类如下：

- **A. 实质性验证 `get_transaction` 字段/语义的测试文件（9 个）**：
  1. `test_cases/rpc/test_get_transaction.py`：
     - `test_query_tx_only_commit_is_true`：验证 `pending`/`proposed`/`committed` 下 `only_committed=True/False` 的 `tx_status.status`（**但存在测试代码 Bug：L62 与 L90 在 `committed` 阶段连续两次传 `only_committed=True`，漏测了 `False`！且未测 `rejected`/`unknown` 与 `verbosity` 组合**）。
     - `test_query_tx_without_only_commit`：验证省略后两个参数与 `(None, False)` 在 `pending` 下一致。
     - `test_tx_status_with_cell_base_tx`：验证普通块 cellbase 的 `block_number` 与 `block_hash`（未验 `tx_index == "0x0"` 与 `cycles is None`）。
     - `test_tx_status_normal_tx`：验证普通交易 `pending -> committed` 及 `get_block_hash(block_number) == block_hash`。
  2. `test_cases/feature/test_get_transaction.py`：
     - `test_get_transaction_by_tx_index`：验证 `pending` 时 `tx_index is None`，`committed` 时 `tx_index == "0x1"`。
  3. `test_cases/tx_pool_refactor/test_04_tx_query.py`：
     - `test_estimate_cycles_pending_tx_successful`：校验 `pending` 交易 `cycles == estimate_cycles`。
     - `test_get_transaction_contains_fee_and_min_replace_fee_in_pending`：校验 `pending`（`fee == 1000`, `fee == raw_tx_pool`, `min_replace_fee > 1000`）-> `proposed`（`fee != None`, `min_replace_fee is None`）-> `committed`（`fee is None`, `min_replace_fee is None`）。
  4. `test_cases/tx_pool_refactor/test_00_rbf_config.py`：
     - `test_disable_rbf_and_check_min_replace_fee`：配置 `min_rbf_rate = 800 < min_fee_rate = 1000`，验证 `pending` 交易 `fee != None` 且 `min_replace_fee is None`。
  5. `test_cases/tx_pool_refactor/test_01_tx_replace_rule.py`：验证 RBF 替换后旧交易 `status == "rejected"` 且 `"RBFRejected" in reason`。
  6. `test_cases/tx_pool_refactor/test_07_replace_dep_father_tx.py`：验证被替换交易及依赖其 `cell_dep` 的子交易变 `"rejected"`（打印了 `min_replace_fee` 变化但未做数学公式断言）。
  7. `test_cases/tx_pool_refactor/test_11_issue4363.py`：验证超 `max_ancestors_count` 驱逐后受影响交易为 `"rejected"`。
  8. `test_cases/tx_pool_refactor/test_12_send_tx_when_tx_pool_limit.py`：验证 `max_tx_pool_size` 满池驱逐后低费率交易变 `"rejected"`（未校验 `reason` JSON 中的 `Full`）。
  9. `test_cases/contracts/test_exceeded_maximum_cycles.py`：验证超 cycles 交易经 `send_test_transaction` 后变为 `"rejected"` 且 `"ExceededMaximumCycles" in reason`。

- **B. 仅作为辅助工具/轮询使用的文件（18 个）**：
  - `test_02_txs_lifecycle_chain.py`、`test_03_tx_pool_limit.py`、`test_06_orphan_tx.py`、`test_13_orphan_tx.py`、`test_14_verify_queue_user_behavior.py`、`test_20_verify_queue_regressions.py`、`test_14_cycling_attack.py`、`test_4702.py`、`test_02_after_hardfork.py`、`test_02_udt.py`、`test_get_live_cell.py`、`test_5254_5262_vm_scheduler.py`、`test_rich_indexer_rollback.py`、`test_rich_indexer_state_regressions.py` 等仅用 `wait_get_transaction` 轮询等待上链/入池，或取 `transaction` 结构体/block_hash 给下游接口使用，未系统校验 `get_transaction` 契约。

---

### 5.2 逐项 Gap Analysis 映射表（78 / 78 全覆盖盘点）

| 分类 | 测试点 ID | 覆盖状态 | 存量位置（文件与用例） | 差距说明 |
| --- | --- | --- | --- | --- |
| **入参**（26） | `GT-IN-01` ~ `GT-IN-05` | **未覆盖** | 无 | 完全缺失 JSON-RPC 帧错误、缺参、`Params::Map`、多余位置参数边界 |
| | `GT-IN-06` | **已覆盖** | `test_cases/rpc/test_get_transaction.py` 全量用例 | 常规小写 `tx_hash` 已覆盖 |
| | `GT-IN-07` ~ `GT-IN-12` | **未覆盖** | 无 | 缺失 `tx_hash` 大小写、全零、缺 `0x`、长度 64±1/2、非法字符、类型错误 |
| | `GT-IN-13` | **部分覆盖** | `test_get_transaction.py::test_query_tx_without_only_commit` | 覆盖省略与 `(None, False)`，未覆盖 `[tx_hash, None]`（2 参）及显式验证 `verbosity=2` 完整结构 |
| | `GT-IN-14` ~ `GT-IN-21` | **未覆盖** | 无 | **`ckb-py-integration-test` 全仓从未测试过 `verbosity="0x0"`、`"0x1"`、`"0x2"` 显式传参及任何非法 `verbosity`！** |
| | `GT-IN-22` | **部分覆盖** | `test_get_transaction.py::test_query_tx_only_commit_is_true` | 已测 `pending`/`proposed`/`committed` 下的 `True`/`False`/`None`，但 L62/L90 误写两次 `True` 且未测 2 参省略 |
| | `GT-IN-23` ~ `GT-IN-26` | **未覆盖** | 无 | 缺失 `only_committed` 非法类型、多参校验优先级、`tx_hash` 全 F 上边界、前后空白与 10KB 超长串 |
| **出参**（22） | `GT-OUT-01` | **未覆盖** | 无 | 未对五态响应做全键集合 + 显式 `null` 校验 |
| | `GT-OUT-02` | **部分覆盖** | `test_get_transaction.py` / `test_04_tx_query.py` | 仅读取个别字段，未校验完整 `TransactionView` 结构及空/65B/66B `JsonBytes` 原始小写 hex 线编码 |
| | `GT-OUT-03` | **未覆盖** | 无（注：`ckb-acceptance-tests` `suites/rpc/chain/tests/node_chain_rpc.rs` `RPC-CH-05` 已覆盖 committed `verbosity=0`） | `ckb-py-integration-test` 完全未测 `verbosity=0`（含 pending/proposed/committed 及 molecule 解码） |
| | `GT-OUT-04` | **未覆盖** | 无 | 完全未测 `verbosity=1`（尤其未验证其同时清空 `time_added_to_pool`/`fee`/`min_replace_fee` 而保留 `cycles`） |
| | `GT-OUT-05` | **部分覆盖** | `test_04_tx_query.py::test_estimate_cycles_pending_tx_successful` | 仅验 `pending` 与 `estimate_cycles` 一致；未验 `proposed` 与 `committed`（及 `get_block(with_cycles=true)` 交叉校验） |
| | `GT-OUT-06` | **部分覆盖** | `test_get_transaction.py::test_tx_status_with_cell_base_tx` | 仅验 `block_number` 与 `block_hash`，漏验 `tx_index == "0x0"` 与 `cycles is None` |
| | `GT-OUT-07` | **未覆盖** | 无 | 完全未测 genesis 块 cellbase 与非 cellbase（`tx_index >= 1`）的 `cycles == null` |
| | `GT-OUT-08` | **未覆盖** | 无 | 全仓从未对 `time_added_to_pool` 做过断言 |
| | `GT-OUT-09` | **已覆盖** | `test_04_tx_query.py::test_get_transaction_contains_fee_and_min_replace_fee_in_pending` | 已覆盖 `pending`/`proposed`/`committed` 下 `fee` 值及与 `get_raw_tx_pool(True)` 一致性（需补充 `verbosity=0`） |
| | `GT-OUT-10` | **部分覆盖** | `test_04_tx_query.py::test_get_transaction_contains_fee_and_min_replace_fee_in_pending` | 仅断言 `min_replace_fee > 1000`，未按精确公式 `fee + floor(min_rbf_rate * size / 1000)` 校验 |
| | `GT-OUT-11` | **未覆盖** | `test_07_replace_dep_father_tx.py:256,269` 仅 `print` | 未对祖先/子孙链动态增减 `min_replace_fee` 做数学断言 |
| | `GT-OUT-12` | **部分覆盖** | `test_04_tx_query.py::test_get_transaction_contains_fee_and_min_replace_fee_in_pending` | 覆盖 `pending -> proposed` 清零，但未区分验证 `Status::Gap` 阶段对外仍为 `"pending"` 且 `min_replace_fee != null` |
| | `GT-OUT-13` | **部分覆盖** | `test_cases/feature/test_get_transaction.py::test_get_transaction_by_tx_index` | 仅测单交易块 `tx_index == "0x1"`，未测多交易块递增索引与 `get_block` 下标一致 |
| | `GT-OUT-14` | **未覆盖** | 无 | 未显式测试不存在 hash 返回 `unknown` 及全字段 `null` |
| | `GT-OUT-15` | **未覆盖** | 无 | 未验证 `remove_transaction` / `clear_tx_pool` 后变 `unknown`（非 `rejected`）及 `clear_tx_pool` 不清 `recent_reject` |
| | `GT-OUT-16` | **未覆盖** | 无 | 未验证 `orphan` 池中交易经 `get_transaction` 返回 `unknown` |
| | `GT-OUT-17` | **部分覆盖** | `test_01_tx_replace_rule.py`、`test_07_replace_dep_father_tx.py` | 校验了 `status == "rejected"` 与 `"RBFRejected" in reason`，但未验 `reason` 为合法 JSON 字符串结构及 `transaction`/`cycles`/`fee`/`min_replace_fee`/`time_added_to_pool` 全为 `null` |
| | `GT-OUT-18` | **未覆盖** | 无 | 未覆盖链上块双花/消费 `cell_dep` 导致池内交易变为 `rejected`（`Resolve/Dead`） |
| | `GT-OUT-19` | **部分覆盖** | `test_exceeded_maximum_cycles.py`、`test_11_issue4363.py` | 仅覆盖 `ExceededMaximumCycles` 与 `Invalidated`；缺失 `LowFeeRate`、`Resolve` 及 `non_contextual_verify` 不落库对照 |
| | `GT-OUT-20` | **未覆盖** | 无 | 未验证 `Duplicated`（及 `v0.211.0` CPU 超时）不写入 `recent_reject` |
| | `GT-OUT-21` | **部分覆盖** | `test_get_transaction.py::test_query_tx_only_commit_is_true` | 覆盖 `pending`/`proposed`，漏测 `rejected`（屏蔽 `reason`）、`gap`、`unknown` 及配 `verbosity=0/1` |
| | `GT-OUT-22` | **未覆盖** | 无 | 未验证侧链独有交易被主链索引过滤返回 `unknown` |
| **尺度极值**（5） | `GT-SC-01` ~ `GT-SC-05` | **未覆盖** | 无 | 完全缺失 `512_000B` / `512_001B` / `550KB` 夹缝交易及 Reorg 回池行为、`597_000B` 千笔满块高 `tx_index`、`1_500` 提案及 2 MiB 传输上限边界 |
| **状态/联动**（12） | `GT-ST-01` ~ `GT-ST-12` | **未覆盖** | 无 | 提案窗口过期回退、状态优先级覆盖、**全部 6 类 Reorg 切换态**、重启持久性、Batch、WS/TCP 传输、全三维矩阵均完全未覆盖 |
| **配置**（13） | `GT-CFG-01` ~ `GT-CFG-03` | **未覆盖** | 无（`test_rpc_batch_limit.py` 仅用 `get_block_by_number`） | 缺失 `Chain` 模块禁用 `-4`、`enable_deprecated_rpc` 及 `get_transaction` 批量限制 |
| | `GT-CFG-04` | **部分覆盖** | `test_00_rbf_config.py::test_disable_rbf_and_check_min_replace_fee` | 仅测 `800 < 1000`，未测相等边界 `min_rbf_rate == min_fee_rate` |
| | `GT-CFG-05` ~ `GT-CFG-06` | **未覆盖** | 无 | 缺失定制高 `min_rbf_rate` 精确验证与低费率落库 `recent_reject` |
| | `GT-CFG-07` | **部分覆盖** | `test_12_send_tx_when_tx_pool_limit.py` | 校验了 `status == "rejected"`，但未校验 `reason` JSON 的 `type == "Full"` 及其他字段为 `null` |
| | `GT-CFG-08` ~ `GT-CFG-10` | **未覆盖** | 无 | 缺失 `expiry_hours=0` 过期、`keep_rejected_tx_hashes_count` 5-shard 驱逐、`recent_reject` 自定义/不可写降级 |
| | `GT-CFG-11` | **已覆盖** | `test_cases/contracts/test_exceeded_maximum_cycles.py` | 已通过 `send_test_transaction` 验证 `ExceededMaximumCycles` 落库 `rejected`（可补充 `reason` JSON 解析校验） |
| | `GT-CFG-12` ~ `GT-CFG-13` | **未覆盖** | 无 | 缺失无 `[block_assembler]` 状态推进差异与 `store.freezer_enable` 冻结块回读 |

**覆盖率统计汇总（共 78 个原子测试点）**：
- **已覆盖**：**3**（3.8%，IN: 1 [`GT-IN-06`]；OUT: 1 [`GT-OUT-09`]；SC: 0；ST: 0；CFG: 1 [`GT-CFG-11`]）
- **部分覆盖**：**13**（16.7%，IN: 2 [`GT-IN-13, GT-IN-22`]；OUT: 9 [`GT-OUT-02, 05, 06, 10, 12, 13, 17, 19, 21`]；SC: 0；ST: 0；CFG: 2 [`GT-CFG-04, GT-CFG-07`]；另存量 `test_get_transaction.py` L62/L90 存在重复传 `only_committed=True` 的测试 Bug）
- **未覆盖**：**62**（79.5%，IN: 23；OUT: 12；SC: 5；ST: 12；CFG: 10）
- **精确算术核对**：
  - 按状态加总：`3 + 13 + 62 = 78`（`3.8% + 16.7% + 79.5% = 100.0%`）
  - 按类别加总：IN `26`（`1+2+23`）+ OUT `22`（`1+9+12`）+ SC `5`（`0+0+5`）+ ST `12`（`0+0+12`）+ CFG `13`（`1+2+10`）= **`78`**。

---

### 5.3 `framework/rpc.py` 现有封装瓶颈分析与轻量扩展建议（仅分析，不改代码）

查阅 `framework/rpc.py:162-166,260-299`，现有封装存在 **5 处直接阻塞黑盒边界测试的硬限制**：

1. **吞掉 JSON-RPC 错误码与 `error.data`**（`framework/rpc.py:280-282`）：
   ```python
   if "error" in response.keys():
       error_message = response["error"].get("message", "Unknown error")
       raise Exception(f"Error: {error_message}")
   ```
   无法断言 `-32700` / `-32602` / `-4` / `-1` / `-1110` 等精确错误码，也无法断言 `error.data`。
2. **`get_transaction` 参数数组长度被写死为 1 或 3**（`framework/rpc.py:162-165`）：
   ```python
   def get_transaction(self, tx_hash, verbosity=None, only_committed=None):
       if verbosity is None and only_committed is None:
           return self.call("get_transaction", [tx_hash])
       return self.call("get_transaction", [tx_hash, verbosity, only_committed])
   ```
   无法发送 0 参 `[]`、2 参 `[tx_hash, "0x1"]`（不带第 3 个 `null`）、4 参 `[tx_hash, "0x2", False, "extra"]`、命名对象 `{"tx_hash": ...}` 或省略 `params` 字段。
3. **`.json()` 丢失原始 HTTP 状态码与 JSON 线文本**（`framework/rpc.py:275-277`）：无法检查非 200 HTTP 状态（如 `GET` 405、`413 Payload Too Large`）、无法发送畸形非 JSON/非 UTF-8 原始字节、无法直接做无转型线编码校验。
4. **不支持 JSON-RPC Batch 请求**：`data` 硬编码为单个 dict，已有 `test_rpc_batch_limit.py` 被迫退回拼接 `curl` shell 命令。
5. **默认 `try_count=15` + 每次 `time.sleep(2)`**：连接异常时最高阻塞 30s；边界测试应默认 `try_count=1` 快速失败。

**轻量向后兼容扩展建议（仅 2 个底层 helper，不破坏任何现有调用）**：
- 在 `RPCClient` 新增 `call_raw(self, payload: Union[dict, list, str, bytes], *, timeout=10) -> requests.Response`：允许直接发送任意 dict/list(Batch)/原始字符串/字节串，返回完整 `requests.Response`（保留 HTTP status、raw text 及 parsed JSON）。
- 在 `RPCClient` 新增 `call_full(self, method: str, params=UNSET, *, req_id=42, timeout=10) -> dict`：支持 `params=UNSET`（省略 `params` 字段）、任意类型 `params`（`list`/`dict`/`None`/标量），原样返回完整 JSON-RPC 响应 dict（保留 `result` 或完整 `error: {code, message, data}`），且不吞异常、不盲目重试。
- 同时修复 `test_cases/rpc/test_get_transaction.py` 第 62 行和第 90 行重复传入 `only_committed=True` 的存量测试 Bug。

---

## 6. 去重合并、夹具复用与分级回归方案

### 6.1 存量耗时痛点诊断与黄金共享夹具映射

- **存量痛点**：`test_cases/rpc/node_fixture.py:10-34` 当前 `get_cluster` 夹具启动 **4 个 CKB 节点** 并预挖 **1100 个区块** 才跑 4 个仅访问 `ckb_nodes[0]` 的 `get_transaction` 用例！实则 `get_transaction` 单节点用例仅需在 dev 链预挖 ~15 块（满足 `cellbase_maturity = 4` + 缓冲块）即可开始发交易，节点启动与建链成本可压缩 **> 90%**。
- **域 2 × 域 1 黄金共享夹具映射**：
  - `GoldenPoolSingleNodeFixture`（1 节点，默认 RBF `1000/1500`，带 `[block_assembler]`，预挖 15 块）→ 复用于 `FG-01`、`FG-02`，并挂载域 2 对账器（`INV-POOL-01..05`）与域 1 对账器（`INV-CHAIN-01..02`）；
  - `GoldenReorgPairFixture`（2 节点同步至 15 块后断连分叉）→ 复用于 `FG-03` 及 `FG-08` 中的 `GT-SC-03` Reorg 分支，挂钩 `INV-CHAIN-01..03`、`INV-POOL-01..05`、`E2E-03`；
  - `GoldenScaleFixture`（1 节点或复用 `GoldenReorgPairFixture` + 块/交易构造器）→ 复用于 `FG-08`（`GT-SC-01..05`），挂钩 `E2E-04`；
  - `IsolatedConfigFixture`（轻量按配置组启停）→ 复用于 `FG-04` ~ `FG-07`。

### 6.2 合并后的 8 个高内聚测试场景组（Fixture Groups）

按**「相同 `ckb.toml` 配置 + 共享链生命周期状态机」**将全部 **78 个** 原子测试点合并为 **8 个场景组**，**100% 零覆盖丢失**：

| 场景组 ID | 实际文件（按右列 ID 汇总，分支见各点） | 节点拓扑与黄金共享夹具 | 夹具生命周期与执行策略 | 覆盖的原子测试点 ID（精确列表） | 数量 |
| --- | --- | --- | --- | --- | --- |
| **`FG-01`**<br>参数解析与协议边界组 | [`test_pool_params_and_protocol.py`](../../../test_cases/tx_pool_v2/test_pool_params_and_protocol.py)<br>[`test_pool_rpc_and_node_modes.py`](../../../test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py) | **1 节点**，默认配置，复用 `GoldenPoolSingleNodeFixture`（零额外启停） | `@pytest.mark.parametrize` 毫秒级批量执行全部合法/非法入参（含全 F、前后空白、10KB 串）、错误码 `-32700`/`-32602` 与校验优先级；并含 Batch 混合请求与 `enable_deprecated_rpc=false` 确认 | `GT-IN-01` ~ `GT-IN-26`、`GT-ST-10`、`GT-CFG-02` | **28** |
| **`FG-02`**<br>主链与交易池全状态机主组 | [`test_pool_lifecycle_and_reconcile.py`](../../../test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py)<br>[`test_pool_v2_foundation_smoke.py`](../../../test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py) | **1 节点**，`GoldenPoolSingleNodeFixture`（开启 RBF `1000/1500`、带 `[block_assembler]`，预挖 15 块） | **单次线性状态机** + 域级对账器（`INV-POOL-01..05`、`INV-CHAIN-01..02`）：<br>① Genesis(0块) cellbase + 非cellbase 查询；<br>② 随机/全零 `unknown` + 全键 Schema 断言；<br>③ 提交 0/65/66B 载荷交易 A 及父子/dep 依赖链 B/C -> 验 `pending` 三维矩阵(`0/1/2 × T/F`)、精确 `min_replace_fee` 动态增减、`remove_transaction(C)` 变 `unknown`、`Duplicated` 不落库；<br>④ 挖 1 块使 A 进 `Gap`（验 `status="pending"` + `min_replace_fee!=null` + `pool_tx_detail_info=="gap"`）；<br>⑤ 挖块进 `Proposed`（验 `min_replace_fee=null`）；另备一笔超 `proposal_window.farthest` 退回 `pending`；<br>⑥ 多笔交易同块打包进 `Committed`（验普通/cellbase/多 `tx_index`/`cycles`/`JsonBytes` 线编码/molecule 解码 + 跨接口 Oracle）；<br>⑦ RBF 替换（含后代）-> `rejected(RBFRejected)`；链上块双花/消费 `cell_dep` -> `rejected(Resolve/Dead)`；`clear_tx_pool` 不清 `recent_reject`；<br>⑧ `LowFeeRate`/验证失败/非上下文畸形交易对照 + `rejected -> pending -> committed` 优先级覆盖；<br>⑨ 节点优雅重启验证 `persisted_data` 与 `recent_reject` 持久性 | `GT-OUT-01` ~ `GT-OUT-15`、`GT-OUT-17` ~ `GT-OUT-21`、`GT-ST-01`、`GT-ST-02`、`GT-ST-09`、`GT-ST-12` | **24** |
| **`FG-03`**<br>双节点 Reorg / 侧链 / Orphan 组 | [`test_pool_reorg_and_orphan.py`](../../../test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py) | **2 节点**，`GoldenReorgPairFixture`（初始同步至 15 块后断连分叉） | **一次双节点分叉 + 一次受控重组打包覆盖**：<br>① 断连前通过多节点同步造 1 笔 `orphan` 交易验 `unknown`；<br>② 断连后节点 A 挖 2 块（含 5 类目标交易：将回 `pending` 的 T_a、将在 B 链提案窗口的 T_b、将被 B 链双花的 T_c、将被 B 链新高度新索引重确认的 T_e、A 块 cellbase，外加 A 池中以 `hash_A` 为 `header_dep` 的 T_dep）；<br>③ 节点 B 先挖同高度侧链块（含侧链独有交易 `tx_fork`，验侧链隔离 `unknown`），再多挖 2 块成更长主链；<br>④ 重连触发 A 重组，一次性断言 Reorg-A/B/C/D/E/F 全部 6 态 | `GT-OUT-16`、`GT-OUT-22`、`GT-ST-03` ~ `GT-ST-08` | **8** |
| **`FG-04`**<br>RPC 模块与传输配置组 | [`test_pool_rpc_and_node_modes.py`](../../../test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py) | **1 节点**，2 次轻量重启（0 预挖）：<br>(a) 启用 `ws_listen_address` + `tcp_listen_address` + `rpc_batch_limit=5`；<br>(b) 从 `rpc.modules` 移除 `"Chain"` | 验证 HTTP/WS/TCP 一致性、Batch 5 成功 / 6 失败 `-32602`；再切配置验证移除 `"Chain"` 返回 `-4` | `GT-ST-11`、`GT-CFG-01`、`GT-CFG-03` | **3** |
| **`FG-05`**<br>RBF 与费率/Cycles 配置组 | [`test_pool_config_matrix.py`](../../../test_cases/tx_pool_v2/test_pool_config_matrix.py) | **1 节点**，预挖 10 块，2 次配置切换：<br>(a) `min_rbf_rate == min_fee_rate` 及 `<`；<br>(b) `min_fee_rate = 5000, min_rbf_rate = 8000` + 低 `max_tx_verify_cycles` | 验证关闭 RBF（含相等边界）`min_replace_fee == null`、高 `min_rbf_rate` 精确替换边界（`-1` 失败 / 精确成功）、低费率落库 `LowFeeRate`、超 cycles 落库 `Verification` | `GT-CFG-04`、`GT-CFG-05`、`GT-CFG-06`、`GT-CFG-11` | **4** |
| **`FG-06`**<br>池驱逐、过期与 `recent_reject` 边界组 | [`test_pool_config_matrix.py`](../../../test_cases/tx_pool_v2/test_pool_config_matrix.py) | **1 节点**，预挖 15 块，2 次轻量配置：<br>(a) 小 `max_tx_pool_size` + `expiry_hours = 0` + `keep_rejected_tx_hashes_count = 5` + 自定义 `recent_reject` 路径；<br>(b) `recent_reject` 指向已有普通文件（验证打开失败降级） | 一次建链测完：满池驱逐 `Full`、10ms+1块触发 `Expiry`、连续拒收触发 5-shard `shrink` 退化 `unknown`、自定义路径重启保留、以及 `recent_reject` 降级 `None` 后被拒交易返 `unknown` | `GT-CFG-07`、`GT-CFG-08`、`GT-CFG-09`、`GT-CFG-10` | **4** |
| **`FG-07`**<br>非挖矿模式与 Freezer 冷存储组 | [`test_pool_rpc_and_node_modes.py`](../../../test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py) | (a) **2 节点**（A 有 `[block_assembler]`、B 无 `[block_assembler]`）；<br>(b) **1 节点**启用 `store.freezer_enable = true`（挂钩 freezer 专项夹具） | 验证无 `[block_assembler]` 节点 `mine_mode=false` 提案不自动推进 `proposed`；验证启用 Freezer 后冻结历史区块交易在 `verbosity=0/1/2` 下读取一致 | `GT-CFG-12`、`GT-CFG-13` | **2** |
| **`FG-08`**<br>Tx/Block 尺度极值与传输上限组 | [`test_pool_scale_and_limits.py`](../../../test_cases/tx_pool_v2/test_pool_scale_and_limits.py)<br>[`test_pool_v2_foundation_smoke.py`](../../../test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py) | **2 节点**，`GoldenScaleFixture`（启用 WS/TCP，初始预挖 15 块，按需分叉触发 Reorg） | 一次夹具完整验证：`512_000B` 临界、`512_001B` 拒收不落库、`550KB` 夹缝 tx 经 `submit_block` 上链及 Reorg 回池/丢弃 + 重启拒收、`597_000B` 千笔满块高 `tx_index` 与 `1_500` 提案、`597_001B` 超限块、以及大 `witnesses`/Batch 触发 HTTP/TCP 2 MiB 传输边界 | `GT-SC-01` ~ `GT-SC-05` | **5** |

**零覆盖丢失数学校验**：
- **按 FG 加总**：`FG-01` (28) + `FG-02` (24) + `FG-03` (8) + `FG-04` (3) + `FG-05` (4) + `FG-06` (4) + `FG-07` (2) + `FG-08` (5) = **`78` 个原子测试点**。
- **按类别双向集合校验**：
  - `GT-IN-01..26` (26) = `FG-01` (26)
  - `GT-OUT-01..22` (22) = `FG-02` (20) ∪ `FG-03` (2)
  - `GT-SC-01..05` (5) = `FG-08` (5)
  - `GT-ST-01..12` (12) = `FG-01` (1) ∪ `FG-02` (4) ∪ `FG-03` (6) ∪ `FG-04` (1)
  - `GT-CFG-01..13` (13) = `FG-01` (1) ∪ `FG-04` (2) ∪ `FG-05` (4) ∪ `FG-06` (4) ∪ `FG-07` (2)
  - 合计：`26 + 22 + 5 + 12 + 13 = 78`，**无重复、无遗漏、100% 精确自洽**。

---

### 6.3 L0 / L1 / L2 分级回归方案与成本估算

> 成本基准：单节点启动 + 预挖 15 块约 **5–8s**；相比原 `get_cluster`（4 节点 + 预挖 1100 块，约 **90–150s**），全量核心回归压缩效果显著。

| 回归分级 | 触发时机 | 包含场景组 / 子集 | 节点启停次数 | 覆盖原子点数 | 预估相对耗时 |
| --- | --- | --- | --- | --- | --- |
| **L0 Smoke（PR 门禁）** | 每次 PR 提交 | `FG-01`（28 项，复用 `FG-02` 节点零额外启停） + `FG-02` 核心快路径（22 项，仅将 `GT-ST-09` 重启与 `GT-OUT-20` 留至 L1） | **1 次**（1 节点，预挖 15 块） | **50 / 78**（64.1%） | **~15–20s**（1x 基线） |
| **L1 Core Regression（发版必跑）** | Release / RC 门禁 | L0 全部（50） + `FG-02` 余项（2，含重启持久化） + `FG-03`（8，双节点 Reorg 6 态 + 侧链 + Orphan） + `FG-04`（3，模块开关/Batch/WS/TCP） + `FG-05`（4，RBF/费率配置） + `FG-08`（5，Tx/Block 极限尺度与传输上限） | **7 次启停**（轻量节点实例，含 Reorg 与尺度双节点） | **72 / 78**（92.3%） | **~65–90s**（~4x 基线，仍低于原单测 4 节点 1100 块耗时） |
| **L2 Full & Config Matrix（全量/夜间）** | Nightly / 全量回归 | L1 全部（72） + `FG-06`（4，满池/`expiry_hours=0`/5-shard `shrink`/`recent_reject` 降级） + `FG-07`（2，无 `[block_assembler]` 节点 + `store.freezer_enable=true` 冻结块测试） | **+4 次启停**（共 11 次，其中 Freezer 组挂钩存量 Freezer 夜间夹具避免重复长链预挖） | **78 / 78**（100.0%） | **~110–145s**（不含 Freezer 独立长链预挖） |

---

## 7. 源码与文档差异 / 规格模糊点 / 风险提示

以下全部问题均已在冻结源码基线中逐行核实，建议在自动化落地前与核心开发者/测试负责人对齐口径：

1. **【文档严重过期】`rpc/README.md` 声称未知交易返回 `null`，与实现完全相反**
   - **源码依据**：`rpc/README.md:782-785` 写着 *"This RPC returns `null` if the transaction is not committed in the canonical chain nor the transaction memory pool."*；但 `rpc/src/module/chain.rs:662` 返回类型为非可选 `Result<TransactionWithStatusResponse>`，未知交易实际返回 `TransactionWithStatus::with_unknown()`（JSON 对象，`tx_status.status == "unknown"`）。
   - **另处文档缺失**：`rpc/README.md:885-900` 的 `verbosity = 0` 示例漏掉了 `time_added_to_pool`、`fee`、`min_replace_fee` 三个字段，而源码 `chain.rs:1763-1767` 与 `blockchain.rs:590-601` 明确输出全部 6 个顶层字段。
2. **【隐蔽契约差异】`verbosity = 1` 不仅清空 `transaction`，还会一并清空 `time_added_to_pool`、`fee`、`min_replace_fee`**
   - **源码依据**：`rpc/src/module/chain.rs:2218-2230` 调用 `tx_pool.get_tx_status(tx_hash)` 仅取 `(tx_status, cycles)`，再经 `util/types/src/core/tx_pool.rs:259-268` `TransactionWithStatus::omit_transaction` 将 `fee`、`min_replace_fee`、`time_added_to_pool` 全部置为 `None`。文档 `rpc/README.md:800` 只提到 `transaction must be null`，极易误导客户端以为 `verbosity=1` 仍返回手续费和入池时间。
3. **【高风险源码实现偏差】Reorg 回池路径 `readd_detached_tx` 未校验 `TRANSACTION_SIZE_LIMIT`**
   - **源码依据**：`TRANSACTION_SIZE_LIMIT = 512_000`（`util/types/src/core/tx_pool.rs:309`）仅在 `non_contextual_verify`（`tx-pool/src/util.rs:70-76`）校验；而 `readd_detached_tx`（`tx-pool/src/process.rs:885-922`）跳过了 `non_contextual_verify`，直接走 `resolve_tx -> check_tx_fee -> verify_rtx -> _submit_entry`（`pool_map.rs:208-229` 亦不检查单笔大小上限）。因此经 `submit_block` 上链的 `512_000 < tx_size < 597_000` 夹缝交易若手续费足额，Reorg 后会**绕过池大小上限进入 `tx_pool`**，直至节点重启时才被 `load_persisted_data`（`service.rs:444-452`）经 `submit_local_tx -> non_contextual_verify` 拒收。需与核心开发者确认这属于预期容忍还是应补齐 `tx_size <= TRANSACTION_SIZE_LIMIT` 校验的潜在 Bug。
4. **【高风险配置失效】`rpc.max_request_body_size` 在迁移 `axum 0.8.9` 后未挂载，HTTP 与 TCP 均实际受硬编码 2 MiB 限制**
   - **源码依据**：`util/app-config/src/configs/rpc.rs:41` 与 `resource/ckb.toml:182` 仍暴露 `max_request_body_size = 10485760`（10 MiB），但 `rpc/src/server.rs:52-154` 未向 `axum::Router` 挂载 `DefaultBodyLimit::max(config.max_request_body_size)`，导致 HTTP 请求体受 Axum 内置默认 **2 MiB** 限制返回 `413 Payload Too Large`；TCP 端则在 `rpc/src/server.rs:165` 硬编码 `LinesCodec::new_with_max_length(2 * 1024 * 1024)`（2 MiB）。当大交易（512KB hex 膨胀后 > 1MB）叠加 Batch 请求时极易提前撞上 2 MiB 上限。
5. **【宏层宽容行为】多余的第 4+ 个位置参数被静默忽略，不报 `-32602`**
   - **源码依据**：`Cargo.lock:4056-4058` 锁定 `jsonrpc-utils-macros 0.3.0`，其 `src/lib.rs:323-353` 对含尾部 `Option` 参数的方法只调用 `arr.next()` 消费定义个数，未校验迭代器是否耗尽；与无 `Option` 参数方法（走 `params.parse()?`）行为不对称。需确认是否作为已知现状锁定，还是未来有意收紧为 `-32602`。
6. **【反直觉数字解析】`verbosity: "0x+1"` 被 Rust `u32::from_str_radix` 放行并解析为 `1`**
   - **源码依据**：`util/jsonrpc-types/src/uints.rs:60-78` 仅检查前缀 `"0x"` 与冗余前导 `'0'`，随后直接调用 `u32::from_str_radix(&value[2..], 16)`，而 Rust 标准库允许无符号整数带前导 `'+'` 号。建议确认客户端契约是否应禁止 `"0x+1"`，测试中先将其标记为待确认规格边界。
7. **【Genesis 非 cellbase 的 `cycles` 为 `null`】**
   - **源码依据**：`store/src/db.rs:176-184` 初始化创世块时写入 `BlockExt { cycles: Some(vec![]), .. }`，而 `chain.rs:2195-2201,2243-2249` 用 `v.get(tx_info.index.saturating_sub(1))` 取值返回 `None`。因此创世块内 `tx_index >= 1` 的非 cellbase 交易与普通块不同，其 `cycles` 恒为 `null`（属于长期既有行为，测试 Oracle 须单独区分）。
8. **【`Status::Gap` 对外折叠与无 `[block_assembler]` 状态推进差异】**
   - **源码依据**：`tx-pool/src/service.rs:891-895,927-931` 将内部 `Status::Gap` 折叠映射为对外 `"pending"` 且保留 `min_replace_fee`（而 `get_pool_tx_detail_info` 暴露 `"gap"`）；此外 `tx-pool/src/process.rs:814,1069-1115` 仅在 `mine_mode`（配置了 `[block_assembler]`）时才把 `Pending` 推进到 `Gap`/`Proposed`，非挖矿全节点上已入池交易不会因他人出块提案而变成 `"proposed"`，直至打包上链才直接变 `"committed"`。
9. **【`recent_reject` 配置与驱逐机制的三处易踩坑点】**
   - **空串无法禁用**：`tx-pool/src/pool.rs:714,732` 虽有空串禁用分支，但 `util/app-config/src/app_config.rs:301-302` 会先调 `TxPoolConfig::adjust`（`configs/tx_pool.rs:130-135`）把 `""` 改写为 `<data_dir>/tx_pool/recent_reject`，导致正常节点配置无法通过 `recent_reject = ""` 禁用。
   - **5-shard 随机驱逐**：`tx-pool/src/component/recent_reject.rs:9,62-65,100-109` 超 `keep_rejected_tx_hashes_count` 时随机整片删除 5 个 RocksDB CF 之一，非 FIFO/LRU，自动化用例不得断言“最早一条必被驱逐”。
   - **静默不落库路径**：`readd_detached_tx`（reorg 冲突回滚，`process.rs:896-920`）、`non_contextual_verify` 提前失败（`process.rs:412`，含 `512_001B` 超限）、`remove_transaction`（`process.rs:445-460`）、`clear_tx_pool`（`pool.rs:515-521`）、`Reject::Duplicated`（`core/tx_pool.rs:100-102`）以及 `v0.211.0` 中的 `Reject::ExcessiveVerifyTime` / `is_verification_interrupted()` 均**不写入 `recent_reject`**，查询结果为 `"unknown"` 而非 `"rejected"`。
10. **【`min_replace_fee` `u64` 溢出静默降级】**
    - **源码依据**：`tx-pool/src/pool.rs:109-126` 中 `replaced_sum_fee` 与 `extra_rbf_fee` 的 `safe_add` 溢出时返回 `None`（并打印 `error!` 日志），此时即便 RBF 开启且交易处于 `pending`，`min_replace_fee` 亦为 `null`。因默认链供给远小于 `u64::MAX`（~184B CKB），仅在定制超高容量创世 spec 下可从黑盒触发。
11. **【存量测试缺陷】`ckb-py-integration-test` 现有 `test_get_transaction.py` 存在漏测 Bug**
    - **文件依据**：`test_cases/rpc/test_get_transaction.py:59-63,87-92` 在 `committed` 阶段本意是对比 `only_committed=True` 与 `False`，实际两行均传入了 `True`，导致 `committed + only_committed=False` 在该文件中实际未断言。
12. **【跨仓协作与版本兼容提醒】**
    - `ckb-py-integration-test` 落地时不得在用例中硬编码版本号；针对 `v0.211.0` 新增的 `ExcessiveVerifyTime` 行为已有 Rust 仓 `ckb-acceptance-tests`（`suites/tx-pool/stats/tests/node_verify_time_budget.rs`）专项覆盖；底层 P2P 协议级测试亦归属 `ckb-acceptance-tests`，跨仓保持关注点清晰、不重复建设。
