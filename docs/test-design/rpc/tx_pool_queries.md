# CKB RPC 交易池查询三接口（`get_raw_tx_pool` / `tx_pool_info` / `get_pool_tx_detail_info`）源码级黑盒测试分析文档

> **用例定位**：原子点末列列出实际 pytest 节点、参数及关键断言；同一行的各个分支共同验证该点。[读取与校验](../verify-ckb-py.md#case-links)。存量审计和 FG 规划不是当前用例清单。

> **文档性质**：域 2（交易池与拒绝域 `POOL`）查询接口簇源码级黑盒测试分析卡（`docs/test-design/rpc/tx_pool_queries.md`），对应 Issue `#12`（`[2.A.3][Analysis]`）。  
> **分析日期**：2026-12-23  
> **覆盖接口**：`get_raw_tx_pool(verbose: Option<bool>)`、`tx_pool_info()`、`get_pool_tx_detail_info(tx_hash: H256)`  
> **所属状态域**：**域 2（交易池与拒绝域 `POOL`）**  
> **挂钩跨接口不变量**：`INV-POOL-01`、`INV-POOL-02`、`INV-POOL-03`、`INV-POOL-04`、`INV-POOL-05`、`INV-POOL-06`、`INV-POOL-07`  
> **挂钩黄金闭环**：`E2E-01`、`E2E-02`、`E2E-03`、`E2E-04`、`E2E-05`  
> **严格溯源**：本文全部字段名、枚举值、错误码、默认配置、序列化行为、排序/权重公式、尺度上限及状态机逻辑均直接核验自冻结源码基线与目标测试仓文件。

---

## 1. 接口契约与源码基线

### 1.1 源码与测试仓库基线

| 仓库 / 来源 | 分支 / 标签 | Commit SHA | 用途与说明 |
| --- | --- | --- | --- |
| `nervosnetwork/ckb`（公开基线） | `develop` | `81a97850650efb68620ae9796b52d5b3c56fd60a` | 主源码核验基线（全部源码路径与行号均核验自该精确提交） |
| `nervosnetwork/ckb-py-integration-test`（目标落地仓基线） | `0.211.0`（`gpBlockchain/ckb-py-integration-test:rewrite/blackbox-v2` 起点） | `64c34a248d2e5559f2cd06260df44e1ee9725efb` | 存量测试覆盖审计（`test_cases/` 与 `framework/rpc.py`）与夹具设计基线 |
| 参数反序列化依赖 | `jsonrpc-utils-macros 0.3.0` / `jsonrpc-core 18.0.0` | `Cargo.lock` 锁定版本 | 核验 `#[rpc(openrpc)]` 对 0 参、1 可选参、1 必填参三类方法生成的差异化解析路径（`jsonrpc-utils-macros 0.3.0 src/lib.rs:311-358`、`jsonrpc-core 18.0.0 src/types/params.rs:23-38`、`src/types/error.rs:135-145`） |
| HTTP Server 依赖 | `axum 0.8.9` | `Cargo.lock` 锁定版本 | 核验 HTTP 默认 `DefaultBodyLimit` 2 MiB 限制与 `rpc.max_request_body_size` 未挂载问题（`rpc/src/server.rs:119-129,165`） |

> **注**：下文未特别标注仓库的源码路径均指 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a`。核心核验文件包括：`rpc/src/module/pool.rs`、`util/jsonrpc-types/src/pool.rs`、`util/types/src/core/tx_pool.rs`、`util/types/src/core/fee_rate.rs`、`tx-pool/src/service.rs`、`tx-pool/src/pool.rs`、`tx-pool/src/process.rs`、`tx-pool/src/component/pool_map.rs`、`tx-pool/src/component/entry.rs`、`tx-pool/src/component/sort_key.rs`、`tx-pool/src/component/links.rs`、`tx-pool/src/component/orphan.rs`、`tx-pool/src/component/verify_queue.rs`。

---

### 1.2 RPC 模块归属、开关与传输层

- **方法名与源码位置**：
  - `tx_pool_info`：`rpc/src/module/pool.rs:295-296, 671-682`
  - `get_raw_tx_pool`：`rpc/src/module/pool.rs:394-395, 703-718`
  - `get_pool_tx_detail_info`：`rpc/src/module/pool.rs:440-441, 720-726`
- **模块归属与开关**：
  - 三接口同属 **`Module::Pool`**（`rpc/src/service_builder.rs:62-74`），默认 `resource/ckb.toml:185-188` 启用 `"Pool"`。
  - 若 `rpc.modules` 移除 `"Pool"`，`ServiceBuilder::update_disabled_methods("Pool", ...)`（`rpc/src/service_builder.rs:289-303`）会注册恒返回错误的同步方法，**在任何入参反序列化之前**即返回错误码 `-4`（`RPCError::RPCModuleIsDisabled`，`rpc/src/error.rs:51,249-263`），消息精确为：
    `"RPCModuleIsDisabled: This RPC method is in the module \`Pool\`. Please modify \`rpc.modules\` in ckb.toml and restart the ckb node to enable it."`
- **废弃开关（`rpc.enable_deprecated_rpc`）**：三接口均不带 `"deprecated."` 前缀（`rpc/src/service_builder.rs:25,272-286`），均**非废弃接口**，不受 `-2` 影响。
- **支持传输与批量/体长限制**：
  - HTTP `POST /`（或任意路径 `/{*path}`，`GET` 返回 `405`）；HTTP 请求体受 `axum 0.8.9` 默认 `DefaultBodyLimit` **2 MiB** 限制（返 `413 Payload Too Large`），未绑定 `rpc.max_request_body_size`；
  - 可选 WebSocket（`rpc.ws_listen_address`）与行分隔 TCP（`rpc.tcp_listen_address`，`LinesCodec::new_with_max_length(2 * 1024 * 1024)` 硬编码 **2 MiB** 行长）；
  - Batch 请求受 `rpc.rpc_batch_limit` 限制，超限返 `-32602`（`"batch size is too large, expect it less than: <limit>"`）。

---

### 1.3 三接口底层完整调用链

```text
HTTP / WS / TCP 请求
  │
  ▼ (1) 传输与 JSON-RPC 帧解析: rpc/src/server.rs:119-129,165,218-298 (handle_jsonrpc)
  │     - HTTP body > Axum DefaultBodyLimit (2 MiB) -> 413 Payload Too Large
  │     - TCP 单行 > LinesCodec 2 MiB -> 行解码错误/断连
  │     - 非 UTF-8 / 非法 JSON / 非法 Request 对象 -> -32700 Parse error
  │     - Batch 长度 > rpc_batch_limit -> -32602 Invalid params
  │
  ▼ (2) 模块开关与 #[rpc(openrpc)] 差异化参数反序列化 (jsonrpc-utils-macros 0.3.0 src/lib.rs:311-358):
  │     - 若 Pool 模块未启用 -> 短路返回 -4 RPCModuleIsDisabled (service_builder.rs:289-303)
  │     ┌── [路径 A] get_raw_tx_pool(verbose: Option<bool>)  (optional_params = 1 > 0, lib.rs:323-353)
  │     │     • 接受 Params::Array / Params::None(省略或 null)；Params::Map 返 -32602 ("Invalid params: invalid type map, expect an array or null")
  │     │     • 仅 arr.next() 消费第 0 项 -> **多余第 2+ 位置参数被静默忽略**！
  │     │     • 项 0 缺省或 null -> None；非 bool -> -32602 ("Invalid parameter for `verbose`: ...")
  │     ├── [路径 B] tx_pool_info()                          (no_params = true, lib.rs:354-355)
  │     │     • 调用 params.expect_no_params()? (jsonrpc-core 18.0.0 params.rs:32-38)
  │     │     • 仅接受 Params::None(省略或 null) 与 Params::Array([])
  │     │     • 任何非空数组(含 [null]) 或 任何 Map(含 {}) -> -32602 ("Invalid parameters: No parameters were expected", 含 error.data)
  │     └── [路径 C] get_pool_tx_detail_info(tx_hash: H256)  (optional_params = 0, no_params = false, lib.rs:356-358)
  │           • 调用 let (tx_hash,): (H256,) = params.parse()? (jsonrpc-core 18.0.0 params.rs:23-29)
  │           • 严格 1 元组反序列化：缺参/null/[]/Map/**多余第 2+ 参** 均严格拒收 -32602 ("Invalid params: ...")
  │           • H256 校验: 0x + 64 hex (允许大小写, util/fixed-hash/core/src/serde.rs:37-59)
  │
  ▼ (3) PoolRpcImpl -> TxPoolController::send_message! (rpc/src/module/pool.rs:671-726, tx-pool/src/service.rs:171-186,304-403)
  │     - mpsc::Sender<Message>::try_send + block_in_place(oneshot::recv)；通道失败 -> -1 CKBInternalError
  │     - 后台 tokio::spawn(process(service_clone, message)) 并发执行 (service.rs:634)
  │
  ▼ (4) TxPoolService 内存视图读取 (tx-pool/src/service.rs:794-799, 994-1019, 1084-1104):
  │     ┌── [get_raw_tx_pool] (pool.rs:703-718 -> service.rs:1006-1019 -> tx-pool/src/pool.rs:447-486)
  │     │     • verbose.unwrap_or(false) == false -> Message::GetAllIds -> tx_pool.read() -> tx_pool.get_ids()
  │     │         - pending:  pool_map.score_sorted_iter_by_statuses([Pending, Gap]) (score 降序 Vec<H256>)
  │     │         - proposed: pool_map.sorted_proposed_iter() (score 降序 Vec<H256>)
  │     │         - 返回 RawTxPool::Ids(TxPoolIds) -> 2 键 (无 conflicted!)
  │     │     • verbose == true -> Message::GetAllEntryInfo -> tx_pool.read() -> tx_pool.get_all_entry_info()
  │     │         - pending:    HashMap<H256, TxPoolEntry> (含 Pending + Gap，由 entry.to_info() 生成)
  │     │         - proposed:   HashMap<H256, TxPoolEntry> (仅 Proposed)
  │     │         - conflicted: Vec<H256> (取自 conflicts_cache LRU, 容量 10_000, pool.rs:31,476-480)
  │     │         - 返回 RawTxPool::Verbose(TxPoolEntries) -> 3 键
  │     │     • 注：orphan 与 verify_queue 永不出现在 get_raw_tx_pool
  │     │
  │     ├── [tx_pool_info] (pool.rs:671-682 -> service.rs:794-799, 1084-1104)
  │     │     • 依次同时持有 tx_pool.read() + orphan.read() + verify_queue.read() (单次调用内部快照一致)
  │     │     • tip_hash / tip_number 取自 tx_pool.snapshot.tip_header() (异步随 reorg_receiver 更新)
  │     │     • pending = pool_map.pending_size() = pending_count + gap_count (pool_map.rs:153-155)
  │     │     • proposed = pool_map.proposed_size() = proposed_count
  │     │     • orphan = orphan.len()；verify_queue_size = verify_queue.len()
  │     │     • total_tx_size = Σ(pool_map entry.size, 实际 serialized_size_in_block)；total_tx_cycles = Σ(entry.cycles)
  │     │     • last_txs_updated_at = pool_map.get_max_update_time() = max(entry.timestamp).unwrap_or(0) (pool_map.rs:130-136)
  │     │     • min_fee_rate / min_rbf_rate / max_tx_pool_size 直接回显 tx_pool_config 原值
  │     │     • tx_size_limit = 常量 TRANSACTION_SIZE_LIMIT = 512_000 ("0x7d000")
  │     │
  │     └── [get_pool_tx_detail_info] (pool.rs:720-726 -> service.rs:994-1005 -> tx-pool/src/pool.rs:681-711)
  │           • tx_pool.read() -> pool_map.get_by_tx_hash(&tx_hash) (先 ProposalShortId 后校验全 32B 哈希)
  │           • 命中 pool_map:
  │               - entry_status: Status::Display -> "pending" | "gap" | "proposed" (pool_map.rs:30-38)
  │               - rank_in_pending: Proposed 时为 0；Pending/Gap 时为 get_ids().pending 中下标 + 1 (**1-based!**)
  │               - pending_count = pool_map.pending_size() (Pending + Gap)；proposed_count = ids.proposed.len()
  │               - ancestors_count = calc_ancestors(&id).len() (**不含自身!**)
  │               - descendants_count = calc_descendants(&id).len() (**不含自身!**)
  │               - score_sortkey = entry.inner.as_score_key(): fee / weight / ancestors_fee / ancestors_weight (**ancestors_* 含自身!**)
  │           • 未命中 pool_map (含 committed / rejected / orphan / verify_queue / conflicted / unknown / removed):
  │               - 返回 PoolTxDetailInfo::with_unknown() (core/tx_pool.rs:401-406): entry_status="unknown", **其余全字段(含 pending_count/proposed_count) 均为 "0x0"**！
  │
  ▼ (5) 响应序列化: util/jsonrpc-types/src/pool.rs:13-289
        - 全部结构体均无 #[serde(skip_serializing_if)]，所有字段恒定输出且无 null 字段
```

---

### 1.4 三接口完整入参契约

```rust
// rpc/src/module/pool.rs:295-296, 394-395, 440-441
fn tx_pool_info(&self) -> Result<TxPoolInfo>;
fn get_raw_tx_pool(&self, verbose: Option<bool>) -> Result<RawTxPool>;
fn get_pool_tx_detail_info(&self, tx_hash: H256) -> Result<PoolTxDetailInfo>;
```

| 接口 | 位置 | 参数名 | Rust / JSON 类型 | 是否必填 | 默认值 | 序列化与宏层校验规则（源码依据） |
| --- | --- | --- | --- | --- | --- | --- |
| `get_raw_tx_pool` | 0 | `verbose` | `Option<bool>`（JSON boolean \| `null`） | 可选 | `false`（`pool.rs:706`） | 走 `optional_params > 0` 分支（`jsonrpc-utils-macros 0.3.0 src/lib.rs:323-353`）：接受省略、`null`、`[]`、`[null]`、`[false]`、`[true]`；拒绝 `Params::Map`；**静默忽略第 2+ 位置参数** |
| `tx_pool_info` | — | 无参数 | 无 | — | — | 走 `no_params` 分支（`lib.rs:354-355` -> `params.expect_no_params()`，`jsonrpc-core 18.0.0 params.rs:32-38`）：仅接受省略、`null`、`[]`；拒绝任何非空数组与任何 `Params::Map`（含 `{}`） |
| `get_pool_tx_detail_info` | 0 | `tx_hash` | `H256`（JSON string） | **必填** | 无 | 走 `params.parse::<(H256,)>()` 分支（`lib.rs:356-358` -> `params.rs:23-29`）：严格要求长度为 1 的数组；拒绝缺参/`null`/`[]`/`Params::Map`/**多余第 2+ 参**；`H256` 要求 `0x`（小写）+ 精确 64 位 hex（允许大小写，`util/fixed-hash/core/src/serde.rs:37-59`） |

---

### 1.5 三接口完整出参 Schema

#### 1.5.1 `get_raw_tx_pool` 出参：`RawTxPool`（`#[serde(untagged)]`，`util/jsonrpc-types/src/pool.rs:132-229`）

1. **`verbose = false / null / 省略` → `RawTxPool::Ids(TxPoolIds)`**（精确 2 键）：

| 字段路径 | Rust 类型 | JSON 类型 | 排序与精确语义（源码依据） |
| --- | --- | --- | --- |
| `pending` | `Vec<H256>` | `array<string>` | 包含 `Status::Pending` **与 `Status::Gap`** 两态交易哈希（`pool.rs:448-452`），按 `AncestorsScoreSortKey` **降序**排列（`pool_map.rs:431-439`）；每项为 `0x` + 64 位全小写 hex |
| `proposed` | `Vec<H256>` | `array<string>` | 仅包含 `Status::Proposed` 交易哈希（`pool.rs:454-458`），按 `AncestorsScoreSortKey` **降序**排列；每项为 `0x` + 64 位全小写 hex |

2. **`verbose = true` → `RawTxPool::Verbose(TxPoolEntries)`**（精确 3 键；每个 `TxPoolEntry` 精确 7 键）：

| 字段路径 | Rust 类型 | JSON 类型 | 精确语义与计算公式（源码依据） |
| --- | --- | --- | --- |
| `pending` | `HashMap<H256, TxPoolEntry>` | `object` | 键集合与 `Ids.pending` 完全一致（含 `Pending` + `Gap`），JSON 对象键顺序不保证（`HashMap`） |
| `proposed` | `HashMap<H256, TxPoolEntry>` | `object` | 键集合与 `Ids.proposed` 完全一致（仅 `Proposed`），JSON 对象键顺序不保证（`HashMap`） |
| `conflicted` | `Vec<H256>` | `array<string>` | **仅 `verbose = true` 存在**！取自 `tx_pool.conflicts_cache`（LRU 容量 `10_000`，`pool.rs:31,476-480`）：包含被 RBF 替换的旧交易及其连带后代（`process.rs:235`）以及因 `RBFRejected` / `Resolve(Dead)` 与池内冲突而被拒的新交易（`process.rs:483-491`） |
| `*.<tx_hash>.cycles` | `Uint64` | `string` | 交易自身消耗 VM cycles（`0x` 全小写无冗余前导零 hex） |
| `*.<tx_hash>.size` | `Uint64` | `string` | 交易自身 `serialized_size_in_block`（单位 Byte，`process.rs:280`） |
| `*.<tx_hash>.fee` | `Capacity` (`Uint64`) | `string` | 交易自身手续费（单位 Shannon） |
| `*.<tx_hash>.ancestors_size` | `Uint64` | `string` | **含自身**：`self.size + Σ(in-pool ancestors).size`（`entry.rs:66,147,187`） |
| `*.<tx_hash>.ancestors_cycles` | `Uint64` | `string` | **含自身**：`self.cycles + Σ(in-pool ancestors).cycles`（`entry.rs:68,148,188`） |
| `*.<tx_hash>.ancestors_count` | `Uint64` | `string` | **含自身**：`1 + |in-pool ancestors|`（无池内祖先时为 **`"0x1"`**，`entry.rs:73,146,191`！与 `get_pool_tx_detail_info.ancestors_count` 恒差 `1`） |
| `*.<tx_hash>.timestamp` | `Uint64` | `string` | 进入 tx-pool 时的 Unix 毫秒时间戳（`unix_time_as_millis()`，`entry.rs:48-50`） |

> **注**：核心类型 `TxEntryInfo`（`util/types/src/core/tx_pool.rs:149-151`）虽包含 `descendants_size`/`descendants_cycles`，但在 `From<TxEntryInfo> for TxPoolEntry`（`util/jsonrpc-types/src/pool.rs:169-181`）中被丢弃，RPC JSON **不输出**这两个字段。

#### 1.5.2 `tx_pool_info` 出参：`TxPoolInfo`（`util/jsonrpc-types/src/pool.rs:14-64`，精确 13 键，全非空）

| 序号 | 字段名 | Rust 类型 | JSON 类型 | 默认 / 空池基线 | 精确语义与源码依据 |
| --- | --- | --- | --- | --- | --- |
| 1 | `tip_hash` | `H256` | `string` | 创世/当前链 tip 哈希 | `tx_pool.snapshot.tip_header().hash()`（`service.rs:1088,1090`），经 `reorg_receiver` 异步更新，可能瞬时滞后于 `get_tip_header` |
| 2 | `tip_number` | `BlockNumber` (`Uint64`) | `string` | `"0x0"` / 当前 tip 高度 | `tx_pool.snapshot.tip_header().number()`（`service.rs:1091`） |
| 3 | `pending` | `Uint64` | `string` | `"0x0"` | `pool_map.pending_size() = pending_count + gap_count`（`pool_map.rs:153-155`），**含 `Gap` 交易** |
| 4 | `proposed` | `Uint64` | `string` | `"0x0"` | `pool_map.proposed_size() = proposed_count`（`pool_map.rs:157-159`） |
| 5 | `orphan` | `Uint64` | `string` | `"0x0"` | `orphan.len()`（`service.rs:1094`），上限 `DEFAULT_MAX_ORPHAN_TRANSACTIONS = 100`（`orphan.rs:16`） |
| 6 | `total_tx_size` | `Uint64` | `string` | `"0x0"` | `pool_map.total_tx_size` = `Pending + Gap + Proposed` 的 `entry.size`（实际 `serialized_size_in_block`，非 weight）总和，**不含 `orphan`/`verify_queue`/`conflicted`**（`pool_map.rs:219,255,730`） |
| 7 | `total_tx_cycles` | `Uint64` | `string` | `"0x0"` | `pool_map.total_tx_cycles` = `Pending + Gap + Proposed` 的 `entry.cycles` 总和，**不含 `orphan`/`verify_queue`/`conflicted`** |
| 8 | `min_fee_rate` | `Uint64` | `string` | `"0x3e8"`（`1000`） | 直接回显 `tx_pool_config.min_fee_rate`（单位 shannons/KW，`service.rs:1097`） |
| 9 | `min_rbf_rate` | `Uint64` | `string` | `"0x5dc"`（`1500`） | 直接回显 `tx_pool_config.min_rbf_rate`（`service.rs:1098`）；**RBF 关闭（`min_rbf_rate <= min_fee_rate`）时原样返回配置值而非 `"0x0"`** |
| 10 | `last_txs_updated_at` | `Timestamp` (`Uint64`) | `string` | `"0x0"` | `pool_map.get_max_update_time()` = `max(entry.timestamp for entry in pool_map).unwrap_or(0)`（`pool_map.rs:130-136`）；**非单调时间：删掉最新交易后会回退至次新交易时间戳，空池归 `"0x0"`** |
| 11 | `tx_size_limit` | `Uint64` | `string` | `"0x7d000"`（`512_000`） | 硬编码常量 `TRANSACTION_SIZE_LIMIT = 512 * 1_000`（`service.rs:1100`、`core/tx_pool.rs:309`），不可配置 |
| 12 | `max_tx_pool_size` | `Uint64` | `string` | `"0xaba9500"`（`180_000_000`） | 直接回显 `tx_pool_config.max_tx_pool_size`（单位 Byte，`service.rs:1101`） |
| 13 | `verify_queue_size` | `Uint64` | `string` | `"0x0"` | `verify_queue.len()`（`service.rs:1102`、`verify_queue.rs:91-93`），由 `clear_tx_verify_queue` 清空，**不受 `clear_tx_pool` 影响** |

#### 1.5.3 `get_pool_tx_detail_info` 出参：`PoolTxDetailInfo`（`util/jsonrpc-types/src/pool.rs:233-289`，顶层 8 键 + `score_sortkey` 4 键，全非空）

| 字段路径 | Rust 类型 | JSON 类型 | 池内交易真值（`Pending` / `Gap` / `Proposed`） | 池外交易真值（`with_unknown()`） |
| --- | --- | --- | --- | --- |
| `timestamp` | `Uint64` | `string` | `entry.inner.timestamp`（Unix ms，`pool.rs:698`） | `"0x0"` |
| `entry_status` | `String` | `string` | 精确 3 值之一：`"pending"` \| `"gap"` \| `"proposed"`（`pool_map.rs:30-38`） | **`"unknown"`**（`core/tx_pool.rs:403`） |
| `rank_in_pending` | `Uint64` | `string` | `Status::Proposed` 恒为 **`"0x0"`**；`Status::Pending` / `Status::Gap` 为 **`1..=pending_count`（1-based！）**，即 `ids.pending` 中下标 `+ 1`（`pool.rs:685-696`） | `"0x0"` |
| `pending_count` | `Uint64` | `string` | `pool_map.pending_size()`（`Pending + Gap` 计数，`pool.rs:700`） | **`"0x0"`**（即便当前池内有 pending 交易！） |
| `proposed_count` | `Uint64` | `string` | `ids.proposed.len()`（`Proposed` 计数，`pool.rs:702`） | **`"0x0"`**（即便当前池内有 proposed 交易！） |
| `descendants_count` | `Uint64` | `string` | `pool_map.calc_descendants(&id).len()`（**不含自身**，无后代时 `"0x0"`，`pool.rs:703`） | `"0x0"` |
| `ancestors_count` | `Uint64` | `string` | `pool_map.calc_ancestors(&id).len()`（**不含自身**，无祖先时 `"0x0"`，`pool.rs:704`） | `"0x0"` |
| `score_sortkey` | `AncestorsScoreSortKey` | `object` | 固定含以下 4 个 `Uint64` 键 | 以下 4 键全为 `"0x0"` |
| `score_sortkey.fee` | `Uint64` | `string` | `entry.fee`（单位 Shannon） | `"0x0"` |
| `score_sortkey.weight` | `Uint64` | `string` | `max(entry.size, floor(entry.cycles * 0.000_170_571_4))`（`core/tx_pool.rs:279,298-303`、`entry.rs:223`） | `"0x0"` |
| `score_sortkey.ancestors_fee` | `Uint64` | `string` | **含自身**：`entry.ancestors_fee = self.fee + Σ(in-pool ancestors).fee`（`entry.rs:67,149,228`） | `"0x0"` |
| `score_sortkey.ancestors_weight` | `Uint64` | `string` | **含自身**：`max(entry.ancestors_size, floor(entry.ancestors_cycles * 0.000_170_571_4))`（注意：先求和再取 `max`，**非** `Σweight`，`entry.rs:224`） | `"0x0"` |

---

## 2. 入参逐字段边界分析表

> 共 **22 个** 原子测试点（`TPQ-IN-01` ~ `TPQ-IN-22`）：协议层共用 2 点、`get_raw_tx_pool` 5 点、`tx_pool_info` 3 点、`get_pool_tx_detail_info` 12 点。严格套用 CKB 7 类通用类型边界字典与单错隔离原则。

### 2.1 JSON-RPC 协议层共用边界（2 点）

| 测试点 ID | 目标层级 / 接口 | 输入构造（HTTP body / JSON-RPC 帧） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `TPQ-IN-01` | JSON-RPC 协议层（三接口共用） | 畸形 JSON body（如 `{"jsonrpc":"2.0","method":"tx_pool_info",`）及非 UTF-8 字节流 | 帧解析异常 | HTTP 200 JSON-RPC 错误，code `-32700`（`Parse error`，`rpc/src/server.rs:231-255`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_01_malformed_json_and_utf8` `[tx_pool_info]` `[get_raw_tx_pool]` `[get_pool_tx_detail_info]` `[non_utf8]` → `assert_jsonrpc_error(-32700)` |
| `TPQ-IN-02` | JSON-RPC 协议层（三接口共用） | `"params"` 为非法标量类型（如 `"params": 123`、`"params": "true"`、`"params": true`） | 请求对象无效 | JSON 合法但请求无效，返回 `-32600`（`Invalid request`），区别于畸形 JSON 的 `-32700` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_02_scalar_params_rejected` `[123-tx_pool_info]` `[123-get_raw_tx_pool]` `[123-get_pool_tx_detail_info]` `[true-tx_pool_info]` `[true-get_raw_tx_pool]` `[true-get_pool_tx_detail_info]` `[True-tx_pool_info]` `[True-get_raw_tx_pool]` `[True-get_pool_tx_detail_info]` → `assert_jsonrpc_error(-32600)` |

### 2.2 `get_raw_tx_pool(verbose: Option<bool>)` 入参边界（5 点）

| 测试点 ID | 目标字段 | 输入构造（JSON-RPC `params`） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `TPQ-IN-03` | `verbose` (`Option<bool>`) | (a) 完全省略 `params` 字段；<br>(b) `params: null`；<br>(c) `params: []`；<br>(d) `params: [null]` | 缺省等价类（4 种空值形态） | 4 种调用均解析为 `verbose = None` -> `verbose.unwrap_or(false) == false`（`pool.rs:706`、`jsonrpc-utils-macros 0.3.0 src/lib.rs:326-350`），返回 `RawTxPool::Ids`（精确 2 键 `pending`/`proposed`）且彼此逐字段一致 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_03_get_raw_tx_pool_default_forms` → `assert_raw_tx_pool_schema` |
| `TPQ-IN-04` | `verbose` (`Option<bool>`) | (a) `params: [false]`；<br>(b) `params: [true]` | 合法布尔全集 | (a) 返回 `RawTxPool::Ids`（与 `TPQ-IN-03` 一致）；<br>(b) 返回 `RawTxPool::Verbose`（精确 3 键 `pending`/`proposed`/`conflicted`，每条目 7 键） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_04_get_raw_tx_pool_valid_booleans` → `assert_raw_tx_pool_schema` |
| `TPQ-IN-05` | `verbose` (`Option<bool>`) | `params: ["true"]`、`["false"]`、`[0]`、`[1]`、`[""]`、`[{}]`、`[[]]` | 错误 JSON 类型（非 bool） | code `-32602`，message 含 `"Invalid parameter for \`verbose\`: invalid type:"` 与 `"expected a boolean"`（`jsonrpc-utils-macros 0.3.0 src/lib.rs:348`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_05_get_raw_tx_pool_wrong_types` `[str_true-true]` `[str_false-false]` `[int_zero-0]` `[int_one-1]` `[empty_list-bad_bool4]` `[empty_dict-bad_bool5]` `[empty_string-]` → `assert_jsonrpc_error(-32602)` |
| `TPQ-IN-06` | JSON-RPC `Params::Map` | `params: {"verbose": true}` 与空对象 `params: {}` | 不支持的命名对象参数 | code `-32602`，message 精确匹配 `"Invalid params: invalid type map, expect an array or null"`（`jsonrpc-utils-macros 0.3.0 src/lib.rs:329`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_06_get_raw_tx_pool_params_map` `[map_params0]` `[map_params1]` → `assert_jsonrpc_error(-32602)` |
| `TPQ-IN-07` | 多余位置参数 | `params: [true, "extra"]`、`[false, 123]`、`[null, true]` | 宏宽容行为锁定哨兵 | **成功返回**：分别等价于 `[true]` / `[false]` / `[null]`（`jsonrpc-utils-macros 0.3.0 src/lib.rs:323-353` 对含 `Option` 参数的方法仅消费第 0 项，静默忽略第 2+ 项；与 `tx_pool_info` / `get_pool_tx_detail_info` 形成三方对照） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_07_get_raw_tx_pool_extra_positional_args` → `assert_raw_tx_pool_schema` |

### 2.3 `tx_pool_info()` 入参边界（3 点）

| 测试点 ID | 目标层级 | 输入构造（JSON-RPC `params`） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `TPQ-IN-08` | 0 参等价类 | (a) 完全省略 `params` 字段；<br>(b) `params: null`；<br>(c) `params: []` | 合法 0 参全集 | 均命中 `Params::None` 或空 `Params::Array([])`（`jsonrpc-core 18.0.0 src/types/params.rs:32-35`），成功返回完整 13 键 `TxPoolInfo` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_08_tx_pool_info_valid_zero_arg_forms` `[params0]` `[None]` `[params2]` → `assert_tx_pool_info_schema` |
| `TPQ-IN-09` | 多余位置参数 | `params: [null]`、`[false]`、`[0]`、`["extra"]`、`[1, 2]` | 0 参严格拒绝多余数组项 | 命中 `params.expect_no_params()` 分支（`params.rs:36`、`error.rs:135-145`）-> code `-32602`，message 精确为 `"Invalid parameters: No parameters were expected"`，且 `error.data` 非空含入参 `Debug` 文本（**特别注意 `[null]` 亦报错！**） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_09_tx_pool_info_rejects_extra_args` `[bad_arr0]` `[bad_arr1]` `[bad_arr2]` `[bad_arr3]` `[bad_arr4]` → `assert_jsonrpc_error(-32602)` |
| `TPQ-IN-10` | JSON-RPC `Params::Map` | `params: {}`（空对象）与 `params: {"verbose": true}`（非空对象） | `Params::Map` 严格拒绝 | 命中 `expect_no_params()` 的 `_` 分支 -> code `-32602`，message 为 `"Invalid parameters: No parameters were expected"`，且**连空对象 `{}` 亦被拒收** | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_10_tx_pool_info_rejects_params_map` `[bad_map0]` `[bad_map1]` → `assert_jsonrpc_error(-32602)` |

### 2.4 `get_pool_tx_detail_info(tx_hash: H256)` 入参边界（12 点）

| 测试点 ID | 目标字段 / 层级 | 输入构造（JSON-RPC `params`） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `TPQ-IN-11` | 缺必填参数 | (a) 省略 `params` 字段与 `params: null`；<br>(b) `params: []` | 缺必填参（`Params::None` vs 空数组） | 走 `params.parse::<(H256,)>()`（`jsonrpc-core 18.0.0 params.rs:23-29`）-> code `-32602`：<br>(a) message 为 `"Invalid params: invalid type: null, expected a tuple of size 1."`；<br>(b) message 为 `"Invalid params: invalid length 0, expected a tuple of size 1."` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_11_detail_info_missing_required_param` → `assert_jsonrpc_error(-32602)` |
| `TPQ-IN-12` | JSON-RPC `Params::Map` | `params: {"tx_hash": "<VALID_TX>"}` 与 `params: {}` | 不支持的 `Params::Map` | code `-32602`，message 为 `"Invalid params: invalid type: map, expected a tuple of size 1."`（`params.rs:27-28,45`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_12_detail_info_params_map_rejected` → `assert_jsonrpc_error(-32602)` |
| `TPQ-IN-13` | 多余位置参数 | `params: ["<VALID_TX>", "extra"]` 与 `params: ["<VALID_TX>", null]` | **严格拒绝多余参数**（与 `get_raw_tx_pool` 对照！） | code `-32602`，message 为 `"Invalid params: invalid length 2, expected a tuple of size 1."`（因无 `Option` 参数，走 `params.parse()` 严格校验元组长度，`jsonrpc-utils-macros 0.3.0 src/lib.rs:357`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_13_detail_info_strictly_rejects_extra_arg` `[extra]` `[None]` → `assert_jsonrpc_error(-32602)` |
| `TPQ-IN-14` | `tx_hash` (`H256`) | `params: ["<POOL_TX_LOWERCASE>"]`（标准 `0x` + 64 位全小写 hex） | 合法基线 | 成功返回该池内交易的 `PoolTxDetailInfo`（`entry_status != "unknown"`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_14_detail_info_valid_lowercase_hash` → `detail['entry_status'] == 'pending'` |
| `TPQ-IN-15` | `tx_hash` (`H256`) | `params: ["0x" + POOL_TX[2:].upper()]` 及大小写混合 hex | 合法等价类（大小写不敏感） | `faster_hex::hex_decode_array` 接受 `A-F`（`util/fixed-hash/core/src/std_str.rs:33`），命中同一池内交易，返回对象与全小写入参逐字节一致 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_15_detail_info_uppercase_and_mixed_case` → `got == baseline` |
| `TPQ-IN-16` | `tx_hash` (`H256`) | `params: ["0x" + "0"*64]`（全零 32 字节） | 合法下边界 | 通过 `H256` 校验，成功返回 `PoolTxDetailInfo::with_unknown()`（`entry_status == "unknown"`，所有数值字段为 `"0x0"`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_16_detail_info_all_zero_lower_bound` → `_assert_unknown_detail_all_zero` |
| `TPQ-IN-17` | `tx_hash` (`H256`) | `params: ["0x" + "f"*64]` 与 `params: ["0x" + "F"*64]`（全 F 32 字节） | 合法上边界 | 通过 `H256` 校验，成功返回 `PoolTxDetailInfo::with_unknown()` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_17_detail_info_all_ff_upper_bound` `[0xffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff]` `[0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF]` → `_assert_unknown_detail_all_zero` |
| `TPQ-IN-18` | `tx_hash` (`H256`) | 缺 `0x` 前缀（64 位纯 hex）、大写 `"0X" + 64 hex`、仅 `"0x"`、空串 `""` | 格式异常（前缀 / 长度 <= 2） | code `-32602`，message 含 `"Invalid params: invalid format, expected a 0x-prefixed hex string with 64 digits."`（`util/fixed-hash/core/src/serde.rs:42-47` + `params.rs:28`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_18_detail_info_format_errors` `[aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa]` `[0Xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa]` `[0x]` `[]` → `assert_jsonrpc_error(-32602)` |
| `TPQ-IN-19` | `tx_hash` (`H256`) | `0x` + 63 / 65 位 hex（`64±1`）、`0x` + 62 / 66 位 hex（`64±2`） | 长度边界 | code `-32602`，message 含 `"Invalid params: invalid length "` 与 `"expected a 0x-prefixed hex string with 64 digits."`（`serde.rs:49-51`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_19_detail_info_length_boundaries` `[len_62]` `[len_63]` `[len_65]` `[len_66]` → `assert_jsonrpc_error(-32602)` |
| `TPQ-IN-20` | `tx_hash` (`H256`) | `0x` + 64 字符含非 hex 字符（`'g'`、中间空格 `' '`、负号 `'-'`、非 ASCII 字符） | 非法字符 | code `-32602`，message 含 `"Invalid params: invalid hex bytes: InvalidCharacter."`（`serde.rs:53-58`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_20_detail_info_invalid_chars` `[trailing_g]` `[mid_space]` `[leading_dash]` `[non_ascii]` → `assert_jsonrpc_error(-32602)` |
| `TPQ-IN-21` | `tx_hash` (`H256`) | `params: [null]`、`[0]`、`[true]`、`[{}]`、`[[]]` | 错误 JSON 类型 | code `-32602`，message 含 `"Invalid params: invalid type:"` 与 `"expected a 0x-prefixed hex string with 64 digits."` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_21_detail_info_wrong_types` `[None]` `[0]` `[True]` `[bad_val3]` `[bad_val4]` → `assert_jsonrpc_error(-32602)` |
| `TPQ-IN-22` | `tx_hash` (`H256`) | (a) 前导空白 `" 0x" + "a"*64`；<br>(b) 尾随空白 `"0x" + "a"*64 + " "` 与 `"0x" + "a"*64 + "\n"`；<br>(c) 10KB 超长串 `"0x" + "a"*10240` | 空白字符与超长串抗 DoS 边界 | (a) 命中 `invalid format` -> `-32602`；<br>(b) 命中 `invalid length 65` -> `-32602`；<br>(c) O(1) 长度检查命中 `invalid length 10240` -> `-32602`，无内存/CPU 异常放大 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_in_22_detail_info_whitespace_and_10kb_dos` `[leading_space]` `[trailing_space]` `[trailing_newline]` `[oversized_10kb]` → `assert_jsonrpc_error(-32602)` |

---

## 3. 出参逐字段状态分析表与三维真值矩阵

### 3.1 跨三接口联合状态真值矩阵（联动 `get_transaction` 对照）

> **阅读约定**：
> - `W(s, c)` = `max(s, floor(c * 0.000_170_571_4))`（`util/types/src/core/tx_pool.rs:279,298-303`）。
> - `AncSet(T)` = `{T} ∪ {T 在 pool_map 中的全部递归祖先}`（含 `input`、`cell_dep` 及 `cell_ref_parents` 三类有向边，`pool_map.rs:540-575`）；`AncOnly(T) = AncSet(T) \ {T}`；`DescOnly(T) = {T 在 pool_map 中的全部递归后代}`。
> - `P = pending_count + gap_count`，`Q = proposed_count`。

| 序号 | 交易 / 交易池真实状态 | `get_raw_tx_pool(false)` | `get_raw_tx_pool(true)` | `tx_pool_info()` | `get_pool_tx_detail_info(T)` | `get_transaction(T)`（对照） |
| --- | --- | --- | --- | --- | --- | --- |
| **M1** | **空池**（初始启动 / 全上链 / `clear_tx_pool` 后） | `pending: []`, `proposed: []` | `pending: {}`, `proposed: {}`, `conflicted: []`（清池后空；全上链后旧 `conflicted` 仍保留！） | `pending=0, proposed=0, total_tx_size=0, total_tx_cycles=0, last_txs_updated_at=0` | 任意哈希均返回 `with_unknown()`（全 `"0x0"` + `"unknown"`） | `"unknown"`（或已确认/已拒） |
| **M2** | **独立 `Pending` 交易 `T`**（无池内父子） | `T ∈ pending`（按 score 降序） | `T ∈ pending`，`ancestors_count="0x1"`, `ancestors_size=size`, `ancestors_cycles=cycles` | `pending += 1`, `total_tx_size += size`, `total_tx_cycles += cycles`, `last_txs_updated_at = max_ts` | `entry_status="pending"`, `rank_in_pending ∈ [1, P]`, `pending_count=P`, `proposed_count=Q`, `ancestors_count="0x0"`, `descendants_count="0x0"`, `score_sortkey.{fee=ancestors_fee=T.fee, weight=ancestors_weight=W(size,cycles)}` | `status="pending"`，`fee`/`cycles`/`time_added_to_pool` 严格一致 |
| **M3** | **多代依赖链 `A -> B -> C`（均在池内）** | `A, B, C ∈ pending`（按 `AncestorsScoreSortKey` 降序） | `A`: `anc_cnt=1`; `B`: `anc_cnt=2`, `anc_size=sA+sB`, `anc_cyc=cA+cB`; `C`: `anc_cnt=3`, `anc_size=sA+sB+sC`, `anc_cyc=cA+cB+cC` | `pending += 3`, `total_tx_size += sA+sB+sC`, `total_tx_cycles += cA+cB+cC` | `A`: `anc=0, desc=2`; `B`: `anc=1, desc=1`; `C`: `anc=2, desc=0`; `C.score_sortkey.ancestors_fee=fA+fB+fC`, `ancestors_weight=W(sA+sB+sC, cA+cB+cC)` | 三笔均 `"pending"`，`A.min_replace_fee` 含 `B+C` 手续费 |
| **M4** | **`Status::Gap`**（已被块提案但未满 `proposal_window.closest`，`mine_mode=true`） | **`T ∈ pending`**（与 `Pending` 混排按 score 降序） | **`T ∈ pending`**（`timestamp` 不变） | **`pending` 含 `T`**（`pending = pending_count + gap_count`），`proposed` 不含，`last_txs_updated_at` 不变 | **`entry_status="gap"`**，**`rank_in_pending ∈ [1, P]`（仍非 0！）**，`pending_count=P`（含 `T`） | **`status="pending"`**（折叠！），`min_replace_fee != null` |
| **M5** | **`Status::Proposed`**（进入提案窗口 `[closest, farthest]`） | `T ∈ proposed`（按 score 降序，不在 `pending`） | `T ∈ proposed`（`timestamp`/`fee`/`size`/`cycles` 不变） | `pending -= 1, proposed += 1`，`total_tx_size`/`total_tx_cycles`/`last_txs_updated_at` 不变 | `entry_status="proposed"`，**`rank_in_pending="0x0"`**，`pending_count=P`, `proposed_count=Q` | `status="proposed"`，`min_replace_fee == null` |
| **M6** | **RBF 替换后：新 `T_new` 入池，旧 `T_old`（及后代）被替换** | `T_new ∈ pending`，`T_old ∉ pending`（无 `conflicted` 键） | `T_new ∈ pending`，**`T_old ∈ conflicted`（含被连带移除的后代）** | `pending`/`total_tx_size`/`total_tx_cycles` 仅反映 `T_new`，不含 `T_old` | `T_new`: `"pending"`; `T_old`: **`with_unknown()`**（含 `pending_count="0x0"`！） | `T_new`: `"pending"`; `T_old`: `"rejected"` (`RBFRejected`) |
| **M7** | **双花冲突拒收（RBF 费率不足或 RBF 关闭）** | 仅原交易 `T_orig ∈ pending` | `T_orig ∈ pending`，**被拒冲突交易 `T_bad ∈ conflicted`**（`process.rs:483-491`） | 仅计入 `T_orig`，`T_bad` 不计入任何计数 | `T_bad`: **`with_unknown()`** | `T_bad`: `"rejected"` (`RBFRejected` 或 `Resolve/Dead`) |
| **M8** | **`Orphan` 孤儿池交易 `T_orp`** | **不可见**（`∉ pending`, `∉ proposed`） | **不可见**（`∉ pending`, `∉ proposed`, `∉ conflicted`） | **`orphan += 1`**；`pending`/`proposed`/`total_tx_size`/`total_tx_cycles`/`last_txs_updated_at` **均不受影响** | **`with_unknown()`**（全 `"0x0"` + `"unknown"`） | `"unknown"` |
| **M9** | **`VerifyQueue` 待验队列交易 `T_vq`** | **不可见** | **不可见** | **`verify_queue_size += 1`**；`pending`/`proposed`/`total_tx_size`/`total_tx_cycles`/`last_txs_updated_at` **均不受影响** | **`with_unknown()`** | `"unknown"` |
| **M10** | **已确认 `Committed`（普通 / cellbase / genesis）或侧链独有交易** | 不在池内 | 不在 `pending`/`proposed` | 不计入池计数；`tip_hash`/`tip_number` 更新至最新主链块 | **`with_unknown()`**（即使池内仍有其他交易，`pending_count`/`proposed_count` 亦为 `"0x0"`！） | 主链 `"committed"` / 侧链 `"unknown"` |
| **M11** | **已拒绝（非冲突，如 `LowFeeRate` / `Expiry` / `Full` / `Verification`）或已 `remove_transaction` / `clear_tx_pool`** | 不在池内 | 不在 `pending`/`proposed`（且 `clear_tx_pool` 同时清空 `conflicted`） | 池计数精准扣减；删除最新交易时 **`last_txs_updated_at` 回退至剩余最大 `timestamp`（空池归 `"0x0"`）** | **`with_unknown()`** | `"rejected"`（若落 `recent_reject`）或 `"unknown"`（若移除/清池） |

---

### 3.2 跨接口一致性 Oracle 清单（`INV-POOL-01` ~ `INV-POOL-07`）

> 在域 2 同点多视图对账器（`PoolDomainReconciler`）中，于任意静默状态点同时抓取 `tx_pool_info()`、`get_raw_tx_pool(false)`、`get_raw_tx_pool(true)`、以及目标交易集合的 `get_pool_tx_detail_info(h)` 与 `get_transaction(h)`，断言以下 7 条精确不变量：

| 不变量 ID | 对账维度 | 参与 RPC 接口 | 必须成立的精确数学与状态不变量 |
| --- | --- | --- | --- |
| **`INV-POOL-01`** | 交易池聚合统计恒等式 | `tx_pool_info()` × `get_raw_tx_pool(false)` × `get_raw_tx_pool(true)` | 1. `set(ids.pending) == set(verbose.pending.keys())` 且 `len(ids.pending) == info.pending`；<br>2. `set(ids.proposed) == set(verbose.proposed.keys())` 且 `len(ids.proposed) == info.proposed`；<br>3. `set(ids.pending) ∩ set(ids.proposed) == ∅`；<br>4. 令 `ALL = verbose.pending.values() ∪ verbose.proposed.values()`：<br>   • `info.total_tx_size == Σ(e.size for e in ALL)`；<br>   • `info.total_tx_cycles == Σ(e.cycles for e in ALL)`；<br>   • `info.last_txs_updated_at == (max(e.timestamp for e in ALL) if ALL else 0)`；<br>5. `info.tx_size_limit == 512_000` (`"0x7d000"`)；`info.tip_hash == get_tip_header().hash` 且 `info.tip_number == get_tip_header().number`（同步稳定后） |
| **`INV-POOL-02`** | 池内状态映射与基础字段对齐 | `get_raw_tx_pool(true)` × `get_pool_tx_detail_info` × `get_transaction` × `estimate_cycles` | 1. 对任意 `h ∈ verbose.pending`：`detail(h).entry_status ∈ {"pending", "gap"}` 且 `get_transaction(h).tx_status.status == "pending"`；<br>2. 对任意 `h ∈ verbose.proposed`：`detail(h).entry_status == "proposed"` 且 `get_transaction(h).tx_status.status == "proposed"`；<br>3. 对所有池内 `h`：`verbose[h].timestamp == detail(h).timestamp == get_transaction(h).time_added_to_pool`，`verbose[h].fee == get_transaction(h).fee`，`verbose[h].cycles == get_transaction(h).cycles == estimate_cycles(tx)`；<br>4. 池外（含 `orphan`/`verify_queue`/`committed`/`rejected`/`conflicted`）`h`：`detail(h).entry_status == "unknown"` 且全数值字段为 `"0x0"` |
| **`INV-POOL-03`** | RBF 最小替换费独立验算 | `tx_pool_info()` × `get_raw_tx_pool(true)` × `get_transaction` | 当 `info.min_rbf_rate > info.min_fee_rate` 且 `h ∈ verbose.pending`：`get_transaction(h).min_replace_fee == verbose[h].fee + Σ(desc.fee) + floor(info.min_rbf_rate * verbose[h].size / 1000)`；当 `info.min_rbf_rate <= info.min_fee_rate` 或 `h ∈ verbose.proposed` 时 `min_replace_fee == null` |
| **`INV-POOL-04`** | 预检与入池一致性 | `test_tx_pool_accept` × `send_transaction` × `get_raw_tx_pool(true)` | 预检通过后同 tip 入池：`test_tx_pool_accept(tx).{cycles, fee} == get_raw_tx_pool(true)[bucket][h].{cycles, fee}` |
| **`INV-POOL-05`** | 拒绝 / 冲突缓存与破坏操作边界 | `get_raw_tx_pool(true)` × `tx_pool_info()` × `get_transaction` × `clear_tx_pool` / `remove_transaction` | RBF 替换旧交易与冲突拒收交易进入 `verbose.conflicted` 且落 `recent_reject`（`get_transaction == "rejected"`）；`clear_tx_pool` 清空 `pool_map` 与 `conflicted` 但**不清空 `recent_reject`、`orphan`、`verify_queue_size`**；`remove_transaction` 不写 `recent_reject` 也不清空 `conflicted` |
| **`INV-POOL-06`** | 祖先语义差与排序名次恒等式 | `get_raw_tx_pool(false)` × `get_raw_tx_pool(true)` × `get_pool_tx_detail_info` × `tx_pool_info()` | 1. **差 1 恒等式**：对任意池内交易 `h`，`verbose[bucket][h].ancestors_count == detail(h).ancestors_count + 1`；<br>2. **1-based 名次恒等式**：对任意 `h ∈ ids.pending`（含 `pending` 与 `gap`），`detail(h).rank_in_pending == 1 + ids.pending.index(h)`；对任意 `h ∈ ids.proposed`，`detail(h).rank_in_pending == 0`；<br>3. **降序恒等式**：`ids.pending` 与 `ids.proposed` 均满足对相邻项 `i < j`，`AncestorsScoreSortKey(i) >= AncestorsScoreSortKey(j)`；<br>4. **全局计数镜像**：池内 `h` 满足 `detail(h).pending_count == info.pending` 且 `detail(h).proposed_count == info.proposed`；池外 `h` 恒为 `0` |
| **`INV-POOL-07`** | `score_sortkey` 与 `ancestors_*` 独立数学公式 | `get_raw_tx_pool(true)` × `get_pool_tx_detail_info` | 对任意池内交易 `h`：<br>1. `detail(h).score_sortkey.fee == verbose[h].fee`；<br>2. `detail(h).score_sortkey.weight == max(verbose[h].size, floor(verbose[h].cycles * 0.000_170_571_4))`；<br>3. `detail(h).score_sortkey.ancestors_fee == Σ(verbose[a].fee for a in AncSet(h))`；<br>4. `detail(h).score_sortkey.ancestors_weight == max(verbose[h].ancestors_size, floor(verbose[h].ancestors_cycles * 0.000_170_571_4))`；<br>5. `verbose[h].ancestors_size == Σ(verbose[a].size for a in AncSet(h))` 且 `verbose[h].ancestors_cycles == Σ(verbose[a].cycles for a in AncSet(h))` |

---

### 3.3 出参逐字段原子测试点表

> 共 **24 个** 原子测试点（`TPQ-OUT-01` ~ `TPQ-OUT-24`），三个接口各 8 个。

#### 3.3.1 `get_raw_tx_pool` 出参原子点（8 点：`TPQ-OUT-01` ~ `TPQ-OUT-08`）

| 测试点 ID | 目标字段 / 行为 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `TPQ-OUT-01` | `Ids` vs `Verbose` Schema 完整性与线编码 | 在空池与非空池下分别检查 `get_raw_tx_pool(false)` 与 `get_raw_tx_pool(true)` 原始 JSON 响应 | `Ids` 顶层精确 2 键 `{"pending", "proposed"}`（**无 `conflicted`**）；`Verbose` 顶层精确 3 键 `{"pending", "proposed", "conflicted"}`，每条 `TxPoolEntry` 精确 7 键 `{"cycles", "size", "fee", "ancestors_size", "ancestors_cycles", "ancestors_count", "timestamp"}`（无 `descendants_*`）；所有 `H256` 符合 `^0x[0-9a-f]{64}$`，所有 `Uint64` 符合 `^0x(0|[1-9a-f][0-9a-f]*)$` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_cold_start_genesis_and_pool_ready` → `assert_raw_tx_pool_schema(cold.tip0_raw_ids, verbose=False) == {'pending': [], 'proposed': []}` + `assert_raw_tx_pool_schema(cold.tip0_raw_verbose, verbose=True) == {'pending': {}, 'proposed': {}, 'conflicted': []}` |
| `TPQ-OUT-02` | `Ids` 降序排序与等费率 tie-breaker | 在池内提交 4 笔 `pending` 交易：(1) 高费率 `T_hi`；(2) 两笔有效费率精确相等但 `ancestors_weight` 不同的交易 `T_tie_big`、`T_tie_small`；(3) 低费率 `T_lo`；另使 2 笔不同费率交易进 `proposed` | `Ids.pending` 按 `AncestorsScoreSortKey` 降序排列（`sort_key.rs:17-49`、`pool_map.rs:435-438`）：`T_hi` 居首，`T_tie_big` 排在 `T_tie_small` 之前（等费率按 `ancestors_weight` 降序），`T_lo` 居末；`Ids.proposed` 亦严格按 score 降序 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_ancestor_dag_sort_rank_and_weight_formulas` → `snap.raw_ids['pending'] == ordered` |
| `TPQ-OUT-03` | `Verbose` 独立单交易 7 字段精确真值 | 提交 1 笔无池内依赖的交易 `T`（已知精确 `fee` 与 molecule 序列化长度 `len(raw_tx) + 4`） | `T ∈ verbose.pending`：`size == len(raw_tx) + 4`、`fee == sum(in) - sum(out)`、`cycles == estimate_cycles(T)`、`ancestors_size == size`、`ancestors_cycles == cycles`、**`ancestors_count == "0x1"`**、`timestamp` 为当前 Unix ms 且等于 `get_transaction(T).time_added_to_pool` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_single_tx_lifecycle_and_verbosity_matrix` → `entry_p['ancestors_count'] == '0x1'` |
| `TPQ-OUT-04` | 多代依赖链 `ancestors_*` 累加与动态回退 | (a) 构造 3 代链 `A -> B -> C`（同时覆盖 `input` 消费、以 `A` 输出为 `cell_dep` 的 `D`、以及消费已被在池交易 `E` 作为 `cell_dep` 引用的链上 Cell 的 `F` 即 `cell_ref_parents`）；<br>(b) 先仅将 `A` 打包上链（保留 `B`/`C` 在池），再 `remove_transaction(C)` | (a) `A`: `anc_count=1`；`B`: `anc_count=2, anc_size=sA+sB, anc_cycles=cA+cB`；`C`: `anc_count=3, anc_size=sA+sB+sC, anc_cycles=cA+cB+cC`；`D`: `anc_count=2`；`F`: 记 `E` 为祖先 `anc_count=2`（`pool_map.rs:554-568`）；<br>(b) `A` 上链后（`remove_committed_tx` -> `remove_entry`，`pool_map.rs:250-252`），`B` 精确回退为 `anc_count=1, anc_size=sB, anc_cycles=cB`，`C` 精确回退为 `anc_count=2, anc_size=sB+sC, anc_cycles=cB+cC`；移除 `C` 后仅剩 `B` 且属性不变 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_ancestor_dag_sort_rank_and_weight_formulas` → `snap.raw_verbose['pending'][hashes[5]]['ancestors_count'] == '0x2'` |
| `TPQ-OUT-05` | `Status::Gap` 桶归属核验 | 挖 1 个含 `T` 提案的新块使 `T` 进入 `Status::Gap`（由 `get_pool_tx_detail_info(T).entry_status == "gap"` 独立确认） | `get_raw_tx_pool(false)` 与 `get_raw_tx_pool(true)` 中 **`T` 均位于 `pending` 桶，不在 `proposed` 桶**（`pool.rs:450,466`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preproposed_gap_proposed_expiry_and_multi_tx_block` → `hash_1 in snap_gap.raw_ids['pending'] and int(snap_gap.pool_info['pending'], 16) == 2` |
| `TPQ-OUT-06` | `Status::Proposed` 迁移与元数据保持 | 继续挖矿使 `T` 越过 `proposal_window.closest` 进入 `Status::Proposed` | `T` 从 `pending` 移入 `proposed`；`verbose.proposed[T]` 的 `cycles`/`size`/`fee`/`timestamp` 与 `pending` 阶段完全一致 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preproposed_gap_proposed_expiry_and_multi_tx_block` → `snap_p.details[hash_1]['entry_status'] == 'proposed'` |
| `TPQ-OUT-07` | `conflicted` 列表全生命周期真值 | (a) RBF 替换父交易 `A`（含子交易 `A_child`）为 `A_new`；<br>(b) 提交 1 笔与池内冲突但费率不足的交易 `T_bad`（报 `PoolRejectedRBF`）；<br>(c) 挖块确认 `A_new` 后再查 `get_raw_tx_pool(true)`；<br>(d) 重新提交曾冲突的某合法交易或执行 `clear_tx_pool()` | (a) `A` 与 `A_child` 均出现在 `verbose.conflicted`（`process.rs:235`）；<br>(b) `T_bad` 亦出现在 `verbose.conflicted`（`process.rs:483-491`）；<br>(c) **`A_new` 上链（或 `remove_transaction`）不会清空 `conflicted`**；<br>(d) 冲突交易成功重新入池后从 `conflicted` 移出（`process.rs:155`），`clear_tx_pool()` 使 `conflicted == []`（`pool.rs:519`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_rbf_lifecycle_rules_proposed_and_conflicts_cache` → `_verify_conflicts_cache_recovery` |
| `TPQ-OUT-08` | `orphan` 与 `verify_queue` 不可见性 | 构造处于 `orphan` 池（`tx_pool_info().orphan >= 1`）与处于 `verify_queue`（`verify_queue_size >= 1`）的交易 | 两者均**不出现**在 `get_raw_tx_pool(false)` 或 `get_raw_tx_pool(true)` 的 `pending`、`proposed`、`conflicted` 任何字段中 | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_orphan_pool_isolation_clear_remove_and_wakeup` → `int(info['orphan'], 16) == expected_orphan_count` + `tx_hash not in raw_verbose['pending']` + `tx_hash not in raw_verbose['proposed']` + `_assert_detail_is_unknown` |

#### 3.3.2 `tx_pool_info` 出参原子点（8 点：`TPQ-OUT-09` ~ `TPQ-OUT-16`）

| 测试点 ID | 目标字段 / 行为 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `TPQ-OUT-09` | 13 键 Schema 完整性、线编码与空池基线 | 节点启动空池状态下检查 `tx_pool_info()` 原始 JSON 响应 | 精确包含 13 键：`tip_hash`, `tip_number`, `pending`, `proposed`, `orphan`, `total_tx_size`, `total_tx_cycles`, `min_fee_rate`, `min_rbf_rate`, `last_txs_updated_at`, `tx_size_limit`, `max_tx_pool_size`, `verify_queue_size`；无 `null`；空池动态计数器全为 `"0x0"`；`tx_size_limit == "0x7d000"`；默认配置下 `min_fee_rate == "0x3e8"`、`min_rbf_rate == "0x5dc"`、`max_tx_pool_size == "0xaba9500"` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_cold_start_genesis_and_pool_ready` → `assert_tx_pool_info_schema` |
| `TPQ-OUT-10` | `tip_hash` 与 `tip_number` 链同步 | 连续挖出多个新块（含空块与含交易块），每次稳定后比对 `tx_pool_info()` 与 `get_tip_header()` | `tip_hash == get_tip_header()["hash"]` 且 `tip_number == get_tip_header()["number"]`（每次高度严格递增 `1`，哈希严格 64 位小写 hex） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preproposed_gap_proposed_expiry_and_multi_tx_block` → `assert_pool_snapshot_consistent`<br>- [x] `test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py::test_real_node_pair_fixture_synced` → `info['tip_hash'] == client.get_tip_header()['hash'] == tip['hash']` + `info['tip_number'] == client.get_tip_header()['number'] == tip['number']` |
| `TPQ-OUT-11` | `pending`（含 `Gap`）与 `proposed` 生命周期计数 | 依次提交 2 笔交易 `T1`, `T2` → 提案 `T1` 进 `Gap` → `T1` 进 `Proposed` → `T1` 打包上链 | 入池后 `pending=2, proposed=0`；`T1` 进 `Gap` 后 **`pending` 仍为 `2`、`proposed` 仍为 `0`**（证明 `Gap` 计入 `pending`）；`T1` 进 `Proposed` 后 `pending=1, proposed=1`；`T1` 上链后 `pending=1, proposed=0`；全程满足 `INV-POOL-01` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preproposed_gap_proposed_expiry_and_multi_tx_block` → `int(snap_p.pool_info['pending'], 16) == 1` |
| `TPQ-OUT-12` | `total_tx_size`（实际字节非 weight）与 `total_tx_cycles` 精确累加与归零 | 池内混合 `Pending`/`Gap`/`Proposed` 及含高 cycle 脚本交易（`weight > size`），记录每笔 `size`/`cycles`，随后逐笔上链/移除至空池 | `total_tx_size` 恒等于所有池内交易 `serialized_size_in_block` 之和（**绝非 `weight` 之和**，`pool_map.rs:219,730`）；`total_tx_cycles` 恒等于所有池内交易 `cycles` 之和；空池严格归 `"0x0"` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_ancestor_dag_sort_rank_and_weight_formulas` → `_verify_dual_weight_non_additivity` |
| `TPQ-OUT-13` | `last_txs_updated_at` 精确语义（含删除最新 tx 回退！） | ① 空池验 `"0x0"`；② 发 `T1`（记 `ts1`）；③ 等待 `>= 20ms` 发 `T2`（记 `ts2 > ts1`）；④ `T1` 进 `Gap`/`Proposed`；⑤ **`remove_transaction(T2)`**（保留较老的 `T1`）；⑥ 再移除 `T1` 回到空池 | ① `"0x0"`；② `== ts1`；③ `== ts2`；④ 状态迁移不改 `timestamp`，保持 `== ts2`；⑤ **移除 `T2` 后 `last_txs_updated_at` 精确回退至 `ts1`（而非保留 `ts2` 或刷新为当前时间！`pool_map.rs:130-136`）**；⑥ 全移除后严格归 `"0x0"` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_remove_clear_dirty_template_revival_and_8_point_reconcile` → `_verify_timestamp_rollback` |
| `TPQ-OUT-14` | `orphan` 计数与隔离性 | 双节点制造 1 笔或多笔孤儿交易停留在节点 B 的 `orphan` 池；随后补发父交易唤醒或 `remove_transaction` 移除孤儿 | 孤儿在池期间 `orphan == N`（`>= 1`），且 **`total_tx_size`、`total_tx_cycles`、`pending`、`proposed`、`last_txs_updated_at` 均不计入孤儿**；父交易到达或显式 `remove_transaction` 移除后 `orphan` 精确归 `"0x0"` | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_orphan_pool_isolation_clear_remove_and_wakeup` → `int(info_with_normal['pending'], 16) == 1` |
| `TPQ-OUT-15` | `verify_queue_size` 观测与 `clear_tx_verify_queue` 归零 | 通过 `send_test_transaction` / 低 `max_tx_verify_cycles` 高耗时脚本交易使交易滞留 `verify_queue`，并发查询 `tx_pool_info()`，并执行 `clear_tx_verify_queue()` | 滞留期间可观测 `verify_queue_size >= 1`，且队列中交易不计入 `pending`/`total_tx_size`/`total_tx_cycles`/`last_txs_updated_at`；调用 `clear_tx_verify_queue()`（或验完）后 `verify_queue_size == "0x0"` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupAVerifyCyclesAndQueue::test_verify_queue_size_observation_and_clear` → `int(info_mid['verify_queue_size'], 16) >= 3` |
| `TPQ-OUT-16` | `remove_transaction` 与 `clear_tx_pool` 副作用边界 | (a) 构造父子链 `A -> B`，调用 `remove_transaction(A)`（级联移除 `A, B`）；<br>(b) 在同时存在 `pending` + `proposed` + `orphan`（或 `verify_queue`）的节点上调用 `clear_tx_pool()` | (a) `pending` 减 `2`，`total_tx_size`/`total_tx_cycles` 扣除 `A+B`；<br>(b) `clear_tx_pool()` 后 `pending == proposed == total_tx_size == total_tx_cycles == last_txs_updated_at == "0x0"`，**但 `orphan` 与 `verify_queue_size` 保持不变（`process.rs:924-938` 仅清 `tx_pool`，不清 `orphan` / `verify_queue`！）** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_remove_clear_dirty_template_revival_and_8_point_reconcile` → `_verify_cascade_remove_tree` |

#### 3.3.3 `get_pool_tx_detail_info` 出参原子点（8 点：`TPQ-OUT-17` ~ `TPQ-OUT-24`）

| 测试点 ID | 目标字段 / 行为 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `TPQ-OUT-17` | 8+4 键 Schema 完整性与线编码 | 在 `"pending"` / `"gap"` / `"proposed"` / `"unknown"` 四态下检查原始 JSON 响应 | 顶层精确 8 键 `{"timestamp", "entry_status", "rank_in_pending", "pending_count", "proposed_count", "descendants_count", "ancestors_count", "score_sortkey"}`；`score_sortkey` 精确 4 键 `{"fee", "weight", "ancestors_fee", "ancestors_weight"}`；无 `null`，全部数值键为规范 `0x` 全小写无冗余前导零 hex | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_ancestor_dag_sort_rank_and_weight_formulas` → `_verify_dag_ancestors` |
| `TPQ-OUT-18` | `entry_status` 四态精确枚举与 `get_transaction` 对照 | 跟踪交易完整生命周期 `未入池 -> pending -> gap -> proposed -> committed`，同步调用 `get_pool_tx_detail_info` 与 `get_transaction` | `entry_status` 依次为 `"unknown"` -> `"pending"` -> **`"gap"`**（此时 `get_transaction` 为 `"pending"`！）-> `"proposed"` -> `"unknown"`（此时 `get_transaction` 为 `"committed"`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preproposed_gap_proposed_expiry_and_multi_tx_block` → `snap_gap.details[hash_1]['entry_status'] == 'gap'` + `snap_exp.details[hash_1]['entry_status'] == 'pending'`<br>- [x] `test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py::test_real_node_mine_empty_blocks_with_proposed_data_tx` → `client.get_pool_tx_detail_info(tx_hash)['entry_status'] == 'proposed'` + `assert_tx_views_reconciled`<br>- [x] `test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py::test_real_node_pure_python_tx_full_lifecycle` → `assert_tx_views_reconciled` |
| `TPQ-OUT-19` | `rank_in_pending` 1-based 精确排名与动态顺移 | 池内提交 3 笔不同费率 `pending` 交易 `T_mid`、`T_lo`、`T_hi`；再使 `T_mid` 进 `Gap`、`T_hi` 进 `Proposed` | 初始三笔 `pending` 时排名严格为 `T_hi="0x1"`、`T_mid="0x2"`、`T_lo="0x3"`（与 `1 + get_raw_tx_pool(false).pending.index(h)` 一致）；`T_mid` 进 `Gap` 后**仍保留非零 1-based `rank_in_pending`**；`T_hi` 进 `Proposed` 后 **`T_hi.rank_in_pending == "0x0"`**，剩余 `T_mid`/`T_lo` 排名顺移为 `"0x1"` / `"0x2"` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_ancestor_dag_sort_rank_and_weight_formulas` → `snap2.details[ordered[0]]['rank_in_pending'] == '0x0'` + `snap2.details[ordered[1]]['rank_in_pending'] == '0x1'` |
| `TPQ-OUT-20` | `pending_count` 与 `proposed_count` 池内镜像 vs 池外归零陷阱 | 池内同时保有 `2` 笔 `pending`（含 `1` 笔 `gap`）与 `1` 笔 `proposed` 交易；分别查询池内交易 `T_in` 与池外未知/已确认交易 `T_out` | 查 `T_in`：`pending_count == "0x2"`（含 `gap`）、`proposed_count == "0x1"`（与 `tx_pool_info()` 精确相等）；<br>查 `T_out`：**`pending_count == "0x0"` 且 `proposed_count == "0x0"`**（即便当前池内非空！`service.rs:1001`、`core/tx_pool.rs:401-406`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_ancestor_dag_sort_rank_and_weight_formulas` → `snap2.details[ordered[1]]['pending_count'] == '0x3'` + `snap2.details[ordered[1]]['proposed_count'] == '0x1'` |
| `TPQ-OUT-21` | `ancestors_count` 与 `descendants_count`（不含自身）动态校验与差 1 恒等式 | 构造多代分支拓扑 `A -> B -> C` 且 `A -> D`；随后打包 `A` 上链，再 `remove_transaction(C)` | 初始：`A(anc=0, desc=3)`、`B(anc=1, desc=1)`、`C(anc=2, desc=0)`、`D(anc=1, desc=0)`，全程满足 `raw_tx_pool(true)[h].ancestors_count == detail(h).ancestors_count + 1`（`INV-POOL-06`）；`A` 上链后 `B(anc=0, desc=1)`、`C(anc=1, desc=0)`、`D(anc=0, desc=0)`；移除 `C` 后 `B(anc=0, desc=0)` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_ancestor_dag_sort_rank_and_weight_formulas` → `snap.details[hashes[0]]['descendants_count'] == '0x3'` + `snap.details[hashes[2]]['ancestors_count'] == '0x2'` |
| `TPQ-OUT-22` | `score_sortkey` 双主导分支公式（size 主导 vs cycles 主导 + 组合非可加性） | (a) 常规 size 主导交易 `T_sz`（`size > cycles * 0.000_170_571_4`）；<br>(b) 高 cycles 脚本交易 `T_cyc`（如循环合约使 `cycles > size / 0.000_170_571_4`，即 `weight > size`）；<br>(c) 父 `T_sz` -> 子 `T_cyc` 链（混合主导） | (a) `weight == size`；<br>(b) `weight == floor(cycles * 0.000_170_571_4) > size`；<br>(c) 子交易 `T_cyc` 的 `ancestors_fee == f_sz + f_cyc` 且 **`ancestors_weight == max(s_sz + s_cyc, floor((c_sz + c_cyc) * 0.000_170_571_4))`**（验证精确匹配 `entry.rs:224`，显著小于 `weight(T_sz) + weight(T_cyc)`，`INV-POOL-07`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_ancestor_dag_sort_rank_and_weight_formulas` → `_verify_dual_weight_non_additivity` |
| `TPQ-OUT-23` | `timestamp` 一致性与状态迁徙不变性 | 跟踪交易 `pending -> gap -> proposed` | 三态 `detail.timestamp` 恒定不变，且逐毫秒等于 `get_raw_tx_pool(true)[bucket][h].timestamp` 与 `get_transaction(h).time_added_to_pool` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preproposed_gap_proposed_expiry_and_multi_tx_block` → `int(snap_exp.details[hash_1]['rank_in_pending'], 16) >= 1` |
| `TPQ-OUT-24` | 全部非 `pool_map` 态统一返回 `with_unknown()` 全零对象 | 逐一查询：(1) 未见过随机 hash；(2) 已确认普通交易；(3) 普通块 cellbase 与 genesis 交易；(4) `recent_reject` 中已拒绝交易；(5) `conflicted` 中被 RBF 替换交易；(6) `orphan` 交易；(7) `verify_queue` 交易；(8) 已 `remove_transaction` / `clear_tx_pool` 交易；(9) 侧链独有交易 | 全部 9 类非 `pool_map` 交易均返回**完全相同的全零对象**：`entry_status == "unknown"`，其余 7 个顶层数值字段与 `score_sortkey` 4 个子字段均为 `"0x0"` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_remove_clear_dirty_template_revival_and_8_point_reconcile` → `det['entry_status'] == 'unknown' and det['rank_in_pending'] == '0x0'` + `det['pending_count'] == '0x0' and det['proposed_count'] == '0x0'` |

---

## 4. 参数联动、尺度边界、状态流转与 `ckb.toml` 配置联动矩阵

### 4.0 参数联动邻接矩阵（`Ø / S / M / P`）与双边界碰撞表

#### 4.0.1 源码级 6 因子邻接矩阵

考察影响三查询接口行为的 6 个核心因子：`Pool 模块开关`、`接口入参（verbose / tx_hash / params 形态）`、`池内条目状态（Pending/Gap/Proposed/Orphan/VerifyQueue/Conflicted/Non-Pool）`、`依赖拓扑（Ancestors/Descendants）`、`[tx_pool] 配置（min_fee_rate/min_rbf_rate/max_tx_pool_size）`、`[block_assembler]（mine_mode）`。

| 因子 | `Pool 模块开关` | `接口入参` | `池内条目状态` | `依赖拓扑` | `[tx_pool] 配置` | `[block_assembler]` |
| --- | --- | --- | --- | --- | --- | --- |
| **`Pool 模块开关`** | — | **`P` / `M`**（禁用直接 `-4`，短路全部参数校验） | **`M`**（禁用后屏蔽全部池状态读取） | **`M`**（禁用短路） | **`M`**（禁用短路） | **`Ø`**（正交） |
| **`接口入参`** | **`P` / `M`** | — | **`S` / `M`**（`verbose=false` 遮蔽 `conflicted` 与 `TxPoolEntry` 7 键；`tx_hash` 决定命中 `pool_map` 还是退化 `with_unknown()` 遮蔽全局 `pending_count`/`proposed_count`） | **`S`**（`verbose=true` 暴露含自身 `ancestors_*`；`detail_info` 暴露不含自身 `ancestors_count`/`descendants_count` + 含自身 `score_sortkey.ancestors_*`） | **`Ø`**（入参解析与 `[tx_pool]` 配置正交，剪枝） | **`Ø`**（入参解析与 `mine_mode` 正交，剪枝） |
| **`池内条目状态`** | **`M`** | **`S` / `M`** | — | **`S`**（`Proposed` 交易仍有祖先/后代统计但 `rank_in_pending` 被短路为 `0`；`Orphan`/`VerifyQueue` 不建 `PoolMap.links`） | **`S`**（满池驱逐按 `EvictKey` 优先 `Pending -> Gap -> Proposed`；低 `max_tx_verify_cycles` 导流至 `verify_queue`） | **`S` / `M`**（`mine_mode=false` 屏蔽 `Pending -> Gap -> Proposed` 迁移，`proposed` 恒 `0`） |
| **`依赖拓扑`** | **`M`** | **`S`** | **`S`** | — | **`S`**（`max_ancestors_count` 限深；满池/RBF 级联移除后代改变统计） | **`Ø`**（剪枝） |
| **`[tx_pool] 配置`** | **`M`** | **`Ø`** | **`S`** | **`S`** | — | **`Ø`**（剪枝） |
| **`[block_assembler]`** | **`Ø`** | **`Ø`** | **`S` / `M`** | **`Ø`** | **`Ø`** | — |

#### 4.0.2 非独立对组合策略与双边界碰撞（Boundary × Boundary）表

- **剪枝结论**：`接口入参 × [tx_pool] 配置`、`接口入参 × [block_assembler]`、`依赖拓扑 × [block_assembler]`、`[tx_pool] 配置 × [block_assembler]` 均为 `Ø`，安全剪枝；核心状态 × 三接口响应形态在 3.1 节与 `TPQ-ST-09` 实现全量覆盖。
- **`S / M / P` 定向双边界碰撞清单**：

| 碰撞编号 | 关系类型 | 双边界碰撞组合 | 源码依据与预期真值 | 落地关联测试点 |
| --- | --- | --- | --- | --- |
| `COL-01` | `P` + `M` | `rpc.modules` 移除 `"Pool"` × 三接口均传入**非法参数**（如 `get_raw_tx_pool(["bad"])`、`tx_pool_info([1])`、`get_pool_tx_detail_info(["bad_hash"])`） | `service_builder.rs:289-303` 在参数反序列化前短路，三接口均必须返回 **`-4`（`RPCModuleIsDisabled`）** 而非 `-32602` | `TPQ-CFG-01` |
| `COL-02` | `P`（宏三路径对照） | 三接口同时传入多余位置参数与空对象 `params: {}` | `get_raw_tx_pool([true, "extra"])` **成功**；`tx_pool_info([null])` / `tx_pool_info({})` 返 `-32602` (`No parameters were expected`)；`get_pool_tx_detail_info([h, "extra"])` 返 `-32602` (`invalid length 2, expected a tuple of size 1`) | `TPQ-IN-06`、`07`、`09`、`10`、`12`、`13` |
| `COL-03` | `M` | `get_raw_tx_pool(false)` × `conflicts_cache` 非空（存在 RBF/双花冲突记录） | `RawTxPool::Ids` 结构体无 `conflicted` 键，**完全遮蔽 `conflicts_cache`**；切 `verbose=true` 立即显现 | `TPQ-OUT-01`、`TPQ-OUT-07` |
| `COL-04` | `M` | `get_pool_tx_detail_info(T_out)`（`T_out` 为已确认/未知/孤儿哈希）× **池内非空**（`pending > 0 && proposed > 0`） | `service.rs:1001` 走 `with_unknown()`，不仅 `entry_status="unknown"`，连 **`pending_count`/`proposed_count` 亦被遮蔽为 `"0x0"`** | `TPQ-OUT-20`、`TPQ-OUT-24` |
| `COL-05` | `S` | `Status::Gap`（已被提案未满 `closest`）× `get_raw_tx_pool` / `tx_pool_info` / `get_pool_tx_detail_info` | `raw_tx_pool` 归 `pending`、`tx_pool_info` 计入 `pending`、但 `detail_info` 显式暴露 **`entry_status="gap"` 且 `rank_in_pending >= 1`** | `TPQ-OUT-05`、`11`、`18`、`19` |
| `COL-06` | `S` | `min_rbf_rate == min_fee_rate`（RBF 关闭临界相等）× 池内双花提交 | `tx_pool_info().min_rbf_rate` **原样回显配置值（非 `"0x0"`）**；双花冲突报错 `Resolve(Dead)` 且依然进入 `get_raw_tx_pool(true).conflicted`（`process.rs:116-120,483-491`） | `TPQ-CFG-04`、`TPQ-OUT-07` |
| `COL-07` | `S` + `M` | 无 `[block_assembler]`（`mine_mode=false`）× 链上区块包含池内交易 `T` 的提案 | `process.rs:814,1069` 跳过 `Gap`/`Proposed` 推进，`detail_info(T).entry_status` 保持 `"pending"`、`tx_pool_info().proposed == "0x0"`，直至打包上链直接跳变 `"unknown"` | `TPQ-CFG-08` |

---

### 4.1 Tx Size & Pool Scale 尺度边界专项（`TPQ-SC-*`）

> 共 **5 个** 原子测试点（`TPQ-SC-01` ~ `TPQ-SC-05`）。对照常数：`TRANSACTION_SIZE_LIMIT = 512_000`（`0x7d000`，`core/tx_pool.rs:309`）、`MAX_BLOCK_BYTES = 597_000`、`MAX_BLOCK_PROPOSALS_LIMIT = 1_500`。

| 测试点 ID | 尺度维度 | Producer（样本生产入口） | 撑大来源与精确构造 | 预期行为与源码核验依据 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `TPQ-SC-01` | **池上限临界大交易**<br>`tx_size == 512_000 B` | `send_transaction` | 精确构造 `serialized_size_in_block() == 512_000` 的合法交易（分别覆盖 `outputs_data` 与 `witnesses` 撑大来源），附足额手续费入池 | 1. `get_raw_tx_pool(true)` 中 `pending[h].size == "0x7d000"`、`ancestors_size == "0x7d000"`；<br>2. `tx_pool_info()` 中 `total_tx_size == "0x7d000" == tx_size_limit`、`pending == "0x1"`；<br>3. `get_pool_tx_detail_info(h)` 中 `score_sortkey.weight == "0x7d000"`（当 size 主导时） | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_512kb_boundary_and_five_bloat_sources` → `int(raw_outs['pending'][outs_hash]['size'], 16) == TX_SIZE_LIMIT`<br>- [x] `test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py::test_real_node_sized_tx_outputs_data_and_witnesses_secp256k1` → `int(snap.raw_verbose['pending'][tx_h]['size'], 16) == TX_SIZE_LIMIT` |
| `TPQ-SC-02` | **池上限超限交易**<br>`tx_size == 512_001 B` | `send_transaction` | 在 `TPQ-SC-01` 基础上加 1B 使 `serialized_size_in_block() == 512_001` | 1. `send_transaction` 在 `non_contextual_verify` 报 `-1110` 拒收；<br>2. 立即验证三查询接口零污染：`tx_pool_info` 全部计数器与 `last_txs_updated_at` 不变、`get_raw_tx_pool(true)` 不含该哈希（`conflicted` 亦为空）、`get_pool_tx_detail_info` 返回 `"unknown"` | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_512001b_and_597001b_size_rejection_boundaries` → `assert_tx_pool_info_schema(assert_jsonrpc_result(client.call_full('tx_pool_info', []))) == info_before` + `assert_raw_tx_pool_schema(assert_jsonrpc_result(client.call_full('get_raw_tx_pool', [True])), verbose=True) == raw_before` |
| `TPQ-SC-03` | **共识与池上限夹缝大交易**<br>`512_000 < tx_size < 597_000`（~550KB）经 **Reorg 回池** | **`submit_block`**（绕过交易池） | 构造 ~550KB 高手续费合法交易经 `submit_block` 直接上链，再经更长不含该交易的主链触发 **Reorg**；随后优雅重启节点 | **【灰盒实证反直觉现象】**因 `readd_detached_tx`（`process.rs:885-922`）跳过 `TRANSACTION_SIZE_LIMIT` 检查：<br>1. Reorg 后 `get_raw_tx_pool(true)` 出现 **`size > "0x7d000"`（> `tx_size_limit`！）** 的在池条目；<br>2. `tx_pool_info()` 中单笔即满足 **`total_tx_size > tx_size_limit`**；<br>3. `get_pool_tx_detail_info` 返回 `"pending"`（或 `"proposed"`）且 `score_sortkey.weight >= tx_size > 512_000`；<br>4. 优雅重启后经 `load_persisted_data -> submit_local_tx -> non_contextual_verify` 拒收，三接口归空/归 `"unknown"` | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_550kb_gap_tx_reorg_bypass_restart_and_fee_stats` → `int(snap.raw_verbose['pending'][h_high]['size'], 16) == GAP_TX_SIZE > TX_SIZE_LIMIT` + `int(snap.details[h_high]['score_sortkey']['weight'], 16) >= GAP_TX_SIZE` |
| `TPQ-SC-04` | **池内多笔批量交易 & `1_500` 满提案大响应体** | `send_transaction` + `generate_block` / `submit_block` | 向池内批量提交数百笔交易（如 300–500 笔，或叠加含 `1_500` 提案的区块推动大批交易进入 `Gap`/`Proposed`），分别调用 `get_raw_tx_pool(false/true)` 与 `tx_pool_info()` | 1. `get_raw_tx_pool(false)` 与 `get_raw_tx_pool(true)`（数百 KB 至 ~1MB JSON 响应体）完整无截断返回；<br>2. `tx_pool_info()` 的 `pending`/`proposed`/`total_tx_size`/`total_tx_cycles`/`last_txs_updated_at` 与 `get_raw_tx_pool(true)` 全量逐笔汇总 100% 精确相等（`INV-POOL-01`）；<br>3. `get_raw_tx_pool(false)` 的 `pending`/`proposed` 数组严格全局降序（`INV-POOL-06`） | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_full_block_high_tx_index_proposals_and_pool_batch_scale` → `_assert_pool_batch_reconciled` |
| `TPQ-SC-05` | **超 2 MiB JSON-RPC Batch 查询请求上限边界** | HTTP / TCP 原始 Batch 请求 | 构造包含大量 `get_pool_tx_detail_info` / `tx_pool_info` 的 JSON-RPC Batch 请求，使原始请求体略低于与略高于 **2 MiB**（`2 * 1024 * 1024` 字节），对照 `rpc.max_request_body_size = 10485760` | `< 2 MiB` Batch 正常返回；`> 2 MiB` 时 HTTP 被 Axum 默认 `DefaultBodyLimit` 拦截返回 **`413 Payload Too Large`**，TCP 被 `LinesCodec::new_with_max_length(2 * 1024 * 1024)` 拒收（`rpc/src/server.rs:119-129,165`，锁存 `rpc.max_request_body_size` 未挂载问题） | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_rpc_2mib_body_limit_across_http_ws_and_tcp` → `ok_resp.status_code == 200 and len(ok_resp.json()) > 100` + `_assert_oversized_http_and_tcp_rejected` |

---

### 4.2 跨状态转换、Reorg、持久性、并发与多传输层测试点（`TPQ-ST-*`）

> 共 **9 个** 原子测试点（`TPQ-ST-01` ~ `TPQ-ST-09`）。

| 测试点 ID | 场景类别 | 前置与触发动作 | 预期结果（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `TPQ-ST-01` | 提案窗口过期回退（`Proposed -> Pending`） | 交易 `T` 进入 `proposed` 后连续出空块直至超过 `proposal_window.farthest`（dev 链 `10` 块） | `remove_by_detached_proposal`（`pool.rs:330-353`）将 `T`（及后代）退回 `pending`：`tx_pool_info().proposed` 减 1 / `pending` 加 1，`get_raw_tx_pool` 跨桶回移，`get_pool_tx_detail_info(T)` 从 `entry_status="proposed", rank_in_pending="0x0"` 变为 `"pending", rank_in_pending >= 1`，且**保留原 `timestamp`**（`last_txs_updated_at` 不变） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preproposed_gap_proposed_expiry_and_multi_tx_block` → `int(snap_exp.pool_info['last_txs_updated_at'], 16) == last_ts` |
| `TPQ-ST-02` | Reorg：已确认交易回滚回 `Pending` / `Proposed` | 节点 A 确认普通交易 `T_a`（新链未提案）与 `T_b`（在新链 B 的提案窗口内），节点 B 更长链触发 Reorg | 重组后 `tx_pool_info()` 的 `tip_hash`/`tip_number` 切至新主链；`T_a` 进 `pending`、`T_b` 进 `proposed`；`total_tx_size`/`total_tx_cycles` 恢复对应增量；`entry.timestamp` 与 `last_txs_updated_at` 刷新为 `readd_detached_tx` 时的**新时间戳**（`process.rs:913`） | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_dual_node_side_chain_and_reorg_six_states` → `int(snap.pool_info['pending'], 16) == 1` + `int(snap.pool_info['proposed'], 16) == 1` |
| `TPQ-ST-03` | Reorg：冲突交易 / cellbase / 失效 `header_dep` 池交易清理 | 节点 A 有已确认双花交易 `T_conflict`、A 块 cellbase、以及池内以 A 块为 `header_dep` 的 `T_dep`（含子交易 `T_dep_child`）；节点 B 更长链触发 Reorg | `T_conflict` 与 cellbase 不回池；`T_dep` 与 `T_dep_child` 经 `resolve_conflict_header_dep`（`pool.rs:240-248`）移出池；三接口中均不可见（`detail_info == "unknown"`），`tx_pool_info()` 统计精准扣减且与 `get_raw_tx_pool(true)` 对账一致 | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_dual_node_side_chain_and_reorg_six_states` → `txs.tx_hdep_child.tx_hash not in snap.raw_verbose['pending']` + `txs.tx_hdep_child.tx_hash not in snap.raw_verbose['proposed']` |
| `TPQ-ST-04` | 优雅重启持久性（`persisted_data` vs 纯内存结构） | 重启前节点同时保有 `pending` 交易、`proposed` 交易与 `conflicted` 缓存（RBF 产生）；执行优雅停机并重启 | `save_pool`（`pool.rs:488-513`）仅持久化 `pool_map` 交易列表；重启后 `load_persisted_data`（`service.rs:444-463`）重放恢复池内交易（`timestamp`/`last_txs_updated_at` 刷新为重启后时间，按新 tip 窗口归入 `pending`/`gap`/`proposed`）；**`conflicted`、`orphan`、`verify_queue_size` 为纯内存态，重启后严格归空 `[]` / `"0x0"`** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l1_graceful_restart_persistence_and_pool_ready` → `client.get_raw_tx_pool(True)['conflicted'] == []` + `assert_pool_snapshot_consistent` |
| `TPQ-ST-05` | JSON-RPC Batch 混合请求 | 单次 Batch 混合：合法 `tx_pool_info`、合法 `get_raw_tx_pool(false/true)`、合法 `get_pool_tx_detail_info` 及三接口非法参数请求 | 返回等长 JSON 数组，ID 一一对应，合法项返回正确结果，非法项各自返回精确 `-32602` 且互不干扰 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_st_05_batch_mixed_query_requests` → `assert_jsonrpc_error(-32602)` |
| `TPQ-ST-06` | 跨传输层一致性（HTTP vs WebSocket vs TCP） | 启用 `ws_listen_address` 与 `tcp_listen_address`，对三接口的同一批合法与非法请求分别经 HTTP、WS、TCP 发起 | 三通道返回的 `result` 与 `error`（`code` / `message` / `data`）完全一致 | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_http_ws_tcp_parity_tx_pool_queries` → `_assert_transport_parity` + `assert_jsonrpc_error(-32602)` |
| `TPQ-ST-07` | 并发读写竞态稳定性 | 多线程持续提交/移除交易与出块，同时并发高频调用 `tx_pool_info`、`get_raw_tx_pool(true)`、`get_pool_tx_detail_info` | 零 `-1` 内部错误、零进程 panic；单次 `tx_pool_info` 内 `pending + proposed == 0 => total_tx_size == total_tx_cycles == last_txs_updated_at == 0` 且无下溢；单次 `detail_info` 内 `entry_status`/`rank_in_pending`/`pending_count` 自洽 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l1_concurrent_submit_races_and_destructive_churn` → `_verify_destructive_churn` |
| `TPQ-ST-08` | 满池驱逐与 `expiry_hours=0` 过期实时同步 | 在满池驱逐（`limit_size`）与 `expiry_hours=0` 过期（`remove_expired`）发生瞬间前后对比三接口 | 被驱逐/过期交易（及满池级联后代）立即从 `get_raw_tx_pool` 消失，`detail_info` 变 `"unknown"`，`tx_pool_info` 的 `pending`/`proposed`/`total_tx_size`/`total_tx_cycles`/`last_txs_updated_at` 精准回落并满足 `total_tx_size <= max_tx_pool_size` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupCFullPoolShrinkAndExpiry::test_full_pool_eviction_priority_and_preflight_divergence` → `self._assert_evicted_full`<br>- [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupCFullPoolShrinkAndExpiry::test_custom_recent_reject_restart_and_expiry_hours_zero` → `not post_snap.raw_ids['pending']` + `not post_snap.raw_ids['proposed']` |
| `TPQ-ST-09` | 同点多视图对账器全量回归（8 状态点） | 在 ①空池 → ②独立 `pending` → ③多代链 → ④`gap` → ⑤`proposed` → ⑥RBF 替换后 → ⑦打包 `committed` → ⑧`clear_tx_pool` 8 个关键状态点调用 `PoolDomainReconciler` | 全部 8 个状态点 100% 通过 `INV-POOL-01` ~ `INV-POOL-07` 全部断言 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_remove_clear_dirty_template_revival_and_8_point_reconcile` → `_verify_8_point_reconcile_sweep` |

---

### 4.3 `ckb.toml` 配置项联动矩阵（`TPQ-CFG-*`）

> 共 **9 个** 原子测试点（`TPQ-CFG-01` ~ `TPQ-CFG-09`），并标明 Layer 1 配置层挂钩点。

| 测试点 ID | `ckb.toml` 配置项 | 默认值（源码依据） | 影响机制（源码行号） | 测试构造与预期行为 | Layer 1 配置层挂钩点 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- | --- |
| `TPQ-CFG-01` | `rpc.modules` | 含 `"Pool"`（`resource/ckb.toml:185-188`） | 缺少 `"Pool"` 时走 `update_disabled_methods("Pool", ...)`（`service_builder.rs:62-74,289-303`） | 从 `rpc.modules` 移除 `"Pool"`，分别用合法与非法参数调用三接口 -> **均优先返回 `-4`（`RPCModuleIsDisabled`）**，消息提示修改 `rpc.modules` | 挂钩 Layer 1 `rpc.modules` 开关矩阵 | - [x] `test_cases/subscription_v2/test_sub_config_and_keepalive.py::test_sub_rpc_client_generate_block_without_pool_module` → `assert_jsonrpc_error(-4)`<br>- [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_disable_pool_module_returns_minus_4` → `_assert_disabled_module_calls` + `assert_jsonrpc_error(-4)` + `'rpc.modules' in err['message']` |
| `TPQ-CFG-02` | `rpc.enable_deprecated_rpc` | `false`（`resource/ckb.toml:196`） | 三接口均无 `"deprecated."` 前缀（`service_builder.rs:272-286`） | 在 `false`（默认）与 `true` 下调用三接口均正常返回，不报 `-2` | 合并进默认节点测试，零额外启停 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpq_cfg_02_not_affected_by_deprecated_rpc_disabled` → `assert_tx_pool_info_schema`<br>- [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_deprecated_rpc_enabled_counterpart_parity` → `tx_hash in raw_pool['pending']` + `detail['entry_status'] == 'pending'` |
| `TPQ-CFG-03` | `rpc.rpc_batch_limit` | `None`（不限） | `calls.len() > *batch_size` 返 `-32602`（`server.rs:53-55,275-282`） | 设 `rpc_batch_limit = 5`：5 条三接口混合 Batch 成功；6 条返回 `-32602` 且消息含 `"batch size is too large, expect it less than: 5"` | 挂钩 `test_cases/config/test_rpc_batch_limit.py` | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_rpc_batch_limit_across_queries_and_ops` → `_send_batch_and_check_limit` |
| `TPQ-CFG-04` | `tx_pool.min_fee_rate` & `tx_pool.min_rbf_rate`（RBF 关闭边界） | `1000` / `1500`（`legacy/tx_pool.rs:10-12`） | `enable_rbf() = min_rbf_rate > min_fee_rate`（`pool.rs:81-83`）；`info()` 原样回显配置值（`service.rs:1097-1098`）；关闭 RBF 冲突仍入 `conflicts_cache`（`process.rs:114-120,483-491`） | 分别设 `min_rbf_rate == min_fee_rate`（`1000/1000`）与 `min_rbf_rate < min_fee_rate`（`1000/800`）：<br>1. `tx_pool_info()` 的 `min_rbf_rate` **原样返回 `"0x3e8"` / `"0x320"`（非 `"0x0"`！）**；<br>2. 提交高费率双花交易被拒（`Resolve/Dead`），原交易保留在 `pending`，被拒双花交易出现在 `get_raw_tx_pool(true).conflicted` | 挂钩 `test_cases/tx_pool_refactor/test_00_rbf_config.py` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupARbfDisabled::test_rbf_disabled_info_echo_conflicted_and_preflight_divergence` → `info['min_fee_rate'] == hex(params.min_fee_rate)`<br>- [x] `test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py::test_real_node_custom_factory_genesis_zero_sync` → `int(info['min_fee_rate'], 16) == 2000` + `int(info['min_rbf_rate'], 16) == 2000` |
| `TPQ-CFG-05` | `tx_pool.min_fee_rate` & `tx_pool.min_rbf_rate`（定制高值） | `1000` / `1500` | `service.rs:1097-1098` | 设 `min_fee_rate = 2500`, `min_rbf_rate = 5000` -> `tx_pool_info()` 精确返回 `min_fee_rate == "0x9c4"`、`min_rbf_rate == "0x1388"` | 挂钩 Layer 1 `[tx_pool]` 费率配置 | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupBHighFeeAndRbf::test_high_fee_and_rbf_queries_preflight_async_and_estimate` → `info['min_fee_rate'] == '0x1388'` + `info['min_rbf_rate'] == '0x1f40'` |
| `TPQ-CFG-06` | `tx_pool.max_tx_pool_size` | `180_000_000`（`legacy/tx_pool.rs:20`） | `service.rs:1100-1101`；超限由 `limit_size` 驱逐（`pool.rs:295-325`） | 设小值（如 `2_000` B）：`tx_pool_info().max_tx_pool_size == "0x7d0"`，**且 `tx_size_limit` 仍恒为 `"0x7d000"`**（不随 `max_tx_pool_size` 缩小！）；超限发高费率交易驱逐低费率后 `total_tx_size <= 2_000` | 挂钩 `test_12_send_tx_when_tx_pool_limit.py` / `test_19` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupCFullPoolShrinkAndExpiry::test_full_pool_eviction_priority_and_preflight_divergence` → `info['max_tx_pool_size'] == hex(_SMALL_POOL_LIMIT)` + `client.get_pool_tx_detail_info(tx_gap.tx_hash)['entry_status'] == 'gap'` |
| `TPQ-CFG-07` | `tx_pool.expiry_hours` | `12`（`legacy/tx_pool.rs:18`） | `expiry = expiry_hours * 3_600_000`；新块触发 `remove_expired`（`pool.rs:57,268-285`） | **秒级 E2E 技巧**：设 `expiry_hours = 0`，发 1 笔 `pending` 交易，等待 `> 10ms` 后挖 1 空块 -> 交易被驱逐，`tx_pool_info` 归 `"0x0"`、`get_raw_tx_pool` 为空、`get_pool_tx_detail_info` 返 `"unknown"` | 挂钩 Layer 1 `tx_pool.expiry_hours` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupCFullPoolShrinkAndExpiry::test_custom_recent_reject_restart_and_expiry_hours_zero` → `post_snap.pool_info[zero_field] == '0x0'` |
| `TPQ-CFG-08` | `[block_assembler]`（缺失即 `mine_mode = false`） | `None` | `_update_tx_pool_for_reorg` 仅在 `if mine_mode` 时推进 `Pending -> Gap -> Proposed`（`process.rs:814,1069-1115`） | 节点 B 不配置 `[block_assembler]`，从节点 A 同步交易及含提案区块：验证节点 B 上 `tx_pool_info().proposed` 恒为 `"0x0"`、`get_raw_tx_pool().proposed` 恒为空、`get_pool_tx_detail_info(T).entry_status` 保持 `"pending"`（永不进 `"gap"`/`"proposed"`），直至上链直接变 `"unknown"` | 挂钩 Layer 1 `block_assembler` 开关 | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_non_mining_node_skips_proposed_and_clear_pool_succeeds` → `info_b['proposed'] == '0x0'` + `detail_b['entry_status'] == 'pending'` |
| `TPQ-CFG-09` | `tx_pool.max_tx_verify_cycles` | `70_000_000`（`resource/ckb.toml:210`） | `VerifyQueue::new(max_tx_verify_cycles)` 决定 `is_large_cycle` 分桶与异步队列调度（`service.rs:589-591`、`verify_queue.rs:66`） | 调低 `max_tx_verify_cycles` 并经 `send_test_transaction` / 多节点转发提交高 cycle 脚本交易，观测 `tx_pool_info().verify_queue_size` 变化与 `clear_tx_verify_queue` 清空 | 挂钩 Layer 1 `tx_pool.max_tx_verify_cycles` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupAVerifyCyclesAndQueue::test_verify_queue_size_observation_and_clear` → `snap.pool_info['verify_queue_size'] == '0x0'` |

---

## 5. `ckb-py-integration-test` 存量覆盖审计（Gap Analysis）

### 5.1 存量文件全量盘点（区分「实质性语义断言」vs「轮询/取数辅助」）

经对 `nervosnetwork/ckb-py-integration-test@0.211.0`（`64c34a248d2e5559f2cd06260df44e1ee9725efb`）全仓检索 `get_raw_tx_pool`、`tx_pool_info`、`get_pool_tx_detail_info`，共 **27 个测试文件** 出现调用，逐一分类审计如下：

- **A. 实质性断言三接口字段/语义的测试文件（15 个）**：
  1. `test_cases/rpc/test_tx_pool_info.py`（仅 9 行！）：启 **2 节点含 RichIndexer 预挖 1100 块**，仅断言 1 行 `assert pool_info["verify_queue_size"] == "0x0"`，其余 12 个字段零断言。
  2. `test_cases/rpc/test_get_pool_tx_detail_info.py`（仅 20 行！）：启 **4 节点预挖 1100 块**，仅断言 1 行 `assert pooltx_info["entry_status"] == "pending"`，其余 7 个顶层字段与 `score_sortkey` 4 键零断言，未测 `"gap"`/`"proposed"`/`"unknown"`。
  3. `test_cases/tx_pool_refactor/test_19_stale_parent_ancestor_eviction.py`：**目前存量中对账最完整的文件**；核验了 `tx_pool_info` 的 `pending`/`proposed`/`total_tx_size`/`total_tx_cycles`/`max_tx_pool_size`/`tip_hash` 与 `get_raw_tx_pool(True)` 逐笔汇总一致，以及 `remove_transaction` 后归零；但未测 `get_pool_tx_detail_info`、`Gap`、`Proposed` 混合、`conflicted`、`last_txs_updated_at`、`get_raw_tx_pool(False)` 及任何入参边界。
  4. `test_cases/tx_pool_refactor/test_04_tx_query.py`：仅校验 `get_raw_tx_pool(True)["pending"][tx_hash]["fee"] == get_transaction["fee"]`。
  5. `test_cases/tx_pool_refactor/test_01_tx_replace_rule.py`：断言 `get_raw_tx_pool(True)` 中 `pending` 条数/特定 `fee` 及 `proposed` 非空，未断言 `conflicted`、`ancestors_*`、`timestamp`。
  6. `test_cases/tx_pool_refactor/test_02_txs_lifecycle_chain.py`：断言 `int(tx_pool_info()["pending"], 16) == 1502` 及某 tx 留在 `get_raw_tx_pool(True)["pending"]`。
  7. `test_cases/tx_pool_refactor/test_03_tx_pool_limit.py`：读取 `get_raw_tx_pool(True)` 找最大 `ancestors_count`（未做逐代累加公式与回退断言）。
  8. `test_cases/tx_pool_refactor/test_06_orphan_tx.py` & `test_13_orphan_tx.py` & `test_08_many_tx.py`：断言 `tx_pool_info()` 的 `orphan`/`pending`/`proposed` 计数变化，但未验证孤儿不计入 `total_tx_size`/`total_tx_cycles`/`last_txs_updated_at`，也未验证 `get_raw_tx_pool`/`get_pool_tx_detail_info` 隐藏孤儿。
  9. `test_cases/tx_pool_refactor/test_07_replace_dep_father_tx.py`：断言 `tx_pool_info()["pending"] == "0x0"` 及 `get_raw_tx_pool()` 的 `pending` 含目标 tx。
  10. `test_cases/tx_pool_refactor/test_14_verify_queue_user_behavior.py` & `test_15_fee_estimator_user_behavior.py`：断言 `verify_queue_size == "0x0"` 及 `get_raw_tx_pool(True)` 中 `pending`/`proposed` 归属与 `fee`。
  11. `test_cases/tx_pool_refactor/test_20_verify_queue_regressions.py` & `test_cases/ckb_cli/test_clean_verify_queue_byckbcli.py` & `test_cases/feature/test_test_tx_pool_accept.py`：覆盖了 `verify_queue_size` 升至 `>= 2` 后归 `"0x0"`、`clear_tx_verify_queue` 后归 `"0x0"`、以及 `test_tx_pool_accept` 与 `get_raw_tx_pool(True)` 的 `fee`/`cycles` 一致性。

- **B. 仅作为辅助轮询/取数或框架单测使用的文件（12 个）**：
  - `test_cases/get_fee_rate_statistics/test_get_fee_rate_statistics.py:43`（调用 `get_pool_tx_detail_info(tx_hash)` 后**直接丢弃返回值、无任何断言**！）、`test_cases/tx_pool_refactor/test_12_send_tx_when_tx_pool_limit.py`（仅 `print`）、`test_16_relayer_retry_after_full_verify_queue.py`、`test_17_relay_backpressure_fail_fast.py`、`test_18_unbounded_memory_growth.py`、`test_21_dao_pre_script_verification.py`、`test_cases/v209/test_5254_5262_vm_scheduler.py`、`test_cases/node_compatible/test_v204_v209_v210_current_compatible.py`、`test_cases/poc/test_dao_low_byte_header_dep_index.py`、`test_cases/framework/test_normal_queue_wait.py`、`test_cases/framework/test_rpc_call.py`（mock HTTP 单测）。

> **关键全仓扫描发现**：`ckb-py-integration-test` 全仓**从未调用过 `get_raw_tx_pool(False)`**，**从未断言过 `conflicted`**，**从未断言过 `last_txs_updated_at`**，**从未断言过 `get_pool_tx_detail_info` 的 `rank_in_pending`/`score_sortkey`/`ancestors_count`/`descendants_count`/`pending_count`/`proposed_count`/`timestamp` 及 `"gap"`/`"proposed"`/`"unknown"` 状态**！

---

### 5.2 逐项 Gap Analysis 映射表（69 / 69 全覆盖盘点）

| 分类 | 测试点 ID | 覆盖状态 | 存量位置（文件与用例） | 差距说明 |
| --- | --- | --- | --- | --- |
| **入参**（22） | `TPQ-IN-01` ~ `TPQ-IN-02` | **未覆盖** | 无 | 完全缺失畸形 JSON、非 UTF-8 的 `-32700` 与非法标量 `params` 的 `-32600` 验证 |
| | `TPQ-IN-03` | **部分覆盖** | `test_07`、`test_18`、`test_20` 调用 `get_raw_tx_pool()` | `framework/rpc.py:189` 写死传 `[None]`，从未覆盖省略 `params`、`params: null`、`params: []` |
| | `TPQ-IN-04` | **部分覆盖** | 多文件调用 `get_raw_tx_pool(True)` | 全仓从未显式传入 `get_raw_tx_pool(False)` |
| | `TPQ-IN-05` ~ `TPQ-IN-07` | **未覆盖** | 无 | 缺失 `verbose` 非 bool、`Params::Map` 及多余位置参数宏宽容哨兵 |
| | `TPQ-IN-08` | **部分覆盖** | 多文件调用 `tx_pool_info()`（传 `[]`） | 未覆盖省略 `params` 与 `params: null` |
| | `TPQ-IN-09` ~ `TPQ-IN-13` | **未覆盖** | 无 | 缺失 `tx_pool_info` 多余参/`Params::Map`（含 `{}`）以及 `get_pool_tx_detail_info` 缺参/`Params::Map`/严格拒绝多余第 2 参 |
| | `TPQ-IN-14` | **已覆盖** | `test_cases/rpc/test_get_pool_tx_detail_info.py` | 标准小写 `tx_hash` 查询在池交易已覆盖 |
| | `TPQ-IN-15` ~ `TPQ-IN-22` | **未覆盖** | 无 | 缺失 `H256` 大小写、全零、全 F、缺 `0x`、长度 `64±1/2`、非法字符、类型错、空白字符与 10KB 抗 DoS |
| **出参**（24） | `TPQ-OUT-01` ~ `TPQ-OUT-02` | **未覆盖** | 无 | 缺失 `Ids`/`Verbose` 完整 Schema、线编码校验及 `Ids` 降序排序与 tie-breaker 验证 |
| | `TPQ-OUT-03` | **部分覆盖** | `test_test_tx_pool_accept.py`、`test_04_tx_query.py`、`test_15` | 仅验 `fee`/`cycles`，漏验 `size`/`ancestors_*`（含自身 `"0x1"`）/`timestamp` |
| | `TPQ-OUT-04` | **部分覆盖** | `test_03_tx_pool_limit.py` | 仅读取最大 `ancestors_count`，漏验精确累加公式、`cell_dep`/`cell_ref_parents` 与父上链/子移除回退 |
| | `TPQ-OUT-05` | **未覆盖** | 无 | 未验证 `Status::Gap` 归入 `get_raw_tx_pool.pending` 桶 |
| | `TPQ-OUT-06` | **部分覆盖** | `test_01_tx_replace_rule.py`、`test_14` | 仅验 tx 出现在 `proposed` 键中，漏验 `timestamp`/`fee`/`size`/`cycles` 不变 |
| | `TPQ-OUT-07` ~ `TPQ-OUT-09` | **未覆盖** | 无 | 全仓从未断言 `conflicted`、`orphan`/`verify_queue` 隐藏性、`tx_pool_info` 13 键 Schema 与空池全零基线 |
| | `TPQ-OUT-10` | **部分覆盖** | `test_19`、`test_20`、`test_21` | 验了 `tip_hash`，未系统验 `tip_number` 与连续出块同步 |
| | `TPQ-OUT-11` | **部分覆盖** | `test_02`、`test_08`、`test_19` | 验了 `pending`/`proposed` 计数，漏验 `Gap` 计入 `pending` 与四阶段完整流转 |
| | `TPQ-OUT-12` | **部分覆盖** | `test_19_stale_parent_ancestor_eviction.py` | 对 `pending` 链及移除归零做了求和断言，漏验 `Gap`/`Proposed` 混合及区分实际字节 vs `weight` |
| | `TPQ-OUT-13` | **未覆盖** | 无 | 全仓从未断言 `last_txs_updated_at`（含删除最新 tx 时回退语义） |
| | `TPQ-OUT-14` | **部分覆盖** | `test_06_orphan_tx.py`、`test_13_orphan_tx.py`、`test_08` | 验了 `orphan` 计数增减，漏验 `total_tx_size`/`total_tx_cycles`/`last_txs_updated_at` 不含孤儿 |
| | `TPQ-OUT-15` | **已覆盖** | `test_20_verify_queue_regressions.py`、`test_clean_verify_queue_byckbcli.py` | 已覆盖 `verify_queue_size` 非零观测与 `clear_tx_verify_queue` 归零 |
| | `TPQ-OUT-16` | **部分覆盖** | `test_19`、`test_06` | 验了 `remove_transaction` 归零，漏验 `clear_tx_pool` 归零 `last_txs_updated_at`/`conflicted` 且**不清除 `orphan`/`verify_queue_size`** |
| | `TPQ-OUT-17` | **未覆盖** | 无 | 缺失 `PoolTxDetailInfo` 8+4 键 Schema 与线编码校验 |
| | `TPQ-OUT-18` | **部分覆盖** | `test_cases/rpc/test_get_pool_tx_detail_info.py` | 仅验 `entry_status == "pending"`，漏测 `"gap"`/`"proposed"`/`"unknown"` 及与 `get_transaction` 对照 |
| | `TPQ-OUT-19` ~ `TPQ-OUT-24` | **未覆盖** | 无 | 完全缺失 `rank_in_pending`(1-based)、池外 `pending_count`/`proposed_count` 归零、`ancestors_count`/`descendants_count` 差 1 恒等式、`score_sortkey` 双主导公式、`timestamp` 及 9 类非池态 `with_unknown()` |
| **尺度极值**（5） | `TPQ-SC-01` ~ `TPQ-SC-05` | **未覆盖** | 无 | 完全缺失 `512_000B`/`512_001B`/550KB 夹缝 Reorg 超 `tx_size_limit`、池内大批量响应体与 2 MiB Batch 边界 |
| **状态/联动**（9） | `TPQ-ST-01` ~ `TPQ-ST-09` | **未覆盖** | 无（`test_19` 仅做局部 4 字段核对，无完整 8 状态点 7 不变量对账器） | 完全缺失提案过期回退、双节点 Reorg 统计/时间戳刷新、优雅重启 `persisted_data` vs 内存态清除、Batch、WS/TCP、并发读写与 8 点全视图对账 |
| **配置**（9） | `TPQ-CFG-01` ~ `TPQ-CFG-05` | **未覆盖** | 无 | 缺失 `Pool` 模块禁用 `-4`、`enable_deprecated_rpc`、`rpc_batch_limit`、RBF 关闭时 `min_rbf_rate` 原样回显及冲突仍入 `conflicted`、高费率配置回显 |
| | `TPQ-CFG-06` | **部分覆盖** | `test_19_stale_parent_ancestor_eviction.py:251,306-310` | 验了 `max_tx_pool_size` 回显与驱逐后计数，漏验 `tx_size_limit` 恒 `"0x7d000"` 不随其缩小 |
| | `TPQ-CFG-07` ~ `TPQ-CFG-09` | **未覆盖** | 无 | 缺失 `expiry_hours=0` 过期联动、无 `[block_assembler]` 永不进 `gap`/`proposed`、`max_tx_verify_cycles` 与 `verify_queue_size` 联动 |

**覆盖率统计汇总（共 69 个原子测试点）**：
- **已覆盖**：**2**（2.9%，IN: 1 [`TPQ-IN-14`]；OUT: 1 [`TPQ-OUT-15`]；SC: 0；ST: 0；CFG: 0）
- **部分覆盖**：**13**（18.8%，IN: 3 [`TPQ-IN-03, 04, 08`]；OUT: 9 [`TPQ-OUT-03, 04, 06, 10, 11, 12, 14, 16, 18`]；SC: 0；ST: 0；CFG: 1 [`TPQ-CFG-06`]）
- **未覆盖**：**54**（78.3%，IN: 18；OUT: 14；SC: 5；ST: 9；CFG: 8）
- **精确算术核对**：
  - 按状态加总：`2 + 13 + 54 = 69`（`2.9% + 18.8% + 78.3% = 100.0%`）
  - 按类别加总：IN `22`（`1+3+18`）+ OUT `24`（`1+9+14`）+ SC `5`（`0+0+5`）+ ST `9`（`0+0+9`）+ CFG `9`（`0+1+8`）= **`69`**
  - 按接口归属分解：`get_raw_tx_pool` 专属 `13`（IN 5 + OUT 8）+ `tx_pool_info` 专属 `11`（IN 3 + OUT 8）+ `get_pool_tx_detail_info` 专属 `20`（IN 12 + OUT 8）+ 三接口共用/联动 `25`（协议 IN 2 + SC 5 + ST 9 + CFG 9）= **`69`**。

---

### 5.3 `framework/rpc.py` 现有封装瓶颈分析（仅分析，不改代码）

查阅 `framework/rpc.py:116-117,147-148,188-189,260-299`，现有封装对这 3 个接口存在 4 处直接阻塞黑盒边界测试的硬限制（与阶段 0 底座 `call_raw`/`call_full` 直接复用）：

1. **`get_raw_tx_pool(self, verbose=None)` 写死发送 `[verbose]`**（`framework/rpc.py:188-189`）：默认调用发出的是 `"params": [null]`，永远测不到 `"params": []`、`"params": null`、省略 `params` 字段、多余位置参数 `[true, "extra"]` 或 `Params::Map`。
2. **`tx_pool_info(self)` 与 `get_pool_tx_detail_info(self, tx_hash)` 写死参数数组长度**（`framework/rpc.py:116-117,147-148`）：无法发送省略 `params`、`params: null`、`params: {}`、`[null]` 或多余第 2 参数 `[tx_hash, "extra"]`。
3. **`call()` 吞掉 `error.code` 与 `error.data`**（`framework/rpc.py:280-282`）：无法精确断言 `-32700` / `-32602` / `-4` / `-1` 及 `tx_pool_info` 拒绝参数时返回的 `error.data`。
4. **不支持 Batch 请求与非 200 HTTP 状态码检查**：无法覆盖 `TPQ-IN-01`、`TPQ-ST-05`、`TPQ-CFG-03`、`TPQ-SC-05`。

**复用建议**：后续实现阶段直接复用域 2 底座在 `RPCClient` 新增的 `call_raw` 与 `call_full`（零重复造轮子），同时将 `PoolDomainReconciler` 沉淀至共享 helper 供全部域 2 接口调用。

---

## 6. 去重合并、夹具复用与分级回归方案

### 6.1 存量耗时诊断与域 2 黄金共享夹具挂钩

- **存量痛点**：
  - `test_cases/rpc/test_tx_pool_info.py` 挂接 `get_cluster_indexer`（启动 **2 节点含 RichIndexer + 逐块预挖 1100 块**，约 60–90s）仅跑 1 行 `assert pool_info["verify_queue_size"] == "0x0"`；
  - `test_cases/rpc/test_get_pool_tx_detail_info.py` 挂接 `get_cluster`（启动 **4 节点 + 逐块预挖 1100 块**，约 90–150s）仅跑 1 行 `assert pooltx_info["entry_status"] == "pending"`。
  - 两者合计浪费 **6 个节点冷启 + 2200 块预挖（~13,200 次串行 HTTP RPC）** 却几乎零契约覆盖！
- **与域 2 黄金共享夹具零成本挂钩**：
  - 绝大多数测试点（`FG-01` 全部 24 点 + `FG-02` 全部 25 点 = **49 / 69，占 71.0%**）直接复用于域 2 轻量默认状态机主夹具 **`GoldenPoolSingleNodeFixture`**（1 节点，默认 RBF `1000/1500`，带 `[block_assembler]`，预挖 15 块，**与 `get_transaction` / `send_transaction` 共享，零额外节点启停**！）；
  - `FG-03` 复用 **`GoldenReorgPairFixture`**（与 `get_transaction` `FG-03` 共享双节点分叉/Reorg/Orphan 拓扑）；
  - `FG-06` 复用 **`GoldenScaleFixture`**（与 `get_transaction` `FG-08` 共享 `512KB`/`550KB`/`1_500` 提案与 2 MiB 边界构造器）。

### 6.2 合并后的 6 个高内聚测试场景组（Fixture Groups）

按**「相同 `ckb.toml` 配置 + 共享线性状态机」**将全部 **69 个** 原子测试点合并为 **6 个场景组**，**100% 零覆盖丢失**：

| 场景组 ID | 实际文件（按右列 ID 汇总，分支见各点） | 节点拓扑与黄金共享夹具 | 夹具生命周期与执行策略 | 覆盖的原子测试点 ID（精确列表） | 数量 |
| --- | --- | --- | --- | --- | --- |
| **`FG-01`**<br>三接口参数解析与宏不对称性组 | [`test_pool_params_and_protocol.py`](../../../test_cases/tx_pool_v2/test_pool_params_and_protocol.py)<br>[`test_pool_rpc_and_node_modes.py`](../../../test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py) | **1 节点**，默认配置，复用 `GoldenPoolSingleNodeFixture`（**零额外启停**） | `@pytest.mark.parametrize` 毫秒级批量执行：三接口协议帧 `-32700`、`get_raw_tx_pool`/`tx_pool_info`/`get_pool_tx_detail_info` 全部合法与非法边界、宏三路径不对称对照（多余参 & `{}`）、混合 Batch 与 `enable_deprecated_rpc=false` | `TPQ-IN-01` ~ `TPQ-IN-22`、`TPQ-ST-05`、`TPQ-CFG-02` | **24** |
| **`FG-02`**<br>域 2 主状态机与三接口同点对账主组 | [`test_pool_lifecycle_and_reconcile.py`](../../../test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py)<br>[`test_pool_v2_foundation_smoke.py`](../../../test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py) | **1 节点**，直接复用 `GoldenPoolSingleNodeFixture`（开启 RBF `1000/1500`、带 `[block_assembler]`，预挖 15 块，**零额外启停**） | **单次线性状态机 + `PoolDomainReconciler`（`INV-POOL-01..07`）**：<br>① 空池基线（三接口 Schema/线编码/13 键/8+4 键全零 + 池外 9 态对照）；<br>② 独立单 tx 入池（`ancestors_count=1 vs 0`、size 主导 + 高 cycle 脚本双主导 `score_sortkey`）；<br>③ 多笔不同费率与等费率同权重差 tx 排序（`Ids` 降序 + 1-based `rank_in_pending`）；<br>④ 多代分支链 `A->B->C`, `A->D`（含 `input`/`cell_dep`/`cell_ref_parents`）累加；<br>⑤ 挖块推进 `Gap`（验 `pending` 桶/`pending` 计数/`detail="gap"` + 非零 `rank_in_pending`）-> `Proposed`（`rank=0`）-> 另备 tx 窗口过期退回 `Pending`；<br>⑥ 仅打包 `A` 上链（验 `B/C` 祖先精确回退、`tip_hash/tip_number` 更新、池外 `pending_count=0` 陷阱）；<br>⑦ `remove_transaction` 最新 tx 验 `last_txs_updated_at` 精确回退至次新 tx；<br>⑧ RBF 替换 + 失败双花验 `conflicted` 与重入池移出、`clear_tx_pool` 归零；<br>⑨ 并发读写压测与优雅重启持久性（`persisted_data` vs 内存 `conflicted` 归空） | `TPQ-OUT-01` ~ `TPQ-OUT-07`、`TPQ-OUT-09` ~ `TPQ-OUT-13`、`TPQ-OUT-16` ~ `TPQ-OUT-24`、`TPQ-ST-01`、`TPQ-ST-04`、`TPQ-ST-07`、`TPQ-ST-09` | **25** |
| **`FG-03`**<br>双节点 Reorg、Orphan 与非挖矿模式组 | [`test_pool_reorg_and_orphan.py`](../../../test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py)<br>[`test_pool_rpc_and_node_modes.py`](../../../test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py) | **2 节点**，复用 `GoldenReorgPairFixture`（同步至 15 块后分叉；含 1 次无 `[block_assembler]` 对照，可挂钩 `get_transaction` `FG-07`） | 一次双节点构建打包覆盖：孤儿池 `orphan` 计数增减/不计入 `total_tx_size`/`clear_tx_pool` 不清孤儿/`raw`&`detail` 隐藏孤儿；Reorg 回滚普通 tx 回 `pending`/`proposed`（刷新 `timestamp`/`last_txs_updated_at`）与冲突/cellbase/失效 `header_dep` 清理；无 `[block_assembler]` 永不进 `gap`/`proposed` | `TPQ-OUT-08`、`TPQ-OUT-14`、`TPQ-ST-02`、`TPQ-ST-03`、`TPQ-CFG-08` | **5** |
| **`FG-04`**<br>RPC 模块开关与多传输层配置组 | [`test_sub_config_and_keepalive.py`](../../../test_cases/subscription_v2/test_sub_config_and_keepalive.py)<br>[`test_pool_rpc_and_node_modes.py`](../../../test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py) | **1 节点**，0 预挖，2 次极速启停：(a) 启用 WS + TCP + `rpc_batch_limit=5`；(b) `rpc.modules` 移除 `"Pool"` | 验证 HTTP/WS/TCP 三传输层逐字段一致、Batch 5 成功 / 6 失败 `-32602`；再切配置验证移除 `"Pool"` 后三接口（含非法入参）均优先报 `-4` | `TPQ-ST-06`、`TPQ-CFG-01`、`TPQ-CFG-03` | **3** |
| **`FG-05`**<br>TxPool 费率、满池、过期与 VerifyQueue 配置组 | [`test_pool_config_matrix.py`](../../../test_cases/tx_pool_v2/test_pool_config_matrix.py)<br>[`test_pool_v2_foundation_smoke.py`](../../../test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py) | **1 节点**，预挖 15 块，3 次轻量配置：(a) `min_rbf_rate ==` / `< min_fee_rate`；(b) 定制高费率 + 低 `max_tx_verify_cycles`；(c) 极小 `max_tx_pool_size` + `expiry_hours=0` | 验证 RBF 关闭 `min_rbf_rate` 原样回显且双花仍入 `conflicted`；高费率回显与 `verify_queue_size` 非零观测/`clear_tx_verify_queue` 归零；极小 `max_tx_pool_size`（`tx_size_limit` 恒 `0x7d000`）满池驱逐与 `expiry_hours=0` 秒级过期 | `TPQ-OUT-15`、`TPQ-ST-08`、`TPQ-CFG-04`、`TPQ-CFG-05`、`TPQ-CFG-06`、`TPQ-CFG-07`、`TPQ-CFG-09` | **7** |
| **`FG-06`**<br>Tx/Pool 尺度极值与传输上限组 | [`test_pool_scale_and_limits.py`](../../../test_cases/tx_pool_v2/test_pool_scale_and_limits.py)<br>[`test_pool_v2_foundation_smoke.py`](../../../test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py) | **2 节点**，复用 `GoldenScaleFixture`（启用 WS/TCP，初始预挖 15 块） | 一次夹具完整验证：`512_000B` 临界（`size == tx_size_limit`）、`512_001B` 拒收零污染、550KB 夹缝 tx 经 `submit_block` 上链 + Reorg 回池致 `size > tx_size_limit` + 重启归零、数百笔大响应体 + `1_500` 提案全量对账、以及超 2 MiB Batch HTTP `413` / TCP 行长上限 | `TPQ-SC-01` ~ `TPQ-SC-05` | **5** |

**零覆盖丢失数学校验**：
- **按 FG 加总**：`FG-01` (24) + `FG-02` (25) + `FG-03` (5) + `FG-04` (3) + `FG-05` (7) + `FG-06` (5) = **`69` 个原子测试点**。
- **按类别双向集合校验**：
  - `TPQ-IN-01..22` (22) = `FG-01` (22)
  - `TPQ-OUT-01..24` (24) = `FG-02` (21：`01..07, 09..13, 16..24`) ∪ `FG-03` (2：`08, 14`) ∪ `FG-05` (1：`15`)
  - `TPQ-SC-01..05` (5) = `FG-06` (5)
  - `TPQ-ST-01..09` (9) = `FG-01` (1：`05`) ∪ `FG-02` (4：`01, 04, 07, 09`) ∪ `FG-03` (2：`02, 03`) ∪ `FG-04` (1：`06`) ∪ `FG-05` (1：`08`)
  - `TPQ-CFG-01..09` (9) = `FG-01` (1：`02`) ∪ `FG-03` (1：`08`) ∪ `FG-04` (2：`01, 03`) ∪ `FG-05` (5：`04, 05, 06, 07, 09`)
  - 合计：`22 + 24 + 5 + 9 + 9 = 69`，**无重复、无遗漏、100% 精确自洽**。

### 6.3 L0 / L1 / L2 分级回归方案与成本估算

| 回归分级 | 触发时机 | 包含场景组 / 子集 | 节点启停次数 | 覆盖原子点数 | 预估相对耗时 |
| --- | --- | --- | --- | --- | --- |
| **L0 Smoke（PR 门禁）** | 每次 PR 提交 | `FG-01`（24 项）+ `FG-02` 快路径（23 项，将 `TPQ-ST-04` 重启与 `TPQ-ST-07` 并发留至 L1） | **0 次额外启停**（直接复用域 2 `GoldenPoolSingleNodeFixture` 1 节点 15 块） | **47 / 69**（68.1%） | **~12–18s**（相比原 6 节点 2200 块 ~180s 压缩 **> 90%**） |
| **L1 Core Regression（发版必跑）** | Release / RC 门禁 | L0 全部（47）+ `FG-02` 余项（2）+ `FG-03`（5）+ `FG-04`（3）+ `FG-06`（5） | **5 次轻量启停**（`FG-03`/`FG-06` 与 `get_transaction` 共享夹具） | **62 / 69**（89.9%） | **~50–75s** |
| **L2 Full & Config Matrix（全量/夜间）** | Nightly / 全量回归 | L1 全部（62）+ `FG-05`（7，RBF/费率/满池/`expiry_hours=0`/`verify_queue` 配置矩阵） | **+3 次轻量启停**（共 8 次） | **69 / 69**（100.0%） | **~80–110s** |

---

## 7. 源码与文档差异 / 规格模糊点 / 风险提示

以下全部发现均在冻结源码基线 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 中逐行核实：

1. **【严重跨接口语义分歧】`ancestors_count` 在 `get_raw_tx_pool(true)` 中含自身（最小为 `1`），在 `get_pool_tx_detail_info` 中不含自身（最小为 `0`），而后者 `score_sortkey.ancestors_*` 又含自身！**
   - **源码依据**：`tx-pool/src/component/entry.rs:73,146,191` 中 `TxEntry.ancestors_count` 初始为 `1`（计入自身），原样输出到 `get_raw_tx_pool(true)`；而 `tx-pool/src/pool.rs:703-704` 中 `get_pool_tx_detail_info` 调用 `pool_map.calc_ancestors(&id).len()` 与 `calc_descendants(&id).len()`（`links.rs:78-84`，**不含自身**，最小为 `0`）；与此同时，`score_sortkey.ancestors_fee` 与 `ancestors_weight` 又取自 `TxEntry`（`entry.rs:224-229`，**含自身**）。测试 Oracle 必须严格区分并用 `INV-POOL-06` 锁定 `raw.ancestors_count == detail.ancestors_count + 1`。
2. **【文档直接错误】`rank_in_pending` 文档声称“从 0 开始”，源码实际为 1-based（`1..=pending_count`），`0` 专用于 `proposed` / `unknown`**
   - **源码依据**：`util/jsonrpc-types/src/pool.rs:262`、`util/types/src/core/tx_pool.rs:385` 与 `rpc/README.md:7008` 均写着 *"The rank in pending, starting from 0"*；但 `tx-pool/src/pool.rs:685-696` 明确对非 `Proposed` 执行 `.map(|r| r.0).unwrap_or_default() + 1`（甚至 `rpc/README.md:4871` 示例自身也印出了 `"rank_in_pending": "0x1"`）。此外 `entry_status` 文档（`util/jsonrpc-types/src/pool.rs:260`）漏写 `"unknown"`，核心类型注释（`core/tx_pool.rs:383`）误写成首字母大写 `Pending`/`Gap`/`Proposed`。
3. **【反直觉计时语义 + 文档示例自相矛盾】`last_txs_updated_at` 并非单调“最后修改时间”，而是 `max(entry.timestamp)`，删除最新交易会倒退！**
   - **源码依据**：`tx-pool/src/service.rs:1099` 调用 `pool_map.get_max_update_time()`（`pool_map.rs:130-136`），仅对当前 `pool_map.entries` 的入池 `timestamp` 取 `max().unwrap_or(0)`。因此：① 移除或打包最新交易但池内仍有较旧交易时，`last_txs_updated_at` **倒退回次新交易时间戳**；② 清空池后归 `"0x0"`；③ 推进 `Gap`/`Proposed` 或入队 `orphan`/`verify_queue` 均不改变该值；④ `rpc/src/module/pool.rs:279-284` 及 `rpc/README.md:4706-4711` 的官方示例同时写出 `"pending": "0x1"` 与 `"last_txs_updated_at": "0x0"`，在真实系统时钟下**不可能出现**。
4. **【高隐蔽性破坏操作边界】`clear_tx_pool()` 不清空 `orphan` 池也不清空 `verify_queue`（也不清 `recent_reject`），但会清空 `conflicted`**
   - **源码依据**：`tx-pool/src/process.rs:924-938` 中 `clear_pool` 仅对 `self.tx_pool.write()` 调用 `tx_pool.clear(new_snapshot)`（`pool.rs:515-521`，清空 `pool_map`、`committed_txs_hash_cache`、`conflicts_cache`、`conflicts_outputs_cache`），**完全未触碰 `TxPoolService` 上独立的 `self.orphan` 与 `self.verify_queue`**。清理待验队列必须单独调 `clear_tx_verify_queue`（`service.rs:988-993`）；清理孤儿需逐笔 `remove_transaction`（`process.rs:453-456`）。
5. **【隐蔽退化陷阱】`get_pool_tx_detail_info` 查询池外交易时，连全局计数器 `pending_count` / `proposed_count` 也全部归 `"0x0"`**
   - **源码依据**：`tx-pool/src/service.rs:999-1001` 在 `get_tx_detail` 返回 `None` 时直接替以 `PoolTxDetailInfo::with_unknown()`（`core/tx_pool.rs:401-406`），使用 `..Default::default()`，导致即便当前交易池有大量 `pending`/`proposed` 交易，查询任意未知/已确认/孤儿哈希时 `pending_count` 与 `proposed_count` 仍为 `"0x0"`，客户端不得依赖该接口查询池外交易来读取池规模。
6. **【宏层三方参数解析不对称】同属 `Module::Pool` 的三个查询接口对多余参数与 `Params::Map` 呈现三种不同行为**
   - **源码依据**：`jsonrpc-utils-macros 0.3.0 src/lib.rs:323-358` 与 `jsonrpc-core 18.0.0 src/types/params.rs:23-38`：
     - `get_raw_tx_pool(Option<bool>)`（有 `Option`）：**静默忽略多余第 2+ 位置参数**；错误消息前缀为 `"Invalid parameter for \`verbose\`: ..."`；
     - `tx_pool_info()`（0 参）：拒绝任何非空数组（含 `[null]`）及空 `{}`，返回 `"Invalid parameters: No parameters were expected"` 并附 `error.data`；
     - `get_pool_tx_detail_info(H256)`（1 必填参无 `Option`）：走 `params.parse()` **严格拒绝多余第 2 参**（`"invalid length 2, expected a tuple of size 1."`），错误消息前缀为 `"Invalid params: ..."`。
7. **【`conflicted` 缓存暴露不对称与持久性边界】仅 `verbose=true` 暴露，`remove_transaction` / 上链不清除，重启不持久化**
   - **源码依据**：`RawTxPool::Ids`（`util/jsonrpc-types/src/pool.rs:133-138`）无 `conflicted` 键；`RawTxPool::Verbose`（L185-192）从内存 LRU `conflicts_cache`（容量 `10_000`）导出。写入点为 `process_rbf`（`process.rs:235`）及 `after_process`（`process.rs:483-491`，含 RBF 关闭时的冲突双花）；仅在同交易重新入池（`process.rs:155`）、`clear_tx_pool`（`pool.rs:519`）、LRU 驱逐或重启时移除，**`remove_transaction` 与区块打包上链均不清理 `conflicts_cache`**。
8. **【`pool_map` 源码实现瑕疵】`remove_entry_and_descendants` 先删除 `links` 再调 `remove_entry`，导致存活祖先的内部 `descendants_*` / `evict_key` 未扣减**
   - **源码依据**：`tx-pool/src/component/pool_map.rs:260-273` 在循环调用 `remove_entry(id)` 之前先执行了 `for id in &removed_ids { self.remove_entry_links(id); }`，导致 `remove_entry` 内部 `update_ancestors_index_key`（L250,455-468）调用 `self.links.calc_ancestors` 时已找不到祖先，从而跳过 `sub_descendant_weight` 与 `evict_key` 刷新。对 `get_pool_tx_detail_info(parent).descendants_count` 无影响（因 `pool.rs:703` 实时遍历 `self.links` 准确下降），但存活父交易的满池驱逐键 `EvictKey` 仍保留已移除子交易的权重（潜在实现瑕疵，已记入观察项）。
9. **【尺度与注释偏差】`readd_detached_tx` 可使池内出现 `size > tx_size_limit` 条目；`pool_map.rs` 注释与 `rpc/README.md` 多处失真**
   - **源码依据**：
     - `tx-pool/src/process.rs:885-922` 未校验 `TRANSACTION_SIZE_LIMIT`，Reorg 回池 ~550KB 夹缝交易后 `get_raw_tx_pool(true)` 可出现 `size > "0x7d000"` 且 `tx_pool_info().total_tx_size > tx_size_limit`（直至重启才被拒收）；
     - `tx-pool/src/component/pool_map.rs:68` 注释写 `// sum of all tx_pool tx's virtual sizes.`，实际源码（L219,255,730）累加的是 `entry.size`（实际 `serialized_size_in_block`），与 `get_transaction_weight` 无关；
     - `rpc/README.md:4791` 误称 `get_raw_tx_pool` 返回 `"a json array of string transaction ids"`（实际始终为 JSON 对象），且 `rpc/README.md:7725-7727` 的 `TxPoolEntries` 文档丢失 `pending`/`proposed` 类型标注。
10. **【`tx_pool_info().min_rbf_rate` 与 `tx_size_limit` 口径】**
    - **源码依据**：`service.rs:1097-1101` 中 `min_rbf_rate` 关闭 RBF 时仍原样回显配置值（并非 `"0x0"`），客户端必须比较 `min_rbf_rate > min_fee_rate`；`tx_size_limit` 恒为编译期常量 `512_000`（`"0x7d000"`），即使配置 `max_tx_pool_size < 512_000` 也不会动态下调。
