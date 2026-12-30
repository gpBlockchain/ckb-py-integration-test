# CKB RPC `send_transaction` 源码级黑盒测试分析文档

> **用例定位**：原子点末列列出实际 pytest 节点、参数及关键断言；同一行的各个分支共同验证该点。[读取与校验](../verify-ckb-py.md#case-links)。存量审计和 FG 规划不是当前用例清单。

> **文档性质**：终版单接口黑盒测试分析卡（`docs/test-design/rpc/send_transaction.md`），对应 `gpBlockchain/ckb-py-integration-test`（`rewrite/blackbox-v2`）域 2 叶子 Issue #11（`[2.A.2][Analysis]`）。  
> **分析日期**：2026-12-23  
> **所属状态域**：**域 2（交易池与拒绝域 `POOL`）核心写入口接口**（联动域 1 规范链 UTXO 快照与域 5 订阅事件）  
> **挂钩跨接口不变量**：`INV-POOL-01`、`INV-POOL-02`、`INV-POOL-03`、`INV-POOL-04`、`INV-POOL-05`、`INV-SUB-01`  
> **挂钩黄金闭环**：`E2E-01`、`E2E-02`、`E2E-04`、`E2E-05`  
> **严格溯源**：本文全部字段名、枚举值、错误码、默认配置、序列化行为、尺度上限、`recent_reject` 落库路径及状态机逻辑均直接核验自冻结源码基线与目标仓库文件。

---

## 1. 接口契约与源码基线

### 1.1 源码与测试仓库基线

| 仓库 / 来源 | 分支 / 标签 | Commit SHA | 用途与差异说明 |
| --- | --- | --- | --- |
| `nervosnetwork/ckb`（公开基线） | `develop` | `81a97850650efb68620ae9796b52d5b3c56fd60a` | 主源码核验基线（下文未特别标注的源码路径与行号均核验自该精确提交） |
| `nervosnetwork/ckb-private`（发版对照） | `v0.211.0` | `4ca7333fb4f6d05aac73a8aa6e295f1316f72576` | 交叉比对确认：`rpc/src/module/pool.rs` 中 `send_transaction` 主体逻辑与公开 `develop` 一致；增量差异在于 `v0.211.0` 新增 `Reject::ExcessiveVerifyTime`（映射为 `RPCError::PoolRejectedTransactionByVerifyTimeLimit = -1113`，`rpc/src/error.rs:118-121,188`）、`Reject::VerificationPanic`（映射 `-1`）与 `Reject::PoolPolicy`（映射 `-302`），但该本地 VM CPU 时间预算仅挂载于 `_test_accept_tx`（`tx-pool/src/process.rs:822`，传 `calibration::time_limit(None)`）及远程交易，**本地同步 `send_transaction` 传 `cpu_time_limit = None`（`process.rs:438`），保持原有 cycles 规则且永不返回 `-1113`** |
| `nervosnetwork/ckb-py-integration-test`（目标落地仓基线） | `0.211.0`（即 `gpBlockchain/ckb-py-integration-test:rewrite/blackbox-v2` 起点） | `64c34a248d2e5559f2cd06260df44e1ee9725efb` | 存量测试覆盖审计与夹具设计目标基线 |

> **注**：涉及 `jsonrpc-utils-macros` 的位置参数解析宏核验自 `Cargo.lock:4056-4058` 锁定的 `jsonrpc-utils-macros 0.3.0`（`src/lib.rs:311-358`）；HTTP Server 核验自 `Cargo.lock:256-259` 锁定的 `axum 0.8.9`。

---

### 1.2 RPC 模块归属、开关与传输层

- **方法名**：`send_transaction`（`rpc/src/module/pool.rs:106-111`）
- **模块归属**：`Module::Pool`（`util/app-config/src/configs/rpc.rs:11`，通过 `ServiceBuilder::enable_pool` 挂载：`rpc/src/service_builder.rs:62-74`）。
- **模块开关**：
  - 默认 `resource/ckb.toml:185-188` 启用 `Pool`。
  - 若 `rpc.modules` 不包含 `"Pool"`，`ServiceBuilder::update_disabled_methods`（`rpc/src/service_builder.rs:289-303`）注册一个同步错误桩，**在任何入参反序列化之前**即返回错误码 `-4`（`RPCError::RPCModuleIsDisabled`，`rpc/src/error.rs:51,249-263`），消息为：
    `"RPCModuleIsDisabled: This RPC method is in the module \`Pool\`. Please modify \`rpc.modules\` in ckb.toml and restart the ckb node to enable it."`
- **废弃开关（`enable_deprecated_rpc`）**：方法名不带 `"deprecated."` 前缀（`rpc/src/service_builder.rs:25,272-286`），**非废弃接口**，不受 `rpc.enable_deprecated_rpc` 影响。
- **传输层与体长/批量限制**：
  - HTTP `POST /`（或任意路径 `/{*path}`，`rpc/src/server.rs:111-121`；`GET` 返回 `405 Method Not Allowed`，L211-216）；**HTTP 请求体实际受 `axum 0.8.9` 默认 `DefaultBodyLimit` = 2 MiB 限制**（超限返 `413 Payload Too Large`；`rpc/src/server.rs:119-129` 未绑定 `rpc.max_request_body_size`）；HTTP 层还挂载了 `TimeoutLayer` 30 秒超时（L125-128，超时返 `408 Request Timeout`）；
  - 可选 WebSocket（`rpc.ws_listen_address`，`server.rs:70-78`）与行分隔 TCP（`rpc.tcp_listen_address`，`server.rs:80-88,156-202`，`LinesCodec::new_with_max_length(2 * 1024 * 1024)` 硬编码单行 **2 MiB** 上限，L165）；
  - Batch 请求受 `rpc.rpc_batch_limit` 限制（`server.rs:53-55,275-282`），超限返 `-32602`；且 Batch 内各请求通过 `stream::iter(calls).then(...)` **严格按数组顺序串行执行**（L284-289）。

---

### 1.3 底层完整调用链

```text
HTTP / WS / TCP 请求
  │
  ▼ (1) 传输与 JSON-RPC 帧解析: rpc/src/server.rs:119-129,165,218-298 (handle_jsonrpc)
  │     - HTTP body > Axum DefaultBodyLimit (2 MiB) -> 413 Payload Too Large (未挂载 rpc.max_request_body_size)
  │     - TCP 单行 > LinesCodec 2 MiB -> 行解码错误/断连 (L165)
  │     - 非 UTF-8 / 非法 JSON / 非法 Request 对象 -> -32700 Parse error (L231-255)
  │     - Batch 长度 > rpc_batch_limit -> -32602 Invalid params (L275-282)
  │
  ▼ (2) 模块开关与参数反序列化:
  │     - 若 Pool 未启用 -> 直接返回 -4 RPCModuleIsDisabled (service_builder.rs:289-303)
  │     - #[rpc(openrpc)] 生成的参数解析 (jsonrpc-utils-macros 0.3.0 src/lib.rs:323-353):
  │         • 仅接受 Params::Array 或 Params::None；Params::Map 返回 -32602
  │         • 依次解析 tx (必填 Transaction，所有嵌套 struct 均 #[serde(deny_unknown_fields)])
  │           与 outputs_validator (可选 Option<OutputsValidator>)
  │         • 注意：不校验多余第 3+ 位置参数（静默忽略）
  │
  ▼ (3) RPC 入口与 OutputsValidator 前置校验: rpc/src/module/pool.rs:499-526,612-635 (PoolRpcImpl::send_transaction)
  │     - Transaction -> packed::Transaction -> core::TransactionView (L617-618)
  │     - check_output_validator (L620):
  │         • None | Some(OutputsValidator::Passthrough) -> Ok(())
  │         • Some(OutputsValidator::WellKnownScriptsOnly) -> WellKnownScriptsOnlyValidator::validate (L758-899)
  │             - 逐 output 校验 lock (sighash_all | multisig_all | well_known_lock_scripts)
  │               与 type (None | dao | well_known_type_scripts)
  │             - 失败 -> -1102 PoolRejectedTransactionByOutputsValidator (**未进 tx_pool，不写 recent_reject**)
  │     - **同步阻塞**调用 tx_pool.submit_local_tx(tx) -> Message::SubmitLocalTx (service.rs:261-263,818-826)
  │       (通道发送/接收错误 -> -1 CKBInternalError, pool.rs:625-628)
  │
  ▼ (4) TxPool 同步处理管道: tx-pool/src/process.rs:406-431 (TxPoolService::process_tx, remote = None)
  │     [阶段 1: 非上下文快速拒收 — 失败直接提前返回 Err，**不经 after_process、不写 recent_reject**]
  │       • non_contextual_verify (process.rs:412 -> util.rs:59-86):
  │           1) NonContextualTransactionVerifier::verify (verification/src/transaction_verifier.rs:94-102):
  │              VersionVerifier -> SizeVerifier (<= max_block_bytes 597_000) -> EmptyVerifier (inputs/outputs)
  │              -> DuplicateDepsVerifier (cell_deps/header_deps) -> OutputsDataVerifier (len 匹配)
  │              -> ScriptHashTypeVerifier (仅查 output.lock.hash_type ∈ {0,1,2,4})
  │              失败 -> Reject::Verification -> -302 TransactionFailedToVerify (**不写 recent_reject**)
  │           2) tx_size > TRANSACTION_SIZE_LIMIT (512_000 B) (util.rs:70-76)
  │              失败 -> Reject::ExceededTransactionSizeLimit -> -1110 (**不写 recent_reject**)
  │           3) tx.is_cellbase() (inputs.len()==1 && witnesses.len()==1 && inputs[0].previous_output.is_null())
  │              (util.rs:78-83, shortcut.rs:130-140)
  │              失败 -> Reject::Malformed("cellbase like") -> -1108 (**不写 recent_reject**)
  │
  │     [阶段 2: 队列/孤儿池去重 — 失败直接提前返回，**不写 recent_reject、不重广播**]
  │       • verify_queue_contains(&tx) || orphan_contains(&tx) (process.rs:414-416)
  │         命中 -> Reject::Duplicated -> -1107 PoolRejectedDuplicatedTransaction
  │
  │     [阶段 3: 核心验证与入池 (_process_tx, process.rs:710-782) — 无论成败均进入 after_process]
  │       • 3a) pre_check (读锁, process.rs:275-321):
  │           - check_duplicate_proposal_id (pool_map 去重) -> Reject::Duplicated (-1107)
  │           - resolve_tx(..., rbf=false): 解析 inputs / cell_deps(含 dep_group 展开 <= 2048) / header_deps
  │               • 若返 OutPointError::Dead，尝试 resolve_tx(..., rbf=true) 并查 pool_map.find_conflict_outpoint:
  │                 若池内无直接冲突 tx（如链上已花/同 tx 重复 input）-> 直接返回 Reject::Resolve(Dead) (-301)
  │                 若池内有冲突 tx -> 暂放行至 verify_rtx，留待写锁 submit_entry 仲裁 RBF
  │               • 其他 Resolve 错误 (Unknown/InvalidDepGroup/InvalidHeader/OverMaxDepExpansionLimit) -> -301
  │           - check_tx_fee (util.rs:31-57):
  │               • DaoCalculator::transaction_fee 失败（含 outputs > inputs / 溢出）-> Reject::Malformed (-1108)
  │               • fee < min_fee_rate.fee(tx_size) -> Reject::LowFeeRate (-1104)
  │       • 3b) verify_rtx (无池锁, util.rs:100-139, max_cycles = consensus.max_block_cycles() = 3_500_000_000):
  │           - DaoScriptSizeVerifier (transaction_verifier.rs:867-981) -> DaoLockSizeMismatch / DaoOutputDataMismatch (-302)
  │           - ContextualTransactionVerifier::verify (transaction_verifier.rs:230-240):
  │               MaturityVerifier -> SinceVerifier -> CapacityVerifier (OutputsSumOverflow / InsufficientCellCapacity)
  │               -> CachedScriptVerifier (key = VerifyCacheKey(witness_hash), max_cycles = 3.5B) -> FeeCalculator
  │               失败 -> Reject::Verification (-302)
  │       • 3c) submit_entry (写锁, process.rs:102-176):
  │           - RBF 仲裁:
  │               • enable_rbf() == true (min_rbf_rate > min_fee_rate): check_rbf (pool.rs:573-678)
  │                 检查 6 规则（无新未确认 input / 替换总量 <= 100 / 祖先与被替换后代无交 / 无引用后代输出 / 无 dep 冲突 / fee >= min_replace_fee）
  │                 失败 -> Reject::RBFRejected (-1111)
  │               • enable_rbf() == false 且有冲突 -> Reject::Resolve(OutPointError::Dead) (-301)
  │           - 快照切换复验: 若 pre_resolve_tip != snapshot.tip_hash() -> check_rtx + time_relative_verify (L126-140)
  │           - process_rbf: 移除冲突 tx 及其后代，写 conflicts_cache 并回调 call_reject(RBFRejected)，收集 may_recovered_txs (L196-241)
  │           - _submit_entry -> pool_map.add_entry (Pending / Gap / Proposed):
  │               • check_and_record_ancestors (pool_map.rs:609-667): 祖先数超 max_ancestors_count 且无法通过驱逐 cell_ref_parents 满足 -> Reject::ExceededMaximumAncestorsCount (-1105)；若成功驱逐 cell_ref_parents -> 被驱逐项回调 Reject::Invalidated
  │               • record_entry_edges -> insert_entry -> record_entry_descendants -> 更新统计与订阅回调
  │           - remove_conflict + limit_size (pool.rs:289-326): 若 total_tx_size > max_tx_pool_size 按 EvictKey (Pending->Gap->Proposed) 驱逐并回调 Reject::Full；若新入池 tx 自身被驱逐 -> 返回 Reject::Full (-1106)
  │           - 若 may_recovered_txs 非空 -> 异步重入 verify_queue (L160-170)
  │       • 3d) notify_block_assembler + 异步写 txs_verify_cache (process.rs:761-770)
  │
  ▼ (5) 后置处理 (after_process, process.rs:462-559, remote = None):
        - 若 ret 为 Err(RBFRejected | Resolve(Dead)) 且存在池内冲突 -> tx_pool.record_conflict(tx) (L483-491)
        - Ok(_) -> 发 TxVerificationResult::Ok 给 Relayer 广播 + process_orphan_tx(&tx) 唤醒孤儿交易 (L534-540)
        - Err(Reject::Duplicated(_)) -> **重广播** TxVerificationResult::Ok，**不写 recent_reject** (L542-549)
        - 其他 Err(reject) -> 若 reject.should_recorded() == true -> put_recent_reject(&tx_hash, reject) (L550-555)
        - 最终 RPC 返回 Ok(tx_hash) 或 Err(RPCError::from_submit_transaction_reject(&reject)) (pool.rs:630-634)
```

---

### 1.4 完整入参契约

函数签名（`rpc/src/module/pool.rs:107-111`）：
```rust
fn send_transaction(
    &self,
    tx: Transaction,
    outputs_validator: Option<OutputsValidator>,
) -> Result<H256>;
```

| 位置 | 参数名 | Rust / JSON 类型 | 是否必填 | 默认值（省略或 `null` 时） | 序列化 / 校验规则（源码依据） |
| --- | --- | --- | --- | --- | --- |
| 0 | `tx` | `Transaction`（JSON object） | **必填** | 无 | 必须包含且仅包含以下 7 个键（`#[serde(deny_unknown_fields)]`，`util/jsonrpc-types/src/blockchain.rs:389-424`）：`version`、`cell_deps`、`header_deps`、`inputs`、`outputs`、`outputs_data`、`witnesses`；所有嵌套结构（`CellDep`、`OutPoint`、`CellInput`、`CellOutput`、`Script`）同样标注 `#[serde(deny_unknown_fields)]` |
| 1 | `outputs_validator` | `Option<OutputsValidator>`（JSON string \| `null`） | 可选 | `Passthrough`（`rpc/src/module/pool.rs:504-505`） | `#[serde(rename_all = "snake_case")]`（`util/jsonrpc-types/src/pool.rs:114-121`），严格枚举 2 值：`"passthrough"` \| `"well_known_scripts_only"`；省略与 `null` 均等价于 `"passthrough"` |

`Transaction` 7 个必填字段完整结构契约（`util/jsonrpc-types/src/blockchain.rs:16-424`）：

| 字段路径 | Rust 类型 | JSON 类型 | 是否必填 | 格式 / 约束（源码依据） |
| --- | --- | --- | --- | --- |
| `version` | `Version` (`Uint32`) | `string` | **必填** | `0x` 前缀无冗余前导零 hex `u32`；当前共识仅允许 `"0x0"`（`VersionVerifier`） |
| `cell_deps` | `Vec<CellDep>` | `array` | **必填** | 元素对象含 `out_point: { tx_hash: H256, index: Uint32 }` 与 `dep_type: "code" \| "dep_group"`（`#[serde(rename_all = "snake_case")]`） |
| `header_deps` | `Vec<H256>` | `array` | **必填** | `0x` + 64 位 hex，须为规范链中已存在且不重复的块哈希 |
| `inputs` | `Vec<CellInput>` | `array` | **必填** | 不可为空；元素对象含 `previous_output: { tx_hash: H256, index: Uint32 }` 与 `since: Uint64` |
| `outputs` | `Vec<CellOutput>` | `array` | **必填** | 非 cellbase 不可为空；元素含 `capacity: Uint64`、`lock: Script`、`type: Option<Script>`（键名 `"type"` 可省略或为 `null`）；`Script` 含 `code_hash: H256`、`hash_type`（serde 接受 `"data"`/`"type"`/`"data1"`..`"data127"`，但共识仅启用 `"data"`/`"type"`/`"data1"`/`"data2"`）、`args: JsonBytes` |
| `outputs_data` | `Vec<JsonBytes>` | `array` | **必填** | 长度必须与 `outputs` 相等；元素为 `0x` 前缀偶数位 hex（空字节为 `"0x"`） |
| `witnesses` | `Vec<JsonBytes>` | `array` | **必填** | 元素为 `0x` 前缀偶数位 hex；长度可为 0、少于或多于 `inputs.len()`（由具体脚本决定），不参与 `tx_hash` 计算但计入 `serialized_size_in_block` 与 `witness_hash` |

---

### 1.5 完整出参 Schema

- **成功响应**：`Result<H256>`（`rpc/src/module/pool.rs:111,630-632`）
  - JSON 类型为 `string`，固定格式 `^0x[0-9a-f]{64}$`（`0x` 前缀 + 64 位全小写十六进制字符）。
  - 值等于 `packed::Transaction.raw().calc_tx_hash()`（`RawTransaction` 的 blake2b-256 哈希，**不含 `witnesses`**）。
- **失败响应**：标准 JSON-RPC 2.0 `error` 对象 `{ "code": <i64>, "message": <string>, "data": <string | omitted> }`：
  - 协议/框架错误（`-32700` / `-32602` / `-4`）：`data` 通常省略（`None`）；
  - 业务错误（`-1102` / `-1104` ~ `-1112` / `-301` / `-302` / `-1`）：`RPCError::custom_with_error` / `custom_with_data`（`rpc/src/error.rs:150-174`）统一输出 `message = "<VariantName>: <Display>"` 与 `data = "<Debug (已裁剪 \nStack backtrace:)>"`。

---

## 2. 入参逐字段边界分析表

> 共 **30 个** 原子测试点（`STX-IN-01` ~ `STX-IN-30`）。除明确标明外，所有负向测试点严格遵守**单错隔离原则（One-Fault Isolation）**：基线交易为已签名、手续费足额、输入为成熟 live UTXO 的合法交易（记为 `<VALID_TX>`），每次仅篡改目标 1 个字段或维度。

| 测试点 ID | 目标字段 / 层级 | 输入构造（JSON-RPC `params` 或 `tx` 字段） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `STX-IN-01` | JSON-RPC 协议层 | 畸形 JSON body（如 `{"jsonrpc":"2.0",`）、非法 UTF-8 字节流、`params` 为标量（`"params": 123`）、以及 HTTP `GET /` 请求 | 传输与帧解析异常 | 畸形 JSON / 非 UTF-8 -> HTTP 200 JSON-RPC code `-32700`（`Parse error`，`rpc/src/server.rs:231-255`）；标量 `params` 返回 `-32600`（`Invalid request`）；HTTP `GET /` -> `405 Method Not Allowed`（`server.rs:211-216`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_01_protocol_framing_and_http_get_405` → `assert_jsonrpc_error(-32700)` |
| `STX-IN-02` | JSON-RPC 参数数量 | `params: []`（0 参）及完全省略 `params` 键（`Params::None`） | 缺必填参数 | code `-32602`，message 精确匹配 `"Missing required parameter \`tx\`"`（`jsonrpc-utils-macros 0.3.0 src/lib.rs:328,337`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_02_missing_required_tx` `[params0]` `[params1]` → `assert_jsonrpc_error(-32602)` |
| `STX-IN-03` | JSON-RPC 参数格式 | `params: {"tx": <VALID_TX>, "outputs_validator": "passthrough"}`（JSON-RPC 2.0 命名对象） | 不支持的 `Params::Map` | code `-32602`，message 精确匹配 `"Invalid params: invalid type map, expect an array or null"`（`jsonrpc-utils-macros 0.3.0 src/lib.rs:329`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_03_params_map_rejected` → `assert_jsonrpc_error(-32602)` |
| `STX-IN-04` | JSON-RPC 多余位置参数 | `params: [<VALID_TX>, "passthrough", "extra_3rd_arg"]` | 协议边界（宏行为哨兵） | **成功返回 `tx_hash`**（`jsonrpc-utils-macros 0.3.0 src/lib.rs:323-353` 对含尾部 `Option` 的方法仅消费前 2 项，静默忽略多余位置参数；作为回归哨兵锁定行为） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_04_extra_3rd_positional_arg_ignored` → `tx_hash == expected_hash` |
| `STX-IN-05` | `tx` 顶层结构 | (a) `tx` 为 `null`/`0`/`true`/`[]`/`""`；<br>(b) 依次缺 7 个必填键之一（如缺 `version`/`cell_deps`/`header_deps`/`inputs`/`outputs`/`outputs_data`/`witnesses`）；<br>(c) `tx` 或嵌套 `CellOutput`/`Script`/`CellInput`/`OutPoint`/`CellDep` 含多余未知字段（典型场景：直接传入 `get_transaction` 返回的带 `"hash"` 字段的 `TransactionView`） | 结构类型 / 缺键 / `deny_unknown_fields` | 均返回 code `-32602`：缺键报 `missing field \`<field>\``；含 `"hash"` 等未知字段命中 `#[serde(deny_unknown_fields)]`（`util/jsonrpc-types/src/blockchain.rs:106,162,222,267,352,389`）报 `unknown field \`hash\`, expected one of ...` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_05_tx_structure_missing_and_deny_unknown_fields` → `assert_jsonrpc_error(-32602)` |
| `STX-IN-06` | `tx.version` (`Version`) | (a) `"0x0"`（合法基线）；<br>(b) `"0x1"`、`"0xffffffff"`（合法 `Uint32` 但非零版本） | 业务版本边界 | (a) 通过；(b) 通过 serde 后在 `NonContextualTransactionVerifier::version`（`transaction_verifier.rs:338-344`）报 code **`-302`**（`TransactionFailedToVerify`），message 含 `"MismatchedVersion: expected 0, got 1"`（或 `4294967295`），且**不写 `recent_reject`**（`get_transaction` 返 `"unknown"`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_06_nonzero_tx_version_not_recorded` `[0x1]` `[0xffffffff]` → `assert_jsonrpc_error(-302)` |
| `STX-IN-07` | `tx.version` (`Uint32` 格式) | `"0"`、`"0x"`、`""`、`"0X0"`、`"0x00"`、`"0x01"`、`"0x-1"`、`"0x100000000"`（`u32::MAX+1`）、裸数字 `0`、`null`；另测正号边界 `"0x+0"` | `Uint32` 通用边界字典 | 前述非法格式全部在 serde 阶段报 code **`-32602`**（分别命中 `without \`0x\` prefix` / `with redundant leading zeros` / `number too large` / `invalid type`，`uints.rs:60-78`）；`"0x+0"` 因 Rust `u32::from_str_radix("+0", 16) == Ok(0)` 会被解析为 `0` 放行（锁定为已知规格边界，见第 7 节） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_07_tx_version_uint32_boundaries_and_plus_zero` → `assert_jsonrpc_error(-32602)` |
| `STX-IN-08` | `tx.cell_deps`（空数组与 `dep_type` 枚举） | (a) `cell_deps: []`（对需代码定位的普通 secp256k1 交易 vs 仅内置 `TYPE_ID`/无外链代码场景对照）；<br>(b) 合法 `"code"` 与 `"dep_group"`；<br>(c) 非法 `dep_type`：`"Code"`、`"DEP_GROUP"`、`"dep-group"`、`"unknown"`、`""`、`0`、`null` | 枚举全集与非法值 | (a) secp256k1 缺 dep 时通过非上下文校验，在脚本执行阶段报 `-302`（`ScriptNotFound`）并写 `recent_reject`；(b) `"code"` 与 `"dep_group"` 正常解析；(c) 大小写/未知/类型错均报 **`-32602`**（`unknown variant` / `invalid type`，`blockchain.rs:300-316`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_08_cell_deps_empty_code_dep_group_and_invalid_enum` → `assert_jsonrpc_error(-302)` |
| `STX-IN-09` | `tx.cell_deps`（重复项边界） | (a) 两个完全相同的 `CellDep`（同 `out_point` + 同 `dep_type`）；<br>(b) 同 `out_point` 但一个 `"code"`、一个 `"dep_group"` | 重复依赖边界 | (a) `DuplicateDepsVerifier`（`transaction_verifier.rs:490-498`）报 **`-302`**（`DuplicateCellDeps`），**不写 `recent_reject`**；<br>(b) 因 `CellDep` 相等性含 `dep_type`，跳过 `DuplicateCellDeps`，在 `resolve_transaction` 展开 `"dep_group"` 时按数据格式决定（非合法 `OutPointVec` 则报 `-301 InvalidDepGroup` 并写 `recent_reject`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_09_cell_deps_duplicate_vs_distinct_dep_type` → `assert_jsonrpc_error(-302)` |
| `STX-IN-10` | `tx.cell_deps`（无效 `out_point` 与 `dep_group` 展开） | (a) `out_point.tx_hash` 不存在或 `index` 越界；<br>(b) `out_point` 指向已死 UTXO；<br>(c) `dep_type: "dep_group"` 指向空数据 Cell、非合法 molecule `OutPointVec` 数据 Cell、空 `OutPointVec` Cell、或成员含已死/不存在 Cell；<br>(d) `dep_group` 展开总 dep 数超过 `MAX_DEP_EXPANSION_LIMIT = 2048`（`2049` 个） | 依赖解析与展开上限 | 全部在 `resolve_transaction`（`util/types/src/core/cell.rs:33,645-680,762-778`）拦截，报 code **`-301`**（`TransactionFailedToResolve`），message 分别含 `Unknown` / `Dead` / `InvalidDepGroup` / `OverMaxDepExpansionLimit`，且**全部写入 `recent_reject`（`type: "Resolve"`）** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_input_validation_resolve_verify_and_reject_recording` → `_verify_dep_group_and_headers` |
| `STX-IN-11` | `tx.cell_deps`（未成熟 cellbase） | 将刚挖出且未满 `cellbase_maturity`（dev 链为 `4` epoch，普通块 `block_number > 0`）的 cellbase output 作为 `cell_dep` | Cellbase 成熟度边界 | `MaturityVerifier`（`transaction_verifier.rs:459-470`）报 code **`-302`**（`TransactionFailedToVerify`），message 含 `"CellbaseImmaturity(CellDeps[0])"`，且**写入 `recent_reject`（`type: "Verification"`）** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_maturity_dao_precheck_and_rbf_off_boundaries` → `_verify_aux_cellbase_maturity` |
| `STX-IN-12` | `tx.header_deps`（合法、格式与重复） | (a) `header_deps: []` 与合法规范链块哈希（含全大写 hex 归一化）；<br>(b) 非法 `H256`（缺 `0x`、长度 63/65、含 `'g'`、前后空白、10KB 超长串、非 string）；<br>(c) 两个相同规范链块哈希 | `H256` 边界与重复检查 | (a) 成功入池；(b) serde 阶段报 **`-32602`**（`invalid format`/`invalid length`/`InvalidCharacter`）；(c) `DuplicateDepsVerifier`（`transaction_verifier.rs:499-504`）报 **`-302`**（`DuplicateHeaderDeps`），**不写 `recent_reject`** | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_12_header_deps_valid_invalid_and_duplicate` → `assert_jsonrpc_error(-302)` |
| `STX-IN-13` | `tx.header_deps`（不存在与侧链块头） | (a) 随机不存在 32 字节块哈希（含全零/全 F）；<br>(b) 节点本地已存储的非规范侧链块哈希（`get_fork_block` 可见但不在主链） | 规范链块头约束 | `resolve_transaction`（`cell.rs:736-738`）调用 `header_checker.check_valid` 失败，均报 code **`-301`**（`TransactionFailedToResolve`），message 含 `"InvalidHeader"`，且**写入 `recent_reject`** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_input_validation_resolve_verify_and_reject_recording` → `_verify_header_deps_and_fork` + `assert_jsonrpc_error(-301)` |
| `STX-IN-14` | `tx.inputs`（空数组） | `inputs: []`（保留合法 `outputs` 与 `outputs_data`） | 必填非空集合边界 | `EmptyVerifier`（`transaction_verifier.rs:393-397`）报 code **`-302`**（`TransactionFailedToVerify`），message 含 `"Empty(Inputs)"`，且**不写 `recent_reject`**（`get_transaction` 返 `"unknown"`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_14_empty_inputs_rejected_unrecorded` → `assert_jsonrpc_error(-302)` |
| `STX-IN-15` | `tx.inputs`（cellbase-like null outpoint 精确分叉） | `inputs: [{"previous_output": {"tx_hash": "0x00..00", "index": "0xffffffff"}, "since": "0x0"}]`：<br>(a) 搭配 **`witnesses.len() == 1`**（再分别配非空 `outputs` 与空 `outputs: []`）；<br>(b) 搭配 **`witnesses: []`**（或 `witnesses.len() == 2`）与非空 `outputs` | `is_cellbase()` 隐藏条件分叉 | 核验 `util/gen-types/src/extension/shortcut.rs:130-140`：`is_cellbase()` 要求 `inputs.len()==1 && witnesses.len()==1 && inputs[0].previous_output.is_null()`：<br>• (a) 命中 `is_cellbase() == true`（即使 `outputs: []` 也跳过 `Empty(Outputs)`，`transaction_verifier.rs:398`），在 `util.rs:78-83` 报 **`-1108`**（`PoolRejectedMalformedTransaction`: `"Malformed cellbase like transaction"`），**不写 `recent_reject`**；<br>• (b) `is_cellbase() == false`，穿透至 `resolve_tx` 报 **`-301`**（`TransactionFailedToResolve`: `Unknown(OutPoint { tx_hash: 0x00..00, index: 0xffffffff })`），且**写入 `recent_reject`**！ | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_15_cellbase_like_null_outpoint_fork` → `assert_jsonrpc_error(-1108)` |
| `STX-IN-16` | `tx.inputs`（同笔交易内重复 input） | `inputs` 含 2 个元素指向同一个 live UTXO（其余字段合法） | 同交易双花 | `resolve_transaction`（`cell.rs:722-724`）经 `current_inputs.insert` 拦截，报 code **`-301`**（`TransactionFailedToResolve`），message 含 `"Dead("`（并因池内无冲突交易跳过 RBF 候选，`process.rs:300-309`），**写入 `recent_reject`** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_input_validation_resolve_verify_and_reject_recording` → `_verify_inputs_and_onchain_double_spend` |
| `STX-IN-17` | `tx.inputs`（已死 / 未知 / 未成熟 cellbase） | (a) 指向链上已花 UTXO；<br>(b) 指向不存在 `tx_hash` 或越界 `index`；<br>(c) 指向未满 `cellbase_maturity` 的非创世 cellbase（及创世块 cellbase `block_number == 0` 豁免成熟度对照，`transaction_verifier.rs:436`） | 输入解析与成熟度边界 | (a) 报 **`-301`**（`Dead`）；(b) 报 **`-301`**（`Unknown`）；(c) 普通未成熟 cellbase 报 **`-302`**（`CellbaseImmaturity(Inputs[0])`），创世块 cellbase 可立即消费；(a)(b)(c) 失败路径**均写入 `recent_reject`** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_input_validation_resolve_verify_and_reject_recording` → `_verify_inputs_and_onchain_double_spend`<br>- [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_maturity_dao_precheck_and_rbf_off_boundaries` → `assert_jsonrpc_error(-302)` |
| `STX-IN-18` | `tx.inputs[i].since`（绝对与相对时间锁全边界） | (a) `"0x0"`（无锁）；<br>(b) 保留位非零（`0x0100_0000_0000_0000` / `0x1f00_0000_0000_0000`）或非法 metric=`0b11`（`0x6000_0000_0000_0001`）；<br>(c) 绝对块高：等于 `tx_env.block_number(proposal_window)`（通过）vs `+1`（`Immature`）；<br>(d) 相对块高：对已确认 Cell `delta == diff`（通过）vs `diff + 1`（`Immature`）；对**交易池内未确认父交易 output**设任意相对 `since`（`transaction_info == None`，`transaction_verifier.rs:721-724` 直接报 `Immature`！）；<br>(e) Epoch 分数格式非法（`length == 0` 或 `index >= length` 致 `!is_well_formed_increment()`）与未成熟 Epoch；<br>(f) 绝对/相对时间戳未成熟，以及超大时间戳 `0x40ffffffffffffff`（`value.checked_mul(1000)` 溢出返回 `None` -> `InvalidSince`，`transaction_verifier.rs:634`） | RFC-0017 `Since` 全边界与溢出抗 panic | (b)/(e 非法格式)/(f `0x40ffffffffffffff`) 报 **`-302`**（`InvalidSince(Inputs[0])`，且无 panic/backtrace）；(c)/(d)/(e 未成熟)/(f 未成熟) 报 **`-302`**（`Immature(Inputs[0])`）；**全部写入 `recent_reject`** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_input_validation_resolve_verify_and_reject_recording` → `_verify_since_boundaries` |
| `STX-IN-19` | `tx.inputs[i]` 反序列化边界 | `previous_output.index` 非法 `Uint32` / 溢出 `0x100000000`；`since` 非法 `Uint64` / 溢出 `0x10000000000000000` / 冗余前导零 `"0x00"` / 裸数字 `0`；嵌套多余未知字段 | 嵌套字段类型/溢出边界 | serde 阶段拦截，报 code **`-32602`** | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_19_inputs_nested_deserialization_boundaries` → `assert_jsonrpc_error(-32602)` |
| `STX-IN-20` | `tx.outputs` & `outputs_data`（空数组与长度错配） | (a) `outputs: []`, `outputs_data: []`（非 cellbase）；<br>(b) `outputs.len() == 2`, `outputs_data.len() == 1`；<br>(c) `outputs.len() == 1`, `outputs_data.len() == 2` | 非空与并行数组对齐边界 | 均在 `NonContextualTransactionVerifier` 拦截并报 code **`-302`**，且**均不写 `recent_reject`**：(a) `Empty(Outputs)`（`transaction_verifier.rs:398-402`）；(b)/(c) `OutputsDataLengthMismatch`（`transaction_verifier.rs:820-828`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_20_outputs_and_outputs_data_mismatch` → `assert_jsonrpc_error(-302)` |
| `STX-IN-21` | `tx.outputs[i].capacity`（占用容量与收支守恒） | (a) `output.capacity == occupied_capacity - 1` vs 精确 `occupied_capacity`（含空数据 61 CKB 与带 `outputs_data`/`type` 脚本增容）；<br>(b) 非 DAO 提款交易 `sum(outputs.capacity) == sum(inputs.capacity) + 1`（输出大于输入）；<br>(c) 多输出 `sum(outputs.capacity)` 触发 `u64` 溢出（如两个 `0xffffffffffffffff`） | 容量守恒与阶段拦截差异 | (a) `occupied_capacity - 1` 在 `CapacityVerifier`（`transaction_verifier.rs:550-560`）报 **`-302`**（`InsufficientCellCapacity`），精确相等通过；<br>(b) **关键源码真值**：`outputs > inputs` 在 `pre_check::check_tx_fee`（`tx-pool/src/util.rs:37-44`）提前被 `DaoCalculator::transaction_fee` 拦截，返回 **`-1108 PoolRejectedMalformedTransaction`**（而非 `-302 OutputsSumOverflow`！）；<br>(c) 溢出同样在 `check_tx_fee` 返回 **`-1108`**；(a)(b)(c) **均写入 `recent_reject`** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_input_validation_resolve_verify_and_reject_recording` → `assert_jsonrpc_error(-302)` + `assert_jsonrpc_error(-1108)` |
| `STX-IN-22` | `outputs[i].lock/type.hash_type` | (a) 合法启用值：`"data"`、`"type"`、`"data1"`、`"data2"`；<br>(b) **serde 合法但共识未启用值 `"data3"` 与 `"data127"`**（`blockchain.rs:16-48` vs `ENABLED_SCRIPT_HASH_TYPE` `constant/src/consensus.rs:7-12`）：分别置于 `output.lock.hash_type` 与 `output.type.hash_type`；<br>(c) 非法值：`"Data"`、`"TYPE"`、`"data0"`、`"data128"`、`"unknown"`、`0` | 枚举启用集 vs 扩展集不对称边界 | (a) 通过；<br>(b) **关键源码差异**：置于 `output.lock` 时命中 `NonContextualTransactionVerifier::script_hash_type`（`transaction_verifier.rs:845-859`）报 **`-302`**（`ScriptHashTypeNotPermitted`）且**不写 `recent_reject`**；置于 `output.type` 时绕过 `ScriptHashTypeVerifier`（它只检查 `lock`！），直至 `ContextualTransactionVerifier` 脚本执行报 **`-302`**（`InvalidScriptHashType`/VM 错误）且**写入 `recent_reject`**！<br>(c) serde 阶段报 **`-32602`** | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_22_script_hash_type_enabled_extended_and_invalid` → `assert_jsonrpc_error(-32602)` |
| `STX-IN-23` | `outputs` 嵌套 `Script` / `outputs_data` 编码边界 | `code_hash` 畸形 `H256`；`args` 与 `outputs_data[i]` 合法 `"0x"` / `"0x00"` / 大写 `"0xABCD"` vs 非法奇数位 `"0x0"` / `"0xabc"`、缺 `0x`、`"0X00"`、非 hex 字符、非 string；`CellOutput` 省略 `"type"` 键 vs `"type": null` | `JsonBytes` / `Option<Script>` 边界 | 格式异常统一在 serde 阶段报 **`-32602`**（`util/jsonrpc-types/src/bytes.rs:88-104`）；省略 `"type"` 键与 `"type": null` 行为完全等价 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_23_outputs_script_bytes_and_optional_type` → `assert_jsonrpc_error(-32602)` |
| `STX-IN-24` | DAO 预脚本校验（`DaoScriptSizeVerifier`） | (a) DAO withdraw phase-1 交易中，输出 Cell 的 `lock.total_size()` 与对应输入 DAO deposit Cell 不等（如改长/改短 1 字节 `args`）；<br>(b) 非全零 DAO `outputs_data[i]` 但同下标 `inputs[i]` 不是 DAO deposit cell | 预脚本业务不变量 | 均在 VM 执行前由 `DaoScriptSizeVerifier`（`tx-pool/src/util.rs:114,127`、`transaction_verifier.rs:867-981`）拦截，报 **`-302`**（`DaoLockSizeMismatch` / `DaoOutputDataMismatch`），且**写入 `recent_reject`** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_maturity_dao_precheck_and_rbf_off_boundaries` → `_verify_aux_dao_precheck` |
| `STX-IN-25` | `tx.witnesses` (`Vec<JsonBytes>`) | (a) `witnesses: []`（always-success 合法 vs secp256k1 签名缺失报 `-302 ValidationFailure`）；<br>(b) 附加尾部 witness 后重签（如 `["<sig>", "0xdeadbeef"]`）；<br>(c) 畸形 `JsonBytes`（`"0x0"`、`"abcd"`、`123`、`null`） | 见证长度 / 哈希无关性 / 格式边界 | (a) always-success 成功；secp256k1 报 `-302` 且响应不含 `Stack backtrace`；<br>(b) 多余 witness 被允许入池，**返回的 `tx_hash` 与无多余 witness 版本完全相同**，但 `serialized_size_in_block` 增大（影响 `min_fee` 与 `512_000` 上限）；<br>(c) serde 报 **`-32602`** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_input_validation_resolve_verify_and_reject_recording` → `assert_jsonrpc_error(-302)` + `assert_jsonrpc_error(-32602)` + `client.send_transaction(extra, 'passthrough') == calc_tx_hash(signed)` |
| `STX-IN-26` | `outputs_validator`（默认与 `passthrough` 等价类） | 构造含自定义非知名 lock script（如 always-success）或自定义 type script 的合法交易，分别传入：(a) 1 参省略 `[tx]`；(b) 显式 `null` `[tx, null]`；(c) `[tx, "passthrough"]` | 可选参默认行为核验 | 三者全部命中 `pool.rs:504-505`（`None \| Some(OutputsValidator::Passthrough) => Ok(())`），均**成功放行入池**，返回相同 `tx_hash` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_26_outputs_validator_default_and_passthrough` → `got == expected_hash` |
| `STX-IN-27` | `outputs_validator = "well_known_scripts_only"`（合法全路径） | 显式传入 `[tx, "well_known_scripts_only"]`，逐一构造合法输出：<br>(a) `secp256k1_blake160_sighash_all`（`hash_type="type"`, 20B args）+ `type=null`；<br>(b) `secp256k1_blake160_multisig_all`（`hash_type="type"`, 20B args 与 28B args 含合法 `since` flags 如相对时间戳）；<br>(c) DAO type（`hash_type="type"`）配 20B lock 或 28B multisig lock 含**绝对 Epoch** `since`（`0x20...`） | 知名脚本白名单合法全集 | 全部通过 `WellKnownScriptsOnlyValidator::validate`（`pool.rs:758-898`）并成功入池 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_27_well_known_scripts_only_valid_paths` → `got == tx_hash` |
| `STX-IN-28` | `outputs_validator = "well_known_scripts_only"`（拒绝全路径） | 传入 `[tx, "well_known_scripts_only"]`，单错隔离构造：<br>(a) 自定义 lock（如 always-success）；<br>(b) `sighash_all` 错 `hash_type="data"` 或 `args.len() ∈ {19, 21}`；<br>(c) `multisig_all` 错 `args.len() ∈ {19, 27, 29}` 或 28B 含非法 `since` flags；<br>(d) 自定义 type script；<br>(e) DAO type 错 `hash_type="data"` 或搭配 28B lock 但 `since` 为相对时间戳/绝对块高（非绝对 Epoch）；<br>(f) 多 output 交易中第 0 个合法、第 1 个非法；以及单个 output 同时非法 lock + 非法 type | 知名脚本白名单拒绝全集与错误信息覆盖 | 全部报 code **`-1102`**（`PoolRejectedTransactionByOutputsValidator`），message 含 `"OutputsValidator set in params[1]: well_known_scripts_only"`，**不写 `recent_reject`**（`get_transaction` 返 `"unknown"`）；<br>**源码关键细节**：因 `validate_lock_script` / `validate_type_script` 以 `.or_else` 链收尾（`pool.rs:773-784`），上游 `HashType`/`CodeHash`/`ArgsLen`/`ArgsSince` 均被末尾覆盖，对外 `error.data` 恒为 `"output index: <i>, error: NotWellKnownLockScript"` 或 `"NotWellKnownTypeScript"`；(f) 分别精确报 `output index: 1` 及优先报 `NotWellKnownLockScript` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_28_well_known_scripts_only_rejection_paths` → `assert_jsonrpc_error(-1102)` |
| `STX-IN-29` | `outputs_validator`（非法枚举值与类型） | 大小写变体（`"Passthrough"`、`"PASSTHROUGH"`、`"WellKnownScriptsOnly"`）、中划线（`"well-known-scripts-only"`）、旧文档别名/未知串（`"default"`、`"other"`、`""`）、非法 JSON 类型（`0`/`true`/`{}`/`[]`） | 枚举非法边界 | 全部在 serde 阶段拦截，报 code **`-32602`**，message 含 `"Invalid parameter for \`outputs_validator\`"` 与 `"unknown variant"` / `"invalid type"` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_29_outputs_validator_invalid_enum_and_types` → `assert_jsonrpc_error(-32602)` |
| `STX-IN-30` | 跨层与跨阶段校验优先级哨兵 | 构造 5 组多错同时注入：<br>(a) `Pool` 禁用 + 畸形 `tx` -> 优先报 **`-4`**；<br>(b) 非法 `tx` + 非法 `outputs_validator` -> 从左到右优先报 `tx` 的 **`-32602`**；<br>(c) 自定义 lock + `"well_known_scripts_only"` + 非零 `version="0x1"` -> `outputs_validator` 早于 `non_contextual_verify`，报 **`-1102`**；<br>(d) `version="0x1"` 分别叠加空输入、超限 cellbase（两者互斥） -> `non_contextual_verify` 内 `Version` 优先，报 **`-302 MismatchedVersion`**；<br>(e) 池中交易分别换成无效签名、增大见证并重签以降低费率（同哈希且单独提交报 `-1104`），先查重再验费率或验签，报 **`-1107 Duplicated`** | 流水线优先级锁定（`P`） | 严格按 `1.3` 节调用链阶段顺序短路返回对应错误码，不被下游错误遮蔽 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_30_duplicate_precedes_low_fee` → `calc_tx_hash(padded) == tx_hash` + `assert_jsonrpc_error(-1104)` + `assert_jsonrpc_error(-1107)` + `client.get_transaction(tx_hash)['transaction']['witnesses'] == original['witnesses']`<br>- [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_in_30_cross_stage_validation_priority` → `serialized_size_in_block(cellbase) == 512001` + `assert_jsonrpc_error(-32602)` + `assert_jsonrpc_error(-1102)` + `assert_jsonrpc_error(-302)` + `assert_jsonrpc_error(-1107)`<br>- [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_disable_pool_module_returns_minus_4` → `_assert_disabled_module_calls` + `assert_jsonrpc_error(-4)` + `'rpc.modules' in err['message']` |

> **子场景边界 / Gap**：`STX-IN-30(d)` 的空输入与单个 cellbase 输入互斥，分别与错误版本组合。(e) 原设想的「同哈希重复 + 改成不存在的输入」会改变 raw transaction 和交易哈希，故不将缺 UTXO 与查重的组合计为已证实；低费率则通过扩展见证而非修改绝对手续费构造。`STX-OUT-08` 用独立 peer、后发对照和池状态判定传播结果；`verify_queue` 只在本地验证重复与不落库，异步出队可能随后正常广播，未把队列分支的网络静默或原始帧数量计为已证实。

---

## 3. 出参、错误码全集与「拒绝原因 × 落库 `recent_reject`」真值矩阵

### 3.1 完整「拒绝原因 × 触发阶段 × 精确错误码 × `recent_reject` 落库」真值矩阵

> **核心规律（核验自 `tx-pool/src/process.rs:406-431,532-558` 与 `util/types/src/core/tx_pool.rs:100-102`）**：  
> 一次 `send_transaction` 拒绝是否落库 `recent_reject`（使 `get_transaction` 返回 `tx_status.status == "rejected"`），由**两个必要条件同时决定**：
> 1. 错误必须发生在 **`_process_tx`（阶段 3）内**以便流入 `after_process`（阶段 0 `outputs_validator`、阶段 1 `non_contextual_verify`、阶段 2 `verify_queue/orphan` 去重均提前 `return Err`，**绝不经过 `after_process`**）；
> 2. `reject.should_recorded() == true`（`Reject::Duplicated` 为 `false`；`v0.211.0` 中 `ExcessiveVerifyTime`/`VerificationPanic`/`is_verification_interrupted()` 亦为 `false`）。

| 序号 | 精确 JSON-RPC 错误码 | `RPCError` 枚举名 | 内部 `Reject` / 错误来源 | 触发阶段与源码行号 | `error.data` 与 `message` 特征 | 是否落库 `recent_reject`（`get_transaction` 状态） | 额外副作用 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| E1 | **`-32700`** | `ParseError` | 非 UTF-8 / 畸形 JSON | 传输帧解析（`rpc/src/server.rs:231-255`） | `message: "Parse error"`, 无 `data` | **不落库**（无 `tx_hash`） | 无 |
| E1a | **`-32600`** | `Invalid request` | 标量 `params` | JSON 可解析，但不是合法的 RPC 调用 |
| E2 | **`-32602`** | `InvalidParams` | 缺参 / `Params::Map` / serde 反序列化失败 / Batch 超限 | 参数解析（`jsonrpc-utils-macros`、`server.rs:278`） | `message` 含 `Invalid parameter for ...` 或 `Missing required parameter` | **不落库**（`unknown`） | 无 |
| E3 | **`-4`** | `RPCModuleIsDisabled` | `rpc.modules` 未启用 `"Pool"` | 模块开关桩（`service_builder.rs:289-303`） | `message` 含 ``in the module `Pool` ``，无 `data` | **不落库**（`unknown`） | 早于参数反序列化 |
| E4 | **`-1`** | `CKBInternalError` | `tx_pool` 通道满/关闭或接收错误（`v0.211.0` 另含 `VerificationPanic`） | 控制器通信（`pool.rs:625-628`、`error.rs:241-243`） | `message: "CKBInternalError: ..."`, 有 `data` | **不落库**（`unknown`） | 无 |
| E5 | **`-1102`** | `PoolRejectedTransactionByOutputsValidator` | `WellKnownScriptsOnlyValidator` 拒绝 | **阶段 0（RPC 层）**（`pool.rs:513-524,620`） | `message` 含 `params[1]: well_known_scripts_only`；`data` 为 `"output index: <i>, error: NotWellKnown*Script"` | **不落库**（**`unknown`**） | 未进入 `tx_pool` |
| E6 | **`-1103`** | `PoolRejectedTransactionByIllTransactionChecker` | **【死代码 / 永不可达】** | 仅定义于 `rpc/src/error.rs:89`；`rpc.reject_ill_transactions` 未接入任何 handler | — | **不可触发** | 见第 7 节 |
| E7 | **`-1104`** | `PoolRejectedTransactionByMinFeeRate` | `Reject::LowFeeRate(rate, min_fee, actual)` | **阶段 3a `pre_check::check_tx_fee`**（`util.rs:50-55`） | `message` 含 `min fee rate` / `at least <min>` / `only <actual>` | **落库**（**`rejected`**, `type: "LowFeeRate"`） | 无 |
| E8 | **`-1105`** | `PoolRejectedTransactionByMaxAncestorsCountLimit` | `Reject::ExceededMaximumAncestorsCount` | **阶段 3c `submit_entry::check_and_record_ancestors`**（`pool_map.rs:624-626`） | `message` 含 `exceeded maximum ancestors count limit` | **落库**（**`rejected`**, `type: "ExceededMaximumAncestorsCount"`） | 无 |
| E9 | **`-1106`** | `PoolIsFull` | `Reject::Full(msg)`（含新入池 tx 自身被 `limit_size` 驱逐或总大小/cycles 溢出） | **阶段 3c `submit_entry::limit_size`**（`process.rs:156-158`、`pool.rs:311-320`、`pool_map.rs:743-754`） | `message` 含 `pool is full` 与 `fee_rate` | **落库**（**`rejected`**, `type: "Full"`） | 若为 `limit_size` 驱逐自身，会在 `call_reject` 与 `after_process` 各写一次（幂等覆盖） |
| E10-A | **`-1107`** | `PoolRejectedDuplicatedTransaction` | `Reject::Duplicated(hash)`（命中 `verify_queue` 或 `orphan` 池） | **阶段 2**（`process.rs:414-416`） | `message` 含 `already exists in transaction_pool` | **不落库**（原态保持 `unknown`） | **不触发重广播** |
| E10-B | **`-1107`** | `PoolRejectedDuplicatedTransaction` | `Reject::Duplicated(hash)`（命中 `pool_map` 的 `Pending`/`Gap`/`Proposed`） | **阶段 3a `pre_check`**（`process.rs:287`、`util.rs:20-29`） | 同上 | **不落库**（原池状态保持 `pending`/`proposed`） | `after_process:542-549` **触发向 P2P peers 重广播**（`TxVerificationResult::Ok`） |
| E11-A | **`-1108`** | `PoolRejectedMalformedTransaction` | `Reject::Malformed("cellbase like", "")` | **阶段 1 `non_contextual_verify`**（`process.rs:412`、`util.rs:78-83`） | `message: "PoolRejectedMalformedTransaction: Malformed cellbase like transaction"` | **不落库**（**`unknown`**） | 提前返回，未进 `after_process` |
| E11-B | **`-1108`** | `PoolRejectedMalformedTransaction` | `Reject::Malformed(err, "expect (outputs capacity) <= (inputs capacity)")`（`DaoCalculator::transaction_fee` 失败，如 `outputs > inputs` 或溢出） | **阶段 3a `pre_check::check_tx_fee`**（`util.rs:37-44`） | `message` 含 `Malformed ... transaction`；`data` 含 `expect (outputs capacity) <= (inputs capacity)` | **落库**（**`rejected`**, `type: "Malformed"`） | 经 `after_process` 写库 |
| E12 | **`-1109`** | `TransactionExpired` | `Reject::Expiry(ts)` | 仅在区块更新 `remove_expired` 异步驱逐产生（`pool.rs:282-283`），同步 `send_transaction` 永不返回 | — | 异步驱逐时**落库**（`type: "Expiry"`） | 仅见于 `get_transaction` / 订阅 |
| E13 | **`-1110`** | `PoolRejectedTransactionBySizeLimit` | `Reject::ExceededTransactionSizeLimit(actual, 512_000)`（仅限 `512_001..=597_000 B`） | **阶段 1 `non_contextual_verify`**（`process.rs:412`、`util.rs:70-76`） | `message` 含 `Transaction size <actual> exceeded maximum limit 512000` | **不落库**（**`unknown`**） | 提前返回，未进 `after_process` |
| E14 | **`-1111`** | `PoolRejectedRBF` | `Reject::RBFRejected(reason)`（6 条 RBF 规则任一失败或意外输入边冲突） | **阶段 3c `submit_entry::check_rbf`**（`process.rs:112`、`pool.rs:573-678`、`edges.rs:40-48`） | `message` 含 `RBF rejected: <详细原因>` | **落库**（**`rejected`**, `type: "RBFRejected"`） | `after_process:483-491` **写入 `conflicts_cache`**（`get_raw_tx_pool(true).conflicted` 可见） |
| E15 | **`-1112`** | `PoolRejectedInvalidated` | `Reject::Invalidated(msg)`（祖先超限时驱逐 `cell_ref_parents`） | **阶段 3c `submit_entry`**（`process.rs:147-153`）— 仅回调给**被驱逐的旧交易**，提交者自身返回 `Ok(tx_hash)` | — | 被驱逐旧交易**落库**（`type: "Invalidated"`） | 提交者成功入池 |
| E16 | **`-1113`** | `PoolRejectedTransactionByVerifyTimeLimit`（仅 `v0.211.0`） | `Reject::ExcessiveVerifyTime` | **仅 `test_tx_pool_accept`**（`ckb-private` `process.rs:822`）及远程交易；**同步 `send_transaction` 永不触发** | — | **不落库**（`should_recorded() == false`） | 见第 1.1 节与第 7 节 |
| E17 | **`-301`** | `TransactionFailedToResolve` | `Reject::Resolve(OutPointError::*)`（`Unknown` / `Dead` / `InvalidDepGroup` / `InvalidHeader` / `OverMaxDepExpansionLimit`） | **阶段 3a `pre_check`**（`process.rs:291-316`）或 **阶段 3c RBF 关闭时冲突**（`process.rs:118-120`）或 **快照切换 `check_rtx`**（`process.rs:135`） | `message` 含 `Resolve failed <Variant>(...)` | **落库**（**`rejected`**, `type: "Resolve"`） | 若为 `Dead` 且存在池内冲突（RBF 关闭），`after_process:483-491` 亦**写入 `conflicts_cache`** |
| E18-A | **`-302`** | `TransactionFailedToVerify` | `Reject::Verification(TransactionError)`：`MismatchedVersion` / `ExceededMaximumBlockBytes (>597_000B)` / `Empty` / `DuplicateCellDeps` / `DuplicateHeaderDeps` / `OutputsDataLengthMismatch` / `ScriptHashTypeNotPermitted` | **阶段 1 `non_contextual_verify`**（`process.rs:412`、`util.rs:63-65`） | `message` 含 `Verification failed Transaction(...)`，`data` 已剔除 `Stack backtrace:` | **不落库**（**`unknown`**） | 提前返回，未进 `after_process` |
| E18-B | **`-302`** | `TransactionFailedToVerify` | `Reject::Verification(Error)`：`DaoLockSizeMismatch` / `DaoOutputDataMismatch` / `CellbaseImmaturity` / `InvalidSince` / `Immature` / `InsufficientCellCapacity` / `OutputsSumOverflow(DAO)` / `ScriptError(ValidationFailure / ScriptNotFound / ExceededMaximumCycles(3.5B))` | **阶段 3b `verify_rtx`**（`process.rs:729-739`）或 **阶段 3c 快照切换 `time_relative_verify`**（`process.rs:139`） | `message` 含 `Verification failed ...`，`data` 已剔除 `Stack backtrace:` | **落库**（**`rejected`**, `type: "Verification"`） | 经 `after_process` 写库 |

---

### 3.2 跨接口一致性 Oracle 清单（挂钩 `INV-POOL-*` 与 `INV-SUB-01`）

| 挂钩不变量 ID | 校验维度 | 交叉比对 RPC 接口 | 必须满足的精确不变量 |
| --- | --- | --- | --- |
| **`INV-POOL-01`** | 池全局计数与资源汇总 | `tx_pool_info()` / `get_raw_tx_pool(true)` | `send_transaction` 成功返回后瞬间，`tx_pool_info` 的 `pending`/`proposed`/`total_tx_size`/`total_tx_cycles` 严格增加对应交易（或扣减被 RBF 替换的旧包），且与 `get_raw_tx_pool(true)` 逐笔求和精确相等 |
| **`INV-POOL-02`** | 单交易状态、费率、周期与时间戳 | `get_transaction(tx_hash)` / `get_raw_tx_pool(true)` / `get_pool_tx_detail_info(tx_hash)` / `estimate_cycles(tx)` | `send_transaction` 返回的 `tx_hash` 立即在三接口可见；`cycles == estimate_cycles(tx)`；`fee == sum(inputs) - sum(outputs)`；`size == tx.serialized_size_in_block()`；`entry_status ∈ {"pending","gap"}` 对应 `get_transaction` 为 `"pending"`，`"proposed"` 对应 `"proposed"` |
| **`INV-POOL-03`** | RBF 最小替换费闭环 | `get_transaction(old_tx).min_replace_fee` / `send_transaction(new_tx)` | 设 `required = sum(conflicts + descendants fee) + floor(min_rbf_rate * new_tx.size / 1000)`：提交 `new_tx.fee == required - 1` 必报 `-1111`，提交 `new_tx.fee == required` 必成功；特别注意当 `new_tx.size == old_tx.size` 且单冲突时，`required == get_transaction(old_tx).min_replace_fee` |
| **`INV-POOL-04`** | 预检与实操一致性 | `test_tx_pool_accept(tx, validator)` / `send_transaction(tx, validator)` | 在无并发状态变更且未命中 `submit_entry`（RBF/祖先上限/池满）前提下，两接口通过/失败结果一致，且 `test_tx_pool_accept` 返回的 `fee`/`cycles` 与 `send_transaction` 入池后 `get_raw_tx_pool(true)` 完全相等 |
| **`INV-POOL-05`** | `recent_reject` 落库与非落库边界 | `send_transaction` 报错 -> `get_transaction(tx_hash)` | 严格匹配 3.1 节真值矩阵：阶段 0/1/2 错误及 `Duplicated` 后 `get_transaction` 保持 `"unknown"`（或原池态）；阶段 3 非 `Duplicated` 错误后 `get_transaction` 立即变为 `"rejected"` 且 `reason` 反序列化为合法 `PoolTransactionReject` JSON |
| **`INV-SUB-01`** | 实时订阅事件一致性 | `subscribe("new_transaction" \| "proposed_transaction" \| "rejected_transaction")` | `send_transaction` 成功入 `Pending`/`Gap` 推送 `new_transaction`；入 `Proposed` 推送 `proposed_transaction`；RBF 替换旧交易或祖先驱逐 `cell_ref_parents` 时推送对应 `rejected_transaction` |

---

### 3.3 出参、错误码与副作用原子测试点表

> 共 **18 个** 原子测试点（`STX-OUT-01` ~ `STX-OUT-18`）。

| 测试点 ID | 目标输出 / 错误码 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `STX-OUT-01` | 成功返回值 `H256` 与独立哈希 Oracle | 提交含不同 `outputs_data` 与不同 `witnesses` 的合法交易（含入参中 `H256` 使用大写 hex 的交易） | 返回严格匹配 `^0x[0-9a-f]{64}$` 全小写 64 hex 字符串；独立 molecule 编码 `RawTransaction` 计算 blake2b-256（personal `"ckb-default-hash"`）与返回值逐字节相等；仅修改 `witnesses` 重建交易时 `calc_tx_hash()` 不变 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_single_tx_lifecycle_and_verbosity_matrix` → `assert_wire_h256(rpc_hash, 'send_transaction') == expected_hash` |
| `STX-OUT-02` | 同步语义与立即可观测池副作用 | 调用 `send_transaction(tx)` 返回 `tx_hash` 后**不做任何 sleep/轮询**，立即依次查 `get_transaction`、`get_raw_tx_pool(true)`、`tx_pool_info`、`get_pool_tx_detail_info` | 立即满足 `INV-POOL-01` & `INV-POOL-02`：`get_transaction` 为 `"pending"`、`tx_pool_info.pending` 精确 `+1`、`total_tx_size` 精确 `+serialized_size_in_block`、`total_tx_cycles` 精确 `+cycles`、`last_txs_updated_at >= ts_before`、`get_pool_tx_detail_info.entry_status == "pending"` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_single_tx_lifecycle_and_verbosity_matrix` → `_assert_sync_admit_deltas` |
| `STX-OUT-03` | 预提案交易直接入 `Gap` / `Proposed` | 提前计算 `tx.proposal_short_id()` 并经 `submit_block` 写入新块 `proposals`：(a) 在 `Gap` 阶段（`1..closest-1` 块内）调用 `send_transaction(tx)`；(b) 推进至 `Proposed` 窗口内再调用 `send_transaction(tx)` | (a) 返回 `tx_hash`，立即 `get_pool_tx_detail_info.entry_status == "gap"`、`get_transaction.status == "pending"`、`min_replace_fee != null`；<br>(b) 返回 `tx_hash`，立即 `get_pool_tx_detail_info.entry_status == "proposed"`、`get_transaction.status == "proposed"`、`tx_pool_info.proposed` 精确 `+1` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preproposed_gap_proposed_expiry_and_multi_tx_block` → `_verify_preproposed_entries` |
| `STX-OUT-04` | `-1102` (`PoolRejectedTransactionByOutputsValidator`) | 传 `"well_known_scripts_only"` 提交非知名输出交易，检查完整 JSON-RPC 响应与 `get_transaction` | `error.code == -1102`，`message` 含 `PoolRejectedTransactionByOutputsValidator` 与 `params[1]: well_known_scripts_only`，`data` 含 `output index` 与 `NotWellKnown*Script`；`get_transaction` 返 `"unknown"`（不落 `recent_reject`），`tx_pool_info` 计数不变 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_out_04_outputs_validator_error_contract_and_no_side_effect` → `assert_jsonrpc_error(-1102)` + `_assert_not_in_recent_reject` |
| `STX-OUT-05` | `-1104` (`PoolRejectedTransactionByMinFeeRate`) 逐 Shannon 边界 | 计算 `min_fee = floor(min_fee_rate * tx_size_in_block / 1000)`：先提交 `fee == min_fee - 1`，再提交 `fee == min_fee` | `min_fee - 1` 报 `error.code == -1104`（`message` 含 `min_fee_rate`/`min_fee`/`actual_fee`）且 `get_transaction` 变为 **`"rejected"`**（`reason.type == "LowFeeRate"`）；`fee == min_fee` 成功入池 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_input_validation_resolve_verify_and_reject_recording` → `assert_jsonrpc_error(-1104)` |
| `STX-OUT-06` | `-1105` (`PoolRejectedTransactionByMaxAncestorsCountLimit`) | 构造无 `cell_ref_parents` 可驱逐的线性父子链至 `max_ancestors_count`（`1000`）与 `1001` | 第 `1000` 笔成功入池（`ancestors_count == 1000`）；第 `1001` 笔报 `error.code == -1105`，`get_transaction` 变为 **`"rejected"`**（`reason.type == "ExceededMaximumAncestorsCount"`） | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_max_ancestors_count_clamp_raise_and_cell_ref_eviction` → `assert_jsonrpc_error(-1105)` |
| `STX-OUT-07` | `-1106` (`PoolIsFull`) 自身驱逐 vs 挤出旧交易 | 配置小 `max_tx_pool_size` 填满高费率交易后：(a) 提交更低费率交易 T_low；(b) 提交更高费率交易 T_high | (a) T_low 插入后立即被 `limit_size` 驱逐自身，报 **`error.code == -1106`** 且 `get_transaction(T_low)` 为 **`"rejected"`**（`reason.type == "Full"`）；<br>(b) T_high 成功返回 `tx_hash` 入池，原最低费率旧交易变为 `"rejected"`（`reason.type == "Full"`） | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupCFullPoolShrinkAndExpiry::test_full_pool_eviction_priority_and_preflight_divergence` → `assert_jsonrpc_error(-1106)` |
| `STX-OUT-08` | `-1107` (`PoolRejectedDuplicatedTransaction`) 两路径对照 | (a) 对已在 `pool_map`（`pending`/`gap`/`proposed`）的交易再次调用 `send_transaction`（首发由 B 接收，隔离后接入未见首发的 C 比较父交易与孤儿重发）；<br>(b) 对停留在 `orphan` 或 `verify_queue` 的交易调用 `send_transaction` | 两者均报 **`error.code == -1107`** 且**不写 `recent_reject`**（(a) 保持原池状态，移除后查为 `"unknown"`；(b) 保持 `"unknown"`）；(a) 经 `after_process:542-549` 触发向 peer 重广播，(b) 在阶段 2 提前返回不触发重广播 | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_duplicate_relay_pending_vs_orphan` → `assert_jsonrpc_error(-1107)` + `client_c.get_transaction(parent.tx_hash)['tx_status']['status'] == 'pending'` + `client_c.get_transaction(child.tx_hash)['tx_status']['status'] == 'unknown'` + `client_c.tx_pool_info()['orphan'] == '0x0'`<br>- [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupAVerifyCyclesAndQueue::test_verify_queue_size_observation_and_clear` → `assert_jsonrpc_error(-1107)`<br>- [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_single_tx_lifecycle_and_verbosity_matrix` → `assert_jsonrpc_error(-1107)`<br>- [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preflight_verify_cache_toctou_and_async_send` → `assert_jsonrpc_error(-1107)` + `_assert_recent_reject`<br>- [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_orphan_pool_isolation_clear_remove_and_wakeup` → `assert_jsonrpc_error(-1107)` |
| `STX-OUT-09` | `-1108` (`PoolRejectedMalformedTransaction`) 两路径落库分叉 | (a) 提交 cellbase-like（null outpoint + 1 witness）；<br>(b) 提交 `sum(outputs) > sum(inputs)` 交易 | 两者均报 **`error.code == -1108`**；**核心差异**：(a) 在阶段 1 提前返回，**`get_transaction` 为 `"unknown"`**；(b) 在阶段 3 `check_tx_fee` 返回，**`get_transaction` 为 `"rejected"`（`reason.type == "Malformed"`）** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_input_validation_resolve_verify_and_reject_recording` → `assert_jsonrpc_error(-1108)` + `_assert_recent_reject` |
| `STX-OUT-10` | `-1110` (`PoolRejectedTransactionBySizeLimit`) | 提交 `serialized_size_in_block == 512_001`（`<= 597_000`）交易 | 报 **`error.code == -1110`**（`message` 含 `512001` 与 `512000`），阶段 1 提前返回，**不写 `recent_reject`**（`get_transaction` 为 `"unknown"`） | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_512001b_and_597001b_size_rejection_boundaries` → `assert_jsonrpc_error(-1110)` + `'512000' in err['message']` + `TxPoolAsserter(client).assert_inv_pool_05_reject_boundary` |
| `STX-OUT-11` | `-1111` (`PoolRejectedRBF`) 全 6 条 RBF 失败规则 | 在 RBF 开启节点依次单错触发 `pool.rs:595-675` 全部 6 条失败规则：(1) `fee == min_replace_fee - 1`；(2) 含新未确认 input；(3) 冲突及后代总数 `== 101 > 100`；(4) 新 tx 祖先与被替换后代有交集；(5) 新 tx input 引用被替换后代输出；(6) 新 tx `cell_dep` 引用冲突交易或后代输出 | 6 条全部报 **`error.code == -1111`**（`message` 精确匹配对应 `RBF rejected: ...` 文本），**均写入 `recent_reject`（`reason.type == "RBFRejected"`）**，且经 `after_process:483-491` **写入 `conflicts_cache`**（`get_raw_tx_pool(true).conflicted` 包含该失败 tx_hash） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_rbf_lifecycle_rules_proposed_and_conflicts_cache` → `_verify_rbf_six_rules` |
| `STX-OUT-12` | 祖先超限驱逐 `cell_ref_parents` 触发 `Invalidated`（`-1112` 对应拒因） | 构造消费某 Cell X 的交易 T_consume，该 Cell X 正被池内 `cell_dep` 引用链依赖且总祖先数超 `max_ancestors_count`（`pool_map.rs:624-666`），提交 T_consume | T_consume **本身成功返回 `tx_hash` 入池**；被驱逐的 `cell_ref_parents` 及其后代在 `get_transaction` 变为 **`"rejected"`**（`reason.type == "Invalidated"`，`description` 含 `"invalidated by tx"`） | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_max_ancestors_count_clamp_raise_and_cell_ref_eviction` → `reason['type'] == 'Invalidated'` |
| `STX-OUT-13` | `-301` (`TransactionFailedToResolve`) 全子变体与落库 | 分别触发 `Unknown`（未知 input/dep）、`Dead`（链上已花/同 tx 重复 input/RBF 关闭池内冲突）、`InvalidDepGroup`、`InvalidHeader`、`OverMaxDepExpansionLimit` | 全部报 **`error.code == -301`**，`message` 含对应 `OutPointError` 变体，**全部写入 `recent_reject`（`reason.type == "Resolve"`）**；其中 RBF 关闭池内冲突 `Dead` 同时写入 `conflicts_cache` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_input_validation_resolve_verify_and_reject_recording` → `_verify_dep_group_and_headers` + `_verify_inputs_and_onchain_double_spend` + `_assert_recent_reject` |
| `STX-OUT-14` | `-302` (`TransactionFailedToVerify`) 两路径落库分叉 | 对照提交：(a) 阶段 1 非上下文失败（如 `version="0x1"`、`597_001B`、`outputs_data` 长度错配、重复 dep、`lock.hash_type="data3"`）；(b) 阶段 3 上下文失败（如 `InsufficientCellCapacity`、错误签名 `ValidationFailure`、`Immature`、`DaoLockSizeMismatch`） | 两者均报 **`error.code == -302`**；**核心差异**：(a) 全系**不写 `recent_reject`**（`get_transaction` 为 `"unknown"`）；(b) 全系**写入 `recent_reject`**（`get_transaction` 为 `"rejected"`, `reason.type == "Verification"`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_input_validation_resolve_verify_and_reject_recording` → `assert_jsonrpc_error(-302)` |
| `STX-OUT-15` | 错误响应结构完整性与防栈回溯泄露 | 触发各类脚本/解析/since/RBF 失败（尤其 `ValidationFailure` 与 `0x40ffffffffffffff`） | `error` 含整型 `code`、非空字符串 `message` 与字符串 `data`；`message` 与 `data` **均严格不含 `"Stack backtrace:"`**（`rpc/src/error.rs:123-128,166-173`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_out_15_error_structure_and_no_stack_backtrace` → `'Stack backtrace:' not in err['message']` |
| `STX-OUT-16` | 已上链 `committed` 交易重发 | 将合法交易 T 打包确认上链后，再次调用 `send_transaction(T)` | 不报 `-1107 Duplicated`（`pool_map` 已无 T），而是因输入 UTXO 已消费报 **`error.code == -301`**（`Resolve failed Dead(...)`）；同时 `get_transaction(T)` 因主链 `Snapshot` 优先级高于 `recent_reject`，**仍返回 `"committed"`** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_input_validation_resolve_verify_and_reject_recording` → `assert_jsonrpc_error(-301)` |
| `STX-OUT-17` | 预检 `test_tx_pool_accept` 与实操 `send_transaction` 一致性及差异 | (a) 对合法交易及 `-1102`/`-1104`/`-1107`/`-1108`/`-1110`/`-301`/`-302` 路径先调 `test_tx_pool_accept` 再调 `send_transaction`；<br>(b) 在 RBF 冲突费率不足（`-1111`）或满池场景下对照两者 | (a) 正常时 `fee`/`cycles` 精确相等且 `test_tx_pool_accept` 零池副作用；失败时错误码一致且 `test_tx_pool_accept` **不写 `recent_reject`**；<br>(b) **源码级差异核验**：`_test_accept_tx`（`process.rs:784-805`）仅执行 `pre_check + verify_rtx`、**跳过 `submit_entry`**，故对 RBF 冲突不足费率/池满/祖先超限会返回 `Ok(EntryCompleted)`，随后 `send_transaction` 才报 `-1111`/`-1106`/`-1105`！（详见第 7 节） | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupCFullPoolShrinkAndExpiry::test_full_pool_eviction_priority_and_preflight_divergence` → `int(acc_res['fee'], 16) == tx_low.fee` + `assert_jsonrpc_error(-1106)`<br>- [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_maturity_dao_precheck_and_rbf_off_boundaries` → `assert_jsonrpc_result` + `assert_jsonrpc_error(-1111)`<br>- [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preflight_verify_cache_toctou_and_async_send` → `assert_preflight_matches_pool` + `preflight['data'] == sent['data']` + `assert_jsonrpc_error(exp_code)`<br>- [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_out_04_outputs_validator_error_contract_and_no_side_effect` → `assert_jsonrpc_error(-1102)` + `preflight['data'] == err['data']` + `_assert_not_in_recent_reject`<br>- [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_512001b_and_597001b_size_rejection_boundaries` → `_assert_size_limit_1110_unrecorded` + `assert_jsonrpc_error(-1110)`<br>- [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_max_ancestors_count_clamp_raise_and_cell_ref_eviction` → `int(preflight['fee'], 16) == 1000` + `assert_jsonrpc_error(-1105)` |
| `STX-OUT-18` | `VerifyCacheKey` 抗缓存污染（同 `tx_hash` 改 `witness`） | 提交合法交易 T 入池 -> `remove_transaction(T)` -> 篡改 `T.witnesses[0] = "0x00"`（`tx_hash` 不变、`witness_hash` 改变）-> 重新 `send_transaction(T')` | `VerifyCacheKey::from(&tx)` 基于 `witness_hash` 索引（`process.rs:84,716`），不会命中旧缓存，准确重跑 VM 并报 **`-302 ValidationFailure`** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preflight_verify_cache_toctou_and_async_send` → `assert_jsonrpc_error(-302)` |

---

## 4. 参数联动、尺度极值、状态流转与 `ckb.toml` 配置联动矩阵

### 4.0 参数联动邻接矩阵（`Ø / S / M / P`）与双边界碰撞表

#### 4.0.1 源码级 6 因子邻接矩阵

考察影响 `send_transaction` 行为的全部 6 个核心因子：`tx` 结构字段（`outputs/lock/type/inputs/outputs_data/witnesses`）、`outputs_validator`、`链/池状态（UTXO/Pool/Proposal）`、`RBF & 费率配置（min_fee_rate / min_rbf_rate）`、`extra_well_known_*_scripts`、`传输体限制（HTTP/TCP 2 MiB）`。

| 因子 | `tx` 结构字段 | `outputs_validator` | `链/池状态` | `RBF & 费率配置` | `extra_well_known_*` | `传输体限制 (2 MiB)` |
| --- | --- | --- | --- | --- | --- | --- |
| **`tx` 结构字段** | — | **`P` / `S`**（位置 0 先于位置 1 反序列化；`outputs[].lock/type` 与 `outputs_validator` 共同决定 `-1102`） | **`S`**（`inputs`/`cell_deps`/`header_deps`/`since` 与链上 UTXO、池内父交易、冲突交易强耦合） | **`S`**（`tx.size`、`sum(inputs)-sum(outputs)` 与 `min_fee_rate`/`min_rbf_rate` 共同决定 `-1104`/`-1111`） | **`S`**（仅当 `outputs_validator == "well_known_scripts_only"` 时与 `outputs[].lock/type` 匹配） | **`P` / `S`**（交易载荷经 hex 2× 膨胀，超 2 MiB 在进入 JSON 解析前即被 Axum/TCP 拦截） |
| **`outputs_validator`** | **`P` / `S`** | — | **`M` / `P`**（阶段 0 早于所有池/链校验；`-1102` 短路跳过 `non_contextual_verify`/`pre_check`/池写入） | **`M`**（`-1102` 提前短路，遮蔽 `-1104`/`-1111`） | **`M` / `S`**（省略/`null`/`"passthrough"` 完全短路忽略 `extra_well_known_*`；`"well_known_scripts_only"` 启用匹配） | **`Ø`**（自身仅 ≤25B 字符串，剪枝） |
| **`链/池状态`** | **`S`** | **`M` / `P`** | — | **`S`**（存在池内输入冲突时，`enable_rbf()` 决定走 `-1111`/替换 还是 `-301 Dead`） | **`Ø`**（白名单校验无状态，剪枝） | **`Ø`**（独立，剪枝） |
| **`RBF & 费率配置`** | **`S`** | **`M`** | **`S`** | — | **`Ø`**（完全独立，剪枝） | **`Ø`**（完全独立，剪枝） |
| **`extra_well_known_*`** | **`S`** | **`M` / `S`** | **`Ø`** | **`Ø`** | — | **`Ø`**（独立，剪枝） |
| **`传输体限制 (2 MiB)`** | **`P` / `S`** | **`Ø`** | **`Ø`** | **`Ø`** | **`Ø`** | — |

#### 4.0.2 非独立对组合策略与双边界碰撞（Boundary × Boundary）表

- **剪枝结论**：`extra_well_known_*` 与 `链/池状态` / `RBF & 费率配置` / `传输体限制` 为 `Ø`，`outputs_validator × 传输体限制` 为 `Ø`，安全剪枝不做乘积；聚焦全部 `S / M / P` 强耦合对补充双边界碰撞：

| 碰撞编号 | 关系类型 | 双边界碰撞组合 | 源码依据与预期真值 | 落地关联测试点 |
| --- | --- | --- | --- | --- |
| `COL-01` | `P` + `M` | `outputs_validator = "well_known_scripts_only"` × 自定义 lock × `version = "0x1"`（兼 `inputs = []`） | 阶段 0 `check_output_validator`（`pool.rs:620`）早于阶段 1 `non_contextual_verify`，必报 **`-1102`** 且**不写 `recent_reject`**，遮蔽 `-302` | `STX-IN-30`、`STX-OUT-04` |
| `COL-02` | `S` + `M` | `outputs_validator = "well_known_scripts_only"` × `extra_well_known_lock_scripts` 配置 `"args": "0x"`（空前缀）× 交易 output 带 1B/20B 非空 `args` | 核验 `pool.rs:912-919` + `generated/blockchain.rs:2681-2683`：因误用 `packed::Bytes::as_slice()`（含 4B LE 长度头 `[0,0,0,0]`），前缀匹配**失效**并报 **`-1102`**；仅当 `output.lock.args == "0x"`（等长相等）时通过！ | `STX-CFG-03`（见第 7 节） |
| `COL-03` | `S` | `inputs` 为 null outpoint（`0x00..00`, `0xffffffff`）× `outputs: []` × `witnesses.len() == 1` vs `witnesses.len() == 0` | `witnesses.len() == 1` 时 `is_cellbase() == true` 跳过 `Empty(Outputs)` 报 **`-1108`**（不落库）；`witnesses.len() == 0` 时 `is_cellbase() == false` 先命中 `Empty(Outputs)` 报 **`-302`**（不落库）；若 `outputs` 非空且 `witnesses.len() == 0` 则报 **`-301 Unknown`**（落库！） | `STX-IN-15` |
| `COL-04` | `S` | `tx.size` 双边界碰撞：`512_000 B`（临界通过）× `fee == floor(min_fee_rate * 512_000 / 1000)` vs `512_001 B`（`-1110`）vs `597_001 B`（`-302 ExceededMaximumBlockBytes`）vs `~1.05 MB raw`（HTTP `413`） | 四个相邻尺度分叉命中四层不同网关（`tx_pool` 通过 -> `util.rs:71` `-1110` -> `SizeVerifier:364` `-302` -> Axum 2 MiB `413`），且前三种拒收均不写 `recent_reject` | `STX-SC-01`、`STX-SC-02`、`STX-SC-04` |
| `COL-05` | `S` | `min_rbf_rate == min_fee_rate`（RBF 开关临界相等）× 池内双花冲突（即便 `new_fee >> old_fee`） | `enable_rbf() == false`（`pool.rs:81-83`），`submit_entry:116-120` 直接返回 **`-301 Resolve(Dead)`**（而非 `-1111`）并写 `recent_reject` + `conflicts_cache` | `STX-CFG-07` |
| `COL-06` | `S` | 新替换交易 `new_tx.size > old_tx.size` × 刚好付 `get_transaction(old_tx).min_replace_fee`（按 `old.size` 算） | **隐蔽计算差异**：`check_rbf`（`pool.rs:664`）按**新交易 `entry.size`** 计算 `extra_rbf_fee = min_rbf_rate.fee(new_tx.size)`，而 `get_transaction(old_tx).min_replace_fee` 按**旧交易 `old.size`** 计算（`pool.rs:98`）；当新交易更大时，按旧交易的 `min_replace_fee` 提交会报 **`-1111 PoolRejectedRBF`**！ | `STX-ST-01`（见第 7 节） |
| `COL-07` | `S` + `P` | `outputs_data` 填满至 `sum(outputs.capacity) > sum(inputs.capacity)` × 同时某 output `capacity < occupied_capacity` | `pre_check::check_tx_fee`（`util.rs:37-44`）早于 `CapacityVerifier`（`transaction_verifier.rs:544-560`），优先报 **`-1108 PoolRejectedMalformedTransaction`** 而非 `-302 InsufficientCellCapacity` / `OutputsSumOverflow` | `STX-IN-21`、`STX-OUT-09` |

---

### 4.1 Tx Size、Cycles 与传输体尺度极值专项（`STX-SC-*`）

> 共 **7 个** 原子测试点（`STX-SC-01` ~ `STX-SC-07`）。核心源码常数：`TRANSACTION_SIZE_LIMIT = 512_000`（`util/types/src/core/tx_pool.rs:309`）、`MAX_BLOCK_BYTES = 597_000`（`spec/src/consensus.rs:72-83`）、`MAX_DEP_EXPANSION_LIMIT = 2_048`（`util/types/src/core/cell.rs:33`）、`DEFAULT_MAX_TX_VERIFY_CYCLES = 70_000_000`（`resource/ckb.toml:210`）、`MAX_BLOCK_CYCLES = 3_500_000_000`、Axum/TCP 硬编码传输体上限 `2 * 1024 * 1024 = 2_097_152 B`（`rpc/src/server.rs:119-129,165`）。

| 测试点 ID | 尺度维度 | Producer（样本生产入口） | 撑大来源与精确构造 | 预期行为与源码核验依据 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `STX-SC-01` | **池上限临界大交易**<br>`tx_size == 512_000 B` | `send_transaction` | 精确填充 `outputs_data` 使 `tx.data().serialized_size_in_block() == 512_000`，附精确最低手续费 `fee = floor(min_fee_rate * 512_000 / 1000)`（默认 `512_000` shannons） | `send_transaction` 通过 `SizeVerifier`（`512_000 <= 597_000`）与 `util.rs:71`（`512_000 <= 512_000`）**成功入池**；`get_raw_tx_pool(true)[tx_hash].size == "0x7d000"`（512,000），`tx_pool_info.total_tx_size` 精确增加 `512_000`；可正常提案并打包上链 | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_512kb_boundary_and_five_bloat_sources` → `serialized_size_in_block(tx_dict) == TX_SIZE_LIMIT` + `assert_jsonrpc_result(client.call_full('send_transaction', [tx_dict, 'passthrough'])) == tx_hash` + `snap.pool_info['total_tx_size'] == snap.pool_info['tx_size_limit'] == '0x7d000'` |
| `STX-SC-02` | **双尺度拒收分叉**<br>`512_001 B` vs `597_001 B` | `send_transaction` | (a) 在 `STX-SC-01` 基础上 `+1 B` 至 `512_001 B`（及上边界 `597_000 B`）；<br>(b) 填充至 `597_001 B`（共识块上限 `+1 B`，JSON 约 1.2 MB < 2 MiB 可正常过 HTTP 层） | (a) `512_001..=597_000 B` 通过 `SizeVerifier` 后在 `tx-pool/src/util.rs:71-76` 报 **`-1110 PoolRejectedTransactionBySizeLimit`**；<br>(b) `597_001 B` 先在 `NonContextualTransactionVerifier::size`（`transaction_verifier.rs:362-373`）报 **`-302 TransactionFailedToVerify`（`ExceededMaximumBlockBytes`）**；<br>(a)(b) 均在阶段 1 提前返回，**均不写 `recent_reject`**（`get_transaction` 为 `"unknown"`） | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_512001b_and_597001b_size_rejection_boundaries` → `_assert_size_limit_1110_unrecorded` + `assert_jsonrpc_error(-1110)` + `assert_jsonrpc_error(-302)`<br>- [x] `test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py::test_real_node_sized_tx_outputs_data_and_witnesses_secp256k1` → `assert_jsonrpc_error(-1110)` |
| `STX-SC-03` | **5 种撑大来源全覆盖**（贴近 `512_000 B` 与 dep 展开上限） | `send_transaction` | 分别用 5 种来源构造大交易：<br>① 大 `outputs_data`（单大 Cell，~512KB）；<br>② 多 `inputs`（数百个成熟 UTXO 聚合，验证批量 UTXO 解析与签名）；<br>③ 多 `outputs`（数千个 61B 最小 Cell 输出，同时测大量输出容量校验）；<br>④ 大 `witnesses`（~511KB 无效尾部或大 `WitnessArgs`，验证 `witnesses` 计入 `serialized_size_in_block` 且超 `512_000` 同样报 `-1110`，但不改变 `tx_hash`）；<br>⑤ 多 `cell_deps`（精确 `2_048` 个 dep 展开通过 vs `2_049` 个报 `-301 OverMaxDepExpansionLimit`，`cell.rs:33,762-778`） | 5 种来源 `<= 512_000 B` 且 `dep_expansion <= 2048` 均成功入池且 `get_raw_tx_pool(true).size` 与独立计算 `serialized_size_in_block` 一致；超 `512_000` 报 `-1110`，dep 展开 `2049` 报 `-301 OverMaxDepExpansionLimit`（写 `recent_reject`） | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_512kb_boundary_and_five_bloat_sources` → `_verify_multi_input_and_dep_expansion` |
| `STX-SC-04` | **RPC 传输体 2 MiB 上限**<br>HTTP Axum vs TCP `LinesCodec` | `send_transaction` | 利用 hex 2× 膨胀构造：<br>(a) ~950KB raw 交易（单笔 JSON body ~1.92 MiB < 2 MiB）；<br>(b) ~1.05MB raw 交易（单笔 JSON body ~2.12 MiB > 2 MiB）；<br>(c) Batch 包含 2 笔 `512_000 B` 合法交易（总 JSON body ~2.06 MiB > 2 MiB） | (a) 正常通过 HTTP/TCP 层，由服务端业务拦截报 `-302 ExceededMaximumBlockBytes`；<br>(b)/(c) **HTTP 返回 `413 Payload Too Large`**（Axum 默认 2 MiB `DefaultBodyLimit`，`rpc.max_request_body_size = 10 MiB` 无效！）；TCP 端命中 `LinesCodec::new_with_max_length(2 * 1024 * 1024)`（`server.rs:165`）触发行长超限断连 | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_rpc_2mib_body_limit_across_http_ws_and_tcp` → `assert_jsonrpc_error(-302)` + `_assert_oversized_http_and_tcp_rejected` |
| `STX-SC-05` | **Cycles 上限分叉**<br>`max_tx_verify_cycles (70M)` vs `max_block_cycles (3.5B)` | `send_transaction` / `send_test_transaction` / `readd_detached_tx` | (a) 调低 `tx_pool.max_tx_verify_cycles = 5_000`（远低于普通 secp256k1 交易的 ~500k cycles），向单节点分别调用 `send_transaction` 与 `send_test_transaction`，随后打包上链并触发 Reorg 回滚；<br>(b) 构造超过 `consensus.max_block_cycles()`（`3.5B`，如 `spawn_loop_times`）的交易调用 `send_transaction` | (a) **关键源码真值**：`send_transaction`（`process.rs:725`）与本地 `send_test_transaction`（`verify_mgr.rs:151` `remote = None`）的 `max_cycles` 均取 **`consensus.max_block_cycles()`**，因此两者均**成功接受** `cycles > max_tx_verify_cycles` 的交易！但上链后若发生 Reorg，`readd_detached_tx`（`process.rs:891`）使用 `max_tx_verify_cycles` 验证失败并静默丢弃；<br>(b) 超 `3.5B` 时 `send_transaction` 同步报 **`-302 ExceededMaximumCycles`** 且**写入 `recent_reject`** | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_cycles_limit_fork_reorg_and_v211_cpu_budget_sentinel` → `_verify_low_max_tx_verify_cycles_reorg` + `_verify_over_max_block_cycles_send` |
| `STX-SC-06` | **满池容量背压**<br>`max_tx_pool_size` | `send_transaction` | 设小 `max_tx_pool_size`（如仅容 ~4–6 笔交易），混合提交单笔与父子链交易持续打满交易池，覆盖 `Pending`/`Gap`/`Proposed` 三态共存 | 任意时刻 `tx_pool_info.total_tx_size <= max_tx_pool_size` 严格成立；`limit_size`（`pool.rs:289-326`）按 `Pending -> Gap -> Proposed` 及最低 `EvictKey` 顺序驱逐旧交易（写 `recent_reject(Full)`）；新交易费率最低被立即驱逐时同步返回 `-1106 PoolIsFull` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupCFullPoolShrinkAndExpiry::test_full_pool_eviction_priority_and_preflight_divergence` → `info['max_tx_pool_size'] == hex(_SMALL_POOL_LIMIT)` + `self._verify_gap_and_proposed_eviction` |
| `STX-SC-07` | **`v0.211.0` CPU 预算差异哨兵**<br>`send_transaction` vs `test_tx_pool_accept` | `send_transaction` / `test_tx_pool_accept` | 核验 `nervosnetwork/ckb-private@v0.211.0` 差异：构造高耗时但不超 `max_block_cycles` 的 VM 脚本交易，对照 `test_tx_pool_accept` 与 `send_transaction` | 在 `v0.211.0` 上 `test_tx_pool_accept` 挂载 `calibration::time_limit(None)`（`process.rs:822`）耗尽本地 CPU 预算返 **`-1113 PoolRejectedTransactionByVerifyTimeLimit`**（不写 `recent_reject`），而 `send_transaction` 传 `cpu_time_limit = None`（`process.rs:438`）保持纯 cycles 规则不受 `-1113` 限制（具体压测与 Rust 级精准 CPU 预算断言跨仓挂钩 `ckb-acceptance-tests` `node_verify_time_budget.rs`） | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_cycles_limit_fork_reorg_and_v211_cpu_budget_sentinel` → `_verify_v211_cpu_budget_sentinel` |

---

### 4.2 状态流转、RBF、依赖链、并发竞态与多传输层测试点（`STX-ST-*`）

> 共 **13 个** 原子测试点（`STX-ST-01` ~ `STX-ST-13`）。

| 测试点 ID | 场景类别 | 前置与触发动作 | 预期结果（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `STX-ST-01` | RBF 精确费率边界（含同尺寸与异尺寸） | 池内存在 `pending` 交易 A（`fee_A`, `size_A`）：<br>(a) 构造与 A 等大的冲突交易 B，先付 `min_replace_fee(A) - 1`，再付精确 `min_replace_fee(A)`；<br>(b) 构造比 A 更大的冲突交易 C（`size_C > size_A`，多加 `outputs_data`），先付 `get_transaction(A).min_replace_fee`（按 `size_A` 算），再付 `fee_A + floor(min_rbf_rate * size_C / 1000)` | (a) `-1` 报 `-1111` 且 A 仍在池；精确相等替换成功，A 变 `rejected(RBFRejected)` 并入 `conflicts_cache`；<br>(b) **异尺寸真值**（`pool.rs:664`）：`check_rbf` 按新交易 `entry.size` 计算，故按旧交易 `min_replace_fee` 提交报 `-1111`，按 `size_C` 重算精确值成功 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_rbf_lifecycle_rules_proposed_and_conflicts_cache` → `_verify_rbf_same_and_larger_size` |
| `STX-ST-02` | RBF 替换含后代包与多冲突替换 | (a) 池内建立父 A + input 子 B + `cell_dep` 子 C，计算 `req = A.fee + B.fee + C.fee + floor(min_rbf_rate * new.size / 1000)`，提交 `req - 1` 失败、提交 `req` 成功；<br>(b) 池内有两笔独立交易 T1（耗 X）、T2（耗 Y），提交新交易 T3 同时消费 X、Y 且 `fee >= T1.fee + T2.fee + floor(min_rbf_rate * T3.size / 1000)` | (a) 替换成功后 A、B、C **全部**移出池并变为 `rejected(RBFRejected)`；<br>(b) T1 与 T2 同时被替换变 `rejected(RBFRejected)`，T3 入池且无新未确认输入违规（`pool.rs:595-608`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_rbf_lifecycle_rules_proposed_and_conflicts_cache` → `_verify_rbf_descendants_and_multi_conflict`<br>- [x] `test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py::test_real_node_parent_child_live_cells_and_multi_output_rbf` → `assert_tx_views_reconciled` + `pool_asserter.assert_inv_pool_05_reject_boundary` |
| `STX-ST-03` | RBF 替换 `Gap` 与 **`Proposed`** 交易（源码实证纠偏） | 分别将池内交易推进至 `Gap` 态（`get_pool_tx_detail_info == "gap"`）与 `Proposed` 态（`get_transaction == "proposed"`, `min_replace_fee == null`），使用满足 `old.fee + floor(min_rbf_rate * new.size / 1000)` 的冲突新交易调用 `send_transaction` | **【源码纠偏】**核验 `tx-pool/src/pool.rs:573-678`：`check_rbf` **不限制被替换交易的 `Status`**！无论原交易处于 `Pending`、`Gap` 还是 **`Proposed`**，只要满足 6 条 RBF 规则均**替换成功**；旧 `Proposed` 交易被移出变为 `rejected(RBFRejected)`，新交易进入 `pending`，且随后 `get_block_template` 不再打包已被移除的旧交易（注：`get_transaction` 在 `Proposed` 态将 `min_replace_fee` 置 `null` 属于两接口语义不对称，见第 7 节） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_rbf_lifecycle_rules_proposed_and_conflicts_cache` → `_verify_rbf_gap_and_proposed` |
| `STX-ST-04` | RBF 触发 `conflicts_cache` 自动恢复（`may_recovered_txs`） | T1 消费 `(X, Y)` 入池；T2 消费 `(Y)` 因冲突失败（`RBFRejected`）进入 `conflicts_cache`（`after_process:483-491`）；随后提交高费率 T3 仅消费 `(X)` 经 RBF 替换 T1，释放了 `Y` | `process_rbf`（`process.rs:214-224`）识别 `Y` 重新可用并将 T2 推回 `verify_queue`（`process.rs:160-170`）-> 短暂等待后 T2 **自动重新验证并进入 `pending`**，`tx_pool_info.pending == 2`（T3 与 T2 共存） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_rbf_lifecycle_rules_proposed_and_conflicts_cache` → `_verify_conflicts_cache_recovery` |
| `STX-ST-05` | 父子交易链（in-pool chaining）与 CPFP 统计联动 | 连续调用 `send_transaction` 提交父 A -> 子 B（消费 A 输出）-> 孙 C（以 B 输出为 `cell_dep`） | 无需等父上链，A/B/C 全部即时入池；`get_raw_tx_pool(true)` 中 C 的 `ancestors_count == 3`、`ancestors_size == A+B+C`、`ancestors_cycles == A+B+C`；`get_pool_tx_detail_info(A).descendants_count == 2`（不含自身），`score_sortkey` 精确反映 CPFP 祖先/自身聚合权重 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_ancestor_dag_sort_rank_and_weight_formulas` → `_verify_dag_ancestors` |
| `STX-ST-06` | 本地 `send_transaction` 唤醒 `orphan` 孤儿池 | 双节点环境使子交易 B 滞留节点 2 的 `orphan` 池（`tx_pool_info.orphan == 1`, `pending == 0`），向节点 2 直接调用 `send_transaction(父交易 A)` | `after_process:540` 触发 `process_orphan_tx(&A)`（`process.rs:595-676`）自动验证并移出孤儿 B -> 节点 2 `orphan` 归 `0`，`pending` 变为 `2`（A 与 B 均可用） | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_orphan_pool_isolation_clear_remove_and_wakeup` → `_assert_orphan_wakeup_and_reconcile` |
| `STX-ST-07` | 被拒交易复活重发（`rejected -> pending -> committed`） | 先让合法交易 T 因缺失父交易（`-301 Unknown`）或满池（`-1106 Full`）被拒并确认 `get_transaction(T) == "rejected"`；随后补发父交易或腾出池空间，再次调用 `send_transaction(T)` 并打包上链 | 重发成功返回相同 `tx_hash`；`get_transaction(T)` 状态从 `"rejected"` 正常恢复为 `"pending"`（`reason == null`）直至 `"committed"` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_remove_clear_dirty_template_revival_and_8_point_reconcile` → `assert_jsonrpc_error(-301)` + `client.send_transaction(tx_child, 'passthrough') == h_child` + `assert_tx_views_reconciled` |
| `STX-ST-08` | 同步 `send_transaction` vs 异步 `send_test_transaction` / `notify_transaction` | 对比同一笔包含延迟/待检或错误签名的交易经 `send_transaction`（同步）与 `send_test_transaction`（异步 `verify_queue`）提交；并在某交易滞留 `verify_queue` 时对其调 `send_transaction` | `send_transaction` 阻塞完成全量校验直接返回确定 `Ok`/`Err`；`send_test_transaction` 通过阶段 1+2 即刻返回 `tx_hash`（错误异步落 `recent_reject`）；对已在 `verify_queue` 中的交易调 `send_transaction` 在阶段 2 返回 `-1107 Duplicated` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preflight_verify_cache_toctou_and_async_send` → `_verify_async_send_test_transaction` |
| `STX-ST-09` | 多线程并发提交**同一笔交易**竞态 | 16 个并发线程同时向单节点调用 `send_transaction(same_tx)` | 严格有且仅有 **1 个** 线程返回 `Ok(tx_hash)`，其余 **15 个** 返回 `-1107 PoolRejectedDuplicatedTransaction`（无 `-1` 内部错误）；`tx_pool_info.pending == 1`，池计数与 `get_raw_tx_pool(true)` 一致 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l1_concurrent_submit_races_and_destructive_churn` → `len(oks) == 1 and oks[0]['result'] == calc_tx_hash(tx_same)` + `len(errs) == 15 and all((code in (-1107, -1111) for code in errs))` |
| `STX-ST-10` | 多线程并发提交**冲突双花交易**与**独立交易**竞态 | (a) 10 线程并发提交消费同一 UTXO、同费率的不同交易（分别在 RBF 开/关下）；<br>(b) 10 线程并发提交消费同一 UTXO、费率递增（步长足额 RBF）的不同交易；<br>(c) 20 线程并发提交 20 笔互不冲突独立交易 | (a) 严格仅 1 笔留池（其余报 `-1111` 或 `-301`），`pending == 1`；<br>(b) 最终留池严格仅 1 笔且 `pending == 1`、被替换交易为 `rejected(RBFRejected)`；<br>(c) 20 笔全部成功，`pending == 20`，无 `-1`、无统计撕裂（`INV-POOL-01`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l1_concurrent_submit_races_and_destructive_churn` → `_assert_conflict_race` + `all(('result' in resp for resp in res_indep))` |
| `STX-ST-11` | `send_transaction` × 持续出块 / Reorg 并发快照切换 | 后台线程持续高频 `generate_block`（或双节点触发 Reorg），前台多线程持续提交合法及冲突 `send_transaction`，命中 `submit_entry` 中 `pre_resolve_tip != tip_hash` 重验分支（`process.rs:125-140`） | 无 `-1 CKBInternalError`、无节点 panic、无已死 UTXO 泄漏进交易池；停止后所有留池交易均满足 `INV-POOL-01`/`INV-POOL-02` 且可被后续区块正常打包 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l1_concurrent_submit_races_and_destructive_churn` → `_verify_destructive_churn` |
| `STX-ST-12` | JSON-RPC Batch 顺序提交（含父子链与混合异常） | 单次 HTTP Batch 按顺序发 4 条 `send_transaction`：`[parent, child(消费 parent), bad_version_tx, duplicate_parent]` | `server.rs:284-289` 按序串行执行：返回等长 4 元素 JSON 数组——① `parent` `Ok`、② `child` 依托已入池的 `parent` `Ok`、③ `bad_version_tx` 报 `-302`、④ `duplicate_parent` 报 `-1107`，ID 一一对应且互不回滚 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l1_duplicated_no_recent_reject_and_batch_chain` → `items[0]['result'] == calc_tx_hash(tx_par)` + `items[2]['error']['code'] == -302` |
| `STX-ST-13` | 跨传输层一致性（HTTP / WS / TCP）与实时订阅联动 | 启用 `ws_listen_address` 与 `tcp_listen_address`，分别经 HTTP/WS/TCP 发送合法与各非法 `send_transaction`；同时在 WS/TCP 订阅 `new_transaction` 与 `rejected_transaction` | 三种传输通道的 `result` 与 `error`（`code`/`message`/`data`）完全一致；成功入池即时收到 `new_transaction` 推送，RBF 替换即时收到旧交易的 `rejected_transaction` 推送（`INV-SUB-01`） | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_http_ws_tcp_parity_send_transaction_and_subscriptions` → `_assert_rbf_rejection_event` |

---

### 4.3 `ckb.toml` 配置项联动矩阵（`STX-CFG-*`）

> 共 **10 个** 原子测试点（`STX-CFG-01` ~ `STX-CFG-10`），并标明与 **Layer 1 配置层测试** 的合并挂钩点。

| 测试点 ID | `ckb.toml` 配置项 | 默认值（源码依据） | 影响机制（源码行号） | 测试构造与预期行为 | Layer 1 配置层挂钩点 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- | --- |
| `STX-CFG-01` | `rpc.modules` | 含 `"Pool"`（`resource/ckb.toml:185-188`） | 缺 `"Pool"` 时走 `update_disabled_methods`（`service_builder.rs:62-74,289-303`） | 从 `rpc.modules` 移除 `"Pool"`，分别用合法交易与非法参数调用 `send_transaction` -> **均直接报 `-4 RPCModuleIsDisabled`**（早于 serde） | 挂钩 Layer 1 `rpc.modules` 开关矩阵 | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_disable_pool_module_returns_minus_4` → `_assert_disabled_module_calls` + `assert_jsonrpc_error(-4)` + `'rpc.modules' in err['message']` |
| `STX-CFG-02` | `rpc.enable_deprecated_rpc` | `false`（`configs/rpc.rs:55`） | `send_transaction` 无 `"deprecated."` 前缀（`service_builder.rs:272-286`） | 在默认 `false` 与 `true` 下调用均正常可用，不受 `-2` 影响 | 合并进默认节点，零额外启停 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_stx_cfg_02_not_affected_by_deprecated_rpc_disabled` → `got == tx_hash`<br>- [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_deprecated_rpc_enabled_counterpart_parity` → `assert_jsonrpc_result(client.call_full('send_transaction', [tx_dict, 'passthrough'])) == tx_hash` |
| `STX-CFG-03` | `rpc.extra_well_known_lock_scripts` & `rpc.extra_well_known_type_scripts` | `[]`（`configs/rpc.rs:57-61`） | 经 `launcher/src/lib.rs:509-519` 注入 `PoolRpcImpl`，在 `well_known_scripts_only` 下调用 `is_well_known_script`（`pool.rs:912-919`） | 配置自定义 lock/type 脚本（分别设 `args = "0x1234"` 与 `args = "0x"`）：<br>(a) 交易 output 与配置 **`code_hash` + `hash_type` + 等长等字节 `args` 精确一致** -> `well_known_scripts_only` **通过**；<br>(b) **【高危源码 Bug 锁定】**配置 `"args": "0x"` 或 `"0x12"` 而交易 output 带更长 `args`（如 `"0x1234"`）-> 因 `pool.rs:915-918` 误用 `packed::Bytes::as_slice()`（含 4B LE 长度头）而非 `raw_data()`，前缀匹配**失败报 `-1102`**！（详见第 7 节） | 挂钩 Layer 1 `rpc.extra_well_known_*_scripts` | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_extra_well_known_scripts_and_prefix_bug_sentinel` → `_assert_well_known_exact_accepted` |
| `STX-CFG-04` | `rpc.reject_ill_transactions` | `resource/ckb.toml:193` 为 `true`（struct 默认 `false`，`configs/rpc.rs:49-50`） | **遗留无操作配置（No-Op）**：未被 `ServiceBuilder::enable_pool` 或 `PoolRpcImpl` 读取；`-1103` 为死代码 | 分别设 `reject_ill_transactions = true` 与 `false`，提交含 `defected_binary` 数据的合法交易 -> **两种配置下均成功入池并上链**，绝不返回 `-1103` | 挂钩 Layer 1 `rpc.reject_ill_transactions` 兼容性校验 | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_reject_ill_transactions_dead_config_sentinel` → `assert_jsonrpc_result(client_true.call_full('send_transaction', [tx_true, 'passthrough'])) == hash_true` |
| `STX-CFG-05` | `rpc.max_request_body_size` & `rpc.rpc_batch_limit` | `10_485_760`（10 MiB）与 `None`（`configs/rpc.rs:41,45`） | `rpc_batch_limit` 在 `server.rs:275-282` 生效；`max_request_body_size` **未挂载**至 Axum `Router`（`server.rs:119-129`） | (a) 设 `rpc_batch_limit = 3`：Batch 3 笔 `send_transaction` 成功，4 笔报 `-32602`；<br>(b) 设 `max_request_body_size = 20_971_520`（20 MiB）或 `102_400`（100 KB）：实测 HTTP 依然严格在 **2 MiB** 处返 `413`（512KB tx 1.03MB JSON 即使配 100KB 仍放行，2.1MB JSON 即使配 20MiB 仍 `413`），锁定配置失效问题 | 挂钩 Layer 1 `rpc.*` 限流配置与 `test_rpc_batch_limit.py` | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_send_tx_batch_limit_and_max_request_body_size_sentinel` → `_send_batch_and_check_limit` |
| `STX-CFG-06` | `tx_pool.min_fee_rate` | `1_000` shannons/KW（`legacy/tx_pool.rs:10`） | `check_tx_fee` 计算 `min_fee = min_fee_rate.fee(tx_size)`（`util.rs:48-55`） | (a) 设 `min_fee_rate = 0`：零手续费（`sum(inputs) == sum(outputs)`）交易成功入池；<br>(b) 设 `min_fee_rate = 5_000`：`fee == floor(5000 * size / 1000) - 1` 报 `-1104` 并落 `recent_reject`，精确相等成功 | 挂钩 Layer 1 `tx_pool.min_fee_rate` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupAVerifyCyclesAndQueue::test_zero_fee_rate_and_single_worker_local_cycles_bypass` → `client.send_transaction(tx_zero.tx_dict, 'passthrough') == tx_zero.tx_hash`<br>- [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupBHighFeeAndRbf::test_high_fee_and_rbf_queries_preflight_async_and_estimate` → `assert_jsonrpc_error(-1104)` |
| `STX-CFG-07` | `tx_pool.min_rbf_rate` | `1_500` shannons/KW（`legacy/tx_pool.rs:12`） | `enable_rbf() = min_rbf_rate > min_fee_rate`（`pool.rs:81-83`）；`extra_rbf_fee = min_rbf_rate.fee(new.size)`（`pool.rs:103`） | (a) `min_rbf_rate == min_fee_rate`（临界相等）与 `<`：池内双花冲突报 **`-301 Resolve(Dead)`**（非 `-1111`）；<br>(b) `min_rbf_rate = 5_000`（`min_fee_rate = 1_000`）：按新费率 `-1` 报 `-1111`，精确相等替换成功 | 挂钩 `test_00_rbf_config.py`（补齐 `==` 与高值边界） | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupARbfDisabled::test_rbf_disabled_info_echo_conflicted_and_preflight_divergence` → `assert_jsonrpc_error(-301)`<br>- [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupBHighFeeAndRbf::test_high_fee_and_rbf_queries_preflight_async_and_estimate` → `assert_jsonrpc_error(-1111)` |
| `STX-CFG-08` | `tx_pool.max_tx_pool_size` | `180_000_000`（`legacy/tx_pool.rs:20`） | `limit_size` 驱逐直至 `total_tx_size <= max_tx_pool_size`（`pool.rs:289-326`） | 设小值（如 `4_640`）：连续提交触发旧交易被挤出（`Full`），及低费率新交易同步返回 `-1106 PoolIsFull` | 挂钩 `test_12_send_tx_when_tx_pool_limit.py` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupCFullPoolShrinkAndExpiry::test_full_pool_eviction_priority_and_preflight_divergence` → `self._assert_evicted_full` |
| `STX-CFG-09` | `tx_pool.max_ancestors_count` | `ckb.toml` 写 `25`，源码钳制 `max(1_000, cfg)`（`legacy/tx_pool.rs:16,129`） | `PoolMap::check_and_record_ancestors` 检查 `ancestors.len() + 1 <= max_ancestors_count`（`pool_map.rs:616-626`） | (a) 配置 `25`：仍允许 `1000` 祖先链，`1001` 才报 `-1105`（验证下限钳制）；<br>(b) 配置 `1005`：第 `1001..1005` 笔成功，第 `1006` 笔报 `-1105`（验证上调生效） | 挂钩 `test_03_tx_pool_limit.py` | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_max_ancestors_count_clamp_raise_and_cell_ref_eviction` → `int(raw_v['pending'][tail_hash]['ancestors_count'], 16) == effective_limit` |
| `STX-CFG-10` | `tx_pool.max_tx_verify_cycles` & `tx_pool.recent_reject` | `70_000_000`；`<data_dir>/tx_pool/recent_reject` | `max_tx_verify_cycles` 不限制同步 `send_transaction`（仅影响 `readd_detached_tx` / `VerifyQueue` 大周期分类 / `process_orphan_tx`）；`recent_reject` 指向普通文件时降级 `None`（`pool.rs:723-729`） | (a) 设 `max_tx_verify_cycles = 5_000`：同步 `send_transaction` 仍接受常规 secp256k1 交易；<br>(b) `recent_reject` 指向已有普通文件：节点正常启动，`send_transaction` 拒绝错误码不变（如 `-1104`/`-301`），但 `get_transaction` 返回 `"unknown"` 而非 `"rejected"` | 挂钩 Layer 1 `tx_pool.*` 容错配置 | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupDRecentRejectDegradation::test_recent_reject_empty_string_trap_and_sync_cycles_bypass` → `int(sync_view['cycles'], 16) > 5000`<br>- [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupDRecentRejectDegradation::test_recent_reject_regular_file_degradation` → `assert_jsonrpc_error(-1104)` + `env.asserter.assert_inv_pool_05_reject_boundary` |

---

## 5. `ckb-py-integration-test` 存量覆盖审计（Gap Analysis）

### 5.1 存量文件盘点（区分「实质性契约断言」vs「仅发交易辅助步骤」）

经对 `nervosnetwork/ckb-py-integration-test@0.211.0`（`64c34a248d2e5559f2cd06260df44e1ee9725efb`）全仓检索，`test_cases/` 中直接调用 `send_transaction` 的文件共 **24 个**（另有 `test_00_rbf_config.py`、`test_03_tx_pool_limit.py`、`test_09_child_pay_for_parent.py`、`test_11_issue4363.py`、`test_12_send_tx_when_tx_pool_limit.py` 等通过 `ckb-cli` / `TxHelper.send_transfer_self_tx_with_input` 间接调用 `send_transaction`）。全量分类如下：

- **A. 对 `send_transaction` 契约/错误/池语义做实质性断言的文件（13 个）**：
  1. `test_cases/feature/test_test_tx_pool_accept.py`：与 `test_tx_pool_accept` 对比正常入池（`fee`/`cycles`）、错误 witness 改缓存 `ValidationFailure`、错误 dep `TransactionFailedToResolve`、链式提交；但 **`test_pool_full` 被 `@pytest.mark.skip` 跳过**，且 `test_min_fee_rejected`、`test_err_outputs_validator`、`test_dup_cell_tx` 仅测了 `test_tx_pool_accept` 而未调 `send_transaction` 失败路径！
  2. `test_cases/tx_pool_refactor/test_01_tx_replace_rule.py`（主用 `ckb-cli` 间接提交 + 1 处直接调用）：验证 RBF 未确认输入失败、同费率失败、精确 `min_replace_fee` 替换成功、`>100` 冲突失败、替换 `Pending`/`Proposed` 成功、连带后代替换（未断言 `-1111` 精确错误码与 `min_replace_fee - 1` 边界）。
  3. `test_cases/tx_pool_refactor/test_00_rbf_config.py`（经 `ckb-cli`）：验证 `min_rbf_rate = 800 < 1000` 关闭 RBF 时双花报 `TransactionFailedToResolve: Resolve failed Dead`（缺 `==` 临界与 `-301` 码断言）。
  4. `test_cases/tx_pool_refactor/test_03_tx_pool_limit.py`（经 `ckb-cli`）：验证 `max_ancestors_count` 钳制至 `1000` 并在超限时报错 `PoolRejectedTransactionByMaxAncestorsCountLimit`。
  5. `test_cases/tx_pool_refactor/test_07_replace_dep_father_tx.py`：验证 `cell_dep` 依赖链下的 RBF 冲突替换。
  6. `test_cases/tx_pool_refactor/test_09_child_pay_for_parent.py`（经 `ckb-cli`）：验证子交易高费率推高父交易 RBF 门槛。
  7. `test_cases/tx_pool_refactor/test_11_issue4363.py` 与 `test_19_stale_parent_ancestor_eviction.py`：验证祖先上限触发驱逐 `cell_ref_parents` 与池统计一致性。
  8. `test_cases/tx_pool_refactor/test_12_send_tx_when_tx_pool_limit.py`（经 `ckb-cli`）：验证 `max_tx_pool_size = 4640` 满池驱逐低费率旧交易（未验自身被拒 `-1106`）。
  9. `test_cases/tx_pool_refactor/test_21_dao_pre_script_verification.py`：完整验证 `DaoLockSizeMismatch` / `DaoOutputDataMismatch` 预脚本校验、`send_transaction` 与 `test_tx_pool_accept` 一致性及 `recent_reject` 落库。
  10. `test_cases/contracts/test_exceeded_maximum_cycles.py`：验证超 `max_block_cycles` 时 `send_transaction` 与 `send_test_transaction` 均报 `ExceededMaximumCycles`。
  11. `test_cases/issue/test_4698.py`：验证错误 witness 下 `send_transaction` 响应不含 `"Stack backtrace"`。
  12. `test_cases/poc/test_panic_send_tx.py`：验证 `since = "0x40ffffffffffffff"` 不触发 panic 或 `"Stack backtrace"`。
  13. `test_cases/poc/test_dao_low_byte_header_dep_index.py`：验证 DAO 异常 `header_dep` 索引被 `send_transaction` 拒绝。

- **B. 仅将 `send_transaction` 作为发交易前置步骤、或用例被 `skip` 的文件（16 个直接调用文件）**：
  - `test_08_many_tx.py`（并发冲突与孤儿唤醒用例全部标记 `@pytest.mark.skip("todo")`）、`test_06_orphan_tx.py`、`test_13_orphan_tx.py`、`test_16_relayer_retry_after_full_verify_queue.py`、`test_18_unbounded_memory_growth.py`、`test_20_verify_queue_regressions.py`、`test_get_live_cell.py`、`test_rich_indexer_rollback.py`、`test_v204_v209_v210_current_compatible.py`、`test_ckbcli_bugfix_200.py`、`test_clean_verify_queue_byckbcli.py`、`test_03/04/09_ckb_light_client_*.py`（测轻节点 RPC 而非全节点）、`test_framework/test_rpc_call.py`（Mock 单测）。
- **关键空白**：**全仓从未针对 `send_transaction` 测过任何一次 `outputs_validator = "well_known_scripts_only"`、`extra_well_known_*_scripts`、任何 `Transaction` 字段反序列化边界、任何 `512_000B`/`512_001B`/`597_001B`/2 MiB 尺度边界，也从未断言过任何精确整型 JSON-RPC 错误码（如 `-1102` ~ `-1112`、`-301`、`-302`、`-32602`）！**

---

### 5.2 逐项 Gap Analysis 映射表（78 / 78 全覆盖盘点）

| 分类 | 测试点 ID | 覆盖状态 | 存量位置（文件与用例） | 差距说明 |
| --- | --- | --- | --- | --- |
| **入参**（30） | `STX-IN-01` ~ `STX-IN-17` | **未覆盖** | 无 | 完全缺失 JSON-RPC 帧/缺参/`Params::Map`/多余参、`deny_unknown_fields`、`version`、`cell_deps`、`header_deps`、`inputs`（空/cellbase-like 分叉/重复/死 UTXO/未成熟）全部系统边界 |
| | `STX-IN-18` | **部分覆盖** | `test_cases/poc/test_panic_send_tx.py` | 仅测 `0x40ffffffffffffff` 无 panic，缺失保留位、绝对/相对块高临界、未确认父交易相对锁、Epoch 非法分数与时间戳边界 |
| | `STX-IN-19` ~ `STX-IN-23` | **未覆盖** | 无 | 完全缺失嵌套 `Uint32/64` 溢出、`outputs` 空/长度错配、capacity 占用与 `outputs > inputs` 提前 `-1108`、`hash_type` `"data3..127"` 锁/类型不对称差异、`JsonBytes` 奇数位/前缀错误 |
| | `STX-IN-24` | **已覆盖** | `test_cases/tx_pool_refactor/test_21_dao_pre_script_verification.py` | 已完整覆盖 `DaoLockSizeMismatch` 与 `DaoOutputDataMismatch` 预脚本校验（补充精确 `-302` 码断言即可） |
| | `STX-IN-25` | **部分覆盖** | `test_4698.py`、`test_test_tx_pool_accept.py::test_change_cache_tx` | 仅覆盖错误 witness 报错且无 backtrace；缺失空 witness、多余 witness 不改变 `tx_hash`、非法 `JsonBytes` |
| | `STX-IN-26` ~ `STX-IN-30` | **未覆盖** | 无 | 全仓零覆盖 `outputs_validator`（省略/`null`/`passthrough`/`well_known_scripts_only` 全合法与全拒绝路径、非法枚举值）及跨层校验优先级哨兵 |
| **出参/错误码**（18） | `STX-OUT-01` | **部分覆盖** | 多文件接收返回值 | 缺失 `^0x[0-9a-f]{64}$` 线编码、独立 `calc_tx_hash()` 校验与 witness 无关性断言 |
| | `STX-OUT-02` | **部分覆盖** | `test_test_tx_pool_accept.py::test_normal_tx` | 校验了 `get_raw_tx_pool(true)` 的 `fee`/`cycles`，未联合校验同步即时可见性、`tx_pool_info` 计数与 `get_pool_tx_detail_info` |
| | `STX-OUT-03` ~ `STX-OUT-05` | **未覆盖** | 无（`test_min_fee_rejected` 只调了 `test_tx_pool_accept`） | 缺失预提案直入 `Gap`/`Proposed`、`-1102` 不落库、`-1104` 逐 Shannon 边界与落库 |
| | `STX-OUT-06` | **部分覆盖** | `test_03_tx_pool_limit.py` | 经 `ckb-cli` 触发文案，缺 `-1105` 精确码与 `recent_reject` 落库断言 |
| | `STX-OUT-07` | **部分覆盖** | `test_12_send_tx_when_tx_pool_limit.py`（`test_pool_full` 被 skip） | 仅测挤出旧交易，未测新交易自身被拒返 `-1106` 及落库 `Full` |
| | `STX-OUT-08` ~ `STX-OUT-10` | **未覆盖** | 无（`test_dup_cell_tx` 第 2 次调的是 `test_tx_pool_accept`） | 缺失 `-1107` 两路径（重广播 vs 不重广播）、`-1108` 两路径落库分叉、`-1110` 不落库 |
| | `STX-OUT-11` | **部分覆盖** | `test_01_tx_replace_rule.py`、`test_07_replace_dep_father_tx.py` | 覆盖 4/6 条 RBF 规则文案，缺精确 `-1111` 码、全 6 规则补齐及 `conflicts_cache` 校验 |
| | `STX-OUT-12` | **部分覆盖** | `test_11_issue4363.py`、`test_19_stale_parent_ancestor_eviction.py` | 覆盖祖先驱逐，缺 `reason` JSON `type == "Invalidated"` 精确解析 |
| | `STX-OUT-13` | **部分覆盖** | `test_00_rbf_config.py`、`test_test_tx_pool_accept.py` | 仅覆盖部分 `Dead`/`Unknown` 文案，缺 `-301` 码、`InvalidDepGroup`/`InvalidHeader`/`OverMaxDepExpansionLimit` 与落库断言 |
| | `STX-OUT-14` | **部分覆盖** | `test_exceeded_maximum_cycles.py`、`test_21_dao_pre_script_verification.py` | 仅测部分阶段 3 `-302`，缺失阶段 1 非上下文 `-302` 不落库对照与精确 `-302` 码 |
| | `STX-OUT-15` | **已覆盖** | `test_cases/issue/test_4698.py`、`test_panic_send_tx.py` | 已验证响应不含 `"Stack backtrace"`（补齐 `error.data` 字段检查） |
| | `STX-OUT-16` | **未覆盖** | 无 | 未覆盖已上链交易重发报 `-301 Dead` 且 `get_transaction` 仍为 `"committed"` |
| | `STX-OUT-17` | **部分覆盖** | `test_test_tx_pool_accept.py`、`test_21_dao_pre_script_verification.py` | 缺错误码逐一对齐与 `submit_entry` 跳过差异验证 |
| | `STX-OUT-18` | **已覆盖** | `test_test_tx_pool_accept.py::test_change_cache_tx` | 已覆盖 `remove_transaction` 后改 witness 防缓存污染 |
| **尺度极值**（7） | `STX-SC-01` ~ `STX-SC-04` | **未覆盖** | 无 | 完全缺失 `512_000B` / `512_001B` / `597_001B` 双阈值、5 种撑大源（含 `2048/2049` dep 展开）与 HTTP/TCP 2 MiB 上限 |
| | `STX-SC-05` | **部分覆盖** | `test_contracts/test_exceeded_maximum_cycles.py` | 仅测超 `3.5B` 失败，未测 `max_tx_verify_cycles < cycles <= max_block_cycles` 夹缝区间接受及 Reorg 回滚差异 |
| | `STX-SC-06` | **部分覆盖** | `test_12_send_tx_when_tx_pool_limit.py` | 未验证 `total_tx_size <= max_tx_pool_size` 不变量、`EvictKey` 状态分级优先级与 `-1106` |
| | `STX-SC-07` | **未覆盖** | 无（跨仓由 `ckb-acceptance-tests` `node_verify_time_budget.rs` 覆盖） | `ckb-py` 无 `v0.211.0` CPU 预算差异哨兵 |
| **状态/并发**（13） | `STX-ST-01` ~ `STX-ST-03` | **部分覆盖** | `test_01_tx_replace_rule.py`、`test_07_replace_dep_father_tx.py` | 缺失 `min_replace_fee - 1` 边界、异尺寸 `new.size` 重算、`Gap` 态替换与精确公式断言 |
| | `STX-ST-04` | **未覆盖** | 无 | 完全缺失 `conflicts_cache` 释放输入后自动恢复 `may_recovered_txs` |
| | `STX-ST-05` ~ `STX-ST-06` | **部分覆盖** | `test_09_child_pay_for_parent.py`、`test_06/13_orphan_tx.py` | 缺失祖先/后代全指标聚合断言与全套池计数对账 |
| | `STX-ST-07` | **未覆盖** | 无 | 未验证被拒交易复活重发（`rejected -> pending -> committed`） |
| | `STX-ST-08` | **部分覆盖** | `test_exceeded_maximum_cycles.py` | 未系统对比同步/异步返回时机与 `verify_queue` `-1107` 去重 |
| | `STX-ST-09` ~ `STX-ST-13` | **未覆盖** | `test_08_many_tx.py` 中并发用例均被 `@pytest.mark.skip("todo")` | 多线程同 tx 竞态、并发双花/独立交易竞态、快照切换重验、Batch 顺序依赖、HTTP/WS/TCP + 订阅联动均未覆盖 |
| **配置**（10） | `STX-CFG-01` ~ `STX-CFG-06` | **未覆盖** | 无 | 缺失 `Pool` 禁用 `-4`、`enable_deprecated_rpc`、`extra_well_known_*_scripts`（及 `as_slice()` Bug 锁定）、`reject_ill_transactions` 无效验证、`max_request_body_size`/`rpc_batch_limit`、`min_fee_rate=0/5000` |
| | `STX-CFG-07` | **部分覆盖** | `test_00_rbf_config.py` | 仅测 `800 < 1000`，缺失 `==` 临界与高 `min_rbf_rate` 精确边界 |
| | `STX-CFG-08` | **部分覆盖** | `test_12_send_tx_when_tx_pool_limit.py` | 缺失 `-1106` 返回验证 |
| | `STX-CFG-09` | **部分覆盖** | `test_03_tx_pool_limit.py` | 仅测下限钳制 `1000`，缺失上调配置（如 `1005`）放宽验证 |
| | `STX-CFG-10` | **未覆盖** | 无 | 缺失 `max_tx_verify_cycles` 调低实证与 `recent_reject` 降级容错 |

**覆盖率统计汇总（共 78 个原子测试点）**：
- **已覆盖**：**3**（3.8%，IN: 1 [`STX-IN-24`]；OUT: 2 [`STX-OUT-15, STX-OUT-18`]；SC: 0；ST: 0；CFG: 0）
- **部分覆盖**：**22**（28.2%，IN: 2 [`STX-IN-18, STX-IN-25`]；OUT: 9 [`STX-OUT-01, 02, 06, 07, 11, 12, 13, 14, 17`]；SC: 2 [`STX-SC-05, 06`]；ST: 6 [`STX-ST-01, 02, 03, 05, 06, 08`]；CFG: 3 [`STX-CFG-07, 08, 09`]）
- **未覆盖**：**53**（67.9%，IN: 27；OUT: 7；SC: 5；ST: 7；CFG: 7）
- **精确算术核对**：
  - 按状态加总：`3 + 22 + 53 = 78`（`3.85% + 28.21% + 67.95% = 100.0%`）
  - 按类别加总：IN `30`（`1+2+27`）+ OUT `18`（`2+9+7`）+ SC `7`（`0+2+5`）+ ST `13`（`0+6+7`）+ CFG `10`（`0+3+7`）= **`78`**。

---

### 5.3 `framework/rpc.py` 现有封装瓶颈分析与轻量扩展挂钩

核验 `framework/rpc.py:179-180,260-299`，现有 `send_transaction` 封装存在与 `get_transaction` 同源的 **4 处直接阻塞黑盒边界测试的硬限制**：
1. **写死 2 参数且强制默认 `"passthrough"`**（`framework/rpc.py:179-180`）：
   ```python
   def send_transaction(self, tx, outputs_validator="passthrough"):
       return self.call("send_transaction", [tx, outputs_validator])
   ```
   无法发送 **1 参省略 `[tx]`**（验证服务端默认行为）、0 参 `[]`、省略 `params` 键、多余第 3 参 `[tx, "passthrough", "extra"]` 或命名对象 `Params::Map`。
2. **吞掉 JSON-RPC `error.code` 与 `error.data`**（`framework/rpc.py:280-282`）：仅抛出 `Exception(f"Error: {error_message}")`，导致全仓无法断言 `-1102` ~ `-1113` / `-301` / `-302` / `-32602` / `-32700` / `-4` 精确整型错误码，也无法断言 `error.data`（如 `output index: <i>, error: NotWellKnown*Script` 或无 `Stack backtrace`）。
3. **丢失 HTTP 状态码与原始响应文本**（`framework/rpc.py:275-277`）：无法测试 Axum 2 MiB `413 Payload Too Large`、HTTP `GET` `405`、畸形 JSON / 非 UTF-8 原始字节流。
4. **不支持 JSON-RPC Batch 与快速失败**：`call()` 无法发 Batch 数组且默认 `try_count=15`（异常时最高阻塞 30s）。

> **底座复利**：上述 4 处瓶颈完全由阶段 0 底座 `RPCClient.call_raw` 与 `RPCClient.call_full`（同 `docs/test-design/rpc/get_transaction.md` 第 5.3 节设计）一次性根治，并辅以轻量交易构造器（支持无 `ckb-cli` 进程开销的纯 Python 交易组装、精确字节填充与独立 `calc_tx_hash()` 计算）。

---

## 6. 去重合并、夹具复用与分级回归方案

### 6.1 存量耗时痛点诊断与域 2 黄金共享夹具挂钩

- **存量痛点**：存量 `test_cases/tx_pool_refactor/`、`test_exceeded_maximum_cycles.py`、`test_test_tx_pool_accept.py` 等动辄每文件独立启节点预挖 200–2000 块，且大量测试通过 `subprocess` 频繁调用 `ckb-cli` 构造与发送交易（单笔耗时数百毫秒且掩盖原始 JSON-RPC 帧与错误码）。
- **与 `get_transaction` 共享黄金夹具（同链同态一鱼多吃）**：
  - **`GoldenPoolSingleNodeFixture`**（1 节点，默认 RBF `1000/1500`，带 `[block_assembler]`，仅预挖 **15 块**，启动+建链 ~5–8s）→ **直接复用于 `FG-01`、`FG-02`、`FG-03`、`FG-04`**（与 `get_transaction` 的 `FG-01`/`FG-02` 共享同一轻节点底座与域 2 对账器 `INV-POOL-01..05`！），单节点 1 次启停即覆盖 56/78 个原子点；
  - **`GoldenScaleFixture`**（1 节点，启用 WS/TCP，预挖 15 块，纯 Python 交易构造器）→ 复用于 `FG-05`（`STX-SC-01..04`、`STX-OUT-10`），挂钩 `E2E-04`；
  - **`IsolatedConfigFixture`**（按配置兼容度聚类合并，避免 1 配置 1 启停）→ 复用于 `FG-06`、`FG-07`；
  - **`GoldenOrphanAndAncestorFixture`**（2 节点轻量夹具 + 1000+ 链专项）→ 复用于 `FG-08`（挂钩存量 `test_03_tx_pool_limit.py` / `test_11_issue4363.py` / `test_19_stale_parent_ancestor_eviction.py`）。

### 6.2 合并后的 8 个高内聚测试场景组（Fixture Groups）

按**「相同 `ckb.toml` 配置 + 共享线性状态机」**将全部 **78 个** 原子测试点合并为 **8 个场景组**，**100% 零覆盖丢失**：

| 场景组 ID | 实际文件（按右列 ID 汇总，分支见各点） | 节点拓扑与黄金共享夹具 | 夹具生命周期与执行策略 | 覆盖的原子测试点 ID（精确列表） | 数量 |
| --- | --- | --- | --- | --- | --- |
| **`FG-01`**<br>协议帧、反序列化与非上下文边界组 | [`test_pool_params_and_protocol.py`](../../../test_cases/tx_pool_v2/test_pool_params_and_protocol.py)<br>[`test_pool_rpc_and_node_modes.py`](../../../test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py) | **1 节点**，默认配置，复用 `GoldenPoolSingleNodeFixture`（零额外启停） | `@pytest.mark.parametrize` 毫秒级批量执行：协议帧/0 参/`Params::Map`/多余参/`deny_unknown_fields`、`version`、`cell_deps`（枚举/重复）、`header_deps`（格式/重复）、`inputs`（空/cellbase-like 分叉/嵌套溢出）、`outputs`（空/长度错配/`hash_type` `"data3..127"`/`JsonBytes`）、`outputs_validator`（省略/`null`/`passthrough`/`well_known_scripts_only` 全合法与全拒绝/非法枚举）、跨层优先级哨兵、`-1102` 不落库、无 stack trace、`enable_deprecated_rpc=false` | `STX-IN-01` ~ `STX-IN-09`、`STX-IN-12`、`STX-IN-14`、`STX-IN-15`、`STX-IN-19`、`STX-IN-20`、`STX-IN-22`、`STX-IN-23`、`STX-IN-26` ~ `STX-IN-30`、`STX-OUT-04`、`STX-OUT-15`、`STX-CFG-02` | **24** |
| **`FG-02`**<br>上下文校验、错误码与落库主组 | [`test_pool_config_matrix.py`](../../../test_cases/tx_pool_v2/test_pool_config_matrix.py)<br>[`test_pool_lifecycle_and_reconcile.py`](../../../test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py)<br>[`test_pool_params_and_protocol.py`](../../../test_cases/tx_pool_v2/test_pool_params_and_protocol.py)<br>[`test_pool_reorg_and_orphan.py`](../../../test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py)<br>[`test_pool_scale_and_limits.py`](../../../test_cases/tx_pool_v2/test_pool_scale_and_limits.py) | **1 节点**，`GoldenPoolSingleNodeFixture`（预挖 15 块，与 `get_transaction` 共享） | **单次线性状态机** + 域 2 对账器（`INV-POOL-01..05`）：<br>① 正常入池验 `H256` 线编码/独立 `calc_tx_hash()`/立即池副作用/预提案直入 `Gap`/`Proposed`；<br>② 全部上下文单错隔离：`cell_deps`（无效/未成熟）、`header_deps`（不存在/侧链）、`inputs`（重复/已死/未知/未成熟/`since` 全边界）、`outputs`（`occupied-1` 与 `outputs>inputs` 提前 `-1108`）、DAO 预脚本、`witnesses`（多余不改 hash）；<br>③ 错误码与 `recent_reject` 落库分叉对照：`-1104` 逐 Shannon 边界、`-1107` 池内重发、`-1108` 两路径分叉、`-301` 全子变体、`-302` 两路径分叉、已上链重发 `-301 Dead`；<br>④ 预检 `test_tx_pool_accept` 一致性与 `submit_entry` 跳过差异、改 witness 防缓存污染、被拒交易复活重发、以及同步 `send_transaction` vs 异步 `send_test_transaction` 对照 | `STX-IN-10`、`STX-IN-11`、`STX-IN-13`、`STX-IN-16`、`STX-IN-17`、`STX-IN-18`、`STX-IN-21`、`STX-IN-24`、`STX-IN-25`、`STX-OUT-01` ~ `STX-OUT-03`、`STX-OUT-05`、`STX-OUT-08`、`STX-OUT-09`、`STX-OUT-13`、`STX-OUT-14`、`STX-OUT-16` ~ `STX-OUT-18`、`STX-ST-07`、`STX-ST-08` | **22** |
| **`FG-03`**<br>RBF 替换与父子依赖链主组 | [`test_pool_lifecycle_and_reconcile.py`](../../../test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py)<br>[`test_pool_v2_foundation_smoke.py`](../../../test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py) | **1 节点**，复用 `GoldenPoolSingleNodeFixture`（零额外启停） | 一次建链测完：全 6 条 `-1111` 失败规则与 `conflicts_cache`、单交易同/异尺寸 `min_replace_fee` `-1`/精确替换、含 `input`/`cell_dep` 后代包替换、多冲突替换、`Gap` 与 `Proposed` 态替换、`conflicts_cache` 释放输入自动恢复 `may_recovered_txs`、以及父-子-孙 CPFP 祖先/后代指标全对账 | `STX-OUT-11`、`STX-ST-01` ~ `STX-ST-05` | **6** |
| **`FG-04`**<br>多线程并发竞态与 Batch 顺序组 | [`test_pool_lifecycle_and_reconcile.py`](../../../test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py) | **1 节点**，复用 `GoldenPoolSingleNodeFixture`（零额外启停） | 同一轻节点依次执行：16 线程并发同 tx（1 胜 15 `-1107`）、10 线程并发冲突双花（同费率与递增费率）、20 线程并发独立交易、并发出块/快照切换重验（`pre_resolve_tip != tip_hash`）、以及单次 Batch 顺序父子链 + 混合异常请求 | `STX-ST-09` ~ `STX-ST-12` | **4** |
| **`FG-05`**<br>Tx Size 与传输上限尺度组 | [`test_pool_scale_and_limits.py`](../../../test_cases/tx_pool_v2/test_pool_scale_and_limits.py)<br>[`test_pool_v2_foundation_smoke.py`](../../../test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py) | **1 节点**，`GoldenScaleFixture`（启用 WS/TCP，预挖 15 块） | 一次夹具测完：`512_000 B` 精确入池临界、`512_001 B`（`-1110`）vs `597_001 B`（`-302`）双阈值且均不落库、5 种撑大来源（含 `2048`/`2049` dep 展开）、以及 ~950KB vs ~1.05MB raw tx / Batch 2 笔 512KB 触发 HTTP `413` 与 TCP 2 MiB 行长上限 | `STX-OUT-10`、`STX-SC-01` ~ `STX-SC-04` | **5** |
| **`FG-06`**<br>RPC 模块、传输与 Validator 配置组 | [`test_pool_rpc_and_node_modes.py`](../../../test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py) | **1 节点**，2 次轻量配置切换：<br>(a) 启用 WS/TCP + `rpc_batch_limit=3` + `extra_well_known_lock/type_scripts` + `reject_ill_transactions=true/false` + 修改 `max_request_body_size`；<br>(b) `rpc.modules` 移除 `"Pool"` | 验证 HTTP/WS/TCP 一致性与 `new_transaction`/`rejected_transaction` 订阅联动、`extra_well_known_*_scripts` 精确匹配通过与 `as_slice()` 前缀失效锁定、`reject_ill_transactions` 无效、`rpc_batch_limit=3` 边界、`max_request_body_size` 失效现状、以及禁用 `"Pool"` 返 `-4` | `STX-ST-13`、`STX-CFG-01`、`STX-CFG-03` ~ `STX-CFG-05` | **5** |
| **`FG-07`**<br>TxPool 费率、RBF、满池、Cycles 与容错配置组 | [`test_pool_config_matrix.py`](../../../test_cases/tx_pool_v2/test_pool_config_matrix.py)<br>[`test_pool_scale_and_limits.py`](../../../test_cases/tx_pool_v2/test_pool_scale_and_limits.py) | **1 节点**，预挖 15 块，3 次轻量配置切换：<br>(a) `min_fee_rate=0` & `min_rbf_rate=0`（零费率 + `==` 关闭 RBF）+ `max_tx_verify_cycles=5_000`；<br>(b) `min_fee_rate=5_000, min_rbf_rate=8_000` + 小 `max_tx_pool_size=4_640`；<br>(c) `recent_reject` 指向已有普通文件 | 验证零费率入池、`min_rbf_rate == min_fee_rate` 冲突报 `-301 Dead`、`max_tx_verify_cycles=5_000` 不阻塞同步 `send_transaction`（但 Reorg 回池静默丢弃）与超 `3.5B` 报 `-302`、高费率/高 RBF 边界、小池满载驱逐与自身 `-1106 PoolIsFull`、以及 `recent_reject` 降级 `None` 容错 | `STX-OUT-07`、`STX-SC-05`、`STX-SC-06`、`STX-CFG-06` ~ `STX-CFG-08`、`STX-CFG-10` | **7** |
| **`FG-08`**<br>祖先上限、孤儿唤醒与 `v0.211.0` 哨兵组 | [`test_pool_reorg_and_orphan.py`](../../../test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py)<br>[`test_pool_scale_and_limits.py`](../../../test_cases/tx_pool_v2/test_pool_scale_and_limits.py) | **2 节点**，`GoldenOrphanAndAncestorFixture`（含 `max_ancestors_count=25` 与 `1005` 配置对照） | 验证 `max_ancestors_count=25` 强钳制至 `1000`（`1001` 报 `-1105` 写 `recent_reject`）与配置 `1005` 放宽至 `1005`、`cell_ref_parents` 驱逐落库 `Invalidated`、双节点提交父交易唤醒 `orphan` 池、以及 `v0.211.0` CPU 预算差异哨兵（与 `ckb-acceptance-tests` 跨仓去重） | `STX-OUT-06`、`STX-OUT-12`、`STX-SC-07`、`STX-ST-06`、`STX-CFG-09` | **5** |

**零覆盖丢失数学校验**：
- **按 FG 加总**：`FG-01` (24) + `FG-02` (22) + `FG-03` (6) + `FG-04` (4) + `FG-05` (5) + `FG-06` (5) + `FG-07` (7) + `FG-08` (5) = **`78` 个原子测试点**。
- **按类别双向集合校验**：
  - `STX-IN-01..30` (30) = `FG-01` (21) ∪ `FG-02` (9)
  - `STX-OUT-01..18` (18) = `FG-01` (2) ∪ `FG-02` (11) ∪ `FG-03` (1) ∪ `FG-05` (1) ∪ `FG-07` (1) ∪ `FG-08` (2)
  - `STX-SC-01..07` (7) = `FG-05` (4) ∪ `FG-07` (2) ∪ `FG-08` (1)
  - `STX-ST-01..13` (13) = `FG-02` (2) ∪ `FG-03` (5) ∪ `FG-04` (4) ∪ `FG-06` (1) ∪ `FG-08` (1)
  - `STX-CFG-01..10` (10) = `FG-01` (1) ∪ `FG-06` (4) ∪ `FG-07` (4) ∪ `FG-08` (1)
  - 合计：`30 + 18 + 7 + 13 + 10 = 78`，**无重复、无遗漏、100% 精确自洽**。

---

### 6.3 L0 / L1 / L2 分级回归方案与成本估算

> 成本基准：单节点 `GoldenPoolSingleNodeFixture` 启动 + 预挖 15 块约 **5–8s**；纯 Python 构造交易毫秒级提交（消除 `ckb-cli` 子进程瓶颈），全量核心回归耗时大幅低于存量 `tx_pool_refactor` 套件。

| 回归分级 | 触发时机 | 包含场景组 / 子集 | 节点启停次数 | 覆盖原子点数 | 预估相对耗时 |
| --- | --- | --- | --- | --- | --- |
| **L0 Smoke（PR 门禁）** | 每次 PR 提交 | `FG-01` (24) + `FG-02` (22) + `FG-03` (6)（**全部复用同一 `GoldenPoolSingleNodeFixture`**） | **1 次**（1 节点，预挖 15 块） | **52 / 78**（66.7%） | **~15–20s**（1x 基线） |
| **L1 Core Regression（发版必跑）** | Release / RC 门禁 | L0 全部 (52) + `FG-04` (4，复用 L0 节点零启停) + `FG-05` (5，尺度与 2 MiB 上限) + `FG-06` (5，RPC 模块/WS/TCP/`extra_well_known`) | **4 次启停**（L0 1 次 + `FG-05` 1 次 + `FG-06` 2 次） | **66 / 78**（84.6%） | **~55–80s**（~3.5x 基线） |
| **L2 Full & Config Matrix（全量/夜间）** | Nightly / 全量回归 | L1 全部 (66) + `FG-07` (7，费率/RBF/满池/Cycles/`recent_reject` 降级) + `FG-08` (5，1000+ 祖先链/`Invalidated`/Orphan/`v0.211.0` 哨兵) | **+6 次启停**（共 10 次，含双节点孤儿与 1000+ 链） | **78 / 78**（100.0%） | **~110–150s** |

---

## 7. 源码与文档差异 / 规格模糊点 / 风险提示

以下全部结论均在冻结源码基线中逐行核实，构成自动化测试 Oracle 校准与向上游提 Bug 的直接依据：

1. **【高危源码 Bug】`is_well_known_script` 误用 `packed::Bytes::as_slice()` 导致 `args` 前缀匹配完全失效**
   - **源码依据**：`rpc/src/module/pool.rs:912-919` 写着 `script.args().as_slice().starts_with(well_known_script.args().as_slice())`（而仅 6 行之上的 L906 正确使用了 `.raw_data()`）。核验分子生成代码 `util/gen-types/src/generated/blockchain.rs:2639,2665-2667,2681-2683`：`packed::Bytes::as_slice()` 返回的是**含 4 字节小端长度前缀（`molecule::NUMBER_SIZE = 4`）**的完整 molecule 字节切片，而 `raw_data()` 才剔除长度前缀。
   - **实际影响**：因为前 4 字节是精确长度，两切片 `starts_with` 仅在**长度完全相等且全部字节相同时**才为 `true`——前缀匹配彻底失效！直接导致所有硬编码 `"args": "0x"`（`as_slice() = [0,0,0,0]`）的内置知名脚本（`anyone_can_pay`、`cheque`、`sUDT`，`pool.rs:534-603`）在 `outputs_validator = "well_known_scripts_only"` 下**拒绝一切带非空 `args` 的真实输出**；同时 `rpc.extra_well_known_lock_scripts` / `extra_well_known_type_scripts` 也无法通过短前缀或 `"0x"` 通配匹配长 `args`。建议上报上游修复为 `raw_data().starts_with(&well_known_script.args().raw_data())`。
2. **【文档严重过期】`rpc/README.md` 与源码注释声称 `send_transaction` 是异步过程，与实现完全相反**
   - **源码依据**：`rpc/src/module/pool.rs:24-26` 与 `rpc/README.md:4446-4448` 声称 *"Please note that `send_transaction` is an asynchronous process. The return of `send_transaction` does NOT indicate that the transaction have been fully verified."*；但实际实现 `rpc/src/module/pool.rs:623` 调用 `tx_pool.submit_local_tx(tx)`，经 `tx-pool/src/service.rs:261-263,818-826` 同步阻塞等待 `process_tx` 完成**全部非上下文、解析、费率、VM 脚本验证、RBF 仲裁、入池与 `after_process`** 后才返回 `Ok(tx_hash)`！文档还漏列了 `-1108`、`-1110`、`-1111`、`-1112` 四个真实错误码。
3. **【隐蔽契约纠偏】RBF 允许替换 `Proposed` 交易，且 `min_replace_fee` 与 `check_rbf` 按不同交易尺寸计算**
   - **源码依据**：
     - `tx-pool/src/pool.rs:573-678`（`check_rbf`）**未禁止替换 `Status::Proposed` 交易**（实证见 `test_cases/tx_pool_refactor/test_01_tx_replace_rule.py:428` `test_replace_proposal_transaction_successful`），但 `get_transaction` 在 `Status::Proposed` 下却返回 `min_replace_fee: null`（`tx-pool/src/service.rs:927-928`），形成跨接口认知陷阱。
     - `get_transaction` 计算 `min_replace_fee` 时传**旧交易的 `tx.size`**（`pool.rs:98`），而 `check_rbf` 校验时传**新交易的 `entry.size`**（`pool.rs:664`）；当新交易字节数大于旧交易时，直接照抄 `get_transaction.min_replace_fee` 提交将报 `-1111 PoolRejectedRBF`！
4. **【配置死代码】`rpc.reject_ill_transactions` 与错误码 `-1103` 完全失效**
   - **源码依据**：`util/app-config/src/configs/rpc.rs:49-50` 与 `resource/ckb.toml:193` 仍保留 `reject_ill_transactions = true`，`rpc/src/error.rs:89` 仍定义 `PoolRejectedTransactionByIllTransactionChecker = -1103`，但两者在 `rpc/src/service_builder.rs` 与 `rpc/src/module/pool.rs` 中**完全未被引用**（`test/src/specs/tx_pool/send_defected_binary.rs:100-102` 亦证实设为 `true` 时仍放行并上链）。
5. **【预检 vs 实操背离】`test_tx_pool_accept` 跳过 `submit_entry`，不会拦截 RBF 规则、祖先上限与满池驱逐**
   - **源码依据**：`tx-pool/src/process.rs:784-805` 中 `_test_accept_tx` 仅执行 `pre_check` + `verify_rtx`，**未调用 `submit_entry`（即不跑 `check_rbf`、`check_and_record_ancestors`、`limit_size`）**——这也是存量 `test_cases/feature/test_test_tx_pool_accept.py:236` `test_pool_full` 被标记 `@pytest.mark.skip` 的根本原因。此外在 `v0.211.0`（`ckb-private`）中，`_test_accept_tx` 额外挂载了 `calibration::time_limit(None)` 可返回 `-1113`，而 `send_transaction` 传 `None` 保持纯 cycles 规则。
6. **【同一错误码、两套落库行为】`-302`、`-1108`、`-1107` 存在阶段分叉陷阱**
   - **源码依据**：`process_tx`（`process.rs:412-423`）中阶段 1（`non_contextual_verify`）与阶段 2（`verify_queue`/`orphan` 去重）失败直接提前 `return Err`，**不经过 `after_process`**。因此：
     - 同样报 `-302`：`version != 0` / `tx_size > 597_000` / `Empty` / `DuplicateDeps` / `OutputsDataLengthMismatch` / `output.lock.hash_type = "data3"` **不写 `recent_reject`**（`unknown`）；而 `output.type.hash_type = "data3"` / `DaoScriptSizeVerifier` / `ContextualTransactionVerifier` **写 `recent_reject`**（`rejected`）。
     - 同样报 `-1108`：cellbase-like（需同时满足 `inputs.len()==1 && witnesses.len()==1 && null outpoint`）**不写 `recent_reject`**；而 `outputs_sum > inputs_sum` 在 `pre_check::check_tx_fee` 被拦截（优先于 `CapacityVerifier::OutputsSumOverflow`！）且**写 `recent_reject`**。
     - 同样报 `-1107`：`pool_map` 重复会**触发向 peer 重广播**；`verify_queue`/`orphan` 重复**不触发重广播**（两者均不写 `recent_reject`）。
7. **【`ScriptHashTypeVerifier` 只验 `lock` 不验 `type`，且 `"data3..127"` 穿透 serde】**
   - **源码依据**：`util/jsonrpc-types/src/blockchain.rs:16-48` 通过 `seq!(N in 3..=127 ...)` 为 `ScriptHashType` 生成了 `"data3"` ~ `"data127"` 反序列化变体，而 `verification/src/transaction_verifier.rs:845-859` 的 `ScriptHashTypeVerifier` 只遍历 `output.lock().hash_type()` 校验 `ENABLED_SCRIPT_HASH_TYPE = {0, 1, 2, 4}`，遗漏了 `output.type_()`。
8. **【`tx_size` 三段跳变与 `rpc.max_request_body_size` 配置失效】**
   - **源码依据**：单笔交易从 `512_000 B` 向上增长依次命中：`<= 512_000` 成功 -> `512_001..=597_000` 报 `-1110`（`util.rs:71`）-> `597_001..~980_000` 报 `-302 ExceededMaximumBlockBytes`（`SizeVerifier` 早于 `util.rs:71`！）-> JSON body `> 2 MiB` 被 Axum 默认 `DefaultBodyLimit` 拦截至 HTTP `413`（`rpc/src/server.rs:119-129` 未绑定 `rpc.max_request_body_size`，TCP `server.rs:165` 亦硬编码 2 MiB）。
9. **【`max_tx_verify_cycles` 对同步 `send_transaction` 不生效】**
   - **源码依据**：`tx-pool/src/process.rs:725` 在 `declared_cycles == None` 时直接使用 `consensus.max_block_cycles()`（`3.5B`），本地 `send_transaction` 与 `send_test_transaction` 均不受 `tx_pool.max_tx_verify_cycles`（默认 `70M`）拦截；该配置实际作用于 Reorg `readd_detached_tx`（`process.rs:891`）、`VerifyQueue` 远程大周期分道（`verify_queue.rs:230-232`）与 `process_orphan_tx`（`process.rs:602`）。
10. **【`WellKnownScriptsOnlyValidator` 内部细粒度错误码被吞噬】**
    - **源码依据**：`rpc/src/module/pool.rs:736-743,769-784` 定义了 `HashType` / `CodeHash` / `ArgsLen` / `ArgsSince` 四个细粒度错误，但 `validate_lock_script` 与 `validate_type_script` 通过 `.or_else` 串联至末尾 `validate_well_known_*_scripts`，导致无论哪种失败对外 `error.data` 永远退化为 `NotWellKnownLockScript` 或 `NotWellKnownTypeScript`；此外 `validate_dao`（L863-872）只要 `output.lock().args().len() == 28` 就强制按 multisig `since` 校验绝对 Epoch，未检查 `lock.code_hash` 是否真为 multisig。
11. **【协议层宽容细节：`Params` 多余位置参 & `"0x+0"` 正号】**
    - **源码依据**：同 `get_transaction`，`jsonrpc-utils-macros 0.3.0` 对含尾部 `Option` 的 `send_transaction` 静默忽略第 3+ 位置参数；`util/jsonrpc-types/src/uints.rs:76` 经 Rust `from_str_radix` 允许 `"0x+0"` 解析为 `0`。
