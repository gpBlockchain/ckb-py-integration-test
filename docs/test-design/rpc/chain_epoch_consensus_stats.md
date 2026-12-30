# CKB RPC Epoch、共识、分叉部署与链统计六接口（`get_current_epoch` / `get_epoch_by_number` / `get_consensus` / `get_block_median_time` / `get_blockchain_info` / `get_deployments_info`）源码级黑盒测试分析文档

> **用例定位**：原子点末列列出实际 pytest 节点、参数及关键断言；同一行的各个分支共同验证该点。[读取与校验](../verify-ckb-py.md#case-links)。存量审计和 FG 规划不是当前用例清单。

> **文档性质**：域 1（规范链与区块域 `CHAIN`）Epoch、共识、软硬分叉部署与链统计接口簇源码级黑盒测试分析卡（`docs/test-design/rpc/chain_epoch_consensus_stats.md`），对应 Issue `#48`（`[1.A.3][Analysis]`）。  
> **分析日期**：2026-12-23  
> **覆盖接口**：`get_current_epoch()`、`get_epoch_by_number(epoch_number)`、`get_consensus()`、`get_block_median_time(block_hash)`、`get_blockchain_info()`、`get_deployments_info()`  
> **所属状态域**：**域 1（规范链与区块域 `CHAIN`）**（跨 `Chain` 与 `Stats` 两个 RPC 模块）  
> **挂钩跨接口不变量**：`INV-CHAIN-01`、`INV-CHAIN-04`、`INV-CHAIN-05`、`INV-CHAIN-06`、`INV-CHAIN-07`  
> **挂钩黄金闭环**：`E2E-03`、`E2E-04`、`E2E-05`  
> **严格溯源**：本文全部字段名、枚举值、错误码、默认配置、序列化规则、位打包格式、难度与中位时间公式、IBD 锁存机制、软硬分叉状态机及 Reorg/Truncate 行为均直接核验自冻结源码基线与目标测试仓文件。

---

## 1. 接口契约与源码基线

### 1.1 源码与测试仓库基线

| 仓库 / 来源 | 分支 / 标签 | Commit SHA | 用途与说明 |
| --- | --- | --- | --- |
| `nervosnetwork/ckb`（公开基线） | `develop`（`v0.211.0`） | `81a97850650efb68620ae9796b52d5b3c56fd60a` | 主源码核验基线（全部源码路径与行号均核验自该精确提交） |
| `nervosnetwork/ckb-py-integration-test`（目标落地仓基线） | `0.211.0`（`gpBlockchain/ckb-py-integration-test:rewrite/blackbox-v2` 起点） | `64c34a248d2e5559f2cd06260df44e1ee9725efb` | 存量测试覆盖审计（`test_cases/` 与 `framework/rpc.py`）与夹具设计基线 |
| 参数反序列化依赖 | `jsonrpc-utils-macros 0.3.0` / `jsonrpc-core 18.0.0` | `Cargo.lock` 锁定版本 | 核验 `#[rpc(openrpc)]` 对 4 个 0 参方法（`expect_no_params()`）与 2 个单必填参方法（`params.parse::<(T,)>()`）生成的精确校验路径 |
| HTTP Server 依赖 | `axum 0.8.9` | `Cargo.lock` 锁定版本 | 核验 HTTP 默认 `DefaultBodyLimit` 2 MiB 限制与 `rpc.max_request_body_size` 未挂载问题（`rpc/src/server.rs:119-129,165`） |

> **注**：下文未特别标注仓库的源码路径均指 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a`。核心核验文件包括：`rpc/src/module/chain.rs`、`rpc/src/module/stats.rs`、`rpc/src/service_builder.rs`、`rpc/src/error.rs`、`spec/src/consensus.rs`、`spec/src/lib.rs`、`spec/src/hardfork.rs`、`spec/src/versionbits/mod.rs`、`spec/src/versionbits/convert.rs`、`shared/src/shared.rs`、`traits/src/header_provider.rs`、`store/src/store.rs`、`store/src/transaction.rs`、`store/src/db.rs`、`chain/src/verify.rs`、`util/jsonrpc-types/src/blockchain.rs`、`util/jsonrpc-types/src/info.rs`、`util/jsonrpc-types/src/uints.rs`、`util/jsonrpc-types/src/primitive.rs`、`util/jsonrpc-types/src/alert.rs`、`util/types/src/core/extras.rs`、`util/types/src/core/hardfork/ckb2021.rs`、`util/types/src/core/hardfork/ckb2023.rs`、`util/types/src/utilities/difficulty.rs`、`util/constant/src/sync.rs`、`util/constant/src/consensus.rs`、`util/constant/src/hardfork/{mainnet,testnet}.rs`、`util/constant/src/softfork/{mainnet,testnet}.rs`、`util/app-config/src/configs/rpc.rs`、`resource/ckb.toml`、`resource/specs/dev.toml`。

---

### 1.2 RPC 模块归属、开关与传输层

- **方法名、模块归属与源码位置**：
  - **`Module::Chain`**（`rpc/src/service_builder.rs:56-59`，默认 `resource/ckb.toml:185-188` 启用 `"Chain"`）：
    - `get_current_epoch`：`rpc/src/module/chain.rs:909-910, 1808-1812`
    - `get_epoch_by_number`：`rpc/src/module/chain.rs:955-956, 1814-1823`
    - `get_consensus`：`rpc/src/module/chain.rs:1411-1412, 2148-2151`
    - `get_block_median_time`：`rpc/src/module/chain.rs:1451-1452, 2153-2165`
  - **`Module::Stats`**（`rpc/src/service_builder.rs:115-118`，默认 `resource/ckb.toml:185-188` 启用 `"Stats"`）：
    - `get_blockchain_info`：`rpc/src/module/stats.rs:44-45, 100-129`
    - `get_deployments_info`：`rpc/src/module/stats.rs:89-90, 131-163`
- **模块禁用短路行为（独立双模块隔离）**：
  - 当 `rpc.modules` 移除 `"Chain"` 时，`ServiceBuilder::update_disabled_methods("Chain", ...)`（`rpc/src/service_builder.rs:289-303`）注册恒返回错误的同步方法，**在任何入参反序列化之前**短路返回错误码 `-4`（`RPCError::RPCModuleIsDisabled`，`rpc/src/error.rs:51,249-263`），消息精确为：
    `"RPCModuleIsDisabled: This RPC method is in the module \`Chain\`. Please modify \`rpc.modules\` in ckb.toml and restart the ckb node to enable it."`（此时 2 个 `Stats` 接口仍正常工作）。
  - 当 `rpc.modules` 移除 `"Stats"` 时，对 `get_blockchain_info` / `get_deployments_info` 短路返回 `-4`，消息指明 ``module `Stats` ``（此时 4 个 `Chain` 接口仍正常工作）。
  - **兼容已移除模块**：`util/app-config/src/configs/rpc.rs:15-16` 保留 `Module::Alert` 枚举反序列化并忽略，不会阻断节点启动，也不注册任何 `send_alert` 方法。
- **废弃开关（`rpc.enable_deprecated_rpc`）**：全部 6 接口均不带 `"deprecated."` 前缀（`rpc/src/service_builder.rs:25,272-286`），**均非废弃接口**，不受 `-2` 影响。
- **支持传输与批量/体长限制**：
  - HTTP `POST /`（或任意路径 `/{*path}`，`GET` 返回 `405`）；HTTP 请求体受 `axum 0.8.9` 默认 `DefaultBodyLimit` **2 MiB** 限制（返 `413 Payload Too Large`），未绑定 `rpc.max_request_body_size`（`resource/ckb.toml:182` 默认 10 MiB）；
  - 可选 WebSocket（`rpc.ws_listen_address`）与行分隔 TCP（`rpc.tcp_listen_address`，`LinesCodec::new_with_max_length(2 * 1024 * 1024)` 硬编码 **2 MiB** 行长）；
  - Batch 请求受 `rpc.rpc_batch_limit` 限制，超限返 `-32602`（`"batch size is too large, expect it less than: <limit>"`）。

---

### 1.3 六接口底层完整调用链

```text
HTTP / WS / TCP 请求
  │
  ▼ (1) 传输与 JSON-RPC 帧解析: rpc/src/server.rs:119-129,165,218-298 (handle_jsonrpc)
  │     - HTTP body > Axum DefaultBodyLimit (2 MiB) -> 413 Payload Too Large
  │     - TCP 单行 > LinesCodec 2 MiB -> 行解码错误/断连
  │     - 非 UTF-8 / 非法 JSON / 非法 Request 对象 -> -32700 Parse error
  │     - Batch 长度 > rpc_batch_limit -> -32602 Invalid params
  │
  ▼ (2) 模块开关短路与 #[rpc(openrpc)] 参数反序列化 (service_builder.rs:56-59,115-118,289-303):
  │     - 若对应模块("Chain" 或 "Stats")未启用 -> 早于参数校验短路返 -4 RPCModuleIsDisabled
  │     ┌── [路径 A: 0 参] get_current_epoch / get_consensus / get_blockchain_info / get_deployments_info
  │     │     • params.expect_no_params()? (jsonrpc-core 18.0.0 params.rs:32-38)
  │     │     • 仅接受省略 params、params: null、params: []
  │     │     • 任何非空数组(含 [null]) 或 任何 Map(含 {}) -> -32602 ("Invalid parameters: No parameters were expected", 含 error.data)
  │     ├── [路径 B: 1 必填 Uint64] get_epoch_by_number(epoch_number: EpochNumber)
  │     │     • params.parse::<(EpochNumber,)>()? -> 严格长度 1 数组，拒绝缺参/null/[]/Map/多余第 2+ 参
  │     │     • JsonUintVisitor::<u64> (util/jsonrpc-types/src/uints.rs:56-79):
  │     │         - len < 3 || !starts_with("0x") -> "Invalid Uint64 ...: without `0x` prefix"
  │     │         - bytes[2] == '0' && len > 3    -> "Invalid Uint64 ...: with redundant leading zeros"
  │     │         - u64::from_str_radix(&v[2..], 16) (允许大写 A-F 与前导 '+' 陷阱! 溢出报 number too large to fit in target type)
  │     └── [路径 C: 1 必填 H256] get_block_median_time(block_hash: H256)
  │           • params.parse::<(H256,)>()? -> 严格长度 1 数组，拒绝缺参/null/[]/Map/多余第 2+ 参
  │           • H256 校验: 0x + 精确 64 hex (允许大小写 A-F, util/fixed-hash/core/src/serde.rs:37-59)
  │
  ▼ (3) 底层共享视图与 RocksDB 存储读取 (无锁 ArcSwap Snapshot + Consensus):
  │     ┌── [get_current_epoch] (chain.rs:1808-1812)
  │     │     • self.shared.snapshot().epoch_ext() -> EpochView::from_ext(ext.into())
  │     │     • 快照随每次新最佳块 / Reorg / truncate 原子切换 (chain/src/verify.rs:379-383, 897-904)
  │     │
  │     ├── [get_epoch_by_number] (chain.rs:1814-1823 -> store/src/store.rs:421-431)
  │     │     • snapshot.get_epoch_index(n) -> 读取 COLUMN_EPOCH[n.to_le_bytes()] 得 epoch_hash (Byte32)
  │     │     • snapshot.get_epoch_ext(&epoch_hash) -> 读取 COLUMN_EPOCH[epoch_hash] 得 EpochExt -> EpochView
  │     │     • 0.211.0：insert_epoch_ext 只写 epoch 数据，规范链的 epoch 编号索引在该分叉成为主链后才更新；
  │     │       detach_block 在卸下某个 epoch 的起始块时删除 COLUMN_EPOCH[n]。truncate 调用 rollback，因此跨 epoch truncate 后，已卸下的 epoch 同样查不到。
  │     │
  │     ├── [get_consensus] (chain.rs:2148-2151 -> spec/src/consensus.rs:1100-1168)
  │     │     • self.shared.consensus().clone().into() (纯内存静态 Consensus 映射，零 DB IO)
  │     │     • 主网("ckb")/测试网("ckb_testnet") 强制覆写 softforks["light_client"] = Buried(active=true, epoch=8651/5711)
  │     │     • HardForks::new 将 9 个 RFC(0028..0049) 转为有序 Vec，EpochNumber::MAX -> null
  │     │
  │     ├── [get_block_median_time] (chain.rs:2153-2165 -> store.rs:279-281 -> traits/src/header_provider.rs:32-50)
  │     │     • if !snapshot.is_main_chain(&block_hash) (COLUMN_INDEX 查不到) -> return Ok(None) (null)
  │     │     • 从 block_hash 沿 parent_hash 最多回溯 median_time_block_count (默认 37) 块，遇 height==0 提前终止
  │     │     • timestamps.sort_unstable(); 返回 timestamps[timestamps.len() >> 1] (偶数取偏大值!)
  │     │
  │     ├── [get_blockchain_info] (stats.rs:100-129 -> shared.rs:382-394)
  │     │     • 同一次 snapshot 读取 tip_header + block_median_time(tip_hash, median_time_block_count)
  │     │     • epoch: 若 tip_header.is_genesis() -> consensus.genesis_epoch_ext().number_with_fraction(0) (含 length!)
  │     │              否则 -> tip_header.epoch()
  │     │     • difficulty: tip_header.difficulty() = compact_to_difficulty(tip_header.compact_target())
  │     │     • is_initial_block_download: 单向锁存 AtomicBool ibd_finished；
  │     │         未锁存时判断 unix_time_as_millis().saturating_sub(tip.timestamp()) > MAX_TIP_AGE (86_400_000 ms)
  │     │     • alerts: 硬编码 Vec::new() (永远为 [])
  │     │
  │     └── [get_deployments_info] (stats.rs:131-163 -> spec/src/versionbits/mod.rs:265-408)
  │           • 同一次 snapshot 遍历 consensus.deployments (BTreeMap 按 key 字典序输出):
  │               - ActiveMode::Always -> state=Active, since=0 (dev/custom 链 light_client 默认)
  │               - ActiveMode::Never  -> state=Failed, since=0
  │               - ActiveMode::Normal -> 经 VersionbitsCache (cacache 持久化于 data/softfork/<pos>) + RFC0043 周期状态机计算
  │                 (信号位取自 cellbase.witnesses[0] CellbaseWitness.message 前 4 字节小端 u32，非 header.version!)
  │           • hash = snapshot.tip_hash(); epoch = snapshot.tip_header().epoch().number() (纯 EpochNumber!)
  │
  ▼ (4) 响应序列化: util/jsonrpc-types/src/{blockchain.rs, info.rs}
        - 全部响应结构体无 #[serde(skip_serializing_if)]，可空字段恒显式输出 JSON null
```

---

### 1.4 六接口完整入参契约

```rust
// rpc/src/module/chain.rs:909-910, 955-956, 1411-1412, 1451-1452
fn get_current_epoch(&self) -> Result<EpochView>;
fn get_epoch_by_number(&self, epoch_number: EpochNumber) -> Result<Option<EpochView>>;
fn get_consensus(&self) -> Result<Consensus>;
fn get_block_median_time(&self, block_hash: H256) -> Result<Option<Timestamp>>;

// rpc/src/module/stats.rs:44-45, 89-90
fn get_blockchain_info(&self) -> Result<ChainInfo>;
fn get_deployments_info(&self) -> Result<DeploymentsInfo>;
```

| 接口 | 模块 | 位置 | 参数名 | Rust / JSON 类型 | 是否必填 | 序列化与宏层校验规则（源码依据） |
| --- | --- | :---: | --- | --- | :---: | --- |
| `get_current_epoch` | `Chain` | — | 无参数 | 无 | — | 走 `params.expect_no_params()`：仅接受省略、`null`、`[]`；拒绝任何非空数组（含 `[null]`）及任何 `Params::Map`（含 `{}`） |
| `get_epoch_by_number` | `Chain` | 0 | `epoch_number` | `EpochNumber` (`Uint64` JSON string) | **必填** | 走 `params.parse::<(EpochNumber,)>()`：严格 1 元组数组；拒绝缺参/`null`/`[]`/`Map`/多余第 2+ 参；`0x` 前缀、无冗余前导零、允许大写 `A-F` 与前导 `+` 陷阱、`<= u64::MAX`（`uints.rs:56-79`） |
| `get_consensus` | `Chain` | — | 无参数 | 无 | — | 同 `get_current_epoch`（`expect_no_params()`） |
| `get_block_median_time` | `Chain` | 0 | `block_hash` | `H256`（JSON string） | **必填** | 走 `params.parse::<(H256,)>()`：严格 1 元组数组；拒绝缺参/`null`/`[]`/`Map`/多余第 2+ 参；`0x`（小写）+ 精确 64 位 hex（允许大小写，`util/fixed-hash/core/src/serde.rs:37-59`） |
| `get_blockchain_info` | `Stats` | — | 无参数 | 无 | — | 同 `get_current_epoch`（`expect_no_params()`） |
| `get_deployments_info` | `Stats` | — | 无参数 | 无 | — | 同 `get_current_epoch`（`expect_no_params()`） |

---

### 1.5 六接口完整出参 Schema

#### 1.5.1 `get_current_epoch` & `get_epoch_by_number` 出参：`EpochView` / `Option<EpochView>`（`util/jsonrpc-types/src/blockchain.rs:1224-1248`，精确 4 键，全非空）

| 序号 | 字段名 | Rust 类型 | JSON 类型 | 精确语义与计算公式（源码依据） |
| :-: | --- | --- | --- | --- |
| 1 | `number` | `EpochNumber` (`Uint64`) | `string` | 连续 epoch 编号，创世 epoch 从 `"0x0"` 起步 |
| 2 | `start_number` | `BlockNumber` (`Uint64`) | `string` | 该 epoch 第一个区块的高度（`epoch 0` 为 `"0x0"`；`epoch k+1` 为 `epoch[k].start_number + epoch[k].length`） |
| 3 | `length` | `BlockNumber` (`Uint64`) | `string` | 该 epoch 包含的区块数：`epoch 0` 取 `genesis_epoch_length`（dev 默认 `10` = `"0xa"`，mainnet/默认 `1_000` = `"0x3e8"`）；后续 epoch 在 `permanent_difficulty()` 时恒为 `epoch_duration_target.div_ceil(8)`（`spec/src/consensus.rs:834-835`），否则走 NC-Max DAA 钳制在 `[max(300, last/2), min(1800, last*2)]`（`consensus.rs:77-78,801-815,884-903`） |
| 4 | `compact_target` | `Uint32` | `string` | 本 epoch 所有区块的紧凑难度目标（`epoch 0` 取 `genesis.compact_target`，dev 为 `"0x20010000"`）；`permanent_difficulty()` 时不变，否则由 `difficulty_to_compact(next_epoch_diff)` 计算（`consensus.rs:959`） |

> **可空性**：`get_current_epoch()` 永不返回 `null`；`get_epoch_by_number(n)` 在 `COLUMN_EPOCH[n]` 缺失时返回 JSON `null`（正常线性链下等价于 `n > current_epoch.number`；Reorg/Truncate/侧链特殊边界见 4.2 节与第 7 节）。

#### 1.5.2 `get_consensus` 出参：`Consensus`（`util/jsonrpc-types/src/blockchain.rs:1440-1647`、`spec/src/consensus.rs:1100-1168`，精确 24 顶层键）

| 序号 | 字段名 | Rust 类型 | JSON 类型 | 是否可空 | 默认值（代码默认 / `dev.toml`） | 源码来源与说明 |
| :-: | --- | --- | --- | :---: | --- | --- |
| 1 | `id` | `String` | `string` | 否 | `"main"` / `"ckb_dev"` | `spec.name`（主网 `"ckb"`、测试网 `"ckb_testnet"`） |
| 2 | `genesis_hash` | `H256` | `string` | 否 | 动态计算 | 创世块哈希，恒等于 `get_block_hash("0x0")` |
| 3 | `dao_type_hash` | `H256` | `string` | 否 | 动态计算 | 创世 cellbase `outputs[2]`（`OUTPUT_INDEX_DAO`）的 type script 哈希，无则为全零 `0x00..00`（`consensus.rs:355`） |
| 4 | `secp256k1_blake160_sighash_all_type_hash` | `Option<H256>` | `string \| null` | **是** | 动态 / `null` | 创世 cellbase `outputs[1]` type script 哈希；`create_type_id=false` 时显式输出 `null`（`consensus.rs:356-357`） |
| 5 | `secp256k1_blake160_multisig_all_type_hash` | `Option<H256>` | `string \| null` | **是** | 动态 / `null` | 创世 cellbase `outputs[4]` type script 哈希；`create_type_id=false` 时显式输出 `null`（`consensus.rs:358-359`） |
| 6 | `initial_primary_epoch_reward` | `Capacity` (`Uint64`) | `string` | 否 | `191_780_821_917_808` (`"0xae6c51b23800"`) | 初始基础 epoch 发行量（42 亿 CKB/年，单位 Shannon，`consensus.rs:45`） |
| 7 | `secondary_epoch_reward` | `Capacity` (`Uint64`) | `string` | 否 | `61_369_863_013_698` (`"0x37d0c8e28542"`) | 二级 epoch 发行量（13.44 亿 CKB/年，单位 Shannon，`consensus.rs:43`） |
| 8 | `max_uncles_num` | `Uint64` | `string` | 否 | `"0x2"` (`2`) | 单块最大叔块数（`consensus.rs:46`，不可在 `spec.toml` 配置） |
| 9 | `orphan_rate_target` | `RationalU256` | `object` | 否 | `{"numer":"0x1","denom":"0x28"}` | 目标孤块率 `1/40 = 2.5%`（`consensus.rs:62`，`util/rational/src/lib.rs:14-19`） |
| 10 | `epoch_duration_target` | `Uint64` | `string` | 否 | `14_400` (`"0x3840"`) / dev `80` (`"0x50"`) | 目标 epoch 时长（单位秒，`consensus.rs:75`、`dev.toml:92`） |
| 11 | `tx_proposal_window` | `ProposalWindow` | `object` | 否 | `{"closest":"0x2","farthest":"0xa"}` | 两阶段确认提案窗口 `[2, 10]`（`consensus.rs:48`，不可在 `spec.toml` 配置） |
| 12 | `proposer_reward_ratio` | `RationalU256` | `object` | 否 | `{"numer":"0x4","denom":"0xa"}` | 提案者手续费分成比例 `4/10`（`consensus.rs:90`） |
| 13 | `cellbase_maturity` | `EpochNumberWithFraction` (`Uint64`) | `string` | 否 | `"0x10000000004"` / dev `"0x0"` | 打包位编码成熟度：代码默认 `new_unchecked(4, 0, 1) = (1<<40)|4`（`consensus.rs:52-53`），`dev.toml:90` 为 `0` |
| 14 | `median_time_block_count` | `Uint64` | `string` | 否 | `"0x25"` (`37`) | 过去中位时间窗口块数（`consensus.rs:55`，不可在 `spec.toml` 配置） |
| 15 | `max_block_cycles` | `Cycle` (`Uint64`) | `string` | 否 | `3_500_000_000` (`"0xd09dc300"`) / dev `10_000_000_000` (`"0x2540be400"`) | 单块最大 VM cycles（`consensus.rs:84`、`dev.toml:89`） |
| 16 | `max_block_bytes` | `Uint64` | `string` | 否 | `597_000` (`"0x91c08"`) | 单块最大字节数（不含叔块提案，`consensus.rs:83`） |
| 17 | `block_version` | `Version` (`Uint32`) | `string` | 否 | `"0x0"` | 共识支持块版本号（`consensus.rs:288`） |
| 18 | `tx_version` | `Version` (`Uint32`) | `string` | 否 | `"0x0"` | 共识支持交易版本号（`consensus.rs:289`） |
| 19 | `type_id_code_hash` | `H256` | `string` | 否 | `"0x00000000000000000000000000000000000000000000000000545950455f4944"` | 常量 `"TYPE_ID"` ASCII hex（`consensus.rs:118`） |
| 20 | `max_block_proposals_limit` | `Uint64` | `string` | 否 | `1_500` (`"0x5dc"`) | 单块最大提案数（`consensus.rs:89`） |
| 21 | `primary_epoch_reward_halving_interval` | `Uint64` | `string` | 否 | `8_760` (`"0x2238"`) | 基础奖励减半周期（约 4 年，`consensus.rs:79-80`） |
| 22 | `permanent_difficulty_in_dummy` | `bool` | `boolean` | 否 | `false` / dev `true` | Dummy PoW 下是否冻结难度调整（`consensus.rs:297,723-725`、`dev.toml:96`） |
| 23 | `hardfork_features` | `Vec<HardForkFeature>` | `array<object>` | 否 | 固定 9 项有序数组 | `{"rfc": "0028".."0049", "epoch_number": "0x..." \| null}`（`blockchain.rs:1502-1526,1631-1637`；内部 `EpochNumber::MAX` 序列化为 `null`） |
| 24 | `softforks` | `HashMap<DeploymentPos, SoftFork>` | `object` | 否 | dev: `light_client(rfc0043)`；主/测: `light_client(buried)` | `SoftFork` 为 `#[serde(untagged)]` 双变体：<br>• `Buried`: `{"status":"buried","active":bool,"epoch":"0x..."}`；<br>• `Rfc0043`: `{"status":"rfc0043","rfc0043":{"bit":u8,"start":"0x...","timeout":"0x...","min_activation_epoch":"0x...","period":"0x...","threshold":{"numer":"0x...","denom":"0x..."}}}`（**注意 `bit` 为裸 JSON 整数，非 hex 字符串！**） |

> **注**：`Consensus` 内部字段 `satoshi_pubkey_hash`、`satoshi_cell_occupied_ratio`、`pow`、`genesis_epoch_ext`、`starting_block_limiting_dao_withdrawing_lock` 在 `From<Consensus>`（`spec/src/consensus.rs:1100-1168`）中**不暴露**到 `get_consensus` JSON 响应中。

#### 1.5.3 `get_block_median_time` 出参：`Option<Timestamp>`（`rpc/src/module/chain.rs:1452,2153-2165`）

| 场景 | 返回类型 | 精确语义与计算公式（源码依据） |
| --- | --- | --- |
| `block_hash` 在当前规范主链（`is_main_chain == true`） | `Timestamp` (`Uint64` hex string) | 从 `block_hash` 起含自身沿 `parent_hash` 回溯最多 `W = consensus.median_time_block_count()`（默认 `37`）个块，遇创世块（`number == 0`）停止，得 `k = min(number + 1, W)` 个时间戳 `timestamps`；经 `timestamps.sort_unstable()` 升序排序后返回 **`timestamps[k >> 1]`**（`traits/src/header_provider.rs:32-50`）：<br>• 奇数 `k`（如 `1, 3, ..., 37`）：严格正中值；<br>• **偶数 `k`（如 `2, 4, ..., 36`）：返回偏大的中间值（upper-middle，非均值、非偏小值！）** |
| `block_hash` 不在规范主链（不存在、侧链块、叔块、已截断块） | `null` | `snapshot.is_main_chain(&block_hash)` 查 `COLUMN_INDEX` 为 `false` -> `Ok(None)`（`chain.rs:2156-2158`、`store/src/store.rs:279-281`） |

#### 1.5.4 `get_blockchain_info` 出参：`ChainInfo`（`util/jsonrpc-types/src/info.rs:82-109`、`rpc/src/module/stats.rs:100-129`，精确 6 键，全非空）

| 序号 | 字段名 | Rust 类型 | JSON 类型 | 精确语义与源码依据 |
| :-: | --- | --- | --- | --- |
| 1 | `chain` | `String` | `string` | `self.shared.consensus().id.clone()`（如 `"ckb"` / `"ckb_testnet"` / `"ckb_dev"`） |
| 2 | `median_time` | `Timestamp` (`Uint64`) | `string` | 同一次 `snapshot` 下 `snapshot.block_median_time(&tip_header.hash(), consensus.median_time_block_count())`（`stats.rs:105-108`） |
| 3 | `epoch` | `EpochNumberWithFraction` (`Uint64`) | `string` | 56 位打包编码：`number \| (index << 24) \| (length << 40)`（`util/types/src/core/extras.rs:414-450`）；<br>**【创世特例】**：`tip_header.is_genesis()` 时取 `consensus.genesis_epoch_ext().number_with_fraction(0) = genesis_epoch_length << 40`（`stats.rs:111-115`，与 `get_tip_header().epoch == "0x0"` 不同！）；非创世时直接取 `tip_header.epoch()`（`stats.rs:116-118`） |
| 4 | `difficulty` | `U256` | `string` | `tip_header.difficulty() = compact_to_difficulty(tip_header.compact_target())`（`util/types/src/utilities/difficulty.rs:11-18,62-86`：`target = mantissa * 256^(exp-3)`；`target==1 => U256::MAX`，否则 `(1<<256) / target`，规范 `0x` 全小写无冗余前导零 hex） |
| 5 | `is_initial_block_download` | `bool` | `boolean` | `self.shared.is_initial_block_download()`（`shared/src/shared.rs:382-394`）：带进程级 `AtomicBool`（`ibd_finished`）**单向锁存**；未锁存时若 `unix_time_as_millis().saturating_sub(tip.timestamp()) > MAX_TIP_AGE`（`86_400_000 ms` = 24h，`util/constant/src/sync.rs:5`）返回 `true`，否则将 `ibd_finished` 置 `true` 并从此在本进程生命周期内永返 `false` |
| 6 | `alerts` | `Vec<AlertMessage>` | `array` | 硬编码 `Vec::new()`（`stats.rs:127`），因 Alert 协议已彻底移除，**永远返回空数组 `[]`** |

#### 1.5.5 `get_deployments_info` 出参：`DeploymentsInfo` & `DeploymentInfo`（`util/jsonrpc-types/src/info.rs:12-78`、`rpc/src/module/stats.rs:131-163`，顶层 3 键 + 每项 8 键，全非空）

| 字段路径 | Rust 类型 | JSON 类型 | 精确语义与源码依据 |
| --- | --- | --- | --- |
| `hash` | `H256` | `string` | 当前规范链 tip 块哈希 `snapshot.tip_hash()`（`stats.rs:159`） |
| `epoch` | `EpochNumber` (`Uint64`) | `string` | 当前 tip 所在纯 epoch 编号 `snapshot.tip_header().epoch().number()`（`stats.rs:160`；**注意非打包位编码，创世块为 `"0x0"`**） |
| `deployments` | `BTreeMap<DeploymentPos, DeploymentInfo>` | `object` | 仅包含 `consensus.deployments` 中且 `versionbits_state` 返回 `Some` 的部署（按 key 排序）；**在 `v0.211.0` 上：mainnet/testnet 恒为 `{}`，dev/自定义链恒仅含 `"light_client"`**（`spec/src/lib.rs:530-555`） |
| `deployments.<pos>.bit` | `u8` | **`number`（裸整数）** | 信号位编号 `0..=28`（**注意非 hex 字符串！** `info.rs:54`） |
| `deployments.<pos>.start` | `EpochNumber` (`Uint64`) | `string` | 信号生效起始 epoch |
| `deployments.<pos>.timeout` | `EpochNumber` (`Uint64`) | `string` | 信号截止超时 epoch |
| `deployments.<pos>.min_activation_epoch` | `EpochNumber` (`Uint64`) | `string` | 允许激活的最早 epoch |
| `deployments.<pos>.period` | `EpochNumber` (`Uint64`) | `string` | 统计周期长度（单位 epoch，必须 `> 0`） |
| `deployments.<pos>.threshold` | `Ratio` | `object` | `{"numer": Uint64, "denom": Uint64}`（如 dev `{"numer":"0x3","denom":"0x4"}`） |
| `deployments.<pos>.since` | `EpochNumber` (`Uint64`) | `string` | 当前 `state` 生效的首个 epoch（`ActiveMode::Always/Never` 或 `Defined` 为 `"0x0"`；`Started` 为 `start`；其余经周期回溯得 `prev_epoch.number + period`，`versionbits/mod.rs:366-408`） |
| `deployments.<pos>.state` | `DeploymentState` | `string` | 精确 5 枚举（`#[serde(rename_all = "snake_case")]`）：`"defined"` \| `"started"` \| `"locked_in"` \| `"active"` \| `"failed"` |

---

## 2. 入参逐字段边界分析表

> 共 **23 个** 原子测试点（`CES-IN-01` ~ `CES-IN-23`）：协议层共用 2 点、4 个 0 参接口共用 3 点、`get_epoch_by_number` (`Uint64`) 9 点、`get_block_median_time` (`H256`) 9 点。严格套用 CKB 7 类通用类型边界字典与单错隔离原则。

### 2.1 JSON-RPC 协议层共用边界（2 点）

| 测试点 ID | 目标层级 / 接口 | 输入构造（HTTP body / JSON-RPC 帧） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CES-IN-01` | JSON-RPC 协议层（6 接口共用） | 畸形 JSON body（如 `{"jsonrpc":"2.0","method":"get_current_epoch",`）及非 UTF-8 原始字节流 `b"\xff\xfe"` | 帧解析异常 | HTTP 200 JSON-RPC 错误，code `-32700`（`Parse error`，`rpc/src/server.rs:231-255`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_01_malformed_json_and_utf8` → `assert_jsonrpc_error(-32700)` |
| `CES-IN-02` | JSON-RPC / HTTP 协议层（6 接口共用） | (a) `"params"` 为非法标量（`123`、`"0x0"`、`true`）；<br>(b) 发送 HTTP `GET /` 请求 | 请求对象无效 / 非法 HTTP 方法 | (a) JSON 合法但请求无效，返回 `-32600`（`Invalid request`），区别于畸形 JSON 的 `-32700`；<br>(b) Axum 路由仅挂 `post` -> HTTP `405 Method Not Allowed`（`server.rs:119-121`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_02_scalar_params_and_http_get_405` → `assert_jsonrpc_error(-32600)` |

### 2.2 四个 0 参接口共用入参边界（3 点：`get_current_epoch` / `get_consensus` / `get_blockchain_info` / `get_deployments_info`）

| 测试点 ID | 目标层级 | 输入构造（JSON-RPC `params`） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CES-IN-03` | 0 参等价类（4 接口逐一验证） | (a) 完全省略 `params` 字段；<br>(b) `params: null`；<br>(c) `params: []` | 合法 0 参全集 | 均命中 `Params::None` 或空 `Params::Array([])`（`jsonrpc-core 18.0.0 src/types/params.rs:32-35`），4 接口各自成功返回规范对象且 3 种形态响应逐字段一致 | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_03_zero_param_methods_valid_equivalences` → `r_unset == r_null == r_empty` |
| `CES-IN-04` | 多余位置参数（4 接口逐一验证） | `params: [null]`、`[0]`、`["0x0"]`、`[false]`、`[1, 2]` | 0 参严格拒绝多余数组项 | 命中 `params.expect_no_params()` 分支（`params.rs:36`）-> code `-32602`，message 精确为 `"Invalid parameters: No parameters were expected"`，且 `error.data` 非空（**`[null]` 亦严格拒收！**） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_04_zero_param_methods_reject_extra_array_items` → `assert_jsonrpc_error(-32602)` |
| `CES-IN-05` | JSON-RPC `Params::Map`（4 接口逐一验证） | `params: {}`（空对象）与 `params: {"epoch": "0x0"}`（非空对象） | `Params::Map` 严格拒绝 | 命中 `expect_no_params()` 的 `_` 分支 -> code `-32602`，message 为 `"Invalid parameters: No parameters were expected"`（**空对象 `{}` 亦被拒收**） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_05_zero_param_methods_reject_params_map` → `assert_jsonrpc_error(-32602)` |

### 2.3 `get_epoch_by_number(epoch_number: EpochNumber)` 入参边界（9 点）

| 测试点 ID | 目标字段 / 层级 | 输入构造（JSON-RPC `params`） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CES-IN-06` | 参数帧结构（缺参 / `Map` / 多余参） | (a) 省略 `params` 与 `params: null`；<br>(b) `params: []`；<br>(c) `params: {"epoch_number": "0x0"}` 与 `params: {}`；<br>(d) `params: ["0x0", null]` 与 `params: ["0x0", "extra"]` | 1 元组严格校验 | 走 `params.parse::<(EpochNumber,)>()`（`jsonrpc-core 18.0.0 params.rs:23-29`）-> code `-32602`：<br>(a) `"Invalid params: invalid type: null, expected a tuple of size 1."`；<br>(b) `"Invalid params: invalid length 0, expected a tuple of size 1."`；<br>(c) `"Invalid params: invalid type: map, expected a tuple of size 1."`；<br>(d) `"Invalid params: invalid length 2, expected a tuple of size 1."` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_06_get_epoch_by_number_strict_one_tuple` → `_assert_strict_one_tuple` |
| `CES-IN-07` | `epoch_number` (`Uint64`) | `params: ["0x0"]`、`["0x1"]`、`["0x2"]`（已存在 epoch） | 合法下边界与常规等价类 | 反序列化成功，返回对应 epoch 的 4 键 `EpochView` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_07_get_epoch_by_number_valid_lower_and_regular` → `epoch_zero['number'] == '0x0' and epoch_zero['start_number'] == '0x0'` |
| `CES-IN-08` | `epoch_number` (`Uint64`) | `params: ["0xA"]`、`["0xFF"]`、`["0xfF"]`（全大写与大小写混合） | 合法大小写等价类 | `u64::from_str_radix(&value[2..], 16)` 接受 `A-F`（`util/jsonrpc-types/src/uints.rs:76,258-264`）：若对应 epoch 存在则返回与小写一致的 `EpochView`（响应规范小写），否则返回 `null` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_08_get_epoch_by_number_case_insensitivity` → `assert_jsonrpc_result(client.call_full('get_epoch_by_number', [upper_val])) == assert_jsonrpc_result(client.call_full('get_epoch_by_number', [lower_val]))` |
| `CES-IN-09` | `epoch_number` (`Uint64`) | `params: ["0xffffffffffffffff"]` 与 `["0xFFFFFFFFFFFFFFFF"]`（`u64::MAX`） | 合法上边界 | 通过反序列化，因不存在该 epoch 正常返回 JSON `null`（不报错） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_09_get_epoch_by_number_u64_max` → `assert_jsonrpc_result(params_env.client.call_full('get_epoch_by_number', [max_hex])) is None` |
| `CES-IN-10` | `epoch_number` (`Uint64`) | `params: ["0x10000000000000000"]`（`u64::MAX + 1`）及超长 hex `["0x" + "f"*64]` | 整数溢出边界 | code `-32602`，message 含 `"Invalid Uint64"` 与 `"number too large to fit in target type"`（`uints.rs:76-78,267-279`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_10_get_epoch_by_number_u64_overflow` `[0x10000000000000000]` `[0xffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff]` → `assert_jsonrpc_error(-32602)` |
| `CES-IN-11` | `epoch_number` (`Uint64`) | `params: ["0x00"]`、`["0x01"]`、`["0x0000"]`、`["0x0a"]` | 冗余前导零 | code `-32602`，message 含 `"with redundant leading zeros"`（`uints.rs:68-74`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_11_get_epoch_by_number_leading_zeros` `[0x00]` `[0x01]` `[0x0000]` `[0x0a]` → `assert_jsonrpc_error(-32602)` |
| `CES-IN-12` | `epoch_number` (`Uint64`) | (a) 缺 `0x`（`"0"`, `"1"`, `"10"`）、大写 `"0X0"`/`"0X1"`、仅 `"0x"`、空串 `""`、前导空白 `" 0x0"`；<br>(b) 尾随空白 `"0x0 "`、`"0x1\n"` | 前缀 / 空串 / 空白边界 | code `-32602`：<br>(a) `len < 3 \|\| &bytes[..2] != b"0x"` -> 含 `"without \`0x\` prefix"`（`uints.rs:61-67`）；<br>(b) `from_str_radix` 拒绝尾随空白 -> 含 `"invalid digit found in string"`（`uints.rs:76-78`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_12_get_epoch_by_number_prefix_and_whitespace` → `assert_jsonrpc_error(-32602)` |
| `CES-IN-13` | `epoch_number` (`Uint64`) | (a) 负号 `"-0x1"`、`"0x-1"`；<br>(b) 非 hex 字符 `"0xg"`、`"0x 1"`、`"0x1_0"`；<br>(c) 非 string 类型 `[0]`、`[1]`、`[-1]`、`[null]`、`[true]`、`[{}]`、`[[]]` | 负号 / 非法字符 / 类型错误 | code `-32602`：<br>(a) `"-0x1"` 报 `without \`0x\` prefix`，`"0x-1"` 报 `invalid digit found in string`；<br>(b) 报 `invalid digit found in string`；<br>(c) 报 `"invalid type: ..., expected a hex-encoded, 0x-prefixed Uint64"`（`uints.rs:52`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_13_get_epoch_by_number_negative_non_hex_and_types` → `assert_jsonrpc_error(-32602)` |
| `CES-IN-14` | `epoch_number` (`Uint64`) | `params: ["0x+0"]`、`["0x+1"]`、`["0x+00"]` | **正号陷阱边界（源码实证锁定）** | **【灰盒源码陷阱】**`uints.rs:68-78` 中 `bytes[2] == b'+' != b'0'` 绕过冗余前导零检查，且 Rust `u64::from_str_radix` 允许前导 `'+'` -> **`["0x+0"]` 与 `["0x+00"]` 均成功解析为 `0` 返回 Epoch 0，`["0x+1"]` 等价于 `["0x1"]`！**（锁定当前真实黑盒行为并作为未来加固监控哨兵） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_14_get_epoch_by_number_plus_sign_trap` → `assert_jsonrpc_result(client.call_full('get_epoch_by_number', ['0x+0'])) == epoch_zero` |

### 2.4 `get_block_median_time(block_hash: H256)` 入参边界（9 点）

| 测试点 ID | 目标字段 / 层级 | 输入构造（JSON-RPC `params`） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CES-IN-15` | 参数帧结构（缺参 / `Map` / 多余参） | (a) 省略 `params` / `params: null` / `params: []`；<br>(b) `params: {"block_hash": "<VALID>"}` / `params: {}`；<br>(c) `params: ["<VALID>", null]` / `params: ["<VALID>", "extra"]` | 1 元组严格校验 | 走 `params.parse::<(H256,)>()` -> code `-32602`（分别报 `invalid type: null/map` 或 `invalid length 0/2, expected a tuple of size 1.`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_15_get_block_median_time_strict_one_tuple` → `_assert_strict_one_tuple` |
| `CES-IN-16` | `block_hash` (`H256`) | `params: ["<CANONICAL_BLOCK_HASH_LOWER>"]`（标准 `0x` + 64 位小写 hex） | 合法基线 | 成功返回该规范链区块的 `Timestamp`（规范 `0x` hex） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_16_get_block_median_time_canonical_lowercase` → `assert_wire_hex_uint` |
| `CES-IN-17` | `block_hash` (`H256`) | `params: ["0x" + HASH[2:].upper()]` 及大小写混合 hex | 合法大小写等价类 | `faster_hex::hex_decode_array` 接受 `A-F`（`util/fixed-hash/core/src/std_str.rs:33`），返回与小写完全一致的 `Timestamp` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_17_get_block_median_time_case_insensitivity` → `assert_jsonrpc_result(params_env.client.call_full('get_block_median_time', ['0x' + h_main[2:].upper()])) == base` |
| `CES-IN-18` | `block_hash` (`H256`) | `params: ["0x" + "0"*64]`（全零）与 `["0x" + "f"*64]` / `["0x" + "F"*64]`（全 F） | 合法上下边界 | 通过 `H256` 校验，因不在规范主链返回 JSON `null` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_18_get_block_median_time_zero_and_all_ff` → `assert_jsonrpc_result(params_env.client.call_full('get_block_median_time', [edge_h])) is None` |
| `CES-IN-19` | `block_hash` (`H256`) | 缺 `0x`（64 位纯 hex）、大写 `"0X" + 64 hex`、仅 `"0x"`、空串 `""` | 格式异常（前缀 / 短串） | code `-32602`，message 含 `"Invalid params: invalid format, expected a 0x-prefixed hex string with 64 digits."`（`util/fixed-hash/core/src/serde.rs:42-47`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_19_get_block_median_time_invalid_format` `[aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa]` `[0Xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa]` `[0x]` `[]` → `assert_jsonrpc_error(-32602)` |
| `CES-IN-20` | `block_hash` (`H256`) | `0x` + 63 / 65 位 hex（`64±1`）、`0x` + 62 / 66 位 hex（`64±2`） | 长度边界 | code `-32602`，message 含 `"Invalid params: invalid length "` 与 `"expected a 0x-prefixed hex string with 64 digits."`（`serde.rs:49-51`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_20_get_block_median_time_invalid_length` `[62]` `[63]` `[65]` `[66]` → `assert_jsonrpc_error(-32602)` |
| `CES-IN-21` | `block_hash` (`H256`) | `0x` + 64 字符含非法字符（`'g'`、中间空格 `' '`、负号 `'-'`、非 ASCII 字符） | 非法字符 | code `-32602`，message 含 `"Invalid params: invalid hex bytes: InvalidCharacter."`（`serde.rs:53-58`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_21_get_block_median_time_invalid_chars` `[non_hex_g-val-InvalidCharacter]` `[mid_space-val-InvalidCharacter]` `[mid_dash-val-InvalidCharacter]` `[non_ascii-val-invalid length]` → `assert_jsonrpc_error(-32602)` |
| `CES-IN-22` | `block_hash` (`H256`) | `params: [null]`、`[0]`、`[true]`、`[{}]`、`[[]]` | 错误 JSON 类型 | code `-32602`，message 含 `"Invalid params: invalid type:"` 与 `"expected a 0x-prefixed hex string with 64 digits."` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_22_get_block_median_time_wrong_json_types` `[None]` `[0]` `[True]` `[bad_val3]` `[bad_val4]` → `assert_jsonrpc_error(-32602)` |
| `CES-IN-23` | `block_hash` (`H256`) | (a) 前导空白 `" 0x" + "a"*64`；<br>(b) 尾随空白 `"0x" + "a"*64 + " "` / `"\n"`；<br>(c) 10KB 超长串 `"0x" + "a"*10240` | 空白字符与超长串抗 DoS | (a) 命中 `invalid format` -> `-32602`；<br>(b) 命中 `invalid length 65` -> `-32602`；<br>(c) O(1) 长度检查命中 `invalid length 10240` -> `-32602`，无内存/CPU 异常放大 | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_in_23_get_block_median_time_whitespace_and_oversized` `[leading_space-val-invalid format]` `[trailing_space-val-invalid length 65]` `[trailing_newline-val-invalid length 65]` `[oversized_10kb-val-invalid length 10240]` → `assert_jsonrpc_error(-32602)` |

---

## 3. 出参逐字段状态分析表与三维真值矩阵

### 3.1 跨六接口联合状态真值矩阵（联动 `get_tip_header` / `get_block_hash` 对照）

> **阅读约定**：
> - `L0 = genesis_epoch_length`（dev 默认 `10`），`L1` 为 Epoch 1 长度（dev `permanent_difficulty_in_dummy=true` 下 `ceil(80 / 8) = 10`；默认 `14400 / 8 = 1800`）。
> - `pack(n, i, l) = n | (i << 24) | (l << 40)`（`EpochNumberWithFraction` 56 位打包格式）。
> - `med(H)` = 将 `[max(0, H.number - (W - 1)), H.number]` 块时间戳升序排列后取 `T[k >> 1]`（`W = median_time_block_count = 37`）。

| 序号 | 链与节点真实状态 | `get_current_epoch()` | `get_epoch_by_number(e)` | `get_consensus()` | `get_block_median_time(h)` | `get_blockchain_info()` | `get_deployments_info()` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **S1** | **创世冷启（Height `0`，`genesis.timestamp = 0`）** | `number=0, start=0, length=L0, compact_target=T0` | `e=0`: 同左；`e>=1`: `null` | 静态 24 键；dev 含 `light_client(rfc0043)` | `h=genesis`: `genesis.timestamp`（`"0x0"`）；其他: `null` | `epoch = pack(0, 0, L0)`（**≠ `tip.epoch "0x0"`!**），`median_time=T(0)`，`difficulty=diff(T0)`，**`is_initial_block_download=true`**，`alerts=[]` | `hash=genesis_hash`, `epoch="0x0"`, dev 含 `light_client(state="active", since="0x0")` |
| **S2** | **Height `1`（当前墙钟出块，`k = 2` 偶数窗口）** | 仍为 Epoch 0（若 `L0 > 1`） | `e=0`: Epoch 0；`e>=1`: `null` | 恒定不变 | `h=B1`: **`max(T(0), T(1))`（`T[2>>1]=T[1]` 偏大值！）** | `epoch = pack(0, 1, L0) == tip.epoch`，`median_time=med(B1)`，**`is_initial_block_download` 翻转并锁存为 `false`**，`alerts=[]` | `hash=B1`, `epoch="0x0"`, `deployments` 不变 |
| **S3** | **Epoch 0 尾块（Height `L0 - 1`）** | 仍为 Epoch 0（`number=0, start=0, length=L0`） | `e=0`: Epoch 0；`e=1`: **`null`** | 恒定不变 | `h=B_{L0-1}`: 前 `L0` 块排序后 `T[L0 >> 1]` | `epoch = pack(0, L0-1, L0) == tip.epoch`，`difficulty=diff(T0)`，`ibd=false` | `hash=B_{L0-1}`, `epoch="0x0"` |
| **S4** | **Epoch 1 首块（Height `L0`，跨 Epoch 切换）** | **切换至 Epoch 1**：`number=1, start=L0, length=L1, compact_target=T1` | `e=0`: Epoch 0；`e=1`: Epoch 1；`e>=2`: `null` | 恒定不变 | `h=B_{L0}`: 前 `min(L0+1, 37)` 块中位 | `epoch = pack(1, 0, L1) == tip.epoch`，**`difficulty=diff(T1)`（若动态难度调整则同步变）** | `hash=B_{L0}`, **`epoch="0x1"`** |
| **S5** | **满窗口滑动边界（Height `36` vs `37`）** | 当前所在 Epoch | `0..=cur` 均非空且连续 | 恒定不变 | `B36`: `[0..=36]` (`k=37`, `T[18]`)；**`B37`: `[1..=37]`（剔除创世块 0！）** | `median_time == get_block_median_time(tip)` | `hash=tip`, `epoch=cur.number` |
| **S6** | **存在侧链块 `B_side`（未成主链）** | 主链当前 Epoch | 主链 `0..=cur`；**0.211.0 上若 `B_side` 为新 epoch 首块，不会改写主链的 `COLUMN_EPOCH[side_epoch]`** | 恒定不变 | `h=B_side`: **`null`**；主链块正常 | 反映主链 tip 状态 | 反映主链 tip 状态 |
| **S7** | **跨 Epoch Reorg 至新更重主链** | 原子切至新主链 tip 所在 Epoch | **0.211.0**：规范索引只随主链更新；旧主链到达的更高 epoch 被卸下后，`get_epoch_by_number` 对该编号返回 `null` | 恒定不变 | 新主链块返回有效时间，旧主链脱离块立刻变 **`null`** | `epoch`/`difficulty`/`median_time` 切至新主链；`ibd` 若曾为 `false` 保持 `false` | `hash`/`epoch` 切至新主链；`cacache` 按 `last_block_hash_in_previous_epoch` 分支隔离 |
| **S8** | **跨 Epoch `truncate` 回退（如 Epoch 1 -> Block 0）** | 原子回退至 Epoch 0 | `e=0`: Epoch 0；**0.211.0 上 `e=1` 返回 `null`，不再返回旧 Epoch 1** | 恒定不变 | 被截断块立刻变 **`null`**；残留主链块正常 | 回退至目标块；**`ibd` 同进程保持 `false`（锁存！）**，重启后若目标块老于 24h 恢复 `true` | `hash`/`epoch` 精确回退至目标块 |
| **S9** | **Mainnet (`ckb`) / Testnet (`ckb_testnet`) 规范** | 正常 | 正常 | `hardfork_features` 固定公链激活点；**`softforks["light_client"]` 为 `buried`** | 正常 | `chain` 为 `"ckb"` / `"ckb_testnet"` | **`deployments` 恒为空对象 `{}`**（`spec/src/lib.rs:532-539`） |

---

### 3.2 跨接口一致性 Oracle 清单（`INV-CHAIN-01`、`INV-CHAIN-04` ~ `INV-CHAIN-07`）

> 在域 1 同点多视图对账器（`ChainDomainReconciler`）中，于任意静默状态点抓取 `get_tip_block_number`、`get_tip_header`、`get_block_hash`、`get_current_epoch`、`get_epoch_by_number`、`get_consensus`、`get_block_median_time`、`get_blockchain_info`、`get_deployments_info`，断言以下不变量（复用方法论 `INV-CHAIN-01`，新增 4 条域 1 专项不变量）：

| 不变量 ID | 对账维度 | 参与 RPC 接口 | 必须成立的精确数学与状态不变量 |
| --- | --- | --- | --- |
| `INV-CHAIN-01` | 规范链 Tip 基础锚点（沿用方法论定义） | `get_tip_block_number` × `get_tip_header` × `get_block_hash` | `get_tip_block_number() == get_tip_header().number` 且 `get_block_hash(tip_number) == get_tip_header().hash` |
| **`INV-CHAIN-04`** | Epoch 连续性与当前/历史查询一致 | `get_current_epoch` × `get_epoch_by_number` × `get_tip_header` | 1. 在无未清理截断/侧链跨 epoch 污染的线性规范链上：对所有 `e ∈ [0, cur.number]`，`E[e] = get_epoch_by_number(e)` 均非空，满足 `E[0].start_number == 0`、`E[e].number == e`、`E[e+1].start_number == E[e].start_number + E[e].length`，且 `E[cur.number] == cur`；<br>2. 对任意从未触达的 `e > cur.number`，`get_epoch_by_number(e) == null`；<br>3. `cur.start_number <= tip.number < cur.start_number + cur.length` 且 `tip.compact_target == cur.compact_target`；<br>4. 当 `tip.number > 0` 时，解包 `tip.epoch` 满足 `number == cur.number`、`index == tip.number - cur.start_number`、`length == cur.length` |
| **`INV-CHAIN-05`** | `get_blockchain_info` 六字段全域对账 | `get_blockchain_info` × `get_consensus` × `get_tip_header` × `get_current_epoch` × `get_block_median_time` | 1. `info.chain == consensus.id`；<br>2. `info.epoch == (cur.length << 40)`（当 `tip.number == 0`）或 `info.epoch == tip.epoch`（当 `tip.number > 0`）；<br>3. `info.difficulty == compact_to_difficulty(tip.compact_target)`（`target==1 ? 2^256-1 : (1<<256)//target`）；<br>4. `info.median_time == get_block_median_time(tip.hash)`；<br>5. `info.alerts == []`；<br>6. `info.is_initial_block_download` 满足单调锁存：`false` 一旦出现，同进程后续永不再返 `true` |
| **`INV-CHAIN-06`** | `get_block_median_time` 滑动窗口独立排序中位数 | `get_block_median_time` × `get_consensus` × `get_header_by_number` | 1. 对任意规范主链高度 `N`（哈希 `H`）：设 `W = consensus.median_time_block_count`（默认 `37`），取 `lo = max(0, N - W + 1)`，将 `header[lo..=N].timestamp` 升序排成 `T[0..k]`（`k = N - lo + 1`），必有 `get_block_median_time(H) == T[k >> 1]`；<br>2. 对任意侧链块、叔块、已截断块、不存在哈希，必返回 `null` |
| **`INV-CHAIN-07`** | 共识参数与分叉部署跨接口一致 | `get_consensus` × `get_deployments_info` × `get_tip_header` × `get_current_epoch` × `get_block_hash` | 1. `consensus.genesis_hash == get_block_hash("0x0")`；<br>2. `deployments_info.hash == tip.hash` 且 `deployments_info.epoch == cur.number`（纯 `EpochNumber`，非打包位编码）；<br>3. 当 `consensus.id ∈ {"ckb", "ckb_testnet"}`：`consensus.softforks["light_client"].status == "buried"` 且 `deployments_info.deployments == {}`；<br>4. 当自定义/dev 链：`consensus.softforks["light_client"].status == "rfc0043"`，其 `rfc0043` 全部 6 参数与 `deployments_info.deployments["light_client"]` 逐字段一致，且 `state == "active"`, `since == "0x0"` |

---

### 3.3 出参逐字段原子测试点表

> 共 **26 个** 原子测试点（`CES-OUT-01` ~ `CES-OUT-26`）：Epoch 双接口 6 点、`get_consensus` 6 点、`get_block_median_time` 5 点、`get_blockchain_info` 5 点、`get_deployments_info` 4 点。

#### 3.3.1 `get_current_epoch` & `get_epoch_by_number` 出参原子点（6 点：`CES-OUT-01` ~ `CES-OUT-06`）

| 测试点 ID | 目标字段 / 行为 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `CES-OUT-01` | `EpochView` 4 键 Schema 与线编码 | 在 Epoch 0 与 Epoch 1 状态下检查 `get_current_epoch()` 与 `get_epoch_by_number` 原始 JSON | 精确 4 键 `{"number", "start_number", "length", "compact_target"}`，无多余键、无 `null`；全部值为规范 `^0x(0\|[1-9a-f][0-9a-f]*)$` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `set(cur_ep.keys()) == EPOCH_VIEW_KEYS` |
| `CES-OUT-02` | 创世块（Height 0）Epoch 0 真值 | 节点冷启不挖块，查询 `get_current_epoch()`、`get_epoch_by_number("0x0")`、`get_epoch_by_number("0x1")` | 前两者完全相等：`number=="0x0"`, `start_number=="0x0"`, `length==hex(genesis_epoch_length)`, `compact_target==genesis_header.compact_target`；`get_epoch_by_number("0x1") is None` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `(cur_ep['number'], cur_ep['start_number'], cur_ep['length']) == ('0x0', '0x0', '0xa')` |
| `CES-OUT-03` | Epoch 切换单块边界（`L0 - 1` vs `L0`） | 在 `genesis_epoch_length=10` 轻节点上依次挖至高度 `9`（Epoch 0 尾块）与高度 `10`（Epoch 1 首块） | 高度 `9`：`get_current_epoch().number=="0x0"`, `get_epoch_by_number("0x1") is None`, `tip.epoch == pack(0, 9, 10)`；<br>高度 `10`：`get_current_epoch()` 切至 `number=="0x1", start_number=="0xa"`, `get_epoch_by_number("0x1") == get_current_epoch()`, `get_epoch_by_number("0x0")` 保持不变，`tip.epoch == pack(1, 0, L1)` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_into_view_epoch_boundary_and_econ_delay` → `snap9.current_epoch['number'] == '0x0'` + `snap10.current_epoch['number'] == '0x1'` |
| `CES-OUT-04` | `permanent_difficulty_in_dummy=true` 跨多 epoch 连续性与 `div_ceil(8)` | 连续推进至 Epoch 0 -> 1 -> 2 -> 3（并含 `epoch_duration_target = 81` 非 8 整除用例） | 全部 epoch `compact_target` 恒等于创世值；Epoch `>= 1` 的 `length` 恒为 `ceil(epoch_duration_target / 8)`（`80 -> 10`, `81 -> 11`，`spec/src/consensus.rs:834-835`）；`start_number` 严格满足 `epoch[k+1].start_number == epoch[k].start_number + epoch[k].length` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase3_median_window_epochs_and_reconciler` → `int(ep_v['length'], 16) == 10 and ep_v['compact_target'] == gen_tgt` |
| `CES-OUT-05` | `permanent_difficulty_in_dummy=false` 动态难度调整（NC-Max DAA）独立公式 Oracle | 在 `permanent_difficulty_in_dummy=false` 节点上分别构造：<br>(a) 整 epoch 无 uncle（`epoch_uncles_count == 0`）；<br>(b) 含非零 uncle 块并控制块间隔触发真实 DAA 调整 | 独立执行 `spec/src/consensus.rs:855-963` 三步算法（`TAU=2` 哈希率夹逼、`epoch_uncles_count==0 => next_len = min(1800, last_len*2)`、含 uncle 时的 `bounding_epoch_length` `[300, 1800]` 及 `difficulty_to_compact`）：新 epoch 的 `length` 与 `compact_target` 与独立公式**逐 bit 精确一致** | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_nc_max_daa_no_uncle_and_with_uncle_oracle` → `node_no_u.getClient().get_consensus()['permanent_difficulty_in_dummy'] is False` |
| `CES-OUT-06` | 未来 / 不存在 epoch 返回 `null` | 在当前 epoch 为 `E` 时依次查 `get_epoch_by_number(E+1)`、`E+100`、`u64::MAX` | 均返回 JSON `null`（HTTP 200 无 error），满足 `INV-CHAIN-04` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase3_median_window_epochs_and_reconciler` → `client.get_epoch_by_number(hex(future_e)) is None` |

#### 3.3.2 `get_consensus` 出参原子点（6 点：`CES-OUT-07` ~ `CES-OUT-12`）

| 测试点 ID | 目标字段 / 行为 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `CES-OUT-07` | 24 键 Schema 完整性与混合线编码校验 | 检查 `get_consensus()` 原始 JSON 响应 | 顶层精确 **24 键**（见 1.5.2 节），无多余/缺失键；`permanent_difficulty_in_dummy` 为 JSON `bool`；`softforks.*.rfc0043.bit` 为 JSON `int`（`0..=28`），`softforks.*.buried.active` 为 JSON `bool`；全部 `H256` 符合 `^0x[0-9a-f]{64}$`，全部 `Uint32/64/U256` 符合规范无前导零 hex | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `assert_consensus_schema` |
| `CES-OUT-08` | Dev 链全部 24 字段精确值与创世块独立对账 | 启动标准 `dev.toml` 节点，结合 `get_block_by_number("0x0")` 独立验算 `get_consensus()` 全部字段 | `id=="ckb_dev"`、`genesis_hash==genesis.header.hash`；`dao_type_hash` / `secp256k1_*_type_hash` 精确等于创世 cellbase `outputs[2]`/`outputs[1]`/`outputs[4]` 的 `blake2b(packed_type_script)`；`max_uncles_num=="0x2"`、`tx_proposal_window=={"closest":"0x2","farthest":"0xa"}`、`proposer_reward_ratio=={"numer":"0x4","denom":"0xa"}`、`orphan_rate_target=={"numer":"0x1","denom":"0x28"}`、`median_time_block_count=="0x25"`、`max_block_bytes=="0x91c08"`、`max_block_proposals_limit=="0x5dc"`、`max_block_cycles=="0x2540be400"`、`epoch_duration_target=="0x50"`、`block_version=="0x0"`、`tx_version=="0x0"`、`type_id_code_hash=="0x...545950455f4944"`、`permanent_difficulty_in_dummy==true` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `_assert_genesis_consensus_values` |
| `CES-OUT-09` | 两个 `secp256k1_*_type_hash` 可空性真值 | 定制 `spec.toml` 将 `secp256k1_blake160_multisig_all`（`outputs[4]`）的 `create_type_id` 设为 `false`（保留 `sighash_all` 为 `true`） | `secp256k1_blake160_sighash_all_type_hash` 为有效 32B hex；**`secp256k1_blake160_multisig_all_type_hash` 键必须存在且显式为 JSON `null`**（`spec/src/consensus.rs:307-315,358-359`） | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg5_custom_dev_spec_consensus_economic_and_limits` → `consensus['secp256k1_blake160_multisig_all_type_hash'] is None` |
| `CES-OUT-10` | `hardfork_features` 9 项有序集合与三链/自定义真值 | 分别检查 dev（默认与定制 `ckb2023=5`）、`ckb_testnet`、`ckb`（mainnet）节点的 `hardfork_features` | 恒为精确 9 项有序列表 `["0028","0029","0030","0031","0032","0036","0038","0048","0049"]`：<br>• dev 默认：9 项全 `"0x0"`；<br>• dev `ckb2023=5`：前 7 项 `"0x0"`，`"0048"/"0049"` 为 `"0x5"`；<br>• `ckb_testnet`：`"0028"/"0032"=="0xc29"` (3113)，`"0048"/"0049"=="0x25da"` (9690)，其余 `"0x0"`；<br>• `ckb`：`"0028"/"0032"=="0x1526"` (5414)，`"0048"/"0049"=="0x3005"` (12293)，其余 `"0x0"` | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg5_three_chain_hardforks_softforks_and_rfc0043_baseline` → `_assert_hardfork_features_map` |
| `CES-OUT-11` | `softforks` 双变体（`rfc0043` vs `buried`）与编码校验 | 分别检查 dev/自定义链与 `ckb` / `ckb_testnet` 的 `softforks` | dev/自定义链：`softforks == {"light_client": {"status": "rfc0043", "rfc0043": {"bit": 1, "start": "0x0", "timeout": "0x0", "min_activation_epoch": "0x0", "period": "0xa", "threshold": {"numer": "0x3", "denom": "0x4"}}}}`（`bit` 为裸 int `1`）；<br>mainnet/testnet：`softforks == {"light_client": {"status": "buried", "active": true, "epoch": "0x21cb" / "0x164f"}}`（8651 / 5711，`spec/src/consensus.rs:1109-1129`） | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg5_three_chain_hardforks_softforks_and_rfc0043_baseline` → `lc_sf == {'status': 'rfc0043', 'rfc0043': _DEV_RFC0043_LIGHT_CLIENT}` + `snap.consensus['softforks'] == {'light_client': {'status': 'buried', 'active': True, 'epoch': buried_epoch}}` |
| `CES-OUT-12` | `cellbase_maturity` 打包位编码与运行期静态不变性 | 对比 `cellbase_maturity` 缺省（默认 `4` epoch）与显式设为 `0` / 自定义打包值；并在出块跨 epoch 与 Reorg 前后重查 `get_consensus()` | 缺省输出 `"0x10000000004"`（`(1<<40) \| 4`），`dev.toml` 输出 `"0x0"`；整条链推进与重组前后 `get_consensus()` 逐字节完全不变 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `unpack_epoch_number_with_fraction(int(cons['cellbase_maturity'], 16))[0] == 0` |

#### 3.3.3 `get_block_median_time` 出参原子点（5 点：`CES-OUT-13` ~ `CES-OUT-17`）

| 测试点 ID | 目标字段 / 行为 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `CES-OUT-13` | 创世块（Height 0，`k = 1`）中位数 | 查询 `get_block_median_time(genesis_hash)`（覆盖 `genesis.timestamp = 0` 与非零自定义值） | 精确返回 `genesis_header.timestamp`（`timestamps.len() == 1`, `timestamps[0]`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `snap0.tip_median_time == int(genesis_blk['header']['timestamp'], 16) == 0` |
| `CES-OUT-14` | `< 37` 块不足窗口（`k = 2..36`）奇偶中位数公式 | 逐块生成 Height `1` ~ `35`（赋予可控递增时间戳 `t_0 < t_1 < ... < t_35`），逐块调用 `get_block_median_time` | 每块精确满足 `T[k >> 1]`：<br>• `H=1` (`k=2`): **`t_1`（偏大值，非 `(t_0+t_1)/2` 或 `t_0`！）**；<br>• `H=2` (`k=3`): `t_1`；<br>• `H=3` (`k=4`): **`t_2`**；<br>• `H=35` (`k=36`): **`t_18`**（`traits/src/header_provider.rs:47-49`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase3_median_window_epochs_and_reconciler` → `got_med == calc_median_timestamp(window_ts) == ts_map[height + 1 >> 1]` |
| `CES-OUT-15` | `>= 37` 块满窗口滑动（`H = 36` vs `H = 37` vs `H = 38`） | 在 `CES-OUT-14` 基础上继续生成 `H=36, 37, 38, 39`，令 `t_0` 远小于后续时间戳（如 `0` vs 当前时间），并令 `t_18 < t_19` | `H=36` 窗口 `[0..=36]`（`k=37`）返 `T[18] = t_18`；<br>**`H=37` 窗口右滑至 `[1..=37]`（`k=37`，精确剔除创世块 `0`！）返 `T[18] = t_19`**；`H=38` 返 `t_20`；同时回查历史块 `H=0, 1, 36` 结果保持历史不变（满足 `INV-CHAIN-06`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase3_median_window_epochs_and_reconciler` → `int(client.get_block_median_time(client.get_block_hash(num_hex)), 16) == expected_ts` |
| `CES-OUT-16` | 非单调乱序块时间戳排序中位数验证 | 利用 CKB 允许子块 `timestamp < parent.timestamp`（只要严格大于父块过去中位时间 `> med(parent)`）的规则，通过 `generate_block_with_template` 构造时间戳乱序序列（如 `1000, 5000, 3000, 4000, 3500`） | 独立将窗口内时间戳排序（如 `[1000, 3000, 3500, 4000, 5000]` -> `T[2] = 3500`），断言 `get_block_median_time` 返回排序后中位数 `3500`，**绝非按块高顺序的中间块 `3000`**（验证 `timestamps.sort_unstable()`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_aux_ibd_latch_out_of_order_median_cartesian_and_reorg` → `int(assert_epoch_view_schema(r_client.get_epoch_by_number('0x1'))['length'], 16) == 11` |
| `CES-OUT-17` | 不存在块与侧链/叔块返回 `null` | 分别传入：(a) 未见过随机 `H256`；(b) 已存于节点但不在主链的分叉侧链块 `B_side`；(c) 主链块中包含的叔块哈希 `B_uncle` | 三者均通过 `is_main_chain` 判定为 `false`（`chain.rs:2156-2158`），均返回 JSON `null` | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_side_chain_fork_isolation_median_and_p2p_locality` → `rpc_a.get_block_median_time(_UNKNOWN_H256) is None` |

#### 3.3.4 `get_blockchain_info` 出参原子点（5 点：`CES-OUT-18` ~ `CES-OUT-22`）

| 测试点 ID | 目标字段 / 行为 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `CES-OUT-18` | 6 键 Schema 完整性与线编码 | 在创世与非创世状态下检查 `get_blockchain_info()` 原始 JSON | 精确 6 键 `{"chain", "median_time", "epoch", "difficulty", "is_initial_block_download", "alerts"}`，无多余键、无 `null`；`median_time`/`epoch`/`difficulty` 为规范无前导零 hex，`is_initial_block_download` 为 `bool`，`alerts` 为 `[]` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `set(info.keys()) == BLOCKCHAIN_INFO_KEYS` |
| `CES-OUT-19` | `epoch` 位打包编码：创世特例 vs 非创世块 | 对比 Height `0`（创世）、Height `1`、Epoch 0 尾块、Epoch 1 首块的 `get_blockchain_info().epoch` 与 `get_tip_header().epoch` | • **Height `0`**：`tip.epoch == "0x0"`，而 `info.epoch == hex(genesis_epoch_length << 40)`（如 `length=10` -> `"0xa0000000000"`，`stats.rs:111-115`）；<br>• **Height `>= 1`**：`info.epoch == tip.epoch`，且解包 `(number, index, length)` 与 `get_current_epoch()` 精确吻合（`INV-CHAIN-05`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `int(info['epoch'], 16) == 10 << 40`<br>- [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_into_view_epoch_boundary_and_econ_delay` → `snap10.blockchain_info['epoch'] == snap10.tip_header['epoch']` |
| `CES-OUT-20` | `difficulty` 独立解码、`median_time` 与 `chain` 对账 | 在默认静态难度及动态难度切换后的新 epoch 分别检查 `difficulty`、`median_time`、`chain` | `int(info.difficulty, 16) == compact_to_difficulty(int(tip.compact_target, 16))`（动态切换后同步更新）；`info.median_time == get_block_median_time(tip.hash)`；`info.chain == get_consensus().id` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `int(info['difficulty'], 16) == compact_to_difficulty(int(snap0.tip_header['compact_target'], 16))` + `int(info['median_time'], 16) == snap0.tip_median_time` |
| `CES-OUT-21` | `is_initial_block_download`（IBD）24h 阈值与单向锁存全路径 | ① `genesis.timestamp=0` 冷启 -> 查 IBD；<br>② 用 `generate_block_with_template` 挖 1 块时间戳为 `now - 25h`（`> MAX_TIP_AGE`）-> 查 IBD；<br>③ 再挖 1 块时间戳为 `now`（或 `now + 5s` 触发 `saturating_sub == 0`）-> 查 IBD；<br>④ 调用 `truncate(genesis_hash)` 回退至时间戳 `0` -> 查 IBD；<br>⑤ 优雅重启节点（tip 仍为时间戳 `0` 的创世块）-> 查 IBD | ① `true`；<br>② 仍为 **`true`**（未越过 24h 线）；<br>③ 立即转为 **`false`** 并锁存 `ibd_finished = true`；<br>④ 截断回历史块后同进程**仍保持 `false`**（验证单向锁存，`shared/src/shared.rs:384-393`）；<br>⑤ 重启后内存锁存重置，因 tip 仍落后 > 24h **重新返回 `true`** | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_aux_ibd_latch_out_of_order_median_cartesian_and_reorg` → `client.get_blockchain_info()['is_initial_block_download'] is True` + `client.get_blockchain_info()['is_initial_block_download'] is False` |
| `CES-OUT-22` | `alerts` 永久空数组契约 | 在默认配置、旧 Alert 配置兼容、出块同步、重启及互联场景下持续检查 `alerts` | `isinstance(info["alerts"], list) and info["alerts"] == []` 恒成立（`stats.rs:127` 硬编码 `Vec::new()`） | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::test_graceful_and_sigkill_restart_persistence_and_crash_recovery` → `client.get_blockchain_info()['alerts'] == []`<br>- [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `info['is_initial_block_download'] is True and info['alerts'] == []`<br>- [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l1_generate_block_broadcast_and_concurrent_dedup` → `client_a.get_blockchain_info()['alerts'] == []` + `client_b.get_blockchain_info()['alerts'] == []`<br>- [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_cfg_03_non_deprecated_and_empty_alerts` → `info['alerts'] == []`<br>- [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_cfg_14_legacy_alert_signature_and_indexer_sections_compat` → `rpc_call(node.client, 'get_blockchain_info')['alerts'] == []` |

#### 3.3.5 `get_deployments_info` 出参原子点（4 点：`CES-OUT-23` ~ `CES-OUT-26`）

| 测试点 ID | 目标字段 / 行为 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `CES-OUT-23` | `3 + 8` 键 Schema 完整性与混合线编码 | 检查 `get_deployments_info()` 原始 JSON（dev 链） | 顶层精确 3 键 `{"hash", "epoch", "deployments"}`；每项 `DeploymentInfo` 精确 8 键 `{"bit", "start", "timeout", "min_activation_epoch", "period", "threshold", "since", "state"}`；**`bit` 为裸 JSON 整数 `u8`（非 hex 字符串！）**，`threshold` 精确 2 键 `{"numer", "denom"}` 为规范 `0x` hex，`state` 属 5 枚举之一 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `set(depls.keys()) == DEPLOYMENTS_INFO_KEYS` + `set(lc_dep.keys()) == DEPLOYMENT_ENTRY_KEYS` |
| `CES-OUT-24` | `hash` 与纯 `epoch` 随链推进与跨 epoch 同步 | 依次在 Height `0` -> Height `1` -> Epoch 0 尾块 -> Epoch 1 首块调用 `get_deployments_info()` | `hash` 每块精确等于 `get_tip_header().hash`；`epoch` 为纯 `EpochNumber`（Height `0..L0-1` 恒 `"0x0"`，Height `L0` 跃变为 `"0x1"`），恒等于 `get_current_epoch().number`（`INV-CHAIN-07`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `depls['hash'] == lifecycle_env.genesis_hash and depls['epoch'] == '0x0'`<br>- [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `deployments['hash'] == h1_hash and deployments['epoch'] == '0x0'`<br>- [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_into_view_epoch_boundary_and_econ_delay` → `snap9.deployments_info['epoch'] == '0x0'` + `snap10.deployments_info['epoch'] == '0x1'` + `snap10.deployments_info['hash'] == snap10.tip_header['hash']` |
| `CES-OUT-25` | Dev/自定义链 vs Mainnet/Testnet 部署映射与 `get_consensus` 交叉对账 | 分别检查 `ckb_dev` / 自定义链名与 `ckb` / `ckb_testnet` 节点的 `get_deployments_info()` 并与 `get_consensus().softforks` 对照 | • dev/自定义链：仅含 `"light_client"`，`state=="active"`, `since=="0x0"`, `bit==1`, `start=="0x0"`, `timeout=="0x0"`, `min_activation_epoch=="0x0"`, `period=="0xa"`, `threshold=={"numer":"0x3","denom":"0x4"}`，6 个静态配置字段与 `get_consensus().softforks["light_client"].rfc0043` 逐字段相等；<br>• `ckb` / `ckb_testnet`：**`deployments == {}`（空对象）**，而 `get_consensus().softforks["light_client"]` 为 `buried`（`spec/src/lib.rs:530-555`、`consensus.rs:1109-1129`） | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg5_three_chain_hardforks_softforks_and_rfc0043_baseline` → `snap.deployments_info['deployments'] == {'light_client': {**_DEV_RFC0043_LIGHT_CLIENT, 'state': 'active', 'since': '0x0'}}` + `snap.deployments_info['deployments'] == {}` |
| `CES-OUT-26` | RFC0043 5 态跃迁机（`defined -> started -> locked_in -> active / failed`）源码契约基准 | 核验 `spec/src/versionbits/mod.rs:265-483` 状态机边界规则（周期对齐 `target = e.saturating_sub((e+1) % period)`、信号位载体为 `cellbase.witnesses[0]` `CellbaseWitness.message[0..4]` 小端 `u32` 且 `(ver & 0xE0000000) == 0 && (ver & (1<<bit)) != 0`、锁定阈值 `count >= floor(total * numer / denom)`、激活门限 `e >= min_activation_epoch`、超时失败 `e >= timeout`） | **【黑盒可达性实证】**当前冻结基线 `v0.211.0` 中 `Params` 未暴露软分叉配置且主/测网为空、dev 硬编码 `ActiveMode::Always`，故单靠 `v0.211.0` 配置文件无法黑盒触发 `defined/started/locked_in/failed`；本测试点固化该状态机契约并在：① L2 跨版本（如 `v0.110` 历史二进制）回归或未来新增 RFC0043 软分叉时启用完整 5 态端到端断言，② 在 `v0.211.0` 上断言 `ckb_dev` 创世即 `active` 且不因 cellbase witness 信号位变化而改变 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg5_three_chain_hardforks_softforks_and_rfc0043_baseline` → `_verify_rfc0043_signal_and_oracle` |

---

## 4. 参数联动、尺度边界、状态流转与 `ckb.toml` / `chain.spec` 配置联动矩阵

### 4.0 参数联动邻接矩阵（`Ø / S / M / P`）与双边界碰撞表

#### 4.0.1 源码级 6 因子邻接矩阵

考察影响 6 接口行为的 6 个核心因子：`RPC 模块开关（Chain / Stats）`、`接口入参（epoch_number / block_hash / 0 参）`、`规范链位置与窗口（Height 0 / <37 / >=37 / Epoch 边界）`、`分叉、Reorg 与 Truncate 历史`、`时钟与 IBD 状态（tip.timestamp vs 墙钟 / ibd_finished）`、`Chain Spec 配置（name / params / hardfork / permanent_difficulty）`。

| 因子 | `RPC 模块开关` | `接口入参` | `规范链位置与窗口` | `分叉 / Reorg / Truncate` | `时钟与 IBD 状态` | `Chain Spec 配置` |
| --- | --- | --- | --- | --- | --- | --- |
| **`RPC 模块开关`** | — | **`P` / `M`**（模块禁用返 `-4`，早于参数校验；`Chain` 与 `Stats` 彼此独立正交） | **`M`**（禁用短路全部存储读取） | **`M`**（禁用短路） | **`M`**（禁用 `Stats` 屏蔽 IBD 查询） | **`M`**（禁用 `Chain` 屏蔽 `get_consensus`） |
| **`接口入参`** | **`P` / `M`** | — | **`S`**（`epoch_number` 决定命中创世/历史/当前/未来；`block_hash` 决定 `k=1..37` 窗口大小） | **`S` / `M`**（`block_hash` 为侧链/截断块时 `is_main_chain=false` 遮蔽为 `null`；`epoch_number` 受 `COLUMN_EPOCH` 未清理影响） | **`Ø`**（入参解析与 IBD 状态正交，剪枝） | **`Ø`**（入参类型校验与 Spec 配置正交，剪枝） |
| **`规范链位置与窗口`** | **`M`** | **`S`** | — | **`S`**（跨 epoch 边界 Reorg/Truncate 改变 `current_epoch` 与窗口内块集合） | **`S`**（Height `0` 决定 `get_blockchain_info.epoch` 创世特例与默认历史时间戳触发 IBD） | **`S`**（`genesis_epoch_length` / `epoch_duration_target` / `permanent_difficulty_in_dummy` 决定 epoch 切换高度、长度与难度） |
| **`分叉 / Reorg / Truncate`** | **`M`** | **`S` / `M`** | **`S`** | — | **`M`**（**单向锁存遮蔽**：`ibd_finished=true` 后即便 `truncate` 回创世块，IBD 仍被遮蔽为 `false`！） | **`S`**（`permanent_difficulty=false` 时不同分叉产生不同 `EpochExt`；`cacache` 按分支尾块哈希隔离） |
| **`时钟与 IBD 状态`** | **`M`** | **`Ø`**（剪枝） | **`S`** | **`M`** | — | **`S`**（`genesis.timestamp` 决定冷启初始是否进入 IBD；`median_time` 反映块时间戳） |
| **`Chain Spec 配置`** | **`M`** | **`Ø`**（剪枝） | **`S`** | **`S`** | **`S`** | — |

#### 4.0.2 非独立对组合策略与双边界碰撞（Boundary × Boundary）表

- **剪枝结论**：`接口入参 × 时钟与 IBD 状态`、`接口入参 × Chain Spec 配置` 均为 `Ø`，安全剪枝；`Chain` 与 `Stats` 两个模块开关相互独立。
- **`S / M / P` 定向双边界碰撞清单**：

| 碰撞编号 | 关系类型 | 双边界碰撞组合 | 源码依据与预期真值 | 落地关联测试点 |
| --- | --- | --- | --- | --- |
| `COL-01` | `P` + `M` | `rpc.modules` 分别仅移除 `"Stats"` 或仅移除 `"Chain"` × 传入**非法参数**（如 `get_epoch_by_number(["bad"])`、`get_block_median_time(["bad"])`、`get_blockchain_info([1])`） | 被禁模块接口一律优先返回 **`-4`（`RPCModuleIsDisabled`）** 而非 `-32602`；另一未禁模块接口正常按参数校验执行（`service_builder.rs:56-59,115-118,289-303`） | `CES-CFG-01`、`CES-CFG-02` |
| `COL-02` | `S` | Height `0`（创世块）× `get_blockchain_info()` × `get_tip_header()` × `get_current_epoch()` × `get_deployments_info()` | `tip.epoch == "0x0"`，`deployments_info.epoch == "0x0"`，但 **`blockchain_info.epoch == hex(genesis_epoch_length << 40)`**（非 `"0x0"`！`stats.rs:111-118,160`） | `CES-OUT-19`、`CES-OUT-24`、`CES-ST-08` |
| `COL-03` | `S` | `Height == 36`（含创世块 `0..=36`）vs `Height == 37`（`1..=37`）× 创世时间戳 `0` 与当前时间戳大跨度差 | 高度 `37` 首次把创世块 `0` 踢出 37 块窗口，中位数精确右移一位（`traits/src/header_provider.rs:32-50`） | `CES-OUT-15`、`CES-ST-08` |
| `COL-04` | `M` | `ibd_finished == true`（曾出 1 个当前时间块）× `truncate(genesis_hash)`（回退至 `timestamp = 0` 创世块） | `shared/src/shared.rs:384-385` 先读 `AtomicBool` 直接短路返回 `false`，**遮蔽了创世块落后 > 24h 的事实**；仅节点重启后恢复 `true` | `CES-OUT-21`、`CES-ST-02` |
| `COL-05` | `S` + `M` | 跨 Epoch `truncate`（Epoch `1 -> 0`）或跨 Epoch Reorg × `get_current_epoch()` vs `get_epoch_by_number` | 跨 Epoch Reorg 在 0.211.0 会删除被卸下的未来 epoch 索引，`get_epoch_by_number("0x2")` 返回 `null`。跨 Epoch `truncate` 回 Epoch `0` 后，0.211.0 同样删除被卸下的 epoch 索引，`get_epoch_by_number("0x1")` 返回 `null` | `CES-ST-01`、`CES-ST-02` |
| `COL-06` | `S` | `chain.spec` `name = "ckb"` / `"ckb_testnet"` × 自定义 `[params.hardfork].ckb2023 = 5` × `get_consensus()` vs `get_deployments_info()` | `spec/src/hardfork.rs:21-51` **静默忽略**主网/测试网配置中的 `ckb2023`，锁定 `12293`/`9690`；同时 `get_consensus().softforks` 暴露 `buried` 的 `light_client` 而 `get_deployments_info().deployments` 返回 `{}` | `CES-OUT-10`、`CES-OUT-11`、`CES-OUT-25`、`CES-CFG-07` |
| `COL-07` | `S` | `permanent_difficulty_in_dummy = true` × `epoch_duration_target = 81`（非 `MIN_BLOCK_INTERVAL=8` 整除）× 跨入 Epoch 1 | `spec/src/consensus.rs:834-835` 使用 `div_ceil(8)` 得 `length = 11`（`"0xb"`），与整数下取整 `10` 精确区分 | `CES-OUT-04`、`CES-CFG-06` |

---

### 4.1 Tx / Block / Epoch 尺度边界专项（`CES-SC-*`）

> 共 **4 个** 原子测试点（`CES-SC-01` ~ `CES-SC-04`）。对照共识常数：`MAX_BLOCK_BYTES = 597_000`（`"0x91c08"`）、`MAX_BLOCK_CYCLES = 3_500_000_000`（`"0xd09dc300"`，dev `"0x2540be400"`）、`MAX_BLOCK_PROPOSALS_LIMIT = 1_500`（`"0x5dc"`）、`MIN_EPOCH_LENGTH = 300`、`MAX_EPOCH_LENGTH = 1_800`（`"0x708"`）、`MEDIAN_TIME_BLOCK_COUNT = 37`（`"0x25"`）。

| 测试点 ID | 尺度维度 | Producer（样本生产入口） | 撑大来源与精确构造 | 预期行为与源码核验依据 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CES-SC-01` | **满块 (`597_000 B`) & 满提案块 (`1_500`) 与共识上限实操对齐** | `submit_block` / `generate_block` | ① 构造含大 `outputs_data` + `witnesses`（或千笔小交易）贴近 `597_000 B` 的满块及含 `1_500` 提案的块跨 epoch 上链；<br>② 构造 `597_001 B` 与 `1_501` 提案超限块经 `submit_block` 提交 | ① 满块/满提案块上链后，6 接口响应完整无性能退化、与 `get_consensus().{max_block_bytes, max_block_proposals_limit}` 数值完全一致；<br>② 超限块被共识拒收（`ExceededMaximumBlockBytes` / `ExceededMaximumProposalsLimit`），6 接口状态零污染（`tip`/`epoch`/`median_time`/`deployments` 均不变） | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_near_thousand_tx_full_block_merkle_economic_and_ces_alignment` → `_verify_ces_sc01_zero_pollution` |
| `CES-SC-02` | **高 Epoch 深度（跨越 `64` 次奖励减半周期，Epoch `>= 65`）** | `generate_epochs("0x41")` | 定制 `primary_epoch_reward_halving_interval = 1`、`genesis_epoch_length = 2`、`epoch_duration_target = 16`，调用 `generate_epochs("0x41")` 快速推进至 Epoch `65+`（`halvings = 65 > 63`） | 1. 节点不发生位移溢出 panic（`spec/src/consensus.rs:671-676` `if halvings > 63 => Capacity::shannons(0)`）；<br>2. `get_current_epoch().number >= "0x41"`；<br>3. `get_epoch_by_number("0x0")` ~ `get_epoch_by_number("0x41")` 全段可查且 `start_number` 严格连续；<br>4. `get_blockchain_info().epoch` 的低 24-bit epoch 编号与 `get_deployments_info().epoch` 均精确等于 `get_current_epoch().number` | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_high_epoch_64_halvings_depth` → `int(snap.deployments_info['epoch'], 16) == cur_num` |
| `CES-SC-03` | **极限 Epoch 长度（`MIN_EPOCH_LENGTH=300` / `MAX_EPOCH_LENGTH=1800`）与 `37+` 满中位窗口** | `generate_epochs` / `generate_block_with_template` | 配置 `epoch_duration_target = 14400`、`permanent_difficulty_in_dummy = false`（无 uncle 使 Epoch 1 长度拉满至 `MAX_EPOCH_LENGTH = 1800 = "0x708"`）或短时间间隔夹逼；并连续构造 `40+` 块验证满 `37` 块窗口 | `get_current_epoch().length == "0x708"`，`get_blockchain_info().epoch` 高 16-bit 打包 `length == 0x708` 无截断；连续 40+ 块 `get_block_median_time` 全程精确匹配 37 块滑动窗口 Oracle | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_max_epoch_length_1800_and_37_block_median_window` → `cur_ep['length'] == hex(MAX_EPOCH_LENGTH)` |
| `CES-SC-04` | **超 2 MiB JSON-RPC Batch 查询请求上限边界（HTTP vs TCP）** | HTTP / TCP 原始 Batch 请求 | 拼装大量 `get_epoch_by_number` / `get_block_median_time` / `get_blockchain_info` 组成的 JSON-RPC Batch 请求，使原始请求体略低于与略高于 **2 MiB**（`2 * 1024 * 1024 B`），对照 `rpc.max_request_body_size = 10_485_760` | `< 2 MiB` Batch 正常返回等长结果数组；`> 2 MiB` 时 HTTP 被 Axum 默认 `DefaultBodyLimit` 拦截返回 **`413 Payload Too Large`**，TCP 被 `LinesCodec::new_with_max_length(2 * 1024 * 1024)` 拒收（`rpc/src/server.rs:119-129,165`） | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_2mib_request_limit_vs_5mib_response_asymmetry` → `ces_ok.status_code == 200 and len(ces_ok.json()) > 100` + `_assert_oversized_http_and_tcp_rejected` |

---

### 4.2 跨状态转换、Reorg、Truncate、持久性、并发与多传输层测试点（`CES-ST-*`）

> 共 **8 个** 原子测试点（`CES-ST-01` ~ `CES-ST-08`）。

| 测试点 ID | 场景类别 | 前置与触发动作 | 预期结果（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `CES-ST-01` | **跨 Epoch Reorg 一致性与 `COLUMN_EPOCH` 脏索引核验** | 双节点在 Epoch 0 同步后断连分叉（`permanent_difficulty_in_dummy=false` 令双链 Epoch 1 产生不同 `compact_target`/`length`）：<br>(a) 节点 A 推进至 Epoch 1，节点 B 推进至更高总难度 Epoch 1 后重连触发 Reorg；<br>(b) 节点 A 推进至 Epoch 2（低难度多块），节点 B 以更高总难度停在 Epoch 1 后重连触发 Reorg | 1. 重组后 `get_current_epoch()`、`get_blockchain_info().{epoch, difficulty, median_time}`、`get_deployments_info().{hash, epoch}` **100% 原子切至新主链**；<br>2. 场景 (a) 以及侧链 Epoch 1 头：0.211.0 不让未成为主链的 epoch 头改写 `COLUMN_EPOCH[1]`，`get_epoch_by_number("0x1")` 保持等于 `get_current_epoch()`；<br>3. 场景 (b)：0.211.0 的 `detach_block` 会删除被卸下的 epoch 起始索引。重组后 `get_current_epoch().number == "0x1"`，`get_epoch_by_number("0x2")` 返回 `null` | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_shorter_higher_difficulty_and_cross_epoch_reorg_dirty_epoch_index` → `rpc_a.get_epoch_by_number('0x1') == ep1_b` + `_assert_side_chain_does_not_pollute_column_epoch` |
| `CES-ST-02` | **跨 Epoch `truncate` 回滚联动（Epoch 索引 + 中位时间 + IBD 锁存）** | 单节点推进至 Epoch 1（如高度 12，当前墙钟出块使 `ibd == false`），调用 `truncate` 回退至 Epoch 0 某块（及创世块 `0`） | 1. `get_current_epoch()` 精确回退至 Epoch 0（`verify.rs:873-904`）；<br>2. `get_deployments_info().{hash, epoch}` 与 `get_blockchain_info().{epoch, median_time, difficulty}` 精确回退至目标块；<br>3. 被截断块的 `get_block_median_time` 立即变为 `null`；<br>4. **Epoch 索引与 IBD 锁存**：① 0.211.0 上 `get_epoch_by_number("0x1")` 返回 `null`，不再返回旧 Epoch 1；② `get_blockchain_info().is_initial_block_download` 同进程保持 `false` | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_truncate_cache_coherence_cross_epoch_pool_and_resubmit_bug` → `rpc_b.get_block_median_time(old_h) is None` + `rpc_b.get_epoch_by_number('0x1') is None` + `depl['hash'] == state.hash_9 and depl['epoch'] == '0x0'` |
| `CES-ST-03` | **侧链块隔离与 Reorg 后 `get_block_median_time` 反转** | 双节点分叉使节点 A 同时持有主链块 `B_main` 与侧链块 `B_side`；随后侧链变重触发 Reorg | Reorg 前：`get_block_median_time(B_main)` 非空、`get_block_median_time(B_side) is None`；<br>Reorg 后：**精确反转**——`get_block_median_time(B_side)` 返回其所在新主链窗口中位时间、`get_block_median_time(B_main) is None` | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_dual_node_reorg_canonical_swap_filter_median_and_live_cells` → `asserter_a.assert_inv_chain_12_median_time` |
| `CES-ST-04` | **优雅重启与 `SIGKILL` 异常重启持久性** | 在跨多个 epoch 且已过 37 块窗口的节点上采样 6 接口全量响应；分别执行优雅停机重启与 `SIGKILL` 强杀重启 | 1. `get_current_epoch`、`get_epoch_by_number(0..=cur)`、`get_consensus`、`get_block_median_time(genesis & tip)`、`get_deployments_info` 及 `get_blockchain_info.{chain, epoch, difficulty, median_time, alerts}` 重启前后**逐字节一致**；<br>2. `is_initial_block_download` 重启后重置内存 `AtomicBool`，按当前墙钟与 tip 时间戳差值重新判定 | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::test_graceful_and_sigkill_restart_persistence_and_crash_recovery` → `after_graceful == before_graceful` + `client.get_blockchain_info()['is_initial_block_download'] is True` |
| `CES-ST-05` | **JSON-RPC Batch 混合请求** | 单次 Batch 同时包含全部 6 接口的合法请求及非法参数请求（共 12 条） | 返回长度 12 的 JSON 数组，请求 `id` 一一对应，6 条合法项与单独调用一致，6 条非法项各自返回精确 `-32602` 且互不干扰 | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_st_05_mixed_batch_all_6_methods` → `assert_jsonrpc_error(-32602)` |
| `CES-ST-06` | **跨传输层一致性（HTTP vs WebSocket vs TCP）** | 启用 `ws_listen_address` 与 `tcp_listen_address`，对全部 6 接口的同一批合法与非法请求分别经 HTTP、WS、TCP 发起 | 三传输层返回的 `result` 与 `error`（`code` / `message` / `data`）逐字段完全一致 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg1_cross_transport_parity_all_30_rpcs` → `_verify_ces_6_parity` |
| `CES-ST-07` | **并发读写竞态与单快照原子性** | 后台线程持续出块跨 epoch + 触发分叉切换，前端多线程高频并发调用全部 6 接口 | 零 `-1` 内部错误、零进程 panic；单次 `get_blockchain_info()` 内 `epoch`/`difficulty`/`median_time` 始终自洽（共持同一 `snapshot`，`stats.rs:102-119`）；单次 `get_deployments_info()` 内 `hash`/`epoch`/`deployments` 始终自洽（`stats.rs:132-162`） | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::test_concurrent_chain_and_stats_reads_under_mining_and_reorg` → `_verify_ces_race_iteration` + `counters['ces'] >= 20` |
| `CES-ST-08` | **域 1 同点多视图对账器全量回归（6 关键状态点）** | 在 ①Height `0`（IBD=true）→ ②Height `1`（偶数 `k=2` + IBD 退出）→ ③Height `L0-1`（Epoch 0 尾块）→ ④Height `L0`（Epoch 1 首块）→ ⑤Height `37`（满 37 块滑动窗口剔除创世块）→ ⑥Reorg 后新主链，6 个状态点调用 `ChainDomainReconciler` | 全部 6 个状态点 100% 通过 `INV-CHAIN-01`、`INV-CHAIN-04` ~ `INV-CHAIN-07` 全部断言（注：状态点 ⑥ 中若跨 epoch 深度回退则按 `CES-ST-01` 专项口径处理 `COLUMN_EPOCH` 遗留） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase3_median_window_epochs_and_reconciler` → `asserter.assert_all` |

---

### 4.3 `ckb.toml` 与 `chain.spec` 配置项联动矩阵（`CES-CFG-*`）

> 共 **10 个** 原子测试点（`CES-CFG-01` ~ `CES-CFG-10`），并标明 Layer 1 配置层挂钩点。

| 测试点 ID | 配置项（`ckb.toml` / `chain.spec`） | 默认值（源码依据） | 影响机制（源码行号） | 测试构造与预期行为 | Layer 1 配置层挂钩点 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- | --- |
| `CES-CFG-01` | `rpc.modules` 移除 `"Stats"` | 含 `"Stats"`（`resource/ckb.toml:185-188`） | `update_disabled_methods("Stats", ...)`（`service_builder.rs:115-118,289-303`） | 从 `rpc.modules` 移除 `"Stats"`（保留 `"Chain"`）：`get_blockchain_info` & `get_deployments_info`（含非法入参 `[1]`、`{}`）**均优先返回 `-4`** 且消息指明 ``module `Stats` ``；4 个 `Chain` 接口正常返回 | 挂钩 Layer 1 `rpc.modules` 模块隔离矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg2_rpc_module_disable_matrix` → `_assert_disabled_module_methods` + `assert_jsonrpc_error(-4)` + `token in msg` |
| `CES-CFG-02` | `rpc.modules` 移除 `"Chain"` | 含 `"Chain"`（`resource/ckb.toml:185-188`） | `update_disabled_methods("Chain", ...)`（`service_builder.rs:56-59,289-303`） | 从 `rpc.modules` 移除 `"Chain"`（保留 `"Stats"`）：4 个 `Chain` 接口（含非法入参）**均优先返回 `-4`** 且消息指明 ``module `Chain` ``；2 个 `Stats` 接口正常返回 | 挂钩 Layer 1 `rpc.modules` 模块隔离矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg2_rpc_module_disable_matrix` → `_assert_disabled_module_methods` + `assert_jsonrpc_error(-4)` + `token in msg` |
| `CES-CFG-03` | `rpc.enable_deprecated_rpc` & 已移除 `"Alert"` 模块兼容 | `false`（`ckb.toml:196`）；`Module::Alert` 忽略（`configs/rpc.rs:15-16`） | 6 接口均无 `"deprecated."` 前缀（`service_builder.rs:272-286`） | `enable_deprecated_rpc=false` 与 `true` 下 6 接口均正常返回不报 `-2`；`rpc.modules` 含旧 `"Alert"` 节点正常启动且 `get_blockchain_info().alerts == []` | 合并进默认/兼容配置节点 | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_ces_cfg_03_non_deprecated_and_empty_alerts` → `assert_jsonrpc_result(client.call_full(method, params)) is not None` + `info['alerts'] == []` |
| `CES-CFG-04` | `rpc.rpc_batch_limit` | `None`（不限） | `calls.len() > *batch_size` 返 `-32602`（`server.rs:53-55,275-282`） | 设 `rpc_batch_limit = 6`：6 接口各 1 条 Batch（共 6 条）成功；7 条返回 `-32602` 且消息含 `"batch size is too large, expect it less than: 6"` | 挂钩 `test_cases/config/test_rpc_batch_limit.py` | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg1_rpc_batch_limits_and_max_request_body_size` → `_assert_batch_limit_boundary` |
| `CES-CFG-05` | `chain.spec` `[params]` 共识数值参数定制 | 见 `spec/src/lib.rs:88-180` | `ChainSpec::build_consensus`（`spec/src/lib.rs:621-663`） | 定制 `max_block_bytes`、`max_block_cycles`、`max_block_proposals_limit`、`cellbase_maturity`、`initial_primary_epoch_reward`、`secondary_epoch_reward`、`primary_epoch_reward_halving_interval`、`orphan_rate_target` -> `get_consensus()` 全部 8 字段精确回显定制值 | 挂钩 Layer 1 `chain.spec` 参数覆盖矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg5_custom_dev_spec_consensus_economic_and_limits` → `int(consensus['max_block_bytes'], 16) == 10000` + `int(consensus['secondary_epoch_reward'], 16) == 60000000000000` |
| `CES-CFG-06` | `chain.spec` Epoch 与难度参数定制 | `genesis_epoch_length=1000` (dev `10`)、`epoch_duration_target=14400` (dev `80`)、`permanent_difficulty_in_dummy=false` (dev `true`) | `build_genesis_epoch_ext`（`consensus.rs:215-241`）、`next_epoch_ext`（`consensus.rs:819-966`） | 定制 `genesis_epoch_length=6`、`epoch_duration_target=81`、`genesis.compact_target=0x20020000`，分别切换 `permanent_difficulty_in_dummy=true/false` -> 精确联动 `get_current_epoch`、`get_epoch_by_number`、`get_blockchain_info.{epoch, difficulty}` 与 `get_consensus` | 挂钩 Layer 1 `chain.spec` 共识参数矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg5_epoch_difficulty_and_ibd_genesis_timestamp` → `int(ep1['length'], 16) == 11` + `int(ep1_dyn['compact_target'], 16) != 537001984 or int(ep1_dyn['length'], 16) != 11` |
| `CES-CFG-07` | `chain.spec` `name` 与 `[params.hardfork].ckb2023` 联动 | dev `ckb2023=0`；mainnet `12293`；testnet `9690` | `build_hardfork_switch`（`spec/src/lib.rs:520-528`）、`hardfork.rs:21-92`、`softfork_deployments`（`lib.rs:530-555`） | ① dev 链设 `ckb2023 = 5` -> `hardfork_features` 仅 `"0048"/"0049"` 为 `"0x5"`；<br>② 设 `name = "ckb"` / `"ckb_testnet"` 同时故意写入 `ckb2023 = 5` -> **验证 `ckb2023` 被忽略**（固定返回 `12293`/`9690`），`softforks.light_client` 切为 `buried`，且 `get_deployments_info().deployments == {}` | 挂钩 Layer 1 三链 spec 与硬分叉矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg5_three_chain_hardforks_softforks_and_rfc0043_baseline` → `_assert_hardfork_features_map` + `snap.consensus['id'] == chain_name` |
| `CES-CFG-08` | `chain.spec` `genesis.timestamp` 与 IBD 初始态联动 | dev `0`（`resource/specs/dev.toml:6`） | `is_initial_block_download`（`shared.rs:382-394`）与 `block_median_time` | 对比 `genesis.timestamp = 0` vs `genesis.timestamp = now_ms` 冷启 0 块节点：前者 `ibd == true`、`median_time == "0x0"`；后者首次查询即 `ibd == false`、`median_time == hex(now_ms)` | 挂钩 Layer 1 `chain.spec` genesis 配置 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg5_epoch_difficulty_and_ibd_genesis_timestamp` → `info0['is_initial_block_download'] is True` + `info_now['is_initial_block_download'] is False` |
| `CES-CFG-09` | `chain.spec` 非法 `[params]` 启动期拒收 | — | `ChainSpec::validate_params`（`spec/src/lib.rs:557-594`）与 `#[serde(deny_unknown_fields)]`（`lib.rs:184`） | 分别构造 `genesis_epoch_length = 0`、`epoch_duration_target = 0`、`orphan_rate_target = [1, 0]` 及 `[params]` 未知键 -> `ckb run` 启动阶段即拒绝退出并报错 | 挂钩 Layer 1 负向配置启动校验 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg5_invalid_spec_params_startup_rejected` `[genesis_epoch_length_0]` `[epoch_duration_target_0]` `[orphan_rate_denom_0]` `[unknown_param_key]` → `_run_ckb_expect_startup_failure` |
| `CES-CFG-10` | `store.freezer_enable = true` 历史归档兼容 | `false`（`util/app-config/src/legacy/store.rs:23`） | `Shared::freeze`（`shared/src/shared.rs:37,153-207`）：`current_epoch > 2` 时归档旧块 body，保留 Header 与 `COLUMN_EPOCH` | 启用 `store.freezer_enable = true` 且推进至 Epoch `>= 4`（等待 Freezer 归档完成）-> 验证历史 `get_epoch_by_number("0x0")` 与 `get_block_median_time(genesis_hash / old_hash)` 仍返回精确真值 | 挂钩 `test_cases/light_client/test_freezer_get_blocks_proof.py` | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::TestFreezerSixInOneSentinels::test_04_freezer_epoch_and_median_time_compat` → `client.get_block_median_time(freezer_env.genesis_hash) == freezer_env.pre_freeze_median_genesis` |

---

## 5. `ckb-py-integration-test` 存量覆盖审计（Gap Analysis）

### 5.1 存量文件全量盘点（区分「实质性语义断言」vs「轮询/取数辅助」）

经对 `nervosnetwork/ckb-py-integration-test@0.211.0`（`64c34a248d2e5559f2cd06260df44e1ee9725efb`）及 `rewrite/blackbox-v2` 现役测试仓检索这 6 个 RPC 方法名，共有 **25 个测试文件** 出现调用，逐一分类审计如下：

- **A. 实质性断言 6 接口字段/语义的测试文件（16 个）**：
  1. `test_cases/rpc/test_get_consensus.py`（仅 34 行！）：挂接 `get_cluster`（**4 节点预挖 1100 块**），仅 2 行断言 `"0x" in consensus["softforks"]["light_client"]["rfc0043"]["threshold"]["denom"/"numer"]`，其余 23 个顶层字段零断言。
  2. `test_cases/rpc/test_get_deployments_info.py`（仅 34 行！）：同样挂接 `get_cluster`（**4 节点预挖 1100 块**），仅 2 行断言 `threshold` 含 `"0x"`，`hash`/`epoch`/`bit`/`state`/`since` 等零断言。
  3. `test_cases/rpc/test_generate_epochs.py`（19 行，4 节点 1100 块）& `test_cases/feature/test_generate_epochs.py`（112 行，2 节点含 RichIndexer 100 块）：均仅验证 `generate_epochs("0x2")` 后 `get_current_epoch().number` 增 `2`，未验单块切换边界、`start_number`/`compact_target` 与 `get_epoch_by_number`。
  4. `test_cases/soft_fork/test_devnet_soft_fork.py`：单节点 0 块，仅断言 `consensus.softforks.light_client.rfc0043.min_activation_epoch == "0x0"` 与 `get_deployments_info().deployments.light_client.state == "active"`，未验其余字段及主/测网。
  5. `test_cases/soft_fork/test_mainnet_soft_fork_successful.py`：**唯一试图测 RFC0043 `defined -> started -> locked_in -> active` 的文件，但测试方法已标 `@pytest.mark.skip` 永久跳过**（因 `light_client` 已在主网 buried，且硬编码 8655 块挖矿）。
  6. `test_cases/feature/test_alert_removal.py`（730 行）：**目前存量中对 `get_blockchain_info` 断言最完整的文件**（`_assert_chain_info` L647-666）；覆盖了 `alerts == []`、创世 `epoch = number | (length << 40)` 特例与非创世 `== header["epoch"]`、`median_time == get_block_median_time(header["hash"])`、静态难度解码及优雅重启后一致；但未验 `get_block_median_time` 的 `<37`/`>=37` 窗口、乱序时间戳或侧链返回 `null`，也未验任何入参异常与 `Stats` 模块禁用。
  7. `test_cases/v209/test_5280_header_sync_eta_log.py`（L142-161）：验证了 `is_initial_block_download` 在挖出当前时间块后变 `False`，且 `truncate` 回退后依然保持 `False`（单向锁存），但未覆盖重启后恢复 `True` 及旧时间戳块保持 `True`。
  8. `test_cases/v209/test_security_boundary_regressions.py`（L188-198）：验证 `primary_epoch_reward_halving_interval` 跨越 64 次减半后 `get_current_epoch().number >= 65` 不崩溃，未验历史 `get_epoch_by_number` 与 `Stats` 接口。
  9. `test_cases/ckb2023/test_02_after_hardfork.py`、`test_06_ckb_testnet.py`、`test_08_ckb_mainnet.py`、`test_09_ckb_light_client_mainnet.py` 及 `test_cases/node_compatible/test_duration_ckb_2023_mainnet.py`、`test_duration_ckb_2023_testnet.py`：仅校验 `get_consensus().hardfork_features` 中 `"0048"`/`"0049"` 的激活 epoch（注：`test_02_after_hardfork.py:61-63` 存在用十进制 `int(hex_str.replace("0x", ""))` 解析 hex 的存量 Bug！）。
  10. `test_cases/ckb_cli/test_support_ckbrpc_106_111.py`（L129-156）：经 `ckb-cli` 仅检查 `hardfork_features` 含 `"0048"/"0049"` 及 `deployments.light_client.state == "active"`。
  11. `test_cases/node_compatible/test_v204_v209_v210_current_compatible.py` & `test_cases/light_client/test_freezer_get_blocks_proof.py`：仅断言 `is_initial_block_download` 退出及 `current_epoch > 2`。

- **B. 仅作为辅助取数、框架单测或基础设施调用的文件（9 个）**：
  - `test_cases/poc/test_dao_low_byte_header_dep_index.py`、`test_cases/tx_pool_refactor/test_21_dao_pre_script_verification.py`、`test_cases/rpc/test_rich_indexer_rollback.py`（仅读 `dao_type_hash`/`tx_proposal_window`）；
  - `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py`、`test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py`、`test_cases/rpc/test_framework_foundation.py`（仅作辅助采样、IBD 门禁或 Batch 冒烟）；
  - `test_cases/framework/test_contract_builder.py`（mock 单测）；
  - 注：`test_cases/soft_fork/test_mainnet_soft_fork_with_ckb_light_client.py` 甚至**完全没有调用 `get_deployments_info` 或 `get_consensus`**，仅挖 10,000 块核对轻客户端余额。

> **关键全仓扫描发现**：
> 1. `ckb-py-integration-test` 全仓**从未调用过一次 `get_epoch_by_number`**（零覆盖率！）；
> 2. 全仓**从未对 `get_block_median_time` 验证过 `< 37` 奇偶中位数、`>= 37` 满窗口滑动、乱序时间戳或侧链/不存在块返回 `null`**；
> 3. 全仓**从未验证过 `get_consensus()` 24 键完整 Schema、自定义 `chain.spec` 参数联动或 `softforks` 的 `buried` 变体**；
> 4. 全仓**从未验证过这 6 个接口的任何入参负向边界、`Stats`/`Chain` 模块禁用 `-4`、动态难度调整（DAA）公式或跨 Epoch Reorg/Truncate 一致性**！

---

### 5.2 逐项 Gap Analysis 映射表（71 / 71 全覆盖盘点）

| 分类 | 测试点 ID | 覆盖状态 | 存量位置（文件与用例） | 差距说明 |
| --- | --- | --- | --- | --- |
| **入参**（23） | `CES-IN-01` ~ `CES-IN-02` | **未覆盖** | 无 | 缺失畸形 JSON、非 UTF-8、非法标量 `params` (`-32600`) 与 HTTP `GET 405` |
| | `CES-IN-03` | **部分覆盖** | 多文件调用 4 个 0 参接口传 `[]` | 从未覆盖省略 `params` 与 `params: null` |
| | `CES-IN-04` ~ `CES-IN-05` | **未覆盖** | 无 | 缺失 4 个 0 参接口多余数组项（含 `[null]`）与 `Params::Map`（含 `{}`）的 `-32602` |
| | `CES-IN-06` ~ `CES-IN-14` | **未覆盖** | 无 | 全仓从未调用 `get_epoch_by_number`，缺失全部合法/溢出/前导零/前缀/正号陷阱边界 |
| | `CES-IN-15` | **未覆盖** | 无 | 缺失 `get_block_median_time` 缺参、`Params::Map`、多余第 2 参 |
| | `CES-IN-16` | **已覆盖** | `test_cases/feature/test_alert_removal.py:659` | 标准小写规范链块哈希已覆盖 |
| | `CES-IN-17` ~ `CES-IN-23` | **未覆盖** | 无 | 缺失 `H256` 大小写、全零/全 F、格式/长度/字符/类型错误、空白与 10KB 抗 DoS |
| **出参**（26） | `CES-OUT-01` ~ `CES-OUT-02` | **未覆盖** | 无 | 缺失 `EpochView` 4 键 Schema、线编码与创世 Epoch 0 对账 |
| | `CES-OUT-03` | **部分覆盖** | `test_cases/rpc/test_generate_epochs.py`、`test_cases/feature/test_generate_epochs.py` | 仅验 `generate_epochs("0x2")` 后 `number` 增 `2`，漏验 `L0-1` vs `L0` 单块切换边界与 `get_epoch_by_number` |
| | `CES-OUT-04` ~ `CES-OUT-07` | **未覆盖** | 无 | 缺失 `div_ceil(8)`、NC-Max DAA 动态难度公式、未来 epoch `null` 及 `Consensus` 24 键完整 Schema |
| | `CES-OUT-08` | **部分覆盖** | `test_cases/rpc/test_get_consensus.py`、`test_dao_low_byte_header_dep_index.py` | 仅验 `threshold` 含 `"0x"` 与读取 `dao_type_hash`，其余 20+ 字段零断言 |
| | `CES-OUT-09` | **未覆盖** | 无 | 缺失 `secp256k1_*_type_hash` 显式输出 `null` 的可空性验证 |
| | `CES-OUT-10` | **部分覆盖** | `test_cases/ckb2023/test_06/08/09`、`test_duration_ckb_2023_*`、`test_support_ckbrpc_106_111.py` | 仅验 `"0048"`/`"0049"`，漏验固定 9 项有序集合、`"0028"`~`"0038"` 精确值与自定义 `ckb2023` |
| | `CES-OUT-11` | **部分覆盖** | `test_get_consensus.py`、`test_devnet_soft_fork.py` | 仅验 dev `light_client` 的 `min_activation_epoch` 与 `threshold` 含 `"0x"`，漏验 `bit` 裸整数与主/测网 `buried` 变体 |
| | `CES-OUT-12` | **未覆盖** | 无 | 缺失 `cellbase_maturity` 默认打包编码 `"0x10000000004"` 与跨状态静态不变性 |
| | `CES-OUT-13` | **部分覆盖** | `test_alert_removal.py:659` | 仅与 `blockchain_info.median_time` 互比，未独立断言等于 `genesis.timestamp` |
| | `CES-OUT-14` ~ `CES-OUT-17` | **未覆盖** | 无 | 缺失 `<37` 奇偶中位数、`>=37` 满窗口滑动踢出创世块、乱序时间戳排序与侧链/不存在块 `null` |
| | `CES-OUT-18` | **部分覆盖** | `test_alert_removal.py:648-666` | 验了 6 字段语义，漏验精确 6 键无多余键与全 hex 规范线编码 |
| | `CES-OUT-19` | **已覆盖** | `test_alert_removal.py:652-658` | 已精确覆盖创世块 `number \| (length << 40)` 特例与非创世块 `== header["epoch"]` |
| | `CES-OUT-20` | **部分覆盖** | `test_alert_removal.py:650,659-662` | 仅验 dev 静态难度解码与 `median_time`，漏验动态难度调整后同步更新与 `chain == get_consensus().id` |
| | `CES-OUT-21` | **部分覆盖** | `test_alert_removal.py:665`、`test_5280_header_sync_eta_log.py:148-161` | 验了退出与 `truncate` 锁存，漏验旧时间戳块保持 `true`、未来时间戳 `saturating_sub` 与重启重判 |
| | `CES-OUT-22` | **已覆盖** | `test_alert_removal.py:199-213,641,649,709` | 系统覆盖冷启、旧配置、同步、重启及旧 peer 互联下 `alerts == []` |
| | `CES-OUT-23` | **部分覆盖** | `test_cases/rpc/test_get_deployments_info.py` | 仅验 `threshold` 含 `"0x"`，漏验 3+8 键完整 Schema、`bit` 裸整数与线编码 |
| | `CES-OUT-24` | **未覆盖** | 无 | 全仓从未断言 `get_deployments_info().{hash, epoch}` 随链推进与跨 epoch 同步 |
| | `CES-OUT-25` | **部分覆盖** | `test_devnet_soft_fork.py:58-59`、`test_support_ckbrpc_106_111.py:155-156` | 仅验 dev `state == "active"`，漏验 `since=="0x0"`、与 `get_consensus` 一致及主/测网 `{}` |
| | `CES-OUT-26` | **未覆盖** | `test_mainnet_soft_fork_successful.py`（已 `@pytest.mark.skip`） | RFC0043 5 态跃迁用例已失效跳过，缺源码级可达性边界基线与跨版本扩展点 |
| **尺度极值**（4） | `CES-SC-01` | **未覆盖** | 无 | 缺失满块 `597_000B`/满提案 `1_500` 与超限拒收时 6 接口一致性 |
| | `CES-SC-02` | **部分覆盖** | `test_security_boundary_regressions.py:188-198` | 仅验 65+ epoch 下 `get_current_epoch().number >= 65`，漏验 `get_epoch_by_number` 全段及 `Stats` 接口 |
| | `CES-SC-03` ~ `CES-SC-04` | **未覆盖** | 无 | 缺失 `MAX_EPOCH_LENGTH=1800` 极限长度与超 2 MiB Batch 上限边界 |
| **状态/联动**（8） | `CES-ST-01` ~ `CES-ST-03` | **未覆盖** | 无 | 缺失跨 Epoch Reorg、`COLUMN_EPOCH` 脏索引、跨 Epoch `truncate` 及侧链 `median_time` Reorg 反转 |
| | `CES-ST-04` | **部分覆盖** | `test_alert_removal.py:209-212` | 仅验优雅重启前后 `get_blockchain_info`，漏验跨 epoch 6 接口全量持久性与 `SIGKILL` 恢复 |
| | `CES-ST-05` ~ `CES-ST-08` | **未覆盖** | 无 | 缺失 6 接口混合 Batch、HTTP/WS/TCP 一致性、并发竞态快照原子性与 6 状态点全视图对账器 |
| **配置**（10） | `CES-CFG-01` ~ `CES-CFG-02` | **未覆盖** | 无 | 缺失 `Stats` / `Chain` 模块独立禁用返回 `-4` 与参数短路优先级 |
| | `CES-CFG-03` | **部分覆盖** | `test_alert_removal.py` | 仅验旧 `Alert` 配置忽略，漏验 6 接口 `enable_deprecated_rpc=false/true` 对照 |
| | `CES-CFG-04` ~ `CES-CFG-06` | **未覆盖** | 无 | 缺失 `rpc_batch_limit`、自定义 `chain.spec` 共识数值与 Epoch/难度参数联动 |
| | `CES-CFG-07` | **部分覆盖** | `test_06_ckb_testnet.py`、`test_08_ckb_mainnet.py` | 仅验主网/测试网 `hardfork_features`，漏验自定义 `ckb2023`、主/测网忽略 `ckb2023` 及 `softforks`/`deployments` 联动 |
| | `CES-CFG-08` ~ `CES-CFG-10` | **未覆盖** | 无 | 缺失 `genesis.timestamp` IBD 初始态联动、非法 `chain.spec` 启动拒收与 `store.freezer_enable` 归档查询 |

**覆盖率统计汇总（共 71 个原子测试点）**：
- **已覆盖**：**3**（4.2%，IN: 1 [`CES-IN-16`]；OUT: 2 [`CES-OUT-19, 22`]；SC: 0；ST: 0；CFG: 0）
- **部分覆盖**：**15**（21.1%，IN: 1 [`CES-IN-03`]；OUT: 10 [`CES-OUT-03, 08, 10, 11, 13, 18, 20, 21, 23, 25`]；SC: 1 [`CES-SC-02`]；ST: 1 [`CES-ST-04`]；CFG: 2 [`CES-CFG-03, 07`]）
- **未覆盖**：**53**（74.6%，IN: 21；OUT: 14；SC: 3；ST: 7；CFG: 8；百分比因一位小数四舍五入合计 99.9%）
- **精确算术核对**：
  - 按状态加总：`3 + 15 + 53 = 71`
  - 按类别加总：IN `23`（`1+1+21`）+ OUT `26`（`2+10+14`）+ SC `4`（`0+1+3`）+ ST `8`（`0+1+7`）+ CFG `10`（`0+2+8`）= **`71`**

---

### 5.3 `framework/rpc.py` 现有封装瓶颈分析（仅分析，不改代码）

查阅 `framework/rpc.py:29-33, 65-66, 94-95, 114-115, 120-121, 255-336`：

1. **6 个便捷方法均硬编码参数数组且经 `self.call()` 吞错误码**：
   - `get_current_epoch()`、`get_consensus()`、`get_deployments_info()`、`get_blockchain_info()` 写死发送 `[]`，无法测省略 `params`、`params: null`、`params: [null]` 或 `params: {}`；
   - `get_epoch_by_number(epoch_number)`、`get_block_median_time(block_hash)` 写死发送 1 元数组，无法测缺参、多余第 2 参或 `Params::Map`；
   - `call()`（L275-278）仅抛 `Exception(f"Error: {error_message}")`，丢失 `error.code` 与 `error.data`。
2. **Phase 0 底座已就绪，可直接零重复复用**：
   - `rewrite/blackbox-v2` 已落地 `RPCClient.call_raw`（L295-319）与 `RPCClient.call_full`（L321-335）、`framework/boundary_cases.py` 通用边界字典及 `framework/light_fixture.py` 轻节点夹具；
   - 域 1 实现阶段只需直接复用 `call_raw`/`call_full` 与 `light_dev_node`，并沉淀 `ChainDomainReconciler`（封装 `INV-CHAIN-01`、`INV-CHAIN-04` ~ `INV-CHAIN-07`）即可。

---

## 6. 去重合并、夹具复用与分级回归方案

### 6.1 存量耗时诊断与域 1 黄金共享夹具挂钩

- **存量痛点**：
  - `test_cases/rpc/test_get_consensus.py`、`test_get_deployments_info.py`、`test_generate_epochs.py` 三个文件（合计仅 87 行、6 条极浅断言）各自挂接 `get_cluster`（每次冷启 **4 节点 + 预挖 1100 块**，约 90–150s），共浪费 **12 个节点冷启 + 3300 块预挖（~19,800 次串行 HTTP RPC）**，而本质上 **`get_consensus` / `get_deployments_info` 0 块单节点即可测完，跨 epoch 仅需 10–15 块**！
  - `test_cases/soft_fork/test_mainnet_soft_fork_with_ckb_light_client.py` 挖 10,000 块却未断言任何 `get_deployments_info` / `get_consensus` 字段；`test_mainnet_soft_fork_successful.py` 已跳过但保留了死代码。
- **与域 1 黄金共享夹具零成本挂钩**：
  - **`GoldenChainSingleNodeFixture`（1 节点，dev 默认配置 `genesis_epoch_length=10, epoch_duration_target=80, permanent_difficulty_in_dummy=true`，从 Height 0 线性推进至 Height 40）**：一次性承载 `FG-01`（25 点）+ `FG-02`（23 点）= **48 / 71（占 67.6%）**，全程仅 **1 次节点启停**（另 `CES-ST-04` 复用末段做 1 次重启验证）；
  - **`GoldenChainReorgPairFixture`（2 节点，`permanent_difficulty_in_dummy=false`，`genesis_epoch_length=10`）**：与域 1 区块/头/分叉测试共享双节点分叉拓扑，承载 `FG-03`（4 点）；
  - **`GoldenScaleFixture`**：复用跨域极限尺度构造器，承载 `FG-06`（4 点）。

### 6.2 合并后的 6 个高内聚测试场景组（Fixture Groups）

按**「相同配置 + 共享线性状态机」**将全部 **71 个** 原子测试点合并为 **6 个场景组**，**100% 零覆盖丢失**：

| 场景组 ID | 实际文件（按右列 ID 汇总，分支见各点） | 节点拓扑与黄金共享夹具 | 夹具生命周期与执行策略 | 覆盖的原子测试点 ID（精确列表） | 数量 |
| --- | --- | --- | --- | --- | --- |
| **`FG-01`**<br>六接口入参边界、协议帧与批量组 | [`test_chain_params_and_protocol.py`](../../../test_cases/chain_v2/test_chain_params_and_protocol.py) | **1 节点**，默认 dev 配置，复用 `GoldenChainSingleNodeFixture`（**零额外启停**） | `@pytest.mark.parametrize` 毫秒级批量执行：协议帧 `-32700` / HTTP `405`、4 个 0 参接口合法/多余参/Map、`get_epoch_by_number` (`Uint64` 含溢出/前导零/正号陷阱)、`get_block_median_time` (`H256` 含大小写/空白/10KB 抗 DoS)、12 条混合 Batch 与 `enable_deprecated_rpc=false` | `CES-IN-01` ~ `CES-IN-23`、`CES-ST-05`、`CES-CFG-03` | **25** |
| **`FG-02`**<br>域 1 线性主状态机：创世/IBD/Epoch/37 块窗口与对账主组 | [`test_chain_destructive_and_sentinels.py`](../../../test_cases/chain_v2/test_chain_destructive_and_sentinels.py)<br>[`test_chain_lifecycle_and_reconcile.py`](../../../test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py)<br>[`test_chain_params_and_protocol.py`](../../../test_cases/chain_v2/test_chain_params_and_protocol.py)<br>[`test_chain_reorg_and_truncate.py`](../../../test_cases/chain_v2/test_chain_reorg_and_truncate.py)<br>[`test_ckb_toml_config_matrix.py`](../../../test_cases/config_v2/test_ckb_toml_config_matrix.py) | **1 节点**，复用 `GoldenChainSingleNodeFixture`（`genesis_epoch_length=10`，从 Height 0 推进至 Height 40） | **单次线性状态机 + `ChainDomainReconciler`（`INV-CHAIN-01, 04..07`）**：<br>① Height `0`：创世 Epoch 0、24 键 `get_consensus` 全量验算、`blockchain_info.epoch` 创世特例、`ibd==true`、`alerts==[]`、`deployments_info` 3+8 键；<br>② 挖 1 旧时间戳块（`ibd` 仍 `true`）-> 挖当前时间块（Height `1..2`，验偶数 `k=2` 取偏大值 + `ibd` 翻 `false`）；<br>③ 推进至 Height `9`（Epoch 0 尾块）-> Height `10`（Epoch 1 首块）-> 跨至 Epoch 3 验 `start_number`/`length` 连续与乱序时间戳中位排序；<br>④ 推进至 Height `36 -> 37 -> 38` 验满 37 块滑动窗口踢出创世块；<br>⑤ 并发读写压测；<br>⑥ 优雅重启 + `SIGKILL` 持久性校验；<br>⑦ `truncate` 跨 epoch 回退至 Height `0`（验 `current_epoch` 回退、0.211.0 上 `COLUMN_EPOCH[1]` 不再残留、`ibd` 锁存，重启后 `ibd` 恢复 `true`） | `CES-OUT-01` ~ `CES-OUT-04`、`CES-OUT-06` ~ `CES-OUT-08`、`CES-OUT-12` ~ `CES-OUT-16`、`CES-OUT-18` ~ `CES-OUT-24`、`CES-ST-02`、`CES-ST-04`、`CES-ST-07`、`CES-ST-08` | **23** |
| **`FG-03`**<br>双节点动态难度调整、侧链隔离与跨 Epoch Reorg 组 | [`test_chain_reorg_and_truncate.py`](../../../test_cases/chain_v2/test_chain_reorg_and_truncate.py) | **2 节点**，复用 `GoldenChainReorgPairFixture`（`permanent_difficulty_in_dummy=false`，`genesis_epoch_length=10`） | 一次双节点分叉打包验证：无 uncle 与含 uncle 的 NC-Max DAA 动态难度与 `length` 独立公式 Oracle；侧链/叔块 `get_block_median_time == null` 及 Reorg 后反转；跨 Epoch Reorg 一致性与 0.211.0 上 `COLUMN_EPOCH` 不再残留被卸下 epoch | `CES-OUT-05`、`CES-OUT-17`、`CES-ST-01`、`CES-ST-03` | **4** |
| **`FG-04`**<br>RPC 模块开关与多传输层配置组 | [`test_chain_config_and_spec_matrix.py`](../../../test_cases/chain_v2/test_chain_config_and_spec_matrix.py) | **1 节点**，0 预挖，3 次极速启停：(a) WS + TCP + `rpc_batch_limit=6`；(b) 移除 `"Stats"`；(c) 移除 `"Chain"` | 验证 HTTP/WS/TCP 三传输层逐字段一致与 Batch 6/7 边界；独立验证禁用 `"Stats"` 或 `"Chain"` 时目标模块（含非法入参）优先返 `-4` 而另一模块正常 | `CES-ST-06`、`CES-CFG-01`、`CES-CFG-02`、`CES-CFG-04` | **4** |
| **`FG-05`**<br>Chain Spec 定制、三链软硬分叉、IBD 与 Freezer 配置组 | [`test_chain_config_and_spec_matrix.py`](../../../test_cases/chain_v2/test_chain_config_and_spec_matrix.py)<br>[`test_chain_destructive_and_sentinels.py`](../../../test_cases/chain_v2/test_chain_destructive_and_sentinels.py) | **1 节点**，0~45 块极轻启停（聚类为 4 个轻量配置实例：定制 dev spec / mainnet&testnet spec / 负向 spec CLI 启动校验 / Freezer 开启） | 验证 `secp256k1_*_type_hash` 为 `null`、`hardfork_features` 9 项与 `ckb2023` 定制及主/测网忽略、`softforks` `buried` vs `rfc0043`、`get_deployments_info` 主/测网 `{}` 与 RFC0043 基线、全部共识数值与 `div_ceil(8)` 定制、`genesis.timestamp=now` IBD 初始态、非法 spec 拒启与 Freezer 归档兼容 | `CES-OUT-09` ~ `CES-OUT-11`、`CES-OUT-25`、`CES-OUT-26`、`CES-CFG-05` ~ `CES-CFG-10` | **11** |
| **`FG-06`**<br>高 Epoch 深度、满块/满提案与 2 MiB 传输上限组 | [`test_chain_scale_and_limits.py`](../../../test_cases/chain_v2/test_chain_scale_and_limits.py) | **1 节点**，复用 `GoldenScaleFixture`（启用 TCP，按需 `generate_epochs`） | 验证 `597_000B`/`597_001B` 与 `1_500`/`1_501` 提案上限对齐、跨越 64 次减半周期（Epoch `65+`）全段查询、`MAX_EPOCH_LENGTH=1800` 与满 37 块窗口、以及 HTTP `413` / TCP 2 MiB Batch 上限 | `CES-SC-01` ~ `CES-SC-04` | **4** |

**零覆盖丢失数学校验**：
- **按 FG 加总**：`FG-01` (25) + `FG-02` (23) + `FG-03` (4) + `FG-04` (4) + `FG-05` (11) + `FG-06` (4) = **`71` 个原子测试点**。
- **按类别双向集合校验**：
  - `CES-IN-01..23` (23) = `FG-01` (23)
  - `CES-OUT-01..26` (26) = `FG-02` (19：`01..04, 06..08, 12..16, 18..24`) ∪ `FG-03` (2：`05, 17`) ∪ `FG-05` (5：`09, 10, 11, 25, 26`)
  - `CES-SC-01..04` (4) = `FG-06` (4)
  - `CES-ST-01..08` (8) = `FG-01` (1：`05`) ∪ `FG-02` (4：`02, 04, 07, 08`) ∪ `FG-03` (2：`01, 03`) ∪ `FG-04` (1：`06`)
  - `CES-CFG-01..10` (10) = `FG-01` (1：`03`) ∪ `FG-04` (3：`01, 02, 04`) ∪ `FG-05` (6：`05..10`)
  - 合计：`23 + 26 + 4 + 8 + 10 = 71`，**无重复、无遗漏、100% 精确自洽**。

### 6.3 L0 / L1 / L2 分级回归方案与成本估算

| 回归分级 | 触发时机 | 包含场景组 / 子集 | 节点启停次数 | 覆盖原子点数 | 预估相对耗时 |
| --- | --- | --- | --- | --- | --- |
| **L0 Smoke（PR 门禁）** | 每次 PR 提交 | `FG-01`（25 项）+ `FG-02` 快路径（21 项，将 `CES-ST-04` 重启与 `CES-ST-07` 并发留至 L1） | **1 次轻量启停**（1 节点 40 块，可直接共享给域 1 其他分析卡） | **46 / 71**（64.8%） | **~10–15s**（相比原 12 节点 3300 块 ~300s 压缩 **> 95%**） |
| **L1 Core Regression（发版必跑）** | Release / RC 门禁 | L0 全部（46）+ `FG-02` 余项（2）+ `FG-03`（4）+ `FG-04`（4）+ `FG-06`（4） | **+6 次轻量启停** | **60 / 71**（84.5%） | **~45–65s** |
| **L2 Full & Config Matrix（全量/夜间）** | Nightly / 全量回归 | L1 全部（60）+ `FG-05`（11，三链 spec / 定制共识 / 负向 spec / Freezer 归档矩阵） | **+4 次轻量启停**（共 11 次） | **71 / 71**（100.0%） | **~75–100s** |

---

## 7. 源码与文档差异 / 规格模糊点 / 风险提示

以下全部发现均在冻结源码基线 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 中逐行核实：

1. **【`COLUMN_EPOCH` 脏索引：侧链写入与跨 Epoch 重组在 0.211.0 已按修好后的行为断言】**
   - **源码依据**：`rpc/src/module/chain.rs:920-921` 承诺 *"returns the epoch when `epoch_number` is less than or equal to the current epoch number returned by `get_current_epoch` and returns null otherwise"*。旧实现里，`insert_epoch_ext` 会在确认新最佳块之前写入 `COLUMN_EPOCH[epoch_number]`，侧链 epoch 头因此能改写主链索引；`detach_block` 也不删除该索引，跨 epoch Reorg 后查询被卸下的未来 epoch 仍可能返回旧 `EpochView`。
   - **CKB 0.211.0**：`insert_epoch_ext` 只保存 epoch 数据，规范链的 epoch 编号索引等到该分叉成为主链后再更新；`detach_block` 在卸下 epoch 起始块时删除对应的 `COLUMN_EPOCH` 编号索引。短高难跨 epoch 重组用例在正式版 0.211.0 上看到：重组后 `get_epoch_by_number("0x2")` 返回 `null`；侧链提交 Epoch 1 头后，`get_epoch_by_number("0x1")` 仍等于 `get_current_epoch()`。跨 epoch `truncate` 走同一条 `rollback`/`detach_block` 路径。正式版 0.211.0 上，truncate 用例截断回高度 9 后，`get_current_epoch()` 为 Epoch 0，`get_epoch_by_number("0x1")` 返回 `null`。
2. **【重大黑盒可达性事实：`v0.211.0` 中 RFC0043 软分叉 5 态机无法通过配置触发，且 `get_consensus.softforks` 与 `get_deployments_info` 在公链口径不对称】**
   - **源码依据**：`spec/src/lib.rs:530-555` 中 `ChainSpec::softfork_deployments()` 对 `ckb`（mainnet）与 `ckb_testnet` 硬编码返回空 `HashMap::new()`，对 dev/自定义链硬编码仅插入 `DeploymentPos::LightClient` 且 `active_mode: ActiveMode::Always`；同时 `Params`（`spec/src/lib.rs:185-251`）未提供任何 `deployments` 配置项。因此：① 在主网/测试网上，`get_deployments_info().deployments` 恒为 `{}`，而 `get_consensus().softforks` 却由 `spec/src/consensus.rs:1109-1129` 人工注入 `light_client: {status: "buried", active: true, epoch: 8651/5711}`；② 在 dev/自定义链上，`get_deployments_info().deployments.light_client` 从创世块即恒为 `state: "active", since: "0x0"`；③ 存量 `test_cases/soft_fork/test_mainnet_soft_fork_successful.py` 已 `@pytest.mark.skip`，且 `spec/src/versionbits/mod.rs:444-464` 揭示 RFC0043 实际读取的信号位位于 **`cellbase.witnesses[0]` `CellbaseWitness.message` 前 4 字节小端 `u32`**，而非文档注释仍写的 *"bit in the `version` field of the block"*（`util/jsonrpc-types/src/info.rs:52`、`blockchain.rs:1613` 的旧注释已过时！）。
3. **【创世块特例与单向锁存陷阱：`get_blockchain_info` 的 `epoch` 与 `is_initial_block_download` 均暗藏非直觉语义】**
   - **源码依据**：① `rpc/src/module/stats.rs:111-118` 在 Height `0` 特判返回 `consensus.genesis_epoch_ext().number_with_fraction(0)`（高位打包了 `genesis_epoch_length`，如 `"0xa0000000000"`），而 `get_tip_header().epoch` 为 `"0x0"`、`get_deployments_info().epoch` 亦为 `"0x0"`；② `shared/src/shared.rs:382-394` 中 `is_initial_block_download()` 使用进程内 `AtomicBool`（`ibd_finished`）**单向锁存**，一旦因任意一个时间戳满足 `now.saturating_sub(tip.ts) <= 86_400_000 ms`（含未来时间戳！）返回过 `false`，即便 `truncate` 回创世块也永不再变回 `true`（仅重启进程重置）。
4. **【偶数窗口中位数与 `Uint64` 正号反序列化陷阱】**
   - **源码依据**：① `traits/src/header_provider.rs:47-49` 对不足 37 块的偶数窗口（`k = 2, 4, ..., 36`）经 `sort_unstable()` 后返回 **`timestamps[k >> 1]`（严格偏大的中间值，非算术均值、非偏小值）**；② `util/jsonrpc-types/src/uints.rs:68-78` 校验 `Uint64` 时仅检查 `bytes[2] == b'0'`，随后直接调用 `u64::from_str_radix(&value[2..], 16)`，导致 `"0x+0"`、`"0x+1"`、`"0x+00"` **均绕过冗余前导零检查并合法反序列化成功**（`CES-IN-14`）。
5. **【`Deployment.bit` 混合 JSON 编码与公链忽略 `[params.hardfork].ckb2023`】**
   - **源码依据**：① `util/jsonrpc-types/src/info.rs:54` 与 `blockchain.rs:1615` 中 `bit: u8` 序列化为**裸 JSON 整数**（如 `1`），而同结构体其余所有整数（`start`/`timeout`/`period`/`threshold.{numer,denom}`/`since`）均为 `"0x..."` hex 字符串；② `spec/src/hardfork.rs:21-51` 对 `ckb` 与 `ckb_testnet` 硬编码使用常量激活 epoch，**静默忽略 `spec.toml` 中的 `[params.hardfork].ckb2023`**，仅非公链走 `complete_with_dev_default()` 生效；③ `rpc/src/module/stats.rs:47` 的 doc comment 将 `get_deployments_info` 误复制为 *"Returns statistics about the chain."*。
6. **【存量测试代码真实 Bug 与极低效夹具】**
   - **依据**：`test_cases/ckb2023/test_02_after_hardfork.py:61-63` 使用 `int(current_epoch_result["number"].replace("0x", ""))`（缺少进制参数 `16`！）解析 hex 编号，一旦 epoch 达到 `0xa` 即会触发 `ValueError`；此外 `test_cases/rpc/test_get_consensus.py`、`test_get_deployments_info.py`、`test_generate_epochs.py` 均挂接 4 节点 1100 块重型 `get_cluster`，后续域 1 实现 PR 应果断以轻量 `GoldenChainSingleNodeFixture` 替代。
