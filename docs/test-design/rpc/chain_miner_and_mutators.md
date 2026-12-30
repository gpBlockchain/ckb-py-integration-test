# CKB RPC 出块模板、提交区块与集成测试造链 8 接口源码级黑盒测试分析文档

> **用例定位**：原子点末列列出实际 pytest 节点、参数及关键断言；同一行的各个分支共同验证该点。[读取与校验](../verify-ckb-py.md#case-links)。存量审计和 FG 规划不是当前用例清单。

> **文档性质**：终版组合接口黑盒测试分析卡（`docs/test-design/rpc/chain_miner_and_mutators.md`），对应 `gpBlockchain/ckb-py-integration-test` Issue #49（`[1.A.4][Analysis]`），严格对齐 [`docs/test-design/methodology.md`](../methodology.md) 与样板卡 [`docs/test-design/rpc/get_transaction.md`](./get_transaction.md)、[`docs/test-design/rpc/tx_pool_ops_and_estimation.md`](./tx_pool_ops_and_estimation.md)。  
> **覆盖接口（8 个，横跨 `Miner` 与 `IntegrationTest` 两大 RPC 模块）**：
> - **`Miner` 出块模块（2 个）**：`get_block_template`、`submit_block`
> - **`IntegrationTest` 集成测试造链与回滚模块（6 个）**：`generate_block`、`generate_epochs`、`generate_block_with_template`、`truncate`、`process_block_without_verify`、`calculate_dao_field`  
>   *(附注：`IntegrationTest` 模块其余 2 个交易池接口 `notify_transaction` 与 `send_test_transaction` 已归属域 2，详见 [`tx_pool_ops_and_estimation.md`](./tx_pool_ops_and_estimation.md))*
> **分析日期**：2026-12-23  
> **所属状态域**：**域 1（规范链与区块域 `CHAIN`）**（强级联域 2 `POOL`、域 3 `IDX`、域 4 `NET` 与域 5 `SUB`）  
> **挂钩跨接口不变量**：`INV-CHAIN-01`、`INV-CHAIN-02`、`INV-CHAIN-03`、`INV-POOL-01`、`INV-POOL-02`、`INV-POOL-05`、`INV-POOL-08`、`INV-IDX-01`、`INV-NET-01`、`INV-SUB-01`  
> **挂钩黄金闭环**：`E2E-01`、`E2E-03`、`E2E-04`、`E2E-05`  
> **严格溯源**：本文全部模块归属、入参签名、反序列化属性、错误码、共识验证序、脏缓存、级联副作用与配置行为均直接核验自冻结源码基线 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 与目标测试仓库真实文件。

---

## 1. 接口契约与源码基线

### 1.1 源码与测试仓库基线

| 仓库 / 来源 | 分支 / 标签 | Commit SHA | 用途与差异说明 |
| --- | --- | --- | --- |
| `nervosnetwork/ckb`（公开基线） | `develop`（`v0.211.0` 主干） | `81a97850650efb68620ae9796b52d5b3c56fd60a` | 主源码核验基线（全文所有源码路径与行号均逐行实查自该精确提交） |
| `nervosnetwork/ckb-py-integration-test`（存量起点基线） | `0.211.0` | `64c34a248d2e5559f2cd06260df44e1ee9725efb` | 原仓存量 `test_cases/miner/`、`test_cases/rpc/`、`test_cases/feature/` 审计基线 |
| `gpBlockchain/ckb-py-integration-test`（当前落仓基线） | `rewrite/blackbox-v2` | `28d6b3a` | 统一方法论、已合入的域 2 `tx_pool_v2` 交叉覆盖与 `framework/rpc.py` 核验基线 |

> **注**：下文未特别标注仓库的源码路径均指 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a`；参数解析宏核验自 `jsonrpc-utils-macros 0.3.0`；HTTP/TCP Server 核验自 `rpc/src/server.rs` 与 `axum 0.8.9`。

---

### 1.2 RPC 模块归属、开关、前置条件与传输层

> **【三项关键源码纠偏】**
> 1. **`generate_block` 在当前冻结基线中是严格零参方法**（`fn generate_block(&self) -> Result<H256>;`，`rpc/src/module/test.rs:173-174`），**并不存在**历史文档/旧版分支中的 `(block_assembler_message, block_assembler_advanced)` 参数！传入任意参数均报 `-32602`；
> 2. **`Miner` 模块启用需双条件同时满足**：`rpc.modules` 含 `"Miner"` **且** `[block_assembler]` 存在并通过 `Launcher::sanitize_block_assembler_config`（`ckb-bin/src/subcommand/run.rs:30-31`、`util/launcher/src/lib.rs:61-134`、`rpc/src/service_builder.rs:77-97`）；任一缺失时，**不仅 `get_block_template`，连同 `submit_block` 一并被注册为禁用方法返回 `-4`**（消息特含 ``and `block_assembler` ``）；
> 3. **`IntegrationTest` 模块强制绑定 `Pow::Dummy`**：只要 `rpc.modules` 包含 `"IntegrationTest"`，`ServiceBuilder::enable_integration_test`（`rpc/src/service_builder.rs:141-148`）立即执行 `assert_eq!(shared.consensus().pow, Pow::Dummy, "Only run integration test on Dummy PoW chain")`——在非 `Dummy` PoW 链开启会直接导致节点启动 **panic**！

| RPC 方法名 | 所属 `rpc.modules` | 源码定义与实现位置 | 默认 `ckb.toml` 是否启用 | 读写属性 | 特殊运行前提与无 `[block_assembler]` 表现 |
| --- | --- | --- | --- | :---: | --- |
| **`get_block_template`** | **`Miner`** | `rpc/src/module/miner.rs:136-142, 238-258` | 仅当 `rpc.modules` 含 `"Miner"` 且 `[block_assembler]` 合法 | `View`（读缓存模板） | 无 `[block_assembler]` 时整模块禁用返 **`-4`**；3 个可选参数被 `tx-pool/src/service.rs:811` 静默丢弃 |
| **`submit_block`** | **`Miner`** | `rpc/src/module/miner.rs:225-226, 260-377` | 同上（`resource/ckb.toml:185` 含 `"Miner"`，但模板默认注释 `[block_assembler]`） | `Mutator` | 无 `[block_assembler]` 时同样返 **`-4`**；全部业务拒收统一返废弃错误码 **`-3`（`Invalid`）** |
| **`generate_block`** | **`IntegrationTest`** | `rpc/src/module/test.rs:173-174, 661-669` | **默认否**（仅 `integration` 模板含，`ckb.toml:187`） | `Mutator` | 强制 `Pow::Dummy`；无 `[block_assembler]` 时不返 `-4`，而经 `test.rs:666` 返 **`-1 CKBInternalError`**（`"BlockAssembler disabled"`） |
| **`generate_epochs`** | **`IntegrationTest`** | `rpc/src/module/test.rs:225-229, 671-696` | 默认否 | `Mutator` | 强制 `Pow::Dummy`；无 `[block_assembler]` 时若 `target_epoch > current_epoch` 返 **`-1`**（若 `num_epochs == "0x0"` 零循环不调模板直接成功！） |
| **`generate_block_with_template`** | **`IntegrationTest`** | `rpc/src/module/test.rs:399-400, 710-717` | 默认否 | `Mutator` | 强制 `Pow::Dummy`；**不依赖 `[block_assembler]`**！无 `[block_assembler]` 仍可传手工模板产块；内部先调 `calculate_dao_field` |
| **`truncate`** | **`IntegrationTest`** | `rpc/src/module/test.rs:144-145, 629-659` | 默认否 | `Mutator` | 强制 `Pow::Dummy`；**不依赖 `[block_assembler]`**；仅接受当前主链上的块哈希（未知/侧链返 **`-3`**） |
| **`process_block_without_verify`** | **`IntegrationTest`** | `rpc/src/module/test.rs:111-112, 606-627` | 默认否 | `Mutator` | 强制 `Pow::Dummy`；**不依赖 `[block_assembler]`**；校验失败不返 JSON-RPC `error` 而返 **`null`**；`broadcast=true` 甚至在失败时也广播 |
| **`calculate_dao_field`** | **`IntegrationTest`** | `rpc/src/module/test.rs:502-503, 719-761` | 默认否 | `View` | 强制 `Pow::Dummy`；**不依赖 `[block_assembler]`**；`parent_hash` 不存在或 `DaoError` 触发 `.expect()` **panic**！ |

- **模块禁用统一错误契约（`-4`）**：`ServiceBuilder::update_disabled_methods`（`rpc/src/service_builder.rs:289-303`）在**所有入参反序列化之前**返回 code **`-4`**（`RPCError::RPCModuleIsDisabled`，`rpc/src/error.rs:51, 249-263`）：
  - `Miner` 模块禁用：`"RPCModuleIsDisabled: This RPC method is in the module \`Miner\`. Please modify \`rpc.modules\` and \`block_assembler\` in ckb.toml and restart the ckb node to enable it."`
  - `IntegrationTest` 模块禁用：`"RPCModuleIsDisabled: This RPC method is in the module \`IntegrationTest\`. Please modify \`rpc.modules\` in ckb.toml and restart the ckb node to enable it."`
- **废弃开关**：8 个接口均未标注 `deprecated.` 前缀，`rpc.enable_deprecated_rpc` 对本组无拦截影响。
- **传输层与体长限制**：全部支持 HTTP `POST`（`GET` 返 `405`，`rpc/src/server.rs:211-216`；`axum 0.8.9` 默认 `DefaultBodyLimit = 2 MiB` 返 `413 Payload Too Large`，`rpc.max_request_body_size` 未挂载）、WebSocket（`ws_listen_address`）、行分隔 TCP（`tcp_listen_address`，`LinesCodec` 硬编码 `2 MiB`）与 Batch（受 `rpc.rpc_batch_limit` 限制，超限返 `-32602`，`server.rs:275-282`）。

---

### 1.3 底层完整调用链

```text
HTTP/WS/TCP -> rpc/src/server.rs (2 MiB 限制 / -32700 JSON解析 / rpc_batch_limit -32602)
  -> ServiceBuilder 模块开关 (-4 RPCModuleIsDisabled 早于全部参数反序列化)
  -> #[rpc(openrpc)] 参数反序列化 (-32602):
       • 仅 get_block_template 含尾部 Option (3 个): 仅接受 Array/None，静默忽略第 4+ 多余位置参数
       • 其余 7 接口无尾部 Option (含零参 generate_block): 严格校验参数个数，多余参数返 -32602

[1] get_block_template(bytes_limit, proposals_limit, max_version)  [Miner] (miner.rs:238-258)
  └─ shared.get_block_template(bytes_limit, proposals_limit, max_version) (shared/src/shared.rs:397-405)
       └─ tx_pool.get_block_template(...) -> Message::BlockTemplate (tx-pool/src/service.rs:219-230, 809-817)
            ⚠️ arguments: (_bytes_limit, _proposals_limit, _max_version) 全部静默丢弃!
            └─ TxPoolService::get_block_template() (tx-pool/src/process.rs:69-77):
                 ├─ Some(block_assembler) -> block_assembler.get_current().await (block_assembler/mod.rs:485-488)
                 │    • 直接克隆缓存 current.template (由后台 update_blank/update_full/update_proposals/update_transactions/update_uncles 维护)
                 │    • 打包排序: package_proposals(max=1500, 排除叔块提案) + TxSelector::txs_to_commit(package fee rate 降序, 父先于子)
                 │    • ⚠️ FIND-02: remove_transaction 未通知 block_assembler -> 缓存可能残留已删交易/提案
                 └─ None -> InternalErrorKind::Config("BlockAssembler disabled") (-7 ConfigError，但 Miner 已被 -4 拦截)

[2] submit_block(work_id, block)  [Miner] (miner.rs:260-377)
  ├─ ⚠️ work_id: String 仅用于 debug!/info!/error! 日志，从不校验是否合法/存在/过期!
  ├─ block: packed::Block = block.into(); block = Arc::new(block.into_view()) (views.rs:935-940 -> extension.rs:33-64)
  │    ⚠️ into_view() 调用 reset_header_with_hashes，强制覆写 transactions_root / proposals_hash / extra_hash!
  ├─ HeaderVerifier::new(snapshot, consensus).verify(&header) (header_verifier.rs:30-50) [失败均经 handle_submit_error 返 -3]:
  │    1. PowVerifier (PowError::InvalidNonce)
  │    2. get_header_fields(&parent_hash) (UnknownParentError)
  │    3. NumberVerifier (number != parent + 1 -> NumberError)
  │    4. EpochVerifier (is_well_formed / is_successor_of -> EpochError)
  │    5. TimestampVerifier (<= median_time -> TooOld; > now + 15_000ms -> TooNew)  [不检 header.version!]
  ├─ snapshot.get_block_header(&parent_hash).is_none() -> -3 (并发快照防线)
  ├─ chain.blocking_process_block(block) [switch = None, 失败均返 -3]:
  │    ├─ [Stage A: ChainService::asynchronous_process_block] (chain/src/chain_service.rs:100-167):
  │    │    • block_number < 1 (非 genesis hash 返 Err; 同 genesis hash 返 Ok(false))
  │    │    • UnclesBodyVerifier (uncles<=2 / 叔块 proposals<=1500 / 叔块 proposals_hash / 叔块重复提案)
  │    │    • non_contextual_verify:
  │    │        BlockVerifier (block_verifier.rs:44-54):
  │    │          1. BlockProposalsLimitVerifier (<= 1_500)
  │    │          2. BlockBytesVerifier (serialized_size_without_uncle_proposals <= 597_000)
  │    │          3. UnclesBodyVerifier (复验)
  │    │          4. CellbaseVerifier (唯一且在 idx 0 / 输出<=1 / 空 data / 空 type / 合法 lock & witness / args 上限 / since==number)
  │    │          5. DuplicateVerifier (无重复 tx / 无重复 proposal)
  │    │          6. MerkleRootVerifier (因 into_view 已重置根，submit_block 路径恒过!)
  │    │        NonContextualBlockTxsVerifier (逐笔 tx 非上下文校验，无 512KB 交易大小限制!)
  │    │    • insert_block -> OrphanBroker::process_lonely_block (orphan_broker.rs:107-132)
  │    └─ [Stage B: ConsumeUnverifiedBlockProcessor::verify_block] (chain/src/verify.rs:209-432):
  │         • 查 parent_status != BLOCK_INVALID / parent_ext 存在且 verified != Some(false)
  │         • 若 ext.verified == Some(true) -> 提前返 Ok(false) (重复块幂等，不重广播!)
  │         • 若 ext.verified == Some(false) -> 返 Err("block previously verified failed")
  │         • 比较 cannon_total_difficulty > current_total_difficulty (new_best_block):
  │              ├─ true (推进主链或 Reorg): find_fork -> rollback -> reconcile_main_chain:
  │              │    resolve_block_transactions + ContextualBlockVerifier (contextual_block_verifier.rs:624-686):
  │              │      EpochVerifier -> UnclesVerifier -> TwoPhaseCommitVerifier -> DaoHeaderVerifier
  │              │      -> RewardVerifier -> BlockExtensionVerifier -> BlockTxsVerifier (cycles <= 3.5B)
  │              │    -> attach_block + attach_block_cell + MMR push + insert_ok_ext(txs_fees, cycles, txs_sizes)
  │              │    -> store_snapshot -> update_tx_pool_for_reorg (触发 update_blank -> reorg -> update_full) -> notify_new_block
  │              └─ false (侧链/叔块): ⚠️ 跳过 ContextualBlockVerifier! 仅存 ext(verified=None) -> notify_new_uncle -> 返 Ok(true)
  └─ if is_new: RelayV3 广播 CompactBlock + LightClient 推送 SendLastState -> Ok(header.hash())

[3] generate_block()  [IntegrationTest] (test.rs:661-669, 810-828)
  ├─ tx_pool.get_block_template(None, None, None) [通道错 -3; BlockAssembler disabled -> -1 CKBInternalError]
  └─ process_and_announce_block(block_template.into()):  [⚠️ 跳过 HeaderVerifier!]
       ├─ chain.blocking_process_block(block_view) [失败返 -1 CKBInternalError]
       └─ RelayV3 广播 CompactBlock -> Ok(header.hash())

[4] generate_epochs(num_epochs)  [IntegrationTest] (test.rs:671-696)
  ├─ target_epoch = current_epoch.to_rational() + EpochNumberWithFraction::from_full_value(num_epochs).to_rational()
  │    • from_full_value 调用 normalize(): length==0 时重写为 (number, 0, 1)，静默清零 index 且掩码丢弃 bit 56..63
  ├─ while current_epoch.to_rational() < target_epoch: (⚠️ 无迭代次数上限!)
  │    get_block_template(None, None, None) -> current_epoch = tpl.epoch -> process_and_announce_block(tpl.into())
  └─ Ok(current_epoch.full_value().into())

[5] calculate_dao_field(block_template)  [IntegrationTest] (test.rs:719-761)
  ├─ snapshot.get_block_header(&parent_hash).expect("parent header should be stored")  [⚠️ 未知 parent_hash 直接 PANIC!]
  ├─ txs = packed::Block::from(block_template).transactions() (cellbase + template.transactions)
  ├─ resolve_transaction(tx, &mut seen_inputs, OverlayCellProvider(TransactionsProvider, snapshot), snapshot)
  │    [解析失败优雅返 -32602 InvalidParams]
  └─ DaoCalculator::dao_field(rtxs, &parent_header).expect("dao calculation should be OK")  [⚠️ DaoError 直接 PANIC!]

[6] generate_block_with_template(block_template)  [IntegrationTest] (test.rs:710-717)
  ├─ dao_field = self.calculate_dao_field(block_template.clone())?  [继承上述 -32602 与 .expect() PANIC 边界]
  ├─ block_template.dao = dao_field; block = block_template.into() (自动 reset_header)
  └─ self.process_and_announce_block(block)  [跳过 HeaderVerifier; 失败返 -1]

[7] truncate(target_tip_hash)  [IntegrationTest] (test.rs:629-659 -> chain/src/verify.rs:867-907)
  ├─ 查 header 存在 (不存在 -> -3 "block not found") & snapshot.is_main_chain (侧链 -> -3 "block not on main chain")
  ├─ chain.truncate(header.hash()):
  │    • make_fork_for_truncate: detached_blocks = (target+1..=old_tip), attached_blocks = []
  │    • rollback (detach_block + detach_block_cell) + insert_tip_header + insert_current_epoch_ext
  │    • ⚠️ L886 循环 delete_block(fork.attached_blocks()) 为空操作，旧块体与 verified=Some(true) 仍留存 DB!
  │    • update_proposal_table + store_snapshot(new_snapshot)
  │    • ⚠️ 不调 notify_new_block! 不清 unverified_tip! Indexer/RichIndexer 滞留旧 Tip 直至新链 > old_tip!
  └─ tx_pool.clear_pool(new_snapshot):
       • 清 pool_map / conflicts_cache / committed_txs_hash_cache + 发 BlockAssemblerMessage::Reset
       • ⚠️ 不清 recent_reject / orphan / verify_queue!

[8] process_block_without_verify(data, broadcast)  [IntegrationTest] (test.rs:606-627)
  ├─ block = Arc::new(packed::Block::from(data).into_view())  [⚠️ 跳过 HeaderVerifier，但仍 reset_header]
  ├─ ret = chain.blocking_process_block_with_switch(block, Switch::DISABLE_ALL):
  │    • ⚠️ 仍执行: block_number < 1 校验 + UnclesBodyVerifier (chain_service.rs:105-139) + parent_status/ext 校验
  │    • ⚠️ 孤块陷阱: parent 不存在时入 orphan_blocks_broker 永不触发 callback -> 阻塞 RPC 线程!
  │    • 跳过: non_contextual_verify + resolve_block_transactions + ContextualBlockVerifier
  │    • 主链推进时 insert_ok_ext(..., None, None) -> txs_fees=[], cycles=None, txs_sizes=None
  ├─ if broadcast { RelayV3 广播 CompactBlock }  [⚠️ 在检查 ret.is_ok() 之前无条件执行!]
  └─ if ret.is_ok() { Ok(Some(block.hash())) } else { Ok(None) }  [⚠️ 失败返 JSON null 而非 error!]
```

---

### 1.4 8 接口完整入参契约总表

| 方法名 | 位置 | 参数名 | Rust / JSON 类型 | 必填 | 默认值（省略 / `null`） | 序列化与业务校验要点（源码依据） |
| --- | :---: | --- | --- | :---: | --- | --- |
| `get_block_template` | 0 | `bytes_limit` | `Option<Uint64>`（string \| `null`） | 可选 | `None`（实际恒用共识 `597_000`） | serde 严格校验 `Uint64`；业务层被 `service.rs:811` 忽略 |
| | 1 | `proposals_limit` | `Option<Uint64>`（string \| `null`） | 可选 | `None`（实际恒用共识 `1_500`） | serde 严格校验 `Uint64`；业务层被 `service.rs:811` 忽略 |
| | 2 | `max_version` | `Option<Version>`（`Option<Uint32>`） | 可选 | `None`（实际恒用共识 `0x0`） | serde 严格校验 `Uint32`；业务层被 `service.rs:811` 忽略；允许第 4+ 多余位置参数 |
| `submit_block` | 0 | `work_id` | `String`（JSON string） | **必填** | 无 | 仅限 JSON string，业务层不校验内容（仅记日志，`miner.rs:265,300,375`） |
| | 1 | `block` | `Block`（JSON object） | **必填** | 无 | `#[serde(deny_unknown_fields)]`（`blockchain.rs:981`）；`header`/`uncles[]`/`transactions[]` 均带 `deny_unknown_fields`；`extension` 带 `#[serde(default)]` 可省略 |
| `generate_block` | — | 无参数 | `[]` 或省略 `params` | — | — | **严格零参**（`test.rs:174`）；传入任意元素（含旧版 2 参或 `[null]`）均报 `-32602` |
| `generate_epochs` | 0 | `num_epochs` | `EpochNumberWithFraction`（`Uint64`） | **必填** | 无 | `0x` 编码 64 位无符号整数（低 24 位 `number`、中 16 位 `index`、高 16 位 `length`，bit 56..63 丢弃）；`length==0` 归一化为 `(number, 0, 1)` |
| `generate_block_with_template` | 0 | `block_template` | `BlockTemplate`（JSON object） | **必填** | 无 | **无 `#[serde(deny_unknown_fields)]`**（`block_template.rs:13`）；15 个必填字段 + 1 个 `#[serde(default)]` 可选 `extension`；嵌套 `data: Transaction` 与 `header: Header` 带 `deny_unknown_fields` |
| `truncate` | 0 | `target_tip_hash` | `H256`（JSON string） | **必填** | 无 | `0x` + 64 位 hex（大小写不敏感）；必须存在于 Store 且在当前主链上 |
| `process_block_without_verify` | 0 | `data` | `Block`（JSON object） | **必填** | 无 | 同 `submit_block` 的 `Block`（注意文档 `test.rs:39` 误写 `"in binary"`，实际是 JSON `Block` 对象！） |
| | 1 | `broadcast` | `bool`（JSON boolean） | **必填** | 无 | 严格 JSON 布尔 `true`/`false`，不可省略或传 `null` |
| `calculate_dao_field` | 0 | `block_template` | `BlockTemplate`（JSON object） | **必填** | 无 | 同 `generate_block_with_template` 的 `BlockTemplate` |

---

### 1.5 8 接口完整出参 Schema 总表

| 方法名 | Rust 返回类型 | JSON 返回类型 | 字段路径与精确约束（源码依据） |
| --- | --- | --- | --- |
| `get_block_template` | `BlockTemplate`（`util/jsonrpc-types/src/block_template.rs:14-98`） | `object`（非空） | **精确 16 键**（无 `skip_serializing_if`，`extension` 为 `null` 时显式输出 `"extension": null`）：`version` (`Uint32`)、`compact_target` (`Uint32`)、`current_time` (`Uint64`)、`number` (`Uint64`)、`epoch` (`Uint64`)、`parent_hash` (`H256`)、`cycles_limit` (`Uint64`)、`bytes_limit` (`Uint64`)、`uncles_count_limit` (`Uint64`)、`uncles` (`UncleTemplate[]`: `hash`/`required`/`proposals`/`header`)、`transactions` (`TransactionTemplate[]`: `hash`/`required=false`/`cycles`/`depends=null`/`data`)、`proposals` (`ProposalShortId[]`, `0x`+20 小写 hex)、`cellbase` (`CellbaseTemplate`: `hash`/`cycles=null`/`data`)、`work_id` (`Uint64`)、`dao` (`Byte32`)、`extension` (`JsonBytes \| null`) |
| `submit_block` | `H256`（`miner.rs:226`） | `string` | `0x` + 64 位全小写 hex，等于 `into_view()` **重置头根后**的新区块哈希 |
| `generate_block` | `H256`（`test.rs:174`） | `string` | `0x` + 64 位全小写 hex，生成区块哈希 |
| `generate_epochs` | `EpochNumberWithFraction`（`test.rs:229`） | `string` | `Uint64` hex（`0x` 前缀全小写无冗余前导零），编码推进后最新 tip 的 `(length<<40 \| index<<24 \| number)` |
| `generate_block_with_template` | `H256`（`test.rs:400`） | `string` | `0x` + 64 位全小写 hex，附加重算 `dao` 并重置头根后的新区块哈希 |
| `truncate` | `()`（`test.rs:145`） | `null` | 成功恒返回 JSON `null` |
| `process_block_without_verify` | `Option<H256>`（`test.rs:112`） | `string \| null` | 链处理成功（含重复已验证块 `Ok(false)`）返 `0x`+64 小写 hex 区块哈希；链处理报错返 JSON **`null`**（绝不返 JSON-RPC `error`） |
| `calculate_dao_field` | `Byte32`（`test.rs:503`） | `string` | `0x` + 64 位全小写 hex，32 字节打包 4 个小端 `u64`：`ar[0..8] \| c[8..16] \| s[16..24] \| u[24..32]` |

---

## 2. 入参逐字段边界分析表

> 共 **24 个** 原子测试点（`CMM-IN-01` ~ `CMM-IN-24`）。除 `CMM-IN-23` 优先级哨兵外，所有负向用例均严格执行「单错隔离原则」，确保触发错误精确来自目标校验点。

| 测试点 ID | 适用接口 / 目标字段 | 输入构造（JSON-RPC `params` 或 HTTP body） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CMM-IN-01` | 全部 8 接口（协议层） | 畸形 JSON body、非法 UTF-8 字节流、`params` 为标量（`"abc"`/`123`/`true`）、HTTP `GET /` 请求 | 传输与帧解析异常 | 畸形 JSON / 非 UTF-8 返 HTTP 200 + code `-32700`（`Parse error`，`rpc/src/server.rs:231-255`）；标量 `params` 返回 `-32600`（`Invalid request`）；HTTP `GET` 返 `405 Method Not Allowed`（`server.rs:211-216`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_01_protocol_framing_and_http_get` → `_assert_protocol_framing` |
| `CMM-IN-02` | 6 个带必填参接口（`submit_block` / `generate_epochs` / `generate_block_with_template` / `truncate` / `process_block_without_verify` / `calculate_dao_field`） | (a) `params: []`、省略 `params`、2 参接口仅传 1 参（`submit_block(["0x0"])`、`process_block_without_verify([blk])`）；<br>(b) `Params::Map`（如 `{"target_tip_hash": "..."}`、`{"work_id": "0x0", "block": {...}}`） | 缺必填参 & 不支持 `Params::Map` | 全部返回 code **`-32602`**（`Invalid params`，`jsonrpc-utils-macros` 仅接受位置数组，拒绝 `Map` 与缺参） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_02_required_params_missing_and_params_map` → `assert_jsonrpc_error(-32602)` |
| `CMM-IN-03` | 全部 8 接口（多余位置参数不对称契约） | (a) 含尾部 `Option` 接口：`get_block_template([null, null, null, "extra", 123])`；<br>(b) 无尾部 `Option` 7 接口分别在末尾追加 `"extra"`（如 `submit_block([wid, blk, "extra"])`、`truncate([h, "extra"])`、`generate_epochs(["0x0", "extra"])`、`process_block_without_verify([blk, false, "extra"])`、`calculate_dao_field([tpl, "extra"])`、`generate_block_with_template([tpl, "extra"])`） | 宏层位置参数个数不对称边界 | (a) **`get_block_template` 静默忽略第 4+ 参数并成功返回有效模板**；<br>(b) 其余 7 接口严格校验元组长度，全部返回 **`-32602`** | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_03_extra_positional_arg_asymmetry_all_8_methods` → `assert_jsonrpc_error(-32602)` |
| `CMM-IN-04` | `generate_block`（严格零参边界） | (a) `params: []` 与省略 `params` 字段（`Params::None`）；<br>(b) `params: [null]`、`[null, null]`、`["0x", false]`（历史签名误用！）、`["0x1234"]`、`{}` | 零参合法等价类 vs 非法/旧签名参数 | (a) 成功产块并返回 `H256`；<br>(b) 全部返回 **`-32602`**（实证 `rpc/src/module/test.rs:174` 为零参签名 `fn generate_block(&self)`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_04_generate_block_strict_zero_param` → `assert_jsonrpc_error(-32602)` |
| `CMM-IN-05` | `get_block_template`（3 个 `Option` 缺省组合等价类） | 同一静止链态下依次调用：`params` 省略、`[]`、`[null]`、`[null, null]`、`[null, null, null]`、`["0x91c08"]`、`["0x91c08", null]` | `Option<T>` 省略与 `null` 等价类 | 全部成功返回完全相同的缓存 `BlockTemplate`（同一 `work_id`、`bytes_limit == "0x91c08"`、`version == "0x0"`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_05_get_block_template_default_equivalences` → `base['bytes_limit'] == '0x91c08'` |
| `CMM-IN-06` | `get_block_template` `bytes_limit`（`Option<Uint64>` 极值与静默忽略） | 在池内存在 `proposed` 交易（可打包入块）时分别传：`["0x0"]`、`["0x1"]`、`["0x91c08"]` (`597_000`)、`["0x91c09"]` (`597_001`)、`["0xffffffffffffffff"]` (`u64::MAX`) 及 `["0x+1"]` | 业务极值与源码静默丢弃实证 | **全部成功不报错**！因 `tx-pool/src/service.rs:811` 丢弃 `_bytes_limit`：返回 `result.bytes_limit` 恒为 `"0x91c08"`（`597_000`），`"0x0"`/`"0x1"` **不会**清空 `transactions`；`"0x+1"` 因 `u64::from_str_radix` 放行 | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_06_get_block_template_bytes_limit_silently_dropped` → `tpl['bytes_limit'] == '0x91c08'` |
| `CMM-IN-07` | `get_block_template` `proposals_limit` & `max_version`（合法极值与静默忽略） | 在池内有 `pending` 交易时分别传：`proposals_limit ∈ {"0x0", "0x1", "0x5dc"(1500), "0x5dd"(1501), "0xffffffffffffffff"}`；`max_version ∈ {"0x0", "0x1", "0xffffffff"(u32::MAX)}` | 业务极值与源码静默丢弃实证 | **全部成功不报错**！因 `service.rs:811` 丢弃 `_proposals_limit`/`_max_version`：`proposals_limit = "0x0"` 仍返回池内全部提案；`max_version = "0x1"`/`"0xffffffff"` 返回 `version` 恒为 `"0x0"` | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_07_get_block_template_proposals_and_version_silently_dropped` → `tpl['proposals'] == base['proposals']` |
| `CMM-IN-08` | `get_block_template` 三参非法编码与溢出 | 单错注入：冗余前导零 `"0x00"`/`"0x01"`、缺 `0x` `"100"`、大写 `"0X1"`、仅 `"0x"`/`""`、负号 `"-0x1"`/`"0x-1"`、非 hex `"0xg"`、裸数字 `0`/`597000`、布尔/对象/数组；溢出 `bytes_limit`/`proposals_limit = "0x10000000000000000"` (`u64::MAX+1`)、`max_version = "0x100000000"` (`u32::MAX+1`) | `Uint64` / `Uint32` 格式与溢出边界 | 全部在 serde 层拦截返 **`-32602`**（`util/jsonrpc-types/src/uints.rs:58-82`），证明参数虽在业务层被忽略但反序列化校验仍严格生效 | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_08_get_block_template_invalid_uint_params` → `assert_jsonrpc_error(-32602)` |
| `CMM-IN-09` | `submit_block` `work_id`（`String` 边界与无校验特性） | 分别传入：(a) 模板真实 `work_id`；(b) 已过期旧 `work_id`；(c) 不存在数字串 `"0x999999"`；(d) 空串 `""`；(e) 非数字字符串 `"work_id_example"` / `"测试-work"`；(f) 非 string 类型 `null`/`0`/`true`/`[]`/`{}` | `String` 等价类 vs 类型异常 | (a)–(e) **全部通过校验并成功提交区块**（实证 `miner.rs:260-377` 仅把 `work_id` 用于日志）；<br>(f) serde 层拦截返 **`-32602`** | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_09_submit_block_work_id_boundaries` → `assert_jsonrpc_error(-32602)` |
| `CMM-IN-10` | `submit_block` & `process_block_without_verify` `Block` `deny_unknown_fields` 与 `extension` | (a) 直接传含 `header.hash` 的 `BlockView`；<br>(b) 分别在 `Block`、`Header`、`UncleBlock`、`Transaction` 中插入 `"extra": "0x0"`；<br>(c) `Block.extension` 分别省略、显式 `null`、合法 32B `JsonBytes` | `#[serde(deny_unknown_fields)]` 与 `#[serde(default)]` | (a)(b) 均因 `#[serde(deny_unknown_fields)]`（`blockchain.rs:389,737,909,981`）返 **`-32602`**（message 含 `"unknown field"`）；<br>(c) 省略与 `null` 反序列化等价为 `None`（RFC0044 激活后 `submit_block` 报 `NoBlockExtension`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_10_block_deny_unknown_fields_and_extension` → `assert_jsonrpc_error(-32602)` |
| `CMM-IN-11` | `Block` 缺必填字段与嵌套 7 类通用类型边界 | 单错注入：(a) 缺 `header`/`uncles`/`transactions`/`proposals`；(b) `Header` 缺 11 必填字段之一；(c) `nonce` (`Uint128`) 边界 `"0x0"` / `"0xffffffffffffffffffffffffffffffff"` (`u128::MAX`) vs 溢出 `"0x100000000000000000000000000000000"`；(d) `version`/`compact_target` (`Uint32`)、`timestamp`/`number`/`epoch` (`Uint64`)、`parent_hash`/`dao` (`H256`/`Byte32`)、`proposals[]` (`ProposalShortId` 必须 `0x` + 20 位 hex = 10B，测 18/19/21/22 位与非法字符) | 结构体完整性与 `Uint128`/`ProposalShortId` 边界 | `u128::MAX` 合法；所有缺字段、溢出、错长（含 `ProposalShortId != 20 hex`）与非法类型均在 serde 层返 **`-32602`** | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_11_block_missing_fields_and_nested_type_boundaries` → `assert_jsonrpc_error(-32602)` |
| `CMM-IN-12` | `submit_block` `HeaderVerifier` 拒收-A（PoW / 孤块 / 创世） | 单错构造：(a) 非 Dummy PoW 链错误 `nonce`；(b) `parent_hash` 为不存在哈希（孤块）；(c) 提交 `number = "0x0"` 块（含原创世块与伪造创世块） | `PowVerifier` & `UnknownParentError` | 均在 `HeaderVerifier`（`header_verifier.rs:34-40`）拦截经 `handle_submit_error` 返 **`-3`**（`RPCError::Invalid`）：(a) `Pow(InvalidNonce)`；(b)(c) `UnknownParentError`（因 genesis `parent_hash = 0x00..00` 不在 Store） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_submit_block_consensus_rejections` → `_assert_header_rejection_cases`<br>- [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_aux_eaglesong_pow_and_into_view_sentinel` → `_assert_eaglesong_clean_pow_reject` |
| `CMM-IN-13` | `submit_block` `HeaderVerifier` 拒收-B（高度/Epoch/时间/版本） | 单错修改模板构造合法块：(a) `number = parent + 2` 或 `parent`；(b) `epoch` `length == 0` (`"0x1"`) 或 `index >= length` (`"0x20002000001"`)；(c) `epoch` 不连续（跨跳 `index + 2`）；(d) `timestamp == median_time` 与 `median_time - 1`；(e) `timestamp == now + 15_001ms`（超 `ALLOWED_FUTURE_BLOCKTIME`）；(f) 正向对照：`header.version = "0x1"` / `"0xffffffff"` | `Number`/`Epoch`/`Timestamp` 边界 + CKB2023 `version` | (a)–(e) 均返 **`-3`**，分别精确命中 `NumberError`、`Epoch(Malformed)`、`Epoch(NonContinuous)`、`Timestamp(BlockTimeTooOld)`、`Timestamp(BlockTimeTooNew)`（`header_verifier.rs:41-48, 80-94, 112-146`）；<br>(f) **正向成功上链**（CKB2023 放开块版本，`verification/src/tests/header_verifier.rs:45-57`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_submit_block_consensus_rejections` → `_assert_header_rejection_cases` |
| `CMM-IN-14` | `submit_block` `BlockVerifier` 非上下文拒收（Cellbase / 重复） | 单错构造：(a) `transactions: []` 或 2 笔 cellbase；(b) cellbase 放索引 1、普通 tx 放索引 0；(c) cellbase 2 个 output 或 `outputs.len() != outputs_data.len()`；(d) cellbase 非空 `outputs_data` (`"0x01"`)；(e) cellbase 含非空 `type` script；(f) cellbase witness 缺失/畸形 molecule/非法 `hash_type` (`0xff`)；(g) cellbase output lock 非法 `hash_type`；(h) cellbase input `since != block.number`；(i) 块内重复 `transactions` 或重复 `proposals` | `CellbaseVerifier` & `DuplicateVerifier` 全分支 | 全部经 `BlockVerifier`（`block_verifier.rs:131-256`）拒收返 **`-3`**，依次命中 `Cellbase(InvalidQuantity / InvalidPosition / InvalidOutputQuantity / InvalidOutputData / InvalidWitness / InvalidTypeScript / InvalidOutputLock / InvalidInput)` 与 `Block(CommitTransactionDuplicate / ProposalTransactionDuplicate)` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_submit_block_consensus_rejections` → `_assert_block_verifier_rejections` |
| `CMM-IN-15` | `submit_block` 叔块拒收（`UnclesBodyVerifier` & `UnclesVerifier`） | 单错构造：(a) 3 个叔块（超 `max_uncles_num=2`）；(b) 叔块 `proposals.len() == 1501`；(c) 叔块 `proposals_hash` 篡改；(d) 叔块含重复 proposal；(e) 叔块跨 epoch 或错 `compact_target`；(f) `uncle.number >= block.number`；(g) 叔块父块既非主链祖先亦非先前叔块；(h) 块内重复同一叔块；(i) 叔块已在主链或已被祖先块包含为叔块 | 叔块 9 类共识拒收规则 | 全部返 **`-3`**，分别精确命中 `Uncles(OverCount / ExceededMaximumProposalsLimit / ProposalsHash / ProposalDuplicate / InvalidTarget / InvalidDifficultyEpoch / InvalidNumber / DescendantLimit / Duplicate / DoubleInclusion)`（`block_verifier.rs:74-110`、`uncles_verifier.rs:43-134`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_submit_block_consensus_rejections` → `_assert_uncle_verifier_rejections` + `_assert_submit_err` |
| `CMM-IN-16` | `submit_block` `ContextualBlockVerifier` 拒收（提案/DAO/奖励/扩展/交易） | 单错构造：(a) 直接打包未在 `[w_close, w_far]` 提案的交易；(b) 篡改 `header.dao` 任意 1 字节；(c) 篡改 cellbase 奖励金额 `±1` shannon 或篡改奖励目标 `lock`（含 `number <= finalization_delay_length` 时强行带输出）；(d) RFC0044 激活后 `extension` 缺失 / `"0x"` / 31B / 97B / 篡改前 32B MMR 根；(e) 块内含双花输入、消费未知 Cell、错 `header_dep` 或脚本返回非零的交易 | 上下文共识 7 类校验规则 | 全部返 **`-3`**，精确命中 `Commit(Invalid)`、`Block(InvalidDAO)`、`Cellbase(InvalidRewardAmount / InvalidRewardTarget)`、`Block(NoBlockExtension / EmptyBlockExtension / InvalidBlockExtension / ExceededMaximumBlockExtensionBytes / InvalidChainRoot)`、`OutPoint(...)` 与 `BlockTransactionsError`（`contextual_block_verifier.rs:147-686`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_submit_block_consensus_rejections` → `_assert_contextual_verifier_rejections` + `_assert_proposed_window_tx_and_doublespend_rejections` |
| `CMM-IN-17` | `submit_block` `into_view()` 静默覆写头根哨兵 | 基于合法模板组装 `Block`，故意将 `header.transactions_root`、`header.proposals_hash`、`header.extra_hash` 篡改为全零或任意错误 `H256`：(a) 在 Dummy PoW 链调用 `submit_block`；(b) 在非 Dummy（Eaglesong）PoW 链（分别使用有效和无效 `nonce`）调用 `submit_block` | 源码隐蔽行为（`views.rs:935-940`） | (a) **Dummy 链成功上链！**`miner.rs:262` `into_view()` 调用 `reset_header_with_hashes`（`extension.rs:33-64`）静默覆写了三字段并产出新 `block_hash`，不会触发 `TransactionsRoot`/`ProposalTransactionsHash`/`InvalidExtraHash`；<br>(b) **Eaglesong 链按重算的头判定 PoW**：无效 nonce 返 `-3 Pow(InvalidNonce)`，有效 nonce 上链后逐字段比对三根与新区块哈希 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_into_view_epoch_boundary_and_econ_delay` → `_assert_into_view_rewrote_only_three_roots`<br>- [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_aux_eaglesong_pow_and_into_view_sentinel` → `_assert_eaglesong_tampered_roots_into_view` |
| `CMM-IN-18` | `generate_epochs` `num_epochs` 合法等价类与归一化边界 | 分别传入：(a) `"0x0"` 与 `"0x10000000000"` (`0 + 0/1`)；(b) 整数简化 `"0x1"`、`"0x2"`（`length=0` 归一化为 `(n,0,1)`）；(c) 标准分数 `"0x20001000000"` (`1/2`)、`"0x40001000001"` (`1+1/4`)；(d) 边缘归一化：`"0x5000001"` (`length=0, index=5, number=1`)、`"0x20003000000"` (`index=3 > length=2`, 即 `1.5`)、`"0xff00000000000001"`（bit 56..63 非零） | 位域编码与 `normalize()` 边界 | (a) 零循环不产块，直接返回当前 epoch；(b)(c) 精确按有理数推进；(d) `length=0, index=5` 经 `normalize()`（`extras.rs:514-520`）静默清零 `index` 仅推进 `1` epoch；`3/2` 推进 `1.5` epoch；高 8 位被掩码丢弃仅推进 `1` epoch，全部不报错 | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_18_generate_epochs_valid_equivalences_and_normalize` → `unpack_epoch_number_with_fraction(int(res_one, 16)) == unpack_epoch_number_with_fraction(int(client.get_tip_header()['epoch'], 16))` |
| `CMM-IN-19` | `generate_epochs` `num_epochs` 非法编码与溢出 | 单错注入：冗余前导零 `"0x00"`/`"0x02"`、缺 `0x` `"2"`、大写 `"0X2"`、仅 `"0x"`/`""`、负数 `"-0x1"`、非 hex `"0x2g"`、裸数字 `2`、`null`/`true`/`[]`/`{}`、溢出 `"0x10000000000000000"` (`u64::MAX+1`)；另哨兵 `"0x+1"` | `Uint64` 异常与正号特性 | 全部非法输入在 serde 层返 **`-32602`**；`"0x+1"` 受 `from_str_radix` 影响放行并推进 1 epoch（注：超大合法值如 `"0xffffff"` 无上界防护会长时间循环，不可在常规套件直接调用） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_19_generate_epochs_invalid_uint64_and_plus_sign` → `assert_jsonrpc_error(-32602)` |
| `CMM-IN-20` | `generate_block_with_template` & `calculate_dao_field` `BlockTemplate` 边界 | (a) 全 16 字段合法模板；(b) 省略 `extension` 字段；(c) 在顶层 `BlockTemplate`、`cellbase`、`transactions[0]`、`uncles[0]` 注入未知字段 `"extra": 1`；(d) 在嵌套 `cellbase.data` (`Transaction`) 或 `uncles[0].header` (`Header`) 注入未知字段；(e) 逐一缺失 15 个必填字段或传错类型 | serde `deny_unknown_fields` 层次不对称 | (a)(b) 通过；<br>(c) **静默忽略未知字段并成功！**（`block_template.rs:13,174,208,229` 未标 `deny_unknown_fields`）；<br>(d)(e) 返 **`-32602`**（`Transaction`/`Header` 标注了 `deny_unknown_fields`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_20_block_template_serde_asymmetry_and_required_fields` → `assert_jsonrpc_error(-32602)` |
| `CMM-IN-21` | `truncate` `target_tip_hash`（`H256` 格式与业务拒收） | (a) 全大写 / 混合大小写合法主链块哈希；(b) 缺 `0x` / `"0X"` / 63 位 / 65 位 / 非 hex / 前后空白 / 10KB 超长串 / `null` / `0` / `{}`；(c) 不存在哈希（含全零 `0x00..00` 与全 F `0xff..ff`）；(d) 合法侧链（fork）块哈希 | `H256` 通用边界 + Store 主链检查 | (a) 大小写不敏感，成功回退返 `null`；<br>(b) O(1) 返 **`-32602`**；<br>(c) 返 **`-3`**（`"Invalid: block not found"`，`test.rs:635`）；<br>(d) 返 **`-3`**（`"Invalid: block not on main chain"`，`test.rs:640`） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_21_truncate_h256_case_and_business_rejections` → `assert_jsonrpc_error(-32602)` |
| `CMM-IN-22` | `process_block_without_verify` `broadcast` 与 `data` 类型边界 | (a) `broadcast = true` 与 `false`；(b) `broadcast` 传 `null`/`0`/`1`/`"true"`/`"false"`/`[]`/`{}`；(c) `data` 传 hex 字符串（对照 `test.rs:39` 过时注释 `"in binary"`！）或 `null` | `bool` 严格类型 + 文档纠偏 | (a) 通过；<br>(b)(c) 均在 serde 层返 **`-32602`**（实证 `data` 是 JSON `Block` 对象而非二进制 hex 字符串） | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_22_process_block_without_verify_types_and_doc_correction` → `assert_jsonrpc_error(-32602)` |
| `CMM-IN-23` | 全链路校验优先级哨兵 `P` | 单用例组合双错验证严格分层优先级：<br>(a) 禁用 `Miner`/`IntegrationTest` + 畸形参数 -> `-4`；<br>(b) `submit_block([123, bad_block])` -> 左参 `work_id` `-32602`；<br>(c) `submit_block` 未知 `parent_hash` + 超 `597_001B` -> `HeaderVerifier` `UnknownParentError` 早于 `BlockBytesVerifier`；<br>(d) `submit_block` 超过 `1500` proposals + 超 `597_001B` -> `BlockProposalsLimitVerifier` 早于 `BlockBytesVerifier`；<br>(e) `submit_block` 非法 `dao` + 非法 cellbase witness -> `CellbaseVerifier`（非上下文）早于 `DaoHeaderVerifier`（上下文） | 跨层流水线优先级 `P` | 严格锁定源码执行序：`Module(-4) > JSON(-32700) > Serde左到右(-32602) > HeaderVerifier(Pow>UnknownParent>Number>Epoch>Timestamp) > ChainService(Genesis>UnclesBody>BlockProposalsLimit>BlockBytes>Cellbase>Duplicate>NonCtxTxs) > Contextual(Epoch>Uncles>TwoPhaseCommit>Dao>Reward>Extension>BlockTxs)` | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg2_rpc_module_disable_matrix` → `_assert_disabled_module_methods` + `assert_jsonrpc_error(-4)` + `token in msg`<br>- [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_in_23_validation_pipeline_priority_sentinels` → `assert_jsonrpc_error(-32602)` |
| `CMM-IN-24` | `calculate_dao_field` & `generate_block_with_template` 解析失败 vs `.expect()` Panic 边界 | (a) 模板 `transactions` 含消费未知 Cell / 块内双花同一 input / 无效 `header_dep` 的交易；<br>(b) 模板 `parent_hash` 为不存在的 `H256`（或触发 `DaoError` 异常）；<br>随后立刻对同节点发送正常 `get_tip_block_number` 健康探针 | 优雅错误 `-32602` vs 源码 `.expect()` Panic 隔离 | (a) 两个接口均优雅返 **`-32602`**（`InvalidParams`，`test.rs:750`）；<br>(b) 命中 `test.rs:724` / `758` `.expect(...)` 导致单次 RPC tokio 任务 panic（服务端连接重置或 500 异常，非标准 JSON-RPC 错误），但节点主进程存活且后续正常请求可继续响应（记录为高危源码缺陷，见第 7 节） | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::test_calculate_dao_field_invalid_params_vs_expect_panic` → `assert_jsonrpc_error(-32602)` |

---

## 3. 出参逐字段状态分析表与核心真值矩阵

### 3.1 四大出块写入口校验与行为真值矩阵（`submit_block` × `generate_block` × `generate_block_with_template` × `process_block_without_verify`）

> 本表逐行核验自 `rpc/src/module/miner.rs`、`rpc/src/module/test.rs`、`chain/src/chain_service.rs`、`chain/src/verify.rs` 与 `verification/contextual/src/contextual_block_verifier.rs`。**标注 `⚠️` 的单元格为源码级反直觉分歧点**，必须在黑盒测试中显式锁定。

| 校验阶段 / 行为维度 | `submit_block(work_id, blk)` | `generate_block()` | `generate_block_with_template(tpl)` | `process_block_without_verify(blk, bcast)` | 源码依据 |
| --- | --- | --- | --- | --- | --- |
| 所需 `rpc.modules` | `Miner` **+ 合法 `[block_assembler]`** | `IntegrationTest` + `[block_assembler]` + `Pow::Dummy` | `IntegrationTest` + `Pow::Dummy`（不需 `[block_assembler]`） | `IntegrationTest` + `Pow::Dummy`（不需 `[block_assembler]`） | `service_builder.rs:77-97,141-163` |
| `into_view()` 重置 `transactions_root` / `proposals_hash` / `extra_hash` | **⚠️ 是（静默覆写！）** | 是（`BlockTemplate::into` + `into_view`） | 是（自动重算 `dao` + 重置三根） | **⚠️ 是（静默覆写！）** | `miner.rs:262`、`test.rs:608,715,811`、`views.rs:935-940` |
| `HeaderVerifier`（PoW / UnknownParent / Number / Epoch / Timestamp） | **强制执行**（失败返 `-3`） | **⚠️ 跳过！** | **⚠️ 跳过！**（容忍非法 `current_time`） | **⚠️ 跳过！** | `miner.rs:275` vs `test.rs:610,816` |
| `block_number < 1` 创世校验 | 先被 `HeaderVerifier` 拦截（`UnknownParent`） | 经 `ChainService` 执行 | 经 `ChainService` 执行 | **⚠️ 仍强制执行！**（非创世返 `null`） | `chain_service.rs:105-123` |
| **`UnclesBodyVerifier`**（叔块数/提案数/哈希/重复） | 执行（返 `-3`） | 执行（返 `-1`） | 执行（返 `-1`） | **⚠️ 仍强制执行！**（失败返 `null`，不受 `DISABLE_ALL` 跳过！） | `chain_service.rs:125-139` |
| `BlockVerifier`（`597KB`/`1500` 提案/Cellbase/重复） & `NonContextualBlockTxsVerifier` | 执行（返 `-3`） | 执行（返 `-1`） | 执行（返 `-1`） | **跳过**（`Switch::DISABLE_ALL`） | `chain_service.rs:141-154` |
| 父块缺失（孤块） | `HeaderVerifier` 立即返 `-3 UnknownParent` | 模板取自当前 tip，不发生 | 入孤块池**阻塞**（若篡改 `parent_hash`，`calculate_dao_field` 先 panic） | **⚠️ 入孤块池永久阻塞 RPC 线程直至父块到达或过期！** | `orphan_broker.rs:121-123`、`chain_controller.rs:104` |
| `ContextualBlockVerifier`（Epoch/Uncles/2PC/DAO/Reward/Ext/Scripts/Cycles） | 主链执行（返 `-3`）；**⚠️ 侧链跳过延迟至 Reorg！** | 执行（返 `-1`） | 执行（返 `-1`） | **跳过**（`Switch::DISABLE_ALL`） | `verify.rs:332-358, 645, 718-724` |
| `BlockExt` 落盘元数据（`txs_fees`/`cycles`/`txs_sizes`） | 主链完整落盘；侧链 `verified=None` | 完整落盘 | 完整落盘 | **⚠️ `txs_fees=[]`, `cycles=None`, `txs_sizes=None`!** | `verify.rs:686-692, 723, 758-777` |
| 业务验证失败返回形式 | **JSON-RPC Error `-3` (`Invalid`)** | **JSON-RPC Error `-1` (`CKBInternalError`)** | **JSON-RPC Error `-1`**（`calculate_dao_field` 解析错返 `-32602` / 未知父块 panic） | **⚠️ `Ok(None)`（JSON `null`，非 Error！）** | `miner.rs:376`、`test.rs:625,750,818` |
| P2P 广播条件 | 仅 `is_new == true` 时广播 `RelayV3` + `LightClient` | 仅 `blocking_process_block` `Ok` 时广播 `RelayV3` | 同左 | **⚠️ `broadcast==true` 时在检查 `ret.is_ok()` 之前无条件广播 `RelayV3`！** | `miner.rs:308-368`、`test.rs:612-620,821-825` |

---

### 3.2 `truncate` 跨域级联副作用真值矩阵（域 1 × 域 2 × 域 3 × 域 5）

| 状态域 / 底层组件 | `truncate(target_tip_hash)` 后的即时真实状态 | 源码依据 | 关键风险 / 后续恢复条件 |
| --- | --- | --- | --- |
| **域 1：`Snapshot` & 主链索引** | `tip_header`、`tip_number`、`total_difficulty`、`epoch_ext`、`proposals` 立即回退至 `target`；`COLUMN_INDEX`/`COLUMN_TRANSACTION_INFO`/`COLUMN_UNCLES`/`COLUMN_CELL` 回滚至 `target` 态 | `chain/src/verify.rs:880-905`、`store/src/transaction.rs:299-309` | 被花费的旧 UTXO 恢复 `"live"`，被截断块新产 UTXO 变 `"unknown"` |
| **域 1：被截断块体与 `BlockExt`** | **⚠️ 未删除！** `verify.rs:886-888` 遍历空的 `fork.attached_blocks()`，被截断块的 Header/Body/Ext（含 `verified = Some(true)`）仍留存 RocksDB | `chain/src/verify.rs:886-888` | `get_fork_block` 仍可读；**重新 `submit_block` 原被截断块会命中 `ext.verified == Some(true)` 返 `Ok(false)` 无法重新接回主链！** |
| **域 2：`pool_map` & `BlockAssembler`** | 经 `tx_pool.clear_pool(new_snapshot)` 立即清空 `pool_map` / `conflicts_cache` / `committed_txs_hash_cache`，并发送 `BlockAssemblerMessage::Reset` 立即重置 `get_block_template` | `rpc/src/module/test.rs:651-656`、`tx-pool/src/process.rs:924-938` | `tx_pool_info().tip_number == target`，池内 `pending`/`proposed` 归零 |
| **域 2：`recent_reject` / `orphan` / `verify_queue`** | **⚠️ 均不清空！** | `tx-pool/src/pool.rs:515-521`、`process.rs:924-928` | 原已 `rejected` 交易保持 `"rejected"`；`orphan`/`verify_queue` 计数不变 |
| **域 3：`Indexer` / `RichIndexer`** | **⚠️ 不立即回滚！** `get_indexer_tip()` 滞留于截断前旧高度 `old_tip`，`get_cells` 残留已被截断的幽灵 Cell！ | `chain/src/verify.rs:867-907`（无 `notify_new_block`）、`util/indexer-sync/src/lib.rs:149-182` | 仅当后续挖新块达到 **`old_tip + 1`** 时，`get_block_by_number(old_tip + 1)` 返回 `Some(new_blk)` 且 `parent_hash != old_hash`，才触发 `indexer.rollback()` 级联修复 |
| **域 5：`Subscription` & `[notify]`** | **不推送任何事件！**（不调 `notify_controller.notify_new_block`） | `chain/src/verify.rs:867-907` | 订阅 `new_tip_header`/`new_tip_block` 的客户端不会感知回退，直到新块产出 |

---

### 3.3 跨接口一致性 Oracle 清单（挂钩 `INV-*`）

| 挂钩不变量 ID | 校验维度 | 交叉比对 RPC 接口 | 必须满足的精确不变量 |
| --- | --- | --- | --- |
| **`INV-CHAIN-01`** | 主链 Tip 与区块头视图一致 | `submit_block` / `generate_block` / `generate_epochs` / `generate_block_with_template` / `truncate` / `process_block_without_verify` ↔ `get_tip_block_number` / `get_tip_header` / `get_block_hash` / `get_block_by_number` | 每次主链推进或截断后，返回哈希（或 `target_tip_hash`）与 `get_tip_header().hash`、`get_block_hash(tip)`、`get_block_by_number(tip).header.hash` 100% 相等 |
| **`INV-CHAIN-02`** | 块内交易、Cycles 与 DAO 真值 | `submit_block` / `generate_block_with_template` / `calculate_dao_field` ↔ `get_block(with_cycles=true)` / `get_transaction` / `get_fee_rate_statistics` | 正常验证块内 `i >= 1` 交易满足 `get_block(with_cycles=true).cycles[i-1] == get_transaction.cycles` 且 `header.dao == calculate_dao_field(tpl)`；`process_block_without_verify` 上链块满足 `cycles == null` 且 `get_fee_rate_statistics` 跳过 |
| **`INV-CHAIN-03`** | 侧链块与被截断块隔离 | `submit_block`（侧链） / `truncate` ↔ `get_fork_block` / `get_transaction` / `get_live_cell` | 侧链块与被截断块经 `get_fork_block` 可见，但其独有交易在 `get_transaction` 严格返 `"unknown"`，输出在 `get_live_cell` 严格返 `"unknown"` |
| **`INV-POOL-01` / `INV-POOL-02` / `INV-POOL-05`** | 块提交/回滚与交易池联动 | `submit_block` / `generate_block` / `truncate` ↔ `tx_pool_info` / `get_raw_tx_pool(true)` / `get_transaction` | 交易打包上链后从池移除并转 `"committed"`；`truncate` 清 `pool_map` 但不抹除既有 `recent_reject`；Reorg 拆离交易若合法经 `readd_detached_tx` 回池 |
| **`INV-POOL-08`** | 块模板与池管理联动 | `get_block_template` ↔ `remove_transaction` / `clear_tx_pool` / `tx_pool_info` | `clear_tx_pool` 与 `truncate` 触发 `Reset` 立即清空模板；`remove_transaction` 命中 `FIND-02` 遗留脏缓存直至下次事件 |
| **`INV-IDX-01`** | Indexer / RichIndexer 同步与回滚对账 | `submit_block` / `generate_block` / `truncate` ↔ `get_indexer_tip` / `get_cells` / `get_cells_capacity` | 正常出块后 Indexer 追平与主链 Live Cell 100% 一致；`truncate` 后滞留 `old_tip`，待新链越过 `old_tip + 1` 后回滚重建并与主链 100% 一致 |
| **`INV-NET-01` / `INV-SUB-01`** | 多节点同步广播与实时订阅对账 | `submit_block` / `generate_*` / `process_block_without_verify` / `truncate` ↔ peer `get_tip_header` / `subscribe(new_tip_header, new_tip_block)` | `is_new` 主链新块准确广播至 peer 并触发订阅推送；重复块、侧链块与 `truncate` 按 3.1/3.2 矩阵精确匹配推送与静默边界 |

---

### 3.4 出参逐字段与副作用原子测试点表（`CMM-OUT-*`）

> 共 **22 个** 原子测试点（`CMM-OUT-01` ~ `CMM-OUT-22`）。

| 测试点 ID | 目标接口 / 字段 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `CMM-OUT-01` | `get_block_template`（全 16 键 Schema 与元数据真值） | 在刚启链（`tip = 0`）与成熟链（`tip > finalization_delay_length`）调用 `get_block_template()` | 顶层精确 16 键（无漏键，所有 `Uint32/64`/`H256`/`Byte32`/`ProposalShortId` 严格符合 `0x` 全小写无冗余前导零）；`number == tip + 1`、`parent_hash == tip_hash`、`bytes_limit == "0x91c08"`、`cycles_limit == consensus.max_block_cycles`、`uncles_count_limit == "0x2"`、`current_time >= max(now, tip.timestamp + 1)`、`cellbase.cycles == null`、`cellbase.data.inputs[0].since == number`；RFC0044 激活后 `extension` 为 32B MMR 根（未激活前显式为 `null`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase0_genesis_anchor_and_consensus` → `set(tpl0.keys()) == BLOCK_TEMPLATE_KEYS`<br>- [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_into_view_epoch_boundary_and_econ_delay` → `len(mature_tpl['cellbase']['data']['outputs']) == 1` |
| `CMM-OUT-02` | `get_block_template`（`work_id` 递增与缓存稳定性） | (a) 无状态变化连续调用 3 次；(b) 依次触发新 `pending` 交易入池、`proposed` 转换、新侧链叔块、`clear_tx_pool`、新块上链后各调用 1 次 | (a) 3 次返回完全相同 `work_id` 与模板内容；(b) 每次模板重建 `work_id` 严格单调递增（`+1`）；模板 `dao` 与独立 `calculate_dao_field(template)` 逐字节相等 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_template_cpfp_find02_dao_field_and_two_phase_commit` → `int(tpl_dedup['work_id'], 16) > int(tpl_u['work_id'], 16)` |
| `CMM-OUT-03` | `get_block_template`（提案收集、Package 费率排序与 CPFP） | (a) 池内放入多笔 `pending` 交易（含 1 笔已在候选叔块提案中的交易）验证 `proposals` 去重；(b) 池内放入 3 笔 `proposed` 交易：低费率独立交易 L、中费率独立交易 M、低费率父 P + 超高费率子 C（使 package 费率 `P+C > M > L`） | (a) `proposals` 包含其余 pending `proposal_short_id` 且自动剔除候选叔块已含提案（`pool.rs:523-533`）；(b) `transactions` 精确按 package 费率降序且父先于子排列：`[P, C, M, L]`（`tx_selector.rs:97-223`），每项 `cycles` 等于 `get_raw_tx_pool(true)`、`required == false`、`depends == null` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_template_cpfp_find02_dao_field_and_two_phase_commit` → `_assert_template_cpfp_ordering` |
| `CMM-OUT-04` | `get_block_template`（`FIND-02` 脏缓存 vs `clear_tx_pool` 复位） | 启用 `[block_assembler]`：`pending` 交易 P 进入 `template.proposals`（及 `proposed` 交易 Q 进入 `template.transactions`）：(a) 调 `remove_transaction(P/Q)` 后立即查 `get_block_template()`；(b) 再调 `clear_tx_pool()` 后立即查 `get_block_template()` | (a) **锁死 `FIND-02` 现状哨兵**：因 `process.rs:445-460` 未通知 `block_assembler`，在下次入池/出块前 `get_block_template()` 仍残留已移除的 P/Q；(b) `clear_tx_pool()` 触发 `Reset`，模板 `proposals`/`transactions` 立即清空且 `work_id` 递增（`INV-POOL-08`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_template_cpfp_find02_dao_field_and_two_phase_commit` → `pid_not_u in tpl_stale['proposals']` + `tpl_reset['proposals'] == [] and tpl_reset['transactions'] == []` |
| `CMM-OUT-05` | `get_block_template`（`CandidateUncles` 收集与跨 Epoch 淘汰） | (a) 在同 epoch 提交 1、2、3 个合法侧链块；(b) 用 `generate_epochs("0x1")` 跨越至下一 epoch | (a) 第 1、2 个侧链块通过 `notify_new_uncle` 进入 `get_block_template().uncles`（每项 `required == false`，含完整 `header`/`proposals`/`hash`），最多包含 `max_uncles_num = 2` 个；(b) 跨 epoch 后旧 epoch 候选叔块被 `candidate_uncles.rs:131-134` 自动清理，`uncles` 归空 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_into_view_epoch_boundary_and_econ_delay` → `len(tpl_u['uncles']) == 2` |
| `CMM-OUT-06` | `submit_block`（合法新块全视图副作用与多协议广播） | 双节点互联（含订阅 `new_tip_block`）：节点 A 组装含交易与提案的合法块调用 `submit_block` | 返回 `0x`+64 小写 hex `block_hash`；A 侧满足 `INV-CHAIN-01`/`INV-CHAIN-02`（tip 推进、交易转 `committed`、池清理、模板刷新、新块 `BlockExt.cycles`/`txs_fees`/`txs_sizes` 完整）；`is_new == true` 触发 `RelayV3` 广播使节点 B 同步到同一高度与哈希（`INV-NET-01`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l1_submit_block_broadcast_and_side_effects` → `client_b.get_tip_header('0x1')['hash'] == blk_hash` |
| `CMM-OUT-07` | `submit_block`（重复提交幂等 vs 已标记无效块重提） | (a) 对刚刚成功上链的合法块再次调用 `submit_block`；(b) 对之前因 `InvalidDAO` 被拒的块再次调用 `submit_block` | (a) 命中 `verify.rs:262-272` 返回 `Ok(false)`，`submit_block` 幂等返回同一 `block_hash` 且**不向 peer 重复广播**；(b) 命中 `BLOCK_INVALID` / `ext.verified == Some(false)` 仍返 `-3` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_into_view_epoch_boundary_and_econ_delay` → `client.submit_block('0x0', zero_blk) == h8_hash` |
| `CMM-OUT-08` | `submit_block`（侧链块隔离与延迟上下文校验） | 当前 tip 为 `H=10`：以 `H=9` 为父块构造 1 笔含独有交易的同难度侧链块 `B_fork` 调用 `submit_block` | 返回 `Ok(B_fork.hash)`；主链 tip 仍为 `10` 原哈希；`get_fork_block(B_fork.hash)` 可读；`B_fork` 独有交易在 `get_transaction` 返回 `"unknown"`（`INV-CHAIN-03`）；`B_fork` 进入 `get_block_template().uncles`；同时验证 `B_fork` 即使含错 `dao` 在此阶段亦返回 `Ok`（延迟校验至 Reorg） | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_side_chain_fork_isolation_median_and_p2p_locality` → `rpc_a.get_tip_header()['hash'] == tip_hash` + `rpc_a.get_fork_block(bad_dao_hash, '0x2') is not None` |
| `CMM-OUT-09` | `submit_block`（拒绝零污染与无效父块连锁拒绝） | 提交触发 `-3` 的非法块 `B_bad`（如 `InvalidDAO`），随后以 `B_bad.hash` 为父块提交 `B_child` | (a) `B_bad` 不推进 tip、不污染 `COLUMN_TRANSACTION_INFO`、不消耗活 Cell、不向 peer 广播；(b) `B_child` 因父块未存/标 `BLOCK_INVALID` 被立即拒收返 `-3` | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase1_into_view_epoch_boundary_and_econ_delay` → `client.get_block(b_bad_hash, '0x2', False) is None` |
| `CMM-OUT-10` | `generate_block`（产块、打包池交易与广播） | 双节点互联，节点 A 池中备有 `pending` 与 `proposed` 交易，节点 A 连续调用 `generate_block()` | 每次返回规范 `H256`，A 的 tip 逐块 +1，池内 `pending` 进提案、`proposed` 上链确认，`BlockExt` 元数据完整，且通过 `RelayV3` 自动同步至节点 B（`INV-CHAIN-01`/`INV-NET-01`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l1_generate_block_broadcast_and_concurrent_dedup` → `client_b.get_tip_header('0x1')['hash'] == blk_h` |
| `CMM-OUT-11` | `generate_block`（并发调用同模板去重契约） | 对单节点并发发起 8 个 `generate_block()` 请求（无锁并发） | 所有请求均返回合法 `H256`（验证 `test.rs:149` 文档允许并发请求命中同一缓存模板并返回相同 `block_hash`），零 `-1` 异常、零进程崩溃、链高度合法推进且 `INV-CHAIN-01` 成立 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l1_generate_block_broadcast_and_concurrent_dedup` → `_assert_concurrent_generate_block` |
| `CMM-OUT-12` | `generate_epochs`（整数、分数与零值推进真值） | (a) `tip = 0` 调 `generate_epochs("0x1")` 与 `"0x2"`；(b) 中间高度调 `"0x20001000000"` (`1/2`) 与 `"0x40001000001"` (`1+1/4`)；(c) 调 `"0x0"`；(d) 双节点互联验证同步 | (a)(b) 返回 `EpochNumberWithFraction` 精确等于新 tip 的 `(length<<40 \| index<<24 \| number)`，与 `get_current_epoch()` 逐字段对账，`new_rational >= old_rational + delta` 且前一块 `< target`；(c) `"0x0"` 返回原 epoch、`tip` 不变；(d) 互联 peer 正常同步 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase4_mutators_and_dao_phase2_withdrawal` → `_assert_generate_epochs_fractions` |
| `CMM-OUT-13` | `generate_block_with_template`（自动重算 DAO 与自定义模板产块） | 取 `get_block_template()`：删减/增补 1 笔合法 proposed 交易，**故意将 `template.dao` 置为全零 `0x00..00`**，调用 `generate_block_with_template(template)` | 内部先调 `calculate_dao_field` 覆盖错误 `dao` 并自动 `reset_header`，成功上链返回 `H256`；链上 `get_block(hash).header.dao` 精确等于独立 `calculate_dao_field` 计算值；peer 正常同步（`INV-CHAIN-02`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase4_mutators_and_dao_phase2_withdrawal` → `_assert_generate_block_with_template_behaviors` |
| `CMM-OUT-14` | `generate_block_with_template`（跳过 `HeaderVerifier` 实证 & `-1` 错误码对照） | (a) 将合法模板 `current_time` 改为 `"0x0"`（违反 `BlockTimeTooOld`）与 `now + 120_000ms`（违反 `BlockTimeTooNew`）调用 `generate_block_with_template`；<br>(b) 将未提案交易塞入模板调用 `generate_block_with_template` | (a) **本机均成功上链！**（实证 `process_and_announce_block` 跳过 `HeaderVerifier`，对照 `submit_block` 报 `-3 TimestampError`）；<br>(b) 返回 **`-1 CKBInternalError`**（消息含 `Commit(Invalid)`，`test.rs:818`，对照 `submit_block` 返 `-3`） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase4_mutators_and_dao_phase2_withdrawal` → `_assert_generate_block_with_template_behaviors` |
| `CMM-OUT-15` | `calculate_dao_field`（4 类场景精确 DAO 公式 Oracle） | 分别构造 4 种模板调 `calculate_dao_field`：(a) 空块；(b) 普通转账（含新增 Cell 数据改变 `U_i`）；(c) Nervos DAO 存款交易；(d) Nervos DAO 阶段 2 取款提息交易（改变 `S_i`） | 返回 `0x`+64 小写 hex `Byte32`；按 `util/dao/src/lib.rs:211-266` 独立计算 `(ar, c, s, u)` 四个小端 `u64` 逐 Shannon 完全相等；且与 `get_block_template().dao` 及实际出块 `header.dao` 逐字节相等 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_template_cpfp_find02_dao_field_and_two_phase_commit` → `client.calculate_dao_field(tpl_empty) == exp_empty == tpl_empty['dao']` |
| `CMM-OUT-16` | `calculate_dao_field` × `submit_block` `InvalidDAO` 闭环与纯只读验证 | 从 `get_block_template()` 剔除或增补 1 笔改变 `occupied_capacity` 的交易：(a) 保留旧 `dao` 调 `submit_block`；(b) 调 `calculate_dao_field` 更新 `header.dao` 后再 `submit_block` | (a) 精确触发 **`-3` `Block(InvalidDAO)`**；(b) 成功上链；(c) 核验 `calculate_dao_field` 调用前后 tip、tx_pool、`work_id` 零变化 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_template_cpfp_find02_dao_field_and_two_phase_commit` → `client.calculate_dao_field(tpl_dao2) == exp_dao2 == tpl_dao2['dao']` |
| `CMM-OUT-17` | `truncate`（回退中间块、创世块与当前 tip 幂等） | 链至 `H=10`（含在 `H=8` 花费 UTXO X 并产出 UTXO Y 的交易 T）：(a) `truncate(hash_10)`；(b) `truncate(hash_6)`；(c) `truncate(genesis_hash)` | 三次均返回 JSON **`null`**；(a) tip 仍为 `10`（幂等）；(b) tip 退至 `6`，`get_block_hash(7) == null`，`get_transaction(T)` 变 `"unknown"`，`get_live_cell(X)` 恢复 `"live"`，`get_live_cell(Y)` 变 `"unknown"`；(c) tip 归 `0` 且创世块与创世 Cell 完好（`INV-CHAIN-01`） | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_truncate_cache_coherence_cross_epoch_pool_and_resubmit_bug` → `rpc_b.get_tip_block_number() == 0` |
| `CMM-OUT-18` | `truncate`（域 1 残余块体 + 域 2 池部分清理 + 域 3 滞留真值） | 节点同时存在：主链至 `H=10`、池内 `pending` P、池外 `recent_reject` R、`orphan` O、已同步至 `10` 的 Indexer/RichIndexer -> 调 `truncate(hash_5)` | 1. **域 1**：`get_tip_block_number == 5`，但 `get_fork_block(old_hash_6)` 仍非空（`verify.rs:886` 未删 `detached_blocks`）；<br>2. **域 2**：`tx_pool_info` `pending`/`proposed` 归 `0`、`tip_number == 5`、`get_block_template` 立即清空（`parent_hash == hash_5`），**但 `get_transaction(R)` 仍为 `"rejected"` 且 `tx_pool_info().orphan` 不变**（`INV-POOL-05`/`08`）；<br>3. **域 3**：`get_indexer_tip()` 仍滞留 `10`（不立即回滚，待新链 > `10` 恢复，`CMM-ST-04`） | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_truncate_cache_coherence_cross_epoch_pool_and_resubmit_bug` → `int(pool_info['pending'], 16) == 0 and int(pool_info['proposed'], 16) == 0` + `int(pool_info['tip_number'], 16) == 9 and int(pool_info['orphan'], 16) >= 1` |
| `CMM-OUT-19` | `process_block_without_verify`（`DISABLE_ALL` 跳过矩阵与 `BlockExt` 空元数据） | 分别构造单错块（错 `dao`、错 cellbase 奖励、未提案交易、脚本返回非零、非法 `timestamp = "0x0"`、超 `597_001B`）调 `process_block_without_verify(blk, false)` | 全部成功返回 `Some(block_hash)` 并推进主链 tip；查 `get_block(hash, with_cycles=true)` 精确验证 **`cycles == null`**（`verify.rs:723`）；查 `get_fee_rate_statistics("0x1")` 安全返回 `null` 不崩溃（`INV-CHAIN-02`） | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::test_noverify_disable_all_skip_matrix_and_null_cycles` → `_run_noverify_fault_matrix` |
| `CMM-OUT-20` | `process_block_without_verify`（保留校验矩阵与失败返 `null`） | 构造单错块调 `process_block_without_verify(blk, false)`：(a) `number == 0` 伪造块 vs 原创世块；(b) 3 个叔块 / 叔块 `proposals_hash` 篡改 / 叔块重复提案（触发 **`UnclesBodyVerifier`**）；(c) 父块为先前已标 `BLOCK_INVALID` 的块 | (a) 伪造创世返 **`null`**，原创世返 `Some(genesis_hash)`；(b)(c) 均返 JSON **`null`**（绝不返 JSON-RPC `error` 对象！），且主链 tip 不变（实证 `chain_service.rs:105-139` 未被 `DISABLE_ALL` 跳过） | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::test_noverify_retained_verifiers_return_null` → `assert_jsonrpc_error(-3)` |
| `CMM-OUT-21` | `process_block_without_verify`（`broadcast` 开关与失败仍广播陷阱） | 双节点互联，节点 A 调 `process_block_without_verify`：(a) 合法块 `broadcast = false`；(b) 合法块 `broadcast = true`；(c) `InvalidDAO` 块 `broadcast = true`；(d) `UnclesBodyVerifier` 失败块（A 返 `null`）`broadcast = true` | (a) A 上链，B 维持旧高度；(b) A 上链且 B 同步；(c) A 上链并广播，B 执行完整验证拒收该块；(d) A 返 `null` 但因 `test.rs:612-620` 先于 `ret.is_ok()` 执行，A **仍然发出 `RelayV3` 广播**（可通过 B 日志或网络流量/连接观测锁证） | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::test_noverify_broadcast_switch_and_fail_still_broadcasts_trap` → `_assert_noverify_valid_broadcast_pair` |
| `CMM-OUT-22` | 全域同点多视图对账（`submit_block` / `generate_*` / `truncate` 闭环） | 在单节点+peer+Indexer+WS 订阅环境下，依次执行出块、含 tx/uncle 块提交、`generate_epochs` 与 `truncate` + 重建，在每个稳态节点运行域对账器 | 全程满足 `INV-CHAIN-01`/`02`/`03`、`INV-POOL-01`/`02`/`05`/`08`、`INV-IDX-01`（重建后）、`INV-NET-01`、`INV-SUB-01`，零幽灵 Cell、零哈希撕裂 | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_write_ops_subscription_events_and_full_domain_reconcile` → `_run_full_domain_reconcile_lifecycle` |

---

## 4. 参数联动、尺度边界、状态流转与 `ckb.toml` 配置联动矩阵

### 4.0 参数联动邻接矩阵（`Ø / S / M / P`）与双边界碰撞表

#### 4.0.1 源码级 7 因子邻接矩阵

考察贯穿本组 8 接口的 7 类核心因子：`RPC 模块开关 & PoW 类型`、`[block_assembler] 配置`、`模板控制参 (bytes/proposals/version)`、`块内容与头字段 (Block / BlockTemplate)`、`链态与分叉 (Tip / Fork / Epoch)`、`池态与候选叔块 (Pool / Uncles)`、`broadcast 布尔`。

| 因子 | `模块开关 & PoW` | `[block_assembler]` | `模板控制参` | `块内容与头字段` | `链态与分叉` | `池态与候选叔块` | `broadcast` |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **`模块开关 & PoW`** | — | **`S` / `M`**（`Miner` 需两者同时生效；`IntegrationTest` 在非 `Dummy` 直接 panic） | **`P` / `M`**（禁用 `-4` 短路反序列化） | **`P` / `M`**（禁用 `-4` 短路；PoW 类型决定 `PowVerifier` 真实/虚拟） | **`M`**（禁用直接短路不读链） | **`M`**（同左） | **`P` / `M`** |
| **`[block_assembler]`** | **`S` / `M`** | — | **`M`**（无配置时 `Miner` `-4`、`generate_*` `-1`） | **`S`**（决定 cellbase lock/witness 字节与奖励归属） | **`S`**（`finalization_delay_length` 后 cellbase 才产输出） | **`S`**（`update_interval_millis`、`Reset` vs `FIND-02`） | **`Ø`** |
| **`模板控制参`** | **`P` / `M`** | **`M`** | — | **`Ø`**（业务层被 `service.rs:811` 静默丢弃，不影响模板输出） | **`Ø`** | **`Ø`**（不截断池提案/交易） | **`Ø`** |
| **`块内容与头字段`** | **`P` / `M`** | **`S`** | **`Ø`** | — | **`S`**（`parent_hash`/高度/epoch/时间/`dao`/`2PC`/侧链 vs 主链） | **`S`**（块内交易/提案推进池状态与 `readd_detached_tx`） | **`Ø`**（`process_block_without_verify` 无论块成败均按 `broadcast` 发包） |
| **`链态与分叉`** | **`M`** | **`S`** | **`Ø`** | **`S`** | — | **`S`**（Reorg / `truncate` 驱动池重算/清空与叔块采集） | **`S`**（`submit_block` 仅 `is_new==true` 广播） |
| **`池态与候选叔块`** | **`M`** | **`S`** | **`Ø`** | **`S`** | **`S`** | — | **`Ø`** |
| **`broadcast`** | **`P` / `M`** | **`Ø`** | **`Ø`** | **`Ø`** | **`S`** | **`Ø`** | — |

#### 4.0.2 剪枝策略与 `S / M / P` 双边界碰撞表

- **剪枝结论**：`模板控制参 × (块内容 / 链态 / 池态 / broadcast)` 与 `broadcast × ([block_assembler] / 池态)` 均为 **`Ø`**，安全剪枝不做笛卡尔积；高耦合对通过下表 7 个双边界碰撞点定向锁定。

| 碰撞编号 | 关系类型 | 双边界碰撞组合 | 源码依据与预期真值 | 落地关联测试点 |
| --- | :---: | --- | --- | --- |
| `CMM-COL-01` | `P` + `M` | 无 `[block_assembler]`（但 `rpc.modules` 含 `"Miner"` 与 `"IntegrationTest"`）× (`get_block_template`/`submit_block` vs `generate_block`/`generate_epochs("0x0" vs "0x1")` vs `calculate_dao_field`/`truncate`) | `Miner` 2 接口报 `-4`；`generate_block` & `generate_epochs("0x1")` 报 `-1`（`BlockAssembler disabled`）；`generate_epochs("0x0")` 零循环直接成功；`calculate_dao_field`/`generate_block_with_template`/`truncate`/`process_block_without_verify` 全部正常可用 | `CMM-CFG-02`、`CMM-IN-18` |
| `CMM-COL-02` | `S` + `M` | `submit_block` 篡改 `transactions_root`/`proposals_hash`/`extra_hash` × (`Pow::Dummy` vs `Pow::Eaglesong`) | `miner.rs:262` `into_view()` 静默覆写三字段：Dummy 链成功上链返新 hash；Eaglesong 链无效 nonce 触发 `PowError::InvalidNonce (-3)`、有效 nonce 正常上链，两者均不会触发 `MerkleRootVerifier` | `CMM-IN-17`、`CMM-CFG-08` |
| `CMM-COL-03` | `S` | `tx_size == 550_000 B`（`512_000 < size < 597_000`）× (`send_transaction` vs `submit_block` vs Reorg `readd_detached_tx`) | `send_transaction` 报 `-1110`；`submit_block` 绕过交易池共识接受上链；Reorg 回滚经 `readd_detached_tx`（`process.rs:885-922`）绕过 `TRANSACTION_SIZE_LIMIT` 可重入池 | `CMM-SC-02`、`CMM-ST-01` |
| `CMM-COL-04` | `S` + `M` | 非法上下文块（如 `InvalidDAO`）× 侧链位置（`total_diff <= current`）× 后续更长链子块触发 Reorg | 首次 `submit_block` 跳过 `ContextualBlockVerifier` 返 `Ok` 并存 `ext.verified=None`；后续子块试图 Reorg 时在 `reconcile_main_chain` 集中拒收返 `-3` 并保持原主链不损坏 | `CMM-OUT-08`、`CMM-ST-02` |
| `CMM-COL-05` | `M` | `process_block_without_verify`（`Switch::DISABLE_ALL`）× `UnclesBodyVerifier` 违例 × `broadcast = true` | 虽设 `DISABLE_ALL` 仍触发 `chain_service.rs:125-139` 失败，本机返 `null`（不返 error），却仍无条件执行 `RelayV3` 广播 | `CMM-OUT-20`、`CMM-OUT-21` |
| `CMM-COL-06` | `S` | `truncate(hash_5)`（从 `H=10`）× 域 3 `Indexer/RichIndexer` × 后续仅挖至 `H=10` vs 越过 `H=11` | `truncate` 不发 `notify_new_block` 且 `indexer-sync/src/lib.rs:151` 查 `tip+1` 为 `None`：挖至 `10` 时 Indexer 仍滞留旧块 `10`，直至第 `11` 块才触发 `rollback()` | `CMM-OUT-18`、`CMM-ST-04` |
| `CMM-COL-07` | `S` | `truncate(hash_5)`（未删 `detached_blocks`）× 立即重新 `submit_block(old_block_6)` | 旧块 `ext.verified == Some(true)` 残留在 RocksDB，重新 `submit_block` 命中 `verify.rs:262-272` 提前返 `Ok(false)` 而拒绝重新挂载主链 | `CMM-OUT-18`、`CMM-ST-03` |

---

### 4.1 Tx Size / Block Size / Proposals / Cycles 尺度边界专项（`CMM-SC-*`）

> 共 **8 个** 原子测试点（`CMM-SC-01` ~ `CMM-SC-08`）。严格对照 `MAX_BLOCK_BYTES = 597_000`（`spec/src/consensus.rs:83`）、`TRANSACTION_SIZE_LIMIT = 512_000`、`MAX_BLOCK_PROPOSALS_LIMIT = 1_500`（`consensus.rs:89`）、`MAX_BLOCK_CYCLES = 3_500_000_000`（`consensus.rs:84`）、`BlockExtension <= 96B`（`contextual_block_verifier.rs:553`）及 HTTP/TCP `2 MiB` 实测体长上限。

| 测试点 ID | 尺度维度 | Producer（样本生产入口） | 撑大来源与精确构造 | 预期行为与源码核验依据 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `CMM-SC-01` | **块体积临界上界 vs +1B 拒收**<br>`597_000 B` vs `597_001 B` | `submit_block`（对照 `process_block_without_verify`） | 精确计算 `block.serialized_size_without_uncle_proposals()`（通过单笔大 `outputs_data` 交易 + 微调字节数精确卡位）：<br>(a) 精确 `597_000 B`；<br>(b) 精确 `597_001 B`（+1B） | (a) `submit_block` 精确通过 `BlockBytesVerifier`（`block_verifier.rs:325-330`）成功上链；<br>(b) `submit_block` 返 **`-3`** `Block(ExceededMaximumBlockBytes)`，主链与 `COLUMN_TRANSACTION_INFO` 零污染；对照 `process_block_without_verify(blk_597001, false)` 成功返回 `Some(hash)` | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_597000_vs_597001_block_bytes_boundary` → `scale_env.asserter.assert_inv_chain_02_cycles_and_dao` + `_assert_oversize_597001_invisible_to_9_cbh` |
| `CMM-SC-02` | **共识与池夹缝大交易**<br>单笔 `550_000 B`（`512_000 < tx_size < 597_000`） | **`submit_block`**（对照 `send_transaction`） | 分别通过 **`outputs_data`** 与 **`witnesses`** 两种撑大来源构造精确 `550_000 B` 合法交易：<br>(a) 先调 `send_transaction` 核验池拒收；<br>(b) 在提案块写入其 `proposal_short_id`，经 `w_close=2` 后随 `submit_block`（重算 `dao`，总块 `<= 597_000 B`）打包上链；<br>(c) 触发双节点 Reorg | (a) `send_transaction` 返 `-1110 ExceededTransactionSizeLimit`；<br>(b) **`submit_block` 共识成功接受！** 交易变 `"committed"`，`get_transaction`/`get_block(with_cycles=true)`/`get_live_cell` 完整可读；<br>(c) Reorg 回滚后 `readd_detached_tx`（`tx-pool/src/process.rs:885-922`）绕过 `512KB` 上限使其重入池（若费率/cycles 合法） | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_550kb_gap_txs_reorg_readd_to_pool` → `assert_jsonrpc_error(-1110)` |
| `CMM-SC-03` | **千笔小交易满块**<br>逼近 `597_000 B` 模板打包与提交 | `get_block_template` + `submit_block` / `generate_block` | 向交易池批量注入 ~900–1000 笔不同费率小交易（覆盖多 `inputs` / 多 `outputs` 撑大来源），推进提案窗口后取 `get_block_template()` 并提交 | `get_block_template` 经 `TxSelector::txs_to_commit` 精确按 `max_block_bytes - basic_block_size` 截断打包（实测块体积 `<= 597_000 B`），`submit_block` 一次通过，`tx_index` 连续至 `0x300+`，`get_block(with_cycles=true).cycles` 与逐笔交易精确对账 | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_near_thousand_tx_full_block_merkle_economic_and_ces_alignment` → `580000 <= packed_bytes <= MAX_BLOCK_BYTES` |
| `CMM-SC-04` | **提案数量临界**<br>`1_500` vs `1_501`（块内 & 叔块） | `get_block_template` / `submit_block` / `process_block_without_verify` | (a) 构造 `proposals.len() == 1_500` 与 `1_501`（去重）的块调 `submit_block`；<br>(b) 池内超 1500 笔 pending 时查 `get_block_template().proposals.len()`；<br>(c) 叔块含 `1_501` 个提案分别调 `submit_block` 与 `process_block_without_verify` | (a) `1_500` 成功上链，`1_501` 返 `-3` `Block(ExceededMaximumProposalsLimit)`（`block_verifier.rs:297-304`）；<br>(b) 模板严格截断至 `<= 1_500`；<br>(c) 叔块 `1_501` 在 `submit_block` 返 `-3 Uncles(ExceededMaximumProposalsLimit)`、在 `process_block_without_verify` 返 **`null`**（`UnclesBodyVerifier` 保留执行） | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_multi_output_high_index_and_1500_proposals_uncles` → `_verify_template_caps_1500_proposals` + `_verify_1500_1501_block_and_uncle_proposals` |
| `CMM-SC-05` | **块总 Cycles 临界**<br>`MAX_BLOCK_CYCLES = 3_500_000_000` | `get_block_template` + `submit_block` | 部署循环测试合约构造多笔单笔合法（如 ~1.2B cycles）的 proposed 交易（3 笔之和 `~3.6B > 3.5B`）：<br>(a) 查 `get_block_template()`；<br>(b) 手工将 3 笔同时塞入块并重算 `dao` 调 `submit_block` | (a) `get_block_template` 仅打包总周期 `<= 3_500_000_000` 的前 2 笔；<br>(b) `submit_block` 被 `BlockTxsVerifier`（`contextual_block_verifier.rs:462-463`）拒收返 **`-3`** `Block(ExceededMaximumCycles)` | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_max_block_cycles_3_5b_template_and_submit_limit` → `assert_jsonrpc_error(-3)` |
| `CMM-SC-06` | **Cellbase Witness Args 与 Extension 体积临界** | `submit_block` | (a) 构造 `cellbase` `CellbaseWitness.lock.args` 长度精确为 `596_182 B`（`562 + 256 + 596_182 == 597_000`）vs `596_183 B`（`+1`）；<br>(b) RFC0044 激活后构造 `extension` 长度 `32B`、`96B`（合法）vs `0B`、`31B`、`97B`（非法） | (a) `596_183 B` 触发 `CellbaseError::InvalidWitnessLock`（`block_verifier.rs:188-193`）；<br>(b) `32B`/`96B`（前 32B 为正确 MMR 根）成功上链，`0B`/`31B`/`97B` 分别报 `EmptyBlockExtension` / `InvalidBlockExtension` / `ExceededMaximumBlockExtensionBytes`（`contextual_block_verifier.rs:550-559`） | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_cellbase_witness_args_and_extension_boundaries` → `_verify_cellbase_witness_args_limit` + `_verify_rfc0044_extension_boundaries` |
| `CMM-SC-07` | **RPC 2 MiB 传输体上限与大块 hex 2× 膨胀** | `submit_block` / `calculate_dao_field` / `generate_block_with_template` | (a) 提交 `597_000 B` 满块（JSON hex 请求体 ~1.25–1.4 MiB `< 2 MiB`）经 HTTP/WS/TCP；<br>(b) 单次 Batch 含 2 个满块请求（或单次超大无效块使 HTTP body `> 2 MiB`）分别经 HTTP 与 TCP 发送 | (a) 三通道均成功传输与处理；<br>(b) 因 `rpc/src/server.rs` 未挂载 `rpc.max_request_body_size`，HTTP 触发 Axum 默认 `2 MiB` 限制返 **`413 Payload Too Large`**，TCP 触发 `LinesCodec` `2 MiB` 上限断连 | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_2mib_request_limit_vs_5mib_response_asymmetry` → `_verify_cmm_sc07_full_block_transports` |
| `CMM-SC-08` | **跨多 Epoch 批量产块与大跨度 `truncate` 稳定性** | `generate_epochs` + `truncate` | 在短 `genesis_epoch_length`（如 dev spec 改短为 20–50 块/epoch）或标准 dev 下调用 `generate_epochs("0x3")` 跨 3 个完整 epoch（触发 epoch 长度与难度重算），再一次性 `truncate` 回初始高度 | 全程稳定完成、无 OOM/超时；跨 epoch 边界 `epoch.length` 与 `compact_target` 切换准确；`truncate` 后 `current_epoch_ext` 与提案表精准恢复至初始状态 | - [x] `test_cases/chain_v2/test_chain_scale_and_limits.py::test_multi_epoch_generate_and_large_span_truncate` → `epochs[0]['length'] != epochs[1]['length']` |

---

### 4.2 跨状态转换、Reorg、持久性与多传输层（`CMM-ST-*`）

> 共 **12 个** 原子测试点（`CMM-ST-01` ~ `CMM-ST-12`）。

| 测试点 ID | 场景名称 | 构造步骤 | 预期结果与状态机校验 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `CMM-ST-01` | **`submit_block` 驱动受控主链 Reorg 全联动** | 链高 `H` 同步后，主链经 `submit_block` 推进 2 块 `A1 -> A2`（含独有交易 `T_A`）；再以 `H` 为父块依次 `submit_block` 侧链 `B1`（`total_diff < A2`）、`B2`（`total_diff == A2`）、`B3`（`total_diff > A2`） | `B1`/`B2` 不切主链且进 `CandidateUncles`；`B3` 触发 Reorg 切主链至 `B3`：`A1`/`A2` 退为侧链（`get_fork_block` 可见）并被收集为新模板候选叔块、`T_A` 经 `readd_detached_tx` 回池、`get_block_template` 经 `update_blank -> update_full` 同步切至 `parent_hash == B3.hash` | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_submit_block_reorg_and_deferred_invalid_dao_rejection` → `rpc_a.get_tip_header()['hash'] == b_hashes[2]` |
| `CMM-ST-02` | **侧链非法块在 Reorg 时刻触发延迟拒收与原子回滚** | 主链 `H -> A1 -> A2`；提交侧链 `B1`（故意篡改 `B1.header.dao`，因非最佳链 `submit_block(B1)` 返回 `Ok` 存 `ext.verified=None`）；再以 `B1` 为父块提交 `B2`、`B3` 试图超越主链触发 Reorg | 提交 `B3` 时 `reconcile_main_chain` 首次校验 `B1` 失败，返回 **`-3` `Block(InvalidDAO)`**；事务原子回滚，主链仍稳居 `A2` 不受丝毫破坏，且 `B1` 与 `B3` 均被标记 `verified = Some(false)` 无法再被用作父块 | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_submit_block_reorg_and_deferred_invalid_dao_rejection` → `_assert_deferred_invalid_dao_rejection` |
| `CMM-ST-03` | **`truncate` 后建新链 vs 重提被截断旧块（残余 `ext.verified` 实证）** | 链至 `H=10` -> `truncate(hash_5)`：<br>(a) 立即 `submit_block(old_block_6)`（重提原被截断块）；<br>(b) 随后 `generate_block()` 产生不同 `new_block_6` 推进新主链 | (a) **【源码级缺陷实证】**因 `verify.rs:886` 未删 `detached_blocks`，`old_block_6` 的 `ext.verified == Some(true)` 仍在 DB，重提命中 `verify.rs:262-272` 提前返 `Ok(false)` 导致 **`tip` 仍停留在 `5` 无法重挂 `old_block_6`**；<br>(b) 产生新哈希 `new_block_6` 正常推进主链至 `6` | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_truncate_cache_coherence_cross_epoch_pool_and_resubmit_bug` → `resubmit == state.old_hashes[10]` + `rpc_b.get_tip_block_number() == 9` + `new_h10 != state.old_hashes[10] and rpc_b.get_tip_block_number() == 10` |
| `CMM-ST-04` | **`truncate` 级联域 3 `Indexer`/`RichIndexer` 滞留与越过 `old_tip + 1` 回滚闭环** | 启用 `Indexer`（及独立 `RichIndexer` 对照），产块至 `H=8`（含在 `H=7` 转账产生 Cell Z），确认 `get_indexer_tip() == 8` 且 `get_cells` 含 Z -> `truncate(hash_4)` -> (a) 等待超过 `poll_interval` 查 `get_indexer_tip`/`get_cells`；(b) 新挖 4 块至 `H=8` 再查；(c) 再挖第 5 块至 `H=9 (old_tip + 1)` 再查 | (a)(b) Indexer tip **始终滞留在旧 `8`** 且幽灵 Cell Z 仍存在（`util/indexer-sync/src/lib.rs:151` 查 `get_block_by_number(9)` 为 `None`）；<br>(c) 新块达 `9` 后，Indexer 检测到 `new_block_9.parent_hash != old_hash_8`，触发 `rollback()` 回退至 `4` 并重放 `5..=9`，最终 `get_indexer_tip() == 9`、幽灵 Cell Z 彻底消失（`INV-IDX-01`） | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_truncate_indexer_and_rich_indexer_stall_and_heal_loop` `[indexer]` `[rich_indexer]` → `rpc.get_indexer_tip() == stalled_tip` + `not _has_cell_z()` |
| `CMM-ST-05` | **`truncate` 后优雅重启持久性** | 链至 `H=10` -> `truncate(hash_5)` -> 优雅停止并重启节点 | 重启后 `get_tip_block_number() == 5`、`get_tip_header().hash == hash_5`、被截断块花费的 UTXO 仍为 `"live"`、`tx_pool_info` 清零、`get_block_template().parent_hash == hash_5`，继续出块与转账完全正常 | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_graceful_restart_persistence_cbh_cpd_and_truncate` → `_verify_post_truncate_restart` |
| `CMM-ST-06` | **8 接口写操作与 Subscription（`new_tip_header` / `new_tip_block`）事件联动** | 建立 WS/TCP 订阅 `new_tip_header` 与 `new_tip_block`，依次执行：`submit_block`（主链推进）、`submit_block`（重复块）、`submit_block`（侧链块）、`generate_block`、`generate_block_with_template`、`process_block_without_verify`（主链推进）、`truncate` | 4 类主链推进操作均精准推送对应的 header 与 block 事件（`INV-SUB-01`）；重复块、侧链块与 **`truncate`** 均不推送任何事件 | - [x] `test_cases/chain_v2/test_chain_reorg_and_truncate.py::test_write_ops_subscription_events_and_full_domain_reconcile` → `_verify_sub_write_ops_matrix` |
| `CMM-ST-07` | **多节点互联下 `generate_epochs` 时间戳边界与同步兼容性** | 双节点互联：节点 A 调用 `generate_epochs("0x1")`（短 epoch 构造使 `timestamp <= now + 15s`）验证 B 同步；再在高频快速连续造块使 A 局部 `tip.timestamp > now + 15_000ms` 后连接新节点 C | 前者 B 正常全量同步；后者实证 A 因 `process_and_announce_block` 跳过 `HeaderVerifier` 本机成功，但对端 C 经 `HeaderVerifier::TimestampVerifier` 报 `BlockTimeTooNew` 拒绝同步（解释存量 `test_duration_ckb_2023_*.py:97` 历史现象） | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l1_generate_epochs_timestamp_drift_peer_sync` → `int(tip_a_ok['timestamp'], 16) <= int(time.time() * 1000) + 15000` |
| `CMM-ST-08` | **两阶段确认完整状态机（`get_block_template` + `submit_block` 驱动）** | 发送交易 T1、T2 入 `pending` -> 模板含两提案 -> `submit_block` 在 `h_p` 打包提案（进入 `gap`）-> 挖 `w_close - 1` 空块（进入 `proposed` 现身 `template.transactions`）-> 仅打包 T1 上链（T1 变 `committed`）-> 故意不打包 T2 继续挖满 `w_far` 块 | T1 经 `pending -> gap -> proposed -> committed` 完好确认；T2 超出提案窗口 `[h_p + w_close, h_p + w_far]` 后自动退回 `pending`，重新出现在 `get_block_template().proposals` 中等待二次提案 | - [x] `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py::test_l0_phase2_template_cpfp_find02_dao_field_and_two_phase_commit` → `_assert_two_phase_commit_lifecycle` |
| `CMM-ST-09` | **`process_block_without_verify` 孤块阻塞与父块到达唤醒实证** | 构造连续 2 块 `B1 -> B2`（均以当前 tip 为祖父）：在独立线程先调用 `process_block_without_verify(B2, false)`（不传 `B1`），确认其在 1–2s 内处于阻塞未返回状态且 `sync_state().orphan_blocks_count == 1`；随后主线程提交 `B1` | 提交 `B1` 后，`orphan_broker.rs:125` `search_orphan_leaders` 立即唤醒 `B2` 完成验证，子线程阻塞解除并返回 `Some(B2.hash)`，链推进至 `B2` | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::test_noverify_orphan_block_hang_and_parent_wakeup` → `int(client_a.sync_state()['orphan_blocks_count'], 16) == 0` |
| `CMM-ST-10` | **并发模板读取、DAO 计算与同高度竞争出块竞态** | 多线程并发调用 `get_block_template`、`calculate_dao_field`、`generate_block` 及同高度 2 个不同 `nonce`/不同交易集的 `submit_block` | 全部返回合法结果或预期业务错，零死锁、零非预期内部崩溃；同高度竞争块 1 胜出主链、另 1 成为侧链进入 `CandidateUncles`，`INV-CHAIN-01` 成立 | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::test_concurrent_template_dao_and_competing_same_height_submit` → `ChainAsserter(client).assert_inv_chain_01_05_headers_and_blocks` |
| `CMM-ST-11` | **JSON-RPC Batch 混合请求** | 单次 Batch 混编：`get_block_template()`、`calculate_dao_field(valid_tpl)`、`generate_block()`、非法 `truncate("0x123")`、非法 `generate_epochs("0x00")`、非法 `generate_block(["extra"])` | 返回等长 JSON 数组，按 `id` 精确对应：前 3 项成功返回合法结果，后 3 项独立返回 `-32602` 互不干扰 | - [x] `test_cases/chain_v2/test_chain_params_and_protocol.py::test_cmm_st_11_mixed_batch_cmm_methods` → `assert_jsonrpc_error(-32602)` |
| `CMM-ST-12` | **跨传输层一致性（HTTP vs WebSocket vs TCP）** | 启用 `ws_listen_address` 与 `tcp_listen_address`，对 8 接口典型成功与异常请求（`-3`/`-4`/`-32602`/`-1`/`null`）分别经三通道调用 | HTTP、WS、TCP 三传输层返回的 `result` 与 `error`（`code`、`message`、`data`）100% 逐字节一致 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg1_cross_transport_parity_all_30_rpcs` → `_verify_cmm_8_parity` |

---

### 4.3 `ckb.toml` / Chain Spec 配置项联动矩阵（`CMM-CFG-*`）

> 共 **12 个** 原子测试点（`CMM-CFG-01` ~ `CMM-CFG-12`），标明 Layer 1 配置层挂钩点。

| 测试点 ID | `ckb.toml` / Spec 配置项 | 默认值（源码依据） | 影响机制（源码行号） | 测试构造与预期行为 | Layer 1 配置层挂钩点 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- | --- |
| `CMM-CFG-01` | `rpc.modules`（移除 `"Miner"`，保留 `[block_assembler]`） | 模板含 `"Miner"`（`resource/ckb.toml:185`） | `ServiceBuilder::enable_miner`（`service_builder.rs:91-95`） | 移除 `"Miner"` 后启动节点：`get_block_template` 与 `submit_block` 无论入参合法与否均返 **`-4`**（消息含 ``module `Miner` `` 与 ``and `block_assembler` ``）；同节点 `IntegrationTest` 6 接口正常 | 挂钩 Layer 1 `rpc.modules` 矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg2_rpc_module_disable_matrix` → `_assert_disabled_module_methods` + `assert_jsonrpc_error(-4)` + `token in msg` |
| `CMM-CFG-02` | `[block_assembler]` 缺失（保留 `"Miner"` 与 `"IntegrationTest"`） | 默认 `None`（`resource/ckb.toml:256-258` 注释） | `run.rs:30-31` `miner_enable = false` -> `Miner` 禁用 `-4`；`process.rs:73-75` -> `generate_*` 返 `-1` | 无 `[block_assembler]` 启动节点：(a) `get_block_template` / `submit_block` 返 **`-4`**；(b) `generate_block` / `generate_epochs("0x1")` 返 **`-1`**（`"BlockAssembler disabled"`）；(c) `generate_epochs("0x0")`、`generate_block_with_template`、`calculate_dao_field`、`truncate`、`process_block_without_verify` 均正常成功 | 挂钩 Layer 1 `[block_assembler]` 启停 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg2_missing_block_assembler_and_ba_advanced` → `_verify_missing_block_assembler` |
| `CMM-CFG-03` | `[block_assembler]` 非推荐 lock 格式 / 非支持 `hash_type` × CLI `--ba-advanced` | 推荐 secp256k1 `hash_type="type"` + 20B `args` | `Launcher::sanitize_block_assembler_config`（`util/launcher/src/lib.rs:104-127`） | (a) 配置自定义 `code_hash` 或 19B/21B `args` 且不传 `--ba-advanced` -> 节点警告并静默禁用 Miner（返 `-4`）；(b) 传 `--ba-advanced` -> 正常启用并产出含自定义 lock 的模板；(c) 传非 `ENABLED_SCRIPT_HASH_TYPE`（若配置解析层允许）即使带 `--ba-advanced` 仍禁用 | 挂钩 Layer 1 CLI `--ba-advanced` + `[block_assembler]` | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg2_missing_block_assembler_and_ba_advanced` → `_verify_ba_advanced_guard` |
| `CMM-CFG-04` | `[block_assembler]` `code_hash` / `args` / `hash_type` / `message` / `use_binary_version_as_message_prefix` | `use_binary_version_as_message_prefix = true`（`configs/tx_pool.rs:65-66,95-97`） | `BlockAssembler::build_cellbase_witness`（`block_assembler/mod.rs:490-519`） | 切换 `use_binary_version_as_message_prefix = true/false` 与空/自定义 `message`，分子级反解 `template.cellbase.data.witnesses[0]` 为 `CellbaseWitness`，验证 `lock` 与 `message`（versionbits + 二进制版本前缀 + 空格 + 自定义 message）逐字节精确匹配，且过 `finalization_delay_length` 后区块奖励准确落入该 lock | 挂钩 Layer 1 `[block_assembler]` 字段矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg3_block_assembler_witness_and_notify_matrix` → `_verify_block_assembler_witness_modes` |
| `CMM-CFG-05` | `[block_assembler]` `update_interval_millis`、`notify`、`notify_scripts`、`notify_timeout_millis`、`notify_auth_token` | `800` / `[]` / `[]` / `800` / `None`（`configs/tx_pool.rs:71-105`） | `tx-pool/src/service.rs:648-708`、`block_assembler/mod.rs:683-757`、`launcher/src/lib.rs:67-76` | (a) `update_interval_millis = 0`：新交易入池立即刷新模板，但**外部 HTTP `notify` 与 `notify_scripts` 被显式禁用**；(b) `> 0` 时按周期推送含 `Authorization: Bearer <token>` 的 JSON 模板并执行 `notify_scripts`；(c) `notify_auth_token = ""` 或 `" tok "` 节点启动以 `ExitCode::Config` 拒绝启动 | 挂钩 `test_cases/v209/test_5257_miner_notify_auth.py` | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg3_block_assembler_witness_and_notify_matrix` → `_verify_block_assembler_notify_modes` |
| `CMM-CFG-06` | `rpc.modules`（移除 `"IntegrationTest"`） | 默认不含（仅 `integration` 模板含，`ckb.toml:187`） | `ServiceBuilder::enable_integration_test`（`service_builder.rs:156-162`） | Dummy PoW 链移除 `"IntegrationTest"`：6 个 `IntegrationTest` 接口无论参数合法与否均返 **`-4`**（消息含 ``module `IntegrationTest` ``）；同节点 `Miner` 2 接口仍正常 | 挂钩 Layer 1 `rpc.modules` 矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg2_rpc_module_disable_matrix` → `_assert_disabled_module_methods` + `assert_jsonrpc_error(-4)` + `token in msg` |
| `CMM-CFG-07` | `rpc.modules` 含 `"IntegrationTest"` × 非 `Pow::Dummy` Chain Spec | `dev` 为 `Dummy`，`testnet`/`mainnet` 为 `Eaglesong` | `service_builder.rs:141-148` `assert_eq!(pow, Pow::Dummy)` | 在 `Eaglesong` PoW spec 下将 `"IntegrationTest"` 加入 `rpc.modules` 启动节点：进程启动即 **panic 非零退出**，stderr 精确输出 `"Only run integration test on Dummy PoW chain"` | 挂钩 Layer 1 Chain Spec × `rpc.modules` 启动防线 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg2_eaglesong_integration_test_panic_and_filter_backfill` → `'Only run integration test on Dummy PoW chain' in output` |
| `CMM-CFG-08` | 非 `Pow::Dummy`（如 `Eaglesong`）链仅启 `Miner`（不启 `IntegrationTest`） | `Pow::Eaglesong` | `HeaderVerifier` -> `PowVerifier`（`header_verifier.rs:34,151-168`） | 在 `Eaglesong` spec 节点启用 `Miner` + `[block_assembler]`：调用 `get_block_template()` 正常返回模板；提交未求解 `nonce = "0x0"` 的块调 `submit_block` 精确报 **`-3` `Pow(InvalidNonce)`**（验证真实 PoW 验签第一道防线） | 挂钩 Layer 1 非 Dummy PoW 启动与挖矿验证 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg6_eaglesong_pow_verifier_and_new_block_notify_script` → `_verify_eaglesong_pow_verifier` |
| `CMM-CFG-09` | Chain Spec 共识参数（`max_block_bytes` / `max_block_cycles` / `max_block_proposals_limit` / `tx_proposal_window` / `genesis_epoch_length`） | `597_000` / `3.5B` / `1_500` / `(2, 10)` / `1_000`（`spec/src/consensus.rs:48-89`） | `BlockTemplateBuilder::new`、`BlockVerifier`、`TwoPhaseCommitVerifier`、`generate_epochs` | 自定义 dev spec 调小 `max_block_bytes`（如 `10_000`）、`max_block_proposals_limit`（如 `5`）、`genesis_epoch_length`（如 `20`）：验证 `get_block_template` 上限字段即时反映新值，`submit_block` 严格按新临界 `10_000`/`10_001` 与 `5`/`6` 放行/拒收，`generate_epochs("0x1")` 精确推进 20 块 | 挂钩 Layer 1 Chain Spec 自定义参数矩阵 | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg5_custom_dev_spec_consensus_economic_and_limits` → `int(tpl['bytes_limit'], 16) == 10000` + `_verify_cfg5_bytes_econ_and_epoch` |
| `CMM-CFG-10` | `rpc.rpc_batch_limit` & `rpc.max_request_body_size` | `None` / `10_485_760`（`ckb.toml:182,203`） | `rpc/src/server.rs:275-282`（Batch）；`server.rs` 未挂载 `DefaultBodyLimit` | 设 `rpc_batch_limit = 4`：4 条混合模板/DAO/产块 Batch 成功，5 条返 `-32602`；`max_request_body_size = 10 MiB` 时单次 `> 2 MiB` 仍返 HTTP `413` | 挂钩 `test_cases/config/test_rpc_batch_limit.py` | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg1_rpc_batch_limits_and_max_request_body_size` → `_assert_batch_limit_boundary` + `over_resp.status_code == 413` |
| `CMM-CFG-11` | `store.freezer_enable = true` × `truncate` | `false`（`legacy/store.rs:23`） | `Freezer` 归档历史块后与 `ChainStore` 交互 | 开启 `freezer_enable = true` 并产足够块触发归档后执行 `truncate` 回退并校验链读与后续产块一致性（核验归档存储与截断兼容性） | 挂钩 Layer 1 `[store]` `freezer_enable` | - [x] `test_cases/chain_v2/test_chain_destructive_and_sentinels.py::TestFreezerSixInOneSentinels::test_05_freezer_truncate_compatibility` → `client.get_tip_block_number() == target_num` |
| `CMM-CFG-12` | `[notify]` `new_block_notify_script` × 8 接口写操作 | `None`（`ckb.toml:222`） | `notify_controller.notify_new_block`（`chain/src/verify.rs:400-402`） | 配置落盘记录脚本：验证 `submit_block`（主链推进）、`generate_block`、`generate_block_with_template`、`process_block_without_verify`（主链推进）均触发脚本并传入对应 `block_hash`；侧链块、重复块与 `truncate` 均不触发 | 挂钩 Layer 1 `[notify]` | - [x] `test_cases/chain_v2/test_chain_config_and_spec_matrix.py::test_cfg6_eaglesong_pow_verifier_and_new_block_notify_script` → `_verify_new_block_notify_matrix` |

---

## 5. `ckb-py-integration-test` 存量覆盖审计（Gap Analysis）

### 5.1 存量文件全量盘点（区分「实质性语义断言」vs「辅助/造块工具」）

对目标仓当前基线 `gpBlockchain/ckb-py-integration-test@rewrite/blackbox-v2`（`28d6b3a`，含 `0.211.0` 全部存量文件及已合入的域 2 `test_cases/tx_pool_v2/`）全仓 `test_cases/` 扫描全部 8 个接口，结果如下：

| 接口 | 全仓出现文件数 | 实质性语义断言文件 | 仅作辅助/造块工具文件 | 存量测试盲区与问题摘要 |
| --- | :---: | --- | --- | --- |
| **`get_block_template`** | 18 文件 | **4 文件**：<br>• `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py:1686,1765-1810`（无 `[block_assembler]` `-4`、`FIND-02` 脏缓存 vs `clear_tx_pool` 复位）<br>• `test_cases/v209/test_5257_miner_notify_auth.py`（`notify` + `notify_auth_token` HTTP 推送鉴权）<br>• `test_cases/tx_pool_refactor/test_01_tx_replace_rule.py:500-507`（校验移除/替换后提案变化）<br>• `test_cases/soft_fork/test_devnet_soft_fork.py`（检查软分叉后模板字段） | **14 文件**：`test_01_miner_wrong_witness.py`、`test_02_txs_lifecycle_chain.py`、`test_14_*`、`test_21_*`、`test_alert_removal.py`、`test_v204_*`、`test_dao_low_byte_*`、`test_rich_indexer_rollback.py`、`test_5280_*`、`test_security_boundary_*`、`tx_pool_v2` 其余 4 文件 | **从未测试 3 个可选参数**（`framework/rpc.py:132` 甚至将三参注释掉！）；缺失全 16 键 Schema/线编码、`work_id` 递增、CPFP package 费率排序、`CandidateUncles` 收集与跨 epoch 淘汰、`update_interval_millis=0` 禁用通知 |
| **`submit_block`** | 9 文件 | **3 文件**：<br>• `test_cases/miner/test_01_miner_wrong_witness.py`（仅测 2 个 cellbase witness `hash_type` 字节报 `InvalidWitness`！）<br>• `test_cases/tx_pool_v2/test_pool_scale_and_limits.py:1118,1542,1879`（测 `597_001B` 拒收、550KB 夹缝交易上链与 Reorg/Restart）<br>• `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py` / `test_pool_reorg_and_orphan.py`（侧链与分叉构造） | **6 文件**：`test_alert_removal.py`、`test_v204_*`、`test_dao_low_byte_*`、`test_02_txs_lifecycle_chain.py`、`test_21_*`、`test_pool_v2_foundation_smoke.py` | **存量 `test_cases/miner/` 仅有 1 个文件 2 条重复用例**（且两条几乎相同，只改了 witness 中 1 字节 `0x14` vs `0xff`）！完全缺失 `work_id` 无校验、全部 `HeaderVerifier` 拒收（PoW/UnknownParent/Number/Epoch/Timestamp）、`597_000B` 精确上界、`1500/1501` 提案、`MAX_BLOCK_CYCLES`、`InvalidDAO`、全部 9 类叔块拒收、重复提交幂等、侧链延迟校验拒收 Reorg、`into_view()` 静默覆写头根哨兵 |
| **`generate_block`** | 7 文件 | **0 文件**（无任何文件专门断言 `generate_block` 契约！） | **7 文件**全作造块工具：`test_alert_removal.py`、`test_v204_*`、`test_01_*`、`test_21_*`、`test_5254_*`、`test_pool_lifecycle_*`、`test_pool_params_*` | 从未验证零参拒绝（传历史 2 参返 `-32602`）、并发去重特性、无 `[block_assembler]` 返 `-1`、非 Dummy PoW panic |
| **`generate_epochs`** | 12 文件 | **2 文件**：<br>• `test_cases/rpc/test_generate_epochs.py`（重型 4 节点 1100 块夹具仅测 `"0x2"` 1 条！）<br>• `test_cases/feature/test_generate_epochs.py`（2 节点预挖 100 块测 `"0x2"` 位域与 peer 同步） | **10 文件**作快进工具：`test_06/08/09_*`、`test_freezer_*`、`test_duration_ckb_2023_*`（注释记录 `HeadersIsInvalid` 现象）、`test_dao_low_byte_*`、`test_21_*`、`test_pool_rpc_*`、`test_security_boundary_*` | 从未测 `"0x0"` 零循环、分数 epoch（`1/2`、`1+1/4`）、`length==0 && index>0` 归一化、`index>=length`、高 8 位掩码、非法 hex/溢出、无 `[block_assembler]` 时 `"0x0"` vs `"0x1"` 分歧 |
| **`generate_block_with_template`** | 2 文件 | **0 文件** | **2 文件**作造块工具：`test_cases/rpc/test_rich_indexer_rollback.py:562`、`test_cases/v209/test_5280_header_sync_eta_log.py:113,138` | 从未验证自动重算 `dao`、未标 `deny_unknown_fields`、跳过 `HeaderVerifier` 接受非法 `current_time`、失败返 `-1`、未知 `parent_hash` `.expect()` panic |
| **`truncate`** | 1 文件 | **0 文件**（`framework/helper/miner.py:11` 仅作缩链工具） | **1 文件**：`test_cases/v209/test_5280_header_sync_eta_log.py:151` | 完全缺失非法/未知/侧链 hash `-3`、回退至创世/中间块/当前 tip、UTXO 恢复、**不删块体导致重提旧块 `Ok(false)`**、域 2 部分清池、**域 3 Indexer 滞留至 `old_tip + 1` 回滚闭环**、重启持久性 |
| **`process_block_without_verify`** | **0 文件** | **0 文件（全仓零引用！）** | **0 文件** | `framework/rpc.py` 甚至未封装！`DISABLE_ALL` 跳过 vs 保留（`UnclesBodyVerifier`/`number<1`）、失败返 `null`、失败仍 `broadcast`、孤块永久阻塞、`BlockExt` 空 `cycles`/`txs_sizes` 全部空白 |
| **`calculate_dao_field`** | 1 文件 | **0 文件** | **1 文件**（+ `framework/helper/tx_pool_builder.py:1070` 仅作重算工具）：`test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py:256` | 从未独立按 `(ar, c, s, u)` 公式校验、未测 DAO 存/取息计算、未测解析失败 `-32602` 与未知 `parent_hash` `.expect()` panic、未做 `InvalidDAO` 正反闭环对照 |

---

### 5.2 逐项 Gap Analysis 映射表（78 / 78 全覆盖盘点）

| 分类 | 测试点 ID | 覆盖状态 | 存量位置（文件与用例） | 差距说明 |
| --- | --- | :---: | --- | --- |
| **入参**（24） | `CMM-IN-01` ~ `CMM-IN-04` | **未覆盖** | 无 | 缺失 8 接口协议帧 `-32700`/`405`、缺参/`Params::Map`、多余位置参数不对称、`generate_block` 严格零参边界 |
| | `CMM-IN-05` | **部分覆盖** | 18 文件默认调用 `get_block_template()` | 仅测 `[]`，缺省略 `params`、`[null]`、`[null, null]`、`[null, null, null]` 等价校验 |
| | `CMM-IN-06` ~ `CMM-IN-08` | **未覆盖** | 无（`framework/rpc.py:132` 注释掉了三参！） | 完全缺失 `bytes_limit`/`proposals_limit`/`max_version` 合法极值静默忽略实证、`"0x+1"` 与非法/溢出 `-32602` |
| | `CMM-IN-09` | **部分覆盖** | `test_01_miner_wrong_witness.py`、`test_v204_*` | 仅传真实 `work_id` 或 `"0x0"`，缺过期/空串/非数字串放行与非 string 类型 `-32602` |
| | `CMM-IN-10` ~ `CMM-IN-13` | **未覆盖** | 无 | 完全缺失 `Block`/`Header` `deny_unknown_fields`、`Uint128`/`ProposalShortId` 边界及 `HeaderVerifier` 全部 5 类拒收与 `version > 0` 放行 |
| | `CMM-IN-14` | **部分覆盖** | `test_cases/miner/test_01_miner_wrong_witness.py` | 仅测 2 个 `InvalidWitness` 字节，缺其余 7 类 `CellbaseVerifier` 与 2 类 `DuplicateVerifier` 拒收 |
| | `CMM-IN-15` ~ `CMM-IN-17` | **未覆盖** | 无 | 完全缺失 9 类叔块拒收、7 类 `ContextualBlockVerifier` 拒收及 `into_view()` 静默覆写三头根哨兵 |
| | `CMM-IN-18` | **部分覆盖** | `test_cases/rpc/test_generate_epochs.py`、`test_cases/feature/test_generate_epochs.py` | 仅测整数 `"0x2"`，缺 `"0x0"`、分数 epoch、`length==0 && index>0` 归一化、`index>=length`、高 8 位掩码 |
| | `CMM-IN-19` ~ `CMM-IN-20` | **未覆盖** | 无 | 缺失 `generate_epochs` 非法编码/溢出、`BlockTemplate` 无 `deny_unknown_fields` 层次不对称边界 |
| | `CMM-IN-21` | **部分覆盖** | `test_cases/v209/test_5280_header_sync_eta_log.py:151` | 仅传合法小写主链 hash，缺大写、非法 `H256`、未知 hash `-3`、侧链 hash `-3` |
| | `CMM-IN-22` ~ `CMM-IN-24` | **未覆盖** | 无 | 缺失 `process_block_without_verify` 参数类型、全链路优先级 `P` 哨兵、`calculate_dao_field` `-32602` vs `.expect()` panic 边界 |
| **出参**（22） | `CMM-OUT-01` | **部分覆盖** | `test_pool_v2_foundation_smoke.py` 等 | 仅读取局部字段，缺 16 键完整 Schema、线编码、`current_time` 下界、`extension` 激活前后对照 |
| | `CMM-OUT-02` | **未覆盖** | 无 | 缺失 `work_id` 静止幂等与多事件单调递增及模板 `dao` 对账 |
| | `CMM-OUT-03` | **部分覆盖** | `test_01_tx_replace_rule.py`、`test_pool_lifecycle_and_reconcile.py` | 验证了提案/交易出现，缺 CPFP package 费率排序与叔块提案去重 |
| | `CMM-OUT-04` | **已覆盖** | `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py:1765-1810` | 已锁定 `FIND-02`（`remove_transaction` 脏缓存 vs `clear_tx_pool` 复位，`INV-POOL-08`） |
| | `CMM-OUT-05` | **未覆盖** | 无 | 缺失 `CandidateUncles` 收集（上限 2）与跨 epoch 自动淘汰 |
| | `CMM-OUT-06` | **部分覆盖** | `test_alert_removal.py`、`test_pool_lifecycle_and_reconcile.py` | 测了主链推进与部分广播，缺全视图 `INV-CHAIN-01`/`02` 与轻节点 `SendLastState` |
| | `CMM-OUT-07` ~ `CMM-OUT-09` | **未覆盖** | 无 | 完全缺失重复提交幂等不重广播、侧链块隔离与延迟校验、拒绝零污染与无效父块连锁拒绝 |
| | `CMM-OUT-10` | **部分覆盖** | 7 文件作工具调用 | 仅用于推进高度，缺打包/广播/元数据独立契约断言 |
| | `CMM-OUT-11` | **未覆盖** | 无 | 缺失 `generate_block` 并发同模板去重契约 |
| | `CMM-OUT-12` | **部分覆盖** | `test_cases/rpc/test_generate_epochs.py`、`test_cases/feature/test_generate_epochs.py` | 覆盖 `"0x2"` 与 peer 同步，缺分数推进与 `"0x0"` 零变化 |
| | `CMM-OUT-13` | **部分覆盖** | `test_rich_indexer_rollback.py:562`、`test_5280_*` | 仅作辅助产块，缺篡改 `dao` 自动重算对账 |
| | `CMM-OUT-14` ~ `CMM-OUT-15` | **未覆盖** | 无 | 缺失 `generate_block_with_template` 跳过 `HeaderVerifier` / `-1` 对照、及 `calculate_dao_field` 4 场景独立公式 Oracle |
| | `CMM-OUT-16` | **部分覆盖** | `test_pool_reorg_and_orphan.py:256` | 仅作重算工具，缺 `InvalidDAO` 正反闭环与纯只读验证 |
| | `CMM-OUT-17` | **部分覆盖** | `test_5280_header_sync_eta_log.py:151` | 仅测缩链，缺创世/当前 tip 幂等与 UTXO 恢复断言 |
| | `CMM-OUT-18` ~ `CMM-OUT-22` | **未覆盖** | 无 | 完全缺失 `truncate` 跨域级联真值、`process_block_without_verify` 全部 3 个出参/副作用点与全景对账 |
| **尺度极值**（8） | `CMM-SC-01` | **部分覆盖** | `test_pool_scale_and_limits.py:1118` | 已测 `597_001B` 拒收，缺 `597_000B` 精确上界合法提交与 `process_block_without_verify` 对照 |
| | `CMM-SC-02` | **已覆盖** | `test_pool_scale_and_limits.py:1542,1879` | 已测 550KB 夹缝大交易经 `submit_block` 上链 + Reorg + Restart（可补充 `witnesses` 撑大来源对照） |
| | `CMM-SC-03` ~ `CMM-SC-08` | **未覆盖** | 无 | 缺失千笔小交易满块、`1500/1501` 提案、`3.5B` 块 cycles、cellbase args/`extension` 临界、2 MiB 大块传输、多 epoch 批量产块与大跨度 `truncate` |
| **状态/联动**（12） | `CMM-ST-01` ~ `CMM-ST-07` | **未覆盖** | 无 | 缺失 `submit_block` Reorg 全联动、侧链非法块延迟拒收、`truncate` 重提旧块 `Ok(false)`、Indexer 滞留至 `old_tip+1` 回滚、重启持久性、Subscription 推送对照、高速造块时间戳漂移 |
| | `CMM-ST-08` | **部分覆盖** | `test_02_txs_lifecycle_chain.py`、`test_pool_lifecycle_and_reconcile.py` | 覆盖 `pending -> proposed -> committed`，缺超 `w_far` 退回 `pending` 二次提案 |
| | `CMM-ST-09` ~ `CMM-ST-12` | **未覆盖** | 无 | 缺失 `process_block_without_verify` 孤块阻塞唤醒、并发竞争出块、Batch、HTTP/WS/TCP 一致性 |
| **配置**（12） | `CMM-CFG-01` | **未覆盖** | 无 | 缺失移除 `"Miner"`（保留 `[block_assembler]`）返 `-4` |
| | `CMM-CFG-02` | **部分覆盖** | `test_pool_rpc_and_node_modes.py:1686` | 仅验无 `[block_assembler]` 时 `get_block_template` `-4`，缺 `submit_block` `-4` 与 `generate_block`/`generate_epochs` `-1` 对照 |
| | `CMM-CFG-03` ~ `CMM-CFG-04` | **未覆盖** | 无 | 缺失 `--ba-advanced` 开关与 cellbase witness 编码配置矩阵 |
| | `CMM-CFG-05` | **部分覆盖** | `test_cases/v209/test_5257_miner_notify_auth.py` | 已覆 `notify` + `notify_auth_token`，缺 `update_interval_millis = 0` 禁用通知与 `notify_scripts` |
| | `CMM-CFG-06` | **未覆盖** | 无 | 缺失禁用 `"IntegrationTest"` 6 接口 `-4` |
| | `CMM-CFG-07` | **部分覆盖** | `test_pool_rpc_and_node_modes.py` | 覆及模块开关，缺非 `Pow::Dummy` spec 开启 `"IntegrationTest"` 启动 panic 实证 |
| | `CMM-CFG-08` ~ `CMM-CFG-12` | **未覆盖** | 无 | 缺失非 Dummy `Eaglesong` 链 `PowVerifier` 拒收、自定义 Chain Spec 共识临界、`rpc_batch_limit`、Freezer × `truncate`、`new_block_notify_script` 联动 |

**覆盖率统计汇总（共 78 个原子测试点）**：
- **已覆盖**：**2**（2.56%，IN: 0；OUT: 1 [`CMM-OUT-04`]；SC: 1 [`CMM-SC-02`]；ST: 0；CFG: 0）
- **部分覆盖**：**18**（23.08%，IN: 5 [`CMM-IN-05, 09, 14, 18, 21`]；OUT: 8 [`CMM-OUT-01, 03, 06, 10, 12, 13, 16, 17`]；SC: 1 [`CMM-SC-01`]；ST: 1 [`CMM-ST-08`]；CFG: 3 [`CMM-CFG-02, 05, 07`]）
- **未覆盖**：**58**（74.36%，IN: 19；OUT: 13；SC: 6；ST: 11；CFG: 9）
- **精确算术核对**：
  - 按状态加总：`2 + 18 + 58 = 78`（`2.56% + 23.08% + 74.36% = 100.00%`）
  - 按类别加总：IN `24`（`0+5+19`）+ OUT `22`（`1+8+13`）+ SC `8`（`1+1+6`）+ ST `12`（`0+1+11`）+ CFG `12`（`0+3+9`）= **`78`**。

---

### 5.3 `framework/rpc.py` 与 `framework/helper/miner.py` 现有封装瓶颈分析（仅分析，不改代码）

1. **`RPCClient.get_block_template` 注释掉了全部 3 个可选参数**（`framework/rpc.py:126-134`）：方法签名接收 `bytes_limit=None, proposals_limit=None, max_version=None`，但请求体硬编码发 `[]`（`# bytes_limit, proposals_limit, max_version`），导致任何调用方传入三参均被静默丢弃！
2. **`RPCClient` 完全缺失 `process_block_without_verify` 封装**（`framework/rpc.py` 全文未定义）。
3. **`RPCClient.generate_block` / `generate_epochs` / `truncate` / `calculate_dao_field` / `generate_block_with_template` / `submit_block`** 均经 `self.call(...)` 吞掉 `error.code` 与 `error.data`（无法区分 `-1` vs `-3` vs `-4` vs `-32602`），且无法测缺参、多余参或 `Params::Map`。
4. **`framework/helper/miner.py:109-131`（`block_template_transfer_to_submit_block`）存在 3 处隐患**：
   - **原地篡改入参 `block["transactions"]`**（L110 `insert(0, ...)`），导致同一模板不能安全复用；
   - **硬编码 `uncles: []`**（L127），静默丢弃模板中的候选叔块，无法测叔块打包；
   - **硬编码全零 `extra_hash`/`proposals_hash`/`transactions_root`**（L117,121,123），之所以此前侥幸工作完全是因为依赖了 `miner.rs:262` `into_view()` 的静默覆写特性，在非 Dummy PoW 下会直接失败！

**落地建议**：所有新用例统一复用阶段 0 底座 `RPCClient.call_full` / `call_raw` 与 `framework/helper/tx_pool_builder.py` 的无副作用块组装工具，并在域 1 `[Impl]` 阶段补齐可保留 `uncles` 与真实计算头根的纯函数 `BlockBuilder`。

---

## 6. 去重合并、夹具复用与分级回归方案

### 6.1 存量耗时痛点诊断与黄金共享夹具映射

- **存量痛点**：
  - `test_cases/rpc/test_generate_epochs.py` 引用重型 4 节点预挖 1100 块夹具（`node_fixture.py`，约 90–150s），仅执行 1 条 `generate_epochs("0x2")` 断言；
  - `test_cases/feature/test_generate_epochs.py` 单独启停 2 节点 + RichIndexer 并预挖 100 块，同样只跑 1 条 `"0x2"`；
  - `test_cases/miner/test_01_miner_wrong_witness.py` 启停节点仅测 2 条几乎重复的 `InvalidWitness` 用例。
- **域 1 黄金共享夹具映射**：
  - `GoldenChainSingleNodeFixture`（1 节点，Dummy PoW，启用 `Miner` + `IntegrationTest` + `[block_assembler]`，预挖 **15 块**，启停耗时 ~6s）→ 复用于 `FG-01`、`FG-02`（配合 1 轻量 peer）与 `FG-03`，挂载域 1/域 2 对账器（`INV-CHAIN-01..03`、`INV-POOL-01/02/05/08`）；
  - `GoldenChainWithIndexerFixture`（1 主节点 + Indexer/RichIndexer + WS 订阅 + 1 轻 peer，预挖 10 块）→ 复用于 `FG-04`；
  - `GoldenReorgPairFixture`（2 节点同步至 12 块后分叉）→ 复用于 `FG-05`；
  - `GoldenScaleFixture`（1 节点 + 循环合约 + 轻 Reorg 对，启用 WS/TCP，预挖 15 块）→ 复用于 `FG-06`；
  - `IsolatedConfigFixture`（轻量 0–10 块按配置聚类启停）→ 复用于 `FG-07`、`FG-08`。

### 6.2 合并后的 8 个高内聚测试场景组（Fixture Groups）

按**「相同 `ckb.toml` 配置 + 共享线性状态机」**将全部 **78 个** 原子测试点划分为 **8 个场景组**，**100% 双向精确映射、零重叠零遗漏**：

| 场景组 ID | 实际文件（按右列 ID 汇总，分支见各点） | 节点拓扑与夹具 | 夹具生命周期与执行策略 | 覆盖的原子测试点 ID（精确列表） | 数量 |
| --- | --- | --- | --- | --- | :---: |
| **`FG-01`**<br>参数解析、协议帧与 Batch 边界组 | [`test_chain_config_and_spec_matrix.py`](../../../test_cases/chain_v2/test_chain_config_and_spec_matrix.py)<br>[`test_chain_params_and_protocol.py`](../../../test_cases/chain_v2/test_chain_params_and_protocol.py) | **1 节点**，复用 `GoldenChainSingleNodeFixture`（零额外启停） | `@pytest.mark.parametrize` 毫秒级覆盖 8 接口协议帧、缺参/`Params::Map`、多余参不对称、`generate_block` 零参、`get_block_template` 三参缺省/极值静默忽略/溢出、`work_id`、`Block`/`BlockTemplate` serde 边界、`generate_epochs` 位域归一化与异常、`truncate` `H256`、`broadcast` 布尔、全链路优先级 `P` 及 Batch 混合请求 | `CMM-IN-01` ~ `CMM-IN-11`、`CMM-IN-18` ~ `CMM-IN-23`、`CMM-ST-11` | **18** |
| **`FG-02`**<br>模板打包、`submit_block` 全量共识拒收与两阶段确认组 | [`test_chain_destructive_and_sentinels.py`](../../../test_cases/chain_v2/test_chain_destructive_and_sentinels.py)<br>[`test_chain_lifecycle_and_reconcile.py`](../../../test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py)<br>[`test_chain_reorg_and_truncate.py`](../../../test_cases/chain_v2/test_chain_reorg_and_truncate.py) | **1 主节点 + 1 轻 peer**，复用 `GoldenChainSingleNodeFixture` | 线性状态机串联：`get_block_template` 16 键 Schema/`work_id` 递增/CPFP 排序/`FIND-02` vs `clear_tx_pool`/`CandidateUncles`；`submit_block` 全部 `HeaderVerifier`/`BlockVerifier`/`Uncles`/`Contextual` 拒收、`into_view()` 覆写哨兵、新块广播、重复幂等、侧链隔离、拒绝零污染、两阶段窗口推进/退回及并发竞争出块 | `CMM-IN-12` ~ `CMM-IN-17`、`CMM-OUT-01` ~ `CMM-OUT-09`、`CMM-ST-08`、`CMM-ST-10` | **17** |
| **`FG-03`**<br>集成造块、`generate_epochs` 与 DAO 计算组 | [`test_chain_destructive_and_sentinels.py`](../../../test_cases/chain_v2/test_chain_destructive_and_sentinels.py)<br>[`test_chain_lifecycle_and_reconcile.py`](../../../test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py) | **1 主节点 + 1 轻 peer**（从 `tip=0` 观测后推进，支持短 epoch） | 线性串联：`generate_block` 产块广播与并发去重；`generate_epochs` 整数/分数/`0x0` 精确对账与高速时间戳漂移同步边界；`generate_block_with_template` 自动重算 DAO/跳过 `HeaderVerifier`/`-1` 对照；`calculate_dao_field` 4 类公式 Oracle、`InvalidDAO` 闭环及 `-32602` vs `.expect()` panic 隔离 | `CMM-IN-24`、`CMM-OUT-10` ~ `CMM-OUT-16`、`CMM-ST-07` | **9** |
| **`FG-04`**<br>`truncate` 跨域级联与 `process_block_without_verify` 组 | [`test_chain_destructive_and_sentinels.py`](../../../test_cases/chain_v2/test_chain_destructive_and_sentinels.py)<br>[`test_chain_reorg_and_truncate.py`](../../../test_cases/chain_v2/test_chain_reorg_and_truncate.py) | **1 主节点（带 Indexer/RichIndexer + WS 订阅）+ 1 轻 peer** | 线性串联：`truncate` 回退中间块/创世/当前 tip、跨域真值（残余块体导致重提旧块 `Ok(false)` + 域 2 部分清池 + 域 3 滞留至 `old_tip+1` 回滚闭环）、优雅重启持久性；`process_block_without_verify` 跳过/保留校验矩阵、`null` 返值、失败仍广播、孤块阻塞唤醒；全操作 Subscription 推送对照与全域对账 | `CMM-OUT-17` ~ `CMM-OUT-22`、`CMM-ST-03` ~ `CMM-ST-06`、`CMM-ST-09` | **11** |
| **`FG-05`**<br>分叉重组与侧链延迟拒收组 | [`test_chain_reorg_and_truncate.py`](../../../test_cases/chain_v2/test_chain_reorg_and_truncate.py) | **2 节点**，`GoldenReorgPairFixture`（同步 12 块后断连分叉） | 两次受控分叉：(a) 合法更重链 `B1->B2->B3` 触发 Reorg 全联动（`readd_detached_tx` + 候选叔块 + 模板刷新）；(b) 侧链含 `InvalidDAO` 块 `B1` 在 `B3` 试图 Reorg 时延迟拒收并原子保持原主链 | `CMM-ST-01`、`CMM-ST-02` | **2** |
| **`FG-06`**<br>Tx/Block/Proposals/Cycles 尺度极值与 2 MiB 上限组 | [`test_chain_scale_and_limits.py`](../../../test_cases/chain_v2/test_chain_scale_and_limits.py) | **1 主节点 + 1 轻 Reorg peer**，`GoldenScaleFixture`（启用 WS/TCP + 循环合约） | 一次夹具完整锁定：`597_000B` vs `597_001B`、单笔 `550_000B`（`outputs_data`/`witnesses`）`submit_block` 上链与 Reorg、千笔小交易满块、`1500/1501` 块与叔块提案、`3.5B` 块 cycles、cellbase args/`extension` 临界、2 MiB HTTP `413`/TCP 断连、跨多 epoch 批量产块与大跨度 `truncate` | `CMM-SC-01` ~ `CMM-SC-08` | **8** |
| **`FG-07`**<br>模块开关、PoW 约束与多传输配置组 | [`test_chain_config_and_spec_matrix.py`](../../../test_cases/chain_v2/test_chain_config_and_spec_matrix.py) | **1 节点**，按配置聚类轻量启停（0–10 块） | 覆盖 HTTP/WS/TCP 一致性、禁用 `Miner`/`IntegrationTest` `-4`、无 `[block_assembler]` `-4` vs `-1` 分歧、`--ba-advanced`、非 `Dummy` PoW 启 `IntegrationTest` panic、`Eaglesong` `PowVerifier` `-3` 及 `rpc_batch_limit` | `CMM-ST-12`、`CMM-CFG-01` ~ `CMM-CFG-03`、`CMM-CFG-06` ~ `CMM-CFG-08`、`CMM-CFG-10` | **8** |
| **`FG-08`**<br>BlockAssembler、Chain Spec、Freezer 与 Notify 配置组 | [`test_chain_config_and_spec_matrix.py`](../../../test_cases/chain_v2/test_chain_config_and_spec_matrix.py)<br>[`test_chain_destructive_and_sentinels.py`](../../../test_cases/chain_v2/test_chain_destructive_and_sentinels.py) | **1 节点**，按配置聚类轻量启停 | 覆盖 `[block_assembler]` witness 编码、`update_interval_millis=0` 禁用通知/`notify`/`notify_scripts`/`notify_auth_token`、自定义 Chain Spec 共识临界、`store.freezer_enable × truncate` 及 `[notify]` `new_block_notify_script` 触发矩阵 | `CMM-CFG-04`、`CMM-CFG-05`、`CMM-CFG-09`、`CMM-CFG-11`、`CMM-CFG-12` | **5** |

**零覆盖丢失数学校验**：
- **按 FG 加总**：`FG-01` (18) + `FG-02` (17) + `FG-03` (9) + `FG-04` (11) + `FG-05` (2) + `FG-06` (8) + `FG-07` (8) + `FG-08` (5) = **`78` 个原子测试点**。
- **按类别双向集合校验**：
  - `CMM-IN-01..24` (24) = `FG-01` (17: `01..11, 18..23`) ∪ `FG-02` (6: `12..17`) ∪ `FG-03` (1: `24`)
  - `CMM-OUT-01..22` (22) = `FG-02` (9: `01..09`) ∪ `FG-03` (7: `10..16`) ∪ `FG-04` (6: `17..22`)
  - `CMM-SC-01..08` (8) = `FG-06` (8: `01..08`)
  - `CMM-ST-01..12` (12) = `FG-01` (1: `11`) ∪ `FG-02` (2: `08, 10`) ∪ `FG-03` (1: `07`) ∪ `FG-04` (5: `03, 04, 05, 06, 09`) ∪ `FG-05` (2: `01, 02`) ∪ `FG-07` (1: `12`)
  - `CMM-CFG-01..12` (12) = `FG-07` (7: `01, 02, 03, 06, 07, 08, 10`) ∪ `FG-08` (5: `04, 05, 09, 11, 12`)
  - 合计：`24 + 22 + 8 + 12 + 12 = 78`，**无重复、无遗漏、100% 精确自洽**。

---

### 6.3 L0 / L1 / L2 分级回归方案与成本估算

| 回归分级 | 触发时机 | 包含场景组 / 子集 | 节点启停次数 | 覆盖原子点数 | 预估相对耗时 |
| --- | --- | --- | :---: | :---: | --- |
| **L0 Smoke（PR 门禁）** | 每次 PR 提交 | `FG-01`（18，复用单节点零额外启停）+ `FG-02` 核心单节点快路径（15：除并发与双节点广播外）+ `FG-03` 快路径（7：`CMM-OUT-10,12,13,14,15,16`, `CMM-IN-24`）+ `FG-04` 单节点核心快路径（5：`CMM-OUT-17,19,20`, `CMM-ST-03`） | **1–2 次**（轻量 10–15 块实例） | **45 / 78**（57.7%） | **~18–25s**（1x 基线） |
| **L1 Core Regression（发版必跑）** | Release / RC 门禁 | L0 全部（45）+ `FG-02` 余项（2）+ `FG-03` 余项（2）+ `FG-04` 余项（6：Indexer 滞留回滚、重启、WS 订阅、孤块唤醒）+ `FG-05`（2，Reorg 与延迟拒收）+ `FG-06`（8，全量尺度与 2 MiB 极值）+ `FG-07`（8，模块/PoW/多传输） | **~9 次轻量启停**（0–15 块） | **73 / 78**（93.6%） | **~65–90s**（低于旧单条 1100 块夹具耗时！） |
| **L2 Full & Config Matrix（全量/夜间）** | Nightly / 全量回归 | L1 全部（73）+ `FG-08`（5：`CMM-CFG-04,05,09,11,12` BlockAssembler/Spec/Freezer/Notify 隔离矩阵） | **+5 次启停**（共 ~14 次） | **78 / 78**（100.0%） | **~100–130s** |

---

## 7. 源码与文档差异 / 规格模糊点 / 风险提示

以下全部发现均已在冻结源码基线 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 与目标仓库 `gpBlockchain/ckb-py-integration-test@28d6b3a` 中逐行核实：

1. **【重大参数失效】`get_block_template` 的 3 个可选参数（`bytes_limit` / `proposals_limit` / `max_version`）在业务层全部被静默丢弃！**
   - **源码依据**：`rpc/src/module/miner.rs:248-249` 与 `tx-pool/src/service.rs:219-230` 虽透传了 3 个参数，但 `tx-pool/src/service.rs:809-813` 的消息处理直接将其模式匹配丢弃为 `arguments: (_bytes_limit, _proposals_limit, _max_version)`，仅调用无参 `service.get_block_template().await` 返回缓存模板！
   - **文档冲突**：`rpc/src/module/miner.rs:33-38` 文档仍声称三参可控制块体积上限、提案上限与最大块版本；实际仅在 serde 反序列化层校验 `Uint64`/`Uint32` 语法（非法报 `-32602`），任何合法值（含 `"0x0"` 与 `u64::MAX`）均不产生业务效果。且本仓 `framework/rpc.py:132` 亦将三参注释掉。

2. **【重大隐蔽行为】`submit_block` 对 `work_id` 零校验，且 `into_view()` 在验证前静默覆写 `transactions_root` / `proposals_hash` / `extra_hash`！**
   - **源码依据**：`rpc/src/module/miner.rs:260-262` 中 `work_id: String` 仅打日志从不比对；且 L262 调用 `block.into_view()`（`util/types/src/core/views.rs:935-940` -> `util/types/src/extension.rs:33-64`）而非 `into_view_without_reset_header()`，在进入 `HeaderVerifier` 和 `BlockVerifier` 前即强制重算并覆写了头部的三个根哈希！
   - **直接后果**：
     - 在 Dummy PoW 测试链上，经 `submit_block` 传入伪造/全零的 `transactions_root`、`proposals_hash`、`extra_hash` **绝不会触发 `MerkleRootVerifier` (`TransactionsRoot`/`ProposalTransactionsHash`) 或 `InvalidExtraHash`**，而是被静默修正并成功上链返回新哈希（这正是 `framework/helper/miner.py:117-123` 填全零仍能出块的根本原因）；
     - 在 Eaglesong PoW 链上，覆写改变头哈希后仅触发 `PowError::InvalidNonce`，依然无法经 `submit_block` 命中 `MerkleRootVerifier`（该验证路径仅对 P2P 层的 `into_view_without_reset_header()` 生效）；
     - 全部 `submit_block` 业务错误仍使用已标注“自 v0.35.0 废弃不再使用”的错误码 **`-3`（`RPCError::Invalid`）**（`miner.rs:376`、`rpc/src/error.rs:42-46`）。

3. **【签名纠偏 + 高危 Panic 缺陷】`generate_block` 实为零参；`generate_*` 均绕过 `HeaderVerifier`；`calculate_dao_field` 含两处 `.expect()` 可致 RPC 任务 Panic！**
   - **源码依据**：
     - `rpc/src/module/test.rs:173-174`：`fn generate_block(&self) -> Result<H256>;` 为严格零参，不存在历史分支的 `(block_assembler_message, block_assembler_advanced)` 参数；
     - `test.rs:810-828`（`process_and_announce_block`）直接调用 `chain.blocking_process_block` 而跳过 `HeaderVerifier`，导致 `generate_block_with_template` 放行非法 `current_time`，且 `generate_epochs` 高速造块推进时间戳超过 `now + 15_000ms` 时本机成功但 P2P 对端报 `BlockTimeTooNew`（`HeadersIsInvalid`）；
     - `test.rs:722-724, 755-760`（`calculate_dao_field`，同时被 `generate_block_with_template` 调用）在 `parent_hash` 不存在与 `dao_field()` 失败时直接调用 `.expect(...)` 导致 RPC 任务 **panic**，而非返回标准 JSON-RPC 错误！

4. **【`truncate` 四重隐蔽陷阱】文档 50000 限制无代码实现、不删旧块体导致重提失败、不发 `notify_new_block`、且域 3 `Indexer`/`RichIndexer` 滞留旧 Tip 直至新链突破 `old_tip + 1`！**
   - **源码依据**：
     - `rpc/src/module/test.rs:114` 文档写 `can only truncate less then 50000 blocks each time`，但 `test.rs:629-659` 与 `chain/src/verify.rs:867-907` 无任何 `50000` 校验；
     - `chain/src/verify.rs:886-888` 误遍历空的 `fork.attached_blocks()` 调 `delete_block`，导致被截断块体与 `ext.verified == Some(true)` 仍留存 DB：后续重新 `submit_block` 原被截断块会命中 `verify.rs:262-272` 返回 `Ok(false)` 而无法重新接回主链；
     - `verify.rs:867-907` 不发 `notify_new_block`，且 `IndexerSyncService::try_loop_sync`（`util/indexer-sync/src/lib.rs:149-182`）仅查询 `get_block_by_number(indexer_tip + 1)`：截断后 `old_tip + 1` 为 `None` 直接 `break`，导致 **`Indexer` / `RichIndexer` 不会在 `truncate` 后立即回滚**，必须挖新块超过 `old_tip`（到达 `old_tip + 1`）触发 `parent_hash` 不匹配才会执行 `indexer.rollback()`；
     - `test.rs:655` `clear_pool` 虽立即重置 `pool_map` 与 `get_block_template`，但不清 `recent_reject`、`orphan` 与 `verify_queue`。

5. **【`process_block_without_verify` 五重反直觉陷阱】**
   - **源码依据**：
     - 文档 `rpc/src/module/test.rs:39` 声称 `data - block data(in binary)` **严重过时**，实际入参类型是 JSON `Block` 对象（`test.rs:112`）；
     - `Switch::DISABLE_ALL` **并不跳过** `block_number < 1` 创世检查与 **`UnclesBodyVerifier`**（`chain/src/chain_service.rs:105-139` 位于 `disable_non_contextual` 判断之外！）；
     - 链处理失败不返 JSON-RPC `error` 而是打日志后返 **`Ok(None)`（JSON `null`）**（`test.rs:621-626`）；
     - **`broadcast = true` 在检查 `ret.is_ok()` 之前无条件执行**（`test.rs:612-620`），即使本机验证失败返 `null` 也会向 peer 广播 `CompactBlock`；
     - 提交未知父块的孤块时，`orphan_broker.rs:122` 将其放入孤块池而不触发 `verify_callback`，导致 `blocking_process_block_with_switch`（`chain_controller.rs:104`）**永久阻塞 RPC 线程**直至父块到达或过期；且其上链块的 `BlockExt` 写入 `cycles = None`、`txs_sizes = None`（`verify.rs:723`）。

6. **【侧链延迟校验 + 模块/配置不对称 + `generate_epochs` 无上界风险】**
   - **侧链延迟校验**：`chain/src/verify.rs:306, 356-358` 对 `cannon_total_difficulty <= current_total_difficulty` 的侧链块完全跳过 `ContextualBlockVerifier`，仅存 `ext.verified = None` 并入 `CandidateUncles`，直至更重链触发 Reorg 才补跑上下文验证；
   - **无 `[block_assembler]` 双模块不对称**：`Miner`（含 `submit_block`）直接被 `ServiceBuilder` 禁用返 **`-4`**，而 `IntegrationTest` 的 `generate_block` / `generate_epochs("0x1")` 返 **`-1`**（`generate_epochs("0x0")` 与 `generate_block_with_template`/`calculate_dao_field`/`truncate`/`process_block_without_verify` 仍正常可用）；
   - **`generate_epochs` 无上界风险**：`test.rs:685` `while current_epoch.to_rational() < target_epoch` 无循环上限，传入大整数如 `"0xffffff"` 会导致 RPC 长时间阻塞；另 `extras.rs:514-520` 在 `length == 0` 时静默清零 `index` 且对 `index >= length`（如 `3/2`）放行；
   - **脏缓存联动（`FIND-02`）**：`remove_transaction` 未通知 `block_assembler` 导致 `get_block_template` 残留脏提案/交易（`tx-pool/src/process.rs:445-460`），已与域 2 `INV-POOL-08` 协同锁定。
