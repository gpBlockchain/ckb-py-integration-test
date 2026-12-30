# CKB RPC 交易证明、LiveCell 与 DAO/经济状态 7 接口源码级黑盒测试分析文档

> **用例定位**：原子点末列列出实际 pytest 节点、参数及关键断言；同一行的各个分支共同验证该点。[读取与校验](../verify-ckb-py.md#case-links)。存量审计和 FG 规划不是当前用例清单。

> **文档性质**：域 1（规范链与区块域 `CHAIN`）交易证明、LiveCell 与 DAO/经济状态 7 接口源码级黑盒测试分析卡（`docs/test-design/rpc/chain_proofs_cells_and_dao.md`），对应 Issue `#47`（`[1.A.2][Analysis]`，Parent `#45` / `#16`）。  
> **分析日期**：2026-12-23  
> **覆盖接口（7 个）**：`get_live_cell`、`get_transaction_proof`、`verify_transaction_proof`、`get_transaction_and_witness_proof`、`verify_transaction_and_witness_proof`、`get_block_economic_state`、`calculate_dao_maximum_withdraw`  
> **所属状态域**：**域 1（规范链与区块域 `CHAIN`）**（其中 `get_live_cell(..., include_tx_pool=true)` 跨读域 2 `POOL` 与域 3 `IDX` 对账，`calculate_dao_maximum_withdraw` 归属 `Experiment` 模块）  
> **挂钩跨接口不变量**：`INV-CHAIN-01`、`INV-CHAIN-02`、`INV-CHAIN-03`、`INV-CHAIN-04`、`INV-CHAIN-05`、`INV-CHAIN-06`、`INV-CHAIN-07`、`INV-POOL-02`、`INV-IDX-01`  
> **挂钩黄金闭环**：`E2E-01`、`E2E-03`、`E2E-04`、`E2E-05`  
> **严格溯源**：本文全部方法签名、结构体 `serde` 属性、宏层反序列化分支、错误码、CBMT 树索引与排序公式、区块奖励与 NervosDAO 精确公式、Freezer/缓存交互行为及源码行号，均直接核验自冻结源码基线与目标测试仓文件。

---

## 1. 接口契约与源码基线

### 1.1 源码与测试仓库基线

| 仓库 / 来源 | 分支 / 标签 | Commit SHA | 用途与说明 |
| --- | --- | --- | --- |
| `nervosnetwork/ckb`（公开基线） | `develop`（`v0.211.0` 主干） | `81a97850650efb68620ae9796b52d5b3c56fd60a` | 主源码核验基线（全文所有源码路径与行号均核验自该精确提交） |
| `nervosnetwork/ckb-py-integration-test`（落地仓基线） | `0.211.0`（`gpBlockchain/ckb-py-integration-test:rewrite/blackbox-v2` 起点） | `64c34a248d2e5559f2cd06260df44e1ee9725efb` | 存量测试覆盖审计（`test_cases/` 与 `framework/rpc.py`）与黄金夹具映射基线 |
| 参数反序列化依赖 | `jsonrpc-utils-macros 0.3.0` / `jsonrpc-core 18.0.0` | `Cargo.lock` 锁定版本 | 核验 `#[rpc(openrpc)]` 对含 `Option` 参数（3 接口）与无 `Option` 参数（4 接口）的宏层不对称反序列化路径（`jsonrpc-utils-macros 0.3.0 src/lib.rs:311-358`、`jsonrpc-core 18.0.0 src/types/params.rs:23-38`） |
| Merkle 树实现依赖 | `merkle-cbt 0.3.2` | `Cargo.lock:4253-4257` | 核验 `CBMT::build_merkle_proof`、`CBMT::retrieve_leaves`、`MerkleProof::root` 树索引转换、叶哈希字典序排序及 lemma 耗尽校验（`merkle-cbt 0.3.2 src/merkle_tree.rs:21-245`） |
| LRU 缓存与 HTTP Server 依赖 | `lru 0.7.8` / `axum 0.8.9` | `Cargo.lock:4184-4188` | 核验 `StoreCache` 允许 `cell_data_cache_size = 0`（`lru 0.7.8` 无 panic），以及 HTTP `DefaultBodyLimit` 2 MiB 与 TCP `LinesCodec` 2 MiB 硬编码限制（`rpc/src/server.rs:119-129,165`） |

> **注**：下文未特别标注仓库的源码路径均指 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a`。核心核验文件包括：`rpc/src/module/chain.rs`、`rpc/src/module/experiment.rs`、`rpc/src/error.rs`、`rpc/src/service_builder.rs`、`rpc/src/server.rs`、`util/jsonrpc-types/src/cell.rs`、`util/jsonrpc-types/src/blockchain.rs`、`util/jsonrpc-types/src/experiment.rs`、`util/jsonrpc-types/src/uints.rs`、`util/fixed-hash/core/src/serde.rs`、`util/types/src/core/cell.rs`、`util/types/src/core/reward.rs`、`util/types/src/core/extras.rs`、`util/types/src/core/views.rs`、`util/types/src/utilities/merkle_tree.rs`、`util/gen-types/src/extension/calc_hash.rs`、`util/gen-types/src/extension/capacity.rs`、`util/dao/src/lib.rs`、`util/dao/utils/src/lib.rs`、`util/dao/utils/src/error.rs`、`util/reward-calculator/src/lib.rs`、`util/snapshot/src/lib.rs`、`store/src/store.rs`、`store/src/cell.rs`、`store/src/transaction.rs`、`store/src/write_batch.rs`、`store/src/cache.rs`、`shared/src/shared.rs`、`tx-pool/src/service.rs`、`tx-pool/src/pool_cell.rs`、`tx-pool/src/component/pool_map.rs`、`spec/src/consensus.rs`、`util/app-config/src/configs/rpc.rs`、`util/app-config/src/legacy/store.rs`、`resource/ckb.toml`。

---

### 1.2 RPC 模块归属、开关与传输层

| 序号 | RPC 方法名 | 所属模块 (`rpc.modules`) | Trait 声明行号 | Handler 实现行号 | 是否废弃 | 默认配置 (`resource/ckb.toml:185-188`) |
| :-: | --- | :---: | --- | --- | :---: | :---: |
| 1 | `get_live_cell` | **`Chain`** | `rpc/src/module/chain.rs:838-844` | `chain.rs:1825-1843` | 否 | 启用 |
| 2 | `get_transaction_proof` | **`Chain`** | `rpc/src/module/chain.rs:1060-1065` | `chain.rs:1917-1937` | 否 | 启用 |
| 3 | `verify_transaction_proof` | **`Chain`** | `rpc/src/module/chain.rs:1106-1107` | `chain.rs:1939-1992` | 否 | 启用 |
| 4 | `get_transaction_and_witness_proof` | **`Chain`** | `rpc/src/module/chain.rs:1152-1157` | `chain.rs:1994-2016` | 否 | 启用 |
| 5 | `verify_transaction_and_witness_proof` | **`Chain`** | `rpc/src/module/chain.rs:1203-1207` | `chain.rs:2018-2118` | 否 | 启用 |
| 6 | `get_block_economic_state` | **`Chain`** | `rpc/src/module/chain.rs:1019-1020` | `chain.rs:1849-1915` | 否 | 启用 |
| 7 | `calculate_dao_maximum_withdraw` | **`Experiment`** | `rpc/src/module/experiment.rs:160-165` | `experiment.rs:235-299` | 否 | 启用 |

- **双模块独立开关语义**：
  - 前 6 个接口挂载于 `ServiceBuilder::enable_chain`（`rpc/src/service_builder.rs:56-59`）；第 7 个 `calculate_dao_maximum_withdraw` 独立挂载于 `ServiceBuilder::enable_experiment`（`service_builder.rs:121-130`）。
  - 禁用 `"Chain"` 或 `"Experiment"` 时，`ServiceBuilder::update_disabled_methods`（`service_builder.rs:289-303`）会以恒返错误的同步回调替换对应方法，**在任何入参反序列化之前短路返回 `-4`（`RPCError::RPCModuleIsDisabled`，`rpc/src/error.rs:51,249-263`）**，消息分别为：
    - Chain：`"RPCModuleIsDisabled: This RPC method is in the module \`Chain\`. Please modify \`rpc.modules\` in ckb.toml and restart the ckb node to enable it."`
    - Experiment：`"RPCModuleIsDisabled: This RPC method is in the module \`Experiment\`. Please modify \`rpc.modules\` in ckb.toml and restart the ckb node to enable it."`
  - **注意跨模块隔离**：禁用 `"Experiment"` 不影响前 6 个 `Chain` 接口，反之禁用 `"Chain"` 也不影响 `calculate_dao_maximum_withdraw`。
- **废弃开关（`rpc.enable_deprecated_rpc`）**：7 个接口均不带 `"deprecated."` 前缀（`service_builder.rs:25,272-286`），**均不受 `-2` 影响**（注意 `Experiment` 模块同级的 `dry_run_transaction` 已标注 `#[deprecated(since = "0.105.1")]`，但 `calculate_dao_maximum_withdraw` 未废弃）。
- **传输层与体长/批次限制**：
  - 支持 HTTP `POST /`（任意路径 `/{*path}`，`GET` 返回 `405`）、可选 WebSocket（`rpc.ws_listen_address`）及行分隔 TCP（`rpc.tcp_listen_address`）。
  - HTTP 请求体实际受 `axum 0.8.9` 默认 `DefaultBodyLimit` **2 MiB** 限制（返 `413 Payload Too Large`，`rpc.max_request_body_size` 未挂载至 Axum 路由）；TCP 单行硬编码 `LinesCodec::new_with_max_length(2 * 1024 * 1024)` **2 MiB**（`rpc/src/server.rs:119-129,165`）；Batch 长度超过 `rpc.rpc_batch_limit` 返 `-32602`（`server.rs:274-282`）。

---

### 1.3 七接口底层完整调用链

```text
HTTP / WS / TCP 请求
  │
  ▼ (1) 传输与 JSON-RPC 2.0 帧解析: rpc/src/server.rs:119-129,165,218-298
  │     - HTTP body > 2 MiB -> 413 Payload Too Large；TCP 行 > 2 MiB -> 行解码断连
  │     - 畸形 JSON / 非 UTF-8 / 非法标量 params -> -32700 Parse error；标量 params → -32600 Invalid request
  │     - Batch 项数 > rpc_batch_limit -> -32602 ("batch size is too large, expect it less than: <limit>")
  │
  ▼ (2) 模块开关与 #[rpc(openrpc)] 两类参数反序列化 (service_builder.rs:289-303; jsonrpc-utils-macros 0.3.0 lib.rs:311-358):
  │     - 模块未启用 -> 短路返 -4 RPCModuleIsDisabled（早于参数解析！）
  │     ┌── [宏路径 A: 含 Option 参数, optional_params > 0] (lib.rs:323-353)
  │     │     • get_live_cell(OutPoint, bool, Option<bool>)
  │     │     • get_transaction_proof(Vec<H256>, Option<H256>)
  │     │     • get_transaction_and_witness_proof(Vec<H256>, Option<H256>)
  │     │     -> Params::Map 返 -32602 ("Invalid params: invalid type map, expect an array or null")
  │     │     -> 字段错返 -32602 ("Invalid parameter for `<name>`: ...")
  │     │     -> **多余尾部位置参数（第 4+ / 第 3+ 参）被静默忽略！**
  │     └── [宏路径 B: 无 Option 参数, optional_params == 0] (lib.rs:356-358 -> params.parse())
  │           • verify_transaction_proof(TransactionProof)               -> 严格 1-tuple
  │           • verify_transaction_and_witness_proof(TxAndWitnessProof)  -> 严格 1-tuple
  │           • get_block_economic_state(H256)                           -> 严格 1-tuple
  │           • calculate_dao_maximum_withdraw(OutPoint, Kind)           -> 严格 2-tuple
  │           -> **严格校验参数数组长度，多余位置参数与 Params::Map 均返 -32602！**
  │           -> **结构体 deny_unknown_fields 不对称**：OutPoint 有 deny_unknown_fields，Transaction*Proof/MerkleProof 无！
  │
  ▼ (3) 业务执行分流（4 条核心数据通路）:
  │
  ├── [通路 1] get_live_cell (chain.rs:1825-1843)
  │     ├── include_tx_pool = false / null / 省略:
  │     │     • shared.snapshot().cell(&out_point, with_data) (util/snapshot/src/lib.rs:231-244)
  │     │     • snapshot.get_cell(&op) -> 读 COLUMN_CELL (无缓存); 未命中 -> CellStatus::Unknown
  │     │     • 命中且 with_data=true -> snapshot.get_cell_data(&op) (store/src/store.rs:360-386):
  │     │         - 先查 StoreCache::cell_data (LRU, 容量 store.cell_data_cache_size, 默认 128)
  │     │         - 未命中读 COLUMN_CELL_DATA (空 data 存 &[], 解为 (Bytes::new(), Byte32::zero()))
  │     │         - 回填 LRU；返回 Live(cell_meta) (transaction_info.block_hash 非空)
  │     │     • 命中且 with_data=false -> mem_cell_data = None -> JSON cell.data = null, block_hash 仍非空
  │     └── include_tx_pool = true:
  │           • tx_pool_controller.get_live_cell(op, with_data) -> Message::GetLiveCell (tx-pool/src/service.rs:1115-1131)
  │           • 持有 tx_pool.read(), 取 tx_pool.snapshot() (非最新主链 snapshot 时可能瞬时滞后)
  │           • 构造 PoolCell::new(&tx_pool.pool_map, false) (仅看 Pending/Gap/Proposed, 不看 orphan/verify_queue)
  │           • OverlayCellProvider::new(&pool_cell, snapshot).cell(&op, false):
  │               - 若 pool_map.edges.get_input_ref(op).is_some() -> PoolCell 返 Dead -> service.rs:1129 折叠为 Unknown!
  │               - 若 pool_map.get_output_with_data(op) 命中 -> CellMetaBuilder::from_cell_output (cell.rs:89-97):
  │                   **直接写入 mem_cell_data & mem_cell_data_hash (忽略 with_data=false!)**; transaction_info=None -> block_hash=null!
  │               - 否则回落 snapshot.cell(&op, false): 若 Live 且 with_data=true -> snapshot.get_cell_data(&op) 补加载 data
  │           • 通道失败 -> -1 CKBInternalError；结果经 From<CellStatus> for CellWithStatus (cell.rs:142-160) 序列化
  │
  ├── [通路 2] 4 个 Merkle Proof 接口 (chain.rs:1917-2118, 2329-2387; merkle-cbt 0.3.2 merkle_tree.rs:21-245)
  │     ├── get_transaction_proof / get_transaction_and_witness_proof:
  │     │     • get_tx_indices(tx_hashes, block_hash) (chain.rs:2329-2387):
  │     │         1. tx_hashes.is_empty() -> -32602 "InvalidParams: Empty transaction hashes"
  │     │         2. 逐项查 snapshot.get_transaction_info(&h) (仅规范链 COLUMN_TRANSACTION_INFO):
  │     │            - None -> -32602 "InvalidParams: Transaction 0x... not yet in block"
  │     │            - 跨块 -> -32602 "InvalidParams: Not all transactions found in retrieved block"
  │     │            - 重复 index -> -32602 "InvalidParams: Duplicated tx_hash 0x..."
  │     │         3. 若指定 block_hash != retrieved_block_hash -> -32602 "InvalidParams: Not all transactions found in specified block"
  │     │         4. snapshot.get_block(&retrieved_block_hash) (支持 Freezer 回读!) -> 缺块返 -201 ChainIndexIsInconsistent
  │     │     • CBMT::build_merkle_proof (tree_idx = N - 1 + tx_idx; **indices 按叶哈希字典序排序!** merkle_tree.rs:58)
  │     │         - get_transaction_proof: 返回 {block_hash, witnesses_root=block.calc_witnesses_root(), proof(tx_hashes)}
  │     │         - get_transaction_and_witness_proof: 返回 {block_hash, transactions_proof(tx_hashes), witnesses_proof(tx_witness_hashes)}
  │     └── verify_transaction_proof / verify_transaction_and_witness_proof:
  │           • snapshot.get_block(&tx_proof.block_hash) (**不校验 is_main_chain!** 支持 Freezer) -> None 返 -32602 "Cannot find block 0x..."
  │           • 校验 indices 非空、<= block.transactions().len()、无重复 (双 proof 另校验 tx_set == witness_set 集合相等)
  │           • CBMT::retrieve_leaves (校验每 idx ∈ [N-1, 2N-1)) + merkle_proof.root (要求全 lemma/叶耗尽)
  │           • 校验 block.transactions_root() == merkle_root(&[raw_tx_root, witnesses_root_or_proof_root])
  │           • 成功返 Vec<H256> (顺序跟随 proof.indices 即 tx_hash 升序)；任何失败均返 -32602 (绝不返 [] 或 false)
  │
  ├── [通路 3] get_block_economic_state (chain.rs:1849-1915; reward-calculator/src/lib.rs:63-295)
  │     • snapshot.get_block_number(&block_hash) (查 COLUMN_INDEX, 仅规范链!) -> None 返 Ok(None) (JSON null)
  │     • delay_length = consensus.finalization_delay_length() = proposal_window.farthest + 1 (consensus.rs:612-613)
  │     • finalized_at_number = block_number + delay_length
  │     • if block_number == 0 || snapshot.tip_number() < finalized_at_number -> 返 Ok(None) (JSON null)
  │     • 查 finalized_at = get_block_hash(finalized_at_number), epoch_ext -> issuance.{primary, secondary}, block_ext -> Σtxs_fees
  │     • RewardCalculator::block_reward_for_target(&header) -> block_reward_internal(&target, &finalization_parent):
  │         - 调 store.get_cellbase(&target.hash()).expect("target cellbase exist") (**无 Freezer 回退, 冻结块会 Panic!**)
  │         - 算 committed = Σ(fee - floor(fee * proposer_ratio)), proposal = Σ(earliest proposer floor(fee * proposer_ratio))
  │         - 算 primary = epoch_ext.block_reward(N), secondary = floor(g2 * parent_u / parent_c)
  │     • 任一前置查库返回 None 或 RewardCalculator 返回 Err -> Ok(None) (JSON null)
  │
  └── [通路 4] calculate_dao_maximum_withdraw (experiment.rs:235-299; util/dao/src/lib.rs:127-161)
        • 不查 live cell, 不查 DAO type script! 仅查历史规范链交易 snapshot.get_transaction (支持 Freezer 回读)
        ├── WithdrawingHeaderHash(h):
        │     • 查 out_point.tx_hash 及 out_point.index 对应 output & output_data -> 缺/越界返 -32602 "InvalidParams: invalid out_point"
        │     • data_loader.get_header(h) 查 COLUMN_BLOCK_HEADER (**不校验 is_main_chain!**) -> None 返 -5 DaoError::InvalidHeader
        └── WithdrawingOutPoint(w_op):
              • 仅查 out_point.tx_hash 取 deposit_header_hash (**完全忽略 out_point.index!**) -> 缺返 -32602 "invalid out_point"
              • 查 w_op.tx_hash 及 w_op.index 取 withdrawing_header_hash、output & output_data -> 缺/越界返 -32602 "invalid withdrawing_out_point"
        • DaoCalculator::calculate_maximum_withdraw:
              - deposit_header.number() >= withdrawing_header.number() -> -5 DaoError::InvalidOutPoint
              - occupied = output.occupied_capacity(Capacity::bytes(data.len()))
              - counted = output.capacity - occupied
              - withdraw_counted = u64::try_from(u128(counted) * u128(withdrawing_ar) / u128(deposit_ar))
              - result = withdraw_counted + occupied (任何溢出统一映射为 -5 DaoError::Overflow, 而非文档所写 -1!)
```

---

### 1.4 七接口完整入参契约

```rust
// rpc/src/module/chain.rs:838-844, 1019-1020, 1060-1065, 1106-1107, 1152-1157, 1203-1207
fn get_live_cell(&self, out_point: OutPoint, with_data: bool, include_tx_pool: Option<bool>) -> Result<CellWithStatus>;
fn get_block_economic_state(&self, block_hash: H256) -> Result<Option<BlockEconomicState>>;
fn get_transaction_proof(&self, tx_hashes: Vec<H256>, block_hash: Option<H256>) -> Result<TransactionProof>;
fn verify_transaction_proof(&self, tx_proof: TransactionProof) -> Result<Vec<H256>>;
fn get_transaction_and_witness_proof(&self, tx_hashes: Vec<H256>, block_hash: Option<H256>) -> Result<TransactionAndWitnessProof>;
fn verify_transaction_and_witness_proof(&self, tx_proof: TransactionAndWitnessProof) -> Result<Vec<H256>>;

// rpc/src/module/experiment.rs:160-165
fn calculate_dao_maximum_withdraw(&self, out_point: OutPoint, kind: DaoWithdrawingCalculationKind) -> Result<Capacity>;
```

| 接口 | 位置 | 参数名 | Rust / JSON 类型 | 必填 | 默认值 | 宏分支 & 关键校验规则（源码依据） |
| --- | :-: | --- | --- | :-: | --- | --- |
| `get_live_cell` | 0 | `out_point` | `OutPoint` (`{tx_hash: H256, index: Uint32}`) | **必填** | 无 | 宏路径 A（含 `Option`）：**静默忽略第 4+ 参**；`OutPoint` 带 `#[serde(deny_unknown_fields)]`（`blockchain.rs:222`） |
| `get_live_cell` | 1 | `with_data` | `bool` | **必填** | 无 | 非 `Option<bool>`，省略或传 `null` 均报 `-32602` |
| `get_live_cell` | 2 | `include_tx_pool` | `Option<bool>` | 可选 | `false` (`chain.rs:1831`) | 省略或 `null` 等价 `false`；`true` 经 `TxPoolController::get_live_cell` 查询 |
| `get_transaction_proof` | 0 | `tx_hashes` | `Vec<H256>` | **必填** | 无 | 宏路径 A（含 `Option`）：**静默忽略第 3+ 参**；空数组 `[]`、重复、跨块、未上链均报业务 `-32602` |
| `get_transaction_proof` | 1 | `block_hash` | `Option<H256>` | 可选 | `None` | 省略或 `null` 自动由 `tx_hashes[0]` 定位块；非 `None` 时校验等于检索块哈希 |
| `verify_transaction_proof` | 0 | `tx_proof` | `TransactionProof` (`{block_hash, witnesses_root, proof: {indices, lemmas}}`) | **必填** | 无 | 宏路径 B（严格 1-tuple）：**拒绝多余第 2 参**；结构体**无** `deny_unknown_fields`（`blockchain.rs:1357,1381`） |
| `get_transaction_and_witness_proof` | 0 | `tx_hashes` | `Vec<H256>` | **必填** | 无 | 宏路径 A（含 `Option`）：与 `get_transaction_proof` 共用 `get_tx_indices`，**静默忽略第 3+ 参** |
| `get_transaction_and_witness_proof` | 1 | `block_hash` | `Option<H256>` | 可选 | `None` | 与 `get_transaction_proof` 一致 |
| `verify_transaction_and_witness_proof` | 0 | `tx_proof` | `TransactionAndWitnessProof` (`{block_hash, transactions_proof, witnesses_proof}`) | **必填** | 无 | 宏路径 B（严格 1-tuple）：**拒绝多余第 2 参**；结构体**无** `deny_unknown_fields`（`blockchain.rs:1368,1381`） |
| `get_block_economic_state` | 0 | `block_hash` | `H256` | **必填** | 无 | 宏路径 B（严格 1-tuple）：**拒绝多余第 2 参**与 `Params::Map` |
| `calculate_dao_maximum_withdraw` | 0 | `out_point` | `OutPoint` | **必填** | 无 | 宏路径 B（严格 2-tuple）：**拒绝多余第 3 参**；`OutPoint` 带 `#[serde(deny_unknown_fields)]` |
| `calculate_dao_maximum_withdraw` | 1 | `kind` | `DaoWithdrawingCalculationKind`（`#[serde(untagged)]`：`H256` \| `OutPoint`） | **必填** | 无 | `util/jsonrpc-types/src/experiment.rs:18-25`：字符串解析为 `WithdrawingHeaderHash(H256)`，对象解析为 `WithdrawingOutPoint(OutPoint)`；均不匹配报 `-32602` |

---

### 1.5 七接口完整出参 Schema

#### 1.5.1 `get_live_cell` 出参：`CellWithStatus`（`util/jsonrpc-types/src/cell.rs:46-160`，全字段无 `skip_serializing_if`，恒定输出 3 键）

| 字段路径 | Rust 类型 | JSON 类型 | 可空性 | 精确语义与源码依据 |
| --- | --- | --- | :---: | --- |
| `status` | `String` | `string` | 不可空 | 实际仅返回 **`"live"`** 或 **`"unknown"`**；源码虽在 `cell.rs:152` 保留 `CellStatus::Dead => "dead"`，但 `Snapshot::cell`（`snapshot/src/lib.rs:241`）与 `TxPoolService::get_live_cell`（`service.rs:1129`）均不向外返回 `CellStatus::Dead` |
| `cell` | `Option<CellInfo>` | `object \| null` | 可空 | `status == "live"` 时非空（精确 2 键 `output`/`data`）；`status == "unknown"` 时为 `null` |
| `cell.output` | `CellOutput` | `object` | 随 `cell` | 精确 3 键：`capacity` (`Uint64`)、`lock` (`{code_hash, hash_type, args}`)、`type` (`Script \| null`) |
| `cell.data` | `Option<CellData>` | `object \| null` | 可空 | 已确认 Cell：`with_data=true` 时为 `{content: JsonBytes, hash: H256}`，`with_data=false` 时为 `null`；**池内未确认 Cell（`include_tx_pool=true`）：无论 `with_data` 为 `true` 或 `false`，均非空返回 `{content, hash}`**（`pool_cell.rs:24`、`cell.rs:89-97`）！空 data `"0x"` 时 `hash == "0x00..00"`（`calc_hash.rs:64-70`、`store.rs:375`） |
| `block_hash` | `Option<H256>` | `string \| null` | 可空 | 已确认 live cell：创建该 Cell 的主链区块哈希（`cell.rs:146-150`，`with_data=false` 时依然返回，不随链前进改变）；池内未确认 live cell：`null`（`transaction_info = None`）；`unknown`：`null` |

#### 1.5.2 4 个 Merkle Proof 接口出参（`util/jsonrpc-types/src/blockchain.rs:1356-1401`，均无 `skip_serializing_if`）

| 接口 | 返回类型 | 字段路径 | Rust 类型 | 精确语义与源码依据 |
| --- | --- | --- | --- | --- |
| `get_transaction_proof` | `TransactionProof`（精确 3 键） | `block_hash`<br>`witnesses_root`<br>`proof.indices`<br>`proof.lemmas` | `H256`<br>`H256`<br>`Vec<Uint32>`<br>`Vec<H256>` | 所在规范链块哈希；全块 `tx_witness_hashes` 的 CBMT 根（`views.rs:775-777`）；CBMT 树节点索引 `N - 1 + tx_idx`（**按 `tx_hash` 字典序升序排列！** `merkle_tree.rs:58`）；路径兄弟哈希数组（空块/全块证明为 `[]`） |
| `get_transaction_and_witness_proof` | `TransactionAndWitnessProof`（精确 3 键） | `block_hash`<br>`transactions_proof.{indices, lemmas}`<br>`witnesses_proof.{indices, lemmas}` | `H256`<br>`MerkleProof`<br>`MerkleProof` | 所在规范链块哈希；`tx_hashes` CBMT 证明（按 `tx_hash` 升序）；`tx_witness_hashes` CBMT 证明（按 `tx_witness_hash` 升序，**与 `transactions_proof.indices` 同集但可异序**） |
| `verify_transaction_proof` | `Vec<H256>` | 顶层数组 | `Vec<H256>` | 通过验签时返回被证明的规范链交易哈希数组（顺序严格按 `proof.indices` 对应叶顺序，即 `tx_hash` 升序）；无效证明一律返 `-32602`，绝不返 `[]` 或 `false` |
| `verify_transaction_and_witness_proof` | `Vec<H256>` | 顶层数组 | `Vec<H256>` | 通过验签时返回被证明的规范链交易哈希数组（顺序按 `transactions_proof.indices`，即 `tx_hash` 升序）；无效证明一律返 `-32602` |

#### 1.5.3 `get_block_economic_state` 出参：`Option<BlockEconomicState>`（`util/jsonrpc-types/src/blockchain.rs:1251-1353`）

- 未上链 / 侧链 / 创世块 `#0` / 未 finalized（`tip < N + proposal_window.farthest + 1`）时返回 JSON `null`。
- 已 finalized 时返回非空对象（顶层精确 4 键，嵌套 `issuance` 2 键、`miner_reward` 4 键，全非空）：

| 字段路径 | Rust 类型 | 独立数学公式与源码依据 |
| --- | --- | --- |
| `issuance.primary` | `Capacity` (`Uint64`) | `epoch_ext.block_reward(N) = base_block_reward + (1 if (N - epoch.start_number) < remainder_reward else 0)`（`extras.rs:254-264`） |
| `issuance.secondary` | `Capacity` (`Uint64`) | `epoch_ext.secondary_block_issuance(N, secondary_epoch_reward) = floor(E2 / L) + (1 if (N - start) < (E2 % L) else 0)`（`extras.rs:277-297`） |
| `miner_reward.primary` | `Capacity` (`Uint64`) | 恒等于 `issuance.primary`（`dao/src/lib.rs:174-183`） |
| `miner_reward.secondary` | `Capacity` (`Uint64`) | `floor(issuance.secondary * parent_u / parent_c)`，其中 `parent_c`/`parent_u` 来自 `extract_dao_data(header[N-1].dao)`（`dao/src/lib.rs:186-208`） |
| `miner_reward.committed` | `Capacity` (`Uint64`) | `Σ_{tx ∈ block[N][1..]} (fee(tx) - floor(fee(tx) * proposer_ratio))`（默认 `proposer_ratio = 2/5`，逐笔先扣 40% 再累加，`reward-calculator/src/lib.rs:135-156`） |
| `miner_reward.proposal` | `Capacity` (`Uint64`) | `Σ_{tx} floor(fee(tx) * proposer_ratio)`，遍历在 `[N + closest, N + farthest]` 区间提交且**最早**活跃提案位于块 `N`（含其 uncles）的交易（`reward-calculator/src/lib.rs:173-272`） |
| `txs_fee` | `Capacity` (`Uint64`) | `Σ_{tx ∈ block[N][1..]} fee(tx)`（`chain.rs:1890-1901`） |
| `finalized_at` | `H256` | 高度为 `N + proposal_window.farthest + 1` 的规范链区块哈希（该块 cellbase 输出即发派 `miner_reward` 之和，`chain.rs:1859-1870`） |

#### 1.5.4 `calculate_dao_maximum_withdraw` 出参：`Capacity`（`Uint64`，`rpc/src/module/experiment.rs:165`）

- 顶层返回单个 `0x` 前缀全小写无冗余前导零 hex 字符串（单位 Shannon）。
- 精确独立公式（`util/dao/src/lib.rs:146-160`、`util/gen-types/src/extension/capacity.rs:14-41`）：
  - `occupied = (8 + (33 + len(lock.args)) + (33 + len(type.args) if type else 0) + len(output_data)) * 10^8`
  - `counted = output.capacity - occupied`
  - `result = occupied + floor(counted * ar(withdrawing_header) / ar(deposit_header))`（`u128` 中间乘除，整数向下取整）

---

## 2. 入参逐字段边界分析表

> 共 **30 个** 原子测试点（`CPD-IN-01` ~ `CPD-IN-30`）：协议层共用 2 点、`get_live_cell` 7 点、`get_transaction*_proof` 7 点、`verify_transaction*_proof` 7 点、`get_block_economic_state` 2 点、`calculate_dao_maximum_withdraw` 5 点。严格套用 CKB 7 类通用类型边界字典、单错隔离原则与校验优先级哨兵。

### 2.1 JSON-RPC 协议层共用边界（2 点：`CPD-IN-01` ~ `CPD-IN-02`）

| 测试点 ID | 目标层级 / 接口 | 输入构造（HTTP body / JSON-RPC 帧） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CPD-IN-01` | JSON-RPC 协议层（7 接口共用） | 畸形 JSON body（如截断 `{"jsonrpc":"2.0","method":"get_live_cell",`）及非 UTF-8 原始字节流 `b"\xff\xfe"` | 帧解析异常 | HTTP 200 JSON-RPC 错误，code `-32700`（`Parse error`，`rpc/src/server.rs:231-255`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_01_malformed_json_and_utf8` → `assert_jsonrpc_error(-32700)` |
| `CPD-IN-02` | JSON-RPC 协议层（7 接口共用） | `"params"` 为非法标量类型（`123` / `"abc"` / `true`） | 请求对象无效 | JSON 合法但请求无效，返回 `-32600`（`Invalid request`），区别于畸形 JSON 的 `-32700` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_02_scalar_params_rejected` → `assert_jsonrpc_error(-32600)` |

### 2.2 `get_live_cell(out_point, with_data, include_tx_pool)` 入参边界（7 点：`CPD-IN-03` ~ `CPD-IN-09`）

| 测试点 ID | 目标字段 | 输入构造（JSON-RPC `params`） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CPD-IN-03` | `out_point` + `with_data` + `include_tx_pool` | (a) 省略第 3 参 `[op, true]`、`[op, true, null]`、`[op, true, false]`、`[op, true, true]`；<br>(b) `tx_hash` 全大写/混合大小写 hex；<br>(c) `index` 取 `"0x0"`、大写 `"0xA"`、上边界 `"0xffffffff"` (`u32::MAX`) | 合法缺省与大小写/边界等价类 | (a) 省略 / `null` / `false` 三者等价（`include_tx_pool.unwrap_or_default() == false`，`chain.rs:1831`）；<br>(b) 大小写输入命中同一 live cell 且响应 `block_hash`/`hash` 规范全小写；<br>(c) `"0xffffffff"` 合法通过反序列化，查无输出返 `{cell: null, status: "unknown", block_hash: null}` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_03_get_live_cell_valid_defaults_case_and_max_index` → `r_max == {'cell': None, 'status': 'unknown', 'block_hash': None}` |
| `CPD-IN-04` | 缺必填参数 (`out_point` / `with_data`) | (a) 省略 `params` / `params: null` / `params: []`；<br>(b) 仅传 1 参 `[op]`；<br>(c) `with_data` 显式传 `null`：`[op, null]` 与 `[op, null, true]` | 必填参缺失与 `null` 拒收 | code `-32602`：<br>(a) `"Invalid parameter for \`out_point\`: ..."`；<br>(b)(c) `"Invalid parameter for \`with_data\`: ..."`（`with_data: bool` 非 `Option<bool>`，`chain.rs:842`、`jsonrpc-utils-macros 0.3.0 lib.rs:334-348`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_04_get_live_cell_missing_required_params` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-05` | `out_point` (`Struct`) | (a) 缺 `tx_hash` 或缺 `index` 或 `{}`；<br>(b) **附加未知字段 `{"tx_hash": H, "index": "0x0", "extra": 1}`**；<br>(c) 非对象类型（`null` / `[]` / `""` / `0`） | `Struct` 缺键与 `deny_unknown_fields` | code `-32602`，message 含 `"Invalid parameter for \`out_point\`"`；(b) 命中 `#[serde(deny_unknown_fields)]`（`blockchain.rs:222`），报 `"unknown field \`extra\`"` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_05_get_live_cell_out_point_struct_boundaries` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-06` | `out_point.tx_hash` (`H256`) | 缺 `0x`、大写 `"0X"`、仅 `"0x"`、空串 `""`、长度 `64±1`（63/65）与 `64±2`（62/66）、含非 hex（`'g'`/空格/`'-'`/非 ASCII）、前后空白（`" 0x..."`/`"0x...\n"`）、10KB 超长串 `"0x"+"a"*10240`、非 string（`null`/`0`/`true`/`{}`/`[]`） | `H256` 全套非法边界与抗 DoS | 均报 code `-32602`，message 含 `"Invalid parameter for \`out_point\`"` 及 `fixed-hash` 精确错误（`invalid format` / `invalid length` / `invalid hex bytes` / `invalid type`，`util/fixed-hash/core/src/serde.rs:42-58`）；10KB 串 O(1) 拒收 | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_06_get_live_cell_out_point_tx_hash_invalid` `[len_62_hex]` `[len_63_hex]` `[len_65_hex]` `[len_66_hex]` `[missing_0x_prefix]` `[uppercase_0X_prefix]` `[only_0x]` `[empty_string]` `[leading_whitespace]` `[trailing_whitespace]` `[oversized_10kb]` `[non_hex_char]` `[non_ascii_char]` `[wrong_type_int]` `[wrong_type_bool]` `[wrong_type_list]` `[wrong_type_dict]` `[wrong_type_null]` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-07` | `out_point.index` (`Uint32`) | (a) `u32::MAX + 1`（`"0x100000000"`）；冗余前导零（`"0x00"`, `"0x01"`）；缺 `0x`（`"0"`）；大写 `"0X1"`；仅 `"0x"` / `""`；负号（`"-0x1"`, `"0x-1"`）；非 hex（`"0xg"`）；裸数字 `0` / `null`；<br>(b) **正号陷阱 `"0x+1"` 与 `"0x+0"`** | `Uint32` 全套非法边界 + Rust `from_str_radix` 正号陷阱 | (a) 均报 code `-32602`（`without \`0x\` prefix` / `with redundant leading zeros` / `number too large` / `invalid digit`，`uints.rs:60-79`）；<br>(b) **锁定源码实态**：`u32::from_str_radix("+1", 16)` 在 Rust 标准库返回 `Ok(1)`（`uints.rs:68,76` 未过滤 `'+'`），故 `"0x+1"` / `"0x+0"` 通过反序列化等价于 `"0x1"` / `"0x0"` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_07_get_live_cell_out_point_index_invalid_and_plus_sign` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-08` | `with_data` & `include_tx_pool` (`bool` / `Option<bool>`) | (a) `with_data` 传 `"true"` / `"false"` / `0` / `1` / `{}` / `[]`；<br>(b) `include_tx_pool` 传 `"true"` / `0` / `1` / `""` / `{}` / `[]` | 布尔类型非法输入 | code `-32602`，message 含 `"Invalid parameter for \`with_data\`: invalid type:"` 或 `"Invalid parameter for \`include_tx_pool\`: invalid type:"` 与 `"expected a boolean"` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_08_get_live_cell_bool_type_boundaries` `[str_true-true]` `[str_false-false]` `[int_zero-0]` `[int_one-1]` `[empty_list-bad_bool4]` `[empty_dict-bad_bool5]` `[empty_string-]` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-09` | `Params::Map` vs 多余第 4+ 位置参数 | (a) `params: {"out_point": op, "with_data": true}` 与 `params: {}`；<br>(b) **`params: [op, true, false, "extra", 123]`** 与 `[op, true, null, "extra"]` | 命名参数拒收 vs 宏路径 A 宽容哨兵 | (a) code `-32602`，message 精确为 `"Invalid params: invalid type map, expect an array or null"`（`lib.rs:329`）；<br>(b) **成功返回**且等价于前 3 参（因存在 `Option<bool>` 走 `optional_params > 0` 分支，静默忽略第 4+ 位置参数，`lib.rs:323-353`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_09_get_live_cell_params_map_vs_extra_trailing_args` → `assert_jsonrpc_error(-32602)` |

### 2.3 `get_transaction_proof` & `get_transaction_and_witness_proof` 入参边界（7 点：`CPD-IN-10` ~ `CPD-IN-16`）

| 测试点 ID | 目标字段 / 维度 | 输入构造（两接口逐一覆盖） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CPD-IN-10` | `block_hash` (`Option<H256>`) 合法等价类 | (a) 省略第 2 参 `[[tx_hash]]`；<br>(b) 显式 `null` `[[tx_hash], null]`；<br>(c) 显式主链块哈希 `[[tx_hash], block_hash]`（含 `tx_hash` 与 `block_hash` 大写/混合 hex） | 合法缺省与大小写等价类 | 3 种形态均成功返回且响应逐字段完全一致（`chain.rs:2367-2373`），响应内全部哈希规范全小写 | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_10_get_proofs_block_hash_default_and_case_equivalence` → `assert_transaction_proof_schema` |
| `CPD-IN-11` | 缺必填参 / `Params::Map` / 多余第 3+ 参 | (a) 省略 `params` / `params: null` / `params: []`；<br>(b) `params: {"tx_hashes": [h]}` 与 `{}`；<br>(c) **`params: [[h], null, "extra"]` 与 `[[h], block_hash, 999]`** | 宏路径 A 边界与宽容哨兵 | (a) code `-32602` (`"Invalid parameter for \`tx_hashes\`"`)；<br>(b) code `-32602` (`"Invalid params: invalid type map, expect an array or null"`)；<br>(c) **成功返回**（因 `block_hash: Option<H256>` 使宏静默忽略第 3+ 位置参数） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_11_get_proofs_missing_map_and_extra_trailing_arg` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-12` | `tx_hashes` 空数组 | `params: [[]]` 与 `params: [[], "<VALID_BLOCK_HASH>"]` | 业务禁止空数组 | 均命中 `if tx_hashes.is_empty()`（`chain.rs:2334-2336`）-> code `-32602`，message 精确为 **`"InvalidParams: Empty transaction hashes"`**（早于 `block_hash` 存在性检查） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_12_get_proofs_empty_tx_hashes_rejected` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-13` | `tx_hashes` 重复哈希 | `params: [[h1, h1]]` 与 `[[h1, h2, h1]]`（同块合法交易） | 业务禁止重复元素 | 命中 `!tx_indices.insert(tx_info.index as u32)`（`chain.rs:2352-2356`）-> code `-32602`，message 精确为 **`"InvalidParams: Duplicated tx_hash 0x<h1_lower>"`** | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_13_get_proofs_duplicated_tx_hash_rejected` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-14` | `tx_hashes` 跨块混杂 & 未上链/侧链/不存在哈希 | (a) `[h_block1, h_block2]`（两笔已确认但在不同块）；<br>(b) `[h_pending]`、`[h_proposed]`、`[h_rejected]`、`[h_sidechain_only]`、`[0x00..00]`、`[0xff..ff]`；<br>(c) `[h_committed, h_pending]`（合法混未上链） | 业务语义域负向边界 | (a) code `-32602`，message 精确为 **`"InvalidParams: Not all transactions found in retrieved block"`**（`chain.rs:2346-2350`）；<br>(b)(c) code `-32602`，message 精确为 **`"InvalidParams: Transaction 0x<hex> not yet in block"`**（`chain.rs:2358-2362`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_14_get_proofs_cross_block_and_uncommitted_rejected` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-15` | `block_hash` 不匹配 & 多错优先级哨兵 | (a) 合法已确认 `[h_block1]` 配另一主链块哈希 `block2_hash`、侧链块哈希 `fork_hash`、或不存在哈希 `0x00..00` / `0xff..ff`；<br>(b) **优先级哨兵**：`[[], "0x00..00"]`、`[[h_unknown], "0x00..00"]`、`[[h1, h1], block2_hash]`、`[[h_b1, h_b2], block1_hash]` | `block_hash` 语义错与 `get_tx_indices` 严格校验优先级 | (a) code `-32602`，message 精确为 **`"InvalidParams: Not all transactions found in specified block"`**（`chain.rs:2367-2373`）；<br>(b) 严格按源码顺序触发：**空数组 > 逐项未上链/跨块/重复 > `block_hash` 不匹配**（`chain.rs:2334-2373`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_15_get_proofs_block_hash_mismatch_and_priority` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-16` | `tx_hashes` 与 `block_hash` 类型/格式畸形 | (a) `tx_hashes` 非数组（传 `"0x..."` / `null` / `{}` / `123`）；<br>(b) `tx_hashes` 内任一元素为非法 `H256`（缺 `0x`/长度 `64±1`/非 hex/空白/10KB 超长串/非 string）；<br>(c) `block_hash` 为非法 `H256` 或非 string（`123`/`{}`/`[]`） | 容器类型与嵌套 `H256` 畸形 | code `-32602`，message 含 `"Invalid parameter for \`tx_hashes\`"` 或 `"Invalid parameter for \`block_hash\`"`（先校验 `tx_hashes` 再校验 `block_hash`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_16_get_proofs_malformed_types_and_h256` → `assert_jsonrpc_error(-32602)` |

### 2.4 `verify_transaction_proof` & `verify_transaction_and_witness_proof` 入参边界（7 点：`CPD-IN-17` ~ `CPD-IN-23`）

| 测试点 ID | 目标字段 / 维度 | 输入构造（两接口逐一覆盖） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CPD-IN-17` | 严格 1-tuple 校验 | 省略 `params`、`params: null`、`params: []`、`params: {}`、`params: {"tx_proof": proof}`、**多余第 2 参 `[proof, "extra"]` 与 `[proof, null]`** | 宏路径 B 严格元组拒收（与 `get_*_proof` 形成对称对照） | 均返 code `-32602`，message 含 `"Invalid params:"` 与 `"expected a tuple of size 1."`（无 `Option` 参数，走 `params.parse()`，`lib.rs:356-358`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_17_verify_proofs_strict_one_tuple` → `_assert_strict_one_tuple` |
| `CPD-IN-18` | 结构体缺必填键 vs 未知额外字段宽容 | (a) 分别缺失 `block_hash` / `witnesses_root` / `proof` / `transactions_proof` / `witnesses_proof` / `indices` / `lemmas`；<br>(b) **在合法 `tx_proof` 顶层与嵌套 `MerkleProof` 对象内注入未知字段 `{"extra_field": 123}`** | 缺键拒收 vs 无 `deny_unknown_fields` 宽容锁定 | (a) code `-32602` (`"missing field \`...\`"`)；<br>(b) **验证通过并正常返回 `Vec<H256>`**（`TransactionProof`、`TransactionAndWitnessProof`、`MerkleProof` 均未标注 `#[serde(deny_unknown_fields)]`，`blockchain.rs:1357,1368,1381`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_18_verify_proofs_missing_keys_vs_unknown_fields_allowed` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-19` | 嵌套字段类型/格式畸形 | `block_hash`/`witnesses_root`/`lemmas[i]` 传非法 `H256`（缺 `0x`/长度 63/非 hex/10KB 串/`null`）；`indices[i]` 传非法 `Uint32`（`"0x100000000"`/`"0x00"`/`"0x01"`/裸数字 `0`/`null`）；`indices` 或 `lemmas` 传非数组；**合法大小写 hex `H256`/`Uint32`** | 嵌套 `H256`/`Uint32` 反序列化边界 | 非法输入均报 `-32602`；大写/混合 hex 的合法 proof 正常验签通过且返回全小写 `Vec<H256>` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_19_verify_proofs_nested_malformed_and_case_insensitivity` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-20` | `block_hash` 不存在 | 构造格式合法的 proof，将 `block_hash` 设为不存在哈希（随机、`0x00..00`、`0xff..ff`） | 查无此块业务边界 | 命中 `snapshot.get_block(&block_hash) == None`（`chain.rs:1942-1946, 2023-2027`）-> code `-32602`，message 精确为 **`"InvalidParams: Cannot find block 0x<hash_lower>"`**（早于 `indices` 校验） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_20_verify_proofs_unknown_block_hash` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-21` | `indices` 业务非法（空 / 重复 / 超长 / 越界） | 对含 `N` 笔交易的合法块 proof，单错篡改 `proof.indices`（以及 `transactions_proof.indices` / `witnesses_proof.indices`）：<br>(a) 空数组 `[]`；<br>(b) 重复索引 `[idx, idx]`；<br>(c) 超长 `[0x0, ..., hex(N)]`（`len == N + 1`）；<br>(d) 越界叶索引：内部节点 `< N - 1`（如 `N >= 2` 时传 `["0x0"]`）或上越界 `>= 2N - 1`（如 `[hex(2*N - 1)]`、`["0xffffffff"]`） | CBMT 索引集合法性边界 | (a)(b)(c) 报 code `-32602`：**`"InvalidParams: Invalid transaction proof indices"`** 或 **`"InvalidParams: Invalid witness proof indices"`**（`chain.rs:1957-1964, 2043-2061`）；<br>(d) 通过长度/去重检查后在 `CBMT::retrieve_leaves`（`merkle_tree.rs:229-244`）返回 `None` -> 报 code `-32602`：**`"InvalidParams: Invalid transaction proof"`** 或 **`"InvalidParams: Invalid transaction_and_witness proof"`** | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_21_verify_proofs_invalid_indices_boundaries` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-22` | `verify_transaction_and_witness_proof` 双索引集不匹配 & 优先级哨兵 | (a) `transactions_proof.indices` 与 `witnesses_proof.indices` 集合不等（同长不同值 `[idx_a]` vs `[idx_b]`，或不等长 `[idx_a]` vs `[idx_a, idx_b]`）；<br>(b) **同集异序合法对照**：当 `N >= 2` 且两叶有效证明中 `tx_hash` 与 `witness_hash` 序相反时，确认 `tx_indices != witness_indices`（列表序不同但集合相同）仍合法通过；<br>(c) **优先级哨兵**：`tx_indices=[]` + `witness_indices=[]` -> 优先报 `"Invalid transaction proof indices"`；`tx_indices` 合法 + `witness_indices` 重复 -> 报 `"Invalid witness proof indices"` | 双树索引一致性与校验次序 | (a) code `-32602`，message 精确为 **`"InvalidParams: Transaction proof indices do not match witness proof indices"`**（`chain.rs:2063-2072`）；<br>(b) 合法通过；<br>(c) 严格按 `block存在 > tx_indices > witness_indices > tx_set == witness_set > CBMT验签` 顺序报错 | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_22_verify_tx_and_witness_proof_indices_mismatch_and_order` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-23` | 密码学内容篡改全集（`lemmas` / `witnesses_root` / `indices` 换序 / 跨块） | 在有效 proof 上分别单错篡改：<br>(a) 翻转 `lemmas[0]` 1 比特；<br>(b) 删除 1 个 lemma 或尾部追加 1 个多余 lemma（`merkle_tree.rs:121` 校验 `lemmas_iter.next().is_none()`）；<br>(c) 多交易 proof 中互换 `proof.indices` 两项顺序（破坏 `leaves.sort()` 与 `indices` 的配对关系，`merkle_tree.rs:104-112`）；<br>(d) `verify_transaction_proof` 篡改 `witnesses_root`（如置 `0x00..00` 或翻转 1 bit）；<br>(e) `verify_transaction_and_witness_proof` 仅篡改 `witnesses_proof.lemmas` 而保留正确 `transactions_proof`；<br>(f) 将块 A 的 proof 的 `block_hash` 改为另一已存在块 B | 密码学完整性与抗伪造边界 | **全部 6 类篡改均必须返回 code `-32602`**（`"InvalidParams: Invalid transaction proof"` / `"InvalidParams: Invalid transaction_and_witness proof"`，`chain.rs:1990, 2115`），**绝不返回空数组 `[]` 或 `false`** | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_23_verify_proofs_cryptographic_tampering` → `assert_jsonrpc_error(-32602)` |

### 2.5 `get_block_economic_state(block_hash)` 入参边界（2 点：`CPD-IN-24` ~ `CPD-IN-25`）

| 测试点 ID | 目标字段 / 层级 | 输入构造（JSON-RPC `params`） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CPD-IN-24` | 严格 1-tuple 校验 | 省略 `params`、`params: null`、`params: []`、`params: {}`、`params: {"block_hash": h}`、**多余第 2 参 `[h, "extra"]` 与 `[h, null]`** | 宏路径 B 严格 1-tuple 拒收 | code `-32602`，message 含 `"Invalid params:"` 与 `"expected a tuple of size 1."`（`lib.rs:356-358`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_24_get_block_economic_state_strict_one_tuple` → `_assert_strict_one_tuple` |
| `CPD-IN-25` | `block_hash` (`H256`) 合法与全套非法边界 | (a) 合法：已 finalized 块哈希的全大写/混合大小写、全零 `0x00..00`、全 F `0xff..ff`；<br>(b) 非法：缺 `0x`、大写 `"0X"`、仅 `"0x"`、`""`、长度 `64±1,2`、非 hex、前后空白、10KB 超长串、非 string（`null`/`0`/`true`/`{}`/`[]`） | `H256` 通用类型边界字典全套 | (a) 大小写输入与小写返回完全一致的 `BlockEconomicState`（`finalized_at` 规范全小写）；全零/全 F 返回 `null`；<br>(b) 全部非法输入返回 code `-32602` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_25_get_block_economic_state_h256_boundaries` → `assert_jsonrpc_error(-32602)` |

### 2.6 `calculate_dao_maximum_withdraw(out_point, kind)` 入参边界（5 点：`CPD-IN-26` ~ `CPD-IN-30`）

| 测试点 ID | 目标字段 / 维度 | 输入构造（JSON-RPC `params`） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CPD-IN-26` | 严格 2-tuple 校验 | 省略 `params`、`params: null`、`params: []`、仅 1 参 `[op]`、**多余第 3 参 `[op, kind, "extra"]` 与 `[op, kind, null]`**、`params: {"out_point": op, "kind": kind}`、`params: {}` | 宏路径 B 严格 2-tuple 拒收 | code `-32602`，message 含 `"Invalid params:"` 与 `"expected a tuple of size 2."`（`experiment.rs:161-165`、`lib.rs:356-358`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_26_calculate_dao_maximum_withdraw_strict_two_tuple` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-27` | `out_point` (`OutPoint`) 畸形 | 缺 `tx_hash` 或 `index`、**含未知字段 `{"tx_hash": h, "index": "0x0", "extra": 1}`**（`#[serde(deny_unknown_fields)]`）、非法 `H256`（含空白/10KB 串）、非法 `Uint32`（溢出/前导零/裸数字）、非对象 | `OutPoint` 反序列化边界 | code `-32602`，message 含 `"Invalid params:"`（未知字段报 `"unknown field \`extra\`"`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_27_calculate_dao_maximum_withdraw_out_point_malformed` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-28` | `kind` (`#[serde(untagged)] DaoWithdrawingCalculationKind`) 双变体合法与不匹配畸形 | (a) 合法变体 1：`H256` 字符串（小写/大写/混合）；<br>(b) 合法变体 2：`OutPoint` 对象 `{"tx_hash": ..., "index": ...}`（含大小写）；<br>(c) 非法不匹配：畸形 hex 串（长度 63 / 缺 `0x` / 10KB 串）、畸形 `OutPoint`（缺键 / **含未知字段** / 非法 `index`）、错误 JSON 类型（`null` / `0` / `true` / `[]`） | Untagged 枚举双变体与错误消息锁定 | (a)(b) 正常解析进入对应分支；<br>(c) 均报 code `-32602`，message 精确为 **`"Invalid params: data did not match any variant of untagged enum DaoWithdrawingCalculationKind"`**（`util/jsonrpc-types/src/experiment.rs:18-25`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_28_calculate_dao_maximum_withdraw_kind_variants` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-29` | `out_point` & `withdrawing_out_point` 链上解析边界（**含 `out_point.index` 忽略不对称实态！**） | (a) `out_point.tx_hash` 不存在 / 仅在池中未确认 / 侧链独有（分别配 `WithdrawingHeaderHash` 与 `WithdrawingOutPoint`）；<br>(b) `out_point.tx_hash` 为已确认交易，但 **`out_point.index` 越界（如 `outputs.len()` 与 `"0xffffffff"`）**：分别配 `WithdrawingHeaderHash` 与 `WithdrawingOutPoint`；<br>(c) `WithdrawingOutPoint` 中 `withdrawing_out_point.tx_hash` 不存在/未确认 或 `withdrawing_out_point.index` 越界 | 链上查库边界与双变体源码不对称哨兵 | (a) 两变体均报 code `-32602`，message **`"InvalidParams: invalid out_point"`**（`experiment.rs:249, 272`）；<br>(b) **`WithdrawingHeaderHash` 报 `-32602` (`"invalid out_point"`，`experiment.rs:250-257`)，但 `WithdrawingOutPoint` 竟然成功返回（因 `experiment.rs:270-272` 仅取 `deposit_header_hash`，完全不校验 `out_point.index`！）**；<br>(c) 报 code `-32602`，message **`"InvalidParams: invalid withdrawing_out_point"`**（`experiment.rs:277, 282, 286`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_29_calculate_dao_out_point_resolution_and_index_asymmetry` → `assert_jsonrpc_error(-32602)` |
| `CPD-IN-30` | `DaoCalculator` 业务错误码全集（**含文档 `-1` vs 源码 `-5` 纠偏**） | (a) `WithdrawingHeaderHash` 为不存在的块哈希（随机 / `0x00..00` / `0xff..ff`）；<br>(b) 同块（`deposit_number == withdrawing_number`）与高度倒置（`deposit_number > withdrawing_number`，含 `withdrawing = genesis #0`），分别覆盖 `WithdrawingHeaderHash` 与 `WithdrawingOutPoint`；<br>(c) 溢出路径（构造特殊测试链/或单元等价校验使 `output.capacity < occupied_capacity` 或 `u128 -> u64` / `safe_add` 溢出） | `DaoError` 业务错误码精确映射 | (a) code **`-5`**（`RPCError::DaoError`），message **`"DaoError: InvalidHeader"`**，`data: "InvalidHeader"`（`dao/src/lib.rs:138-141`、`experiment.rs:266`）；<br>(b) code **`-5`**，message **`"DaoError: InvalidOutPoint"`**，`data: "InvalidOutPoint"`（`dao/src/lib.rs:142-144`、`experiment.rs:266,295`）；<br>(c) 源码统一经 `RPCError::custom_with_error(RPCError::DaoError, err)` 映射为 code **`-5`**（`"DaoError: Overflow"`），**而非文档 `experiment.rs:130` 声称的 `-1` (`CKBInternalError`)** | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_in_30_calculate_dao_error_code_minus_5_mapping` → `assert_jsonrpc_error(-5)` |

---

## 3. 出参逐字段状态分析表与三维真值矩阵

### 3.1 核心状态真值矩阵

#### 3.1.1 `get_live_cell` 三维真值矩阵（9 类 Cell 状态 × `with_data` × `include_tx_pool`）

| 序号 | Cell 真实状态 | `with_data=false`<br>`include_tx_pool=false/null` | `with_data=true`<br>`include_tx_pool=false/null` | `with_data=false`<br>`include_tx_pool=true` | `with_data=true`<br>`include_tx_pool=true` |
| :-: | --- | --- | --- | --- | --- |
| **L1** | **已确认未消费 Live Cell（含空 data `"0x"`）** | `status="live"`, `cell.data=null`, `block_hash=B_create` | `status="live"`, `cell.data={content:"0x", hash:"0x00..00"}`, `block_hash=B_create` | `status="live"`, `cell.data=null`, `block_hash=B_create` | `status="live"`, `cell.data={content:"0x", hash:"0x00..00"}`, `block_hash=B_create` |
| **L2** | **已确认未消费 Live Cell（非空 data，含创世/cellbase/普通输出）** | `status="live"`, `cell.data=null`, `block_hash=B_create` | `status="live"`, `cell.data={content:D, hash:blake2b(D)}`, `block_hash=B_create` | `status="live"`, `cell.data=null`, `block_hash=B_create` | `status="live"`, `cell.data={content:D, hash:blake2b(D)}`, `block_hash=B_create` |
| **L3** | **池内未确认新输出（`Pending` / `Gap` / `Proposed`，含空/非空 data）** | `status="unknown"`, `cell=null`, `block_hash=null` | `status="unknown"`, `cell=null`, `block_hash=null` | **`status="live"`, `cell.data={content, hash}`（非 `null`！`PoolCell` 忽略 `with_data=false`！）**, `block_hash=null` | `status="live"`, `cell.data={content, hash}`, `block_hash=null` |
| **L4** | **已确认输出，但正被池内交易（`Pending`/`Gap`/`Proposed`）消费** | `status="live"`, `cell.data=null`, `block_hash=B_create` | `status="live"`, `cell.data={content, hash}`, `block_hash=B_create` | `status="unknown"`, `cell=null`, `block_hash=null`（`PoolCell::Dead` 折叠为 `Unknown`） | `status="unknown"`, `cell=null`, `block_hash=null` |
| **L5** | **池内父交易输出，同时已被池内子交易消费** | `status="unknown"`, `cell=null`, `block_hash=null` | `status="unknown"`, `cell=null`, `block_hash=null` | `status="unknown"`, `cell=null`, `block_hash=null` | `status="unknown"`, `cell=null`, `block_hash=null` |
| **L6** | **已确认消费的死 Cell（Dead）** | `status="unknown"`, `cell=null`, `block_hash=null` | `status="unknown"`, `cell=null`, `block_hash=null` | `status="unknown"`, `cell=null`, `block_hash=null` | `status="unknown"`, `cell=null`, `block_hash=null` |
| **L7** | **`orphan` 孤儿池 / `verify_queue` 交易的新输出** | `status="unknown"`, `cell=null`, `block_hash=null` | `status="unknown"`, `cell=null`, `block_hash=null` | `status="unknown"`, `cell=null`, `block_hash=null`（`PoolCell` 不看 `orphan`/`verify_queue`） | `status="unknown"`, `cell=null`, `block_hash=null` |
| **L8** | **已确认输出，仅被 `orphan` 孤儿交易作为输入引用** | `status="live"`, `cell.data=null`, `block_hash=B_create` | `status="live"`, `cell.data={content, hash}`, `block_hash=B_create` | `status="live"`, `cell.data=null`, `block_hash=B_create`（`orphan` 不写入 `pool_map.edges`） | `status="live"`, `cell.data={content, hash}`, `block_hash=B_create` |
| **L9** | **越界 `index` / 侧链独有输出 / 未知 `tx_hash`** | `status="unknown"`, `cell=null`, `block_hash=null` | `status="unknown"`, `cell=null`, `block_hash=null` | `status="unknown"`, `cell=null`, `block_hash=null` | `status="unknown"`, `cell=null`, `block_hash=null` |

#### 3.1.2 4 个 Merkle Proof 接口全状态真值矩阵

| 序号 | 区块 / 交易状态 | `get_transaction_proof` | `get_transaction_and_witness_proof` | `verify_transaction_proof` | `verify_transaction_and_witness_proof` |
| :-: | --- | --- | --- | --- | --- |
| **P1** | **空块（仅 cellbase，`N=1`）** | `indices=["0x0"]`, `lemmas=[]`, `witnesses_root=w0` | `tx_proof={indices:["0x0"], lemmas:[]}`, `w_proof={indices:["0x0"], lemmas:[]}` | `[tx0_hash]` | `[tx0_hash]` |
| **P2** | **创世块（`#0`，多笔系统 tx）** | 正常生成，树索引 `N-1+i`，`lemmas` 非空（部分子集） | 正常生成双 proof | 返回 `tx_hash` 升序数组 | 返回 `tx_hash` 升序数组 |
| **P3** | **多交易规范链块（部分 / 全块 / 乱序入参）** | `indices` 按 `tx_hash` 升序；全块证明 `lemmas=[]` | `tx_proof.indices` 按 `tx_hash` 升序，`w_proof.indices` 按 `witness_hash` 升序（可异序！） | 返回 `tx_hash` 升序数组 | 返回 `tx_hash` 升序数组 |
| **P4** | **池内交易 / 侧链独有交易 / 未知交易** | `-32602` (`"Transaction 0x... not yet in block"`) | `-32602` (`"Transaction 0x... not yet in block"`) | 若持旧 proof 对应**仍存于 DB 的分叉块**：CKB 0.211.0 返回 `-32602`（`Cannot find block ... on the main chain`） | 同左：滞留 DB 的分叉块旧 proof 在 0.211.0 被拒绝 |
| **P5** | **被 `truncate` 删除的块 / 不存在块** | `-32602` (`"Transaction 0x... not yet in block"`) | `-32602` (`"Transaction 0x... not yet in block"`) | `-32602` (`"Cannot find block 0x..."`) | `-32602` (`"Cannot find block 0x..."`) |
| **P6** | **Freezer 冻结块（`1 <= N < freezer.number()`）** | 经 `snapshot.get_block` 回读 Freezer 正常返回 | 经 `snapshot.get_block` 回读 Freezer 正常返回 | 经 `snapshot.get_block` 回读 Freezer 正常验签 | 经 `snapshot.get_block` 回读 Freezer 正常验签 |

#### 3.1.3 `get_block_economic_state` 与 `calculate_dao_maximum_withdraw` 状态真值矩阵

| 序号 | 链上 / Cell 状态 | `get_block_economic_state(block_hash)` | `calculate_dao_maximum_withdraw(out_point, WithdrawingHeaderHash)` | `calculate_dao_maximum_withdraw(out_point, WithdrawingOutPoint)` |
| :-: | --- | --- | --- | --- |
| **E1** | **创世块 `#0`（及其内系统 Cell）** | 恒返回 **`null`**（`chain.rs:1861`） | 作为 `out_point`（`deposit=#0`）配合 `withdrawing >= #1` **成功计算**；作为 `withdrawing_header_hash=#0` 报 **`-5 InvalidOutPoint`** | 作为 `out_point` 配合 `w_op`（`>= #1`）**成功计算**；`w_op` 在 `#0` 报 **`-5 InvalidOutPoint`** |
| **E2** | **未 finalized 规范链块（`1 <= N` 且 `tip <= N + farthest`）** | 返回 **`null`**（`chain.rs:1861`） | 若 `deposit_N < N`，正常返回精确 `Capacity`（**不要求块已 finalized**） | 正常返回精确 `Capacity` |
| **E3** | **已 finalized 规范链块（`tip >= N + farthest + 1`）** | 返回完整 4 键对象，`finalized_at == hash(N + farthest + 1)` | 正常返回精确 `Capacity`（按 `out_point` 自身 output/data 算 `occupied`） | 正常返回精确 `Capacity`（按 `withdrawing_out_point` 的 output/data 算 `occupied`，**且不检 `out_point.index`**） |
| **E4** | **非 DAO Cell / 已消费死 Cell（规范链）** | 不适用 | **均成功计算**（不校验 DAO type script，也不要求 live！） | **均成功计算**（同左） |
| **E5** | **侧链 / 分叉块（仍留在 DB `COLUMN_BLOCK_HEADER`）** | 返回 **`null`**（`COLUMN_INDEX` 不含侧链） | 作 `out_point` 报 `-32602`；**作 `withdrawing_header_hash`（高度 `> deposit_N`）竟然成功返回！**（无 `is_main_chain` 检查） | 作 `out_point` 或 `w_op` 均报 `-32602`（查 `COLUMN_TRANSACTION_INFO`） |
| **E6** | **Freezer 冻结块（`store.freezer_enable = true`）** | **【源码缺陷】`get_cellbase` 无 Freezer 回退 -> `.expect("target cellbase exist")` Panic！** | `get_transaction_with_info` 有 Freezer 回退 -> 正常返回 | `get_transaction_with_info` 有 Freezer 回退 -> 正常返回 |

---

### 3.2 跨接口一致性 Oracle 清单（挂钩 `INV-CHAIN-01..07`、`INV-POOL-02`、`INV-IDX-01`）

> 在域 1 同点多视图对账器（`ChainDomainReconciler`）中，扩展挂钩已有 `INV-CHAIN-01..03`、`INV-POOL-02`、`INV-IDX-01`，并定义本分析卡专属 4 条域 1 核心不变量 `INV-CHAIN-04` ~ `INV-CHAIN-07`：

| 不变量 ID | 对账维度 | 参与 RPC 接口 | 必须成立的精确数学与状态不变量 |
| --- | --- | --- | --- |
| **`INV-CHAIN-04`** | LiveCell 四视图一致律与 `block_hash` 不变性 | `get_live_cell` × `get_transaction` × `get_raw_tx_pool(true)` × `get_cells` (`INV-IDX-01`) | 1. 已确认未消费输出 `op`：`get_live_cell(op, true, false)` 返回 `status="live"`, `block_hash == get_transaction(op.tx_hash).tx_status.block_hash`，`cell.output == tx.outputs[idx]`，`cell.data.content == tx.outputs_data[idx]`，`cell.data.hash == (0x00..00 if content=="0x" else blake2b_256(content))`；<br>2. 池内输出 `op`（`op.tx_hash ∈ verbose.pending ∪ verbose.proposed` 且未被池内子交易消费）：`include_tx_pool=false` 恒返 `unknown`，`include_tx_pool=true` 恒返 `live`、`block_hash=null`（且 `with_data=false` 亦返 `cell.data`）；被池内交易消费的父输出在 `include_tx_pool=true` 恒返 `unknown`；<br>3. 规范链任意时刻，已确认 `get_live_cell == live` 的集合与同步追平后的 `get_cells`（`INV-IDX-01`）一致 |
| **`INV-CHAIN-05`** | Merkle Proof 与区块根密码学重构律 | `get_transaction_proof` × `verify_transaction_proof` × `get_transaction_and_witness_proof` × `verify_transaction_and_witness_proof` × `get_block` | 1. 对任意规范链块 `B`（含 `N` 笔交易）及非空去重子集 `S`：<br>   • `tx_proof.proof == tx_w_proof.transactions_proof`（逐字段相等）；<br>   • `tx_proof.witnesses_root == CBMT_root(tx_witness_hashes(B))`；<br>   • `CBMT_root([reconstruct_root(tx_proof.proof, tx_hashes(S)), tx_proof.witnesses_root]) == B.header.transactions_root`；<br>   • `CBMT_root([reconstruct_root(tx_w_proof.transactions_proof, tx_hashes(S)), reconstruct_root(tx_w_proof.witnesses_proof, witness_hashes(S))]) == B.header.transactions_root`；<br>2. `verify_transaction_proof(tx_proof) == verify_transaction_and_witness_proof(tx_w_proof) == sorted(S)`（按 `tx_hash` 字典序升序）；<br>3. 每个 `idx ∈ proof.indices` 满足 `idx == N - 1 + tx_index_in_block` |
| **`INV-CHAIN-06`** | 经济状态与 Cellbase 奖励逐 Shannon 守恒律 | `get_block_economic_state` × `get_block` × `get_block_by_number` × `get_epoch_by_number` × `get_consensus` | 1. `delay = consensus.tx_proposal_window.farthest + 1`；块 `N >= 1` 仅当 `tip >= N + delay` 时非空，且 `finalized_at == get_block_hash(N + delay)`；<br>2. `issuance.primary == miner_reward.primary == epoch_ext.block_reward(N)`；`issuance.secondary == epoch_ext.secondary_block_issuance(N)`；`miner_reward.secondary == floor(issuance.secondary * parent_u / parent_c)`；<br>3. `txs_fee == Σ fee_i`，`miner_reward.committed == Σ (fee_i - floor(fee_i * proposer_ratio))`，`miner_reward.proposal == Σ_{earliest_proposed_in_N} floor(fee_j * proposer_ratio)`；<br>4. **Cellbase 精确守恒**：`get_block(finalized_at).transactions[0].outputs[0].capacity == miner_reward.primary + miner_reward.secondary + miner_reward.committed + miner_reward.proposal` |
| **`INV-CHAIN-07`** | NervosDAO 最大提现额独立 AR 公式与链上 Phase 2 一致律 | `calculate_dao_maximum_withdraw` × `get_header` × `get_transaction` × `send_transaction` | 1. 记 `ar(H) = u64_le(H.dao[8..16])`，`occupied = (8 + lock_bytes + type_bytes + len(data)) * 10^8`：`calculate_dao_maximum_withdraw == occupied + floor((capacity - occupied) * ar(H_w) / ar(H_d))`（逐 Shannon 精确相等）；<br>2. 对真实 DAO 存款（Phase 1 输出与存款输出占容相同）：`WithdrawingHeaderHash(H_w) == WithdrawingOutPoint(phase1_op)`；<br>3. 链上 Phase 2 提现交易中，允许最大提现额精确为该返回值 `M`：`output <= M - fee` 成功上链，超 `M` 1 Shannon 即被 DAO 合约与 `DaoCalculator` 拒收 |

---

### 3.3 出参逐字段原子测试点表

> 共 **26 个** 原子测试点（`CPD-OUT-01` ~ `CPD-OUT-26`）：`get_live_cell` 8 点、4 个 Merkle Proof 接口 8 点、`get_block_economic_state` 5 点、`calculate_dao_maximum_withdraw` 5 点。

#### 3.3.1 `get_live_cell` 出参原子点（8 点：`CPD-OUT-01` ~ `CPD-OUT-08`）

| 测试点 ID | 目标字段 / 行为 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `CPD-OUT-01` | `CellWithStatus` Schema 完整性、线编码与永不返 `"dead"` | 在已确认 live、池内 live、已消费 dead、未知 4 态下检查原始 JSON 响应 | 顶层恒定精确 3 键 `{"cell", "status", "block_hash"}`（无漏键）；`live` 时 `cell` 精确 2 键 `{"output", "data"}`，`output` 精确 3 键 `{"capacity", "lock", "type"}`，`data` 非空时精确 2 键 `{"content", "hash"}`；所有 `H256`/`Uint64`/`JsonBytes` 全小写规范 hex；`status` 永不出现 `"dead"` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `unk == {'cell': None, 'status': 'unknown', 'block_hash': None}` |
| `CPD-OUT-02` | 已确认 Live Cell 跨 `with_data` × `include_tx_pool` 与 `block_hash` 不变性 | 选取创世块 `#0` 系统 Cell、普通块 cellbase、普通交易输出 3 类已确认未消费 Cell，分别按 `with_data ∈ {true, false}` × `include_tx_pool ∈ {省略, null, false, true}` 调用，再继续挖出新块后复查 | 全组合 `status == "live"` 且 `block_hash == 创建块哈希`（**`with_data=false` 不置空 `block_hash`**，新块挖出后 `block_hash` 仍保持创建块不变）；`with_data=false` 时 `cell.data == null`；`with_data=true` 时 `cell.data != null`（`INV-CHAIN-04`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `resp['status'] == 'live' and resp['block_hash'] == exp_blk` + `(resp['cell']['data'] is not None) is with_data` |
| `CPD-OUT-03` | 空数据 Cell (`"0x"`) vs 非空数据 Cell 的 `cell.data.{content, hash}` Oracle | 构造同交易内 2 个输出：输出 0 `data = "0x"`（空），输出 1 `data = "0x01020304deadbeef"`（8B 非空）；分别在池内（`include_tx_pool=true`）与已确认态查询 `with_data=true` | 输出 0：`content == "0x"`，**`hash == "0x0000000000000000000000000000000000000000000000000000000000000000"`**（`Byte32::zero()`，绝非 `blake2b_256(b"")`！`calc_hash.rs:65-66`、`store.rs:375`）；<br>输出 1：`content == "0x01020304deadbeef"`，`hash == blake2b_256(bytes)` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `client.get_live_cell_with_include_tx_pool('0x0', split_hash, True, False)['cell']['data'] == {'content': '0x', 'hash': ZERO_H256}` |
| `CPD-OUT-04` | **池内未确认新输出（`Pending`/`Gap`/`Proposed`）× `with_data=false` 实态锁定** | 提交含非空 data 输出的交易 `T`，在 `Pending`、`Gap`、`Proposed` 三态下分别调用 `get_live_cell(op, true/false, false/true)` | `include_tx_pool=false/null`：三态均返 `status="unknown", cell=null, block_hash=null`；<br>`include_tx_pool=true`：三态均返 `status="live", block_hash=null`，**且即使传入 `with_data=false`，`cell.data` 依然非空返回 `{content, hash}`**（因 `PoolCell::cell` 忽略 `_eager_load` 并经 `CellMetaBuilder::from_cell_output` 预填 `mem_cell_data`，`pool_cell.rs:19-27`、`tx-pool/src/service.rs:1121-1127`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_blocks_cycles_filter_and_live_cell_pool` → `pool_nd['cell']['data'] == pool_wd['cell']['data']` |
| `CPD-OUT-05` | 被池内交易消费的已确认输出与池内父子连续消费 | (a) 已确认 Cell `C0` 被池内 `T1` 消费；<br>(b) `T1` 输出 `C1` 再被池内子交易 `T2` 消费，产出 `C2` | (a) `C0` 在 `include_tx_pool=false` 仍为 `"live"`（`block_hash=B0`），在 `include_tx_pool=true` 变为 `"unknown"`（`cell=null, block_hash=null`）；<br>(b) `C1` 在 `include_tx_pool=false/true` 均为 `"unknown"`；`C2` 在 `include_tx_pool=true` 为 `"live"`（`block_hash=null`）；若 `remove_transaction(T2)` 则 `C1` 立即恢复为 `"live"` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_live_cell_chains_and_merkle_proofs` → `c1_restored['status'] == 'live' and c1_restored['block_hash'] is None` |
| `CPD-OUT-06` | 已确认消费死 Cell、越界 `index` 与未知 `tx_hash` | 分别查询：(a) 已在链上确认消费的旧输入；(b) 存在交易但 `index == outputs.len()`、`"0xffff"`、`"0xffffffff"`；(c) 全零/全 F/随机不存在 `tx_hash` | 在 `with_data ∈ {true, false}` × `include_tx_pool ∈ {false, true}` 全 4 组合下均精确返回 `{cell: null, status: "unknown", block_hash: null}` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_live_cell_chains_and_merkle_proofs` → `_assert_live_cell_unknown_and_dao_mirror` |
| `CPD-OUT-07` | `orphan` 孤儿池与 `verify_queue` 隔离性 | 制造孤儿交易 `T_orp`（输入消费某已确认 Cell `C_live` 并引用缺失父输出，产生新输出 `C_orp_out`），确认 `tx_pool_info().orphan >= 1` | `get_live_cell(C_orp_out, true, true)` 返 `"unknown"`；`get_live_cell(C_live, true, true)` 仍返 `"live"`（证明 `PoolCell` 仅读 `pool_map`，完全不反映 `orphan` 与 `verify_queue` 状态） | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_orphan_pool_isolation_for_get_live_cell` → `orp_out['status'] == 'unknown'` |
| `CPD-OUT-08` | `CellOutput`（含 `type != null` 与 `type == null`）全字段逐字节镜像 | 对比 1 笔含 DAO `type` 脚本输出与 1 笔 `type: null` 找零输出的 `get_live_cell` 与 `get_transaction` 原交易输出 | `cell.output.{capacity, lock.{code_hash, hash_type, args}, type}` 与 `get_transaction.transaction.outputs[i]` 100% 逐字段相等（`INV-CHAIN-04`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_live_cell_chains_and_merkle_proofs` → `dao_tx_resp['transaction']['outputs'][0]['type'] is not None` + `dao_tx_resp['transaction']['outputs'][1]['type'] is None` |

#### 3.3.2 4 个 Merkle Proof 接口出参原子点（8 点：`CPD-OUT-09` ~ `CPD-OUT-16`）

| 测试点 ID | 目标字段 / 行为 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `CPD-OUT-09` | `TransactionProof` & `TransactionAndWitnessProof` Schema 与线编码 | 检查两接口成功返回与两 `verify_*` 成功返回的原始 JSON | `TransactionProof` 精确 3 键 `{"block_hash", "witnesses_root", "proof"}`；`TransactionAndWitnessProof` 精确 3 键 `{"block_hash", "transactions_proof", "witnesses_proof"}`；`MerkleProof` 精确 2 键 `{"indices", "lemmas"}`；全部哈希 `^0x[0-9a-f]{64}$`，全部 `indices` `^0x(0|[1-9a-f][0-9a-f]*)$` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_live_cell_chains_and_merkle_proofs` → `set(tp1.keys()) == TX_PROOF_KEYS` + `set(twp1.keys()) == TX_AND_WITNESS_PROOF_KEYS` |
| `CPD-OUT-10` | 空块（仅 cellbase，`N=1`）与创世块（`#0`）证明与验签 | (a) 对仅含 1 笔 cellbase 的空块调用 4 接口；<br>(b) 对创世块 `#0` 的单笔及多笔系统交易调用 4 接口 | (a) `block_hash == 空块哈希`，`indices == ["0x0"]`，`lemmas == []`，`witnesses_root == cellbase.witness_hash`，双 `verify_*` 均返回 `[cellbase_tx_hash]`；<br>(b) 创世块全部系统交易均可正常生成并通过双 `verify_*` 验签 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_live_cell_chains_and_merkle_proofs` → `tp1['proof'] == {'indices': ['0x0'], 'lemmas': []}` |
| `CPD-OUT-11` | 多交易块单笔证明（`index = 0` cellbase / 中间 / 末笔 `N-1`） | 构造含 `N >= 5` 笔交易（cellbase + 4+ 普通 tx）的区块，分别对 `tx_index = 0, 1, 2, N-1` 调用 4 接口 | 每笔证明的 `indices == [hex(N - 1 + tx_index)]`，`lemmas` 非空且长度匹配 CBMT 树深度；双 `verify_*` 均精确返回 `[target_tx_hash]` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_live_cell_chains_and_merkle_proofs` → `asserter.assert_inv_chain_07_merkle_proofs` |
| `CPD-OUT-12` | 多交易块多笔联合证明（部分子集、全块全集、乱序入参） | 在含 `N >= 6` 笔交易的块中分别传入：(a) 2 笔相邻兄弟叶与 2 笔跨子树叶；(b) 全块全部 `N` 笔交易；(c) 逆序/乱序 `[tx_4, tx_0, tx_2]` | (a) 相邻兄弟叶合并后 `lemmas` 比单笔叠加更少；<br>(b) 全块证明 `indices.len() == N` 且 **`lemmas == []`**；<br>(c) 乱序入参生成的 proof 与正序入参生成的 proof **逐字节完全一致** | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_live_cell_chains_and_merkle_proofs` → `len(tp_all['proof']['indices']) == n_txs and tp_all['proof']['lemmas'] == []` |
| `CPD-OUT-13` | **叶哈希字典序排序与双索引序差异 Oracle** | 在含多笔带不同 witness 的交易块中，选取 `tx_hash(A) < tx_hash(B)` 但 `witness_hash(A) > witness_hash(B)` 的两笔交易（可多构造几笔确保出现逆序对），调用 `get_transaction_and_witness_proof([B, A])` 与两 `verify_*` | 1. `transactions_proof.indices` 严格按 `tx_hash` 字典序升序排列（先 A 索引后 B 索引，`merkle_tree.rs:58`）；<br>2. **`witnesses_proof.indices` 严格按 `witness_hash` 字典序升序排列（先 B 索引后 A 索引，与 `transactions_proof.indices` 同集但异序！）**；<br>3. `verify_transaction_proof` 与 `verify_transaction_and_witness_proof` 返回的 `Vec<H256>` 均按 `tx_hash` 升序为 `[tx_hash(A), tx_hash(B)]`（非入参顺序 `[B, A]`！） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_live_cell_chains_and_merkle_proofs` → `client.verify_transaction_proof(tp_inv) == [inv_a, inv_b]` |
| `CPD-OUT-14` | 独立离线 CBMT 重构与 `witnesses_root` / `transactions_root` 绑定 | 从 `get_block` 取全部交易的 `tx_hash` 与带非空 witness 的 `witness_hash`（确保 `tx_hash != witness_hash`），在测试侧用独立 Python CBMT 实现重构两棵树与证明 | 1. 离线计算的 `witnesses_root` 逐字节等于 `get_transaction_proof.witnesses_root`；<br>2. 离线计算的 `indices` 与 `lemmas` 逐字节等于两 `get_*_proof` 返回值；<br>3. `blake2b_256(raw_tx_root \|\| witnesses_root) == block.header.transactions_root`（`INV-CHAIN-05`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_live_cell_chains_and_merkle_proofs` → `tp_inv['witnesses_root'] == exp_wit_root` |
| `CPD-OUT-15` | **`verify_*` 对滞留 DB 侧链/分叉块的主链检查（CKB 0.211.0）** | 节点 A 出块 `B_old`（含独有交易 `T_a`）并先调两 `get_*_proof` 缓存 `proof_old`；随后由节点 B 更长链触发 Reorg 使 `B_old` 沦为分叉块（`get_fork_block(B_old) != null`） | Reorg 后：<br>1. `get_transaction_proof([T_a])` 与 `get_transaction_and_witness_proof([T_a])` 均报 `-32602` (`"Transaction 0x... not yet in block"`)；<br>2. `verify_transaction_proof(proof_old)` 与 `verify_transaction_and_witness_proof(w_proof_old)` 均返回 `-32602`，错误信息包含 `on the main chain`（0.211.0 经 `get_main_chain_block` 校验 `is_main_chain`） | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_dual_node_reorg_tx_migration_proofs_econ_state_and_dao_bugs` → `assert_jsonrpc_error(-32602)` |
| `CPD-OUT-16` | 显式 `block_hash` 等价性与双 `get_*_proof` 子树恒等式 | 对同一组交易分别以 `block_hash = None` 与 `block_hash = Some(B)` 调用两个 `get_*_proof` 接口 | 省略/显式 `block_hash` 响应完全相同，且 `get_transaction_proof.proof == get_transaction_and_witness_proof.transactions_proof` 逐字节相等（`INV-CHAIN-05`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_live_cell_chains_and_merkle_proofs` → `client.get_transaction_proof(shuffled_sub, env.h7_hash) == client.get_transaction_proof(ordered_sub, env.h7_hash)` |

#### 3.3.3 `get_block_economic_state` 出参原子点（5 点：`CPD-OUT-17` ~ `CPD-OUT-21`）

| 测试点 ID | 目标字段 / 行为 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `CPD-OUT-17` | 创世块 `#0` / 未知块 / 侧链块均返 `null` | 分别传入创世块 `#0` 哈希（在 `tip = 0` 与 `tip >= 20` 均测）、不存在哈希、以及分叉侧链块哈希 | 全部精确返回 JSON **`null`**（绝不返回全零对象，`chain.rs:1853-1863`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `client.get_block_economic_state(lifecycle_env.genesis_hash) is None`<br>- [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_into_view_epoch_boundary_and_econ_delay` → `client.get_block_economic_state(null_target) is None`<br>- [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase3_median_window_epochs_and_reconciler` → `client.get_block_economic_state(lifecycle_env.genesis_hash) is None` |
| `CPD-OUT-18` | `finalization_delay_length` 精确边界跃迁（`tip = N + farthest` vs `N + farthest + 1`） | 记 `delay = get_consensus().tx_proposal_window.farthest + 1`（dev 默认 `11`）；对高度 `N >= 1` 的区块，在 `tip = N`, `N + delay - 1` 与 `N + delay` 三个精确高度分别查询 | `tip <= N + delay - 1` 恒返 `null`；**`tip == N + delay` 首次返回完整 4 键对象**（`issuance` 2 键、`miner_reward` 4 键、`txs_fee`、`finalized_at`），且 `finalized_at == get_block_hash(N + delay)`（`INV-CHAIN-06`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_into_view_epoch_boundary_and_econ_delay` → `econ1 is not None and econ1['finalized_at'] == h12_hash` |
| `CPD-OUT-19` | 空块经济状态独立公式与 Cellbase 守恒（含 Epoch 余数 `+1` Shannon 分配） | 选取 Epoch 内首部块（`N - start < remainder`）与尾部块（`N - start >= remainder`）的 finalized 空块，读取 `get_epoch_by_number`、`get_header(N-1).dao`、`get_block(finalized_at)` | `txs_fee == "0x0"`，`miner_reward.committed == "0x0"`，`miner_reward.proposal == "0x0"`；`issuance.primary == miner_reward.primary == base + (1 if offset < rem else 0)`；`issuance.secondary` 精确匹配 `secondary_block_issuance`；`miner_reward.secondary == floor(issuance.secondary * parent_u / parent_c)`；`primary + secondary == finalized_at.cellbase.outputs[0].capacity` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_economic_state_and_dao_phase1_withdraw` → `econ_head['txs_fee'] == '0x0'` |
| `CPD-OUT-20` | 含交易与提案费块的 40%/60% 分配、非 5 倍数逐笔舍入、重复提案去重与 Uncle 提案 | (a) 在块 `N_p` 提案 3 笔手续费分别为 `1001`、`1002`、`1003` Shannon 的交易（并在 `N_p + 1` 重复提案其中 1 笔以测最早提案权归属），于块 `N_c`（`N_p + closest <= N_c <= N_p + farthest`）打包提交；<br>(b) 另构造 1 笔在 `N_p` 的 Uncle 块中首次提案的交易并于窗口内提交；<br>(c) 推进至两块均 finalized 后查询 `get_block_economic_state(N_p)`、`get_block_economic_state(N_p + 1)` 与 `get_block_economic_state(N_c)` | 1. 块 `N_c`：`txs_fee == Σ fee_i`，**`miner_reward.committed == Σ (fee_i - floor(fee_i * 2 / 5))`**（验证逐笔先减 40% 而非总和乘 60%！如 `1001 -> 1001 - 400 = 601`, `1002 -> 602`, `1003 -> 602`，和为 `1805` 而非 `floor(3006*3/5)=1803`！`reward-calculator/src/lib.rs:135-156`）；<br>2. 块 `N_p`：`miner_reward.proposal == Σ floor(fee_i * 2 / 5)`（含 Uncle 提案奖励，`lib.rs:288-292`）；<br>3. 块 `N_p + 1`：重复提案的交易不重复计奖（`proposal == 0`）；<br>4. 每块 `miner_reward` 4 项之和精确等于各自 `finalized_at` 块 cellbase 输出容量（`INV-CHAIN-06`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_economic_state_and_dao_phase1_withdraw` → `int(econ_h7['miner_reward']['committed'], 16) == exp_committed` |
| `CPD-OUT-21` | 跨 Epoch 切换块经济状态连续性 | 使用 `generate_epochs` 推进跨越至少 1 个完整 Epoch（Epoch 0 -> Epoch 1），验证 Epoch 0 末块与 Epoch 1 首块在 finalized 后的经济状态 | `issuance.{primary, secondary}` 与 `miner_reward.{primary, secondary}` 严格跟随各自所属 Epoch 的 `length`/`base_block_reward`/`remainder` 切换，且与各自 `finalized_at` cellbase 输出逐 Shannon 相等 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_economic_state_and_dao_phase1_withdraw` → `int(econ_h10['issuance']['primary'], 16) - int(econ_h9['issuance']['primary'], 16) == 1` |

#### 3.3.4 `calculate_dao_maximum_withdraw` 出参原子点（5 点：`CPD-OUT-22` ~ `CPD-OUT-26`）

| 测试点 ID | 目标字段 / 行为 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `CPD-OUT-22` | `WithdrawingHeaderHash`（存款阶段）与 `WithdrawingOutPoint`（Phase 1 阶段）精确公式 Oracle | 完成 1 笔标准 DAO 存款（块 `B_d`，8B `0x00..00` data）并间隔多块提交 Phase 1 提现（块 `B_w`，同 lock/type/capacity、8B `B_d.number` LE data），分别用两种 `kind` 调用 | 响应为规范 `Uint64` hex；独立按 `occupied + floor((capacity - occupied) * ar(B_w) / ar(B_d))` 算得值与 RPC 返回逐 Shannon 精确相等；因两阶段 output 占容相同，两模式返回值完全一致（`INV-CHAIN-07`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_economic_state_and_dao_phase1_withdraw` → `env.asserter.assert_inv_chain_09_dao_withdraw` |
| `CPD-OUT-23` | `WithdrawingOutPoint` 按 Phase 1 输出重算 `occupied_capacity` 的差异验证 | 构造 Phase 1 提现交易使其输出与原存款 Cell 具有不同的占容（如修改 lock `args` 长度或更换不同 `capacity`/data 长度的测试输出），分别用 `WithdrawingHeaderHash(B_w)` 与 `WithdrawingOutPoint(phase1_op)` 调用 | `WithdrawingHeaderHash` 按原存款 `out_point` 算 `occupied`；`WithdrawingOutPoint` 按 `phase1_op` 的 `output` 与 `output_data` 算 `occupied`（`experiment.rs:279-293`）；两者产生精确可算的差值且各自匹配独立公式 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_economic_state_and_dao_phase1_withdraw` → `val_hdr == val_op and val_hdr > env.dao_dep1_cell.capacity` |
| `CPD-OUT-24` | 链上 DAO Phase 2 真实提现上限闭环（`M` vs `M + 1`） | 推进过 180 Epoch 锁定期后，以 `M = calculate_dao_maximum_withdraw(deposit_op, phase1_op)` 构造两笔 Phase 2 提现交易：(a) 输出 `M - fee`；(b) 尝试提取 `M + 1`（输出总和 + fee > `M`） | (a) `send_transaction` 成功并打包上链；<br>(b) `send_transaction` / `test_tx_pool_accept` 严格拒收（验证 RPC 公式与共识层 `DaoCalculator::transaction_maximum_withdraw` 100% 同源无 1 Shannon 偏差，`INV-CHAIN-07`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase4_mutators_and_dao_phase2_withdrawal` → `_assert_dao_phase2_and_dao_field_interest` |
| `CPD-OUT-25` | **非 DAO Cell / 已消费死 Cell / 创世块 `#0` Cell 均合法计算实态** | 分别对：(a) 普通转账 Cell（`type: null`, `data: "0x"`）；(b) 已消费的死 DAO 存款 Cell（Phase 1 已上链，`get_live_cell` 为 `unknown`）；(c) 创世块 `#0` 系统 Cell 调用 `calculate_dao_maximum_withdraw` | 三类均**不报错误**，且严格按 `output.occupied_capacity` 与 `ar(B_w)/ar(B_d)` 公式返回精确 `Capacity`（证明接口不检查 DAO `type` 脚本、不检查 UTXO 存活态，且不套用 Satoshi cell 特殊 `modified_occupied_capacity`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_economic_state_and_dao_phase1_withdraw` → `asserter.assert_inv_chain_09_dao_withdraw` |
| `CPD-OUT-26` | 最小高度差 `N -> N + 1` 与 **侧链 `WithdrawingHeaderHash` 实态** | (a) `withdrawing_header` 为存款块下一块 `N + 1`（验证 `ar` 增量微小或相等时正确向下取整，`>= capacity`）；<br>(b) 双节点分叉产生高于 `deposit_N` 的侧链块 `B_fork`（仍在 `COLUMN_BLOCK_HEADER`），分别传入 `WithdrawingHeaderHash(B_fork)` 与 `WithdrawingOutPoint(fork_tx_op)` | (a) 精确匹配独立 AR 公式；<br>(b) **`WithdrawingHeaderHash(B_fork)` 实态成功返回按 `B_fork.dao` 算得的值**（违背 `experiment.rs:114-115` 注释“must be in canonical chain”，因 `DataLoaderWrapper::get_header` 不校验 `is_main_chain`！），而 `WithdrawingOutPoint(fork_tx_op)` 因查 `COLUMN_TRANSACTION_INFO` 报 `-32602` (`"invalid withdrawing_out_point"`) | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_dual_node_reorg_tx_migration_proofs_econ_state_and_dao_bugs` → `asserter_a.assert_inv_chain_09_dao_withdraw` |

---

## 4. 参数联动、尺度边界、状态流转与 `ckb.toml` 配置联动矩阵

### 4.0 参数联动邻接矩阵（`Ø / S / M / P`）与双边界碰撞表

#### 4.0.1 源码级 7 因子邻接矩阵

考察影响本组 7 个接口行为的 7 个核心因子：`RPC 模块开关 (Chain/Experiment)`、`接口入参（with_data / include_tx_pool / block_hash / kind / params形态）`、`链/UTXO 状态（创世/未finalized/已finalized/活死Cell/侧链）`、`TxPool 状态（Pending/Gap/Proposed/Orphan/VerifyQueue）`、`Reorg / Truncate 变更`、`[store] 配置（cell_data_cache_size / freezer_enable）`、`Chain Spec（proposal_window / proposer_reward_ratio）`。

| 因子 | `RPC 模块开关` | `接口入参` | `链/UTXO 状态` | `TxPool 状态` | `Reorg / Truncate` | `[store] 配置` | `Chain Spec` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **`RPC 模块开关`** | — | **`P` / `M`**（禁用 `-4` 短路全部参数校验；`Chain` 与 `Experiment` 互不遮蔽） | **`M`**（禁用短路全部查库） | **`M`**（禁用短路） | **`M`**（禁用短路） | **`Ø`**（剪枝） | **`Ø`**（剪枝） |
| **`接口入参`** | **`P` / `M`** | — | **`S` / `M`**（`with_data=false` 仅对已确认 Cell 隐藏 `data`；`kind` 决定是否校验 `out_point.index` 及是否容忍侧链 `header`） | **`S` / `M`**（`include_tx_pool=false` 完全遮蔽池内输出与池内消费；`true` 暴露池态但忽略 `with_data=false`） | **`S`**（显式 `block_hash` 在 Reorg 后触发不匹配；`verify_*` 持旧 proof 时，0.211.0 拒绝不在主链上的分叉块） | **`S`**（`with_data=true` 触发 `StoreCache::cell_data`；`with_data=false` 跳过） | **`Ø`**（入参解析与 Spec 正交，剪枝） |
| **`链/UTXO 状态`** | **`M`** | **`S` / `M`** | — | **`S`**（`OverlayCellProvider` 池态覆写链态：已确认活 Cell 被池消费变 `unknown`） | **`S`**（死 Cell 复活、经济状态退 `null`、侧链隔离） | **`S`**（已冻结块在 `get_block`/`get_tx` 回读 Freezer，**但在 `get_block_economic_state` 触发 `get_cellbase` Panic！**） | **`S`**（`proposal_window` 决定 `finalized_at` 门限；`proposer_reward_ratio` 决定 40/60 分配） |
| **`TxPool 状态`** | **`M`** | **`S` / `M`** | **`S`** | — | **`S`**（Reorg 交易回池导致死 Cell 在 `include_tx_pool=false` 复活而在 `true` 仍 `unknown`） | **`Ø`**（`PoolCell` 纯内存读取，与 `[store]` 正交，剪枝） | **`Ø`**（剪枝） |
| **`Reorg / Truncate`** | **`M`** | **`S`** | **`S`** | **`S`** | — | **`S`**（`truncate` 清 DB 但不逐项驱逐 `cell_data` LRU；验证 `COLUMN_CELL` 先行屏蔽脏缓存） | **`S`**（Reorg 改变窗口内提案命中影响 `miner_reward.proposal`） |
| **`[store] 配置`** | **`Ø`** | **`S`** | **`S`** | **`Ø`** | **`S`** | — | **`Ø`**（剪枝） |
| **`Chain Spec`** | **`Ø`** | **`Ø`** | **`S`** | **`Ø`** | **`S`** | **`Ø`** | — |

#### 4.0.2 剪枝结论与 `S / M / P` 双边界碰撞清单（`COL-01` ~ `COL-08`）

- **安全剪枝结论**：`RPC 模块开关 × [store] 配置 / Chain Spec`、`接口入参 × Chain Spec`、`TxPool 状态 × [store] 配置 / Chain Spec`、`[store] 配置 × Chain Spec` 均为 `Ø`，无需交叉乘积。
- **定向双边界碰撞表**：

| 碰撞编号 | 关系类型 | 双边界碰撞组合 | 源码依据与预期真值 | 落地关联测试点 |
| --- | --- | --- | --- | --- |
| `COL-01` | `P` + `M` | `rpc.modules` 移除 `"Chain"`（保留 `"Experiment"`）× 6 个 Chain 接口传**非法参数** + `calculate_dao_maximum_withdraw` 传合法参数；以及反向移除 `"Experiment"` | `service_builder.rs:289-303` 在参数反序列化前短路：被禁用模块接口无论入参是否合法均返 **`-4`**，未禁用模块接口正常工作 | `CPD-CFG-01`、`CPD-CFG-02` |
| `COL-02` | `P`（宏与 `serde` 双重不对称） | 含 `Option` 三接口传多余尾参 vs 无 `Option` 四接口传多余尾参；`OutPoint` 加未知字段 vs `Transaction*Proof` 加未知字段 | `get_live_cell` / `get_transaction*_proof` **静默忽略多余尾参**；`verify_*` / `get_block_economic_state` / `calculate_dao_maximum_withdraw` **严格拒收 `-32602`**；`OutPoint` 拒收未知字段，而 `Transaction*Proof`/`MerkleProof` **静默忽略未知字段** | `CPD-IN-05`、`09`、`11`、`17`、`18`、`24`、`26`、`27` |
| `COL-03` | `S` + `M` | 池内未确认非空 data 输出 × `get_live_cell(op, with_data=false, include_tx_pool=true)` | `PoolCell::cell` 忽略 `_eager_load=false`，**`cell.data` 依然非空返回 `{content, hash}`**，而 `block_hash == null`（与已确认 Cell `with_data=false => cell.data=null, block_hash!=null` 形成双重反转！） | `CPD-OUT-02`、`CPD-OUT-04` |
| `COL-04` | `S` + `M` | 越界 `out_point.index = "0xffffffff"`（已确认 `tx_hash`）× `calculate_dao_maximum_withdraw` 的两种 `kind` | `WithdrawingHeaderHash` 报 `-32602` (`"invalid out_point"`)；**`WithdrawingOutPoint` 跳过 `out_point.index` 校验直接成功返回！**（`experiment.rs:250-257 vs 270-272`） | `CPD-IN-29` |
| `COL-05` | `S` | 侧链/分叉块 `B_fork`（仍在 DB）× 4 个跨接口查询：`get_transaction*_proof` / `verify_transaction*_proof` / `get_block_economic_state` / `calculate_dao_maximum_withdraw(WithdrawingHeaderHash)` | `get_transaction*_proof` 报 `-32602`、`get_block_economic_state` 返 `null`；**`verify_*_proof(old_proof)` 在 0.211.0 因块不在主链返回 `-32602`；`calculate_dao_maximum_withdraw(..., B_fork)` 仍因缺少 `is_main_chain` 检查而成功返回！** | `CPD-OUT-15`、`CPD-OUT-17`、`CPD-OUT-26`、`CPD-ST-02`、`CPD-ST-04` |
| `COL-06` | `S` | Reorg 回滚块 `B_old`（其内交易 `T` 消费 `C_old` 产出 `C_new`）且 `T` 自动回池 × `get_live_cell(C_old / C_new, true, false/true)` | Reorg 后 `C_old` 在 `include_tx_pool=false` 复活为 `live(block=B_origin)`，**但在 `include_tx_pool=true` 因 `T` 回池仍表现为 `unknown`**；`C_new` 在 `false` 为 `unknown`，在 `true` 为 `live(block_hash=null)` | `CPD-ST-01` |
| `COL-07` | `S` | `tip == N + proposal_window.farthest`（临界未成熟）vs `tip == N + proposal_window.farthest + 1`（刚好成熟）× 自定义短窗口 Spec | 精确 1 块之差实现 `null -> BlockEconomicState` 跃迁，且与 Spec 参数线性联动 | `CPD-OUT-18`、`CPD-CFG-08` |
| `COL-08` | `S` | `store.freezer_enable = true` × 已冻结块（`1 <= N < freezer.number()`）× 全部 7 接口 | `get_live_cell` / `get/verify_transaction*_proof` / `calculate_dao_maximum_withdraw` 均正常；**`get_block_economic_state` 命中 `get_cellbase().expect()` 无 Freezer 回退导致 Panic！** | `CPD-CFG-06` |

---

### 4.1 Tx Size & Block Size 尺度边界专项（`CPD-SC-*`）

> 共 **6 个** 原子测试点（`CPD-SC-01` ~ `CPD-SC-06`）。对照常数：`TRANSACTION_SIZE_LIMIT = 512_000`（`0x7d000`）、`MAX_BLOCK_BYTES = 597_000`、`MAX_BLOCK_PROPOSALS_LIMIT = 1_500`、HTTP/TCP 请求体硬限制 **2 MiB**。

| 测试点 ID | 尺度维度 | Producer（样本生产入口） | 撑大来源与精确构造 | 预期行为与源码核验依据 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CPD-SC-01` | **千笔小交易满块（`~597_000 B`）深 Merkle 树证明** | `submit_block` / `generate_block` | 构造含 `N = 600~1000` 笔合法小交易贴近 `597_000 B` 的满块（CBMT 深度 `10` 层，最大叶树索引 `2N - 2 > 1200`）；分别对单笔（`0`、`N//2`、`N-1`）、随机 20 笔子集与全块全部 `N` 笔交易调用 4 个 Merkle Proof 接口 | 1. 单笔证明 `lemmas.len() ∈ {9, 10}`，高 CBMT 索引正确；<br>2. 20 笔乱序子集与离线 CBMT 重构 100% 逐字节匹配（含 `tx_hash` vs `witness_hash` 排序差）；<br>3. 全块 `N` 笔联合证明 `indices.len() == N`、`lemmas == []`，`verify_*` 精确返回全部 `N` 个有序 `tx_hash` | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_near_thousand_tx_full_block_merkle_economic_and_ces_alignment` → `_assert_deep_cbmt_proofs` |
| `CPD-SC-02` | **大 Witness 交易（`512_000 B` 池上限 & `~550KB` 夹缝块）Witness Proof** | `send_transaction`（`512_000 B`）+ **`submit_block`**（`~550KB` 夹缝） | **撑大来源：`witnesses`**（主体 `inputs`/`outputs` 极小，单个大 `witness` 撑大至 `512_000 B` 与 `~550KB`），打包入含多笔交易的区块后调用 `get/verify_transaction_and_witness_proof` 与 `get/verify_transaction_proof` | 1. 大 witness 交易成功入块并可生成完整 proof，证明体积恒为 O(log N)（仅数百字节，不随 550KB witness 膨胀）；<br>2. 独立校验 `tx_witness_hash` 覆盖全部大 witness 字节，`verify_transaction_and_witness_proof` 返回精确 `[tx_hash]`；篡改 `witnesses_proof.lemmas` 1 bit 报 `-32602` | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_512kb_and_550kb_witness_and_data_live_cells_and_proofs` → `_verify_512kb_witness_in_multi_tx_block` + `_assert_witness_proof_compact_and_tamper` |
| `CPD-SC-03` | **大 `outputs_data` LiveCell（`512_000 B` 池临界 & `~550KB` 夹缝块）与 JSON 2× 膨胀** | `send_transaction`（`512_000 B`）+ **`submit_block`**（`~550KB` 夹缝） | **撑大来源：`outputs_data`**（单 Cell 携带 ~500KB / ~540KB 二进制数据，JSON hex 响应 > 1.02 MiB），分别在池内与上链后调 `get_live_cell(op, true/false, false/true)` 及 `calculate_dao_maximum_withdraw` | 1. `with_data=true` 返回 > 1.02 MiB JSON 完整无截断，`content` 逐字节还原且 `hash == blake2b_256(content)`；<br>2. `with_data=false`（已确认态）仅返数百字节轻量响应且 `block_hash` 非空；<br>3. 池内大 Cell 在 `with_data=false, include_tx_pool=true` 下仍返回 > 1 MiB `cell.data`（再次暴露 `PoolCell` 忽略 `_eager_load` 带来的带宽放大效应！）；<br>4. `calculate_dao_maximum_withdraw` 精确扣除该大 data 对应的 `occupied_capacity`（`~500KB * 10^8` Shannon） | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_512kb_and_550kb_witness_and_data_live_cells_and_proofs` → `_assert_large_data_live_cell_and_dao` |
| `CPD-SC-04` | **多 Output（数百至千级 outputs）交易高 `out_point.index` 边界** | `send_transaction` + `generate_block` | **撑大来源：`outputs`**（单笔交易含 `500+` 个合法输出，覆盖 `index = "0x0"`, `"0x100"`, `hex(M-1)`, 越界 `hex(M)`） | `get_live_cell` 对 `0..M-1` 均返 `"live"` 且 `output` 一一对应，对 `hex(M)` 返 `"unknown"`；`calculate_dao_maximum_withdraw` 对 `0..M-1` 精确计算，对 `hex(M)` 在 `WithdrawingHeaderHash` 报 `-32602` 而在 `WithdrawingOutPoint` 仍通过 | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_multi_output_high_index_and_1500_proposals_uncles` → `_verify_1510_outputs_and_dao_index` |
| `CPD-SC-05` | **千笔带费满块 + `1_500` 满提案块 `get_block_economic_state` 累加精度** | `submit_block` | 块 `N_p` 携带上限 `1_500` 个 proposals（`MAX_BLOCK_PROPOSALS_LIMIT`），后续窗口内块 `N_c` 打包数百笔非 5 倍数手续费交易贴近 `597_000 B`；推进 finalized 后查 `get_block_economic_state` | `txs_fee`、`miner_reward.committed`、`miner_reward.proposal` 在数百笔交易 × 1500 提案下逐 Shannon 精确累加零舍入误差，与 `finalized_at` 块 cellbase 输出完全一致（`INV-CHAIN-06`） | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_near_thousand_tx_full_block_merkle_economic_and_ces_alignment` → `_assert_econ_state_for_full_block` |
| `CPD-SC-06` | **超 2 MiB JSON-RPC 请求体上限边界（超大 `tx_hashes` / Batch）** | HTTP / TCP 原始请求 | 构造体长略小于 2 MiB 与略大于 2 MiB（如 `get_transaction_proof` 传入 ~32,000 个 `H256` 元素，或超长 7 接口混合 Batch）对比 `rpc.max_request_body_size = 10485760` | `< 2 MiB` 正常进入 JSON-RPC 处理（按业务返结果或 `-32602`）；`> 2 MiB` 时 HTTP 被 Axum 默认 `DefaultBodyLimit` 拦报 **`413 Payload Too Large`**，TCP 被 `LinesCodec` 2 MiB 行长拒收（`rpc/src/server.rs:119-129,165`） | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_2mib_request_limit_vs_5mib_response_asymmetry` → `cpd_ok_resp.status_code == 200` + `assert_jsonrpc_error(-32602)` + `_assert_oversized_http_and_tcp_rejected` |

---

### 4.2 跨状态转换、Reorg、持久性、并发与多传输层测试点（`CPD-ST-*`）

> 共 **9 个** 原子测试点（`CPD-ST-01` ~ `CPD-ST-09`）。

| 测试点 ID | 场景类别 | 前置与触发动作 | 预期结果（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `CPD-ST-01` | **Reorg：`get_live_cell` 死 Cell 复活 & 孤块新输出消失（含回池联动）** | 节点 A 确认交易 `T1`（消费 `C_old1` 产 `C_new1`）与 `T2`（消费 `C_old2` 产 `C_new2`）；节点 B 挖更长主链，其中包含与 `T1` 冲突的双花交易 `T1_alt`（使 `T1` 不可回池），不含 `T2`（使 `T2` 回池）；重连触发 Reorg | 1. `detach_block_cell`（`store/src/cell.rs:85-151`）恢复 `C_old2` 为主链 live，`C_new1`/`C_new2` 从 `COLUMN_CELL` 删除；<br>2. `C_old2`：`include_tx_pool=false` **复活为 `live(block_hash=原创建块)`**，`include_tx_pool=true` 因 `T2` 回池仍为 `unknown`；`C_new2` 在 `false` 为 `unknown`，在 `true` 为 `live(block_hash=null)`；<br>3. `C_new1` 无论 `include_tx_pool` 为何均为 `unknown`；`T1_alt` 新输出为 `live(block_hash=新主链块)` | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_dual_node_reorg_canonical_swap_filter_median_and_live_cells` → `_assert_post_reorg_live_cells` |
| `CPD-ST-02` | **Reorg：同交易在新主链不同块/不同 `tx_index` 重新确认（LiveCell & 4 Proof）** | 节点 A 在块 `B_A`（`tx_index=1`）确认交易 `T`；节点 B 在不同高度/不同交易数的块 `B_B`（`tx_index=2`）确认同一交易 `T` 并更长触发 Reorg | 1. `get_live_cell(T.out0, true, false).block_hash` 切换为 `B_B`；<br>2. `get_transaction*_proof([T])` 返回新 `block_hash=B_B` 及新 CBMT `indices`/`lemmas`；<br>3. 重组前旧证明 `proof_A` 指向已离开主链的分叉块 `B_A` 时，0.211.0 的 `verify_*` 返回 `-32602` / `Cannot find block ... on the main chain` | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_dual_node_reorg_tx_migration_proofs_econ_state_and_dao_bugs` → `asserter_a.assert_inv_chain_07_merkle_proofs(b_b3, [fix.tx_mig_hash])[0]['proof']['indices'] != pre.proof_mig_a['proof']['indices']` + `assert_jsonrpc_error(-32602)` |
| `CPD-ST-03` | **Reorg：`get_block_economic_state` 撤回与 `finalized_at`/`proposal` 重算** | 节点 A 推进至分叉点前块 `B_pre` 与分叉后块 `B_A1` 均 finalized；节点 B 从 `B_pre` 之后分叉（改变该窗口内的交易提交组合）并更长触发 Reorg | 1. 被回滚块 `B_A1` 的 `get_block_economic_state(B_A1)` 从非空立即退回 **`null`**（`COLUMN_INDEX` 删除）；<br>2. 分叉点前块 `B_pre` 的 `finalized_at` 切换为新主链 `N_pre + delay` 块哈希，`miner_reward.proposal` 按新主链窗口提交情况精确更新并与新 `finalized_at` cellbase 输出重新守恒（`INV-CHAIN-06`） | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_dual_node_reorg_tx_migration_proofs_econ_state_and_dao_bugs` → `rpc_a.get_block_economic_state(pre.b_a2) is None` + `econ_pre_b['finalized_at'] == rpc_a.get_block_hash(hex(fix.pre_fork_h + 11))` |
| `CPD-ST-04` | **Reorg：`calculate_dao_maximum_withdraw` 存款回滚与分叉头对照** | 节点 A 在分叉块 `B_A1` 确认存款 `T_depA`（分叉前块 `B_pre` 另有存款 `T_dep0`）；节点 B 更长链不含 `T_depA` 触发 Reorg | 1. `calculate_dao_maximum_withdraw(T_depA.out0, new_tip)` 报 **`-32602` (`"invalid out_point"`)**（`COLUMN_TRANSACTION_INFO` 删除 `T_depA`）；<br>2. `calculate_dao_maximum_withdraw(T_dep0.out0, B_A1)` 仍成功返回（因 `B_A1` 头仍留 `COLUMN_BLOCK_HEADER` 且无 `is_main_chain` 检查），对照 `WithdrawingOutPoint(T_depA.out0)` 报 `-32602` | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_dual_node_reorg_tx_migration_proofs_econ_state_and_dao_bugs` → `assert_jsonrpc_error(-32602)` |
| `CPD-ST-05` | **破坏性操作 `truncate` 脏缓存与全 7 接口一致性检验** | 挖链至 `tip = 20`（含带数据 LiveCell 消费、交易证明、已 finalized 块、DAO 存款），热读全部 7 接口预热 `StoreCache` 后调用 `truncate(block_hash(10))` | 1. `get_live_cell`：被截断块 `#11..#20` 新输出归 `unknown`，被 `#11..#20` 消费的 `#1..#10` 旧 Cell 复活为 `live`（验证 `StoreCache::cell_data` 不致返回脏 live）；<br>2. `get_transaction*_proof` 对 `#11..#20` 交易报 `not yet in block`，0.211.0 上 `verify_*` 返回 `-32602` / `Cannot find block ... on the main chain`。被截断块仍可能留在 DB，并可通过 `get_fork_block` 读出，但已不在主链上；<br>3. `get_block_economic_state` 对 `#1..#20`（当前 `tip=10 < 1 + 11`）全部归 `null`；<br>4. `calculate_dao_maximum_withdraw` 对被截断 deposit 报 `-32602` / `invalid out_point`；对被截断 `withdrawing_header_hash`，0.211.0 仍计算成功，并与截断前的独立结果一致（`FIND-CH-11`） | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_truncate_cache_coherence_cross_epoch_pool_and_resubmit_bug` → `c_old_live['status'] == 'live'` + `assert_jsonrpc_error(-32602)` + `rpc_b.get_block_economic_state(old_h) is None` + `actual_trunc_dao == state.expected_dao_pre_15 and actual_trunc_dao > 0` |
| `CPD-ST-06` | **优雅重启持久性** | 节点保有已确认 LiveCell（含空/非空 data）、池内未确认交易输出、多交易块、已 finalized 经济状态块与 DAO 存款/Phase 1 交易 -> 优雅停机重启 | 重启后 7 接口全量比对：已确认 `get_live_cell`、4 个 Merkle Proof、`get_block_economic_state`、`calculate_dao_maximum_withdraw` 与重启前 100% 逐字节一致；池内交易经 `persisted_data` 恢复后 `get_live_cell(..., include_tx_pool=true)` 仍可见 | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_graceful_restart_persistence_cbh_cpd_and_truncate` → `rpc.verify_transaction_proof(after['tx_proof']) == [snap_params['nonempty_data_tx']]` |
| `CPD-ST-07` | **JSON-RPC Batch 混合请求** | 单次 Batch 数组混合全部 7 个接口的合法调用、`-32602` 非法入参调用与 `-5` `DaoError` 调用（共 14 项） | 返回等长 JSON 数组，`id` 一一对应，每个合法项返回准确结果，每个错误项返回精确错误码（`-32602` / `-5`）且互不干扰 | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_st_07_mixed_batch_all_7_methods` → `assert_jsonrpc_error(-32602)` |
| `CPD-ST-08` | **跨传输层一致性（HTTP vs WebSocket vs TCP）** | 启用 `ws_listen_address` 与 `tcp_listen_address`，对 7 接口的同一批合法与异常请求分别经 HTTP、WS、TCP 调用 | 三传输层返回的 `result` 与 `error`（`code` / `message` / `data`）100% 一致 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg1_cross_transport_parity_all_30_rpcs` → `_verify_cpd_7_parity` |
| `CPD-ST-09` | **持续出块/发交易下的并发读写竞态稳定性** | 后台线程持续提交交易与出块，同时多线程高频并发轮询全部 7 接口（含 `get_live_cell` `include_tx_pool=true/false` 交替） | 零 `-1` 内部错误、零进程 panic；单次调用返回内部字段自洽（如 `live` 必伴非空 `cell`，`verify_*` 必返回有效有序哈希列表，`economic_state` 4 项和等于对应 `finalized_at` cellbase） | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::test_concurrent_proofs_cells_dao_under_tx_and_block_burst` → `_verify_cpd_race_iteration` |

---

### 4.3 `ckb.toml` 配置项联动矩阵（`CPD-CFG-*`）

> 共 **8 个** 原子测试点（`CPD-CFG-01` ~ `CPD-CFG-08`），并显式挂钩 Layer 1 配置层测试项。

| 测试点 ID | `ckb.toml` / Spec 配置项 | 默认值（源码依据） | 影响机制（源码行号） | 测试构造与预期行为 | Layer 1 配置层挂钩点 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- | --- |
| `CPD-CFG-01` | `rpc.modules`（移除 `"Chain"`） | 含 `"Chain"`（`resource/ckb.toml:185-188`） | `ServiceBuilder::enable_chain` -> `update_disabled_methods("Chain", ...)`（`service_builder.rs:56-59,289-303`） | 从 `rpc.modules` 移除 `"Chain"`（保留 `"Experiment"`）：6 个 Chain 接口无论传合法还是非法参数均优先返 **`-4` (`RPCModuleIsDisabled`)**，而 `calculate_dao_maximum_withdraw` 仍正常可用 | 挂钩 Layer 1 `rpc.modules` 开关矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg2_rpc_module_disable_matrix` → `_assert_disabled_module_methods` + `assert_jsonrpc_error(-4)` + `token in msg` |
| `CPD-CFG-02` | `rpc.modules`（移除 `"Experiment"`） | 含 `"Experiment"`（`resource/ckb.toml:185-188`） | `ServiceBuilder::enable_experiment` -> `update_disabled_methods("Experiment", ...)`（`service_builder.rs:121-130,289-303`） | 从 `rpc.modules` 移除 `"Experiment"`（保留 `"Chain"`）：`calculate_dao_maximum_withdraw` 无论传合法还是非法参数均优先返 **`-4` (`RPCModuleIsDisabled`，提示 `"Experiment"`)**，而 6 个 Chain 接口仍正常可用 | 挂钩 Layer 1 `rpc.modules` 开关矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg2_rpc_module_disable_matrix` → `_assert_disabled_module_methods` + `assert_jsonrpc_error(-4)` + `token in msg` |
| `CPD-CFG-03` | `rpc.enable_deprecated_rpc` | `false`（`resource/ckb.toml:196`） | 7 接口均无 `"deprecated."` 前缀（`service_builder.rs:25,272-286`） | 在默认 `false` 与 `true` 下 7 接口均正常可用不报 `-2`（同模块 `dry_run_transaction` 在 `false` 下报 `-2` 形成同节点对照） | 合并进默认轻节点测试，零额外启停 | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cpd_cfg_03_non_deprecated_when_deprecated_disabled` → `'enable_deprecated_rpc = false' in toml_text` + `assert_jsonrpc_result(client.call_full(method, params)) is not None` |
| `CPD-CFG-04` | `rpc.rpc_batch_limit` | `None`（不限，`configs/rpc.rs:45`） | `calls.len() > *batch_size` 返 `-32602`（`server.rs:53-55,275-282`） | 设 `rpc_batch_limit = 7`：含全部 7 接口各 1 条的 Batch 成功返回；追加第 8 条立即报 `-32602` (`"batch size is too large, expect it less than: 7"`) | 挂钩 `test_cases/config/test_rpc_batch_limit.py` | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg1_rpc_batch_limits_and_max_request_body_size` → `_assert_batch_limit_boundary` |
| `CPD-CFG-05` | `store.cell_data_cache_size` | `128`（`legacy/store.rs:36`） | `StoreCache::from_config` 构造容量为该值的 `cell_data` 与 `cell_data_hash` LRU（`store/src/cache.rs:39-40`、`store.rs:360-386`、`lru 0.7.8`） | 分别设 `cell_data_cache_size = 0`（禁用缓存直读 RocksDB）与 `2`（连续查询 `> 10` 个不同非空 data LiveCell 强制 LRU 驱逐后再回查），验证 `get_live_cell(..., with_data=true)` 在冷/热/驱逐后返回的 `content` 与 `hash` 100% 精确一致且无异常 | 挂钩 Layer 1 `store.cell_data_cache_size` | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg4_store_cache_zero_and_eviction_matrix` → `cell_res['cell']['data']['content'] != '0x'` + `evict_snap == baseline` |
| `CPD-CFG-06` | `store.freezer_enable` & `ancient` | `false`（`legacy/store.rs:23`） | 跨 `THRESHOLD_EPOCH = 2` 个 epoch 后后台线程每 `60s`（`shared/src/shared.rs:36-38,153-280`）冻结古块并删 `COLUMN_BLOCK_BODY`/`PROPOSAL_IDS`/`UNCLE`（`write_batch.rs:91-119`） | 在隔离节点启用 `store.freezer_enable = true` 并推进至 `epoch >= 3` 且等待冻结完成（`ancient` 目录落盘）：<br>1. 验证 `get_live_cell`、`get/verify_transaction*_proof`、`calculate_dao_maximum_withdraw` 对冻结块均正常返回；<br>2. **隔离锁定缺陷**：验证 `get_block_economic_state(frozen_block_hash)` 暴露 `get_cellbase` 无 Freezer 回退的实证行为（L2 独立节点，避免崩溃污染其他用例！） | 挂钩 `test_cases/light_client/test_freezer_get_blocks_proof.py` 与 Layer 1 `[store]` | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::TestFreezerSixInOneSentinels::test_06_freezer_proofs_cells_dao_ok_then_economic_state_panic` → `ChainAsserter(client).assert_inv_chain_09_dao_withdraw` |
| `CPD-CFG-07` | `store.header_cache_size` / `block_tx_hashes_cache_size` / `block_proposals_cache_size` / `block_uncles_cache_size` | `4096` / `30` / `30` / `30`（`legacy/store.rs:35-39`） | `StoreCache::from_config`（`cache.rs:38-44`）服务于 `get_block_header`、`get_block_txs_hashes`、`get_block_proposal_txs_ids`、`get_block_uncles` | 将上述 4 项均设为 `0` 或 `1`（零缓存/极小缓存），执行多块 `get_block_economic_state`、`calculate_dao_maximum_withdraw` 与 4 个 Merkle Proof 查询，验证全部回源 RocksDB 精确无误 | 挂钩 Layer 1 `[store]` 缓存配置矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg4_store_cache_zero_and_eviction_matrix` → `baseline['econ_state'] is not None` + `evict_snap == baseline` |
| `CPD-CFG-08` | Chain Spec `params.tx_proposal_window` & `proposer_reward_ratio` & `secondary_epoch_reward` | dev 默认 `[2, 10]` / `2/5`（`spec/src/consensus.rs:277-291,612-613`） | `finalization_delay_length = proposal_window.farthest + 1`；`RewardCalculator` 直接读取 `consensus.proposer_reward_ratio()` 与 `secondary_epoch_reward()` | 定制 dev spec 设 `tx_proposal_window = [2, 6]`（`delay = 7`）与非默认 `proposer_reward_ratio`（如 `3/10`），验证 `get_block_economic_state` 在 `tip = N + 6` 返 `null`、`tip = N + 7` 首次非空，且 `committed`/`proposal` 精确按 `70%/30%` 分配 | 挂钩 Layer 1 `chain.spec` 经济参数 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg5_custom_dev_spec_consensus_economic_and_limits` → `int(econ['issuance']['secondary'], 16) == 60000000000000 // 20` |

---

## 5. `ckb-py-integration-test` 存量覆盖审计（Gap Analysis）

### 5.1 存量文件全量盘点（区分「实质性语义断言」vs「工具/辅助调用」）

经对目标仓库全仓检索这 7 个 RPC 方法，共有 **10 个测试文件** 出现直接调用（外加 `framework/tx_pool_asserter.py`、`framework/helper/tx_pool_builder.py`、`framework/helper/contract.py` 等辅助模块），逐一分类审计如下：

- **A. 实质性断言目标接口契约/语义的测试文件（5 个）**：
  1. **`test_cases/feature/test_get_live_cell.py`（168 行，3 个用例）**：
     - 启 1 节点**预挖 100 块**，覆盖了：(a) 已确认输入被 pending tx 消费时 `include_tx_pool=None` 返 `live`、`include_tx_pool=True` 返 `unknown` 且 `block_hash=None`；(b) 池内新输出在 `include_tx_pool` 省略时返 `unknown`，`include_tx_pool=True` 时返 `live, block_hash=None`；(c) 已确认输出 `block_hash == creation_block_hash` 且新块后不变、`with_data=False` 时 `cell.data is None` 且 `block_hash` 不变；(d) 已消费输入与 `"0xffff"` 越界返 `unknown`。
     - **主要遗漏**：未测 `with_data=false, include_tx_pool=true` 对池内输出仍返 `data` 的实态、空 data 零哈希 vs 非空 data `blake2b_256`、`CellOutput` 完整字段、`orphan`/`verify_queue` 隔离、Reorg 死 Cell 复活、`truncate`、任何入参边界与 `cell_data_cache_size`。
  2. **`test_cases/rpc/test_transaction_proof_indices.py`（149 行，2 个用例）**：
     - 启 1 节点**预挖 1100 块（极重！）**，覆盖了：`get_transaction_proof` / `get_transaction_and_witness_proof` 单交易正常生成与 `verify_*` 正常返回，以及 `verify_*` 拒绝 `indices` 空数组、重复索引、超长索引（`len == N + 1`）与双 proof `indices` 不匹配。
     - **主要遗漏**：未测 `get_*_proof` 自身全部业务错误（空 `tx_hashes`、重复 `tx_hash`、跨块、未上链、`block_hash` 省略/不匹配）、未测多交易联合证明与 `tx_hash` vs `witness_hash` 排序差、未测 cellbase/空块/创世块、未测 `lemmas`/`witnesses_root`/`block_hash` 密码学篡改、未测未知字段宽容与严格 1-tuple、未测侧链旧 proof 实态与千笔深 Merkle 树。
  3. **`test_cases/ckb_cli/test_support_ckbrpc_106_111.py`（L67-102）**：
     - 经 `ckb-cli` 冒烟验证了空块 cellbase 的 `get_transaction_and_witness_proof`（仅断言 `block_hash`）与 `verify_transaction_and_witness_proof`（断言返回 `tx_hash`），无直接 RPC 深度断言。
  4. **`test_cases/tx_pool_refactor/test_04_tx_query.py`（L60-90）**：
     - 仅断言 `pending` 交易输入在 `get_live_cell`（`include_tx_pool` 省略）下仍为 `"live"`。
  5. **`test_cases/rpc/test_rich_indexer_rollback.py`（L619-628）**：
     - 在 RichIndexer 回滚测试中顺带断言了 Reorg 后恢复的 Cell 在 `get_live_cell` 中为 `"live"`、冲突 Cell 为 `("dead", "unknown")`（注意其错误兼容了已废弃的 `"dead"`），未覆盖 `include_tx_pool=true` 联动与 `block_hash` 核验。

- **B. 仅作为辅助调用/取数的测试文件（5 个）**：
  1. **`test_cases/poc/test_dao_low_byte_header_dep_index.py`（727 行）**：
     - 仅在辅助函数 `_wait_economic_state`（L303-309）调用 `get_block_economic_state` 轮询非空（**全文从未调用该函数本身！属于死辅助函数，零断言**），并在 `_build_dao_low_byte_fixture`（L510-515）调用 `calculate_dao_maximum_withdraw(deposit_op, withdrawing_block_hash)` 取 `true_max` 构造 PoC 交易（间接验证了 Phase 2 正常提现与超额攻击被拒，但**从未独立验算公式、从未测 `WithdrawingOutPoint` 变体、从未测任何错误码 `-5`/`-32602`/`-4`**）。
  2. **`test_cases/tx_pool_refactor/test_21_dao_pre_script_verification.py`（L266-271）**：
     - 仅调用 `calculate_dao_maximum_withdraw(deposit_op, prepare_block)` 辅助构造 Phase 2 提现交易，无独立公式或边界断言。
  3. **`test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py`（L1016）** & **`test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py`（L666，mock）**：
     - 仅作为域 2 交易池对账器（`framework/tx_pool_asserter.py:826-914`）的辅助校验，覆盖了池内输出与池内消费输入的 `status` 切换，但未验 `cell.data`、`block_hash`、入参边界或缓存配置。

> **关键全仓扫描发现**：`ckb-py-integration-test` 全仓对 **`get_block_economic_state` 实际上是 0 实质覆盖**（仅 1 处未被调用的死辅助函数！）；对 **`calculate_dao_maximum_withdraw` 的 `WithdrawingOutPoint` 变体、独立 AR 公式与 `-5` `DaoError` 错误码均是 0 覆盖**；对 **4 个 Merkle Proof 接口的 `get_*_proof` 负向参数、多笔联合证明、密码学篡改（`lemmas`/`witnesses_root`）与千笔深树均是 0 覆盖**！

---

### 5.2 逐项 Gap Analysis 映射表（79 / 79 全覆盖盘点）

| 分类 | 测试点 ID | 覆盖状态 | 存量位置（文件与用例） | 差距说明 |
| --- | --- | --- | --- | --- |
| **入参**（30） | `CPD-IN-01` ~ `CPD-IN-02` | **未覆盖** | 无 | 缺失畸形 JSON、非 UTF-8 的 `-32700` 与非法标量 `params` 的 `-32600` 验证 |
| | `CPD-IN-03` | **部分覆盖** | `test_cases/feature/test_get_live_cell.py` | 仅覆盖省略/`None`/`True` 与小写 hex，漏测显式 `False`、大小写不敏感与 `"0xffffffff"` |
| | `CPD-IN-04` ~ `CPD-IN-09` | **未覆盖** | 无 | 完全缺失 `get_live_cell` 缺参、`OutPoint` `deny_unknown_fields`、`H256`/`Uint32`（含 `"0x+1"` 正号陷阱）、类型错、`Params::Map` 及多余第 4 参宏宽容 |
| | `CPD-IN-10` | **部分覆盖** | `test_transaction_proof_indices.py`、`test_support_ckbrpc_106_111.py` | 仅覆盖显式 `block_hash` 与 `[tx_hashes, None]`，漏测省略第 2 参 `[tx_hashes]` 与大小写等价 |
| | `CPD-IN-11` ~ `CPD-IN-16` | **未覆盖** | 无 | 完全缺失 `get_transaction*_proof` 空数组、重复、跨块、未上链、`block_hash` 不匹配/优先级及畸形 `H256` |
| | `CPD-IN-17` ~ `CPD-IN-20` | **未覆盖** | 无 | 完全缺失 `verify_*` 严格 1-tuple、缺键 vs 未知字段宽容、嵌套字段畸形与 `Cannot find block` |
| | `CPD-IN-21` | **部分覆盖** | `test_cases/rpc/test_transaction_proof_indices.py` | 已覆盖 `indices` 空/重复/超长，漏测精确错误码 `-32602` 与单个越界索引（内部节点 `< N-1` / `>= 2N-1` / `u32::MAX`） |
| | `CPD-IN-22` | **部分覆盖** | `test_cases/rpc/test_transaction_proof_indices.py:106-114` | 已覆盖单元素不匹配，漏测不等长、同集异序合法对照及校验优先级哨兵 |
| | `CPD-IN-23` ~ `CPD-IN-27` | **未覆盖** | 无 | 完全缺失 `lemmas`/`witnesses_root`/`block_hash` 篡改、`get_block_economic_state` 入参、`calculate_dao_maximum_withdraw` 2-tuple 与 `OutPoint` 畸形 |
| | `CPD-IN-28` | **部分覆盖** | `test_dao_low_byte_header_dep_index.py`、`test_21_dao_pre_script_verification.py` | 仅辅助调用过变体 1 `WithdrawingHeaderHash`，完全未测变体 2 `WithdrawingOutPoint` 与 untagged 不匹配 `-32602` |
| | `CPD-IN-29` ~ `CPD-IN-30` | **未覆盖** | 无 | 完全缺失 `invalid out_point`/`invalid withdrawing_out_point`、`out_point.index` 忽略不对称、`-5` `InvalidHeader`/`InvalidOutPoint`/`Overflow` |
| **出参**（26） | `CPD-OUT-01` | **未覆盖** | 无 | 缺失 `CellWithStatus` 完整 3 键 Schema、线编码与永不返 `"dead"` 断言 |
| | `CPD-OUT-02` | **部分覆盖** | `test_cases/feature/test_get_live_cell.py:133-156` | 已测普通交易输出 `block_hash` 与 `with_data=False`，漏测创世/cellbase 与 `include_tx_pool` 全组合 |
| | `CPD-OUT-03` | **未覆盖** | 无 | 缺失空 data 零哈希 vs 非空 data `blake2b_256` 独立 Oracle |
| | `CPD-OUT-04` | **部分覆盖** | `test_cases/feature/test_get_live_cell.py:116-131` | 已测池内输出 `status`/`block_hash`，未测 `Gap`/`Proposed` 与 **`with_data=False` 仍返 `cell.data` 实态** |
| | `CPD-OUT-05` | **部分覆盖** | `test_get_live_cell.py:34-102`、`framework/tx_pool_asserter.py:851-914` | 已测池内消费已确认输入变 `unknown`，漏测池内父子连续消费与 `remove_transaction` 恢复 |
| | `CPD-OUT-06` | **部分覆盖** | `test_cases/feature/test_get_live_cell.py:157-168` | 已测已消费与 `"0xffff"`，漏测 `outputs.len()` 紧边界、`"0xffffffff"` 与 `include_tx_pool=True` 组合 |
| | `CPD-OUT-07` ~ `CPD-OUT-09` | **未覆盖** | 无 | 缺失 `orphan`/`verify_queue` 隔离、`CellOutput` 全字段镜像与 Proof 完整 Schema/线编码 |
| | `CPD-OUT-10` | **部分覆盖** | `test_cases/ckb_cli/test_support_ckbrpc_106_111.py:67-102` | 经 CLI 冒烟覆盖了空块 cellbase 的 witness proof，漏测 `get/verify_transaction_proof`、`indices/lemmas/witnesses_root` 与创世块 `#0` |
| | `CPD-OUT-11` | **部分覆盖** | `test_cases/rpc/test_transaction_proof_indices.py:32-36,63-72` | 仅验证了单笔普通交易往返，漏测 `index=0`/中间/末笔精确 CBMT 索引公式与 `transactions_root` 验算 |
| | `CPD-OUT-12` ~ `CPD-OUT-23` | **未覆盖** | 无 | 完全缺失多笔联合证明、叶哈希排序差、离线 CBMT 重构、分叉块旧 proof 实态、`get_block_economic_state` 全部 5 项、`calculate_dao_maximum_withdraw` 公式与双变体差异 |
| | `CPD-OUT-24` | **部分覆盖** | `test_dao_low_byte_header_dep_index.py:593-656`、`test_21_dao_pre_script_verification.py:267` | 间接覆盖正常提现与低字节攻击，漏测精确 `M` vs `M + 1` Shannon 上限边界与 `WithdrawingOutPoint` 联动 |
| | `CPD-OUT-25` ~ `CPD-OUT-26` | **未覆盖** | 无 | 缺失非 DAO Cell/死 Cell/创世 Cell 合法计算、最小高度差 `N -> N+1` 及侧链 `WithdrawingHeaderHash` 实态 |
| **尺度极值**（6） | `CPD-SC-01` ~ `CPD-SC-06` | **未覆盖** | 无 | 完全缺失千笔满块深 Merkle 树、512KB/550KB 大 witness 证明、大 `outputs_data` LiveCell、多 output 高 index、千笔/1500 提案经济状态累加与 2 MiB 请求体边界 |
| **状态/联动**（9） | `CPD-ST-01` | **部分覆盖** | `test_cases/rpc/test_rich_indexer_rollback.py:619-628` | 仅粗测 Reorg 后 1 个 Cell 复活，漏测孤块输出消失与回池后 `include_tx_pool=false/true` 双态对账 |
| | `CPD-ST-02` ~ `CPD-ST-09` | **未覆盖** | 无 | 完全缺失 Reorg 交易迁移/经济状态重算/DAO 影响、`truncate` 脏缓存、优雅重启持久性、Batch、WS/TCP 一致性与并发竞态 |
| **配置**（8） | `CPD-CFG-01` ~ `CPD-CFG-08` | **未覆盖** | 无 | 完全缺失 `Chain`/`Experiment` 模块禁用 `-4`、`enable_deprecated_rpc`、`rpc_batch_limit`、`cell_data_cache_size`、`freezer_enable` 冻结与经济状态缺陷锁定、`store` 缓存与 Spec 经济参数联动 |

**覆盖率统计汇总（共 79 个原子测试点）**：
- **已覆盖**：**0**（0.0%）
- **部分覆盖**：**13**（16.5%，IN: 5 [`CPD-IN-03, 10, 21, 22, 28`]；OUT: 7 [`CPD-OUT-02, 04, 05, 06, 10, 11, 24`]；SC: 0；ST: 1 [`CPD-ST-01`]；CFG: 0）
- **未覆盖**：**66**（83.5%，IN: 25；OUT: 19；SC: 6；ST: 8；CFG: 8）
- **精确算术核对**：
  - 按状态加总：`0 + 13 + 66 = 79`（`0.0% + 16.5% + 83.5% = 100.0%`）
  - 按类别加总：IN `30`（`0+5+25`）+ OUT `26`（`0+7+19`）+ SC `6`（`0+0+6`）+ ST `9`（`0+1+8`）+ CFG `8`（`0+0+8`）= **`79`**

---

### 5.3 `framework/rpc.py` 现有封装瓶颈分析（仅分析，不改代码）

查阅 `framework/rpc.py:17-18,85-86,142-143,157-161,177-178,207-241,255-336`，现有高层方法存在 5 处封装瓶颈，但阶段 0 底座已在 `framework/rpc.py:295-336` 落地 `call_raw` 与 `call_full` 可直接复用：

1. **`get_transaction_proof(self, tx_hash, block_hash)` 缺少 `block_hash=None` 默认值**（`framework/rpc.py:177-178`），无法省略第 2 参；而 `get_transaction_and_witness_proof(self, tx_hashes, block_hash=None)`（L85-86）写死发送 `[tx_hashes, block_hash]`（即 `[tx_hashes, None]`），无法测省略第 2 参 `[tx_hashes]` 或多余第 3 参。
2. **`get_live_cell` 拆成两个不统一包装且参数反序**（`framework/rpc.py:207-241`）：形参为 `(index, tx_hash, ...)` 且在函数内拼装 `OutPoint` 字典，无法直接注入缺键/未知字段的 `OutPoint`、缺 `with_data`、多余第 4 参或 `Params::Map`。
3. **`verify_transaction*_proof`、`get_block_economic_state`、`calculate_dao_maximum_withdraw` 均写死位置数组长度**（L17-18, 142-143, 157-161），无法测试省略 `params`、`null`、`[]`、多余尾参或 `Params::Map`。
4. **`call()` 吞掉 `error.code` 与 `error.data`**（`framework/rpc.py:275-277`），无法区分 `-32700` / `-32602` / `-5` / `-4` / `-1` 及 `DaoError` 的 `data` 变体名。
5. **底座复用建议**：后续 `[Impl]` 阶段全部负向边界、宏不对称对照、Batch 与错误码精确断言均直接复用 `RPCClient.call_raw` / `call_full`（`framework/rpc.py:295-336`），零重复造轮子；仅新增纯只读 Python 独立 Oracle helper（CBMT 离线重构器、`extract_dao_data` 解码器、经济状态与 DAO 收益独立计算器、`ChainDomainReconciler`）。

---

## 6. 去重合并、夹具复用与分级回归方案

### 6.1 存量耗时诊断与域 1 黄金共享夹具挂钩

- **存量耗时热点**：
  - `test_cases/rpc/test_transaction_proof_indices.py:19` 启动节点并**预挖 1100 块**（~60–90s）仅测试 2 个 `verify_*` 索引边界用例（实际上预挖 **12 块**即可产出成熟 UTXO 并确认转账块，浪费 > 95% 预挖耗时！）；
  - `test_cases/feature/test_get_live_cell.py:21` **预挖 100 块**（~20s），同样可用 **15 块** 轻夹具替代；
  - `test_cases/poc/test_dao_low_byte_header_dep_index.py` 启动双跨版本节点并逐块挖到 270+ 块用于漏洞 PoC，完全不适合复用为日常 RPC 契约回归夹具。
- **域 1 黄金共享夹具映射**：
  - **`GoldenChainSingleNodeFixture`**（1 节点，默认配置启用 `Chain`+`Experiment`+`Pool`+`IntegrationTest`，带 `[block_assembler]`，预挖 **15 块** — 刚好同时满足 `cellbase_maturity = 4` 与 `finalization_delay_length = 11` 使块 `#1..#4` 立即可查 `get_block_economic_state`！）：复用于 `FG-01`（32 项）+ `FG-02`（21 项）= **53 / 79（67.1%）**，零冗余冷启！
  - **`GoldenReorgPairFixture`**（与域 2 共享双节点拓扑，15 块同步后断连分叉）：复用于 `FG-04`（7 项）；
  - **`GoldenScaleFixture`**（与域 2 共享 512KB / 550KB / 千笔满块 / 1500 提案构造器）：复用于 `FG-03`（6 项）。

### 6.2 合并后的 7 个高内聚测试场景组（Fixture Groups）

按**「相同 `ckb.toml` / Spec 配置 + 共享线性状态机」**将全部 **79 个** 原子测试点合并为 **7 个场景组**，**100% 零覆盖丢失**：

| 场景组 ID | 实际文件（按右列 ID 汇总，分支见各点） | 节点拓扑与黄金共享夹具 | 夹具生命周期与执行策略 | 覆盖的原子测试点 ID（精确列表） | 数量 |
| --- | --- | --- | --- | --- | :-: |
| **`FG-01`**<br>七接口入参边界与宏/Serde 不对称参数化组 | [`test_chain_params_and_protocol.py`](../../../test_cases/chain_v2/test_chain_params_and_protocol.py) | **1 节点**，复用 `GoldenChainSingleNodeFixture`（预挖 15 块，**零额外启停**） | `@pytest.mark.parametrize` 毫秒级批量执行：协议帧 `-32700`、7 接口全部合法/非法类型与业务边界、宏路径 A/B 多余参数对称性、`OutPoint` vs `Transaction*Proof` 未知字段对照、Untagged `kind` 错、`out_point.index` 忽略不对称、`-5` `DaoError` 全集、7 接口混合 Batch 及 `enable_deprecated_rpc=false` | `CPD-IN-01` ~ `CPD-IN-30`、`CPD-ST-07`、`CPD-CFG-03` | **32** |
| **`FG-02`**<br>单节点核心状态机与 4 不变量对账主组 | [`test_chain_destructive_and_sentinels.py`](../../../test_cases/chain_v2/test_chain_destructive_and_sentinels.py)<br>[`test_chain_lifecycle_and_reconcile.py`](../../../test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py)<br>[`test_chain_reorg_and_truncate.py`](../../../test_cases/chain_v2/test_chain_reorg_and_truncate.py) | **1 节点**，直接复用 `GoldenChainSingleNodeFixture`（预挖 15 块，**零额外启停**） | **单次线性状态机 + `ChainDomainReconciler`（`INV-CHAIN-04..07`）**：<br>① LiveCell 基线（创世/cellbase/普通/空与非空 data 零哈希/type 非空镜像/死 Cell/越界）；<br>② 池内 `Pending`/`Gap`/`Proposed` 输出与父子消费（锁定 `with_data=false` 池内仍返 data）；<br>③ 空块/创世块/多交易块单笔与多笔联合证明（含 `tx_hash` vs `witness_hash` 排序差 + 离线 CBMT 重构 + 双 `get_*_proof` 恒等）；<br>④ 经济状态（创世 `null`、`tip = N+10 -> N+11` 跃迁、空块余数 `+1`、非 5 倍数费 40/60 逐笔舍入、重复提案去重、Uncle 提案与跨 Epoch 切换）；<br>⑤ DAO 存款 + Phase 1 提现（`WithdrawingHeaderHash` vs `WithdrawingOutPoint` 占容差 + 非 DAO/死 Cell/创世 Cell + `N->N+1`）+ `generate_epochs("0xb6")` 快速跨 180 Epoch 验证 Phase 2 `M` vs `M+1`；<br>⑥ 末尾串行执行优雅重启持久性 + `truncate` 脏缓存校验 + 并发读写压测 | `CPD-OUT-01` ~ `CPD-OUT-06`、`CPD-OUT-08` ~ `CPD-OUT-14`、`CPD-OUT-16` ~ `CPD-OUT-25`、`CPD-ST-05`、`CPD-ST-06`、`CPD-ST-09` | **26** |
| **`FG-03`**<br>深 Merkle 树、大载荷与 2 MiB 上限尺度组 | [`test_chain_scale_and_limits.py`](../../../test_cases/chain_v2/test_chain_scale_and_limits.py) | **1 节点**，复用 `GoldenScaleFixture`（启用 TCP，预挖 15 块） | 一次夹具完整验证：千笔满块 10 层深 Merkle 树证明、512KB/550KB 大 witness 证明、512KB/550KB 大 `outputs_data` LiveCell（含 JSON 2× 膨胀与 DAO 占容）、500+ outputs 高 `index`、千笔带费 + 1500 提案块经济状态逐 Shannon 累加、超 2 MiB 请求体 HTTP `413` / TCP 行长上限 | `CPD-SC-01` ~ `CPD-SC-06` | **6** |
| **`FG-04`**<br>双节点分叉 Reorg 与 Orphan 隔离组 | [`test_chain_reorg_and_truncate.py`](../../../test_cases/chain_v2/test_chain_reorg_and_truncate.py) | **2 节点**，复用 `GoldenReorgPairFixture`（15 块同步后断连分叉） | 一次双节点分叉打包覆盖：孤儿池对 `get_live_cell` 不可见；Reorg 死 Cell 复活 + 回池双态对照 + 孤块输出消失；交易在新主链不同 `tx_index` 重确认；滞留分叉块旧 proof 在 0.211.0 的 `verify_*` 被拒绝，以及 `WithdrawingHeaderHash(B_fork)` 实态；`get_block_economic_state` 撤回与 `finalized_at`/`proposal` 重算；被回滚 deposit 在 `calculate_dao_maximum_withdraw` 报 `-32602` | `CPD-OUT-07`、`CPD-OUT-15`、`CPD-OUT-26`、`CPD-ST-01` ~ `CPD-ST-04` | **7** |
| **`FG-05`**<br>RPC 模块开关、Batch 上限与多传输层组 | [`test_chain_config_and_spec_matrix.py`](../../../test_cases/chain_v2/test_chain_config_and_spec_matrix.py) | **1 节点**，预挖 15 块，3 次极速启停：(a) 启 WS+TCP+`rpc_batch_limit=7`；(b) 删 `"Chain"`；(c) 删 `"Experiment"` | 验证 HTTP/WS/TCP 7 接口逐字节一致、`rpc_batch_limit=7` 边界，以及 `"Chain"` vs `"Experiment"` 独立禁用 `-4` 优先级与互不遮蔽 | `CPD-ST-08`、`CPD-CFG-01`、`CPD-CFG-02`、`CPD-CFG-04` | **4** |
| **`FG-06`**<br>Store 缓存矩阵与自定义 Spec 经济参数组 | [`test_chain_config_and_spec_matrix.py`](../../../test_cases/chain_v2/test_chain_config_and_spec_matrix.py) | **1 节点**，2 次轻量配置：(a) `cell_data_cache_size=0/2` + 4 项块缓存设 `0/1`；(b) 自定义 dev spec（`tx_proposal_window=[2,6]`、`proposer_reward_ratio=3/10`） | 验证零缓存/LRU 驱逐下 `get_live_cell` 与证明/经济状态/DAO 全准确；验证短窗口下 `delay=7` 临界跃迁与定制 70%/30% 费率分配 | `CPD-CFG-05`、`CPD-CFG-07`、`CPD-CFG-08` | **3** |
| **`FG-07`**<br>Freezer 归档与经济状态缺陷隔离组 | [`test_chain_destructive_and_sentinels.py`](../../../test_cases/chain_v2/test_chain_destructive_and_sentinels.py) | **1 独立隔离节点**，`store.freezer_enable = true`（L2 专属） | 推进过 `THRESHOLD_EPOCH = 2` 并触发冻结归档：验证 `get_live_cell`、`get/verify_transaction*_proof`、`calculate_dao_maximum_withdraw` 对冻结块全正常；末尾独立锁定 `get_block_economic_state(frozen_block)` 暴露 `get_cellbase` 无 Freezer 回退行为（崩溃隔离不波及其他组） | `CPD-CFG-06` | **1** |

**零覆盖丢失数学校验**：
- **按 FG 加总**：`FG-01` (32) + `FG-02` (26) + `FG-03` (6) + `FG-04` (7) + `FG-05` (4) + `FG-06` (3) + `FG-07` (1) = **`79` 个原子测试点**。
- **按类别双向集合校验**：
  - `CPD-IN-01..30` (30) = `FG-01` (30)
  - `CPD-OUT-01..26` (26) = `FG-02` (23：`01..06, 08..14, 16..25`) ∪ `FG-04` (3：`07, 15, 26`)
  - `CPD-SC-01..06` (6) = `FG-03` (6)
  - `CPD-ST-01..09` (9) = `FG-01` (1：`07`) ∪ `FG-02` (3：`05, 06, 09`) ∪ `FG-04` (4：`01..04`) ∪ `FG-05` (1：`08`)
  - `CPD-CFG-01..08` (8) = `FG-01` (1：`03`) ∪ `FG-05` (3：`01, 02, 04`) ∪ `FG-06` (3：`05, 07, 08`) ∪ `FG-07` (1：`06`)
  - 合计：`30 + 26 + 6 + 9 + 8 = 79`，**无重复、无遗漏、100% 精确自洽**。

### 6.3 L0 / L1 / L2 分级回归方案与成本估算

| 回归分级 | 触发时机 | 包含场景组 / 子集 | 节点启停次数 | 覆盖原子点数 | 预估相对耗时 |
| --- | --- | --- | --- | --- | --- |
| **L0 Smoke（PR 门禁）** | 每次 PR 提交 | `FG-01`（32 项）+ `FG-02` 快路径（23 项，将 `CPD-ST-05` `truncate`、`CPD-ST-06` 重启、`CPD-ST-09` 并发留至 L1） | **0 次额外启停**（复用域 1 `GoldenChainSingleNodeFixture` 1 节点 15 块） | **55 / 79**（69.6%） | **~15–22s**（相比原 1100 块单文件 ~80s 压缩 **> 75%** 且覆盖扩大 10×+） |
| **L1 Core Regression（发版必跑）** | Release / RC 门禁 | L0 全部（55）+ `FG-02` 余项（3）+ `FG-03`（6）+ `FG-04`（7）+ `FG-05`（4） | **5 次轻量启停**（`FG-03`/`FG-04` 与域 2 共享夹具） | **75 / 79**（94.9%） | **~60–90s** |
| **L2 Full & Config Matrix（全量/夜间）** | Nightly / 全量回归 | L1 全部（75）+ `FG-06`（3，Store 缓存与定制 Spec）+ `FG-07`（1，Freezer 归档隔离节点） | **+3 次启停**（共 8 次，含 Freezer 60s 归档周期） | **79 / 79**（100.0%） | **~140–180s** |

---

## 7. 源码与文档差异 / 规格模糊点 / 风险提示

以下全部发现均在冻结源码基线 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 中逐行核实：

1. **【高危源码缺陷】`store.freezer_enable = true` 时，对已冻结块调用 `get_block_economic_state` 将触发 `get_cellbase().expect("target cellbase exist")` Panic！**
   - **源码依据**：`shared/src/shared.rs:220-257` 调用 `store/src/write_batch.rs:91-119`（`delete_block_body`），在将块 `1..threshold` 写入 `Freezer` 后删除 RocksDB 中 `COLUMN_BLOCK_BODY` 的全量交易（含 `index = 0` 即 cellbase）、`COLUMN_BLOCK_PROPOSAL_IDS` 及 `COLUMN_BLOCK_UNCLE`。`ChainStore::get_block`（`store/src/store.rs:42-54`）与 `get_transaction_with_info`（L316-336）均实现了 Freezer 回读，因此 4 个 Merkle Proof 接口与 `calculate_dao_maximum_withdraw` 对冻结块均正常工作；**但 `ChainStore::get_cellbase`（L469-477）、`get_block_txs_hashes`（L150-175）、`get_block_proposal_txs_ids`（L178-202）、`get_block_uncles`（L205-224）均无 Freezer 回退逻辑**！`get_block_economic_state` 调用 `RewardCalculator::block_reward_internal`（`util/reward-calculator/src/lib.rs:90-101`）直接执行 `.get_cellbase(&target.hash()).expect("target cellbase exist")`，对冻结块调用将直接 Panic！测试必须将 `CPD-CFG-06` 隔离在 L2 独立节点执行，并建议上游修复 `get_cellbase` 等方法的 Freezer 回读。
2. **【反直觉行为 — 池内 Cell 忽略 `with_data = false`】`get_live_cell(op, false, true)` 查询池内未确认输出时，仍会完整返回非空 `cell.data`（含大 Cell 带宽放大风险）！**
   - **源码依据**：`tx-pool/src/service.rs:1115-1131` 中 `get_live_cell` 调用 `OverlayCellProvider::new(&pool_cell, snapshot).cell(&out_point, false)`；而 `PoolCell::cell`（`tx-pool/src/pool_cell.rs:19-31`）忽略 `_eager_load` 参数，直接调用 `CellMetaBuilder::from_cell_output(output, data)`（`util/types/src/core/cell.rs:89-97`），无条件预填 `mem_cell_data = Some(data)` 与 `mem_cell_data_hash = Some(...)`。结果：对已确认 Cell 传 `with_data=false` 时 `cell.data == null`（符合 `util/jsonrpc-types/src/cell.rs:101` 文档），但对池内未确认 Cell 即使传 `with_data=false` 也返回完整 `cell.data`（若是 512KB 大输出，响应仍膨胀至 > 1 MiB！）。此外 `CellWithStatus` 注释（`cell.rs:54,152`）虽保留 `"dead"`，但两条执行路径均将已消费 Cell 折叠为 `"unknown"`，永不返回 `"dead"`。
3. **【`calculate_dao_maximum_withdraw` 四重文档与实现偏差】文档宣称溢出返 `-1`、实为 `-5`；`WithdrawingOutPoint` 完全忽略 `out_point.index`；`WithdrawingHeaderHash` 不校验规范链；且不校验 DAO type 脚本与存活态！**
   - **源码依据**：
     - **错误码偏差**：`rpc/src/module/experiment.rs:130` 注释宣称 `CKBInternalError (-1) - Mathematics overflow.`，但 `experiment.rs:266,295` 将全部 `DaoError`（含 `DaoError::Overflow`）均映射为 **`RPCError::DaoError (-5)`**；
     - **`out_point.index` 忽略不对称**：`experiment.rs:270-272` 在 `WithdrawingOutPoint` 分支只取 `snapshot.get_transaction(&out_point.tx_hash())` 的 `deposit_header_hash`，完全不校验 `out_point.index` 是否越界（传 `"0xffffffff"` 照常成功！），而 `WithdrawingHeaderHash` 分支（L250-257）严格校验越界报 `-32602`；
     - **缺少 `is_main_chain` 校验**：`experiment.rs:114-115` 注释要求 `withdrawing_header_hash` *"must be in the canonical chain"*，但 `DaoCalculator::calculate_maximum_withdraw` 通过 `BorrowedDataLoaderWrapper::get_header`（`store/src/data_loader_wrapper.rs:131-133`）直接查 `COLUMN_BLOCK_HEADER`，滞留 DB 的侧链/分叉块头同样能计算成功；
     - **不校验 DAO 语义与 UTXO 存活**：两分支均只查历史交易，非 DAO Cell、已消费死 Cell 与创世块 Cell 均可直接计算。
4. **【Merkle Proof 的主链检查（CKB 0.211.0）+ CBMT 叶哈希字典序排序陷阱】**
   - **源码依据**：
     - CKB 0.211.0 的 `verify_transaction_proof` 与 `verify_transaction_and_witness_proof` 通过 `get_main_chain_block` 校验 `snapshot.is_main_chain`。Reorg 后沦为分叉块、但仍留在 DB 的旧证明，以及 `truncate` 后不再位于主链的块的旧证明，都返回 `-32602` / `Cannot find block ... on the main chain`；
     - `merkle-cbt 0.3.2 src/merkle_tree.rs:58` 在 `build_proof` 末尾执行 `indices.sort_by_key(|i| &self.nodes[*i as usize])`：多交易证明的 `proof.indices` 及 `verify_*` 返回值均按 **叶哈希字典序升序**（非 `tx_index` 也非入参顺序），且同一组交易的 `transactions_proof.indices`（按 `tx_hash` 序）与 `witnesses_proof.indices`（按 `witness_hash` 序）可能同集异序，客户端切忌用列表顺序相等去比对两者！
5. **【经济状态 40%/60% 逐笔舍入陷阱与 `Uint32` 正号陷阱】**
   - **源码依据**：
     - `util/reward-calculator/src/lib.rs:135-156` 明确注释并实现：`committed = Σ(tx_fee - floor(tx_fee * 40%))`，逐笔先扣提案者 40% 向下取整再累加，因此不能用 `floor(txs_fee * 60%)` 近似，测试 Oracle 必须逐笔精确重算；
     - `util/jsonrpc-types/src/uints.rs:60-78` 中 `JsonUintVisitor` 仅校验 `0x` 前缀与非冗余前导零，随后直接调用 `T::from_str_radix(&value[2..], 16)`，而 Rust 标准库允许无符号整型带前导 `'+'` 号，故 `"0x+1"` / `"0x+0"` 会被静默接受为 `1` / `0`（需在 `CPD-IN-07` 显式锁定）。
6. **【宏层参数宽容与 `deny_unknown_fields` 双重不对称 + 2 MiB 请求体脱钩】**
   - **源码依据**：7 个接口中含 `Option` 参数的 3 个（`get_live_cell`、`get_transaction_proof`、`get_transaction_and_witness_proof`）会静默忽略多余尾部位置参数，其余 4 个严格拒收；`OutPoint` 带 `#[serde(deny_unknown_fields)]` 而 `TransactionProof`/`TransactionAndWitnessProof`/`MerkleProof` 不带；`rpc.max_request_body_size`（默认 10 MiB）未挂载至 Axum 路由，HTTP 与 TCP 实际均受 2 MiB 硬上限约束（`rpc/src/server.rs:119-129,165`）。
