# 域 1：规范链与区块域（`CHAIN`）跨接口联动、状态机检验与黄金共享夹具总图

> **所属 Issue**：`gpBlockchain/ckb-py-integration-test#50`（`[1.A.5][Analysis]`；Parent: `#45` / Domain Epic: `#16`）  
> **文档定位**：域 1（规范链与区块域 `CHAIN`）的**顶层域级总图与 `1.B` 实现阶段（`#51`）唯一架构蓝图**，对标 [`docs/test-design/methodology.md`](../methodology.md)、[`docs/test-design/inventory-and-domain-map.md`](../inventory-and-domain-map.md) 与域 2 标杆蓝图 [`docs/test-design/domains/tx-pool.md`](./tx-pool.md)，无损收口全部 4 份单接口/组合接口分析卡（**30 个注册 RPC 方法，共 300 个原子测试点**）。  
> **冻结基线**：
> - **CKB 源码基线**：`nervosnetwork/ckb@develop`（`81a97850650efb68620ae9796b52d5b3c56fd60a`）与发版对照 `v0.211.0`
> - **测试仓目标分支**：`gpBlockchain/ckb-py-integration-test:rewrite/blackbox-v2`（存量基线 `64c34a248d2e5559f2cd06260df44e1ee9725efb`）
> - **汇总分析卡来源**：
>   1. [`docs/test-design/rpc/chain_blocks_and_headers.md`](../rpc/chain_blocks_and_headers.md)（`#46`，9 接口，`CBH-*` 72 点）
>   2. [`docs/test-design/rpc/chain_proofs_cells_and_dao.md`](../rpc/chain_proofs_cells_and_dao.md)（`#47`，7 接口，`CPD-*` 79 点）
>   3. [`docs/test-design/rpc/chain_epoch_consensus_stats.md`](../rpc/chain_epoch_consensus_stats.md)（`#48`，6 接口，`CES-*` 71 点）
>   4. [`docs/test-design/rpc/chain_miner_and_mutators.md`](../rpc/chain_miner_and_mutators.md)（`#49`，8 接口，`CMM-*` 78 点）
> **更新日期**：2026-12-23

---

## 1. 域 1 全景汇总与重大源码发现台账（`FIND-CH-01` ~ `FIND-CH-18`）

### 1.1 300 原子测试点精确汇总表（脚本实查校验）

依据 [`docs/test-design/inventory-and-domain-map.md`](../inventory-and-domain-map.md) 第 2.1 节，域 1 共归属 **30 个** RPC 注册方法（`Chain` 19 + `Stats` 2 + `Miner` 2 + `Experiment` 1 + `IntegrationTest` 6），已由以下 4 份分析卡实现 **30 / 30（100.0%）** 全覆盖源码级六维解剖，汇总共 **300 个**原子测试点：

| 序号 | 分析卡文档（Issue） | 覆盖主 RPC 接口（模块，数量） | ID 前缀 | `IN` | `OUT` | `SC` | `ST` | `CFG` | **原子点小计** | 存量已覆盖 | 存量部分覆盖 | 存量未覆盖 |
| :-: | --- | --- | :---: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |
| 1 | [`chain_blocks_and_headers.md`](../rpc/chain_blocks_and_headers.md)（`#46`） | `get_block`、`get_block_by_number`、`get_header`、`get_header_by_number`、`get_tip_header`、`get_tip_block_number`、`get_block_hash`、`get_fork_block`、`get_block_filter`（`Chain`，9） | `CBH-*` | 24 | 20 | 6 | 11 | 11 | **72** | 0 | 10 | 62 |
| 2 | [`chain_proofs_cells_and_dao.md`](../rpc/chain_proofs_cells_and_dao.md)（`#47`） | `get_live_cell`、`get_transaction_proof`、`verify_transaction_proof`、`get_transaction_and_witness_proof`、`verify_transaction_and_witness_proof`、`get_block_economic_state`（`Chain`，6）；`calculate_dao_maximum_withdraw`（`Experiment`，1） | `CPD-*` | 30 | 26 | 6 | 9 | 8 | **79** | 0 | 13 | 66 |
| 3 | [`chain_epoch_consensus_stats.md`](../rpc/chain_epoch_consensus_stats.md)（`#48`） | `get_current_epoch`、`get_epoch_by_number`、`get_consensus`、`get_block_median_time`（`Chain`，4）；`get_blockchain_info`、`get_deployments_info`（`Stats`，2） | `CES-*` | 23 | 26 | 4 | 8 | 10 | **71** | 3 | 15 | 53 |
| 4 | [`chain_miner_and_mutators.md`](../rpc/chain_miner_and_mutators.md)（`#49`） | `get_block_template`、`submit_block`（`Miner`，2）；`generate_block`、`generate_epochs`、`generate_block_with_template`、`calculate_dao_field`、`truncate`、`process_block_without_verify`（`IntegrationTest`，6） | `CMM-*` | 24 | 22 | 8 | 12 | 12 | **78** | 2 | 18 | 58 |
| **合计** | **4 份终版分析卡** | **30 / 30 域 1 注册 RPC（100% 覆盖）** | **4 类前缀** | **101** | **94** | **24** | **40** | **41** | **300** | **5 (1.7%)** | **56 (18.7%)** | **239 (79.7%)** |

> **算术精确核对（`explain-the-number`）**：
> - 按文档加总：`72 + 79 + 71 + 78 = 300`；
> - 按六维类别加总：`101 (IN) + 94 (OUT) + 24 (SC) + 40 (ST) + 41 (CFG) = 300`；
> - 按存量 Gap 状态加总：`5 (已覆盖) + 56 (部分覆盖) + 239 (未覆盖) = 300`（一位小数占比 `1.7% + 18.7% + 79.7%`，四舍五入差 `0.1%`）；
> - 存量完全未覆盖率高达 **79.7%**（`get_header_by_number`、`get_block_filter`、`get_fork_block`、`get_epoch_by_number`、`process_block_without_verify`、`calculate_dao_field` 6 接口在 `0.211.0` 基线为 100% 零覆盖，且 4 个存量 RPC 文件仍绑死 1,100 块重型夹具）。

---

### 1.2 重大 CKB 源码缺陷、文档偏差与存量测试缺陷台账（`FIND-CH-01` ~ `FIND-CH-18`）

下表集中归档 4 份分析卡在 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 与目标仓库 `64c34a248d2e5559f2cd06260df44e1ee9725efb` 中逐行核实的 **18 项高价值发现**，并强制裁定每项在 `1.B` 自动化中的 **现状锁定标记（`@pytest.mark.known_ckb_bug`）** 与 **进程崩溃/死锁隔离边界**：

| 台账 ID | 类型 | 严重度 | 源码 / 仓库精确依据 | 问题描述与黑盒后果 | 涉及原子点 | `1.B` 自动化处置与隔离策略 |
| :-: | --- | :-: | --- | --- | --- | --- |
| **`FIND-CH-01`** | **真实 CKB 源码 Bug**（漏接 Freezer 回读） | **P0** | `store/src/store.rs:498-543`；`shared/src/shared.rs:220-257`；`rpc/src/module/chain.rs:1658-1667` | `ChainStore::get_packed_block` 完全未检查 `self.freezer()`，而 `wipe_out_frozen_data` 删除 RocksDB `COLUMN_BLOCK_BODY` 且不清内存 `StoreCache` LRU：对已冻结主链块调 `verbosity="0x0"`，**暖缓存下静默返 `transactions=[]` 损坏块，冷重启后 `get_block` 返 `null`、`get_block_by_number` 返 `-201 ChainIndexIsInconsistent`**（同块 `v=2` 却正常） | `CBH-CFG-05`, `CBH-CFG-04` | **锁定现状哨兵 `@pytest.mark.known_ckb_bug("FIND-CH-01")`**，归入 **`FG-CHAIN-06` 隔离 Freezer 单节点**，分别实证暖缓存损坏块与冷重启 `null`/`-201` |
| **`FIND-CH-02`** | **真实 CKB 源码 Panic Bug**（冻结块崩溃） | **P0** | `store/src/store.rs:469-477`；`util/reward-calculator/src/lib.rs:90-101` | `ChainStore::get_cellbase`（及 `get_block_txs_hashes`/`get_block_proposal_txs_ids`/`get_block_uncles`）均无 Freezer 回退；`get_block_economic_state` 对冻结块触发 `.get_cellbase(&target.hash()).expect("target cellbase exist")` **直接 Panic** | `CPD-CFG-06` | **强制隔离单节点 + `@pytest.mark.known_ckb_bug("FIND-CH-02")`**！严禁放共享夹具；作为 **`FG-CHAIN-06` 隔离 Freezer 单节点最后一步**执行，捕获连接中断/RPC 任务崩溃并断言进程隔离不波及其他用例 |
| **`FIND-CH-03`** | **`COLUMN_EPOCH` 脏索引**（侧链写入、跨 Epoch 重组与跨 epoch `truncate` 在 0.211.0 已按修好后的行为断言） | **P0** | `chain/src/verify.rs:326-328,481-487,867-907`；`store/src/transaction.rs:299-309,325-333`；`rpc/src/module/chain.rs:1814-1823` | 旧行为：① `insert_epoch_ext` 在 `if new_best_block` 之前执行，侧链跨 epoch 会污染主链 `COLUMN_EPOCH[epoch_number]`；② `detach_block`/`rollback` 不删除 `COLUMN_EPOCH`，跨 epoch Reorg 后查未来 epoch 仍返脏 `EpochView`。**CKB 0.211.0**：侧链 epoch 头不再改写规范链的 epoch 编号索引，跨 epoch Reorg 或 `truncate` 会删掉被卸下的 epoch 索引，因此 `get_epoch_by_number("0x1")` 在侧链场景仍等于当前主链 Epoch 1，`get_epoch_by_number("0x2")` 在跨 epoch Reorg 后返回 `null`，跨 epoch `truncate` 回 Epoch 0 后 `get_epoch_by_number("0x1")` 返回 `null` | `CES-ST-01`, `CES-ST-02`, `CES-OUT-06` | 短高难跨 epoch 重组用例和 truncate 用例都已去掉 `@pytest.mark.known_ckb_bug("FIND-CH-03")` |
| **`FIND-CH-04`** | **真实 CKB 源码 Bug**（`truncate` 留残块 + Indexer 滞留） | **P0** | `chain/src/verify.rs:886-888`；`verify.rs:262-272`；`util/indexer-sync/src/lib.rs:149-182` | ① `truncate` 误遍历空的 `fork.attached_blocks()` 调 `delete_block`，**被截断块体与 `ext.verified=Some(true)` 留存 DB**，可通过 `get_fork_block` 读出，且重提原被截断块命中 `Ok(false)` 无法重接主链；② `truncate` 不发 `notify_new_block`，**域 3 Indexer/RichIndexer 滞留 `old_tip`** 直至新链突破 `old_tip + 1` 才回滚；③ 文档声称 50,000 块限制无代码实现 | `CBH-ST-03`, `CPD-ST-05`, `CMM-OUT-18`, `CMM-ST-03`, `CMM-ST-04` | **锁定现状哨兵 `@pytest.mark.known_ckb_bug("FIND-CH-04")`**，归入 `FG-CHAIN-03` 完整断言残留块可读、重提 `Ok(false)` 与 Indexer 滞留→越过 `old_tip+1` 自愈回滚闭环 |
| **`FIND-CH-05`** | **重大参数静默丢弃**（`get_block_template` 三参无效） | **P0** | `rpc/src/module/miner.rs:33-38,248-249`；`tx-pool/src/service.rs:809-813` | `service.rs:809` 直接模式匹配丢弃 `(_bytes_limit, _proposals_limit, _max_version)`，返回无参缓存模板；三参仅做 serde 语法校验，任何合法值（含 `"0x0"` 与 `u64::MAX`）均零业务效果（与文档描述直接相反） | `CMM-IN-06`, `CMM-IN-07` | **锁定现状哨兵 `@pytest.mark.known_ckb_bug("FIND-CH-05")`**，在 `FG-CHAIN-01` 锁定 `"0x0"` 与 `u64::MAX` 均返回相同模板 |
| **`FIND-CH-06`** | **真实 CKB 源码 Panic Bug**（`calculate_dao_field` `.expect()`） | **P0** | `rpc/src/module/test.rs:722-724,755-760` | `calculate_dao_field`（及内部调用它的 `generate_block_with_template`）在 `parent_hash` 不存在与 `dao_field()` 失败时直接 `.expect(...)` **导致 RPC 任务 Panic** 而非返标准 JSON-RPC 错误 | `CMM-IN-24`, `CMM-OUT-14` | **强制隔离单节点 + `@pytest.mark.known_ckb_bug("FIND-CH-06")`**！归入 **`FG-CHAIN-06` 独立隔离节点**，避免拖垮共享节点或污染日志 |
| **`FIND-CH-07`** | **真实 CKB 源码高危缺陷**（`process_block_without_verify` 孤块永久阻塞 + 失败仍广播） | **P0** | `rpc/src/module/test.rs:612-626`；`chain/src/chain_service.rs:105-139`；`chain/src/chain_controller.rs:104`；`sync/src/orphan_broker.rs:122` | ① **孤块永久阻塞**：孤块不触发 `verify_callback` 致 RPC 线程永久挂起直至父块到达；② **失败仍广播**：`broadcast=true` 在 `ret.is_ok()` 之前无条件执行，校验失败返 `null` 却仍广播 `CompactBlock`；③ `Switch::DISABLE_ALL` 仍不跳过 `number<1` 与 `UnclesBodyVerifier`；④ 上链块写入 `BlockExt.cycles = None`；⑤ 文档误称二进制入参实为 JSON `Block` | `CBH-OUT-06`, `CMM-OUT-19`, `CMM-OUT-20`, `CMM-OUT-21`, `CMM-ST-09` | **强制隔离单节点 + `@pytest.mark.known_ckb_bug("FIND-CH-07")`**！归入 **`FG-CHAIN-06` 独立隔离节点**；孤块阻塞用例必须用子线程 + 有限 timeout + 补父块确定性唤醒，严禁裸挂死 |
| **`FIND-CH-08`** | **隐蔽契约陷阱**（`submit_block` 静默覆写头根 + 无视 `work_id` + 废弃码 `-3`） | **P1** | `rpc/src/module/miner.rs:260-262,376`；`util/types/src/extension.rs:33-64` | `submit_block` 忽略 `work_id`（仅打日志），并在验证前调 `block.into_view()` **静默重算覆写 `transactions_root`/`proposals_hash`/`extra_hash`**（Dummy PoW 下全零根照常上链、永远命中不了 `MerkleRootVerifier`）；全部业务拒收沿用已废弃码 `-3` | `CMM-IN-09`, `CMM-IN-17`, `CMM-IN-12`~`16` | **固化进 Oracle + 哨兵锁定**：在 `FG-CHAIN-02` 独立锁定全零根覆写返回新哈希与 `-3` 错误码，`chain_builder.py` 默认真实计算三根哈希以兼容 Eaglesong |
| **`FIND-CH-09`** | **反直觉实现缺陷**（`get_live_cell(false, true)` 池输出仍返 `data`） | **P1** | `tx-pool/src/service.rs:1115-1131`；`tx-pool/src/pool_cell.rs:19-31`；`util/jsonrpc-types/src/cell.rs:54,101` | `PoolCell::cell` 忽略 `_eager_load=false` 预填完整 `mem_cell_data`，导致池内未确认输出即使传 `with_data=false` 仍返回完整 `cell.data`（512KB 输出触发 >1 MiB 响应放大）；且两条路径均永不返回文档中的 `"dead"` 状态 | `CPD-OUT-01`, `CPD-OUT-04`, `CPD-SC-03` | **锁定现状哨兵 `@pytest.mark.known_ckb_bug("FIND-CH-09")`**，写入 `INV-CHAIN-06` 对照已确认 `with_data=false => data=null` vs 池内仍返非空 `data` |
| **`FIND-CH-10`** | **证明校验**（0.211.0 已补 `is_main_chain` 检查） | **P1** | `rpc/src/module/chain.rs` 的 `get_main_chain_block`；`merkle-cbt 0.3.2` | ① CKB 0.211.0 起 `verify_transaction*_proof` 会检查 `is_main_chain`，Reorg 后滞留 DB 的分叉块旧证明，以及 `truncate` 后不再位于主链的块的旧证明，都返回 `-32602` / `Cannot find block ... on the main chain`；② `indices` 与返回值按**叶哈希字典序升序**，同一组交易的 `transactions_proof.indices` 与 `witnesses_proof.indices` 可同集异序 | `CPD-OUT-13`, `CPD-OUT-15`, `CPD-ST-02` | 分叉块证明按 0.211.0 的拒绝结果断言；`INV-CHAIN-07` 仍严格按叶哈希字典序比对，防客户端误用列表顺序相等 |
| **`FIND-CH-11`** | **四重实现与文档偏差**（`calculate_dao_maximum_withdraw`） | **P1** | `rpc/src/module/experiment.rs:114-130,250-295`；`store/src/data_loader_wrapper.rs:131-133` | ① 溢出错误实返 **`-5`（`DaoError`）**非文档 `-1`；② `WithdrawingOutPoint` **完全忽略 `out_point.index`**（`"0xffffffff"` 照常成功）而 `WithdrawingHeaderHash` 严格校验；③ `WithdrawingHeaderHash` **缺少 `is_main_chain` 检查**，侧链头可算成功；④ 不校验 DAO type 脚本与存活态 | `CPD-IN-29`, `CPD-IN-30`, `CPD-OUT-25`, `CPD-OUT-26`, `CPD-ST-04` | **以源码定真值 + 标记 `@pytest.mark.known_ckb_bug("FIND-CH-11")`**（针对 `index` 忽略与缺 `is_main_chain`），全项纳入 `FG-CHAIN-01/02/03` |
| **`FIND-CH-12`** | **快照隔离差异 + 注释双错**（`get_block_filter` 与 `Header` Schema） | **P1** | `rpc/src/module/chain.rs:346,1734`；`util/types/src/utilities/block_filter.rs:50-61`；`blockchain.mol:84-87` | ① `get_block_filter` 唯一不走 `Snapshot` 直读 `ChainDB`（并发 Reorg 窗口无单快照原子性，且读 `get_block_body` 冻结后补建会漏交易）；② `Header` 是固定 **208B `struct`** 非 `table`；③ `BlockFilter.hash` 实际对 `data` 先求内层 `blake2b_256`（`blake2b(parent \|\| blake2b(data))`），注释漏写内层哈希 | `CBH-OUT-09`, `CBH-OUT-18`, `CBH-ST-10`, `CBH-CFG-10` | **固化进 Oracle（`INV-CHAIN-04`/`INV-CHAIN-05`）**；并发竞态放 `FG-CHAIN-06` 观察无崩溃与最终一致 |
| **`FIND-CH-13`** | **存在性短路反序 + `get_blockchain_info` 创世/IBD 陷阱** | **P1** | `rpc/src/module/chain.rs:1652-1707,2127-2311`；`stats.rs:111-118`；`shared/src/shared.rs:382-394` | ① `get_block*`/`get_header*` 先判存在性返 `null` 吞越界 `verbosity`，而 `get_fork_block` 仅对主链短路、对不存在哈希仍验 `verbosity` 报 `-32602`；② Height 0 `blockchain_info.epoch` 为 `genesis_epoch_length << 40` 而 `tip.epoch == "0x0"`；③ `is_initial_block_download` 进程内 `AtomicBool` **单向锁存**，`truncate` 回创世永不回 `true` | `CBH-IN-23`, `CBH-IN-24`, `CES-OUT-19`, `CES-OUT-21`, `CES-ST-02` | **固化进 Oracle（`INV-CHAIN-11`）与短路哨兵**：`FG-CHAIN-01` 锁定双方向短路，`FG-CHAIN-02/03` 锁定创世打包特例与 `truncate` IBD 锁存 |
| **`FIND-CH-14`** | **经济/中位数/软分叉精度与可达性真相** | **P2** | `reward-calculator/src/lib.rs:135-156`；`header_provider.rs:47-49`；`spec/src/lib.rs:530-555`；`spec/src/hardfork.rs:21-51` | ① 40%/60% 费率分配为**逐笔先扣 `floor(fee*40%)` 再累加**（非总和乘 60%）；② 偶数块中位时间取 `T[k >> 1]` 偏大值；③ `v0.211.0` 公链 `get_deployments_info().deployments == {}` 而 dev 恒 `active`，无法靠配置驱动 RFC0043 5 态机，且信号位在 `cellbase.witnesses[0]` 而非块头 `version`；④ 公链静默忽略 `[params.hardfork].ckb2023`；⑤ `Deployment.bit` 为裸 JSON int | `CPD-OUT-20`, `CES-OUT-10`, `CES-OUT-11`, `CES-OUT-14`, `CES-OUT-25`, `CES-OUT-26`, `CES-CFG-07` | **以源码定真值（`INV-CHAIN-08`/`12`/`13`）**：全部公式由 `chain_asserter.py` 独立逐笔/逐 bit 复算 |
| **`FIND-CH-15`** | **通用协议/宏/传输/配置不对称（跨域复用）** | **P2** | `rpc/src/server.rs:119-129,165`；`uints.rs:60-78`；`tx-pool/src/process.rs:445-460`；`test.rs:685` | ① Axum 未绑定 `rpc.max_request_body_size`，HTTP/TCP 硬限 **2 MiB**（但响应可超 2 MiB）；② `Uint32/64` 接受 `"0x+1"`/`"0x+00"` 正号；③ 含尾部 `Option` 接口静默忽略多余位置参；④ `remove_transaction` 模板脏缓存（延用域 2 `FIND-02`）；⑤ 无 `[block_assembler]` 时 `Miner` 返 `-4` 而 `IntegrationTest` 返 `-1`；⑥ `generate_epochs` 无循环上界 | `CBH-IN-03/15`, `CBH-SC-06`, `CES-IN-14`, `CMM-IN-03/18`, `CMM-OUT-04`, `CMM-CFG-02` | **锁定现状哨兵**：协议边界统一在 `FG-CHAIN-01` 批跑，`generate_epochs` 用例严禁传超大整数（如 `0xffffff`）防挂死 |
| **`FIND-CH-16`** | **存量框架真实 Bug #1**（`framework/rpc.py` 丢参/缺方法） | **P1** | `framework/rpc.py:38-40,126-134` | ① `get_header_by_number(block_number, verbosity)` 注释掉了 `verbosity`，始终只发 1 参；② `get_block_template` 注释掉了全部 3 个可选参，始终发 `[]`；③ 完全缺失 `get_header` 与 `process_block_without_verify` 方法；④ `get_tip_block_number` 强转 `int` 丢弃线编码 | `CBH-IN-19`, `CBH-OUT-09`, `CMM-IN-05`~`08`, `CMM-OUT-19` | **在 `1.B.0` 底座 PR 中直接兼容修复**（不破坏存量调用方，且域 1 新套件一律优先用 `call_full`/`call_raw` 校验线编码与错误码） |
| **`FIND-CH-17`** | **存量框架真实 Bug #2**（`framework/helper/miner.py` 篡改与全零根） | **P1** | `framework/helper/miner.py:109-131` | `block_template_transfer_to_submit_block` 原地 `insert(0)` 篡改入参 `block["transactions"]`、硬编码 `uncles: []` 丢弃候选叔块、且硬编码全零 `extra_hash`/`proposals_hash`/`transactions_root`（仅靠 `FIND-CH-08` 在 Dummy 链侥幸工作） | `CMM-OUT-05`, `CMM-OUT-06`, `CMM-CFG-08` | **在 `1.B.0` `chain_builder.py` 中提供无副作用纯函数构造器**，真实计算三根哈希并保留 `uncles`，不改动旧文件防破坏非域 1 调用 |
| **`FIND-CH-18`** | **存量测试真实 Bug #3**（`test_02_after_hardfork.py` 缺 16 进制基数） | **P1** | `test_cases/ckb2023/test_02_after_hardfork.py:61-63` | 使用 `int(current_epoch_result["number"].replace("0x", ""))` 缺少基数 `16`，epoch 达到 `0xa` 即崩 `ValueError` | `CES-OUT-01`, `CES-OUT-04` | **在 `1.B.7` 收口清理 PR 中直接修复为 `int(..., 16)`** |

> **关键防拖垮铁律（Isolate-the-Crash）**：`FIND-CH-02`（Freezer `get_block_economic_state` panic）、`FIND-CH-06`（`calculate_dao_field` `.expect()` panic）与 `FIND-CH-07`（`process_block_without_verify` 孤块阻塞与非法块注入）**绝对禁止**进入共享主节点 `FG-CHAIN-01..05`，全部物理隔离至 `FG-CHAIN-06` 专属独立单节点执行！

---

## 2. 域级跨接口不变量（`INV-CHAIN-01` ~ `INV-CHAIN-14`）与同点多视图对账器设计

### 2.1 域 1 跨接口不变量唯一权威定义表（消除 4 卡局部编号冲突）

因 4 份单接口分析卡在 `1.A.1`~`1.A.4` 阶段并行撰写，`CBH`/`CPD`/`CES` 三卡各自局部使用了 `INV-CHAIN-04`~`07`。本表作为 **域 1 唯一权威定义源**，将全部跨接口不变量统一收编为 **`INV-CHAIN-01` ~ `INV-CHAIN-14`**，显式标注原单卡映射关系，供 `framework/chain_asserter.py` 与 `1.B` 全量实现零歧义引用（同时消除一切悬空引用）：

| 权威不变量 ID | 原单卡映射 | 名称 | 参与对账的 RPC 接口集合 | 必须成立的精确数学与状态不变量（冻结源码真值） | 跨域挂钩 |
| --- | :-: | --- | --- | --- | --- |
| **`INV-CHAIN-01`** | 全 4 卡一致 | **规范链高度、哈希与块头一致律** | `get_tip_block_number` / `get_tip_header` / `get_block_hash` / `get_header` / `get_header_by_number` / `get_block` / `get_block_by_number` / `get_consensus` | 对任意 `n ∈ [0, tip]`：`get_block_hash(n) == h_n != null`、`get_block_hash(tip + 1) == null`、`get_block_hash(0) == consensus.genesis_hash`；`get_header(h_n) == get_header_by_number(n) == get_block(h_n).header == get_block_by_number(n).header`；`n == tip` 时全等于 `get_tip_header()` 与 `get_tip_block_number()`；头类 3 接口在 `v=0` 返回逐字节相同的 208B hex | `INV-POOL-01` |
| **`INV-CHAIN-02`** | 全 4 卡一致 | **块内交易、Cycles 与 `header.dao` 一致律** | `get_block(with_cycles=true)` / `get_block_by_number(with_cycles=true)` / `get_transaction` / `calculate_dao_field` / `get_fee_rate_statistics` | 1. 正常验证非创世主链块：`len(cycles) == len(txs) - 1`，`i = 0`（cellbase）及创世全交易 `get_transaction.cycles == null`，`i >= 1` 满足 `cycles[i-1] == get_transaction(tx_i.hash).cycles` 且全字段一致；<br>2. 创世块与纯 cellbase 空块 `cycles == []`；`process_block_without_verify` 块 `cycles == null` 且被 `get_fee_rate_statistics` 跳过；<br>3. 规范块 `header.dao == calculate_dao_field(template)` | `INV-POOL-02`<br>`INV-POOL-09` |
| **`INV-CHAIN-03`** | 全 4 卡一致 | **规范链与非规范侧链 / 截断块互斥隔离律** | `get_fork_block` / `get_block` / `get_header` / `get_block_filter` / `get_block_median_time` / `get_transaction` / `get_live_cell` | 对任意滞留 DB 的非规范块（侧链块或 `truncate` 残留块）`h_fork`：`get_fork_block(h_fork) != null` **当且仅当** `get_block(h_fork) == null && get_header(h_fork) == null && get_block_filter(h_fork) == null && get_block_median_time(h_fork) == null`；其独有交易在 `get_transaction` 恒返 `"unknown"`、输出在 `get_live_cell` 恒返 `"unknown"` | `INV-POOL-02` |
| **`INV-CHAIN-04`** | `CBH-04` | **GCS 区块过滤器链式承诺与成员完备律** | `get_block_filter` / `get_block_by_number` / `get_block_hash` | 对已构建过滤器的主链高度 `n ∈ [0, tip]`：`filter_hash(0) == blake2b_256(0x00*32 \|\| blake2b_256(data(0)))`，`filter_hash(n) == blake2b_256(filter_hash(n-1) \|\| blake2b_256(data(n)))`；块内所有非 cellbase 消费输入 Cell 与全部交易输出 Cell 的 `lock_hash` 及非空 `type_hash` 在 GCS 过滤器中零假阴性命中 | — |
| **`INV-CHAIN-05`** | `CBH-05` | **Molecule 二进制 `verbosity=0` ↔ JSON 双向等价律** | `get_block*(v=0/2)` / `get_header*(v=0/1)` / `get_tip_header(v=0/1)` / `get_fork_block(v=0/2)` | 所有 `v=0` 输出满足 `^0x([0-9a-f]{2})+$`；头类固定 208 字节（418 字符），独立按 `struct Header` 偏移解码全部 11 字段与 `v=1` 全等且 `blake2b_256(raw_208B) == hash`；块类独立按 `table Block`（无扩展）/ `table BlockV1`（含扩展）解码后全字段与 `v=2` 100% 一致（受 `FIND-CH-01` 冻结块约束） | — |
| **`INV-CHAIN-06`** | `CPD-04` | **LiveCell 四视图一致律与池输出 `with_data` 边界** | `get_live_cell` / `get_transaction` / `get_raw_tx_pool(true)` / `get_cells` | 1. 已确认活输出 `op`：`status=="live"`, `block_hash == get_tx.tx_status.block_hash`，`output == tx.outputs[idx]`，`data.content == tx.outputs_data[idx]`，`data.hash == (0x00..00 if "0x" else blake2b_256(content))`，`with_data=false => cell.data == null`；<br>2. 池内活输出：`include_tx_pool=false => unknown`，`include_tx_pool=true => live & block_hash=null`（锁定 `FIND-CH-09`：`with_data=false` 仍返完整 `data`）；被池消费父输出在 `include_tx_pool=true` 返 `unknown`；<br>3. 已消费/越界/孤儿池均折叠为 `unknown`（永不返 `"dead"`）；与追平后的 `get_cells` 一致 | `INV-POOL-02`<br>`INV-IDX-01` |
| **`INV-CHAIN-07`** | `CPD-05` | **Merkle Proof 与 `transactions_root` 密码学重构律** | `get_transaction_proof` / `verify_transaction_proof` / `get_transaction_and_witness_proof` / `verify_transaction_and_witness_proof` / `get_block` | 1. 对任意规范块 `B`（`N` 笔 tx）及非空去重子集 `S`：`tx_proof.proof == tx_w_proof.transactions_proof`；`tx_proof.witnesses_root == CBMT_root(witness_hashes(B))`；`CBMT_root([reconstruct(tx_proof.proof, tx_hashes(S)), witnesses_root]) == B.header.transactions_root`；`CBMT_root([reconstruct(transactions_proof), reconstruct(witnesses_proof)]) == B.header.transactions_root`；<br>2. 双 `verify_*` 均返按 `tx_hash` 字典序升序的 `S`，且 `proof.indices` 按叶哈希字典序升序、`idx == N - 1 + tx_index`；<br>3. CKB 0.211.0：分叉滞留块在 `verify_*` 返回 `-32602` / `Cannot find block ... on the main chain` | — |
| **`INV-CHAIN-08`** | `CPD-06` | **经济状态与 Cellbase 奖励逐 Shannon 守恒律** | `get_block_economic_state` / `get_block*` / `get_epoch_by_number` / `get_consensus` | 1. `delay = tx_proposal_window.farthest + 1`；`N >= 1` 仅当 `tip >= N + delay` 非空且 `finalized_at == get_block_hash(N + delay)`；<br>2. `issuance.primary == miner_reward.primary == block_reward(N)`（含余数 `+1`），`miner_reward.secondary == floor(issuance.secondary * parent_u / parent_c)`；<br>3. `committed == Σ(fee_i - floor(fee_i * proposer_ratio))`（逐笔舍入），`proposal == Σ_{earliest_in_N} floor(fee_j * proposer_ratio)`；<br>4. `get_block(finalized_at).transactions[0].outputs[0].capacity == primary + secondary + committed + proposal` | — |
| **`INV-CHAIN-09`** | `CPD-07` | **NervosDAO 最大提现额独立 AR 公式与 Phase 2 一致律** | `calculate_dao_maximum_withdraw` / `get_header` / `get_transaction` / `send_transaction` | 1. `ar(H) = u64_le(H.dao[8..16])`，`occupied = (8 + lock_bytes + type_bytes + len(data)) * 10^8`：`max_withdraw == occupied + floor((capacity - occupied) * ar(H_w) / ar(H_d))`；<br>2. 同占容 Phase 1 下 `WithdrawingHeaderHash(H_w) == WithdrawingOutPoint(phase1_op)`（不同占容按 Phase 1 输出重算）；<br>3. 链上 Phase 2 提现 `output <= M - fee` 成功、`M + 1` 必拒收 | `INV-POOL-02` |
| **`INV-CHAIN-10`** | `CES-04` | **Epoch 连续性、当前/历史查询与 `COLUMN_EPOCH` 边界** | `get_current_epoch` / `get_epoch_by_number` / `get_tip_header` / `get_consensus` | 1. 在无侧链/截断跨 epoch 污染的线性规范链上：对 `e ∈ [0, cur.number]` 满足 `E[0].start_number == 0`、`E[e].number == e`、`E[e+1].start_number == E[e].start_number + E[e].length`、`E[cur.number] == cur`，且从未触达的 `e > cur.number` 返 `null`；<br>2. `cur.start_number <= tip.number < cur.start_number + cur.length` 且 `tip.compact_target == cur.compact_target`；`tip.number > 0` 时解包 `tip.epoch` 精确匹配 `(cur.number, tip.number - cur.start_number, cur.length)`；<br>3. `permanent_difficulty_in_dummy=false` 时满足 NC-Max DAA 三步逐 bit 公式；0.211.0 上侧链跨 epoch 写入、跨 epoch Reorg 和跨 epoch `truncate` 不再留下脏索引；`truncate` 回 Epoch 0 后，`get_epoch_by_number("0x1")` 返回 `null` | — |
| **`INV-CHAIN-11`** | `CES-05` | **`get_blockchain_info` 六字段全域对账与 IBD 锁存律** | `get_blockchain_info` / `get_consensus` / `get_tip_header` / `get_current_epoch` / `get_block_median_time` | 1. `info.chain == consensus.id`、`info.alerts == []`；<br>2. `info.epoch == (cur.length << 40)`（Height 0 特例）或 `tip.epoch`（Height `>= 1`）；<br>3. `info.difficulty == compact_to_difficulty(tip.compact_target)`；<br>4. `info.median_time == get_block_median_time(tip.hash)`；<br>5. `info.is_initial_block_download` 同进程内一旦为 `false` 即永久锁存（`truncate` 不复位，仅进程重启复位） | — |
| **`INV-CHAIN-12`** | `CES-06` | **`get_block_median_time` 滑动窗口独立排序中位数律** | `get_block_median_time` / `get_consensus` / `get_header_by_number` | 对任意规范高度 `N`（哈希 `H`）：设 `W = consensus.median_time_block_count`（默认 `37`），`lo = max(0, N - W + 1)`，将 `header[lo..=N].timestamp` 升序排列得 `T[0..k]`（`k = N - lo + 1`），必有 `get_block_median_time(H) == T[k >> 1]`（偶数取严格偏大值，非均值）；任意侧链/叔块/截断块/未知哈希恒返 `null` | — |
| **`INV-CHAIN-13`** | `CES-07` | **共识参数、三链软硬分叉与 `get_deployments_info` 一致律** | `get_consensus` / `get_deployments_info` / `get_tip_header` / `get_current_epoch` / `get_block_hash` | 1. `consensus.genesis_hash == get_block_hash("0x0")`；`deployments_info.hash == tip.hash` 且 `deployments_info.epoch == cur.number`（纯编号非打包位域）；<br>2. `consensus.id ∈ {"ckb", "ckb_testnet"}` 时 `softforks.light_client.status == "buried"` 且 `deployments_info.deployments == {}`；<br>3. dev/自定义链时 `softforks.light_client.rfc0043` 全部 6 参数与 `deployments_info.deployments.light_client` 逐字段全等（含 `bit` 为裸 int `1`），且 `state == "active"`, `since == "0x0"`；<br>4. `get_consensus()` 在整条链运行期与 Reorg 前后逐字节不变 | — |
| **`INV-CHAIN-14`** | `CMM` 写入口统一 | **块模板、出块写入口与多域级联副作用一致律** | `get_block_template` / `submit_block` / `generate_block` / `generate_epochs` / `generate_block_with_template` / `truncate` / `process_block_without_verify` ↔ 域 2/3/4/5 | 1. 新主链块确认后：`INV-CHAIN-01/02` 成立、池交易转 `committed` 并清池、模板 `work_id` 递增刷新、peer 同步追平、Indexer 追平、WS `new_tip_header`/`new_tip_block` 精确送达；<br>2. `get_block_template` 满足 CPFP package 费率降序与 `FIND-02`（`remove_transaction` 脏缓存 vs `clear_tx_pool` 复位）；<br>3. `truncate` 立即回退规范链并重置 `pool_map` 与块模板，保留 `recent_reject` 与残余块体（`FIND-CH-04`），Indexer 滞留至新链达 `old_tip + 1` 回滚自愈 | `INV-POOL-01`<br>`INV-POOL-05`<br>`INV-POOL-08`<br>`INV-IDX-01`<br>`INV-NET-01`<br>`INV-SUB-01` |

---

### 2.2 复用对账器 `framework/chain_asserter.py` 与构造器 `framework/helper/chain_builder.py` 架构设计

严格遵循以下三条工程铁律：
1. **零重复造轮子**：`chain_builder.py` **直接导入复用** `framework/helper/tx_pool_builder.py` 已落仓的纯 Python 密码学与交易组装原语（`ckb_blake2b`、`ckb_blake2b_hex`、`pack_mol_bytes`、`pack_script`、`calc_script_hash`、`pack_out_point`、`pack_cell_input`、`pack_cell_output`、`pack_transaction`、`unpack_transaction`、`calc_tx_hash`、`calc_witness_hash`、`serialized_size_in_block`、`occupied_capacity`、`build_transfer_tx`、`build_sized_tx`、`sign_secp256k1_tx`、`discover_dev_context`、`wait_until`），以及 `framework/tx_pool_asserter.py` 的线编码校验器（`assert_wire_hex_uint`、`assert_wire_hex_bytes`、`assert_wire_h256`）与 `framework/light_fixture.py` 的 `light_dev_node`；
2. **严格满足 `.pylintrc`（`max-args=5`、`max-line-length=100`）**：类方法含 `self` 最多 5 个参数，复杂上下文统一以 `@dataclass(frozen=True)` 封装；
3. **100% 独立数学 Oracle（零循环自证）**：所有 Molecule 解码、CBMT 树根重构、GCS 过滤器、40%/60% 逐笔舍入、DAO AR 利息、NC-Max DAA 与 37 块中位时间均以纯 Python 从原始字节/块头独立重算，绝不拿 CKB 返回值校验自身。

#### （1）`framework/chain_asserter.py` 核心骨架设计

```python
"""Domain 1 (CHAIN) multi-view reconciler & independent math/crypto oracles.

Reuses wire validators from framework.tx_pool_asserter and blake2b/molecule
primitives from framework.helper.tx_pool_builder. Adheres to .pylintrc
(max-args=5, max-line-length=100).
"""
from dataclasses import dataclass, field
import struct
from typing import Any, Dict, List, Optional, Sequence, Tuple

from framework.helper.tx_pool_builder import (
    calc_tx_hash,
    calc_witness_hash,
    ckb_blake2b,
    ckb_blake2b_hex,
    occupied_capacity,
)
from framework.tx_pool_asserter import (
    assert_wire_h256,
    assert_wire_hex_bytes,
    assert_wire_hex_uint,
)

HEADER_MOLECULE_BYTES = 208
DAO_AR_SCALE = 10**16
SHANNONS_PER_BYTE = 10**8


@dataclass(frozen=True)
class ChainSnapshot:
    """Point-in-time multi-RPC snapshot of canonical chain state."""

    tip_number: int
    tip_header: Dict[str, Any]
    tip_hash_by_num: str
    current_epoch: Dict[str, Any]
    blockchain_info: Dict[str, Any]
    deployments_info: Dict[str, Any]
    consensus: Dict[str, Any]
    tip_median_time: Optional[int]
    tip_filter: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class ChainReconcileOptions:
    """Controls optional checks without exceeding .pylintrc max-args=5."""

    check_filter_chain: bool = True
    check_molecule_v0: bool = True
    check_epoch_linear: bool = True  # False after FIND-CH-03 cross-epoch truncate/fork
    check_median_window: bool = True
    sample_heights: Tuple[int, ...] = ()


@dataclass(frozen=True)
class DaoFieldStats:
    """Decoded 32-byte header.dao = (c_i, ar_i, s_i, u_i) little-endian u64x4."""

    c_total: int
    ar_accumulated: int
    s_secondary: int
    u_occupied: int


@dataclass(frozen=True)
class EconomicOracleInputs:
    """Independent inputs to recompute INV-CHAIN-08 get_block_economic_state."""

    block_number: int
    block_tx_fees: Tuple[int, ...]
    earliest_proposed_tx_fees: Tuple[int, ...]
    parent_dao: DaoFieldStats
    epoch_primary_reward: int
    epoch_secondary_issuance: int
    proposer_ratio: Tuple[int, int] = (4, 10)


# ---------- 1. Independent Pure Math & Crypto Oracles (<= 4 args) ----------

def unpack_dao_field(dao_hex: str) -> DaoFieldStats:
    """Decode 32-byte little-endian header.dao into (c, ar, s, u)."""
    raw = bytes.fromhex(dao_hex[2:])
    assert len(raw) == 32, f"invalid dao length: {len(raw)}"
    c_val, ar_val, s_val, u_val = struct.unpack("<4Q", raw)
    return DaoFieldStats(c_val, ar_val, s_val, u_val)


def unpack_epoch_number_with_fraction(packed_val: int) -> Tuple[int, int, int]:
    """Decode EpochNumberWithFraction -> (number, index, length)."""
    number = packed_val & ((1 << 24) - 1)
    index = (packed_val >> 24) & ((1 << 16) - 1)
    length = (packed_val >> 40) & ((1 << 16) - 1)
    return number, index, length


def compact_to_difficulty(compact_target: int) -> int:
    """Independent CKB compact_to_difficulty (INV-CHAIN-11)."""
    exponent = compact_target >> 24
    mantissa = compact_target & 0x00FFFFFF
    if exponent <= 3:
        target = mantissa >> (8 * (3 - exponent))
    else:
        target = mantissa << (8 * (exponent - 3))
    if target <= 1:
        return (1 << 256) - 1
    return (1 << 256) // target


def calc_cbmt_root(hashes: Sequence[bytes]) -> bytes:
    """Independent Complete Binary Merkle Tree root (merkle-cbt 0.3.2)."""
    if not hashes:
        return b"\x00" * 32
    nodes = [b""] * (len(hashes) - 1) + list(hashes)
    for idx in range(len(hashes) - 2, -1, -1):
        nodes[idx] = ckb_blake2b(nodes[2 * idx + 1] + nodes[2 * idx + 2])
    return nodes[0]


def calc_block_filter_hash(parent_filter_hash: str, filter_data_hex: str) -> str:
    """Independent INV-CHAIN-04 hash = blake2b(parent || blake2b(data))."""
    inner = ckb_blake2b(bytes.fromhex(filter_data_hex[2:]))
    parent = bytes.fromhex(parent_filter_hash[2:])
    return ckb_blake2b_hex(parent + inner)


def calc_median_timestamp(timestamps: Sequence[int]) -> int:
    """Independent INV-CHAIN-12 median = sorted(ts)[len // 2] (upper middle for even)."""
    ordered = sorted(timestamps)
    return ordered[len(ordered) >> 1]


def calc_dao_maximum_withdraw_oracle(
    capacity: int,
    occupied: int,
    deposit_ar: int,
    withdraw_ar: int,
) -> int:
    """Independent INV-CHAIN-09 exact per-Shannon DAO withdraw formula."""
    counted = capacity - occupied
    return occupied + (counted * withdraw_ar) // deposit_ar


def calc_economic_state_oracle(inp: EconomicOracleInputs) -> Dict[str, int]:
    """Independent INV-CHAIN-08 40%/60% per-tx rounding & secondary reward oracle."""
    numer, denom = inp.proposer_ratio
    committed = sum(fee - (fee * numer) // denom for fee in inp.block_tx_fees)
    proposal = sum((fee * numer) // denom for fee in inp.earliest_proposed_tx_fees)
    secondary_miner = (
        inp.epoch_secondary_issuance * inp.parent_dao.u_occupied
    ) // inp.parent_dao.c_total
    return {
        "primary": inp.epoch_primary_reward,
        "secondary": secondary_miner,
        "committed": committed,
        "proposal": proposal,
        "total_cellbase": inp.epoch_primary_reward + secondary_miner + committed + proposal,
    }


# ---------- 2. Multi-View Domain Reconciler (All methods <= 5 args incl. self) ----------

class ChainAsserter:
    """Domain 1 multi-view reconciler verifying INV-CHAIN-01..14."""

    def __init__(self, rpc_client: Any) -> None:
        self.rpc = rpc_client

    def capture(self) -> ChainSnapshot:
        """Capture canonical chain snapshot across Chain & Stats RPCs."""
        ...

    def assert_all(
        self,
        snap: ChainSnapshot,
        options: Optional[ChainReconcileOptions] = None,
    ) -> None:
        """Verify INV-CHAIN-01, 04, 05, 10, 11, 12, 13 at a quiescent state."""
        ...

    def assert_inv_chain_01_05_headers_and_blocks(
        self, snap: ChainSnapshot, heights: Sequence[int]
    ) -> None:
        """Verify INV-CHAIN-01 & INV-CHAIN-05 (multi-entry + 208B/BlockV1 v=0)."""
        ...

    def assert_inv_chain_02_cycles_and_dao(self, block_hash: str) -> None:
        """Verify INV-CHAIN-02 (with_cycles=true <-> get_transaction.cycles)."""
        ...

    def assert_inv_chain_03_fork_isolation(
        self, fork_hash: str, fork_only_txs: Sequence[str]
    ) -> None:
        """Verify INV-CHAIN-03 (get_fork_block vs main chain & live_cell/get_tx)."""
        ...

    def assert_inv_chain_04_filter_chain(self, heights: Sequence[int]) -> None:
        """Verify INV-CHAIN-04 (chained filter_hash + GCS zero false-negatives)."""
        ...

    def assert_inv_chain_06_live_cell(
        self, out_point: Dict[str, Any], expect_live: bool, include_tx_pool: bool = False
    ) -> None:
        """Verify INV-CHAIN-06 (LiveCell four-view & pool with_data boundary)."""
        ...

    def assert_inv_chain_07_merkle_proofs(
        self, block_hash: str, tx_hashes: Sequence[str]
    ) -> None:
        """Verify INV-CHAIN-07 (offline CBMT rebuild + lex-order + dual verify)."""
        ...

    def assert_inv_chain_08_09_econ_and_dao(
        self, block_hash: str, econ_inputs: Optional[EconomicOracleInputs] = None
    ) -> None:
        """Verify INV-CHAIN-08 (Cellbase conservation) & INV-CHAIN-09 (DAO AR)."""
        ...
```

#### （2）`framework/helper/chain_builder.py` 增量复用职责表

`chain_builder.py` 绝不重复实现 `tx_pool_builder.py` 的 Blake2b、Secp256k1 签名、Transaction Molecule 打包或 UTXO 构造，仅增量补齐域 1 专用的 8 类纯函数工具（全部 `<= 4` 参数）：

| 模块函数 / 数据类 | 复用 `tx_pool_builder.py` 原语 | 域 1 增量能力（零副作用纯函数） |
| --- | --- | --- |
| `pack_header(header_dict)` / `unpack_header_208b(raw)` | `ckb_blake2b` | 固定 208B `struct Header` 双向编解码，验算 `blake2b_256(raw) == header.hash`（`INV-CHAIN-05`） |
| `pack_block(block_dict)` / `unpack_block(raw)` | `pack_transaction` / `unpack_transaction` / `pack_mol_bytes` | 完整解码 4 字段 `table Block` 与 5 字段 `table BlockV1`（含 `uncles`/`proposals`/`extension`），精确测算 `serialized_size_without_uncle_proposals`（`597_000`/`597_001` 字节临界） |
| `calc_transactions_root(txs)` / `calc_proposals_hash(ids)` / `calc_extra_hash(uncles, ext)` | `calc_tx_hash` / `calc_witness_hash` / `ckb_blake2b` | 独立重算块头 3 大承诺哈希，消除 `framework/helper/miner.py` 全零根隐患（`FIND-CH-17`） |
| `build_block_from_template_pure(tpl, opts)` | `copy.deepcopy` + `calc_*_root` | 零原地篡改、支持保留/注入 `uncles`、`proposals`、`extension`、自定义 `timestamp`/`nonce`/`dao` 与精确尺寸填充 |
| `build_side_chain_block(client, parent_hash, opts)` | `build_block_from_template_pure` | 单节点零额外进程 20ms 内造同高度合法/篡改侧链块与叔块（服务 `FG-CHAIN-01/02/03`） |
| `build_dao_deposit_tx` / `build_dao_withdraw_p1_tx` / `build_dao_withdraw_p2_tx` | `build_transfer_tx` / `sign_secp256k1_tx` / `occupied_capacity` | 纯 Python 组装 NervosDAO 存款、Phase 1 提现（含可控 `occupied_capacity` 差异）与 Phase 2 `M`/`M+1` 边界交易 |
| `decode_gcs_filter(data_hex)` / `gcs_match_any(filter_data, block_hash, items)` | `ckb_blake2b` | 纯 Python Golomb-Coded Sets（`P=20, M=784931`, SipHash-2-4）成员查询 Oracle（`INV-CHAIN-04`） |
| `write_custom_chain_spec(base_spec, overrides, dest)` | `light_fixture.py` 配置注入 | 生成自定义 `dev.toml`（短 epoch `genesis_epoch_length=1`、`permanent_difficulty_in_dummy=false`、`tx_proposal_window`、`proposer_reward_ratio`、`ckb2023`、`create_type_id=false` 等） |

---

## 3. 核心状态机形式化建模与高危交错路径检验

### 3.1 `Canonical Chain + Fork/Side-Chain + Freezer + Epoch + DAO + Truncate/Reorg` 联合状态迁移图

以下 Mermaid `stateDiagram-v2` 完整刻画域 1 规范链区块、侧链、Freezer 冷存储、Epoch 索引、DAO 生命周期与 `truncate`/Reorg 的耦合状态迁移（含高危缺陷迁移边）：

```mermaid
stateDiagram-v2
    [*] --> Genesis : 冷启动Height0 IBD=true Epoch0

    state "主链区块与存储生命周期" as ChainLifecycle {
        Genesis --> CanonicalActive : submit_block或generate_block推进
        CanonicalActive --> CanonicalActive : 正常出块与两阶段确认推进
        CanonicalActive --> SideChainDetached : 收到更高总难度分叉触发Reorg
        CanonicalActive --> TruncatedResidual : truncate回退至更低祖先
        CanonicalActive --> FrozenAncient : Freezer到达THRESHOLD_EPOCH=2执行归档

        SideChainPending --> SideChainPending : 收到同难或低难侧链块跳过上下文校验
        SideChainPending --> CanonicalActive : 后续更重块补跑ContextualBlockVerifier通过并Reorg
        SideChainPending --> InvalidMarked : 后续Reorg时刻ContextualBlockVerifier拒收
        SideChainPending --> PurgedByFreezer : Freezer归档周期清除侧链块体

        SideChainDetached --> CanonicalActive : 更重分支再次Reorg回归主链
        SideChainDetached --> PurgedByFreezer : Freezer归档周期清除非规范块

        TruncatedResidual --> TruncatedResidual : 块体与ext.verified留存DB重提旧块返Ok_false
        TruncatedResidual --> RebuiltNewBranch : 在截断祖先上挖新块突破old_tip加1触发Indexer回滚

        FrozenAncient --> FrozenWarmCacheCorrupt : get_packed_block暖缓存返空交易损坏块
        FrozenAncient --> FrozenColdInconsistent : 重启冷缓存get_packed_block返null或-201
        FrozenAncient --> FrozenEconPanic : get_block_economic_state缺get_cellbase回退触发Panic
    }

    state "Epoch与IBD耦合态" as EpochIbd {
        EpochLinear --> EpochDirtyIndex : 旧行为：侧链跨Epoch覆写或truncate未删COLUMN_EPOCH；0.211.0 会删除被卸下的索引
        IbdTrue --> IbdFalseLatched : 任意新块时间戳距今小于24h
        IbdFalseLatched --> IbdFalseLatched : truncate回Genesis仍永久锁存false
        IbdFalseLatched --> IbdTrue : 节点进程重启重算IBD
    }

    state "DAO存款与提现生命周期" as DaoLifecycle {
        DaoDeposited --> DaoPhase1Withdrawing : 链上写入Phase1输出锁定时点ar_w
        DaoPhase1Withdrawing --> DaoPhase2Finalized : 越过180Epoch锁定窗口按M提现成功
        DaoDeposited --> DaoDetachedByReorg : 存款块被Reorg回滚calculate_dao报-32602
    }

    CanonicalActive --> NoVerifyInjected : process_block_without_verify跳过校验写入cycles=null
    NoVerifyInjected --> OrphanRpcHang : 传入未知父块孤块永久阻塞RPC线程
```

---

### 3.2 轻量 Python 形式化状态机检验（12 条高危交错路径实证）

本阶段构建轻量可执行 Python 状态机模型（精确编码 `COLUMN_INDEX`、`COLUMN_BLOCK_BODY`、`StoreCache` LRU、`Freezer`、`COLUMN_EPOCH`、`COLUMN_TRANSACTION_INFO`、`BlockExt.verified`、`TxPool`、`IndexerSyncService`、`ibd_finished` 与 `process_block_without_verify` 语义），并对 **12 条域 1 高危交错路径** 完成可执行断言检验（实跑 **12 / 12 全部通过**，精准复现全部反例与隔离边界）：

| 路径 ID | 高危交错序列 | 违背的直觉不变量 / 隐藏陷阱 | 源码精确根因 | Python FSM 检验结论 | 承接黄金夹具与原子点 |
| :-: | --- | --- | --- | --- | --- |
| **`PATH-CH-01`** | `mine(Epoch > 2)` → `Freezer` 归档 → 暖缓存 `get_block(v=0)` → 冷重启 `get_block(v=0)` / `get_block_by_number(v=0)` | **违例**：主链冻结块 `v=2` 完整可读，但 `v=0` 暖缓存竟返 `transactions=[]` 损坏块，冷重启后变 `null` / `-201` | `store/src/store.rs:498-543` `get_packed_block` 漏查 `freezer()`，且 `wipe_out_frozen_data` 未清 `StoreCache` | **已验证**（`FIND-CH-01` 真实反例） | `FG-CHAIN-06`：`CBH-CFG-04`, `CBH-CFG-05`, `CBH-CFG-06` |
| **`PATH-CH-02`** | `mine(Epoch > 2)` → `Freezer` 归档 → `get_block_economic_state(frozen_block)` | **进程级崩溃**：同一冻结块 Proof 与 DAO 查询均正常，唯有经济状态直接触发 RPC 任务 Panic | `store/src/store.rs:469-477` `get_cellbase` 无 Freezer 回退 + `reward-calculator/src/lib.rs:90-101` `.expect()` | **已验证**（`FIND-CH-02` 崩溃隔离） | `FG-CHAIN-06`：`CPD-CFG-06`（独立 Freezer 节点末步执行） |
| **`PATH-CH-03`** | 侧链 `B2` 跨入 `Epoch 1` → 跨 Epoch `truncate(genesis)` → `get_epoch_by_number("0x1")` | 0.211.0 上侧链 epoch 头不再覆写主链 `COLUMN_EPOCH[1]`。跨 epoch `truncate` 回 Epoch 0 后，`get_epoch_by_number("0x1")` 返回 `null`，不再返回旧 Epoch 1 | 0.211.0 只在分叉成为主链后更新规范 epoch 编号索引；`truncate` 走 `rollback`，卸下 epoch 起始块时由 `detach_block` 删除对应的 `COLUMN_EPOCH` | 正式版 0.211.0 上，truncate 用例在截断回高度 9 后断言 `get_epoch_by_number("0x1")` 为 `null`，已通过 | `FG-CHAIN-03`：`CES-ST-01`, `CES-ST-02` |
| **`PATH-CH-04`** | `mine(1..5)`（Indexer=5）→ `truncate(H3)` → 重提旧 `H4` → 挖新分支 `N4..N6` | **三重反直觉**：① `H4` 仍留 DB 可经 `get_fork_block` 读出且重提返 `Ok(false)`；② Indexer 滞留 `5` 不立即回滚；③ 新链达 `6 (old_tip+1)` 才触发回滚自愈 | `verify.rs:886-888` 遍历空 `attached_blocks()` 未删块；`indexer-sync/src/lib.rs:149-182` 仅查 `tip+1` | **已验证**（`FIND-CH-04` 完整闭环） | `FG-CHAIN-03`：`CBH-ST-03`, `CMM-OUT-18`, `CMM-ST-03`, `CMM-ST-04` |
| **`PATH-CH-05`** | `Genesis(IBD=true)` → 挖当前时间戳块（`IBD=false`）→ `truncate(genesis)` → 重启节点 | **单向锁存**：`truncate` 回创世块后 `is_initial_block_download` 仍为 `false`，仅重启进程才恢复 `true` | `shared/src/shared.rs:382-394` 进程内 `AtomicBool ibd_finished` 单向锁存 | **已验证**（`FIND-CH-13` 锁存语义） | `FG-CHAIN-02`：`CES-OUT-21`；`FG-CHAIN-03`：`CES-ST-02` |
| **`PATH-CH-06`** | 主链 `H -> A1 -> A2` → 提交含 `InvalidDAO` 的低难侧链 `B1`（`Ok`）→ 提交更高总难 `B2(parent=B1)` | **延迟拒收**：`B1` 入侧链时跳过 `ContextualBlockVerifier` 静默成功，直到 `B2` 试图 Reorg 才回溯拒收 `B1` 并原子保持主链 `A2` | `chain/src/verify.rs:306,356-358` 侧链块设 `ext.verified=None` 延迟校验 | **已验证** | `FG-CHAIN-03`：`CMM-OUT-08`, `CMM-ST-02` |
| **`PATH-CH-07`** | 在主链块 `A2` 取 `tx_proof` → 双节点 Reorg 至 `C1->C2`（`A2` 沦为分叉块）→ `verify_transaction_proof(tx_proof)` | CKB 0.211.0：`get_transaction_proof` 对 `A2` 报错，`verify_transaction_proof` 也因 `A2` 不在主链返回 `-32602` / `Cannot find block ... on the main chain`；`WithdrawingHeaderHash(A2)` 仍成功 | `verify_*` 经 `get_main_chain_block` 校验 `is_main_chain`；`experiment.rs` 的 DAO 头查询仍未按同样方式拒绝侧链头 | **已按 0.211.0 更新**（`FIND-CH-10` 已拒绝，`FIND-CH-11` 仍成功） | `FG-CHAIN-03`：`CPD-OUT-15`, `CPD-OUT-26`, `CPD-ST-02`, `CPD-ST-04` |
| **`PATH-CH-08`** | `submit_block(597_001B)`（`-3` 拒）→ `submit_block(550KB 单笔大 tx)`（`Ok` 上链）→ 双节点 Reorg 回池 | **共识/池尺度夹缝**：`597_000B` 满块与 `597_001B` 严格截断，但 `550KB` 绕过 `send_transaction` `512KB` 上链并在 Reorg 后穿透回池 | `consensus.max_block_bytes = 597_000` vs `tx_size_limit = 512_000`；`readd_detached_tx` 跳过 `non_contextual_verify` | **已验证**（跨域衔接 `FIND-04`） | `FG-CHAIN-04`：`CBH-SC-02/03/05`, `CPD-SC-02/03`, `CMM-SC-01/02` |
| **`PATH-CH-09`** | 池内提交 512KB 大输出交易 → `get_live_cell(op, with_data=false, include_tx_pool=true)` | **违例**：已确认 Cell `with_data=false` 返 `data=null`，但池内未确认 Cell 无视 `with_data=false` 返完整 >1 MiB hex `data` | `tx-pool/src/pool_cell.rs:19-31` 忽略 `_eager_load` 预填 `mem_cell_data` | **已验证**（`FIND-CH-09` 放大陷阱） | `FG-CHAIN-02`：`CPD-OUT-04`；`FG-CHAIN-04`：`CPD-SC-03` |
| **`PATH-CH-10`** | `process_block_without_verify(number=0 畸形块, broadcast=true)` + `process_block_without_verify(孤块, false)` | **双重高危陷阱**：① 失败返 `null` 却已先向 peer 广播 `CompactBlock`；② 孤块永不触发 `verify_callback` 致 RPC 线程永久挂死直至父块到达 | `test.rs:612-626` 先广播后判 `ret.is_ok()`；`orphan_broker.rs:122` 孤块不回调 | **已验证**（`FIND-CH-07` 必须隔离） | `FG-CHAIN-06`：`CMM-OUT-20`, `CMM-OUT-21`, `CMM-ST-09` |
| **`PATH-CH-11`** | `process_block_without_verify(600KB / 错 DAO 块, false)` → `get_block(h, "0x2", with_cycles=true)` | **空元数据分支**：`Switch::DISABLE_ALL` 跳过 `597KB`/DAO 校验强制上链，但 `BlockExt` 写入 `cycles=None`，使 `get_block(with_cycles=true)` 返 `"cycles": null` 且被费率统计跳过 | `chain/src/verify.rs:723` `DISABLE_ALL` 写入 `cycles: None` | **已验证** | `FG-CHAIN-06`：`CBH-OUT-06`, `CMM-OUT-19` |
| **`PATH-CH-12`** | `get_block_template("0x0", "0x0", "0x0")` → 篡改 `transactions_root=0x00..00` + 随机 `work_id` → `submit_block` | **契约静默失效**：模板 3 参全丢弃、`work_id` 不校验、`into_view()` 静默覆写三根哈希并在 Dummy 链上链返回新哈希 | `tx-pool/src/service.rs:809-813` 与 `rpc/src/module/miner.rs:260-262` | **已验证**（`FIND-CH-05`/`08`） | `FG-CHAIN-01`：`CMM-IN-06/07/09`；`FG-CHAIN-02`：`CMM-IN-17` |

---

## 4. 300 原子点 100% 无损双射合并至黄金共享夹具（`FG-CHAIN-01` ~ `FG-CHAIN-06`）

### 4.1 压缩原理与存量耗时诊断（`subtract-before-you-add`）

- **存量域 1 严重性能瓶颈**：
  1. `test_cases/rpc/node_fixture.py` 的 4 节点 1,100 块重型夹具仍被域 1 的 3 个极简文件（`test_get_consensus.py`、`test_get_deployments_info.py`、`test_generate_epochs.py`，合计仅 87 行、6 条极浅断言）重复冷启，浪费 **12 个节点 + 3,300 块（~300s）**；
  2. `test_cases/rpc/test_transaction_proof_indices.py:19` 为 2 条 `verify_*` 边界断言单独预挖 **1,100 块（~75s）**；`test_cases/feature/test_get_live_cell.py` 与 `test_feature/test_generate_epochs.py` 各自预挖 **100 块**；
  3. 4 份域 1 分析卡各自包含 Freezer 用例（共 **6 项** Freezer 原子点：`CBH-CFG-04..06`、`CPD-CFG-06`、`CES-CFG-10`、`CMM-CFG-11`）；因 CKB Freezer 后台线程硬编码 **60s 物理周期**，若按单卡分跑将耗时 `4 × 65s = 260s`！
- **域级无损压缩架构**：将 4 份分析卡原本分散的 **28 个单卡场景组**（7 + 7 + 6 + 8）按「相同配置 + 线性共享状态机 + 危险操作物理隔离 + Freezer 6 合 1 复用」横向融合为 **6 个零冲突黄金共享夹具组（`FG-CHAIN-01` ~ `FG-CHAIN-06`）**：
  - 全量 **L0 Smoke（179 / 300 点，59.7%）仅需 1 次单节点启停**（0→40 块渐进推进，~20–30s）；
  - 全域 **6 项 Freezer 原子点合并至 1 个隔离短 Epoch 节点**（`genesis_epoch_length=1`，只等 1 次 60s tick，先全跑只读/截断验证，最后一步执行会 Panic 的 `CPD-CFG-06`，直接省去 **~195s**）；
  - 所有 Panic / 永久挂死 / `DISABLE_ALL` 注入 / `SIGKILL` / 高并发竞态全部收拢至 `FG-CHAIN-06` 隔离节点，确保 `FG-CHAIN-01..05` 零污染、零崩溃。

### 4.2 6 大黄金共享夹具组总表（300 / 300 唯一主归属精确双射）

> **映射规则**：每个原子点有且仅有 **1 个唯一主归属组**（加总严格等于 **300**，零遗漏、零重复）；跨组顺带由 `ChainAsserter` 复验不重复计分。

| 夹具组 ID | 黄金夹具名称与节点拓扑 | 核心执行编排与一鱼多吃策略 | 主归属原子点精确集合（按 4 前缀列示） | 数量分布 (`CBH/CPD/CES/CMM`) | 合计 |
| --- | --- | --- | --- | :---: | :-: |
| **`FG-CHAIN-01`**<br>纯参数化协议、反序列化、宏不对称、短路哨兵与 Batch L0 快跑组 | **`GoldenChainSingleNodeFixture`**<br>1 节点，默认 dev 配置（启 `Chain`/`Stats`/`Miner`/`Experiment`/`IntegrationTest` + `[block_assembler]` + `"Filter"`），预挖 15 块 + 1 笔 20ms 单节点侧链块（**与 `FG-CHAIN-02` 共享同一实例，零额外启停**） | 全量 `@pytest.mark.parametrize` 毫秒级批跑 30 接口：协议帧 `-32700`/HTTP 405、Path A/B/C 多余参不对称、`Params::Map`、`H256`/`Uint32`/`Uint64`/`bool`/`Block`/`BlockTemplate`/`OutPoint`/`Proof`/`DaoWithdrawingCalculationKind` 7 类边界、`0x+1` 正号陷阱、存在性短路早于 `verbosity` 双方向哨兵、`get_block_template` 三参丢弃（`FIND-CH-05`）、`work_id` 无校验、`out_point.index` 忽略不对称、`DaoError` `-5` 全集、`generate_epochs` 归一化、4 组混合 Batch 及 `enable_deprecated_rpc=false` | • **CBH (26)**: `CBH-IN-01`~`24`, `CBH-ST-08`, `CBH-CFG-02`<br>• **CPD (32)**: `CPD-IN-01`~`30`, `CPD-ST-07`, `CPD-CFG-03`<br>• **CES (25)**: `CES-IN-01`~`23`, `CES-ST-05`, `CES-CFG-03`<br>• **CMM (18)**: `CMM-IN-01`~`11`, `CMM-IN-18`~`23`, `CMM-ST-11` | `26 / 32 / 25 / 18` | **101** |
| **`FG-CHAIN-02`**<br>单节点规范链主状态机、出块写入口与 14 不变量多视图对账主组 | **`GoldenChainSingleNodeFixture`**<br>1 节点（`genesis_epoch_length=10, epoch_duration_target=80, permanent_difficulty_in_dummy=true`），从 `Height 0` 线性推进至 `Height 40` + `generate_epochs("0xb6")` 跨 180 Epoch（L1 末段附 1 轻量 peer 验 `submit_block`/`generate_*` 广播与时间戳同步） | **一条渐进线性状态机 + `ChainAsserter` 在 6+ 关键高度自动核验 `INV-CHAIN-01..14`**：<br>① **Height `0` 创世锚点**：`get_consensus` 24 键、`blockchain_info.epoch` 特例、`ibd=true`、`deployments_info`、创世空 `cycles=[]`、创世经济状态 `null`、创世块/头 `v=0/1/2` 208B 解码与 GCS Filter；<br>② **Height `1..15`**：旧时间戳块 `ibd` 留 `true` → 当前时间块 `ibd` 锁存 `false`；`H=9->10` 跨 Epoch 切换；构造含 `>=3` tx/proposals/uncles/extension 块与 `submit_block` 全部 `Header`/`Block`/`Uncles`/`Contextual` 拒收 + `into_view()` 覆写哨兵；`get_block_template` 16 键/CPFP/`FIND-02` vs `clear_tx_pool`/CandidateUncles；LiveCell 已确认+池内 3 态（锁定 `FIND-CH-09`）；空块/单笔/多笔 Merkle Proof（叶哈希字典序 + 离线 CBMT 重构）；`H=15` 达 `delay=11` 验经济状态 `N+10->N+11`、空块余数 `+1`、40%/60% 逐笔舍入、去重与 Uncle 提案；两阶段确认全状态机与 `calculate_dao_field` 4 类 Oracle；<br>③ **Height `16..40` + `generate_epochs("0xb6")`**：乱序时间戳排序与 `H=36->37->38` 满 37 块滑动窗口踢出创世块；DAO 存款 → Phase 1（同/异占容差）→ 跨 180 Epoch 链上 Phase 2 `M` vs `M+1` 闭环；<br>④ **L1 轻量 peer 尾段**：`submit_block`/`generate_block`/`generate_epochs` P2P 广播、并发 `generate_block` 去重与时间戳漂移同步边界 | • **CBH (16)**: `CBH-OUT-01`~`05`, `07`~`13`, `17`~`19`, `CBH-ST-11`<br>• **CPD (23)**: `CPD-OUT-01`~`06`, `08`~`14`, `16`~`25`<br>• **CES (20)**: `CES-OUT-01`~`04`, `06`~`08`, `12`~`16`, `18`~`24`, `CES-ST-08`<br>• **CMM (23)**: `CMM-IN-12`~`17`, `CMM-OUT-01`~`07`, `09`~`16`, `CMM-ST-07`, `08` | `16 / 23 / 20 / 23` | **82** |
| **`FG-CHAIN-03`**<br>双节点分叉、Reorg、NC-Max DAA、侧链与 `truncate` 跨域综合组 | **`GoldenChainReorgPairFixture`**<br>2 节点（含 Indexer/RichIndexer + WS 订阅，15 块同步后断连分叉；其中 DAA 子场景配 `permanent_difficulty_in_dummy=false, genesis_epoch_length=10`） | **两次轻量双节点拓扑一次性打穿全部分叉/重组/截断联动**：<br>① **分叉与侧链隔离**：`get_fork_block(0/2)` 与主链严格互斥、侧链 `get_block_filter`/`get_block_median_time` 返 `null`、孤儿池对 `get_live_cell` 不可见、多节点 P2P 侧链局部性、侧链 `InvalidDAO` 延迟拒收（`CMM-ST-02`）；<br>② **受控 Reorg 全视图**：主侧链角色互换、短高难高度回退、Filter 链式重建、LiveCell 死 Cell 复活/孤块消失、同交易新高度/新 `tx_index` 重确认 + 滞留分叉块旧 proof 在 `verify_*` 被拒绝（`FIND-CH-10`，0.211.0）与 `WithdrawingHeaderHash` 实态（`FIND-CH-11`）、经济状态重算、跨 Epoch Reorg 后 `get_epoch_by_number` 不再返回被卸下的 epoch（`FIND-CH-03`，0.211.0）、NC-Max DAA 无/含 uncle 独立公式 Oracle；<br>③ **`truncate` 跨域级联与优雅重启**：回退中间块/创世/当前 tip 幂等、残余块体可读且重提旧块 `Ok(false)`（`FIND-CH-04`）、跨 epoch `truncate` 后已卸下的 epoch 查不到（`FIND-CH-03`，0.211.0 返回 `null`）、被截断块的旧证明被拒绝（`FIND-CH-10`，0.211.0）+ IBD 锁存、域 2 池部分清理、域 3 Indexer/RichIndexer 滞留直至新链越过 `old_tip+1` 回滚自愈、WS `new_tip_header`/`new_tip_block` 订阅对照及优雅重启持久性 | • **CBH (10)**: `CBH-OUT-14`~`16`, `20`, `CBH-ST-01`~`05`, `07`<br>• **CPD (9)**: `CPD-OUT-07`, `15`, `26`, `CPD-ST-01`~`06`<br>• **CES (5)**: `CES-OUT-05`, `17`, `CES-ST-01`~`03`<br>• **CMM (10)**: `CMM-OUT-08`, `17`, `18`, `22`, `CMM-ST-01`~`06` | `10 / 9 / 5 / 10` | **34** |
| **`FG-CHAIN-04`**<br>满块 `597_000`/`597_001`、550KB 大块、深 Merkle 树、高 Epoch 与 2 MiB 尺度极值组 | **`GoldenChainScaleFixture`**<br>1 主节点 + 1 轻 Reorg peer（启用 WS/TCP + 循环测试合约，预挖 15 块） | **复用跨域尺度构造器集中验证全部 24 项极限尺度**：<br>① **块体积与夹缝大交易（L1）**：空块、`597_000B` 满块 vs `597_001B` `-3` 拒收、单笔 `550KB`（`outputs_data`/`witnesses`）`submit_block` 上链 + 侧链 `get_fork_block` + Reorg 回池 + LiveCell/WitnessProof JSON 2× 膨胀；<br>② **千笔满块与深 Merkle（L1）**：近千笔小交易满块（10 层深 CBMT 证明 + 500+ outputs 高 `index` + 千笔带费/1,500 满提案经济状态逐 Shannon 累加）、`1_500` vs `1_501` 提案 + `2` 叔块、cellbase witness args/`extension` 临界；<br>③ **2 MiB 传输不对称（L1）**：>2 MiB HTTP `413` / TCP 断连 vs ~5 MiB 多满块 HTTP 响应 Batch；<br>④ **重压长链与高 Cycles（L2）**：`3.5B` 块总 cycles、跨越 64 次减半周期（Epoch `>= 65`）、`MAX_EPOCH_LENGTH=1800` 与大跨度 `generate_epochs` + `truncate` | • **CBH (6)**: `CBH-SC-01`~`06`<br>• **CPD (6)**: `CPD-SC-01`~`06`<br>• **CES (4)**: `CES-SC-01`~`04`<br>• **CMM (8)**: `CMM-SC-01`~`08` | `6 / 6 / 4 / 8` | **24** |
| **`FG-CHAIN-05`**<br>RPC 模块、WS/TCP、Store 缓存、BlockAssembler、PoW、Notify 与三链 Spec/软硬分叉配置矩阵组 | **`IsolatedChainConfigFixture`**<br>1 节点按配置兼容度聚合成 **6 组轻量配置切换**（0–15 块，杜绝 1 配置 1 启停） | **6 组正交配置打包全部非崩溃系统/Spec 配置**：<br>• **Cfg-1（L1）**：启 WS/TCP + `rpc_batch_limit=9` + 修改 `max_request_body_size` → 30 接口三传输层一致、Batch 限流与 2 MiB 锁定；<br>• **Cfg-2（L1）**：模块开关轮换（分别删 `"Chain"`/`"Stats"`/`"Miner"`/`"Experiment"`/`"IntegrationTest"`，及缺 `[block_assembler]` 验 `-4` vs `-1`、`--ba-advanced`、非 Dummy+IntegrationTest CLI 启停拒收）+ 移除/恢复 `"Filter"` 协议自动回补；<br>• **Cfg-3（L1）**：`[block_assembler]` 自定义 `code_hash`/`args`/`hash_type`/`message`/`use_binary_version_as_message_prefix=false` + `update_interval_millis=0`/`notify`/`notify_scripts`/`notify_auth_token`；<br>• **Cfg-4（L2）**：`[store]` 5 项缓存 + `cell_data_cache_size` 全置 `0` 与 `1/2` 驱逐对照；<br>• **Cfg-5（L2）**：定制 dev Spec（`tx_proposal_window=[2,6]`, `proposer_reward_ratio=3/10`, `max_block_bytes`/`cycles`/`proposals`, `create_type_id=false`, `ckb2023=5`, `genesis.timestamp=now` IBD 初始态）+ `ckb` 主网/`ckb_testnet` 测试网（9 项 `hardfork_features`、`buried` vs `rfc0043`、公链 `deployments={}`）+ 非法 Spec CLI 拒启；<br>• **Cfg-6（L2）**：`Pow::Eaglesong` 链仅启 `Miner`（`PowVerifier` `-3`）+ `[notify]` `new_block_notify_script` 全写操作触发矩阵 | • **CBH (8)**: `CBH-ST-09`, `CBH-CFG-01`, `03`, `07`~`11`<br>• **CPD (7)**: `CPD-ST-08`, `CPD-CFG-01`, `02`, `04`, `05`, `07`, `08`<br>• **CES (14)**: `CES-OUT-09`~`11`, `25`, `26`, `CES-ST-06`, `CES-CFG-01`, `02`, `04`~`09`<br>• **CMM (12)**: `CMM-ST-12`, `CMM-CFG-01`~`10`, `12` | `8 / 7 / 14 / 12` | **41** |
| **`FG-CHAIN-06`**<br>破坏性操作、Panic/死锁隔离哨兵与 Freezer 6 合 1 专属单节点组 | **`IsolatedDestructiveSentinelFixture`**<br>**4 个物理隔离轻量单节点**（严禁与其他组共享进程）：<br>(a) `NoVerifyNode` + 1 轻 peer（L1）<br>(b) `DaoPanicNode`（L1）<br>(c) `CrashAndRaceNode`（L1）<br>(d) `FreezerShortEpochNode`（`genesis_epoch_length=1`, 自定义 `ancient`, L2） | **物理隔离全部会引发进程崩溃、线程挂死、链污染或 60s 冻结等待的高危哨兵**：<br>• **Node-A（L1，`process_block_without_verify`）**：`DISABLE_ALL` 跳过矩阵与 `BlockExt.cycles=null`（`CBH-OUT-06`/`CMM-OUT-19`）、保留校验返 `null`（`CMM-OUT-20`）、`broadcast=true` 失败仍广播陷阱（`CMM-OUT-21`）、子线程孤块阻塞 + 补父确定性唤醒（`CMM-ST-09`）；<br>• **Node-B（L1，`calculate_dao_field` Panic）**：独立锁定 `parent_hash` 不存在与非法 `dao` 触发 `.expect()` Panic（`CMM-IN-24`，`FIND-CH-06`），验证故障隔离；<br>• **Node-C（L1，`SIGKILL` & 高并发竞态）**：`SIGKILL` 强杀恢复一致性（`CBH-ST-06`/`CES-ST-04`）+ 多线程高并发读（含直读 `ChainDB` 的 `get_block_filter`）× 持续出块/竞争 `submit_block` 竞态（`CBH-ST-10`/`CPD-ST-09`/`CES-ST-07`/`CMM-ST-10`）；<br>• **Node-D（L2，Freezer 6 合 1）**：仅等 **1 次 60s 物理冻结周期**，按序执行：① `CBH-CFG-04`/`CES-CFG-10` 冻结块正常读；② `CBH-CFG-05` 暖缓存 `v=0` 损坏块 → 冷重启 `null`/`-201`（`FIND-CH-01`）；③ `CBH-CFG-06` 侧链清理 + 自定义 `ancient`；④ `CMM-CFG-11` `truncate` 跨冻结边界；⑤ **最后一步执行 `CPD-CFG-06` `get_block_economic_state(frozen)` 触发并锁定 `FIND-CH-02` Panic**！ | • **CBH (6)**: `CBH-OUT-06`, `CBH-ST-06`, `10`, `CBH-CFG-04`~`06`<br>• **CPD (2)**: `CPD-ST-09`, `CPD-CFG-06`<br>• **CES (3)**: `CES-ST-04`, `07`, `CES-CFG-10`<br>• **CMM (7)**: `CMM-IN-24`, `CMM-OUT-19`~`21`, `CMM-ST-09`, `10`, `CMM-CFG-11` | `6 / 2 / 3 / 7` | **18** |
| **总计** | **6 类隔离夹具 / 6 个黄金场景组** | **28 个单卡场景组横向无损压至 6 组（4×65s Freezer 压为 1×65s）** | **覆盖全部 `CBH`/`CPD`/`CES`/`CMM` 原子点（0 遗漏、0 重复）** | **`72 / 79 / 71 / 78`** | **300** |

### 4.3 硬性数学校验（Python 脚本实证 100% 双射）

- **按夹具组加总**：`101 (FG-CHAIN-01) + 82 (FG-CHAIN-02) + 34 (FG-CHAIN-03) + 24 (FG-CHAIN-04) + 41 (FG-CHAIN-05) + 18 (FG-CHAIN-06) = 300`。
- **按接口卡横向加总**：
  - `CBH`：`26 + 16 + 10 + 6 + 8 + 6 = 72`（100% 匹配 `chain_blocks_and_headers.md`）；
  - `CPD`：`32 + 23 + 9 + 6 + 7 + 2 = 79`（100% 匹配 `chain_proofs_cells_and_dao.md`）；
  - `CES`：`25 + 20 + 5 + 4 + 14 + 3 = 71`（100% 匹配 `chain_epoch_consensus_stats.md`）；
  - `CMM`：`18 + 23 + 10 + 8 + 12 + 7 = 78`（100% 匹配 `chain_miner_and_mutators.md`）；
- **双向集合校验**：`⋃(FG-CHAIN-01..06) == ALL_300_IDS` 且两两交集 `FG-CHAIN-i ∩ FG-CHAIN-j == ∅`。

---

### 4.4 L0 / L1 / L2 三级回归分布与耗时预算

| 回归级别 | 触发时机 | 纳入夹具组与原子点子集 | 增量点数 | 累计覆盖数（占比） | 节点启停次数 | 预估总耗时 | 对照存量热点提速目标 |
| --- | --- | --- | :-: | :---: | :---: | :---: | --- |
| **L0 Smoke**（PR 门禁） | 每次 PR 提交 / 合并前必跑 | `FG-CHAIN-01` 全量（101）+ `FG-CHAIN-02` 纯单节点主状态机快路径（78，仅将需轻量 peer 的 4 点 `CMM-OUT-06/10/11`, `CMM-ST-07` 留至 L1） | **+179** | **179 / 300**（**59.7%**）<br>*(CBH 42 / CPD 55 / CES 45 / CMM 37)* | **1 次**（1 节点，0→40 块渐进推进） | **~20–30s** | 相比原 4 个 1,100 块域 1 存量文件（13 节点 4,400 块 ~375s），**耗时压缩 > 92%，有效原子点覆盖暴增 > 30×** |
| **L1 Core**（发版必跑） | Release / RC / 主干合并回归 | L0 全部（179）+ `FG-CHAIN-02` peer 余项（4）+ `FG-CHAIN-03` 全量（34：分叉/Reorg/DAA/侧链/`truncate`+Indexer/WS）+ `FG-CHAIN-04` 尺度核心（20：`597KB`/`550KB`/千笔深 Merkle/`1500` 提案/2 MiB）+ `FG-CHAIN-05` RPC/模块/WS-TCP/Filter/BlockAssembler（22）+ `FG-CHAIN-06` 非 Freezer 隔离哨兵（12：`process_block_without_verify`/`calculate_dao_field` Panic/`SIGKILL`/并发） | **+92** | **271 / 300**（**90.3%**）<br>*(CBH 66 / CPD 75 / CES 58 / CMM 72)* | **~11 次轻量启停**（均为 0–20 块，零 1,100 块预挖） | **~85–125s** | **不到存量 2 个 `node_fixture.py` 文件耗时（~180s）**，却完整覆盖域 1 超 90% 黑盒契约与全部 P0 非 Freezer 哨兵 |
| **L2 Full**（全量/夜间） | Nightly / 全量配置与冷存储矩阵 | L1 全部（271）+ `FG-CHAIN-04` 重压项（4：`CES-SC-02` 64 减半周期、`CES-SC-03` `MAX_EPOCH_LENGTH=1800`、`CMM-SC-05` `3.5B` 循环合约、`CMM-SC-08` 大跨度 `truncate`）+ `FG-CHAIN-05` 零缓存/三链 Spec/软硬分叉/Eaglesong/Notify 矩阵（19）+ `FG-CHAIN-06` Freezer 6 合 1 隔离节点（6：`CBH-CFG-04..06`, `CPD-CFG-06`, `CES-CFG-10`, `CMM-CFG-11`） | **+29** | **300 / 300**（**100.0%**）<br>*(CBH 72 / CPD 79 / CES 71 / CMM 78)* | **+5 次启停**（共 ~16 次，Freezer 合并仅等 1 次 60s tick） | **~175–235s**（含 1 次 65s Freezer 物理周期） | 相比 4 卡分跑 Freezer（4×65s=260s）+ 存量万块预挖，**总耗时压入 4 分钟内，100% 零漏点** |

---

## 5. `1.B` 实现阶段父子 Issue 拆分蓝图（挂载 `#51` 下）

所有执行叶子 Issue 均挂载于父 Issue **`#51`（`[1.B][Implementation]` 规范链与区块域共享夹具、域级对账器与自动化实现）** 下，严格遵守 [`docs/test-design/leaf-issue-template.md`](../leaf-issue-template.md) 模板 B 与「**并行叶子 100% 零文件冲突**」纪律。

### 5.1 执行依赖 DAG

```mermaid
flowchart LR
    B0["1.B.0 域1底座: chain_asserter + chain_builder + conftest"] --> B1["1.B.1 FG-CHAIN-01: 参数协议与Batch 101点 (L0)"]
    B0 --> B2["1.B.2 FG-CHAIN-02: 单节点规范链主状态机 82点 (L0+L1)"]
    B0 --> B3["1.B.3 FG-CHAIN-03: 双节点分叉Reorg与Truncate 34点 (L1)"]
    B0 --> B4["1.B.4 FG-CHAIN-04: 满块597KB与深Merkle尺度 24点 (L1+L2)"]
    B0 --> B5["1.B.5 FG-CHAIN-05: 模块Store缓存与Spec矩阵 41点 (L1+L2)"]
    B0 --> B6["1.B.6 FG-CHAIN-06: Panic与Freezer隔离哨兵 18点 (L1+L2)"]
    B1 --> B7["1.B.7 域1收口清理: 解绑node_fixture与Codex interrogate验收"]
    B2 --> B7
    B3 --> B7
    B4 --> B7
    B5 --> B7
    B6 --> B7
```

> **并行度优势**：`[1.B.0]` 合入后，**`[1.B.1]` ~ `[1.B.6]` 全部 6 个叶子 Issue 独占独立测试文件，零共享文件写入冲突，可 100% 并行推进**；最后由 `[1.B.7]` 统一解绑域 1 存量重型夹具、修复 `FIND-CH-18`、执行全域真节点回归与跨模型 Codex `interrogate` 终审。

### 5.2 `1.B` 叶子 Issue 精确拆分表

| 叶子编号 | 建议 GitHub Issue 标题 | 前置依赖 (`Blocked by`) | 精确允许修改/新增文件白名单（零冲突隔离） | 覆盖原子点 ID 精确清单与数量 | L0/L1/L2 标记 | 真节点耗时预算 | 同步修复 / 清理的存量资产 |
| :-: | --- | --- | --- | --- | :-: | :-: | --- |
| **`1.B.0`** | `[1.B.0][Impl] 建设域 1 对账器 chain_asserter、纯 Python 区块/DAO/Filter 构造器与黄金共享夹具底座` | `#50`（本文） | • `framework/chain_asserter.py`<br>• `framework/helper/chain_builder.py`<br>• `framework/rpc.py`（仅兼容修复 `FIND-CH-16`）<br>• `test_cases/chain_v2/__init__.py`<br>• `test_cases/chain_v2/conftest.py`<br>• `test_cases/framework/test_chain_foundation.py` | 底座支撑全量 **300** 点与 `INV-CHAIN-01..14`（含纯单测与 1 节点冒烟） | `L0` 底座 | 纯单测 < 2s；夹具冒烟 ≤ 10s | **修复 `FIND-CH-16`**（`get_header_by_number` 吞 `verbosity`、`get_block_template` 吞 3 参、补 `get_header`/`process_block_without_verify`）；复用 `tx_pool_builder.py` 消除 `FIND-CH-17` |
| **`1.B.1`** | `[1.B.1][Impl] 落地 FG-CHAIN-01 规范链域 30 接口纯参数化协议、宏不对称与 Batch 套件（101 点）` | `1.B.0` | • `test_cases/chain_v2/test_chain_params_and_protocol.py` | **101 点**：`CBH-IN-01`~`24`, `CBH-ST-08`, `CBH-CFG-02`；`CPD-IN-01`~`30`, `CPD-ST-07`, `CPD-CFG-03`；`CES-IN-01`~`23`, `CES-ST-05`, `CES-CFG-03`；`CMM-IN-01`~`11`, `CMM-IN-18`~`23`, `CMM-ST-11` | **L0 (101)** | ≤ 10s（复用共享单节点，参数化毫秒级） | 锁定 `FIND-CH-05`、`FIND-CH-11`（`out_point.index` / `-5`）、`FIND-CH-13`（双方向存在性短路）、`FIND-CH-15` |
| **`1.B.2`** | `[1.B.2][Impl] 落地 FG-CHAIN-02 单节点规范链主状态机、出块写入口与 14 不变量对账套件（82 点）` | `1.B.0` | • `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py` | **82 点**：`CBH-OUT-01`~`05`, `07`~`13`, `17`~`19`, `CBH-ST-11`；`CPD-OUT-01`~`06`, `08`~`14`, `16`~`25`；`CES-OUT-01`~`04`, `06`~`08`, `12`~`16`, `18`~`24`, `CES-ST-08`；`CMM-IN-12`~`17`, `CMM-OUT-01`~`07`, `09`~`16`, `CMM-ST-07`, `08` | **L0 (78) + L1 (4)** | L0 ≤ 20s；L1 含轻 peer 广播 ≤ 30s | 锁定 `FIND-CH-08`（`into_view()` 覆写）、`FIND-CH-09`（池内 `with_data=false`）、`FIND-CH-12`（208B/Filter 内层哈希）、`FIND-CH-14`（40/60 逐笔舍入 & 偶数中位时间） |
| **`1.B.3`** | `[1.B.3][Impl] 落地 FG-CHAIN-03 双节点分叉、Reorg、NC-Max DAA、侧链与 truncate 跨域套件（34 点）` | `1.B.0` | • `test_cases/chain_v2/test_chain_reorg_and_truncate.py` | **34 点**：`CBH-OUT-14`~`16`, `20`, `CBH-ST-01`~`05`, `07`；`CPD-OUT-07`, `15`, `26`, `CPD-ST-01`~`06`；`CES-OUT-05`, `17`, `CES-ST-01`~`03`；`CMM-OUT-08`, `17`, `18`, `22`, `CMM-ST-01`~`06` | **L1 (34)** | ≤ 35s（2 轻双节点拓扑，零盲等） | 0.211.0 上跨 Epoch Reorg、侧链写入和跨 epoch `truncate` 不再留下 `COLUMN_EPOCH` 脏索引（`FIND-CH-03`）；truncate 后被截断块的旧证明返回 `-32602` / `Cannot find block ... on the main chain`（`FIND-CH-10`）。truncate 用例仍锁定 `FIND-CH-04`（`truncate` 残块 + Indexer 滞留→`old_tip+1` 自愈）和 `FIND-CH-11`（截断头上的 DAO 计算仍成功） |
| **`1.B.4`** | `[1.B.4][Impl] 落地 FG-CHAIN-04 满块 597KB、550KB 大块、深 Merkle 树与高 Epoch 尺度套件（24 点）` | `1.B.0` | • `test_cases/chain_v2/test_chain_scale_and_limits.py` | **24 点**：`CBH-SC-01`~`06`；`CPD-SC-01`~`06`；`CES-SC-01`~`04`；`CMM-SC-01`~`08` | **L1 (20) + L2 (4)** | L1 ≤ 35s；L2 含 64 减半/1800/3.5B ≤ 65s | 复用 `tx_pool_builder.py` 550KB/597KB/1500 提案/循环合约，覆盖深 CBMT 树与 2 MiB 请求/5 MiB 响应不对称 |
| **`1.B.5`** | `[1.B.5][Impl] 落地 FG-CHAIN-05 RPC 模块、Store 缓存、BlockAssembler、PoW 与三链 Spec 配置矩阵（41 点）` | `1.B.0` | • `test_cases/chain_v2/test_chain_config_and_spec_matrix.py` | **41 点**：`CBH-ST-09`, `CBH-CFG-01`, `03`, `07`~`11`；`CPD-ST-08`, `CPD-CFG-01`, `02`, `04`, `05`, `07`, `08`；`CES-OUT-09`~`11`, `25`, `26`, `CES-ST-06`, `CES-CFG-01`, `02`, `04`~`09`；`CMM-ST-12`, `CMM-CFG-01`~`10`, `12` | **L1 (22) + L2 (19)** | L1 ≤ 25s；L2 含三链 Spec/Store/Eaglesong/Notify ≤ 55s | 6 组正交配置聚类启停，完整覆盖 `ckb`/`ckb_testnet`/定制 dev 三链与 `FIND-CH-14` 公链 `deployments={}` |
| **`1.B.6`** | `[1.B.6][Impl] 落地 FG-CHAIN-06 破坏性操作、Panic/孤块阻塞与 Freezer 6 合 1 隔离哨兵套件（18 点）` | `1.B.0` | • `test_cases/chain_v2/test_chain_destructive_and_sentinels.py` | **18 点**：`CBH-OUT-06`, `CBH-ST-06`, `10`, `CBH-CFG-04`~`06`；`CPD-ST-09`, `CPD-CFG-06`；`CES-ST-04`, `07`, `CES-CFG-10`；`CMM-IN-24`, `CMM-OUT-19`~`21`, `CMM-ST-09`, `10`, `CMM-CFG-11` | **L1 (12) + L2 (6)** | L1 ≤ 25s；L2 Freezer 6 合 1 ≤ 75s | **强制物理隔离 `FIND-CH-01`/`02`/`06`/`07`**：Freezer 仅等 1 次 60s tick 且末步触发 `CPD-CFG-06` Panic；孤块阻塞必须子线程补父确定性唤醒 |
| **`1.B.7`** | `[1.B.7][Impl] 域 1 存量重型夹具解绑清理、Bug 修复与全量 300/300 真节点 + Codex interrogate 验收` | `1.B.1`~`1.B.6` 全部合入 | • `test_cases/rpc/test_get_consensus.py`<br>• `test_cases/rpc/test_get_deployments_info.py`<br>• `test_cases/rpc/test_generate_epochs.py`<br>• `test_cases/rpc/test_transaction_proof_indices.py`<br>• `test_cases/feature/test_get_live_cell.py`<br>• `test_cases/feature/test_generate_epochs.py`<br>• `test_cases/ckb2023/test_02_after_hardfork.py`（修 `FIND-CH-18`）<br>• `docs/test-design/domains/chain.md`（回填实测第 6 节）<br>• `docs/test-design/decisions.tsv` | 全量 **300 / 300（全局 871 / 871）** 原子点闭环校验 + 耗时对比基线 + Codex `interrogate` 对抗终审 | `L0` + `L1` + `L2` | L0 ≤ 30s；L1 ≤ 125s；L2 ≤ 235s | 遵循 `subtract-before-you-add`：将域 1 4 个 1,100 块存量文件解绑迁移至 `light_dev_node`（保留 `node_fixture.py` 供剩余 4 个域 3 文件零破坏使用），修复 `FIND-CH-18` 十六进制解析 Bug |

### 5.3 域 1 实现阶段 DoD 统一门禁

每个 `1.B.*` 小 PR 合并前除满足 [`docs/test-design/leaf-issue-template.md`](../leaf-issue-template.md) 模板 B 的标准 DoD 外，必须通过以下 **5 条域级硬门禁**：
1. **原子点反标 100% 可机检**：所有用例必须通过 `@pytest.mark.atomic_ids("CBH-...", ...)` 显式反标，`1.B.7` 验收时实跑 `python3 scripts/check_test_design_matrix.py --strict` 达到 **全局 `871 / 871 (100.0%)`**（域 1 `300 / 300`）、**`0 errors`、`0 warnings`**（含 0 悬空 `INV-CHAIN-*`）。
2. **代码规范零违规**：所有新增 `framework/` 与 `test_cases/chain_v2/` 文件通过 `.pylintrc`（**`pylint 10.00/10`**，`max-args=5`、`max-line-length=100`），**严禁裸 `time.sleep()` 盲等**（Freezer 60s 归档亦须以条件轮询 `wait_until` 检测 `ancient` 文件/冻结高度推进，而非死等固定秒数）。
3. **已知 CKB 缺陷与崩溃隔离红线**：
   - `FIND-CH-01` ~ `FIND-CH-11` 的现状锁定用例必须显式打 `@pytest.mark.known_ckb_bug("FIND-CH-XX")`，并在 docstring 注明对应 CKB 源码行号与上游修复后的翻转断言；
   - 凡触发 CKB Panic 或线程挂死的哨兵（`CPD-CFG-06`、`CMM-IN-24`、`CMM-ST-09`）必须独占进程级隔离单节点，严禁污染共享夹具。
4. **真节点实跑证据（`prove-it-works`）**：每个 PR 必须贴出本地真节点 `pytest -m "domain_chain and l0_smoke"` / `l1_core` / 全量命令、退出码、通过数、执行耗时（`--durations=15`）与 `ckb --version` 输出（零本机路径泄露）。
5. **跨模型对抗终审（`interrogate`）**：`1.B.7` 合入前必须由独立模型（Codex）执行对抗审查，逐条排查弱断言、假阳性与边界遗漏，并把 `explain-the-number` 实测耗时与瘦身对比回填至本文第 6 节。

---

## 6. Domain 1 实测验收与 `explain-the-number` 耗时基线对比

> **验收归属**：`gpBlockchain/ckb-py-integration-test#70`（`[1.B.7][Impl]`，合入 `rewrite/blackbox-v2`）
> **实测 CKB 节点版本**：`ckb 0.210.0 (2488774-dirty 2026-11-05)`（经 `CKB_BIN_PATH` 环境变量注入，零本机路径硬编码）

### 6.1 `300 / 300 (100.0%)`（全局 `871 / 871`）原子点闭环与夹具双射核验

执行 `python3 scripts/check_test_design_matrix.py --strict`（`exit 0`），结果如下：

- `decisions.tsv` 结构校验通过（6 列 TAB 分隔、23 行数据、无空时间戳）；
- 扫描设计文档 16 份、测试文件 174 份；
- 域 1 原子点定义与覆盖精确闭合：**`300 / 300 (100.0%)`**，全 5 域累计覆盖闭合：**`871 / 871 (100.0%)`**，**`0 errors`**、**`0 warnings`**、**`0` 悬空不变量引用**；
- 6 个可执行文件与第 4.2 节蓝图保持 100% 唯一主归属双射：`test_chain_params_and_protocol.py`（101）+ `test_chain_lifecycle_and_reconcile.py`（82）+ `test_chain_reorg_and_truncate.py`（34）+ `test_chain_scale_and_limits.py`（24）+ `test_chain_config_and_spec_matrix.py`（41）+ `test_chain_destructive_and_sentinels.py`（18）= **300**，且三级分层与第 4.4 节完全一致（L0 179 点、L1 增量 92 点累计 271 点、L2 增量 29 点累计 300 点）；
- **辅助用例反标豁免说明**：`test_chain_lifecycle_and_reconcile.py::test_l0_aux_eaglesong_pow_and_into_view_sentinel` 属于 `CMM-IN-12` / `CMM-IN-17`（`FIND-CH-08`）的 Eaglesong 独立辅助验证（区分有效 nonce vs 无效 nonce 实证 `into_view()` 三根覆写）；主归属已唯一标注于 `test_l0_phase1_into_view_epoch_boundary_and_econ_delay` 与 `test_l0_phase2_submit_block_consensus_rejections`，故该辅助用例不重复加挂 `@pytest.mark.atomic_ids` 以保持 300 点 1:1 双射。

### 6.2 分级真节点实跑与全仓回归验收基线

| 验收套件 / 门禁 | 实跑 pytest 命令（均注入 `CKB_BIN_PATH`） | 用例通过数 | 覆盖原子点（占比） | 实测耗时 | 第 4.4 节初估 | 结论 |
| --- | --- | :---: | :---: | :---: | :---: | :-: |
| **L0 Smoke 门禁** | `pytest -m "domain_chain and l0_smoke" -v --durations=15 test_cases/chain_v2/` | **177 passed**（58 deselected） | **179 / 300**（59.7%） | **34.02s** | 20–30s | 达标（含 2 个独立 L0 辅助节点重启与 Eaglesong 校验） |
| **L0 + L1 Core 门禁** | `pytest -m "domain_chain and (l0_smoke or l1_core)" -v --durations=15 test_cases/chain_v2/` | **216 passed**（19 deselected） | **271 / 300**（90.3%） | **304.36s**（5m04s） | 85–125s | 全绿（实跑含多组双节点同步、1,500 提案/近千笔满块构造与配置切换） |
| **全量 L0 + L1 + L2** | `pytest -v --durations=15 test_cases/chain_v2/` | **235 passed**（0 skipped, 0 xfail） | **300 / 300**（100.0%） | **343.32s**（5m43s） | 175–235s | 全绿（含 62.51s Freezer 物理周期；剔除后为 280.81s） |
| **解绑后 4 个存量 RPC 文件** | `pytest -v --durations=15 test_cases/rpc/test_get_consensus.py test_cases/rpc/test_get_deployments_info.py test_cases/rpc/test_generate_epochs.py test_cases/rpc/test_transaction_proof_indices.py` | **5 passed** | 存量冒烟回归 | **8.88s** | ≤ 20s | 达标（较 1,100 块旧夹具提速 ~42×） |
| **解绑后 2 个存量 Feature 文件** | `pytest -v --durations=15 test_cases/feature/test_get_live_cell.py test_cases/feature/test_generate_epochs.py` | **4 passed** | 存量特性回归 | **37.34s** | — | 全绿（`test_get_live_cell` 1.84s；`test_generate_epochs` 35.27s 含双节点同步 ~2,800 块） |
| **域 1 底座 Foundation 套件** | `pytest -v --durations=15 test_cases/framework/test_chain_foundation.py` | **28 passed** | 底座 & 14 不变量 | **18.60s** | ≤ 30s | 达标 |
| **剩余 4 个域 3 `node_fixture.py` 兼容收集** | `pytest --collect-only -q test_cases/rpc/test_{get_cells,get_cells_capacity,get_transactions,rich_indexer_prefix_boundary}.py` | **4 collected**（0 errors） | 非域 1 零破坏 | **0.16s** | — | 零破坏 |

> **联跑缺陷收口与代码质量门禁**：
> - 全量联跑在 macOS 上捕获了 `test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py` 中 `_graceful_restart_light_node` 的真实环境缺陷：原实现使用 `is_port_in_use()`（无 `SO_REUSEADDR` 的 `socket.bind()` 探测），在 CKB `SIGTERM` 28ms 干净退出后因 HTTP `TIME_WAIT` 误判端口占用而触发 10s 超时；已修复为 TCP `connect_ex` 监听探测 + 进程退出/僵尸态核验（`_is_port_listening` + `_process_is_exited_or_zombie`），该用例随即由超时稳定收口至 **4.95s** 通过。
> - `black --check` 覆盖全部改动文件、`test_cases/chain_v2/`、`framework/chain_asserter.py` 与 `framework/helper/chain_builder.py`（17 文件 100% 通过）；`pylint --rcfile=.pylintrc --disable=bad-plugin-value` 在 `test_cases/chain_v2/`、`framework/chain_asserter.py` 与 `framework/helper/chain_builder.py` 达成 **10.00/10**，7 个改动存量文件 **0 errors**；全量跑完后 `ps aux | grep '[c]kb run'` 为 **0 残留进程**。

### 6.3 `explain-the-number`：全量套件耗时 Top 瓶颈分解（基于全量 `--durations=15`）

全量 235 项用例（覆盖 `300 / 300` 原子点，0 SKIP / 0 XFAIL）实测 **343.32s**（5m43s），零裸 `time.sleep` 盲等，主要耗时构成透明可解释如下：

| 耗时分段 | 代表用例（全量 `--durations=15` 实测） | 实测耗时 | 占全量比重 | 根因说明（`explain-the-number`） |
| --- | --- | :---: | :---: | --- |
| **1. CKB Freezer 6 合 1 后台周期（L2）** | `TestFreezerSixInOneSentinels::test_01_freezer_canonical_read_after_cold_restart` setup | **62.51s** | **18.2%** | CKB 内部 Freezer 后台线程硬编码 **60s** 固定冻结 tick 间隔，属被测系统物理等待下界；6 项 Freezer 原子点复用同 1 次等待（较 4 卡分跑 260s 净省 ~197s），剔除该物理等待后其余 234 项实测仅 **280.81s** |
| **2. 极限尺度构块与深 Merkle（L1/L2）** | `test_multi_output_high_index_and_1500_proposals_uncles`（16.84s）、`test_near_thousand_tx_full_block_merkle_economic_and_ces_alignment`（13.78s）、`test_550kb_gap_txs_reorg_readd_to_pool`（5.56s） | **~58s** | **~16.9%** | 真实组装签名 500+ 输出、1,500 提案满块、近千笔交易深 10 层 CBMT 证明与逐 Shannon 经济状态重算、550 KB 夹缝交易双节点 Reorg、64 次减半周期及 3.5B 循环合约 |
| **3. 6 组正交配置与三链 Spec 矩阵（L1/L2）** | `test_cfg3_block_assembler_witness_and_notify_matrix`（13.84s）、`test_cfg1_cross_transport_parity_all_30_rpcs`（8.97s）、`test_cfg2_eaglesong_integration_test_panic_and_filter_backfill`（8.45s）、`test_cfg5_three_chain_hardforks_softforks_and_rfc0043_baseline`（8.26s）、`test_cfg2_missing_block_assembler_and_ba_advanced`（5.52s） | **~68s** | **~19.8%** | 覆盖 HTTP/WS/TCP 30 接口三传输层对账、5 大 RPC 模块开关轮换、BlockAssembler 通知/脚本矩阵、`ckb`/`ckb_testnet`/定制 dev 三链 Spec、Store 零缓存驱逐与 Eaglesong 校验，含多次隔离节点冷启 |
| **4. 双节点分叉、Reorg、`truncate` 与隔离哨兵（L1）** | `test_write_ops_subscription_events_and_full_domain_reconcile`（9.34s）、`test_graceful_and_sigkill_restart_persistence_and_crash_recovery`（8.02s）、`test_l1_generate_epochs_timestamp_drift_peer_sync`（7.56s）、`test_l1_generate_block_broadcast_and_concurrent_dedup`（7.45s）、`test_dual_node_reorg_canonical_swap_filter_median_and_live_cells`（6.01s）、`test_noverify_orphan_block_hang_and_parent_wakeup`（5.49s） | **~120s** | **~35.0%** | 多次独立双节点 P2P 建链/断连/Reorg、Indexer & RichIndexer 滞留→越过 `old_tip+1` 自愈、WS 订阅事件流、`SIGKILL` 强杀恢复与孤块挂起补父唤醒 |
| **5. L0 协议边界与单节点主状态机（L0）** | `FG-CHAIN-01`（166 项参数化协议/宏/Batch，含 4.02s 夹具冷启）+ `FG-CHAIN-02` L0（11 项单节点生命周期/DAO/经济状态/IBD 重启，34.02s 整组） | **~34.0s** | **~9.9%** | 单节点共享状态机高效复用，覆盖 179/300 原子点（59.7%），PR 门禁仅需 34s |

> **实测 vs 第 4.4 节初估差异说明**：L0 实测 **34.02s** 基本贴合 20–30s 预算（超出 ~4s 源于 2 个独立 L0 辅助节点：`chain_v2_aux_ibd` 重启与 `chain_v2_eaglesong` 隔离验证）；L1 与 Full 实测高于初估（304s / 343s vs 125s / 235s）的主因在于 `FG-CHAIN-03`（9 个独立双节点拓扑/Indexer+RichIndexer 参数化）与 `FG-CHAIN-05`（14 项细粒度隔离配置/三链启停）为保证绝对零状态污染采用了用例级独立启停，单次轻量节点启停含 Indexer 追平约 2–5s，且 L0+L1 单跑期间存在短时宿主机 IO 抖动（`test_l1_generate_epochs_timestamp_drift_peer_sync` 在 L0+L1 为 21.06s、在 Full 复跑回落至 7.56s）。

### 6.4 `subtract-before-you-add`：存量重型夹具瘦身实测对比、`FIND-CH-18` 修复与留存清单

#### （1）4 个域 1 存量 1,100 块 RPC 文件解绑前后对比（同一本机 + 同一 `ckb 0.210.0`）

> 注：迁移前 `get_cluster`（4 节点 / 1,100 块）单文件夹具冷启+清理耗时引用同机同版 `ckb 0.210.0` 在域 2 `2.B.7` 实测基线（[`tx-pool.md` §6.4](./tx-pool.md) 实测 84.61s–87.71s/文件），`test_transaction_proof_indices.py` 单节点 1,100 块基线引用第 4.1 节评估（~75s，且旧版强依赖 `source/ckb-cli` 与 `download/current`）；迁移后数字均为本轮真实 `pytest` 实测值。

| 存量文件 | 迁移前夹具 | 迁移前规模与基线耗时 | 迁移后夹具（`light_dev_node`） | 迁移后实测耗时与状态 | 量化瘦身收益 |
| --- | --- | --- | --- | --- | --- |
| `test_cases/rpc/test_get_consensus.py` | `node_fixture.get_cluster` | 4 节点 / 1,100 块（~85s） | 1 节点 / 15 块 | **1.71s**（setup 1.66s + teardown 0.05s，1 passed） | 节点 `-75%`、块数 `-98.6%`、耗时 **`~50×` 提速** |
| `test_cases/rpc/test_get_deployments_info.py` | `node_fixture.get_cluster` | 4 节点 / 1,100 块（~85s） | 1 节点 / 15 块 | **1.64s**（setup 1.59s + teardown 0.05s，1 passed） | 节点 `-75%`、块数 `-98.6%`、耗时 **`~52×` 提速** |
| `test_cases/rpc/test_generate_epochs.py` | `node_fixture.get_cluster` | 4 节点 / 1,100 块（~85s+） | 1 节点 / 15 块 | **2.69s**（setup 1.57s + call 1.03s + teardown 0.09s，1 passed） | 节点 `-75%`、块数 `-98.6%`、耗时 **`~32×` 提速** |
| `test_cases/rpc/test_transaction_proof_indices.py` | 硬编码端口单节点 + `ckb-cli` | 1 节点 / 1,100 块（~75s；缺 `ckb-cli` 失败） | 1 节点 / 15 块 + 纯 Python `tx_pool_builder` | **2.08s**（setup 1.92s + 2 calls 0.11s + teardown 0.05s，2 passed） | 块数 `-98.6%`、耗时 **`~36×` 提速**，彻底消除 `ckb-cli` 依赖 |
| **4 个 RPC 文件联跑对比** | **13 节点 / 4,400 块** | **~330–375s**（缺 `ckb-cli` / `download/current` 失败） | **4 节点 / 60 块** | **8.88s（5/5 全通过）** | **节点 -69.2% / 块数 -98.6% / 耗时 -97.6%（~37–42× 提速）** |

#### （2）2 个域 1 存量 Feature 文件轻量整理、`FIND-CH-18` 修复与 `node_fixture.py` 留存裁定

- **`test_cases/feature/test_get_live_cell.py`**：由硬编码端口（8120/8225）+ 100 块预挖 + `Ckb_cli` 强依赖迁至 `light_dev_node`（动态端口 + 15 块预挖 + 预拆分 4 独立 UTXO + 纯 Python `tx_pool_builder`），实测 **3 passed in 1.84s**（setup 1.67s + 3 calls 0.12s + teardown 0.05s），完整保留 `TP-RPC-LIVE-CELL-001`~`005` 全部断言。
- **`test_cases/feature/test_generate_epochs.py`**：由硬编码端口（8114/8225）+ 100 块预挖 + `Node.wait_cluster_height` 盲等迁至双 `light_dev_node` + `connect_nodes` + `wait_until` 条件轮询（15 块预挖，零裸 `time.sleep`），实测 **1 passed in 35.27s**（setup 4.40s + `generate_epochs("0x2")` 及 ~2,800 块双节点 P2P 同步 30.70s + teardown 0.17s）。
- **`FIND-CH-18` 存量测试 Bug 修复**：修正 `test_cases/ckb2023/test_02_after_hardfork.py:61-63` 的 `int(current_epoch_result["number"].replace("0x", ""))` 缺失十六进制基数缺陷为 `int(current_epoch_result["number"], 16)`，消除 epoch 达 `0xa` 时的 `ValueError` 崩溃（并通过 `black --check` 与 `pylint -E` 0 errors 校验）。
- **`test_cases/rpc/node_fixture.py` 兼容留存裁定**：经全仓 `grep` 核验，目前仍有 4 个域 3 Indexer 存量文件（`test_get_cells.py`、`test_get_cells_capacity.py`、`test_get_transactions.py`、`test_rich_indexer_prefix_boundary.py`）引用 `get_cluster_indexer`，因此保持 `node_fixture.py` **100% 兼容零改动**；实测 4 文件 `pytest --collect-only` **4 collected in 0.16s（0 errors）**。原 `node_fixture.py` 跨 10 文件 31 节点 / 12,100 块的历史开销中，域 2（10 节点 / 3,300 块）与域 1（12 节点 / 3,300 块）已合计削减 **22 节点 / 6,600 块（-71.0% 节点、-54.5% 块数）**。
