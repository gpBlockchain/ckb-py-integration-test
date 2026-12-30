# CKB RPC 区块、区块头与过滤器查询 9 接口源码级黑盒测试分析文档

> **用例定位**：原子点末列列出实际 pytest 节点、参数及关键断言；同一行的各个分支共同验证该点。[读取与校验](../verify-ckb-py.md#case-links)。存量审计和 FG 规划不是当前用例清单。

> **文档性质**：域 1（规范链与区块域 `CHAIN`）核心只读查询接口簇终版黑盒测试分析卡（`docs/test-design/rpc/chain_blocks_and_headers.md`），对应 `gpBlockchain/ckb-py-integration-test` Issue `#46`（`[1.A.1][Analysis]`，Parent: `#45`）。  
> **分析日期**：2026-12-23  
> **覆盖接口（9 个 `Chain` 模块只读接口）**：`get_block`、`get_block_by_number`、`get_header`、`get_header_by_number`、`get_block_hash`、`get_tip_header`、`get_tip_block_number`、`get_fork_block`、`get_block_filter`  
> **所属状态域**：**域 1（规范链与区块域 `CHAIN`）**  
> **挂钩跨接口不变量**：`INV-CHAIN-01`、`INV-CHAIN-02`、`INV-CHAIN-03`、`INV-CHAIN-04`、`INV-CHAIN-05`  
> **挂钩黄金闭环**：`E2E-01`、`E2E-03`、`E2E-04`、`E2E-05`  
> **严格溯源**：本文全部函数签名、参数反序列化分支、存在性短路次序、出参 Schema、Molecule 线编码、Freezer 冷存储回读、GCS 过滤器算法及 `[store]` 缓存联动均直接核验自冻结源码基线 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 与目标测试仓真实代码。

---

## 1. 接口契约与源码基线

### 1.1 源码与测试仓库基线

| 仓库 / 来源 | 分支 / 标签 | Commit SHA | 用途与核验范围 |
| --- | --- | --- | --- |
| `nervosnetwork/ckb`（公开基线） | `develop` | `81a97850650efb68620ae9796b52d5b3c56fd60a` | 主源码核验基线（下文未特别标注的源码路径与行号均核验自该精确提交） |
| `nervosnetwork/ckb-py-integration-test`（存量审计基线） | `0.211.0`（`rewrite/blackbox-v2` 起点） | `64c34a248d2e5559f2cd06260df44e1ee9725efb` | 第 5 节存量覆盖 Gap Analysis 主基线（同时标注 `rewrite/blackbox-v2` 已落地的底座能力与 `tx_pool_v2/` 附带引用） |
| 参数反序列化依赖 | `jsonrpc-utils-macros 0.3.0` / `jsonrpc-core 18.0.0` | `Cargo.lock` 锁定版本 | 核验 `#[rpc(openrpc)]` 对 3 类方法签名（有可选参 / 零参数 / 仅必填参）的差异化参数解析与多余位置参数处理 |
| HTTP / TCP Server 依赖 | `axum 0.8.9` / `tokio-util` `LinesCodec` | `Cargo.lock` 锁定版本 | 核验 HTTP 默认 2 MiB `DefaultBodyLimit`、TCP 2 MiB `LinesCodec` 行长限制与 `rpc.max_request_body_size` 未挂载问题（`rpc/src/server.rs:119-129,165`） |

> **核心核验源码清单**：`rpc/src/module/chain.rs`、`rpc/src/service_builder.rs`、`rpc/src/server.rs`、`rpc/src/error.rs`、`store/src/store.rs`、`store/src/db.rs`、`store/src/cache.rs`、`store/src/transaction.rs`、`store/src/write_batch.rs`、`freezer/src/freezer.rs`、`shared/src/shared.rs`、`shared/src/shared_builder.rs`、`chain/src/verify.rs`、`block-filter/src/filter.rs`、`util/types/src/utilities/block_filter.rs`、`util/gen-types/schemas/blockchain.mol`、`util/jsonrpc-types/src/blockchain.rs`、`util/jsonrpc-types/src/lib.rs`、`util/jsonrpc-types/src/uints.rs`、`util/app-config/src/configs/store.rs`、`util/app-config/src/legacy/store.rs`、`util/launcher/src/lib.rs`。

---

### 1.2 RPC 模块归属、开关与传输层

- **9 个方法名与声明/实现精确行号**（均位于 `rpc/src/module/chain.rs`）：
  1. `get_block`：声明 `L182-188`；实现 `L1633-1643` → 内部辅助 `get_block_by_hash` `L2282-2327`
  2. `get_block_by_number`：声明 `L316-322`；实现 `L1645-1669` → `get_block_by_hash` `L2282-2327`
  3. `get_header`：声明 `L395-400`；实现 `L1671-1696`
  4. `get_header_by_number`：声明 `L476-481`；实现 `L1698-1731`
  5. `get_block_filter`：声明 `L530-531`；实现 `L1733-1748`
  6. `get_block_hash`：声明 `L704-705`；实现 `L1783-1789`
  7. `get_tip_header`：声明 `L770-771`；实现 `L1791-1806`
  8. `get_tip_block_number`：声明 `L873-874`；实现 `L1845-1847`
  9. `get_fork_block`：声明 `L1317-1322`；实现 `L2120-2146`
- **模块归属与开关**：
  - 全部 9 个接口同属 **`Module::Chain`**（通过 `ServiceBuilder::enable_chain` 挂载：`rpc/src/service_builder.rs:56-59`），默认 `resource/ckb.toml:185-188` 启用 `"Chain"`。
  - 若 `rpc.modules` 移除 `"Chain"`，`ServiceBuilder::update_disabled_methods("Chain", ...)`（`service_builder.rs:289-303`）注册恒返回错误的同步方法，**在任何入参反序列化之前**直接返回错误码 **`-4`**（`RPCError::RPCModuleIsDisabled`，`rpc/src/error.rs:51,249-263`），消息精确为：
    `"RPCModuleIsDisabled: This RPC method is in the module \`Chain\`. Please modify \`rpc.modules\` in ckb.toml and restart the ckb node to enable it."`
- **废弃开关（`rpc.enable_deprecated_rpc`）**：9 个方法均不带 `"deprecated."` 前缀（`service_builder.rs:25,272-286`），**均非废弃接口**，不受 `-2`（`Deprecated`）影响。
- **后台服务依赖**：
  - 前 8 个接口仅依赖 `Shared::snapshot()`（`Arc<Snapshot>`，始终可用）；
  - **`get_block_filter`** 读取 `self.shared.store()`（`ChainDB`），其底层数据 `COLUMN_BLOCK_FILTER` / `COLUMN_BLOCK_FILTER_HASH` 仅在 `network.support_protocols` 包含 `"Filter"` 时由 `Launcher::start_block_filter`（`util/launcher/src/lib.rs:273-283`）启动后台 `BlockFilterService` 异步构建。
- **支持传输与批量/体长限制**：
  - HTTP `POST /`（或任意 `/{*path}`，`rpc/src/server.rs:111-121`；`GET` 返回 `405 Method Not Allowed`，L211-216）；HTTP 请求体受 `axum 0.8.9` 默认 `DefaultBodyLimit` **2 MiB** 限制（返 `413 Payload Too Large`），`rpc.max_request_body_size` 未挂载（L119-129,218-221）；HTTP 响应体不受该 2 MiB 请求限流影响；
  - 可选 WebSocket（`rpc.ws_listen_address`，L70-78）与行分隔 TCP（`rpc.tcp_listen_address`，L80-88,156-202，`LinesCodec::new_with_max_length(2 * 1024 * 1024)` 硬编码 **2 MiB** 解码行上限，L165）；
  - Batch 请求受 `rpc.rpc_batch_limit` 限制（L53-55,274-282），超限返回 `-32602`（`"batch size is too large, expect it less than: <limit>"`）。

---

### 1.3 底层完整调用链

```text
HTTP / WS / TCP 请求
  │
  ▼ (1) 传输与 JSON-RPC 2.0 帧解析: rpc/src/server.rs:119-129,165,218-298 (handle_jsonrpc)
  │     - HTTP GET / -> 405 Method Not Allowed (L211-216)
  │     - HTTP body > Axum DefaultBodyLimit (2 MiB) -> 413 Payload Too Large (未挂载 rpc.max_request_body_size)
  │     - TCP 单行请求 > LinesCodec 2 MiB -> 行解码报错/断连 (L165)
  │     - 非 UTF-8 / 非法 JSON -> -32700 Parse error (L231-255)；标量 params → -32600 Invalid request
  │     - Batch 长度 > rpc_batch_limit -> -32602 Invalid params (L275-282)
  │
  ▼ (2) 模块开关与 #[rpc(openrpc)] 三路径参数反序列化 (service_builder.rs:289-303; jsonrpc-utils-macros 0.3.0 lib.rs:311-358):
  │     - 若 Chain 模块未启用 -> 短路返回 -4 RPCModuleIsDisabled（早于参数校验）
  │     ┌── [路径 A: optional_params > 0] (6 接口: get_block, get_block_by_number, get_header, get_header_by_number, get_tip_header, get_fork_block)
  │     │     • 接受 Params::Array / Params::None；Params::Map 返 -32602 ("Invalid params: invalid type map, expect an array or null")
  │     │     • 按 arr.next() 顺序从左到右解析；必填参缺失返 -32602 ("Missing required parameter `<name>`")
  │     │     • **静默忽略多余尾部位置参数** (如 get_block 第 4 参、get_header 第 3 参、get_tip_header 第 2 参)
  │     ├── [路径 B: no_params = true] (1 接口: get_tip_block_number)
  │     │     • params.expect_no_params() -> 仅接受省略 / null / []；非空数组(含 [null]) 或任意 Map(含 {}) 返 -32602 ("Invalid parameters: No parameters were expected")
  │     └── [路径 C: 仅必填参] (2 接口: get_block_hash, get_block_filter)
  │           • params.parse::<(T,)>() -> 严格 1 元组：省略 / null / [] / Map / **多余第 2+ 参** 均严格拒收 -32602
  │
  ▼ (3) ChainRpcImpl 业务路由与存储视图 (rpc/src/module/chain.rs:1633-1847, 2120-2146, 2282-2327):
  │     ┌── [A] get_block / get_block_by_number (DEFAULT_BLOCK_VERBOSITY_LEVEL = 2, L1627)
  │     │     1) get_block_by_number 先查 snapshot.get_block_hash(num) (COLUMN_INDEX) -> None 则**直接返回 Ok(None)**（不校验 verbosity！）
  │     │     2) get_block_by_hash 先查 snapshot.is_main_chain(&hash) (COLUMN_INDEX) -> false 则**直接返回 Ok(None)**（不校验 verbosity！）
  │     │     3) verbosity 分支 (L2301-2311):
  │     │          • 2 (或省略/null): snapshot.get_block(&hash) -> **0 < num < freezer.number() 走 Freezer 回读** (store.rs:42-54)；
  │     │                             否则读 cache.headers + COLUMN_BLOCK_BODY + cache.block_{uncles,proposals,extensions} (store.rs:55-70)
  │     │          • 0: snapshot.get_packed_block(&hash) -> **【源码缺陷】未检查 self.freezer()！** 直读 COLUMN_BLOCK_HEADER/BODY + cache.block_{uncles,proposals,extensions} (store.rs:498-543)
  │     │          • 其他 u32 (含 1!): Err(-32602 "InvalidParams: invalid verbosity level")
  │     │     4) with_cycles.unwrap_or(false) (L2314-2325):
  │     │          • false -> BlockResponse::Regular(block) (直接返回 BlockView 或 HexString)
  │     │          • true  -> 查 snapshot.get_block_ext(&hash).and_then(|ext| ext.cycles) -> BlockResponse::WithCycles({ block, cycles })
  │     │     5) get_block_by_number 若最终 ret == Ok(None) -> Err(-201 ChainIndexIsInconsistent, L1658-1667)
  │     │
  │     ├── [B] get_header / get_header_by_number / get_tip_header (DEFAULT_HEADER_VERBOSITY_LEVEL = 1, L1628)
  │     │     1) get_header 先查 is_main_chain -> false 直接 Ok(None)（不校验 verbosity）；
  │     │        get_header_by_number 先查 get_block_hash(num) -> None 直接 Ok(None)（不校验 verbosity）；
  │     │        get_tip_header 直接读 snapshot.tip_header()（内存无 DB I/O，永不返回 None）
  │     │     2) verbosity 分支:
  │     │          • 1 (或省略/null): get_block_header (走 cache.headers -> COLUMN_BLOCK_HEADER) -> HeaderView (12 键)
  │     │          • 0: get_packed_block_header (绕过 cache.headers 直读 COLUMN_BLOCK_HEADER) -> 固定 208B struct Header hex
  │     │          • 其他 u32 (含 2!): Err(-32602 "InvalidParams: invalid verbosity level")
  │     │     3) get_header_by_number 若 header 读取为 None -> Err(-201 ChainIndexIsInconsistent, L1724-1730)
  │     │
  │     ├── [C] get_block_hash / get_tip_block_number
  │     │     • get_block_hash: snapshot.get_block_hash(num) -> 读 COLUMN_INDEX (store.rs:266-270) -> Option<H256>
  │     │     • get_tip_block_number: snapshot.tip_header().number() -> 纯内存读取 -> BlockNumber (Uint64)
  │     │
  │     ├── [D] get_fork_block (L2120-2146, DEFAULT_BLOCK_VERBOSITY_LEVEL = 2)
  │     │     1) **反向守卫**：if snapshot.is_main_chain(&hash) { return Ok(None); }（主链块短路返回 null，不校验 verbosity！）
  │     │     2) 非主链块（含真实侧链块与不存在哈希）校验 verbosity:
  │     │          • 2: snapshot.get_block(&hash) -> ResponseFormat::Json(BlockView)
  │     │          • 0: snapshot.get_packed_block(&hash) -> ResponseFormat::Hex(packed::Block)
  │     │          • 其他 u32 (含 1!): Err(-32602 "InvalidParams: invalid verbosity level")
  │     │
  │     └── [E] get_block_filter (L1733-1748)
  │           • **唯一不走 Snapshot**：直读 let store = self.shared.store(); (ChainDB)
  │           • if !store.is_main_chain(&hash) { return Ok(None); }
  │           • 读 COLUMN_BLOCK_FILTER -> Some(data) 时再读 COLUMN_BLOCK_FILTER_HASH (.expect("stored filter hash"))
  │           • 后台由 BlockFilterService (block-filter/src/filter.rs:45-172) 监听 notify_new_block 异步写入
  │
  ▼ (4) 响应序列化: util/jsonrpc-types/src/blockchain.rs & lib.rs
        - 除 BlockView.extension 标注 #[serde(default, skip_serializing_if = "Option::is_none")] (L1060) 外，
          其余全部响应结构体均无 skip_serializing_if，缺省 Option 显式输出 JSON null（含 BlockWithCyclesResponse.cycles）
```

---

### 1.4 9 接口完整入参契约

```rust
// rpc/src/module/chain.rs:182-188, 316-322, 395-400, 476-481, 530-531, 704-705, 770-771, 873-874, 1317-1322
fn get_block(&self, block_hash: H256, verbosity: Option<Uint32>, with_cycles: Option<bool>) -> Result<Option<BlockResponse>>;
fn get_block_by_number(&self, block_number: BlockNumber, verbosity: Option<Uint32>, with_cycles: Option<bool>) -> Result<Option<BlockResponse>>;
fn get_header(&self, block_hash: H256, verbosity: Option<Uint32>) -> Result<Option<ResponseFormat<HeaderView>>>;
fn get_header_by_number(&self, block_number: BlockNumber, verbosity: Option<Uint32>) -> Result<Option<ResponseFormat<HeaderView>>>;
fn get_block_hash(&self, block_number: BlockNumber) -> Result<Option<H256>>;
fn get_tip_header(&self, verbosity: Option<Uint32>) -> Result<ResponseFormat<HeaderView>>;
fn get_tip_block_number(&self) -> Result<BlockNumber>;
fn get_fork_block(&self, block_hash: H256, verbosity: Option<Uint32>) -> Result<Option<ResponseFormat<BlockView>>>;
fn get_block_filter(&self, block_hash: H256) -> Result<Option<BlockFilter>>;
```

| RPC 方法 | 宏分发路径 | 位置 0 参数 | 位置 1 参数 | 位置 2 参数 | 合法 `verbosity` 集合与默认值 | 多余尾部位置参数行为 |
| --- | :---: | --- | --- | --- | --- | --- |
| `get_block` | **Path A** | `block_hash: H256`（必填） | `verbosity: Option<Uint32>` | `with_cycles: Option<bool>`（默认 `false`） | `{0, 2}`，默认 **`2`**（`1` 报 `-32602`） | **静默忽略**第 4+ 参 |
| `get_block_by_number` | **Path A** | `block_number: BlockNumber` (`Uint64`，必填) | `verbosity: Option<Uint32>` | `with_cycles: Option<bool>`（默认 `false`） | `{0, 2}`，默认 **`2`**（`1` 报 `-32602`） | **静默忽略**第 4+ 参 |
| `get_header` | **Path A** | `block_hash: H256`（必填） | `verbosity: Option<Uint32>` | — | `{0, 1}`，默认 **`1`**（`2` 报 `-32602`） | **静默忽略**第 3+ 参 |
| `get_header_by_number` | **Path A** | `block_number: BlockNumber` (`Uint64`，必填) | `verbosity: Option<Uint32>` | — | `{0, 1}`，默认 **`1`**（`2` 报 `-32602`） | **静默忽略**第 3+ 参 |
| `get_block_hash` | **Path C** | `block_number: BlockNumber` (`Uint64`，必填) | — | — | 无 | **严格拒绝** `-32602` |
| `get_tip_header` | **Path A** | `verbosity: Option<Uint32>`（可选） | — | — | `{0, 1}`，默认 **`1`**（`2` 报 `-32602`） | **静默忽略**第 2+ 参 |
| `get_tip_block_number` | **Path B** | 无参数 | — | — | 无 | **严格拒绝** `-32602` |
| `get_fork_block` | **Path A** | `block_hash: H256`（必填） | `verbosity: Option<Uint32>` | — | `{0, 2}`，默认 **`2`**（`1` 报 `-32602`） | **静默忽略**第 3+ 参 |
| `get_block_filter` | **Path C** | `block_hash: H256`（必填） | — | — | 无 | **严格拒绝** `-32602` |

> **通用类型反序列化规则（核验自源码）**：
> - **`H256`**：`util/fixed-hash/core/src/serde.rs:37-59` + `std_str.rs:26-37`，要求小写 `"0x"` 前缀 + 精确 64 位十六进制字符（允许 `0-9a-fA-F`），禁止前后空白与超长字符串。
> - **`BlockNumber` (`Uint64`) / `Uint32`**：`util/jsonrpc-types/src/uints.rs:56-79`，要求 `"0x"` 前缀、禁止冗余前导零（仅 `"0x0"` 允许单零）、允许大小写 hex；但底层 `from_str_radix(&value[2..], 16)` 接受前导正号（如 `"0x+1"`），禁止裸 JSON 整数。
> - **`Option<bool>`**：仅接受 JSON 布尔 `true` / `false` 或 `null`（或省略）。

---

### 1.5 完整出参 Schema

#### 1.5.1 `BlockResponse`（`get_block` / `get_block_by_number`）与 `ResponseFormat<BlockView>`（`get_fork_block`）

定义位于 `util/jsonrpc-types/src/blockchain.rs:1004-1062` 与 `util/jsonrpc-types/src/lib.rs:79-124`。

| 形态 | 触发参数 | 顶层 JSON 结构 | 精确键集合与字段说明 |
| --- | --- | --- | --- |
| **形态 1**：`Regular(Json)` | `verbosity ∈ {null, 2}` × `with_cycles ∈ {null, false}`（以及 `get_fork_block` `verbosity ∈ {null, 2}`） | `BlockView` 对象（或 `null`） | 4 键或 5 键：`header` (`HeaderView`), `uncles` (`Vec<UncleBlockView>`), `transactions` (`Vec<TransactionView>`), `proposals` (`Vec<ProposalShortId>`), **`extension` (`Option<JsonBytes>`, 标注 `skip_serializing_if = "Option::is_none"`，无扩展时省略该键！)** |
| **形态 2**：`Regular(Hex)` | `verbosity == 0` × `with_cycles ∈ {null, false}`（以及 `get_fork_block` `verbosity == 0`） | `JsonBytes` 字符串（或 `null`） | `0x` + 偶数位全小写 hex 编码的 molecule `table Block`（无 extension，4 字段）或 `table BlockV1`（有 extension，5 字段，`store.rs:524-540`） |
| **形态 3**：`WithCycles(Json)` | `verbosity ∈ {null, 2}` × `with_cycles == true` | `BlockWithCyclesResponse` 对象（或 `null`） | 固定 2 键：`{"block": BlockView, "cycles": Vec<Cycle> \| null}`；无 `skip_serializing_if`，`cycles == None` 时显式输出 `"cycles": null` |
| **形态 4**：`WithCycles(Hex)` | `verbosity == 0` × `with_cycles == true` | `BlockWithCyclesResponse` 对象（或 `null`） | 固定 2 键：`{"block": "0x<HexBlock>", "cycles": Vec<Cycle> \| null}` |

#### 1.5.2 `HeaderView` 与 `ResponseFormat<HeaderView>`（`get_header` / `get_header_by_number` / `get_tip_header`）

定义位于 `util/jsonrpc-types/src/blockchain.rs:738-828` 与 `util/gen-types/schemas/blockchain.mol:71-87`。

| 字段名 | Rust / JSON 类型 | `verbosity=0` Molecule `struct Header` 精确字节偏移（固定 **208 字节**） | 格式与语义说明 |
| --- | --- | :---: | --- |
| `version` | `Version` (`Uint32`) / `string` | `[0..4]`（4B LE） | 区块版本号（如 `"0x0"`） |
| `compact_target` | `Uint32` / `string` | `[4..8]`（4B LE） | 难度目标压缩编码 |
| `timestamp` | `Timestamp` (`Uint64`) / `string` | `[8..16]`（8B LE） | Unix 毫秒时间戳 |
| `number` | `BlockNumber` (`Uint64`) / `string` | `[16..24]`（8B LE） | 区块高度，创世块 `"0x0"` |
| `epoch` | `EpochNumberWithFraction` (`Uint64`) / `string` | `[24..32]`（8B LE） | `[56..64]=0, [40..56]=length, [24..40]=index, [0..24]=number` |
| `parent_hash` | `H256` / `string` | `[32..64]`（32B） | 父块头哈希（创世块为全零 `0x00..00`） |
| `transactions_root` | `H256` / `string` | `[64..96]`（32B） | `blake2b(raw_txs_merkle_root \|\| witnesses_merkle_root)` |
| `proposals_hash` | `H256` / `string` | `[96..128]`（32B） | 空提案为 `0x00..00`，否则为串联提案 ID 的 `blake2b_256` |
| `extra_hash` | `H256` / `string` | `[128..160]`（32B） | `uncles_hash` 与可选 `extension_hash` 的组合承诺 |
| `dao` | `Byte32` / `string` | `[160..192]`（32B） | 4 个 64-bit 小端字段 `(C_i, AR_i, S_i, U_i)` |
| `nonce` | `Uint128` / `string` | `[192..208]`（16B LE） | PoW Nonce（无冗余前导零 hex，如 `"0x0"`） |
| `hash` | `H256` / `string` | 不在线编码中，由 `blake2b_256(Header[0..208])` 实时算出 | 仅 `verbosity=1` JSON 包含（总计精确 12 键） |

> **关键发现**：`rpc/src/module/chain.rs:346,423,723` 的文档注释误写为 `schema table Header`，实则在 `util/gen-types/schemas/blockchain.mol:84-87` 中 `Header` 是定长 **`struct Header`**（无 molecule table 头与偏移表），因此 `verbosity=0` 响应长度**恒为精确 208 字节 = 418 字符（`"0x"` + 416 小写 hex）**！

#### 1.5.3 `BlockFilter`（`get_block_filter`）与标量返回（`get_block_hash` / `get_tip_block_number`）

- **`get_block_filter`** → `Option<BlockFilter>`（`util/jsonrpc-types/src/blockchain.rs:1404-1410`）：非空时固定 2 键：
  - `data`: `JsonBytes`（`0x` 前缀全小写偶数位 hex）— Golomb-Coded Set（`SipHasher24Builder::new(0, 0)`, `M = 784931`, `P = 19`，`util/types/src/utilities/block_filter.rs:4,63-65`），收录块内所有非 cellbase 交易 input cell 的 `lock_hash`/可选 `type_hash`，以及块内所有交易（含 cellbase）output cell 的 `lock_hash`/可选 `type_hash`（L22-41）。
  - `hash`: `Byte32`（`0x` + 64 位全小写 hex）— **真实公式**（`block_filter.rs:50-61`）：
    `blake2b_256(parent_block_filter_hash || blake2b_256(raw_filter_data_bytes))`（创世块 `parent_block_filter_hash = 0x00..00`，`block-filter/src/filter.rs:138-139`；注：`blockchain.rs:1408` 文档注释漏写了内层对 `filter_data` 的哈希）。
- **`get_block_hash`** → `Option<H256>`：`0x` + 64 位全小写 hex 或 `null`。
- **`get_tip_block_number`** → `BlockNumber` (`Uint64`)：`0x` 前缀全小写无冗余前导零 hex（非空）。

---

## 2. 入参逐字段边界分析表

> 共 **24 个** 原子测试点（`CBH-IN-01` ~ `CBH-IN-24`）。除显式多错优先级哨兵外，严格遵循**单错隔离原则（One-Fault Isolation）**，其余参数均保持 100% 合法。

| 测试点 ID | 目标字段 / 适用接口 | 输入构造（JSON-RPC `params` 或 HTTP 请求） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CBH-IN-01` | JSON-RPC 协议帧（9 接口通用） | (a) 畸形 JSON body `{"jsonrpc":"2.0",` 与非法 UTF-8 字节流；<br>(b) 标量 `params`（`"0x0"`, `123`）；<br>(c) HTTP `GET /` | 协议帧解析与 HTTP 方法边界 | (a) HTTP 200 JSON-RPC 错误 `-32700`（`Parse error`，`rpc/src/server.rs:231-255`）；<br>(b) HTTP 200 + `-32600`（`Invalid request`）；<br>(c) HTTP `405 Method Not Allowed`（`server.rs:211-216`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_01_protocol_framing_and_http_get` → `_assert_protocol_framing` |
| `CBH-IN-02` | Path A 必填缺失与 `Params::Map`（`get_block`, `get_block_by_number`, `get_header`, `get_header_by_number`, `get_tip_header`, `get_fork_block`） | (a) 6 接口传 `Params::Map`（如 `{"block_hash": "<H>"}`, `{"verbosity": "0x1"}`, `{}`）；<br>(b) 5 个含必填参接口传 `params: []` 或完全省略 `params` | 命名参数与缺必填参数 | (a) 6 接口均返回 `-32602`，message 含 `"Invalid params: invalid type map, expect an array or null"`；<br>(b) 5 接口均返回 `-32602`，message 精确为 `"Missing required parameter \`block_hash\`"` 或 `"Missing required parameter \`block_number\`"`（`jsonrpc-utils-macros 0.3.0 lib.rs:328-337`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_02_path_a_missing_required_and_params_map` → `assert_jsonrpc_error(-32602)` |
| `CBH-IN-03` | Path A 多余尾部位置参数（上述 6 接口） | `get_block([H, "0x2", false, "extra"])`、`get_block_by_number(["0x0", "0x2", false, 999])`、`get_header([H, "0x1", "extra"])`、`get_header_by_number(["0x0", "0x1", null])`、`get_tip_header(["0x1", "extra"])`、`get_fork_block([FORK_H, "0x2", "extra"])` | 宏行为锁定（静默忽略） | **全部成功返回**对应正常结果（`jsonrpc-utils-macros 0.3.0 lib.rs:323-353` 对 `optional_params > 0` 仅按序消费声明的 N 项，不校验数组尾余项；作为未来宏升级回归哨兵） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_03_path_a_trailing_extra_positional_args_ignored` → `with_extra == baseline` |
| `CBH-IN-04` | Path B 零参数边界（`get_tip_block_number`） | (a) 合法：省略 `params`、`params: null`、`params: []`；<br>(b) 非法：`params: [null]`、`params: ["0x0"]`、`params: [0]`、`params: {}`、`params: {"a": 1}` | 零参方法严格校验 | (a) 3 种均成功返回相同 tip 高度 hex；<br>(b) 全部返回 `-32602`，message 含 `"Invalid parameters: No parameters were expected"`（`jsonrpc-core 18.0.0 params.rs:32-38`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_04_get_tip_block_number_zero_param_boundaries` → `assert_jsonrpc_error(-32602)` |
| `CBH-IN-05` | Path C 严苛单参边界（`get_block_hash`, `get_block_filter`） | (a) 省略 `params`、`params: null`、`params: []`、`params: {}`、`params: {"block_number":"0x0"}`；<br>(b) 多余第 2 参：`get_block_hash(["0x0", null])`、`get_block_hash(["0x0", "extra"])`、`get_block_filter([H, null])`、`get_block_filter([H, "0x0"])` | 严苛 1 元组校验（与 Path A 对比） | (a)(b) **全部严格拒收**，返回 `-32602`（`lib.rs:356-358` → `params.parse::<(T,)>()` 严格校验长度 == 1，与 Path A 静默忽略形成显式对照） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_05_path_c_strict_single_param_boundaries` → `_assert_strict_one_tuple` |
| `CBH-IN-06` | `get_tip_header` 零必填 + 1 可选参缺省等价类 | 省略 `params`、`params: null`、`params: []`、`params: [null]`、`params: ["0x1"]` | 缺省等价类 | 5 种调用返回**逐字段完全相同**的 `HeaderView`（`DEFAULT_HEADER_VERBOSITY_LEVEL = 1`，`chain.rs:1628,1792-1798`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_06_get_tip_header_default_equivalences` → `assert_header_view_schema` |
| `CBH-IN-07` | `block_hash: H256`（`get_block`, `get_header`, `get_fork_block`, `get_block_filter`） | 将已知主链/侧链合法 `block_hash` 分别以全小写、全大写 `"0x" + HEX.upper()`、大小写混合形式传入 4 接口 | 合法等价类（大小写不敏感） | 4 接口均命中同一目标区块（`util/fixed-hash/core/src/std_str.rs:33`），且所有输出中的哈希字段规范为**全小写** | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_07_block_hash_case_insensitivity` → `assert_block_view_schema` |
| `CBH-IN-08` | `block_hash: H256`（4 接口） | 全零下边界 `"0x" + "0"*64`；全 F 上边界 `"0x" + "f"*64` 与全大写 `"0x" + "F"*64` | 合法上下极值 | 全部通过 `H256` 校验并正常返回 `result: null`（不报错） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_08_block_hash_extreme_zero_and_all_ff` → `res is None` |
| `CBH-IN-09` | `block_hash: H256`（4 接口） | 缺 `0x`（64 位纯 hex）、大写前缀 `"0X" + 64 hex`、仅 `"0x"`、`""`；长度 `64±1`（63/65 位）与 `64±2`（62/66 位） | 前缀与长度边界 | 全部返回 `-32602`：前缀/空串含 `"invalid format, expected a 0x-prefixed hex string with 64 digits"`；长度越界含 `"invalid length <N>"`（`util/fixed-hash/core/src/serde.rs:42-51`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_09_block_hash_prefix_and_length_boundaries` `[missing_0x-val-invalid format]` `[upper_0X-val-invalid format]` `[only_0x-0x-invalid format]` `[empty_str--invalid format]` `[len_62-val-invalid length 62]` `[len_63-val-invalid length 63]` `[len_65-val-invalid length 65]` `[len_66-val-invalid length 66]` → `assert_jsonrpc_error(-32602)` |
| `CBH-IN-10` | `block_hash: H256`（4 接口） | (a) 64 位含非法字符（末尾 `'g'`、中间空格、`'-'`、非 ASCII）；<br>(b) 前导空白 `" 0x..."`、尾随空白 `"0x... "` / `"0x...\n"`；<br>(c) 10KB 超长串 `"0x" + "a"*10240` | 非法字符、空白与抗 DoS | (a) `-32602` 含 `"invalid hex bytes: InvalidCharacter"`；<br>(b) 前导空白报 `"invalid format"`、尾随空白报 `"invalid length 65"`；<br>(c) O(1) 长度检查报 `"invalid length 10240"`，无 CPU/内存放大（`serde.rs:42-58`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_10_block_hash_chars_whitespace_and_oversized` `[non_hex_g-val-InvalidCharacter]` `[mid_space-val-InvalidCharacter]` `[mid_dash-val-InvalidCharacter]` `[non_ascii-val-invalid length]` `[leading_space-val-invalid format]` `[trailing_space-val-invalid length 65]` `[trailing_newline-val-invalid length 65]` `[oversized_10kb-val-invalid length 10240]` → `assert_jsonrpc_error(-32602)` |
| `CBH-IN-11` | `block_hash: H256`（4 接口） | `[null]`、`[0]`、`[true]`、`[{}]`、`[[]]` | 错误 JSON 类型 | 全部返回 `-32602`，message 含 `"invalid type:"` 与 `"expected a 0x-prefixed hex string with 64 digits"` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_11_block_hash_wrong_json_types` `[null-None]` `[int-0]` `[bool-True]` `[dict-bad_val3]` `[list-bad_val4]` → `assert_jsonrpc_error(-32602)` |
| `CBH-IN-12` | `block_number: BlockNumber`（`get_block_by_number`, `get_header_by_number`, `get_block_hash`） | `"0x0"`（创世块）、常规高度（含大小写 hex 如 `"0xA"` / `"0xa"` 等价）、`tip`、`tip + 1`、`u64::MAX` (`"0xffffffffffffffff"`) | 合法数值边界 | `0..=tip` 返回对应规范链区块/头/哈希且大小写等价；`tip + 1` 与 `u64::MAX` 通过 `Uint64` 反序列化并安全返回 `result: null` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_12_block_number_valid_boundaries_and_case` → `assert_jsonrpc_result(client.call_full(method, ['0xffffffffffffffff'])) is None` |
| `CBH-IN-13` | `block_number: BlockNumber`（3 接口） | `"0x10000000000000000"`（`u64::MAX + 1`）与 `"0xffffffffffffffff0"` | `u64` 整数溢出 | `-32602`，message 含 `"Invalid Uint64 ...: number too large to fit in target type"`（`util/jsonrpc-types/src/uints.rs:76-78`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_13_block_number_u64_overflow` `[0x10000000000000000]` `[0xffffffffffffffff0]` → `assert_jsonrpc_error(-32602)` |
| `CBH-IN-14` | `block_number: BlockNumber`（3 接口） | (a) 冗余前导零：`"0x00"`, `"0x01"`, `"0x0a"`；<br>(b) 缺前缀/长度 < 3：`"0"`, `"1"`, `"0x"`, `""`, `"0X1"`, `"-0x1"` | 冗余前导零与前缀异常 | (a) `-32602` 含 `"with redundant leading zeros"`；<br>(b) `-32602` 含 `"without \`0x\` prefix"`（`uints.rs:61-74`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_14_block_number_leading_zeros_and_prefix` → `assert_jsonrpc_error(-32602)` |
| `CBH-IN-15` | `block_number: BlockNumber`（3 接口） | (a) 非法数字：`"0x-1"`, `"0xg"`, `"0x 1"`；<br>(b) 错误 JSON 类型：`0`, `1`, `-1`, `null`, `true`, `{}`, `[]`；<br>(c) 正号陷阱：`"0x+1"` | 非法数字、错误类型与正号陷阱 | (a) `-32602` 含 `"invalid digit found in string"`；<br>(b) `-32602` 含 `"invalid type:"` 与 `"expected a hex-encoded, 0x-prefixed Uint64"`；<br>(c) **锁定已知 Rust stdlib 行为**：`u64::from_str_radix("+1", 16)` 返回 `Ok(1)`，等价于查询高度 `1`（见第 7 节） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_15_block_number_invalid_digits_types_and_plus_sign` → `assert_jsonrpc_error(-32602)` |
| `CBH-IN-16` | 可选参缺省等价（`get_block`, `get_block_by_number`, `get_header`, `get_header_by_number`, `get_fork_block`） | 分别测试 1 参 `[id]`、2 参 `[id, null]`、3 参 `[id, null, null]`（对 3 参接口）与显式默认值 `[id, "0x2", false]` / `[id, "0x1"]` | 省略 vs `null` 等价类 | 各等价形式返回完全一致的 JSON 结果（块类默认 `verbosity=2, with_cycles=false`；头类默认 `verbosity=1`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_16_optional_param_default_equivalences` → `res_one == res_two == res_three == res_four` |
| `CBH-IN-17` | 块类 `verbosity` 合法全集（`get_block`, `get_block_by_number`, `get_fork_block`） | 对已存在目标块传入 `"0x0"` 与 `"0x2"`（含 `get_block*` 仅传 2 参省略 `with_cycles`） | 合法枚举全集 | `"0x2"` 返回 `BlockView` 对象，`"0x0"` 返回 `JsonBytes` hex 字符串；省略第 3 参默认 `with_cycles = false` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_17_block_verbosity_valid_set` → `assert_block_view_schema` |
| `CBH-IN-18` | 块类 `verbosity` 业务越界（`get_block`, `get_block_by_number`, `get_fork_block`） | 对已存在目标块（主链块对 `get_block*`，侧链块对 `get_fork_block`）传入 **`"0x1"`**（未实现 TODO）、`"0x3"`、`"0xa"`、`"0xffffffff"`（`u32::MAX`） | 合法 `Uint32` 但业务越界 | **全部返回 `-32602`**，message 精确为 `"InvalidParams: invalid verbosity level"`（`chain.rs:2134-2145,2300-2311`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_18_block_verbosity_out_of_range` `[0x1]` `[0x3]` `[0xa]` `[0xffffffff]` → `assert_jsonrpc_error(-32602)` |
| `CBH-IN-19` | 头类 `verbosity` 合法全集与业务越界（`get_header`, `get_header_by_number`, `get_tip_header`） | 对已存在主链头（及 tip）分别传入合法 `"0x0"` / `"0x1"`，以及业务越界 **`"0x2"`**、`"0x3"`、`"0xffffffff"`（`u32::MAX`） | 合法枚举 vs 业务越界（注意 `2` 非法！） | `"0x0"` 返回 208B hex，`"0x1"` 返回 `HeaderView`；**`"0x2"` / `"0x3"` / `u32::MAX` 全部返回 `-32602` `"InvalidParams: invalid verbosity level"`**（`chain.rs:1685-1695,1712-1722,1795-1805`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_19_header_verbosity_valid_and_out_of_range` → `assert_jsonrpc_error(-32602)` |
| `CBH-IN-20` | `verbosity: Option<Uint32>` 反序列化异常全集（6 个带 `verbosity` 接口） | `"0x100000000"`（`u32::MAX + 1`）、`"0x00"`/`"0x01"`/`"0x02"`（冗余前导零）、`"0"`/`"1"`/`"2"`/`"0x"`/`""`/`"0X2"`/`"-0x1"`（缺前缀）、`"0x-1"`/`"0xg"`（非法字符）、裸数字 `0`/`1`/`2`/`true`/`{}`/`[]`（类型错）；另测 `"0x+0"` / `"0x+1"` / `"0x+2"` 正号边界 | `Uint32` 类型异常全集 + 正号陷阱 | 非法项均在 serde 层返回 `-32602`（早于业务查询，`uints.rs:51-79`）；`"0x+0"`/`"0x+1"`/`"0x+2"` 因 `u32::from_str_radix` 允许前导 `+` 分别等价于 `0`/`1`/`2` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_20_verbosity_serde_invalid_and_plus_sign_trap` → `assert_jsonrpc_error(-32602)` |
| `CBH-IN-21` | `with_cycles: Option<bool>` 合法与非法类型（`get_block`, `get_block_by_number`） | (a) 合法：省略、`null`、`false`、`true`；<br>(b) 非法：`[id, null, "true"]`、`[id, null, "false"]`、`[id, null, 0]`、`[id, null, 1]`、`[id, null, {}]`、`[id, null, []]` | 布尔类型边界 | (a) `null`/省略与 `false` 等价，`true` 包装 `{block, cycles}`；<br>(b) `-32602`，message 含 `"Invalid parameter for \`with_cycles\`: invalid type:"` 与 `"expected a boolean"` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_21_with_cycles_valid_and_invalid_bool_types` → `assert_jsonrpc_error(-32602)` |
| `CBH-IN-22` | 多参反序列化优先级（左→右 & serde 早于业务） | (a) `get_block(["bad_hash", "0x99", "bad_bool"])`、`get_block_by_number(["0", "0x100000000", 123])`；<br>(b) `get_block([UNKNOWN_HASH, "0x100000000", "bad"])`、`get_header_by_number(["0xffffffffffffffff", "0x00"])` | 流水线优先级哨兵 (`P`) | (a) 按位置从左到右解析，优先报位置 0 参数错误；<br>(b) 位置 1 `Uint32` serde 反序列化错误早于 `is_main_chain` / `get_block_hash` 存在性短路，仍返回 `-32602` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_22_multi_param_deserialization_priority` → `assert_jsonrpc_error(-32602)` |
| `CBH-IN-23` | **【核心源码发现】规范链存在性短路早于业务 `verbosity` 校验**（`get_block`, `get_block_by_number`, `get_header`, `get_header_by_number`） | (a) `get_block([UNKNOWN_HASH / FORK_HASH, "0x1" / "0x3", true])`；<br>(b) `get_block_by_number([tip + 1, "0x1" / "0x3", true])`；<br>(c) `get_header([UNKNOWN_HASH / FORK_HASH, "0x2" / "0x99"])`；<br>(d) `get_header_by_number([tip + 1, "0x2" / "0x99"])` | 短路遮蔽哨兵 (`M` / `P`) | **全部返回成功 `result: null`（不报 `-32602`！）**：因 `chain.rs:1652-1655, 1678-1680, 1704-1707, 2289-2291` 均在校验 `verbosity` 值域之前先做规范链存在性检查并提前 `return Ok(None)`（与 `get_transaction` 先验 `verbosity` 的顺序截然不同！） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_23_existence_short_circuit_before_verbosity` → `assert_jsonrpc_result(client.call_full('get_block_by_number', [beyond_tip, bad_v, True])) is None` |
| `CBH-IN-24` | **【核心源码发现】`get_fork_block` 反向短路哨兵** | (a) `get_fork_block([MAIN_CHAIN_HASH, "0x1"])` 与 `[MAIN_CHAIN_HASH, "0x3"]`；<br>(b) `get_fork_block([UNKNOWN_HASH, "0x1"])` 与 `[UNKNOWN_HASH, "0x3"]` | 反向短路遮蔽哨兵 (`M` / `P`) | (a) 主链块命中 `if snapshot.is_main_chain(&block_hash) { return Ok(None); }`（`chain.rs:2127-2129`），**直接返回 `result: null`（不报 `-32602`）**；<br>(b) 不存在哈希 `is_main_chain == false`，穿透守卫至 `chain.rs:2144`，**返回 `-32602` `"InvalidParams: invalid verbosity level"`**！ | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_in_24_get_fork_block_reverse_short_circuit` → `assert_jsonrpc_error(-32602)` |

---

## 3. 出参逐字段状态分析表与三维真值矩阵

### 3.1 核心真值矩阵

#### 3.1.1 `get_block` / `get_block_by_number` 三维真值矩阵：`区块状态 × verbosity (0 / 2 / 1) × with_cycles (false / true)`

> **阅读约定**：`BlockView(4k/5k)` 表示无 extension 为 4 键、有 RFC0044 extension 为 5 键；`HexBlock` 表示 `0x` 全小写偶数位 molecule `table Block` / `table BlockV1` 字节串；`[c1..cN]` 表示长度精确等于 `txs.len() - 1`（跳过 cellbase）的 `Cycle` hex 数组。

| 序号 | 目标区块真实状态 | `verbosity` | `with_cycles = false / null / 省略` | `with_cycles = true` | 源码依据 |
| --- | --- | :---: | --- | --- | --- |
| B1 | **Genesis 创世块**（`number == 0`, `txs.len() >= 2`, 无 extension） | `2` / `null` | `BlockView(4k)`（无 `extension` 键） | `{"block": BlockView(4k), "cycles": []}`（**空数组，非 `null`！**） | `store/src/db.rs:182` 初始化 `cycles: Some(vec![])` |
| B1' | 同 B1 | `0` | `HexBlock`（`table Block`, 4 字段） | `{"block": HexBlock, "cycles": []}` | `store.rs:498-543`, `chain.rs:2306-2322` |
| B2 | **普通空块**（`number >= 1`, 仅 cellbase `txs.len() == 1`） | `2` / `0` | `BlockView` / `HexBlock` | `{"block": BlockView / HexBlock, "cycles": []}` | `chain/src/verify.rs:767-774` 空 `cache_entries` |
| B3 | **普通多交易块**（`number >= 1`, `txs.len() == 1 + N`, `N >= 1`） | `2` / `0` | `BlockView(4k/5k)` / `HexBlock` | `{"block": BlockView / HexBlock, "cycles": [c1..cN]}`（`len == N`） | `verify.rs:767-774,808-810`, `chain.rs:2315-2322` |
| B4 | **`process_block_without_verify` 写入的主链块**（`Switch::DISABLE_ALL`） | `2` / `0` | `BlockView` / `HexBlock` | `{"block": BlockView / HexBlock, "cycles": null}`（**显式 `null`！**） | `verify.rs:718-724` 传 `cache_entries = None` |
| B5 | **主链已存在块 × 越界 `verbosity`**（含 `"0x1"`, `"0x3"`, `u32::MAX`） | `1` / `3` / `MAX` | **Err `-32602`** `"InvalidParams: invalid verbosity level"` | **Err `-32602`** `"InvalidParams: invalid verbosity level"` | `chain.rs:2309-2311` |
| B6 | **非规范侧链块 / 不存在 hash / `number > tip`** | `0` / `2` / **`1`** / **`3`** | **`null`**（短路不报错！） | **`null`**（短路不报错！） | `chain.rs:1652-1655, 2289-2291` |
| B7 | **已冻结主链块**（`freezer_enable=true`, `0 < n < freezer.number()`, 冷缓存） | `2` | `BlockView`（走 Freezer 正常返回） | `{"block": BlockView, "cycles": [...]}` | `store.rs:44-54` |
| B7' | **同 B7（【源码缺陷】`get_packed_block` 漏接 Freezer）** | **`0`** | `get_block` → **`null`**；`get_block_by_number` → **Err `-201 ChainIndexIsInconsistent`**（暖缓存则静默返回 `transactions=[]` 损坏块！） | 同左 | `store.rs:498-543`, `chain.rs:1658-1667`, `write_batch.rs:91-119` |

#### 3.1.2 其余 7 接口跨区块状态真值总表

| 目标区块状态 | `get_header` (`v=1/0/2`) | `get_header_by_number` (`v=1/0/2`) | `get_tip_header` (`v=1/0/2`) | `get_tip_block_number` | `get_block_hash` | `get_fork_block` (`v=2/0/1`) | `get_block_filter` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **规范主链（Genesis `0` ~ `tip`）** | `HeaderView` / `208B Hex` / `-32602` | `HeaderView` / `208B Hex` / `-32602` | `tip` 处同左 | `0x<tip>` | `0x<hash>` | **`null` / `null` / `null`**（短路！） | `{"data","hash"}`（启用 Filter 且追平）或 `null` |
| **非规范侧链块（已落库未冻结）** | `null` / `null` / **`null`** | —（按高度查主链） | — | — | — | **`BlockView` / `HexBlock` / `-32602`** | **`null`**（`is_main_chain == false`） |
| **不存在 hash / 高度 `> tip`** | `null` / `null` / **`null`** | `null` / `null` / **`null`** | — | — | `null` | `null` / `null` / **`-32602`**（穿透守卫！） | `null` |
| **Reorg 原主链块 / `truncate` 截断块** | `null` / `null` / `null` | 切换新主链或 `null` | 切换新 tip | 切换新 tip | 切换新主链或 `null` | **`BlockView` / `HexBlock` / `-32602`**（仍留存于 DB！） | `null`（被 `is_main_chain` 过滤） |
| **已冻结主链块（`0 < n < freezer.number()`）** | `HeaderView` / `208B Hex` / `-32602`（`COLUMN_BLOCK_HEADER` 保留） | 同左 | — | — | `0x<hash>` | `null`（主链短路） | `{"data","hash"}`（`COLUMN_BLOCK_FILTER` 保留） |
| **已冻结高度的旧侧链块** | `null` | — | — | — | — | **`null`**（`wipe_out_frozen_data` 调用 `delete_block` 整块删除！） | `null` |

---

### 3.2 跨接口一致性 Oracle 清单（挂钩与定义 `INV-CHAIN-01..05`）

| 挂钩不变量 ID | 校验维度 | 交叉比对 RPC 接口 | 必须满足的精确不变量 |
| --- | --- | --- | --- |
| **`INV-CHAIN-01`** | 规范链高度、哈希与块头一致性 | `get_tip_block_number` / `get_tip_header` / `get_block_hash` / `get_header` / `get_header_by_number` / `get_block` / `get_block_by_number` / `get_consensus` | 对任意 `n ∈ [0, tip]`：`get_block_hash(n) == h_n != null`；`get_block_hash(tip + 1) == null`；`get_block_hash(0) == get_consensus().genesis_hash`；`get_header(h_n) == get_header_by_number(n) == get_block(h_n).header == get_block_by_number(n).header`；且 `n == tip` 时严格等于 `get_tip_header()` 与 `get_tip_block_number()` |
| **`INV-CHAIN-02`** | 块内交易与执行周期一致性 | `get_block(..., with_cycles=true)` / `get_block_by_number(..., with_cycles=true)` / `get_transaction` | 对任意正常验证的非创世主链块：`len(block_resp.cycles) == len(block.transactions) - 1`；对 `i = 0`（cellbase）及 Genesis 全交易 `get_transaction.cycles == null`；对 `i >= 1`：`block_resp.cycles[i - 1] == get_transaction(block.transactions[i].hash).cycles` 且 `block.transactions[i]` 全字段一致 |
| **`INV-CHAIN-03`** | 规范链与非规范侧链严格隔离 | `get_fork_block` / `get_block` / `get_header` / `get_block_filter` / `get_transaction` | 对任意已落库侧链块 `fork_hash`：`get_fork_block(fork_hash) != null` **当且仅当** `get_block(fork_hash) == null && get_header(fork_hash) == null && get_block_filter(fork_hash) == null`；且侧链独有交易在 `get_transaction` 返回 `"unknown"` |
| **`INV-CHAIN-04`** | GCS 区块过滤器链式承诺与成员完备性 | `get_block_filter` / `get_block_by_number` / `get_block_hash` | 对已构建过滤器的主链高度 `n ∈ [0, tip]`：`filter_hash(0) == blake2b_256(0x00*32 \|\| blake2b_256(data(0)))`，`filter_hash(n) == blake2b_256(filter_hash(n-1) \|\| blake2b_256(data(n)))`；块内所有非 cellbase 输入 Cell 与所有交易输出 Cell 的 `lock_hash`/可选 `type_hash` 在 GCS 过滤器中零假阴性命中 |
| **`INV-CHAIN-05`** | Molecule 二进制 `verbosity=0` ↔ JSON 视图双向等价 | `get_block*(v=0/2)` / `get_header*(v=0/1)` / `get_tip_header(v=0/1)` / `get_fork_block(v=0/2)` | 所有 `verbosity=0` 输出满足 `^0x([0-9a-f]{2})+$`；头类固定 208 字节（418 字符），独立按偏移解码全部 11 字段与 `verbosity=1` 全等且 `blake2b_256(raw_208B) == hash`；块类独立按 molecule `table Block` / `table BlockV1` 解码后全字段与 `verbosity=2` 100% 一致 |

---

### 3.3 出参逐字段原子测试点表

> 共 **20 个** 原子测试点（`CBH-OUT-01` ~ `CBH-OUT-20`）。

| 测试点 ID | 目标接口与字段 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `CBH-OUT-01` | `get_block` / `get_block_by_number` (`v=2, with_cycles=false`) | 查询创世块（无 `extension`）与激活 RFC0044 后的普通块（含 32B `extension`），检查顶层键集合与全字段线编码 | 无 extension 时顶层精确 4 键 `header/uncles/transactions/proposals`（**省略 `extension` 键**，`blockchain.rs:1060`）；有 extension 时精确 5 键且 `extension` 为 `^0x([0-9a-f]{2}){32,96}$`；`get_block` 与 `get_block_by_number` 响应逐字节相等 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `set(blk7_v2.keys()) == BLOCK_VIEW_V1_KEYS` + `blk7_v2 == client.get_block_by_number('0x7', '0x2', False)` |
| `CBH-OUT-02` | `get_block` / `get_block_by_number` (`v=0, with_cycles=false`) | 对同一无 extension 块（创世块）与含 extension 块调用 `verbosity="0x0"` | 直接返回 `0x` 前缀全小写偶数位 hex 字符串（非对象包装）；独立 molecule 解析分别匹配 4 字段 `table Block` 与 5 字段 `table BlockV1`，反解全部字段与 `CBH-OUT-01` 完全一致且 `blake2b(Header) == header.hash`（`INV-CHAIN-05`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `env.asserter.assert_inv_chain_01_05_headers_and_blocks` |
| `CBH-OUT-03` | `get_block` / `get_block_by_number` (`v=2, with_cycles=true`) | 查询含 `N >= 3` 笔非 cellbase 交易的区块，传入 `with_cycles=true` | 返回精确 2 键对象 `{"block": BlockView, "cycles": [...]}`；`block` 与 `CBH-OUT-01` 全等；`len(cycles) == N == len(transactions) - 1`；每项 `cycles[i]` 无冗余前导零且严格等于 `get_transaction(transactions[i+1].hash).cycles`（`INV-CHAIN-02`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `env.asserter.assert_inv_chain_02_cycles_and_dao` |
| `CBH-OUT-04` | `get_block` / `get_block_by_number` (`v=0, with_cycles=true`) | 对同一多交易块传入 `verbosity="0x0", with_cycles=true` | 返回精确 2 键对象 `{"block": "0x<HexBlock>", "cycles": [...]}`；`block` 字符串与 `CBH-OUT-02` 逐字符一致，`cycles` 数组与 `CBH-OUT-03` 逐项一致 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `env.asserter.assert_inv_chain_01_05_headers_and_blocks` |
| `CBH-OUT-05` | `cycles` 边界（Genesis 块与纯 cellbase 空块） | 对高度 `0` 创世块（`txs.len() >= 2`）与高度 `>= 1` 纯 cellbase 空块（`txs.len() == 1`）调用 `get_block`/`get_block_by_number(..., with_cycles=true)`（配 `v=0/2`） | 两者 `result.cycles` **均严格为 `[]`（空数组，非 `null`）**；特别验证创世块虽含 `tx_index >= 1` 系统部署交易，但 `store/src/db.rs:182` 固定写入 `cycles = Some(vec![])` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `_assert_genesis_and_empty_h1_cycles` |
| `CBH-OUT-06` | `cycles == null` 分支（`process_block_without_verify`） | 通过 `IntegrationTest` 的 `process_block_without_verify` 向主链写入一个合法块（触发 `Switch::DISABLE_ALL`），随后调用 `get_block`/`get_block_by_number(..., with_cycles=true)` | `chain/src/verify.rs:723` 传入 `cache_entries = None` 导致 `BlockExt.cycles = None` → 返回精确 2 键 `{"block": ..., "cycles": null}`（`cycles` 键显式存在且值为 `null`） | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::test_noverify_disable_all_skip_matrix_and_null_cycles` → `_assert_cycles_null_across_views` |
| `CBH-OUT-07` | `BlockView` 内部 `uncles`、`proposals` 与头部承诺 | 构造同时包含 1 个叔块（含叔块 proposals）与 `>= 2` 个主块 `proposals` 的规范链区块，读取 `BlockView` | `uncles` 每项为精确 2 键 `UncleBlockView { header: HeaderView(12k), proposals: Vec<ProposalShortId> }`；每个 `ProposalShortId` 满足 `^0x[0-9a-f]{20}$`（10 字节）；独立重算 `proposals_hash`、`transactions_root` 与 `extra_hash` 均与 `header` 一致 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `calc_proposals_hash(blk5['proposals']) == blk5['header']['proposals_hash']` |
| `CBH-OUT-08` | `HeaderView`（`get_header` / `get_header_by_number` / `get_tip_header`, `v=1`） | 查询创世头、普通块头与 `tip` 块头的 `verbosity=1`（及默认省略） | 顶层精确 12 键（`version, compact_target, timestamp, number, epoch, parent_hash, transactions_root, proposals_hash, extra_hash, dao, nonce, hash`）；无漏键、无多余键；全部整数无冗余前导零、全部哈希/DAO 为 `0x` + 64 位全小写 hex；创世头 `parent_hash == 0x00..00` 且 `number == "0x0"` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `assert_header_view_schema` |
| `CBH-OUT-09` | 头类 `verbosity=0` 固定 208B Molecule 线编码 | 对创世块、普通块与 `tip` 调用 `get_header` / `get_header_by_number` / `get_tip_header`（`verbosity="0x0"`） | 响应严格匹配 `^0x[0-9a-f]{416}$`（精确 **208 字节 / 418 字符**，无 molecule table header）；按表 1.5.2 字节偏移解包全部 11 字段与 `verbosity=1` 全等，且 `blake2b_256(raw_208B, person="ckb-default-hash") == header_v1.hash`（`INV-CHAIN-05`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `unpack_header_208b(raw_208, include_hash=True) == snap0.tip_header` |
| `CBH-OUT-10` | 头与块多入口同点一致性 | 对高度 `0`、中间块及 `tip` 同时调用 `get_header`、`get_header_by_number`、`get_block`、`get_block_by_number` 及（在 tip 处）`get_tip_header` | 5 个接口在 `verbosity=1/2` 得到的 `HeaderView` 12 字段全等；头类 3 接口在 `verbosity=0` 得到的 208B hex 逐字符全等，且等于 `get_block(v=0)` 解包出的 `block.header` 原始 208 字节（`INV-CHAIN-01`、`INV-CHAIN-05`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `env.asserter.assert_inv_chain_01_05_headers_and_blocks` |
| `CBH-OUT-11` | 规范链查询缺失返回 `null` | 对随机不存在 hash、非规范侧链块 hash 与越界高度 `tip + 1` 调用 `get_block`、`get_block_by_number`、`get_header`、`get_header_by_number` | 全部返回 JSON `{"result": null}`（非错误对象） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `client.get_block_by_number(oob_num, '0x2', False) is None` |
| `CBH-OUT-12` | `get_tip_block_number` 线编码与单调推进 | 创世启动（`0`）、连续挖块（`1..N`）分别用 `call_full` 检查原始 JSON 响应 | 返回 `0x` 前缀全小写无冗余前导零 hex 字符串（`"0x0"`, `"0x1"`, ..., `"0xa"`）；严格等于 `get_tip_header().number`，且 `get_block_hash(tip) != null`、`get_block_hash(tip + 1) == null`（`INV-CHAIN-01`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase3_median_window_epochs_and_reconciler` → `raw_tip == hex(tip_num) == client.get_tip_header('0x1')['number']` |
| `CBH-OUT-13` | `get_block_hash` 完整边界与一致映射 | 查询 `0..=tip`、以及 `tip + 1`、`u64::MAX` | `0..=tip` 均返回 `0x` + 64 位全小写 hex；`get_block_hash("0x0") == get_consensus().genesis_hash`；逐高度等于 `get_header_by_number(n).hash`；`> tip` 均返回 `null`（`INV-CHAIN-01`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase3_median_window_epochs_and_reconciler` → `h_val == client.get_header_by_number(hex(height), '0x1')['hash']` + `client.get_block_hash(hex(U64_MAX)) is None` |
| `CBH-OUT-14` | `get_fork_block` 与规范链严格互斥 | 对创世块、中间主链块、当前 `tip` 主链块及随机不存在 hash 调用 `get_fork_block(h, 0 / 2 / null)` | 全部主链块均命中 `if snapshot.is_main_chain(&block_hash) { return Ok(None); }`（`chain.rs:2127-2129`）返回 `null`；不存在 hash 在 `v=0/2/null` 亦返回 `null` | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_side_chain_fork_isolation_median_and_p2p_locality` → `_assert_fork_block_mutual_exclusion` |
| `CBH-OUT-15` | `get_fork_block` (`v=2 / null`) 读取非规范侧链块 | 构造同高度含独有交易 `tx_fork` 的合法侧链块 via `submit_block` 落库，调用 `get_fork_block(fork_hash)` 与 `get_fork_block(fork_hash, "0x2")` | 返回完整 `BlockView`（`header.hash == fork_hash` 且 `transactions` 含 `tx_fork`），同时验证 `get_block(fork_hash) == null`、`get_header(fork_hash) == null`、`get_block_filter(fork_hash) == null`、`get_transaction(tx_fork).tx_status.status == "unknown"`（`INV-CHAIN-03`） | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_side_chain_fork_isolation_median_and_p2p_locality` → `fork_default == fork_v2` + `ChainAsserter(rpc_a).assert_inv_chain_03_fork_isolation` |
| `CBH-OUT-16` | `get_fork_block` (`v=0`) Molecule 线编码 | 对同一侧链块调用 `get_fork_block(fork_hash, "0x0")` | 返回 `0x` 全小写偶数位 hex 编码的 molecule `packed::Block`，独立解码后与 `CBH-OUT-15` `BlockView` 逐字段一致且 `blake2b(Header) == fork_hash`（`INV-CHAIN-05`） | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_side_chain_fork_isolation_median_and_p2p_locality` → `decoded_fork == fork_v2` + `calc_header_hash(decoded_fork['header']) == fork_hash` |
| `CBH-OUT-17` | `get_block_filter` Schema 与各区块形态非空性 | 在默认启用 `"Filter"` 节点上，等待过滤器追平至 `tip`，分别查询 Genesis（`0`）、无输出空块（`1..11`）、有奖励输出空块（`>= 12`）与含普通交易块 | 全部返回精确 2 键对象 `{"data": JsonBytes, "hash": Byte32}`；`data` 与 `hash` 均为 `0x` 全小写偶数位 hex，`hash` 精确 64 位 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `set(flt_h1.keys()) == BLOCK_FILTER_KEYS` |
| `CBH-OUT-18` | `get_block_filter.hash` 独立链式哈希公式 Oracle | 连续抓取 `0..=tip` 的 `get_block_filter(get_block_hash(n))`，在测试侧用独立 blake2b-256（personalization `"ckb-default-hash"`）逐块验算 | 精确满足 `hash(0) == blake2b_256(0x00*32 \|\| blake2b_256(raw_data(0)))` 与 `hash(n) == blake2b_256(hash(n-1) \|\| blake2b_256(raw_data(n)))`（核验自 `block_filter.rs:50-61`，`INV-CHAIN-04`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `env.asserter.assert_inv_chain_04_filter_chain` |
| `CBH-OUT-19` | `get_block_filter.data` GCS 集合成员独立 Oracle | 构造含已知 Lock/Type Script 的普通交易上链，及对比无输出空块（`outputs` 为空），用独立 GCS 解码器（`SipHasher24(0,0), M=784931, P=19`）检验 `data` | ① 无输出纯空 cellbase 块 `data == "0x00000000"`（N=0 仅 4B 头）；<br>② 含交易块中所有非 cellbase input cells 与所有 tx output cells 的 `lock_hash` 及可选 `type_hash` **100% 命中** GCS 过滤器（零假阴性）；<br>③ 仅作为 `cell_dep` 引用的未消费/未创建脚本不会被强制加入集合（`block_filter.rs:22-41`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `calc_script_hash(env.dao_ctx.dao_type_script) in h7_scripts` |
| `CBH-OUT-20` | `get_block_filter` 返回 `null` 全分支 | (a) 不存在 hash；(b) 非规范侧链块（含 Reorg 前曾构建过 filter 后被回滚的旧主链块）；(c) 未启用 `"Filter"` 协议时查主链块 | 三种场景全部返回 `result: null`（注：场景 (b) 验证 `detach_block` 虽不删 `COLUMN_BLOCK_FILTER`，但 `chain.rs:1736` 的 `is_main_chain` 守卫仍正确屏蔽为 `null`） | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_dual_node_reorg_canonical_swap_filter_median_and_live_cells` → `nf_node.getClient().get_block_filter(nf_node.getClient().get_block_hash('0x0')) is None` |

---

## 4. 参数联动、尺度极值、状态流转与 `ckb.toml` 配置联动矩阵

### 4.0 参数联动邻接矩阵（`Ø / S / M / P`）与双边界碰撞表

#### 4.0.1 源码级 6 因子邻接矩阵

考察影响 9 接口行为的 6 个核心因子：`区块标识 (block_hash / block_number)`、`verbosity`、`with_cycles`、`链与块体状态 (主链/侧链/创世/无验证/不存在)`、`Freezer 冻结状态 (store.freezer_enable & n < freezer.number)`、`Filter 服务开关 (support_protocols 含 Filter)`。

| 因子 | `区块标识` | `verbosity` | `with_cycles` | `链与块体状态` | `Freezer 冻结状态` | `Filter 服务开关` |
| --- | --- | --- | --- | --- | --- | --- |
| **`区块标识`** | — | **`P` / `M`**（位置 0 先反序列化；规范链缺失或 `get_fork_block` 主链命中直接短路跳过业务 `verbosity` 校验！） | **`P` / `M`**（位置 0 先反序列化；块不存在/非主链时直接 `null`，不返回 `{block, cycles}`） | **`S`**（唯一定位目标块高度、主链归属与扩展元数据） | **`S`**（决定 `0 < n < freezer.number()` 是否命中冷存储） | **`Ø`**（仅 `get_block_filter` 受其影响） |
| **`verbosity`** | **`P` / `M`** | — | **`S` / `P`**（`verbosity` 越界 `-32602` 早于 `with_cycles` 包装；合法 `{0, 2}` × `{false, true}` 共同决定 4 种顶层形态） | **`S`**（决定是否附带 `hash`/解析 `BlockView` 还是透传 molecule 字节） | **`S` / `M`**（**重大耦合**：冻结块下 `v=2` 走 `get_block` Freezer 分支正常，**`v=0` 走 `get_packed_block` 漏接 Freezer 触发 `null` / `-201` / 损坏块！**） | **`Ø`**（`get_block_filter` 无 `verbosity` 参数，剪枝） |
| **`with_cycles`** | **`P` / `M`** | **`S` / `P`** | — | **`S`**（创世/空块 → `[]`；正常多 tx → `[c1..cN]`；`process_block_without_verify` → `null`） | **`Ø`**（`COLUMN_BLOCK_EXT` 不被 Freezer 清理，`cycles` 始终正常读取） | **`Ø`**（剪枝） |
| **`链与块体状态`** | **`S`** | **`S`** | **`S`** | — | **`S` / `M`**（冻结时主链删 body 保 header，**侧链整块删除**使 `get_fork_block` 变 `null`） | **`M`**（非主链块直接被 `is_main_chain` 遮蔽返回 `null`，无视 `COLUMN_BLOCK_FILTER` 残留） |
| **`Freezer 冻结状态`** | **`S`** | **`S` / `M`** | **`Ø`** | **`S` / `M`** | — | **`S`**（冻结后 `COLUMN_BLOCK_BODY` 被删；若冻结发生早于 Filter 构建，`filter.rs:145` 读空 body） |
| **`Filter 服务开关`** | **`Ø`** | **`Ø`** | **`Ø`** | **`M`** | **`S`** | — |

#### 4.0.2 剪枝结论与 `S / M / P` 双边界碰撞（Boundary × Boundary）清单

- **剪枝结论**：`verbosity × Filter`、`with_cycles × Filter`、`with_cycles × Freezer`、`区块标识 × Filter` 均为 `Ø`，安全剪枝不做乘积；核心 3 维 `(区块状态 × verbosity × with_cycles)` 枚举空间紧凑，在 3.1 节与 `CBH-ST-11` 中执行 **100% 笛卡尔积全覆盖**。
- **定向双边界碰撞表**：

| 碰撞编号 | 关系类型 | 双边界碰撞组合 | 源码依据与预期真值 | 落地关联测试点 |
| --- | --- | --- | --- | --- |
| `COL-01` | `P` + `M` | `get_block(UNKNOWN_HASH / FORK_HASH, "0x1", true)` & `get_block_by_number(tip + 1, "0x1", true)` & `get_header(FORK_HASH, "0x2")` | 规范链存在性检查早于业务 `verbosity` 校验（`chain.rs:1652-1655,1678-1680,1704-1707,2289-2291`）→ **返回 `result: null`，绝不报 `-32602`** | `CBH-IN-23` |
| `COL-02` | `P` + `M` | `get_fork_block(MAIN_CHAIN_HASH, "0x1")` vs `get_fork_block(UNKNOWN_HASH, "0x1")` | 主链块命中 `is_main_chain` 返回 **`null`**；不存在 hash 穿透守卫命中 `chain.rs:2144` 返回 **`-32602`** | `CBH-IN-24` |
| `COL-03` | `P` | `get_block(UNKNOWN_HASH, "0x100000000", "bad_bool")` | `Uint32` serde 溢出校验早于业务 handler 执行 → 返回 **`-32602`**（不被 `UNKNOWN_HASH` 短路掩盖） | `CBH-IN-22` |
| `COL-04` | `S` | `Genesis (number="0x0", txs.len()>=2)` × `verbosity="0x0"` × `with_cycles=true` | 返回 `{"block": "0x<table Block>", "cycles": []}`（`cycles` 必为空数组而非 `null` 且非 `txs.len()-1`，且 `Block` 不含 `extension` 字段） | `CBH-OUT-05`、`CBH-ST-11` |
| `COL-05` | `S` | `process_block_without_verify` 块 × `verbosity ∈ {"0x0", "0x2"}` × `with_cycles=true` | `BlockExt.cycles == None` → 返回 `{"block": ..., "cycles": null}`（`cycles` 显式 `null`） | `CBH-OUT-06`、`CBH-ST-11` |
| `COL-06` | `S` + `M` | **已冻结主链块**（`0 < n < freezer.number()`）× `verbosity="0x0"` × 冷缓存（`block_uncles_cache_size=0` / 重启）vs 暖缓存 | `get_packed_block` 漏接 Freezer（`store.rs:498-543`）：冷缓存下 `get_block` 返 `null`、`get_block_by_number` 报 **`-201`**；暖缓存下静默返回 **`transactions=[]` 损坏块**！ | `CBH-CFG-05` |
| `COL-07` | `S` + `M` | **已冻结高度侧链块** × `get_fork_block(old_fork_hash, "0x2")` | `shared.rs:259-266` 调 `batch.delete_block` 清除侧链全列 → 冻结前可读，冻结后变 **`null`** | `CBH-CFG-06` |
| `COL-08` | `M` | Reorg 前已建 filter 的原主链块 × `get_block_filter(detached_hash)` | `COLUMN_BLOCK_FILTER` 仍留存旧记录，但 `chain.rs:1736` `is_main_chain` 守卫将其严格遮蔽为 **`null`** | `CBH-OUT-20`、`CBH-ST-04` |

---

### 4.1 Block Size / Proposals / Uncles 与传输上限尺度边界专项（`CBH-SC-*`）

> 共 **6 个** 原子测试点（`CBH-SC-01` ~ `CBH-SC-06`）。严格对照共识与传输常数：`MAX_BLOCK_BYTES = 597_000`（`spec/src/consensus.rs:72-83`）、`TRANSACTION_SIZE_LIMIT = 512_000`（`util/types/src/core/tx_pool.rs:309`）、`MAX_BLOCK_PROPOSALS_LIMIT = 1_500`（`spec/src/consensus.rs:89`）、`max_uncles_num = 2`、Axum HTTP 请求体上限 `2 MiB`（`rpc/src/server.rs:119-129`）、TCP `LinesCodec` `2 MiB`（`server.rs:165`）。

| 测试点 ID | 尺度维度 | Producer（样本生产入口） | 撑大来源与精确构造 | 预期行为、响应体积估算与源码依据 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CBH-SC-01` | **空块下边界**<br>仅 1 笔 cellbase（`txs.len() == 1`） | `generate_block` / `submit_block` | 构造高度 `1..11`（无奖励输出）与高度 `>= 12`（含奖励输出）两类仅含 cellbase 的最小区块 | 1. `get_block`/`get_block_by_number` 4 种 `(0/2 × false/true)` 完整返回，`cycles == []`；<br>2. `get_header*`/`get_tip_header` `v=0` 精确 208B；<br>3. `get_block_filter` 在无输出空块返 `data == "0x00000000"`、在有输出空块返非空 GCS filter 且链式 `hash` 匹配 `INV-CHAIN-04` | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_empty_blocks_scale_lower_bound` → `bwc['cycles'] == []` |
| `CBH-SC-02` | **单笔 ~550KB 共识夹缝大交易满块**<br>`512_000 < tx_size < 597_000` | **`submit_block`**（绕过 512KB 交易池上限） | 分别构造由大 **`outputs_data`** 撑大与大 **`witnesses`** 撑大的两笔 ~550KB 夹缝交易随块提交（总块 `serialized_size_without_uncle_proposals <= 597_000 B`） | 1. 两块均通过 `BlockBytesVerifier`（`verification/src/block_verifier.rs:325-330`）上链；<br>2. `get_block`/`get_block_by_number` 在 `v=0`（响应 ~1.10–1.19 MB）与 `v=2`（响应 ~1.11–1.20 MB）× `with_cycles=false/true` 均完整无截断返回；<br>3. `verbosity=0` molecule 解码与 `v=2` 逐字节一致（`INV-CHAIN-05`），`len(cycles) == 1` 且匹配 `get_transaction.cycles`（`INV-CHAIN-02`）；<br>4. `get_block_filter` 正确纳入该交易脚本 | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_512kb_and_550kb_witness_and_data_live_cells_and_proofs` → `_assert_block_4_combos_and_filter` |
| `CBH-SC-03` | **近千笔小交易满块 vs 超限块**<br>贴近 `597_000 B` vs `597_001 B` | `submit_block` / `generate_block` | (a) 构造含 800–950 笔合法 1-in-1-out 小交易的满块（多 tx / 多 `inputs` / 多 `outputs` 撑大），使 `serialized_size_without_uncle_proposals` 贴近 `597_000 B`；<br>(b) 构造精确 `597_001 B` 超限块对照 | (a) 满块上链后：`v=0` 响应约 **~1.19 MB**，`v=2` 因 JSON 键名/字段展开膨胀 **2.5×–3.2×** 达 **~1.6–2.0 MB+**，在 HTTP/WS/TCP 下均完整返回；`with_cycles=true` 返回近千项 `cycles` 并与 `get_transaction.cycles` 逐笔对账（`INV-CHAIN-02`）；`get_block_filter` 抽样命中全部脚本；<br>(b) `597_001 B` 块被 `ExceededMaximumBlockBytes` 拒收，`tip` 不变，9 接口均不可见（`get_block`/`get_fork_block` 均 `null`） | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_near_thousand_tx_full_block_merkle_economic_and_ces_alignment` → `_assert_full_block_transports_and_cycles` |
| `CBH-SC-04` | **满提案块 & 满叔块**<br>`proposals == 1_500`（vs `1_501`）& `uncles == 2` | `submit_block` | (a) 构造含精确 `1_500` 个唯一 `ProposalShortId` 与 `2` 个合法同 Epoch 叔块（每个叔块亦带 proposals）的区块上链；<br>(b) 构造 `1_501` proposals 块对照 | (a) `get_block`/`get_block_by_number` 在 `v=0/2` 完整返回 1,500 条 10B `proposals` 与 2 个 `UncleBlockView`，且独立重算 `header.proposals_hash`、`header.extra_hash` 一致；<br>(b) `1_501` proposals 块被 `ExceededMaximumProposalsLimit`（`block_verifier.rs:297-304`）拒收且不污染主链或侧链 | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_multi_output_high_index_and_1500_proposals_uncles` → `_verify_1500_1501_block_and_uncle_proposals` |
| `CBH-SC-05` | **超大侧链满块读取**<br>~550KB 侧链块 via `get_fork_block` | `submit_block` | 在同高度构造一个含 ~550KB 夹缝大交易（总块贴近 `597_000 B`）的非规范侧链块落库 | `get_block(fork_hash)` 返回 `null`，而 `get_fork_block(fork_hash, "0x0")`（~1.15 MB）与 `get_fork_block(fork_hash, "0x2")` 均完整无截断返回且 molecule 双向一致（`INV-CHAIN-03`、`INV-CHAIN-05`） | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_550kb_side_chain_fork_block` → `len(fork_v0_hex) > 1100000` + `scale_env.asserter.assert_inv_chain_03_fork_isolation` |
| `CBH-SC-06` | **2 MiB 请求上限 vs 多满块超大响应 Batch 边界** | HTTP / TCP Batch 构造 | (a) 构造 HTTP 请求体 `> 2 MiB` 的超大 `get_block_hash` Batch（如 ~30,000 条请求）发送至节点（即便 `rpc.max_request_body_size = 10485760`）；<br>(b) 经 TCP 发送单行 `> 2 MiB` 的 Batch 请求；<br>(c) 构造小请求体（< 1 KB）的 Batch，一次性请求 3 个满块的 `get_block(..., "0x2", true)`（总响应体积 **~5–6 MiB > 2 MiB**） | (a) HTTP 被 Axum 默认 `DefaultBodyLimit` 拦截返回 **`413 Payload Too Large`**（`rpc/src/server.rs:119-129,220`）；<br>(b) TCP 触发 `LinesCodec::new_with_max_length(2 * 1024 * 1024)` 解码超限断连（`server.rs:165`）；<br>(c) HTTP 响应不受 2 MiB 请求限流影响，成功返回完整 ~5–6 MiB JSON 数组（验证请求限流与响应传输边界的不对称性） | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_2mib_request_limit_vs_5mib_response_asymmetry` → `_assert_oversized_http_and_tcp_rejected` + `_verify_5mib_full_blocks_batch` |

---

### 4.2 跨状态转换、Reorg、`truncate`、持久性、并发与多传输层（`CBH-ST-*`）

> 共 **11 个** 原子测试点（`CBH-ST-01` ~ `CBH-ST-11`）。

| 测试点 ID | 场景类别 | 前置与触发动作 | 预期结果（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `CBH-ST-01` | **受控 Reorg：主链与侧链角色完全互换** | 双节点同步至高度 `H` 后断连：节点 A 挖 2 块 `A1, A2`（含普通 tx），节点 B 挖 3 块 `B1, B2, B3`（先向 A 提交 `B1` 验证 `get_fork_block(B1) != null`），随后重连触发 A 重组切至 B 链 | 重组完成后：<br>1. `get_tip_block_number == H + 3`、`get_tip_header == B3`、`get_block_hash(H+1..H+3)` 与 `get_block_by_number` / `get_header_by_number` 全部切换至 `B1..B3`；<br>2. 原主链 `A1, A2`：`get_block` / `get_header` / `get_block_filter` 全部变为 **`null`**，**`get_fork_block(A1/A2, 0/2)` 变为返回原 `A1/A2` 完整区块**（`detach_block` 仅删 `COLUMN_INDEX`，不删 `COLUMN_BLOCK_HEADER`/`BODY`，`transaction.rs:299-309`）；<br>3. 原侧链 `B1`：`get_fork_block(B1)` 变为 **`null`**，`get_block(B1)` / `get_header(B1)` 变为非 `null`（`INV-CHAIN-01..03`） | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_dual_node_reorg_canonical_swap_filter_median_and_live_cells` → `rpc_a.get_block_hash(num_hex) == exp_b` + `rpc_a.get_fork_block(old_a, '0x2') is not None` |
| `CBH-ST-02` | **更短高度更高总难度 Reorg（Tip 高度回退）** | 构造新主链总难度高于旧主链但高度更低（如 `new_tip < old_tip`，通过调整 dummy/spec 难度或更少块更高目标），触发重组 | `get_tip_block_number` 与 `get_tip_header.number` 精确回退至 `new_tip`；所有高度 `n ∈ (new_tip, old_tip]` 的 `get_block_hash(n)` / `get_block_by_number(n)` / `get_header_by_number(n)` 立即变为 `null` | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_shorter_higher_difficulty_and_cross_epoch_reorg_dirty_epoch_index` → `_assert_short_high_diff_reorg_state` |
| `CBH-ST-03` | **`truncate(target_tip_hash)` 回滚与残留/脏缓存核验** | 单节点挖至 `H + 3`（确认 `BlockFilter` 已追平、并预先查询 `H+1..H+3` 预热 `StoreCache`），调用 `truncate(hash_H)` 回滚至 `H`，再挖 1 新块 `H+1'` | 1. 截断后立即验证：`get_tip_block_number == H`、`get_tip_header.hash == hash_H`；对 `H+1..H+3` 的 `get_block_hash` / `get_block_by_number` / `get_header_by_number` / `get_block` / `get_header` / `get_block_filter` 均立即返回 **`null`**（内存 `StoreCache` 无规范链脏读）；<br>2. **【源码实证行为】**因 `chain/src/verify.rs:886-888` 误遍历空 `fork.attached_blocks()` 未删除块体，**`get_fork_block(old_hash_H+1..H+3)` 仍返回被截断的区块！**<br>3. 挖出新块 `H+1'` 后，规范链接口指向 `H+1'`，且 `BlockFilter` 沿新主链自动从 `H+1'` 重建并通过 `INV-CHAIN-04` | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_truncate_cache_coherence_cross_epoch_pool_and_resubmit_bug` → `rpc_b.get_block(old_h, '0x2', False) is None` + `rpc_b.get_header(old_h, '0x1') is None` + `rpc_b.get_block_filter(old_h) is None` + `fork_blk == state.old_blocks_v2[h_num]` |
| `CBH-ST-04` | **`get_block_filter` Reorg 链式重建与异步追平** | Reorg 前确认 `A1, A2` 均已有合法 `BlockFilter`；Reorg 切到 `B1, B2, B3` 后等待后台 `BlockFilter` 追平 | `block-filter/src/filter.rs:91-105` 从旧 `META_LATEST_BUILT_FILTER_DATA_KEY` 回溯至共同祖先 `H`，重算 `B1..B3`：验证 `filter_hash(B1)` 严格衔接 `filter_hash(H)`、`B1..B3` 满足 `INV-CHAIN-04`，且旧 `A1, A2` 经 `get_block_filter` 返回 `null` | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_dual_node_reorg_canonical_swap_filter_median_and_live_cells` → `asserter_a.assert_inv_chain_04_filter_chain` |
| `CBH-ST-05` | **优雅关闭重启持久性** | 节点保有规范主链（含多 tx 块）、侧链块与已构建 `BlockFilter`，正常 stop 后重启 | 重启后 9 接口对主链块、侧链块（`get_fork_block`）、`cycles`（`with_cycles=true`）与 `BlockFilter` 的返回值与重启前逐字节一致 | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_graceful_restart_persistence_cbh_cpd_and_truncate` → `after == before` |
| `CBH-ST-06` | **`SIGKILL` 强杀恢复一致性** | 节点在连续出块与并发读取期间发送 `SIGKILL` 强制终止，随后重新启动 | 重启后不报 `-201 ChainIndexIsInconsistent` / `-202 DatabaseIsCorrupt`，对 `0..=tip` 执行域 1 对账器全部满足 `INV-CHAIN-01..05` | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::test_graceful_and_sigkill_restart_persistence_and_crash_recovery` → `after_quiescent_kill == before_graceful` + `asserter.assert_all` |
| `CBH-ST-07` | **多节点 P2P 同步视图一致性与侧链局部性** | 节点 A 产块（并仅在 A 本地提交一个非规范侧链块 `fork_A`），节点 B 通过 P2P 同步至相同 `tip` | 两节点对 `0..=tip` 的 8 个规范链接口返回逐字节完全一致；同时验证 `get_fork_block(fork_A)` 在节点 A 返回完整块、在未收过该分叉的节点 B 返回 `null`（锁定 RPC 文档中多节点侧链局部性契约） | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_side_chain_fork_isolation_median_and_p2p_locality` → `rpc_b.get_fork_block(fork_hash, '0x2') is None` |
| `CBH-ST-08` | **JSON-RPC Batch 混合请求（全 9 接口混编）** | 单次 Batch 数组同时包含全部 9 个接口的合法调用、缺失返回 `null`、`verbosity` 越界 `-32602` 与类型错 `-32602` | 返回与请求等长的 JSON 数组，各元素 `id` 严格匹配，正常项返回正确 `result`，异常项各自返回精确 `-32602` 且互不干扰（`rpc/src/server.rs:284-296`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_st_08_mixed_batch_all_9_methods` → `assert_jsonrpc_error(-32602)` |
| `CBH-ST-09` | **跨传输层一致性（HTTP vs WebSocket vs TCP）** | 启用 `ws_listen_address` 与 `tcp_listen_address`，对全部 9 接口（含 `v=0/1/2`、`with_cycles=true/false`、`null` 返回与 `-32602` 错误）分别经 HTTP、WS、TCP 调用 | 三种传输层返回的 JSON `result` 与 `error`（code/message）完全一致（`rpc/src/server.rs:59-88`） | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg1_cross_transport_parity_all_30_rpcs` → `_verify_cbh_9_parity` |
| `CBH-ST-10` | **高并发读 × 持续出块/Reorg 快照隔离竞态** | 多线程高频并发调用全部 9 接口，同时后台持续出块与触发 Reorg | 全程零 `-1 CKBInternalError`、零 `-201 ChainIndexIsInconsistent`、零连接异常；单次 `get_block` 内部 `header.hash` 与 `transactions_root` 自洽无撕裂；专项压力覆盖**唯一不走 `Snapshot` 而直读 `ChainDB` 的 `get_block_filter`**（`chain.rs:1734`）在 Reorg 瞬间无 panic 或内部错 | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::test_concurrent_chain_and_stats_reads_under_mining_and_reorg` → `_verify_cbh_race_iteration` + `counters['cbh'] >= 20` |
| `CBH-ST-11` | **区块类型 × `verbosity` × `with_cycles` 全笛卡尔积回归矩阵** | 在单状态机内覆盖：Genesis 块、空块、多 tx 普通块、含 extension 块、含 uncles & proposals 块、`process_block_without_verify` 块，分别执行 `(verbosity ∈ {null, 0, 2}) × (with_cycles ∈ {null, false, true})` 与头类 `verbosity ∈ {null, 0, 1}` | 100% 匹配 3.1 节真值矩阵，且全量满足 `INV-CHAIN-01`、`INV-CHAIN-02`、`INV-CHAIN-05` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_aux_ibd_latch_out_of_order_median_cartesian_and_reorg` → `_assert_block_cartesian_matrix` |

---

### 4.3 `ckb.toml` 配置项联动矩阵（`CBH-CFG-*`）

> 共 **11 个** 原子测试点（`CBH-CFG-01` ~ `CBH-CFG-11`），显式标明与 **Layer 1 配置层** 的挂钩点。

| 测试点 ID | `ckb.toml` / Spec 配置项 | 默认值（源码依据） | 影响机制（源码行号） | 测试构造与预期行为 | Layer 1 配置层挂钩点 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- | --- |
| `CBH-CFG-01` | `rpc.modules` | 含 `"Chain"`（`resource/ckb.toml:185-188`） | 移除 `"Chain"` 后走 `update_disabled_methods`（`service_builder.rs:56-59,289-303`） | 从 `rpc.modules` 移除 `"Chain"`，分别用合法与非法参数调用全部 9 接口 → **全部在反序列化前直接返回 `-4` (`RPCModuleIsDisabled`)** | 挂钩 Layer 1 `rpc.modules` 开关矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg2_rpc_module_disable_matrix` → `_assert_disabled_module_methods` + `assert_jsonrpc_error(-4)` + `token in msg` |
| `CBH-CFG-02` | `rpc.enable_deprecated_rpc` | `false`（`configs/rpc.rs:55`） | 9 接口均无 `"deprecated."` 前缀（`service_builder.rs:272-286`） | 在默认 `false` 与 `true` 下全部 9 接口均正常可用，不受 `-2` 影响 | 合并进默认节点，零额外启停 | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cbh_cfg_02_non_deprecated_when_deprecated_disabled` → `'enable_deprecated_rpc = false' in toml_text` + `res is not None` |
| `CBH-CFG-03` | `rpc.rpc_batch_limit` | `None`（不限，`configs/rpc.rs:45`） | `calls.len() > *batch_size` 返回 `-32602`（`server.rs:53-55,275-282`） | 设 `rpc_batch_limit = 9`：含全 9 接口的 Batch 成功；10 条 Batch 返回 `-32602` 且消息含 `"batch size is too large, expect it less than: 9"` | 挂钩 `test_cases/config/test_rpc_batch_limit.py` | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg1_rpc_batch_limits_and_max_request_body_size` → `_assert_batch_limit_boundary` |
| `CBH-CFG-04` | `store.freezer_enable`（主链冻结块正常回读路径） | `false`（`legacy/store.rs:23`, `configs/store.rs:20`） | 启用后 `Shared::spawn_freeze`（`shared.rs:36-38,120-280`）在 `current_epoch > 2` 时将 `0 < n < threshold` 归档至 Freezer 并删除 RocksDB 块体列；`ChainStore::get_block`（`store.rs:44-54`）从 Freezer 回读，`COLUMN_BLOCK_HEADER`/`COLUMN_INDEX`/`COLUMN_BLOCK_FILTER`/`COLUMN_BLOCK_EXT` 保留 | 配短 epoch（`genesis_epoch_length = 1`）+ `freezer_enable = true`，产块至 `epoch > 2` 并等待冻结完成后冷重启：验证冻结块 `0 < n < freezer.number()` 的 `get_block(v=2, false/true)`、`get_block_by_number(v=2, false/true)`、`get_header*(v=0/1)`、`get_block_hash`、`get_block_filter` 均与冻结前完全一致；创世块 `n == 0` 走 RocksDB 亦完全一致 | 挂钩 Layer 1 `store.freezer_enable` 与 `test_freezer_get_blocks_proof.py` | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::TestFreezerSixInOneSentinels::test_01_freezer_canonical_read_after_cold_restart` → `client.get_block(h_tx, '0x2', False) == freezer_env.pre_freeze_tx_block_v2` |
| `CBH-CFG-05` | **`store.freezer_enable` × `verbosity="0x0"`（【重大源码缺陷实证】`get_packed_block` 漏接 Freezer）** | `false` | `store/src/store.rs:498-543` 的 `get_packed_block` **完全未检查 `self.freezer()`**，直接从已被 `wipe_out_frozen_data`（`write_batch.rs:91-119`）删除的 `COLUMN_BLOCK_BODY`/`UNCLE`/`PROPOSAL_IDS` 读取 | 对已冻结主链块 `0 < n < freezer.number()` 调用 `verbosity="0x0"`：<br>(a) **冷缓存**（重启后或 `block_uncles_cache_size=0`）：`get_block(h, "0x0")` 返回 **`null`**（与 `v=2` 矛盾！），`get_block_by_number(n, "0x0")` 返回 **`-201 ChainIndexIsInconsistent`**（`chain.rs:1658-1667`）；<br>(b) **暖缓存**（冻结前读过且未重启、`block_uncles_cache_size > 0` & `block_proposals_cache_size > 0`）：LRU 命中 uncles/proposals 但 `COLUMN_BLOCK_BODY` 为空 → `get_block(h, "0x0")` **静默返回 `transactions=[]` 的损坏块**！锁定此缺陷基线（上游修复后切换断言 `v=0 == v=2`） | 挂钩 Layer 1 `store.freezer_enable` | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::TestFreezerSixInOneSentinels::test_02_freezer_get_packed_block_warm_and_cold_cache_bug` → `assert_jsonrpc_error(-201)` |
| `CBH-CFG-06` | `store.freezer_enable`（侧链清除）& `ancient` 自定义路径 | `ancient = data_dir/ancient`（`app_config.rs:42`） | `wipe_out_frozen_data`（`shared.rs:259-278`）对冻结高度上的侧链块调 `batch.delete_block`（含 `COLUMN_BLOCK_HEADER`）；`SharedBuilder::build_store`（`shared_builder.rs:533-535`）在 `ancient` 打开 Freezer | (a) 在即将冻结的高度预先提交一个侧链块，验证冻结前 `get_fork_block != null`，冻结完成后 `get_fork_block` 变为 **`null`**；<br>(b) 配置自定义顶层 `ancient` 目录，验证 Freezer 文件落盘至指定路径且主链冻结块 `get_block(v=2)` 回读正常 | 挂钩 Layer 1 `ancient` & `store.freezer_enable` | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::TestFreezerSixInOneSentinels::test_03_freezer_side_chain_purge_and_custom_ancient_path` → `client.get_fork_block(freezer_env.fork_block_hash, '0x2') is None` |
| `CBH-CFG-07` | `store.header_cache_size` | `4096`（`legacy/store.rs:35`） | `StoreCache::headers` 为 `LruCache::new(header_cache_size)`（`store/src/cache.rs:38`），被 `get_block_header` 使用（`store.rs:73-91`；注意 `get_packed_block_header` 与 `get_tip_header` 不经过该缓存） | 分别设 `header_cache_size = 0`（禁用缓存）与 `1`（极小值）：节点正常启动不 panic，连续跨块查询 `get_header(0/1)`、`get_header_by_number(0/1)`、`get_block(2)`、`get_fork_block(2)` 结果与默认 `4096` 全等 | 挂钩 Layer 1 `[store]` 缓存矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg4_store_cache_zero_and_eviction_matrix` → `zero_snap == baseline` + `evict_snap == baseline` |
| `CBH-CFG-08` | `store.block_proposals_cache_size`、`store.block_uncles_cache_size`、`store.block_extensions_cache_size` | 均为 `30`（`legacy/store.rs:19,37,39`） | `StoreCache` 三张 LRU（`cache.rs:41,43-44`），被 `get_block` 与 `get_packed_block` 调用（`store.rs:56-62,178-242,520-522`） | 三项同时置 `0`（并另测极小值 `1`），对含 proposals、uncles、extension 的主链与侧链块调用 `get_block*(0/2)` 与 `get_fork_block(0/2)`，验证全量穿透 RocksDB 且返回一致 | 挂钩 Layer 1 `[store]` 缓存矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg4_store_cache_zero_and_eviction_matrix` → `zero_snap == baseline` + `evict_snap == baseline` |
| `CBH-CFG-09` | `store.block_tx_hashes_cache_size` | `30`（`legacy/store.rs:38`） | `StoreCache::block_tx_hashes`（`cache.rs:42`），用于 `get_block_txs_hashes`（`store.rs:150-175`，内部验证/同步路径，9 个 RPC 不直接调用） | 设 `block_tx_hashes_cache_size = 0` 与 `1`，验证节点出块、Reorg 与 9 接口全量查询无异常 | 挂钩 Layer 1 `[store]` 缓存矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg4_store_cache_zero_and_eviction_matrix` → `zero_snap == baseline` + `evict_snap == baseline` |
| `CBH-CFG-10` | `network.support_protocols`（移除/恢复 `"Filter"`） | 默认含 `"Filter"`（`resource/ckb.toml:107`） | `Launcher::start_block_filter`（`util/launcher/src/lib.rs:273-283`）仅当列表含 `SupportProtocol::Filter` 时启动 `BlockFilterService` | (a) 移除 `"Filter"` 启动并出块：Genesis（`0`）与全部新主链块调用 `get_block_filter` **均返回 `null`**；<br>(b) 恢复 `"Filter"` 重启节点：`BlockFilter::start` 自动从高度 `0` 回补构建至 `tip`，全部主链块恢复非 `null` 且满足 `INV-CHAIN-04` | 挂钩 Layer 1 `network.support_protocols` | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg2_eaglesong_integration_test_panic_and_filter_backfill` → `asserter.assert_inv_chain_04_filter_chain` |
| `CBH-CFG-11` | `rpc.ws_listen_address`、`rpc.tcp_listen_address` 与 `rpc.max_request_body_size` | `None` / `None` / 模板 `10485760`（`resource/ckb.toml:182,191-192`） | WS/TCP 共享同一 `MetaIoHandler`（`server.rs:57-88`）；`max_request_body_size` 在 Axum 路由中未绑定 `DefaultBodyLimit`（`server.rs:119-129`） | 验证启用 WS/TCP 后 9 接口三通道一致；并验证将 `rpc.max_request_body_size` 设为 `10485760`（10 MiB）或极小值（如 `1024`）均不影响 Axum 实际 2 MiB 请求体上限（锁定配置失效陷阱） | 挂钩 Layer 1 `[rpc]` 传输配置 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg1_rpc_batch_limits_and_max_request_body_size` → `_assert_three_transport_equal` + `over_resp.status_code == 413` |

---

## 5. `ckb-py-integration-test` 存量覆盖审计（Gap Analysis）

### 5.1 存量文件盘点（基于 `0.211.0` 基线，附注 `rewrite/blackbox-v2` 进展）

全仓扫描 `nervosnetwork/ckb-py-integration-test@0.211.0`（`64c34a248d2e5559f2cd06260df44e1ee9725efb`）中 9 个接口的调用，呈现极端的 **「高频工具调用、极低契约断言」** 结构：

- **A. 含少量实质性断言的存量文件（4 个）**：
  1. `test_cases/replace_rpc/test_rpc.py`：`test_01_with_error`（L53-65）断言 `get_block_by_number("0")` 报 `without \`0x\` prefix`（但 L67-78 `test_01_with_error_2` 断言 `"" in msg` 为空断言；`test_max_response` 已 `@pytest.mark.skip`）。
  2. `test_cases/config/test_rpc_batch_limit.py`（L24-69）：用 `curl` 测 `get_block_by_number("0x0")` Batch 长度 10 成功 / 11 超限（未覆盖其余 8 接口，且未使用结构化 JSON-RPC 断言）。
  3. `test_cases/ckb_cli/test_support_ckbrpc_106_111.py`（L103-128）：经 `ckb-cli` 间接测空块 `get_block` / `get_block_by_number` 的 `--with-cycles` 返回 `"[]"`（未直接测 JSON-RPC 协议、创世块、多 tx 块或 `verbosity=0`）。
  4. `test_cases/light_client/test_freezer_get_blocks_proof.py`（L38-107）：启用 `store.freezer_enable=true` + `block_uncles_cache_size=0` 并断言 `get_block_hash(frozen) == frozen_hash`，但核心目标是 light-client P2P `GetBlocksProof`，未测冻结块的 `get_block(0/2)` / `get_header*` / `get_block_filter`。
- **B. 纯辅助工具 / 轮询调用（不构成契约覆盖）**：
  - `get_tip_block_number`（43 文件）、`get_tip_header`（14 文件）、`get_block_by_number`（14 文件）、`get_block`（7 文件）、`get_block_hash`（7 文件）、`get_header`（仅 1 文件 `test_21_dao_pre_script_verification.py` 用 `client.call("get_header", [hash])` 绕过 `RPCClient` 取 epoch）。
- **C. 存量完全零覆盖接口（`0.211.0` 基线 3 个）**：
  - **`get_header_by_number`**：全仓 **0 引用**；
  - **`get_block_filter`**：全仓 **0 引用**；
  - **`get_fork_block`**：`0.211.0` 基线 **0 引用**（附注：在 `rewrite/blackbox-v2` 域 2 试点中，`test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py:775,953` 与 `test_pool_lifecycle_and_reconcile.py:579` 已将其作为侧链辅助断言调用 `verbosity="0x2"`，但未测 `verbosity=0/1`、主链短路与 `truncate`/Freezer 行为）。

---

### 5.2 逐项 Gap Analysis 映射表（72 / 72 全覆盖盘点，对照 `0.211.0` 基线）

| 分类 | 测试点 ID | 覆盖状态 | 存量位置（`0.211.0` 基线） | 差距说明 |
| --- | --- | :---: | --- | --- |
| **入参**（24） | `CBH-IN-01` ~ `CBH-IN-11` | **未覆盖** | 无 | 缺失 JSON-RPC 帧错误、三类宏分发路径差异（多余位置参数静默忽略 vs 严苛拒收）、`get_tip_header` 缺省等价及 `H256` 全部边界 |
| | `CBH-IN-12` | **部分覆盖** | 多文件常规调用 `get_block_by_number` / `get_block_hash` | 仅测 `"0x0"` 与常规块高，缺失大小写等价、`tip + 1`、`u64::MAX` 返 `null` |
| | `CBH-IN-13` | **未覆盖** | 无 | 缺失 `u64::MAX + 1` 整数溢出测试 |
| | `CBH-IN-14` | **部分覆盖** | `test_cases/replace_rpc/test_rpc.py::test_01_with_error` | 仅测 `get_block_by_number("0")` 缺 `0x`；缺冗余前导零、大写 `0X`、负号及 `get_header_by_number` / `get_block_hash` |
| | `CBH-IN-15` ~ `CBH-IN-24` | **未覆盖** | 无 | 完全缺失 `BlockNumber` 非法字符/正号陷阱、所有 `verbosity` 合法与越界（含块接口 `1`、头接口 `2`）、`with_cycles` 非法类型、以及存在性短路早于 `verbosity` 校验的 `CBH-IN-23`/`CBH-IN-24` 哨兵 |
| **出参**（20） | `CBH-OUT-01` | **部分覆盖** | 多文件默认 `get_block` / `get_block_by_number` | 仅提取个别字段，未验 4 键 vs 5 键（`extension` `skip_serializing_if`）及全字段线编码 |
| | `CBH-OUT-02` ~ `CBH-OUT-04` | **未覆盖** | 无 | 全仓从未测试 `verbosity="0x0"` 块 Molecule 线编码，也未直测 JSON-RPC `with_cycles=true` 多交易块 |
| | `CBH-OUT-05` | **部分覆盖** | `test_cases/ckb_cli/test_support_ckbrpc_106_111.py:103-128` | 仅借 `ckb-cli` 测普通空块 `cycles=="[]"`，未直测 JSON-RPC 与创世块（`txs.len()>=2` 但 `cycles==[]`） |
| | `CBH-OUT-06` ~ `CBH-OUT-07` | **未覆盖** | 无 | 缺失 `process_block_without_verify` 块 `cycles==null`、叔块/提案 Schema 与承诺哈希校验 |
| | `CBH-OUT-08` | **部分覆盖** | 多文件 `get_tip_header`、`test_21_dao_pre_script_verification.py` `get_header` | 仅读 `hash`/`epoch`，未验 12 键完整 Schema 与线编码；`get_header_by_number` 零覆盖 |
| | `CBH-OUT-09` ~ `CBH-OUT-11` | **未覆盖** | 无 | 缺失头类 `verbosity="0x0"` 精确 208B Molecule 解码、多入口一致性与侧链/越界返回 `null` |
| | `CBH-OUT-12` | **部分覆盖** | 43 文件 `get_tip_block_number` | `RPCClient.get_tip_block_number` 强转 `int(..., 16)` 丢弃原始 hex 线编码，缺 `INV-CHAIN-01` 对账 |
| | `CBH-OUT-13` | **部分覆盖** | 7 文件 `get_block_hash` | 仅辅助取哈希，缺 `n > tip` 返 `null` 与 `genesis_hash` 断言 |
| | `CBH-OUT-14` ~ `CBH-OUT-20` | **未覆盖** | 无 | `get_fork_block`（`0.211.0` 基线）与 `get_block_filter`（全仓）100% 零覆盖，缺失 GCS 成员与链式哈希 Oracle |
| **尺度极值**（6） | `CBH-SC-01` ~ `CBH-SC-06` | **未覆盖** | 无（`test_rpc.py::test_max_response` 长期 `skip`） | 完全缺失空块、550KB 夹缝块、597KB 近千笔满块、1,500 提案+2 叔块、550KB 侧链块与 2 MiB 请求/大响应不对称边界 |
| **状态/联动**（11） | `CBH-ST-01` ~ `CBH-ST-11` | **未覆盖** | 无 | 完全缺失 Reorg 主侧链互换、短高难回退、`truncate` 残留侧链块、Filter 重建、优雅重启/`SIGKILL` 恢复、多节点一致、9 接口混合 Batch、WS/TCP 一致、高并发读竞态与全三维回归矩阵 |
| **配置**（11） | `CBH-CFG-01` ~ `CBH-CFG-02` | **未覆盖** | 无 | 缺失禁用 `Chain` 模块 `-4` 与 `enable_deprecated_rpc` 确认 |
| | `CBH-CFG-03` | **部分覆盖** | `test_cases/config/test_rpc_batch_limit.py` | 仅用 `curl` 测 `get_block_by_number` 批量 10/11，未覆盖 9 接口 |
| | `CBH-CFG-04` | **部分覆盖** | `test_cases/light_client/test_freezer_get_blocks_proof.py` | 开启 Freezer 且验了 `get_block_hash`，未测冻结块的 `get_block(v=2)` / `get_header*` / `get_block_filter` |
| | `CBH-CFG-05` ~ `CBH-CFG-07` | **未覆盖** | 无 | 缺失 Freezer × `v=0` 重大缺陷回归、侧链冻结清理、自定义 `ancient` 与 `header_cache_size=0` |
| | `CBH-CFG-08` | **部分覆盖** | `test_freezer_get_blocks_proof.py:41-42` | 仅将 `block_uncles_cache_size=0` 作夹具配置背景，未验证 9 接口无回归且缺 `proposals`/`extensions` 置 0 |
| | `CBH-CFG-09` ~ `CBH-CFG-11` | **未覆盖** | 无 | 缺失 `block_tx_hashes_cache_size=0`、禁用/恢复 `"Filter"` 协议与 WS/TCP/`max_request_body_size` 对照 |

**覆盖率统计汇总（共 72 个原子测试点）**：
- **已覆盖**：**0**（0.0%）
- **部分覆盖**：**10**（13.9%，IN: 2 [`CBH-IN-12, CBH-IN-14`]；OUT: 5 [`CBH-OUT-01, 05, 08, 12, 13`]；SC: 0；ST: 0；CFG: 3 [`CBH-CFG-03, 04, 08`]）
- **未覆盖**：**62**（86.1%，IN: 22；OUT: 15；SC: 6；ST: 11；CFG: 8）
- **精确算术核对**：
  - 按状态加总：`0 + 10 + 62 = 72`（`0.0% + 13.9% + 86.1% = 100.0%`）
  - 按类别加总：IN `24`（`0+2+22`）+ OUT `20`（`0+5+15`）+ SC `6`（`0+0+6`）+ ST `11`（`0+0+11`）+ CFG `11`（`0+3+8`）= **`72`**。

---

### 5.3 `framework/rpc.py` 现有封装瓶颈与轻量改进建议（仅分析，不改代码）

核验当前仓库 `framework/rpc.py:14-84,154-156,295-336`：
- **已落地可用底座**：`rewrite/blackbox-v2` 已在 `framework/rpc.py:295-336` 合入 `call_raw()` 与 `call_full()`，并在 `framework/light_fixture.py` 提供了单节点轻夹具基线，完全可直接用于所有协议帧、错误码、省略/多余位置参数及原始线编码断言。
- **9 个快捷封装中发现的 5 处存量缺陷（实现阶段建议优先选用 `call_full` 或顺带修复）**：
  1. **`get_header_by_number` 吞掉 `verbosity` 参数（真实代码 Bug，`framework/rpc.py:38-40`）**：
     ```python
     def get_header_by_number(self, block_number, verbosity):
         return self.call("get_header_by_number", [block_number])
         # , verbosity])
     ```
     签名强制要求传入 `verbosity`，但实际完全未发送该参数！
  2. **完全缺失 `get_header` 封装**：`RPCClient` 未定义 `get_header()` 方法（导致存量测试只能裸调 `client.call("get_header", [hash])`）。
  3. **`get_fork_block(self, block_hash, verbosity)` 未设 `verbosity=None` 默认值**（`framework/rpc.py:35-36`），且强制发送 2 参。
  4. **`get_block` / `get_block_by_number` / `get_tip_header` 写死固定数组长度**（`framework/rpc.py:68-83,154-155`）：始终发送 `[id, verbosity, with_cycles]`（长 3）或 `[verbosity]`（长 1），无法测 1 参/2 参/0 参省略形态。
  5. **`get_tip_block_number()` 强转 `int(..., 16)`**（`framework/rpc.py:14-15`）：丢弃原始 `"0x..."` 线编码格式，边界测试须改用 `call_full("get_tip_block_number", [])` 验证无冗余前导零小写 hex。

---

## 6. 去重合并、夹具复用与分级回归方案

### 6.1 黄金共享夹具映射（耗时压缩）

杜绝复用 `test_cases/rpc/node_fixture.py` 的「4 节点 + 预挖 1100 块」重型夹具（90–150s），全部收敛至 4 类轻夹具：
1. **`GoldenChainSingleNodeFixture`**（复用 `framework/light_fixture.py`，1 节点，启用 `Chain` + `IntegrationTest` + 默认 `"Filter"`，预挖 15 块，启停 ~6s）→ 承载 `FG-01`（纯只读毫秒级参数化）与 `FG-02`（全出参/Molecule/Filter/`truncate` 主组），挂载域 1 对账器 `ChainReconciler`（`INV-CHAIN-01..05`）。
2. **`GoldenReorgPairFixture`**（2 节点同步至 15 块后断连分叉 + 重连重组）→ 承载 `FG-03`，一次建链同时覆盖 Reorg 主侧链互换、高度回退、Filter 重建、多节点同步、优雅重启与 `SIGKILL` 恢复。
3. **`GoldenScaleFixture`**（1 节点开启 WS/TCP，预挖 15 块，按需复用 `submit_block` 构造器）→ 承载 `FG-04` 全部 6 个尺度极值点。
4. **`IsolatedConfigFixture` / `FreezerShortEpochFixture`**（轻量按配置组聚类重启，其中 Freezer 夹具配 `genesis_epoch_length = 1` 仅需少量块即跨过 `THRESHOLD_EPOCH = 2`）→ 承载 `FG-05`、`FG-06`、`FG-07`。

### 6.2 合并后的 7 个高内聚测试场景组（Fixture Groups）

按「相同 `ckb.toml` 配置 + 共享状态机」将全部 **72 个** 原子测试点合并为 **7 个场景组**，实现 **100% 双向映射零覆盖丢失**：

| 场景组 ID | 实际文件（按右列 ID 汇总，分支见各点） | 节点拓扑与夹具 | 夹具生命周期与执行策略 | 覆盖的原子测试点 ID（精确列表） | 数量 |
| --- | --- | --- | --- | --- | :---: |
| **`FG-01`**<br>参数解析、宏路径与短路哨兵组 | [`test_chain_params_and_protocol.py`](../../../test_cases/chain_v2/test_chain_params_and_protocol.py) | **1 节点**，复用 `GoldenChainSingleNodeFixture`（零额外启停） | `@pytest.mark.parametrize` 毫秒级跑完 9 接口协议帧、Path A/B/C 差异、`H256`/`Uint64`/`Uint32`/`bool` 全边界、`CBH-IN-23`/`CBH-IN-24` 存在性短路哨兵、9 接口混合 Batch 与 `enable_deprecated_rpc=false` 确认 | `CBH-IN-01` ~ `CBH-IN-24`、`CBH-ST-08`、`CBH-CFG-02` | **26** |
| **`FG-02`**<br>主链 8 查询接口出参、Molecule、Filter 与 `truncate` 主组 | [`test_chain_destructive_and_sentinels.py`](../../../test_cases/chain_v2/test_chain_destructive_and_sentinels.py)<br>[`test_chain_lifecycle_and_reconcile.py`](../../../test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py)<br>[`test_chain_reorg_and_truncate.py`](../../../test_cases/chain_v2/test_chain_reorg_and_truncate.py) | **1 节点**，`GoldenChainSingleNodeFixture`（预挖 15 块） | 单次线性状态机 + `ChainReconciler`（`INV-CHAIN-01..05`）：① Genesis(0块) + 无输出空块 + 奖励空块；② 构造含 `>=3` tx、proposals、uncles 与 RFC0044 extension 的区块 + 1 个 `process_block_without_verify` 块；③ 执行 `verbosity × with_cycles` 完整矩阵、208B Header & `table Block`/`BlockV1` 独立 Molecule 解码、GCS Filter 链式哈希与成员 Oracle；④ 执行 `truncate` 验证规范链立变 `null`、截断块残留于 `get_fork_block` 及新块自愈重建 Filter | `CBH-OUT-01` ~ `CBH-OUT-13`、`CBH-OUT-17` ~ `CBH-OUT-19`、`CBH-ST-03`、`CBH-ST-11` | **18** |
| **`FG-03`**<br>双节点 Reorg、`get_fork_block` 与持久恢复组 | [`test_chain_destructive_and_sentinels.py`](../../../test_cases/chain_v2/test_chain_destructive_and_sentinels.py)<br>[`test_chain_reorg_and_truncate.py`](../../../test_cases/chain_v2/test_chain_reorg_and_truncate.py) | **2 节点**，`GoldenReorgPairFixture`（同步至 15 块后断连分叉） | 一次双节点拓扑打包覆盖：① 同步一致性与侧链局部性；② 侧链块 `get_fork_block(0/2)` 与主链严格互斥；③ 受控 Reorg 主侧链角色互换 + Filter 链式重建 + 退化主链块被 Filter 屏蔽；④ 短高难 Reorg 高度回退；⑤ 优雅重启持久性 + `SIGKILL` 强杀恢复对账 | `CBH-OUT-14` ~ `CBH-OUT-16`、`CBH-OUT-20`、`CBH-ST-01`、`CBH-ST-02`、`CBH-ST-04` ~ `CBH-ST-07` | **10** |
| **`FG-04`**<br>Block Size / Proposals / 侧链尺度与 2 MiB 传输上限组 | [`test_chain_scale_and_limits.py`](../../../test_cases/chain_v2/test_chain_scale_and_limits.py) | **1 节点**，`GoldenScaleFixture`（启用 WS/TCP，预挖 15 块） | 依次构造并验证：空块、550KB 大 `outputs_data`/`witnesses` 夹缝块、近千笔 `597_000B` 满块 vs `597_001B` 超限块、`1_500` proposals + `2` uncles 块 vs `1_501` 块、550KB 侧链满块、以及 `> 2 MiB` HTTP/TCP 请求截断 vs `~5 MiB` 多满块 HTTP 响应 Batch | `CBH-SC-01` ~ `CBH-SC-06` | **6** |
| **`FG-05`**<br>RPC 模块、Batch 上限、多传输与 Filter 开关组 | [`test_chain_config_and_spec_matrix.py`](../../../test_cases/chain_v2/test_chain_config_and_spec_matrix.py) | **1 节点**，`IsolatedConfigFixture`（3 次轻量切换，0–5 块） | (a) 开启 WS/TCP + `rpc_batch_limit=9` + `max_request_body_size` 对照 → 验 9 接口三通道一致与 9/10 Batch 边界；(b) 移除 `"Chain"` → 验全 9 接口返回 `-4`；(c) 移除 `"Filter"` 验全 `null`，再恢复 `"Filter"` 重启验自动从 0 回补构建 | `CBH-ST-09`、`CBH-CFG-01`、`CBH-CFG-03`、`CBH-CFG-10`、`CBH-CFG-11` | **5** |
| **`FG-06`**<br>`[store]` 零缓存配置矩阵与并发读写竞态组 | [`test_chain_config_and_spec_matrix.py`](../../../test_cases/chain_v2/test_chain_config_and_spec_matrix.py)<br>[`test_chain_destructive_and_sentinels.py`](../../../test_cases/chain_v2/test_chain_destructive_and_sentinels.py) | **1 节点**，`IsolatedConfigFixture`（2 次配置：全 0 缓存 → 全 1 缓存） | `header_cache_size`、`block_proposals_cache_size`、`block_uncles_cache_size`、`block_extensions_cache_size`、`block_tx_hashes_cache_size` 全置 `0` 与 `1`，验证全量查询一致并在零缓存下施加多线程并发读 × 持续出块/Reorg 压测（重点覆盖直读 `ChainDB` 的 `get_block_filter`） | `CBH-ST-10`、`CBH-CFG-07`、`CBH-CFG-08`、`CBH-CFG-09` | **4** |
| **`FG-07`**<br>Freezer 冷存储归档与 `get_packed_block` 缺陷锁定组 | [`test_chain_destructive_and_sentinels.py`](../../../test_cases/chain_v2/test_chain_destructive_and_sentinels.py) | **1 节点**，`FreezerShortEpochFixture`（`freezer_enable=true`, 自定义 `ancient`, `genesis_epoch_length=1`） | 产块含多 tx 与侧链块推进至 `epoch > 2` 等待冻结完成后：(a) 暖缓存下实证 `get_block(v=0)` 静默空交易缺陷；(b) 冷重启后验证主链冻结块 `v=2`/`get_header*`/`get_block_hash`/`get_block_filter` 正常、侧链块被清返 `null`，并锁定 `get_block(v=0) == null` 与 `get_block_by_number(v=0) -> -201` 缺陷基线 | `CBH-CFG-04`、`CBH-CFG-05`、`CBH-CFG-06` | **3** |

**零覆盖丢失数学校验**：
- **按 FG 加总**：`FG-01` (26) + `FG-02` (18) + `FG-03` (10) + `FG-04` (6) + `FG-05` (5) + `FG-06` (4) + `FG-07` (3) = **`72` 个原子测试点**。
- **按类别双向集合校验**：
  - `CBH-IN-01..24` (24) = `FG-01` (24)
  - `CBH-OUT-01..20` (20) = `FG-02` (16) ∪ `FG-03` (4)
  - `CBH-SC-01..06` (6) = `FG-04` (6)
  - `CBH-ST-01..11` (11) = `FG-01` (1) ∪ `FG-02` (2) ∪ `FG-03` (6) ∪ `FG-05` (1) ∪ `FG-06` (1)
  - `CBH-CFG-01..11` (11) = `FG-01` (1) ∪ `FG-05` (4) ∪ `FG-06` (3) ∪ `FG-07` (3)

### 6.3 L0 / L1 / L2 三级回归方案与耗时预算

| 回归级别 | 包含场景组 | 覆盖原子点数 | 预估耗时 | 定位与触发时机 |
| :---: | --- | :---: | :---: | --- |
| **L0（Smoke / PR 门禁）** | `FG-01` + `FG-02` | **44 / 72**（61.1%） | **~15–22s**（仅 1 次单节点轻启停） | 每次 PR 必跑：全量参数/协议/短路哨兵 + 8 主链接口完整出参、Molecule 解码、Filter Oracle、`truncate` 与 4 态矩阵 |
| **L1（Core / 发版必跑）** | L0 + `FG-03` + `FG-04` + `FG-05` | **65 / 72**（90.3%） | **~55–80s** | Release / RC / 主干回归：补齐双节点 Reorg 主侧链互换、550KB/597KB/1500 提案满块与 2 MiB 传输、WS/TCP 一致与 `"Chain"`/`"Filter"` 开关 |
| **L2（Full / 夜间全量）** | L1 + `FG-06` + `FG-07` | **72 / 72**（100.0%） | **~150–210s**（含 Freezer 60s 周期等待） | Nightly 全量回归：补齐 `[store]` 全零缓存、高并发读写竞态与 Freezer 冷存储归档及 `get_packed_block` 缺陷锁定 |

---

## 7. 源码与文档差异、真实缺陷与风险提示

灰盒逐行核验 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 发现以下 **8 条高价值源码真相与缺陷**，实现与评审阶段须严格遵照：

1. **【重大真实源码缺陷】`ChainStore::get_packed_block` 漏接 Freezer 回读，导致冻结块 `verbosity="0x0"` 彻底异常（`store/src/store.rs:498-543`）**：
   - `ChainStore::get_block`（`store.rs:44-54`）对 `0 < header.number() < freezer.number()` 实现了 Freezer 回读；但 `get_packed_block` 完全未检查 `self.freezer()`！
   - `Shared::wipe_out_frozen_data`（`shared/src/shared.rs:220-257`、`store/src/write_batch.rs:91-119`）在冻结后会删除 `COLUMN_BLOCK_BODY`/`COLUMN_BLOCK_UNCLE`/`COLUMN_BLOCK_PROPOSAL_IDS`/`COLUMN_BLOCK_EXTENSION` 且**不清理内存 `StoreCache` LRU**。
   - **黑盒后果**：对已冻结主链块调用 `verbosity="0x0"`，冷缓存下 `get_block` 返回 **`null`**、`get_block_by_number` 返回 **`-201 ChainIndexIsInconsistent`**（`chain.rs:1658-1667`）；若 `block_uncles` 与 `block_proposals` LRU 仍暖，则**静默返回 `transactions = []` 的损坏块**！而同一区块的 `verbosity="0x2"` 却能正常返回完整块。
2. **【隐蔽契约差异】存在性短路早于业务 `verbosity` 校验，且 `get_fork_block` 方向相反（`rpc/src/module/chain.rs:1652-1655,1678-1680,1704-1707,2127-2145,2289-2311`）**：
   - 不同于 `get_transaction` 先验 `verbosity` 再查库，`get_block`/`get_block_by_number`/`get_header`/`get_header_by_number` 均先判断规范链存在性，不存在/侧链/越界高度直接 `return Ok(None)`，**吞掉越界 `verbosity`（如 `"0x1"`/`"0x2"`/`"0x3"`）不报 `-32602`**。
   - 反之，`get_fork_block` 仅对**主链块**先短路返回 `Ok(None)`；对**不存在哈希**传入 `verbosity="0x1"`/`"0x3"` 则穿透守卫并报错 `-32602`！
3. **【文档注释错误 × 2】`Header` 是定长 `struct` 而非 `table`；`BlockFilter.hash` 漏写内层哈希**：
   - `rpc/src/module/chain.rs:346,423,723` 注释写 `schema table Header`，实际 `util/gen-types/schemas/blockchain.mol:84-87` 为定长 `struct Header`（固定 **208 字节**，无 table 头部开销）。
   - `util/jsonrpc-types/src/blockchain.rs:1408` 注释写 `blake2b(parent_block_filter_hash | current_block_filter_data)`，实际 `util/types/src/utilities/block_filter.rs:50-61` 为 **`blake2b_256(parent_block_filter_hash || blake2b_256(raw_filter_data_bytes))`**（对 `filter_data` 先求了一次 `calc_raw_data_hash()`）。
4. **【源码实现 Bug】`truncate` 未删除被截断的块体与块头（`chain/src/verify.rs:886-888`）**：
   - `make_fork_for_truncate` 将截断块放入 `fork.detached_blocks`，而 `truncate` 第 886 行却遍历空的 `fork.attached_blocks()` 执行 `db_txn.delete_block`，导致被截断块仅被 `detach_block` 移除规范链索引，块体仍留存于 RocksDB 并可通过 `get_fork_block` 读出。
5. **【快照隔离差异】`get_block_filter` 是 9 接口中唯一不走 `Snapshot` 而直读 `ChainDB` 的接口（`rpc/src/module/chain.rs:1734`）**：
   - 前 8 个接口均通过 `self.shared.snapshot()` 保证单次调用内部快照一致；唯有 `get_block_filter` 调用 `self.shared.store()`，并发 Reorg 窗口下 `is_main_chain`、`get_block_filter` 与 `get_block_filter_hash` 三次读库不共享同一 RocksDB Snapshot（且 `filter.rs:145` 读 `db.get_block_body` 而非 `get_block`，若某节点在冻结后才补建 Filter 会读到空交易体）。
6. **【Schema 差异】`BlockView.extension` 唯一带 `skip_serializing_if`，而 `BlockWithCyclesResponse.cycles` 始终输出**：
   - `BlockView.extension`（`blockchain.rs:1060`）标注 `#[serde(default, skip_serializing_if = "Option::is_none")]`，无扩展块（如创世块）顶层仅 4 键；而 `BlockWithCyclesResponse.cycles`（L1037-1038）无 `skip_serializing_if`，`process_block_without_verify` 块输出 `"cycles": null`，创世块与空块输出 `"cycles": []`。
7. **【宏与类型层固有行为】Path A 静默忽略多余尾参、`Uint32/64` 接受 `"0x+1"`、Axum 未绑定 `rpc.max_request_body_size`**：
   - `jsonrpc-utils-macros 0.3.0` 使 6 个可选参接口静默忽略多余位置参数，而 `get_block_hash`/`get_block_filter`/`get_tip_block_number` 严格拒绝 `-32602`；
   - `util/jsonrpc-types/src/uints.rs:76` 底层 `from_str_radix` 允许前导 `+`（如 `"0x+1"`）；
   - `rpc/src/server.rs:119-129` 未挂载 `rpc.max_request_body_size`，HTTP 请求体硬受 Axum 默认 2 MiB 限制返 `413`（但 HTTP 响应体可超过 2 MiB）。
8. **【存量框架 Bug 提醒】`framework/rpc.py:38-40` `get_header_by_number` 丢弃 `verbosity` 参数且缺少 `get_header` 封装**：
   - 后续 `[Impl]` 阶段须优先使用 `call_full` / `call_raw` 并在独立基础修复 PR 中修正 `framework/rpc.py` 的快捷方法，避免误用旧封装掩盖 `verbosity=0` 覆盖。
