# 域 2：交易池与拒绝域（`POOL`）跨接口联动、状态机检验与黄金共享夹具总图

> **所属 Issue**：`gpBlockchain/ckb-py-integration-test#14`（`[2.A.5][Analysis]`；Parent: `#9` / Domain Epic: `#8`）  
> **文档定位**：域 2（交易池与拒绝域 `POOL`）的**顶层域级总图与 `2.B` 实现阶段唯一架构蓝图**，对标 [`docs/test-design/methodology.md`](../methodology.md) 与 [`docs/test-design/inventory-and-domain-map.md`](../inventory-and-domain-map.md)，无损收口全部 4 份单接口/组合接口分析卡（**297 个原子测试点**）。  
> **冻结基线**：
> - **CKB 源码基线**：`nervosnetwork/ckb@develop`（`81a97850650efb68620ae9796b52d5b3c56fd60a`）与发版对照 `v0.211.0`
> - **测试仓目标分支**：`gpBlockchain/ckb-py-integration-test:rewrite/blackbox-v2`（存量基线 `64c34a248d2e5559f2cd06260df44e1ee9725efb`）
> - **汇总分析卡来源**：
>   1. [`docs/test-design/rpc/get_transaction.md`](../rpc/get_transaction.md)（`#10`，`GT-*` 78 点）
>   2. [`docs/test-design/rpc/send_transaction.md`](../rpc/send_transaction.md)（`#11`，`STX-*` 78 点）
>   3. [`docs/test-design/rpc/tx_pool_queries.md`](../rpc/tx_pool_queries.md)（`#12`，`TPQ-*` 69 点）
>   4. [`docs/test-design/rpc/tx_pool_ops_and_estimation.md`](../rpc/tx_pool_ops_and_estimation.md)（`#13`，`TPO-*` 72 点，另含 6 条映射至 `TPO-*` 的双边界碰撞索引 `TPO-COL-01..06`）
> **更新日期**：2026-12-23

---

## 1. 交易池域全景汇总与源码级高危发现台账

### 1.1 297 原子测试点精确汇总表（脚本实查校验）

依据 [`docs/test-design/inventory-and-domain-map.md`](../inventory-and-domain-map.md) 第 2.2 节，域 2 共归属 **17 个** RPC 注册方法：其中 **13 个核心方法**由以下 4 份分析卡完成六维源码级解剖（共 **297 个原子测试点**）；其余 **4 个辅助/实验方法**（`clear_tx_verify_queue`、`notify_transaction`、`estimate_fee_rate`、`dry_run_transaction`）的边界关联说明见表后附注。

| 序号 | 分析卡文档（Issue） | 覆盖主 RPC 接口（模块） | ID 前缀 | `IN` | `OUT` | `SC` | `ST` | `CFG` | **原子点小计** | 存量已覆盖 | 存量部分覆盖 | 存量未覆盖 |
| :-: | --- | --- | :---: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |
| 1 | [`get_transaction.md`](../rpc/get_transaction.md)（`#10`） | `get_transaction`（`Chain` 跨读 `POOL`） | `GT-*` | 26 | 22 | 5 | 12 | 13 | **78** | 3 | 13 | 62 |
| 2 | [`send_transaction.md`](../rpc/send_transaction.md)（`#11`） | `send_transaction`（`Pool`） | `STX-*` | 30 | 18 | 7 | 13 | 10 | **78** | 3 | 22 | 53 |
| 3 | [`tx_pool_queries.md`](../rpc/tx_pool_queries.md)（`#12`） | `get_raw_tx_pool`、`tx_pool_info`、`get_pool_tx_detail_info`（`Pool`） | `TPQ-*` | 22 | 24 | 5 | 9 | 9 | **69** | 2 | 13 | 54 |
| 4 | [`tx_pool_ops_and_estimation.md`](../rpc/tx_pool_ops_and_estimation.md)（`#13`） | `test_tx_pool_accept`、`remove_transaction`、`clear_tx_pool`、`tx_pool_ready`（`Pool`）；`estimate_cycles`、`get_fee_rate_statics`、`get_fee_rate_statistics`（`Chain`）；`send_test_transaction`（`IntegrationTest`） | `TPO-*` | 22 | 24 | 6 | 10 | 10 | **72** | 1 | 16 | 55 |
| **合计** | **4 份终版分析卡** | **13 个核心注册方法** | **4 类前缀** | **100** | **88** | **23** | **44** | **42** | **297** | **9 (3.0%)** | **64 (21.5%)** | **224 (75.4%)** |

> **算术精确核对（`explain-the-number`）**：
> - 按文档加总：`78 + 78 + 69 + 72 = 297`；
> - 按六维类别加总：`100 (IN) + 88 (OUT) + 23 (SC) + 44 (ST) + 42 (CFG) = 297`；
> - 按存量 Gap 状态加总：`9 (已覆盖) + 64 (部分覆盖) + 224 (未覆盖) = 297`；
> - `tx_pool_ops_and_estimation.md` 第 4.0.2 节的 6 条碰撞索引 `TPO-COL-01..06` 已全部映射到标准原子点（`TPO-IN-13/14/21`、`TPO-OUT-05/12/19/20`、`TPO-SC-02`、`TPO-CFG-01..03/07/10`），不重复计入 297 总数。
> - **其余 4 个域 2 辅助/实验方法衔接口径**：
>   - `clear_tx_verify_queue`（`Pool`）：已在 `TPQ-OUT-15` 与 `TPO-OUT-21` 中联动覆盖队列清空与 `clear_tx_pool` 边界对比；
>   - `notify_transaction`（`IntegrationTest`）：已在 `STX-ST-08`（`test_pool_lifecycle_and_reconcile.py::test_l0_preflight_verify_cache_toctou_and_async_send`）完成 V2 原生异步入池/对账/重复/超限/上下文拒绝行为覆盖，并已将轻量化解绑后的 `test_16_relayer_retry_after_full_verify_queue.py` 与 `test_17_relay_backpressure_fail_fast.py` 纳入 `LEGACY_DECOUPLED_FILES`；
>     - 附：`test_cases/v209/test_5254_5262_vm_scheduler.py` 依赖 `ckb-cli` 与预编译 VM 合约，保留为独立旧套件 legacy-only 回归（未纳入 V2 `LEGACY_DECOUPLED_FILES`）；
>   - `estimate_fee_rate`（`Experiment`）：已在 `test_pool_rpc_and_node_modes.py::test_l0_estimate_fee_rate_high_fee_bounds_stability_and_priorities` 完成 V2 原生高费率/全优先级/稳定性/只读非变更行为验证（配合 `CFG-CFG-09` 算法配置矩阵），并将轻量化解绑后的 `test_15_fee_estimator_user_behavior.py` 纳入 `LEGACY_DECOUPLED_FILES`；
>   - `dry_run_transaction`（`Experiment`, Deprecated since `0.105.1`）：无 `"deprecated."` 前缀（同 `TPO-CFG-04` 机制），在 `FG-POOL-06` 附带 1 条回归冒烟即可。

---

### 1.2 源码级高危发现、文档严重偏差与存量测试缺陷台账

下表集中归档 4 份分析卡在 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 与目标仓库 `64c34a248d2e5559f2cd06260df44e1ee9725efb` 中逐行核实的 **16 项高价值发现**，并裁定每项在 `2.B` 自动化用例中的标准处置策略：

| 台账 ID | 类型 | 严重度 | 源码 / 仓库精确依据 | 问题描述与影响 | 涉及原子点 | `2.B` 自动化处置策略 |
| :-: | --- | :-: | --- | --- | --- | --- |
| **`FIND-01`** | 真实 CKB 疑似 Bug | **P0** | `rpc/src/module/pool.rs:912-919`；`util/gen-types/src/generated/blockchain.rs:2639,2665-2683` | `is_well_known_script` 误用 `packed::Bytes::as_slice()`（含 4 字节小端长度头）做 `starts_with` 而非 `raw_data()`，导致 `args` 前缀匹配彻底失效（仅长度与内容完全相等才匹配）；内置 `anyone_can_pay`/`cheque`/`sUDT` 拒绝一切非空 `args`，且 `extra_well_known_*_scripts` 无法做前缀通配 | `STX-IN-27`, `STX-IN-28`, `STX-CFG-03`, `TPO-IN-10`, `TPO-CFG-05` | **独立标记已知缺陷 + 锁定现状哨兵**：用独立用例/marker（如 `@pytest.mark.known_ckb_bug`）分别验证“精确长度匹配通过”与“前缀匹配当前报 `-1102` 失败”，待上游修复后一键翻转断言 |
| **`FIND-02`** | 真实 CKB 疑似 Bug（脏缓存） | **P0** | `tx-pool/src/process.rs:445-460`；`tx-pool/src/block_assembler/mod.rs:485-488` | `remove_transaction` 删除 `pool_map` 条目后**未向 `block_assembler_sender` 发任何通知**，导致 `get_block_template` 在下次出块或新交易入池前持续返回已移除交易/提案（与 `clear_tx_pool` 发 `Reset` 形成鲜明反差） | `TPO-OUT-19`, `TPO-OUT-20`, `TPO-CFG-10` | **锁定现状哨兵 + 显式标注风险**：断言 `clear_tx_pool` 立即刷新模板，并独立哨兵记录 `remove_transaction` 后模板残留行为（挂钩 `INV-POOL-08`），待上游修复后更新 |
| **`FIND-03`** | 真实 CKB 配置失效 Bug | **P0** | `rpc/src/server.rs:52-154,165`；`util/app-config/src/configs/rpc.rs:41` | 迁移 `axum 0.8.9` 后未将 `rpc.max_request_body_size`（默认 10 MiB）挂载至 `DefaultBodyLimit`，导致 HTTP 实际被 Axum 默认 **2 MiB** 拦截至 `413 Payload Too Large`；TCP 亦在 `server.rs:165` 硬编码 2 MiB `LinesCodec` 上限 | `GT-SC-05`, `STX-SC-04`, `STX-CFG-05`, `TPQ-SC-05`, `TPO-SC-06` | **锁定现状哨兵**：校验 ~1.92 MiB 成功、>2 MiB 返 HTTP `413` / TCP 断连，同时校验调大 `max_request_body_size` 在当前基线不生效 |
| **`FIND-04`** | 真实 CKB 疑似 Bug（池上限绕过） | **P1** | `tx-pool/src/process.rs:885-922`；`tx-pool/src/util.rs:70-76`；`tx-pool/src/service.rs:444-452` | `readd_detached_tx` 跳过 `non_contextual_verify`，导致经 `submit_block` 上链的 `512_000 < tx_size < 597_000` 夹缝交易在 Reorg 后**绕过 `512_000 B` 上限回池**（`get_raw_tx_pool` 出现 `size > tx_size_limit`），直到节点重启才被 `load_persisted_data` 拒收变 `"unknown"` | `GT-SC-03`, `TPQ-SC-03`, `TPO-SC-03` | **锁定现状哨兵**：完整断言 `committed -> Reorg(pending, size>512KB) -> Restart(unknown)` 三态闭环，标注上游语义待确认 |
| **`FIND-05`** | 真实 CKB 疑似 Bug（`EvictKey` 脏权重） | **P1** | `tx-pool/src/component/pool_map.rs:260-273,455-468` | `remove_entry_and_descendants` 先删 `links` 再调 `remove_entry`，导致存活祖先在 `update_ancestors_index_key` 中找不到自身链路、未扣减已删子交易的 `descendants_weight`（`detail.descendants_count` 与 `min_replace_fee` 实时遍历正确，但内部满池驱逐键 `EvictKey` 失真） | `TPQ-OUT-21`, `TPO-OUT-17` | **记录为已知源码瑕疵**：黑盒断言 `descendants_count` 与 `min_replace_fee` 精确回落，在满池驱逐用例中单独观察删子后的驱逐顺序 |
| **`FIND-06`** | 隐蔽契约冲突（RBF × Proposed × Size） | **P1** | `tx-pool/src/pool.rs:98,573-678`；`tx-pool/src/service.rs:927-928` | ① `check_rbf` 允许替换 `Proposed` 交易，但 `get_transaction` 对 `Proposed` 返回 `min_replace_fee: null`；② `get_transaction` 按**旧交易 `size`** 算 `min_replace_fee`，而 `check_rbf` 按**新交易 `size`** 校验——新交易更大时直接照抄 `min_replace_fee` 会报 `-1111` | `GT-OUT-10`, `GT-OUT-12`, `STX-ST-01`, `STX-ST-03` | **固化进 Oracle（`INV-POOL-03`）**：显式覆盖同尺寸/异尺寸替换与 `Proposed` 态替换，绝不假设 `Proposed` 不可替换 |
| **`FIND-07`** | 文档严重偏差（`test_tx_pool_accept` 假阳性） | **P1** | `tx-pool/src/process.rs:297-315,784-805`；`rpc/src/module/pool.rs:114` | 文档声称参数与错误同 `send_transaction`，但 `_test_accept_tx` 跳过 `submit_entry`（不跑 `enable_rbf`/`check_rbf`/`limit_size`/`max_ancestors_count`），在 RBF 关闭/违规、满池、超祖先 4 类场景下返回假阳性 `Ok` | `STX-OUT-17`, `TPO-OUT-05`, `TPO-OUT-06`, `TPO-CFG-07`, `TPO-CFG-08` | **固化进 Oracle（`INV-POOL-04`）**：正向与分歧两套显式断言，同时修复存量 `test_pool_full` 错误预期 |
| **`FIND-08`** | 文档直接错误（`rank_in_pending` 1-based） | **P1** | `tx-pool/src/pool.rs:685-696`；`rpc/README.md:7008` | 文档与字段注释声称 `starting from 0`，实际源码对 `pending`/`gap` 返回 **1-based**（`1..=pending_count`），`0` 专用于 `proposed` 与 `unknown` | `TPQ-OUT-19`, `TPQ-OUT-24` | **以源码定真值（`INV-POOL-06`）**：严格断言 `detail.rank_in_pending == 1 + ids.pending.index(h)`，文档偏差记入上游纠偏 |
| **`FIND-09`** | 跨接口语义差 1（`ancestors_count`） | **P1** | `tx-pool/src/component/entry.rs:73,191`；`tx-pool/src/pool.rs:703-704` | `get_raw_tx_pool(true).ancestors_count` **含自身**（最小为 `1`），`get_pool_tx_detail_info.ancestors_count` **不含自身**（最小为 `0`），而 `detail.score_sortkey.ancestors_*` 又含自身 | `TPQ-OUT-03`, `TPQ-OUT-04`, `TPQ-OUT-21` | **固化进对账器（`INV-POOL-06`）**：强制断言 `raw.ancestors_count == detail.ancestors_count + 1` |
| **`FIND-10`** | 文档严重过期（多处） | **P2** | `rpc/README.md:782,800,885,4446,4706,4791`；`rpc/src/module/chain.rs:2407` | ① `get_transaction` 未知返回对象 `status="unknown"` 非 `null`，且 `verbosity=1` 同时清空 `fee`/`min_replace_fee`/`time_added_to_pool`；② `send_transaction` 实为同步全量校验（真正异步的是 `send_test_transaction`）；③ `get_raw_tx_pool` 返回 JSON 对象非数组；④ `tx_pool_info().last_txs_updated_at` 删最新交易会**倒退**；⑤ `estimate_cycles` 对 dead cell 报 `-301 Unknown` 非当作 live | `GT-OUT-04/14`, `STX-OUT-02`, `TPQ-OUT-01/13`, `TPO-OUT-10/22` | **以源码定真值**：严格按冻结源码真值矩阵断言，所有文档偏差登记供上游文档修缮 |
| **`FIND-11`** | 死配置 / 无效开关 | **P2** | `util/app-config/src/configs/rpc.rs:49-50,55`；`rpc/src/service_builder.rs:25,272-286`；`configs/tx_pool.rs:130-135` | ① `rpc.reject_ill_transactions` 与 `-1103` 为死代码；② `get_fee_rate_statics` 与 `dry_run_transaction` 无 `"deprecated."` 前缀，不受 `enable_deprecated_rpc=false` 禁用；③ `tx_pool.recent_reject = ""` 会被 `adjust` 改写为默认路径，无法禁用 | `GT-CFG-02/10`, `STX-CFG-02/04`, `TPO-CFG-04` | **锁定现状**：显式覆盖配置无效边界，避免测试误假设开关生效 |
| **`FIND-12`** | 隐蔽解析与验证不对称 | **P2** | `util/jsonrpc-types/src/uints.rs:60-78`；`verification/src/transaction_verifier.rs:845-859`；`jsonrpc-utils-macros 0.3.0` | ① `Uint32/64` 放行 `"0x+1"` 正号；② `ScriptHashTypeVerifier` 只验 `output.lock` 不验 `output.type`，且 `"data3..127"` 穿透 serde；③ 含尾部 `Option` 的 RPC 静默忽略多余位置参数，而 0 参/无 `Option` 严格报 `-32602` | `GT-IN-05/20`, `STX-IN-04/07/22`, `TPQ-IN-07/09/13`, `TPO-IN-03/17` | **锁定现状哨兵**：在 `FG-POOL-01` 协议边界组逐项锁定并注释原因 |
| **`FIND-13`** | `clear_tx_pool` 清理盲区 & 错误码细节 | **P2** | `tx-pool/src/process.rs:924-938`；`tx-pool/src/pool.rs:515-521`；`rpc/src/module/pool.rs:689` | `clear_tx_pool` 仅清 `pool_map` 与 `conflicts_cache`，**不清 `orphan`、`verify_queue` 与 `recent_reject`**（清待验队列需另调 `clear_tx_verify_queue`） | `GT-OUT-15`, `TPQ-OUT-16`, `TPO-OUT-20`, `TPO-OUT-21` | **固化进 Oracle（`INV-POOL-05`）**：清池前后双向断言“必清集合”与“必保留集合” |
| **`FIND-14`** | `max_tx_verify_cycles` 与 `max_ancestors_count` 隐蔽规则 | **P2** | `tx-pool/src/process.rs:725`；`util/app-config/src/legacy/tx_pool.rs:16,129` | ① 本地 `send_transaction`/`send_test_transaction` 不受 `max_tx_verify_cycles (70M)` 拦截（直用 `3.5B`），该项仅约束 `readd_detached_tx`/`VerifyQueue` 分桶/`orphan`；② `max_ancestors_count` 强制下限钳制 `max(1_000, cfg)`（默认模板写 `25` 实际无效） | `GT-CFG-11`, `STX-SC-05`, `STX-CFG-09`, `STX-CFG-10`, `TPO-SC-05`, `TPO-CFG-09` | **固化进 Oracle**：在 `FG-POOL-04`/`FG-POOL-05` 显式验证 70M vs 3.5B 分层与 1000 下限钳制 |
| **`FIND-15`** | **存量测试 Bug #1** | **P1** | `test_cases/rpc/test_get_transaction.py:59-63,87-92` | `committed` 阶段本意对照 `only_committed=True` vs `False`，实际 L62 与 L90 **重复传入 `True`**，导致 `committed + only_committed=False` 漏测 | `GT-OUT-21`, `GT-ST-12` | **在 `2.B.2` 直接修复**：修正传参并替换重型 4 节点 1100 块夹具 |
| **`FIND-16`** | **存量测试 Bug #2** | **P1** | `test_cases/feature/test_test_tx_pool_accept.py:236-286,325-343` | ① L337-342 断言被错误缩进进 `with pytest.raises(...)` 块内紧跟异常行，**全部断言 100% 不可达**；② L236 `test_pool_full` 被 `@pytest.mark.skip` 且原预期 `test_tx_pool_accept` 报 `PoolIsFull` 与源码相反 | `TPO-OUT-04`, `TPO-OUT-06` | **在 `2.B.2` / `2.B.5` 直接修复**：修正缩进、解除无效 skip 并按源码真实分歧重写断言 |

---

## 2. 域级跨接口不变量清单（`INV-POOL-01` ~ `INV-POOL-09`）与同点多视图对账器设计

### 2.1 域 2 跨接口不变量唯一权威定义表

本表整合 4 份单接口分析卡中分散引用的全部 `INV-POOL-*`（`01..07`），并补齐块模板脏缓存不变量（`INV-POOL-08`）与链上费率/活 Cell 跨视图不变量（`INV-POOL-09`），形成域 2 **唯一权威定义源**（无悬空引用）：

| 不变量 ID | 名称 | 参与对账的 RPC 接口集合 | 必须成立的精确数学与状态不变量（基于冻结源码真值） | 跨域挂钩 |
| --- | --- | --- | --- | --- |
| **`INV-POOL-01`** | **池全局计数、容量与时间戳守恒** | `tx_pool_info()`、`get_raw_tx_pool(false)`、`get_raw_tx_pool(true)`、`get_tip_header()` | 1. `set(ids.pending) == set(verbose.pending.keys())` 且 `len == info.pending`；<br>2. `set(ids.proposed) == set(verbose.proposed.keys())` 且 `len == info.proposed`；<br>3. `set(ids.pending) ∩ set(ids.proposed) == ∅`；<br>4. 令 `ALL = verbose.pending.values() ∪ verbose.proposed.values()`：<br>• `info.total_tx_size == Σ(e.size for e in ALL)`（实际 `serialized_size_in_block`，非 `weight`）；<br>• `info.total_tx_cycles == Σ(e.cycles for e in ALL)`；<br>• `info.last_txs_updated_at == (max(e.timestamp for e in ALL) if ALL else 0)`（删除最新交易须精确回退至次新时间戳）；<br>5. `info.tx_size_limit == 512_000` (`"0x7d000"`)；同步稳定后 `info.tip_hash == tip.hash` 且 `info.tip_number == tip.number`；<br>6. `orphan` 与 `verify_queue` 中交易不计入 `pending`/`proposed`/`total_tx_size`/`total_tx_cycles` | `INV-CHAIN-01` |
| **`INV-POOL-02`** | **单交易跨视图状态映射与字段对齐** | `get_transaction(h, v, oc)`、`get_raw_tx_pool(true)`、`get_pool_tx_detail_info(h)`、`estimate_cycles(tx)` | 1. **状态折叠精确映射**：<br>• `h ∈ verbose.pending` ⇔ `detail(h).entry_status ∈ {"pending", "gap"}` ⇔ `get_tx(h).tx_status.status == "pending"`；<br>• `h ∈ verbose.proposed` ⇔ `detail(h).entry_status == "proposed"` ⇔ `get_tx(h).tx_status.status == "proposed"`；<br>• `h` 处 `orphan` / `verify_queue` / `unknown` / 侧链 ⇒ `detail(h).entry_status == "unknown"`（全数值字段 `"0x0"`）且 `get_tx(h).tx_status.status == "unknown"`；<br>2. **字段逐单位相等**（池内 `h`，`verbosity ∈ {0, 2}`）：<br>• `verbose[h].timestamp == detail(h).timestamp == get_tx(h).time_added_to_pool`；<br>• `verbose[h].fee == get_tx(h).fee == Σ(inputs) - Σ(outputs)`；<br>• `verbose[h].cycles == get_tx(h).cycles`（链上活输入时亦 `== estimate_cycles(tx).cycles`）；<br>• `verbose[h].size == len(raw_tx_molecule_bytes) + 4`；<br>3. **`verbosity=1` 与 `only_committed=true` 遮蔽律**：`verbosity=1` 时 `transaction/fee/min_replace_fee/time_added_to_pool` 恒 `null`；`only_committed=true` 对一切非 `committed` 态（含 `rejected`）均返回 `status="unknown"` 且 `reason=null` | `INV-CHAIN-02`<br>`INV-CHAIN-03` |
| **`INV-POOL-03`** | **RBF 最小替换费独立公式与动态闭环** | `tx_pool_info()`、`get_raw_tx_pool(true)`、`get_transaction(h)`、`send_transaction(new_tx)` | 1. 设 `rbf_on = (info.min_rbf_rate > info.min_fee_rate)`；<br>2. 查询视图：仅当 `rbf_on && h ∈ verbose.pending`（含 `Gap`）`&& verbosity ∈ {0, 2}` 时，`get_tx(h).min_replace_fee == verbose[h].fee + Σ(desc.fee) + floor(info.min_rbf_rate * verbose[h].size / 1000)`（除非 `u64` 溢出降级为 `null`）；当 `!rbf_on` 或 `h ∈ verbose.proposed` 时必为 `null`；<br>3. 替换校验（`check_rbf`）：替换集合 `R = conflicts ∪ descendants(conflicts)`（允许含 `Proposed`）要求 `new_tx.fee >= Σ(r.fee for r in R) + floor(info.min_rbf_rate * new_tx.size / 1000)`（注意使用 **`new_tx.size`**）；`-1` 必报 `-1111`，精确相等必替换成功；<br>4. 删子联动：`remove_transaction(child)` 后存活父交易的 `min_replace_fee` 立即减少精确的 `child.fee`（及其后代之和） | `INV-SUB-01` |
| **`INV-POOL-04`** | **预检 / 估算与实操一致性及显式分歧边界** | `test_tx_pool_accept`、`estimate_cycles`、`send_transaction`、`send_test_transaction` | 1. **一致区**：同 tip、无池冲突、未满池且未超祖先上限时，`test_tx_pool_accept(tx)` 与 `send_transaction(tx)` 通过/拒绝错误码一致，且 `cycles`/`fee` 与入池后 `get_raw_tx_pool(true)` 逐单位相等；`test_tx_pool_accept` 严格零副作用（不改池、不写 `recent_reject`、不广播 peer）；<br>2. **显式分歧区**：在 RBF 关闭双花、RBF 违规、满池低费率、超 `max_ancestors_count` 4 类跳过 `submit_entry` 场景下，锁定 `test_tx_pool_accept` 返回 `Ok` 而 `send_transaction` 返回 `-301`/`-1111`/`-1106`/`-1105`；<br>3. `estimate_cycles` 仅读规范链 `Snapshot`，对池内未确认父输出与 dead cell 均报 `-301 Unknown`，但跳过 `512KB`/费率/容量/`since`/well-known 校验 | — |
| **`INV-POOL-05`** | **拒绝落库、冲突缓存与破坏操作隔离边界** | `send_transaction`、`send_test_transaction`、`remove_transaction`、`clear_tx_pool`、`clear_tx_verify_queue`、`get_transaction`、`get_raw_tx_pool(true)` | 1. **写 `recent_reject` 集合**（`get_tx == "rejected"` 且 `reason` 为合法 `PoolTransactionReject` JSON）：经 `after_process` 且 `should_recorded() == true` 的拒绝（`LowFeeRate`/`ExceededMaximumAncestorsCount`/`Full`/`Resolve`/`Verification`/`RBFRejected`/`Malformed(outputs>inputs)`/`Invalidated`/`Expiry`）；<br>2. **绝不写 `recent_reject` 集合**（保持原态或 `"unknown"`）：阶段 0/1 提前拒绝（`-1102`/`-1110` `512_001B`/cellbase-like `-1108`/非上下文 `-302`）、`Duplicated (-1107)`、`test_tx_pool_accept`、`remove_transaction`、`clear_tx_pool`、Reorg 冲突静默丢弃、`v0.211.0` `ExcessiveVerifyTime`；<br>3. **`clear_tx_pool` 边界**：必清空 `pool_map` 与 `verbose.conflicted`，**必保留 `recent_reject`、`orphan` 与 `verify_queue_size`**；<br>4. **`conflicted` 缓存边界**：仅 `verbose=true` 暴露；RBF 替换旧包与冲突拒收写入；仅同 tx 重入池/`clear_tx_pool`/LRU 驱逐/重启移除（`remove_transaction` 与打包上链不清除） | `INV-SUB-01` |
| **`INV-POOL-06`** | **祖先语义差 1、1-based 排名与降序恒等式** | `get_raw_tx_pool(false)`、`get_raw_tx_pool(true)`、`get_pool_tx_detail_info`、`tx_pool_info()` | 1. **差 1 恒等式**：对任意池内交易 `h`，`verbose[bucket][h].ancestors_count == detail(h).ancestors_count + 1`（独立交易 `1 vs 0`）；<br>2. **1-based 排名恒等式**：对任意 `h ∈ ids.pending`（含 `pending` 与 `gap`），`detail(h).rank_in_pending == 1 + ids.pending.index(h)`；对任意 `h ∈ ids.proposed`，`detail(h).rank_in_pending == 0`；<br>3. **降序排序恒等式**：`ids.pending` 与 `ids.proposed` 对任意 `i < j` 均满足 `AncestorsScoreSortKey(i) >= AncestorsScoreSortKey(j)`；<br>4. **全局计数镜像 vs 池外归零**：池内 `h` 满足 `detail(h).pending_count == info.pending` 且 `detail(h).proposed_count == info.proposed`；任意池外 `h`（含 `committed`/`rejected`/`orphan`）恒返全 `"0x0"` | — |
| **`INV-POOL-07`** | **`score_sortkey` 与 `ancestors_*` 独立数学公式** | `get_raw_tx_pool(true)`、`get_pool_tx_detail_info` | 设 `CYCLES_PER_BYTE = 0.000_170_571_4`（`597_000 / 3_500_000_000`），`AncSet(h)` 为含自身的池内祖先集：<br>1. `detail.score_sortkey.fee == verbose[h].fee`；<br>2. `detail.score_sortkey.weight == max(verbose[h].size, floor(verbose[h].cycles * 0.000_170_571_4))`；<br>3. `detail.score_sortkey.ancestors_fee == Σ(verbose[a].fee for a in AncSet(h))`；<br>4. `verbose[h].ancestors_size == Σ(verbose[a].size for a in AncSet(h))`；<br>5. `verbose[h].ancestors_cycles == Σ(verbose[a].cycles for a in AncSet(h))`；<br>6. `detail.score_sortkey.ancestors_weight == max(verbose[h].ancestors_size, floor(verbose[h].ancestors_cycles * 0.000_170_571_4))`（注意：组合 `ancestors_weight` 具非可加性，不等于 `Σ weight`！） | — |
| **`INV-POOL-08`** | **块模板（`BlockAssembler`）与池管理联动不变量** | `get_block_template`、`clear_tx_pool`、`remove_transaction`、`tx_pool_info` | 1. 启用 `[block_assembler]` 时，`clear_tx_pool()` 触发 `BlockAssemblerMessage::Reset`，紧接调用 `get_block_template()` 的 `transactions` 与 `proposals` 必立即清空为空；<br>2. **已知缺陷哨兵（`FIND-02`）**：当前源码下 `remove_transaction(h)` 未通知 `block_assembler`，在无后续入池/出块事件前 `get_block_template()` 仍可能残留已移除的 `h`（待上游修复后升级为“必须立即清除”） | 域 1 `Miner` |
| **`INV-POOL-09`** | **链上费率统计与 UTXO / 区块周期跨视图守恒** | `get_fee_rate_statistics`、`get_fee_rate_statics`、`get_block(with_cycles=true)`、`get_transaction`、`get_live_cell` | 1. 双别名 `get_fee_rate_statics(t)` 与 `get_fee_rate_statistics(t)` 在成功与错误分支 100% 逐字节等价；<br>2. 对规范链有效窗口 `[max(1, tip - clamp_odd(t) + 1) ..= tip]` 内所有非 cellbase 交易，以 `get_block(with_cycles=true)` 的真实 `cycles` 与 `tx_size` 独立算 `rate = floor(fee * 1000 / weight)`，其 `mean` 与 `median`（偶数取 `(r[m-1]+r[m])//2`）与 RPC 返回逐 Shannon/KW 相等；<br>3. 池内交易输出在 `get_live_cell(op, true, include_tx_pool=false)` 报 `"unknown"`，而在 `include_tx_pool=true` 报 `"live"`，其消耗的链上父输入在 `include_tx_pool=true` 下不可重复花用（与池视图一致） | `INV-CHAIN-01`<br>`INV-CHAIN-02` |

> **跨域挂钩不变量参考（定义归属对应域）**：
> - `INV-CHAIN-01`（块头与 `get_block_hash` 规范链一致）、`INV-CHAIN-02`（`get_block(with_cycles=true).cycles[tx_index-1] == get_transaction.cycles`，cellbase 与 genesis 恒 `null`）、`INV-CHAIN-03`（`get_fork_block` 侧链交易在 `get_transaction` 严格隔离为 `"unknown"`）；
> - `INV-SUB-01`（WS/TCP `new_transaction` / `proposed_transaction` / `rejected_transaction` 实时事件与 RPC 状态严格一致）。

---

### 2.2 复用对账器 `framework/tx_pool_asserter.py` 架构设计

严格遵循 `pstack` `architect`（单一职责、独立数学公式、零循环自证）与仓库 `.pylintrc`（**`max-args=5`**、`max-line-length=100`；注意 pylint 将 `self` 计入参数数，故类方法除 `self` 外最多 **4** 个参数，统一以 `@dataclass` 聚合复杂参数）。

```python
"""Domain 2 (POOL) multi-view reconciler & independent math oracles.

Adheres strictly to .pylintrc (max-args=5, max-line-length=100).
"""
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

TX_SIZE_LIMIT = 512_000
MAX_BLOCK_BYTES = 597_000
MAX_BLOCK_CYCLES = 3_500_000_000


@dataclass(frozen=True)
class PoolSnapshot:
    """Point-in-time multi-RPC snapshot captured at a quiescent state."""

    tip_header: Dict[str, Any]
    pool_info: Dict[str, Any]
    raw_ids: Dict[str, Any]
    raw_verbose: Dict[str, Any]
    details: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    tx_views: Dict[str, Dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class TxOracleSpec:
    """Expected independent ground truth for a single transaction."""

    tx_hash: str
    size_in_block: int
    fee: int
    expected_cycles: Optional[int] = None
    expected_bucket: Optional[str] = None  # "pending" | "gap" | "proposed" | "unknown"
    descendant_hashes: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ReconcileOptions:
    """Controls optional cross-RPC checks without exceeding max-args=5."""

    check_tip_sync: bool = True
    check_sort_order: bool = True
    check_rbf_formulas: bool = True
    allow_reorg_oversize: bool = False  # True only for FIND-04 550KB reorg sentinel


# ---------- 1. Independent Math Oracles (Pure Functions, <= 4 args) ----------

def calc_tx_weight(tx_size: int, cycles: int) -> int:
    """Independent CKB weight formula matching get_transaction_weight."""
    # Exact Rust integer equivalent: max(size, cycles * 597_000 // 3_500_000_000)
    cycles_weight = (cycles * MAX_BLOCK_BYTES) // MAX_BLOCK_CYCLES
    return max(tx_size, cycles_weight)


def calc_min_fee(tx_size: int, fee_rate: int) -> int:
    """Independent floor(fee_rate * size / 1000) matching FeeRate::fee."""
    return (fee_rate * tx_size) // 1000


def calc_min_replace_fee(
    self_fee: int,
    descendants_fee: int,
    tx_size: int,
    min_rbf_rate: int,
) -> int:
    """Independent INV-POOL-03 min_replace_fee formula (per-Shannon exact)."""
    return self_fee + descendants_fee + calc_min_fee(tx_size, min_rbf_rate)


def calc_fee_rate_stats(samples: Sequence[Tuple[int, int, int]]) -> Optional[Dict[str, int]]:
    """Compute exact (mean, median) from (fee, size, cycles) tuples (INV-POOL-09)."""
    if not samples:
        return None
    rates = sorted((fee * 1000) // calc_tx_weight(sz, cyc) for fee, sz, cyc in samples)
    mid = len(rates) // 2
    median = rates[mid] if len(rates) % 2 == 1 else (rates[mid - 1] + rates[mid]) // 2
    return {"mean": sum(rates) // len(rates), "median": median}


def assert_wire_hex_uint(value: Any, field_name: str) -> int:
    """Validate strict CKB Uint32/64 wire encoding (0x, lowercase, no leading zeros)."""
    assert isinstance(value, str) and value.startswith("0x"), f"{field_name}: {value!r}"
    body = value[2:]
    assert body and body == body.lower(), f"{field_name} not lowercase hex: {value!r}"
    assert body == "0" or not body.startswith("0"), f"{field_name} leading zero: {value!r}"
    return int(value, 16)


# ---------- 2. Multi-View Domain Reconciler (All methods <= 5 args incl. self) ----------

class TxPoolAsserter:
    """Domain 2 multi-view reconciler verifying INV-POOL-01..09 & INV-CHAIN-01..02."""

    def __init__(self, rpc_client: Any) -> None:
        self.rpc = rpc_client

    def capture(self, watch_hashes: Sequence[str] = ()) -> PoolSnapshot:
        """Capture consistent multi-RPC snapshot via call_full/RPCClient."""
        tip_header = self.rpc.get_tip_header()
        pool_info = self.rpc.tx_pool_info()
        raw_ids = self.rpc.get_raw_tx_pool(False)
        raw_verbose = self.rpc.get_raw_tx_pool(True)
        targets = set(watch_hashes) | set(raw_ids["pending"]) | set(raw_ids["proposed"])
        details = {h: self.rpc.get_pool_tx_detail_info(h) for h in targets}
        tx_views = {h: self.rpc.get_transaction(h, "0x2", False) for h in targets}
        return PoolSnapshot(
            tip_header=tip_header,
            pool_info=pool_info,
            raw_ids=raw_ids,
            raw_verbose=raw_verbose,
            details=details,
            tx_views=tx_views,
        )

    def assert_all(
        self,
        snap: PoolSnapshot,
        specs: Sequence[TxOracleSpec] = (),
        options: Optional[ReconcileOptions] = None,
    ) -> None:
        """Run INV-POOL-01, 02, 03, 06, 07 across the full captured snapshot."""
        opts = options or ReconcileOptions()
        self.assert_inv_pool_01_counts(snap, opts)
        self.assert_inv_pool_02_views(snap, specs)
        self.assert_inv_pool_06_07_ancestors_and_rank(snap, opts)
        if opts.check_rbf_formulas:
            self.assert_inv_pool_03_rbf(snap, specs)

    def assert_inv_pool_01_counts(self, snap: PoolSnapshot, opts: ReconcileOptions) -> None:
        """Verify INV-POOL-01: tx_pool_info <-> get_raw_tx_pool(false/true) identities."""
        ...

    def assert_inv_pool_02_views(
        self, snap: PoolSnapshot, specs: Sequence[TxOracleSpec]
    ) -> None:
        """Verify INV-POOL-02: get_transaction <-> raw_tx_pool <-> detail_info mapping."""
        ...

    def assert_inv_pool_03_rbf(
        self, snap: PoolSnapshot, specs: Sequence[TxOracleSpec]
    ) -> None:
        """Verify INV-POOL-03: exact min_replace_fee formula & Proposed/RBF-off null rules."""
        ...

    def assert_inv_pool_05_reject_boundary(
        self, tx_hash: str, expect_recorded: bool, expect_type: Optional[str] = None
    ) -> None:
        """Verify INV-POOL-05: recent_reject recorded vs non-recorded unknown boundary."""
        ...

    def assert_inv_pool_06_07_ancestors_and_rank(
        self, snap: PoolSnapshot, opts: ReconcileOptions
    ) -> None:
        """Verify INV-POOL-06 (off-by-1, 1-based rank, descending sort) & INV-POOL-07."""
        ...

    def assert_inv_chain_02_block_cycles(self, block_hash: str) -> None:
        """Verify INV-CHAIN-02: get_block(with_cycles=true) <-> get_transaction.cycles."""
        ...
```

> **工程收益**：每个 `FG-POOL-*` 测试只需在关键状态跃迁后调用 `asserter.assert_all(asserter.capture(watch), specs)`，即可在 1 行代码内自动完成 **5 个 RPC 视图 × 7 条核心不变量**的逐 Shannon / 逐 Cycle / 逐字节全量对账，消除人工漏断言与弱断言。

---

## 3. 核心状态机形式化建模与违例路径筛查

### 3.1 `TxPool + RecentReject + BlockAssembler + Reorg + Restart` 联合状态迁移图

以下 Mermaid `stateDiagram-v2` 完整刻画单笔交易在 CKB 节点中的外部可观测与内部状态耦合迁移（含 `Orphan`、`VerifyQueue`、`Pending`、`Gap`、`Proposed`、`Committed`、`Rejected`、`Unknown` 以及 `Reorg` / `Restart` / `RBF` / `clear_tx_pool` / `remove_transaction` 全部边）：

```mermaid
stateDiagram-v2
    [*] --> Unknown : 未见过交易

    Unknown --> Unknown : non_contextual_verify失败(含512001B/-1102/cellbase-like)不写recent_reject
    Unknown --> Rejected : send_transaction阶段3上下文失败(写recent_reject)
    Unknown --> VerifyQueue : send_test_transaction/notify_transaction入异步队列
    Unknown --> Orphan : 中继收到缺失父交易的子交易
    Unknown --> Pending : send_transaction成功入pool_map(更新template_proposals)
    Unknown --> Gap : 预提案交易刚进区块proposals直接入pool_map
    Unknown --> Proposed : 预提案交易已处提案窗口直接入pool_map
    Unknown --> Committed : submit_block绕过交易池直接随块确认(含550KB夹缝tx)

    VerifyQueue --> Pending : VerifyMgr异步验证通过入池
    VerifyQueue --> Rejected : VerifyMgr异步上下文失败(写recent_reject)
    VerifyQueue --> Unknown : remove_transaction或clear_tx_verify_queue

    Orphan --> Pending : 父交易入池唤醒process_orphan_tx
    Orphan --> Unknown : remove_transaction或优雅重启清空内存

    Pending --> Gap : 含其ProposalShortId的新块确认(仅mine_mode=true)
    Pending --> Proposed : 新块推进越过proposal_window.closest(仅mine_mode=true)
    Pending --> Committed : 被区块直接打包确认(或非mine_mode直接确认)
    Pending --> Rejected : RBF被替换/链上双花/header_dep块Reorg/满池驱逐/expiry过期
    Pending --> Unknown : remove_transaction(模板残留脏缓存)或clear_tx_pool(模板重置)

    Gap --> Proposed : 出块推进越过proposal_window.closest
    Gap --> Pending : 提案块被Reorg回滚退出提案窗口
    Gap --> Rejected : RBF被替换(含子孙)/链上双花/满池驱逐/expiry过期
    Gap --> Unknown : remove_transaction或clear_tx_pool

    Proposed --> Committed : 被新块打包确认(写入COLUMN_TRANSACTION_INFO)
    Proposed --> Pending : 超过proposal_window.farthest过期回退
    Proposed --> Rejected : RBF替换Proposed成功(check_rbf允许)/链上双花/满池驱逐
    Proposed --> Unknown : remove_transaction或clear_tx_pool

    Committed --> Pending : Reorg回滚且新链未提案(readd_detached_tx跳过512KB检查)
    Committed --> Proposed : Reorg回滚且位于新链提案窗口内
    Committed --> Committed : Reorg后在新主链不同高度或tx_index重新确认
    Committed --> Unknown : Reorg冲突静默丢弃(不写recent_reject)或被回滚块cellbase

    Rejected --> Pending : 条件解除后合法重提同hash(pool_map遮蔽recent_reject)
    Rejected --> Unknown : 5-shard随机shrink驱逐或recent_reject降级失效

    Pending --> Pending : 优雅重启save_pool+load_persisted_data(tx<=512KB)
    Pending --> Unknown : 优雅重启load_persisted_data拒收550KB超限回池tx
```

### 3.2 形式化模型检验与 10 条高危交错违例路径筛查

借鉴 `pstack` `statechart` / 形式化状态机检验方法，本阶段使用轻量 Python 状态机模型（精确编码 `PoolMap`、`Links`、`Orphan`、`ConflictsCache`、`RecentReject`、`BlockAssembler` 模板缓存、`Reorg` 与 `Restart` 语义）对 **10 条高危交错路径** 进行了可执行断言验证（10/10 全部复现并确认预期反例与不变量边界）：

| 路径 ID | 高危交错序列 | 违背的直觉不变量 / 隐藏陷阱 | 源码根因定位 | Python 模型检验结论 | 承接黄金夹具与原子点 |
| :-: | --- | --- | --- | --- | --- |
| **`PATH-01`** | `submit_block(550KB)` → `Reorg`（`readd_detached_tx`）→ `Restart`（`load_persisted_data`） | **违例**：`∀tx ∈ pool_map: tx.size <= tx_size_limit (512KB)` 被 Reorg 打破，随后 Restart 又将其静默变为 `unknown` | `process.rs:885-922` 跳过 `non_contextual_verify`；`service.rs:444-452` 重启走 `submit_local_tx` 补做 512KB 检查 | **已验证**（`FIND-04` 真实反例） | `FG-POOL-04`：`GT-SC-03`, `TPQ-SC-03` |
| **`PATH-02`** | `Pending` → `Proposed`（`min_replace_fee=null`）→ 更大尺寸新 tx `RBF` 替换 `Proposed` → `Committed` | **违例**：客户端直觉以为 `min_replace_fee=null` 意味着不可 RBF，或照抄旧 `min_replace_fee` 可替换更大新 tx | `service.rs:927-928` 对 `Proposed` 隐藏 `min_replace_fee`；`pool.rs:573-678` 允许替换 `Proposed` 且按 `new_tx.size` 算费 | **已验证**（`FIND-06` 真实反例） | `FG-POOL-02`：`GT-OUT-12`, `STX-ST-01`, `STX-ST-03` |
| **`PATH-03`** | `Pending`（入块模板）→ `remove_transaction(tx)` → `get_block_template()` | **违例**：`∀tx ∈ template: tx ∈ pool_map` 被打破，模板残留已删除的脏交易/提案 | `process.rs:445-460` 删除条目后未向 `block_assembler_sender` 发通知 | **已验证**（`FIND-02` 脏缓存缺陷） | `FG-POOL-02`：`TPO-OUT-19` |
| **`PATH-04`** | `Pending + Orphan + VerifyQueue + RecentReject` → `clear_tx_pool()` | **违例**：文档声称“清空全部交易池”，实际 `orphan`、`verify_queue_size` 与 `recent_reject` 全部存活，仅 `pool_map`/`conflicted`/块模板清空 | `process.rs:924-938` 仅清 `TxPool` 内核结构，未触碰 `TxPoolService.orphan` / `verify_queue` 与持久化 `recent_reject` | **已验证**（`FIND-13` 精确边界） | `FG-POOL-03`：`TPO-OUT-21`；`FG-POOL-02`：`TPO-OUT-20`, `GT-OUT-15` |
| **`PATH-05`** | `Pending(header_dep = hash_A)` → 含 `hash_A` 的分支被 `Reorg` 替换 | **状态跳变**：池内原本合法的 `Pending` 交易及其子孙级联直转 `Rejected(Resolve)` 并落库 `recent_reject`，不同于已确认冲突交易的静默丢弃 | `pool.rs:240-248`、`pool_map.rs:290-315` `resolve_conflict_header_dep` 显式走 `call_reject(Resolve)` | **已验证** | `FG-POOL-03`：`GT-ST-08`, `TPQ-ST-03`, `TPO-ST-05` |
| **`PATH-06`** | `test_tx_pool_accept(tx)` 返回 `Ok` → 紧接 `send_transaction(tx)` 失败（RBF 关闭 / RBF 费率不足 / 满池 / 超祖先） | **违例**：预检与实操一致性被打破，产生 4 类确定性假阳性 | `process.rs:784-805` `_test_accept_tx` 跳过 `submit_entry`（不执行 `enable_rbf`/`check_rbf`/`limit_size`/`check_ancestors`） | **已验证**（`FIND-07` 假阳性） | `FG-POOL-02`：`TPO-OUT-05`；`FG-POOL-05`：`TPO-OUT-06` |
| **`PATH-07`** | `Pending(A <- B)` → `remove_transaction(B)` → 查 `A` 的 `min_replace_fee`、`descendants_count` 与满池 `EvictKey` | **内部状态撕裂**：`A.min_replace_fee` 与 `detail(A).descendants_count` 准确下降，但 `pool_map` 内部 `EvictKey` 仍残留 `B` 的权重 | `pool_map.rs:260-273` 先删 `links` 再调 `remove_entry` 导致 `update_ancestors_index_key` 寻祖失败 | **已验证**（`FIND-05` 内部瑕疵） | `FG-POOL-02`：`GT-OUT-11`, `TPO-OUT-17`；`FG-POOL-05`：`STX-SC-06` |
| **`PATH-08`** | `Rejected(recent_reject)` → 条件解除重提同 hash → `Pending` → `Committed`（再查 `only_committed=true`） | **多级存储遮蔽优先级**：底层 `recent_reject` 记录并未物理删除，但读取优先级严格满足 `CanonicalStore > PoolMap > RecentReject > Unknown` | `chain.rs:2193-2258` 按固定顺序查 Store → TxPool → RecentReject | **已验证** | `FG-POOL-02`：`GT-ST-02`, `STX-ST-07` |
| **`PATH-09`** | `send_transaction(512_001B)` 或 `Reorg` 回滚与新主链冲突交易 → `get_transaction` | **双静默不落库路径**：两类失败均绕过 `after_process`，对外统一呈现 `"unknown"` 而非 `"rejected"`（同错码 `-302`/`-1108` 亦按阶段分叉落库） | `process.rs:412`（阶段 1 提前返回）与 `process.rs:896-920`（`readd_detached_tx` 吞错不写 `recent_reject`） | **已验证** | `FG-POOL-03`：`GT-ST-05`；`FG-POOL-04`：`GT-SC-02`, `STX-OUT-10` |
| **`PATH-10`** | `Pending(tx)` → 重复 `send_transaction(tx)`（`-1107 Duplicated`）→ `remove_transaction(tx)` → `get_transaction(tx)` | **防错误污染**：`-1107` 虽然报错但 `Reject::Duplicated::should_recorded() == false`，移除后必须返 `"unknown"` 绝非 `"rejected"`；且 `send_test_transaction` 对池内重复竟同步返 `Ok` | `core/tx_pool.rs:100-102`、`service.rs:827-838` | **已验证** | `FG-POOL-02`：`GT-OUT-20`, `STX-OUT-08`, `TPO-OUT-23` |

---

## 4. 297 原子点无损合并：Domain 2 黄金共享夹具架构（`FG-POOL-01` ~ `FG-POOL-06`）

### 4.1 压缩原理与存量耗时对比基线

- **存量性能痛点（引自 [`inventory-and-domain-map.md`](../inventory-and-domain-map.md) 第 5 节）**：
  1. `test_cases/rpc/node_fixture.py` 以 `scope="module"` 供 10 个文件重复启动 **31 个节点 + 逐块预挖 12,100 块（~72,600 次串行 HTTP RPC）**；其中仅 `test_tx_pool_info.py` 与 `test_get_pool_tx_detail_info.py` 两行断言就消耗 6 节点 + 2,200 块（~180s）；
  2. `test_cases/contracts/test_exceeded_maximum_cycles.py` 仅跑 1 条 `send_test_transaction` 超周期用例却预挖 **2,000 块**；
  3. `test_cases/tx_pool_refactor/` 22 个文件各自冷启节点预挖 30–300 块，叠加硬编码 `time.sleep(150)`（`test_06_orphan_tx.py:315`）与 1,500 次串行循环（`test_02`）。
- **无损合并策略**：打破单接口各自起节点的孤岛模式，将 4 份文档原本分散的 **30 个单卡场景组**（8 + 8 + 6 + 8）按「相同 `ckb.toml` 配置 + 共享状态机 + 共享多视图对账器」横向融合成 **6 个域级黄金共享夹具组（`FG-POOL-01` ~ `FG-POOL-06`）**，单节点常规预挖统一压缩至 **15 块**（`~5–8s`），全量 L0 Smoke **仅需 1 次单节点启停**！

### 4.2 6 大黄金共享夹具组总表（297 / 297 唯一主归属精确映射）

> **映射规则**：每个原子点有且仅有 **1 个唯一主归属组**（确保加总严格等于 **297**，零遗漏、零重复计数）；跨组顺带复验由对账器自动覆盖，不重复计分。

| 夹具组 ID | 黄金夹具名称与节点拓扑 | 核心执行编排与一鱼多吃策略 | 主归属原子点精确集合（按 4 前缀列示） | 数量分布 (`GT/STX/TPQ/TPO`) | 合计 |
| --- | --- | --- | --- | :---: | :-: |
| **`FG-POOL-01`**<br>纯参数化协议、反序列化与 Batch 快跑组 | **`GoldenPoolSingleNodeFixture`**<br>1 节点，默认配置，预挖 15 块（**与 `FG-POOL-02` 共享同一实例，零额外启停**） | 全量 `@pytest.mark.parametrize` 毫秒级批跑：4 组 13 个 RPC 的畸形 JSON/非 UTF-8/HTTP `GET` 405、`Params::Map`、宏层三路径多余参不对称、`H256`/`Uint32`/`Uint64`/`JsonBytes`/`Enum`/`Transaction`(`deny_unknown_fields`) 7 类边界、`outputs_validator` 合法与拒绝全集、`target` 偶转奇与 `101` 钳制、正号 `"0x+1"`、跨层校验优先级 `P` 哨兵、混合 Batch、`enable_deprecated_rpc=false` 核验、`-1102` 不落库与无 stack trace | • **GT (28)**: `GT-IN-01`~`26`, `GT-ST-10`, `GT-CFG-02`<br>• **STX (24)**: `STX-IN-01`~`09`, `12`, `14`, `15`, `19`, `20`, `22`, `23`, `26`~`30`, `STX-OUT-04`, `15`, `STX-CFG-02`<br>• **TPQ (24)**: `TPQ-IN-01`~`22`, `TPQ-ST-05`, `TPQ-CFG-02`<br>• **TPO (24)**: `TPO-IN-01`~`22`, `TPO-ST-09`, `TPO-CFG-04` | `28 / 24 / 24 / 24` | **100** |
| **`FG-POOL-02`**<br>单节点默认配置全生命周期主状态机 + 同点多视图对账组 | **`GoldenPoolSingleNodeFixture`**<br>1 节点，默认 RBF `1000/1500`，带 `[block_assembler]` + `IntegrationTest`，从 `tip=0` 观测后预挖 15 块（L1 末尾追加 1 次优雅重启 + 并发压测） | **一条线性状态机 + `TxPoolAsserter` 在 8+ 状态点自动验 `INV-POOL-01..09` & `INV-CHAIN-01..02`**：<br>① 冷启动 `tip=0`/`tip=1` 空块 & Genesis 交易（`cycles=null`、`fee_rate_stat=null`）+ 池外 9 态对照；<br>② 常规/依赖链 `A->B->C`, `A->D`（含 `cell_dep`/高 cycle 脚本）：同步入池、`ancestors_count` 差 1、1-based `rank_in_pending`、`score_sortkey` 双主导、上下文单错隔离（`since`/容量/DAO/成熟度/`-301`/`-302`/`-1104`/`-1107`/`-1108` 阶段落库分叉）；<br>③ 推进 `Gap` → `Proposed` → 窗口过期退回 `Pending` → 多笔同块 `Committed`（含 `verbosity 0/1/2 × only_committed` 全 6 组合、molecule 解码、块 `cycles` 对账、费率统计滑窗与双别名等价）；<br>④ RBF 完整闭环（6 条 `-1111`、同/异尺寸、含后代、多冲突、**替换 `Proposed`**、`conflicts_cache` 恢复与生命周期）；<br>⑤ 预检/估算一致性与分歧（`test_tx_pool_accept` 跳过 RBF/TOCTOU、`estimate_cycles` 跳过非脚本与 `-301/-302`、`send_test_transaction` 异步 vs 同步分歧、`VerifyCacheKey` 抗污染）；<br>⑥ 破坏操作与脏缓存（`remove_transaction` 级联+`min_replace_fee` 回落+`last_txs_updated_at` 倒退+`get_block_template` 脏缓存+释放输入锁；`clear_tx_pool` 全清与不误清 `recent_reject`；`tx_pool_ready`）；<br>⑦ `rejected -> pending -> committed` 复活覆盖；L1 末尾执行多线程并发竞态 + Batch 顺序链 + 优雅重启持久性（`persisted_data`/`recent_reject` vs 内存 `conflicted` 归空） | • **GT (24)**: `GT-OUT-01`~`15`, `17`~`21`, `GT-ST-01`, `02`, `09`, `12`<br>• **STX (32)**: `STX-IN-10`, `11`, `13`, `16`~`18`, `21`, `24`, `25`, `STX-OUT-01`~`03`, `05`, `08`, `09`, `11`, `13`, `14`, `16`~`18`, `STX-ST-01`~`05`, `07`~`12`<br>• **TPQ (25)**: `TPQ-OUT-01`~`07`, `09`~`13`, `16`~`24`, `TPQ-ST-01`, `04`, `07`, `09`<br>• **TPO (27)**: `TPO-OUT-01`~`05`, `07`~`17`, `19`, `20`, `22`~`24`, `TPO-ST-01`~`03`, `06`~`08` | `24 / 32 / 25 / 27` | **108** |
| **`FG-POOL-03`**<br>双节点 Reorg、侧链隔离与 Orphan 孤儿池综合组 | **`GoldenReorgPairFixture`**<br>2 节点同步至 15 块后受控断连分叉与重组（挂钩 `E2E-03`） | **一次双节点分叉 + 一次受控重组打包覆盖 4 卡全部 Reorg/Orphan/侧链点**：<br>① 断连前造 `orphan` 池滞留：验 `tx_pool_info().orphan` 计数与隔离、`get_transaction`/`raw`/`detail` 隐藏、`clear_tx_pool` 不清孤儿、`remove_transaction` 单删孤儿、本地 `send_transaction` 补父唤醒孤儿；<br>② 断连后节点 A 确认 5 类目标交易（回 `pending`、回 `proposed`、被 B 双花、被 B 新高度新 `tx_index` 重确认、A 块 cellbase）并留 1 笔 `header_dep=hash_A` 池交易；节点 B 先挖同高度侧链验侧链隔离（`INV-CHAIN-03`），再挖更长链；<br>③ 重连触发重组，一次性断言 Reorg 6 态 + `tx_pool_info` 切 tip + `get_fee_rate_statistics` 动态重算 + `estimate_cycles`/`test_tx_pool_accept` 快照联动 | • **GT (8)**: `GT-OUT-16`, `22`, `GT-ST-03`~`08`<br>• **STX (1)**: `STX-ST-06`<br>• **TPQ (4)**: `TPQ-OUT-08`, `14`, `TPQ-ST-02`, `03`<br>• **TPO (4)**: `TPO-OUT-18`, `21`, `TPO-ST-04`, `05` | `8 / 1 / 4 / 4` | **17** |
| **`FG-POOL-04`**<br>Tx/Block 极限尺度、高 Cycles、1000+ 祖先链与 2 MiB 传输上限组 | **`GoldenScaleFixture`**<br>1–2 节点启用 WS/TCP + 循环测试合约，预挖 15 块（含 `max_ancestors_count=25` vs `1005` 轻量切换；挂钩 `E2E-04`） | **一次尺度构造器打包全部极限容量与资源上限**：<br>① `512_000 B` 临界（5 种撑大来源含 `2048`/`2049` dep 展开）vs `512_001 B`（`-1110` 不落库、`estimate_cycles` 放行）vs `597_001 B`（`-302` 不落库）；<br>② `~550 KB` 夹缝交易经 `submit_block` 上链 → 双节点 Reorg 回池（`size > tx_size_limit`）→ 重启拒收归 `unknown` + 费率统计精度；<br>③ 空块 / 单大 tx 满块 / 千笔小 tx 贴近 `597_000 B` 满块（高 `tx_index` + `get_block(with_cycles=true)` + 聚合统计）+ `1_500`/`1_501` 提案满块；<br>④ 高 Cycles 分层（`70M < cycles <= 3.5B` vs `> 3.5B`）与 2 MiB HTTP `413` / TCP 行长上限；<br>⑤ L2 追加：1000/1001 祖先钳制（`-1105`）、`cell_ref_parents` 驱逐 `Invalidated` 与 `v0.211.0` CPU 预算哨兵 | • **GT (5)**: `GT-SC-01`~`05`<br>• **STX (10)**: `STX-OUT-06`, `10`, `12`, `STX-SC-01`~`05`, `07`, `STX-CFG-09`<br>• **TPQ (5)**: `TPQ-SC-01`~`05`<br>• **TPO (6)**: `TPO-SC-01`~`06` | `5 / 10 / 5 / 6` | **26** |
| **`FG-POOL-05`**<br>交易池费率、RBF、满池、过期、`recent_reject` 与 VerifyQueue 配置矩阵组 | **`IsolatedPoolConfigFixture`**<br>1 节点预挖 15 块，按配置兼容度聚合成 **3 组轻量切换**（杜绝 1 配置 1 启停） | **3 组配置切换打包全部 `[tx_pool]` 动态行为**：<br>• **Config-A**：`min_fee_rate=0, min_rbf_rate=0`（零费率 + `==` 关闭 RBF）+ 低 `max_tx_verify_cycles` + `max_tx_verify_workers=1` → 验零费率、RBF 关闭双花 `-301 Dead`（`test_tx_pool_accept` 假阳性）、`min_rbf_rate` 原样回显、`verify_queue_size` 非零观测与 `clear_tx_verify_queue` 归零、本地提交不截断 70M；<br>• **Config-B**：高 `min_fee_rate=5_000, min_rbf_rate=8_000` + 小 `max_tx_pool_size` + `expiry_hours=0` + `keep_rejected_tx_hashes_count=5` + 自定义 `recent_reject` 路径 → 验高费率/高 RBF 边界、满池驱逐（`Full` + 预检假阳性 + `tx_size_limit` 恒 `0x7d000`）、10ms+1 块秒级 `Expiry`、5-shard 随机 `shrink` 与自定义路径重启；<br>• **Config-C**：`recent_reject` 指向已有普通文件 → 验打开失败降级 `None` 不崩溃 | • **GT (8)**: `GT-CFG-04`~`11`<br>• **STX (6)**: `STX-OUT-07`, `STX-SC-06`, `STX-CFG-06`~`08`, `10`<br>• **TPQ (7)**: `TPQ-OUT-15`, `TPQ-ST-08`, `TPQ-CFG-04`~`07`, `09`<br>• **TPO (4)**: `TPO-OUT-06`, `TPO-CFG-07`~`09` | `8 / 6 / 7 / 4` | **25** |
| **`FG-POOL-06`**<br>RPC 模块开关、WS/TCP 多传输、`extra_well_known_*`、非挖矿模式与 Freezer 配置组 | **`IsolatedRpcAndNodeModeFixture`**<br>1 节点 0–10 块极速启停（3 组轻量配置）+ L2 挂钩 Freezer 夜间夹具 | **4 组正交系统配置隔离验证**：<br>• **Config-R1**：启用 `ws_listen_address` + `tcp_listen_address` + `rpc_batch_limit=5` + `extra_well_known_lock/type_scripts` + `reject_ill_transactions` + 修改 `max_request_body_size` → 验 13 接口 HTTP/WS/TCP 逐字段一致与订阅事件联动、Batch 限流、知名脚本白名单与 `FIND-01` 前缀失效锁定、死配置锁定；<br>• **Config-R2**：分别移除 `rpc.modules` 中 `"Chain"` / `"Pool"` / `"IntegrationTest"`（+ 非 `Pow::Dummy` 启动 panic 校验）→ 验全部禁用优先返 `-4`；<br>• **Config-R3（L2）**：无 `[block_assembler]` 节点（`mine_mode=false`）→ 验不自动推进 `Gap`/`Proposed` 且 `clear_tx_pool` 仍正常返 `null`；<br>• **Config-R4（L2）**：启用 `store.freezer_enable=true` → 验冻结块交易 `verbosity=0/1/2` 一致性 | • **GT (5)**: `GT-ST-11`, `GT-CFG-01`, `03`, `12`, `13`<br>• **STX (5)**: `STX-ST-13`, `STX-CFG-01`, `03`~`05`<br>• **TPQ (4)**: `TPQ-ST-06`, `TPQ-CFG-01`, `03`, `08`<br>• **TPO (7)**: `TPO-ST-10`, `TPO-CFG-01`~`03`, `05`, `06`, `10` | `5 / 5 / 4 / 7` | **21** |
| **总计** | **4 类共享夹具 / 6 个场景组** | **30 个单卡场景组横向无损压至 6 组** | **覆盖全部 `GT`/`STX`/`TPQ`/`TPO` 原子点（0 遗漏、0 重复）** | **`78 / 78 / 69 / 72`** | **297** |

### 4.3 硬性数学校验（脚本实证 100% 双射）

- **按夹具组加总**：`100 (FG-POOL-01) + 108 (FG-POOL-02) + 17 (FG-POOL-03) + 26 (FG-POOL-04) + 25 (FG-POOL-05) + 21 (FG-POOL-06) = 297`。
- **按接口卡横向加总**：
  - `GT`：`28 + 24 + 8 + 5 + 8 + 5 = 78`（100% 匹配 `get_transaction.md`）；
  - `STX`：`24 + 32 + 1 + 10 + 6 + 5 = 78`（100% 匹配 `send_transaction.md`）；
  - `TPQ`：`24 + 25 + 4 + 5 + 7 + 4 = 69`（100% 匹配 `tx_pool_queries.md`）；
  - `TPO`：`24 + 27 + 4 + 6 + 4 + 7 = 72`（100% 匹配 `tx_pool_ops_and_estimation.md`）；
- **双向集合校验**：`⋃(FG-POOL-01..06) == ALL_297_IDS` 且两两交集 `FG-POOL-i ∩ FG-POOL-j == ∅`。

---

### 4.4 L0 / L1 / L2 三级回归分布与量化提速目标

| 回归级别 | 触发时机 | 纳入夹具组与原子点子集 | 增量点数 | 累计覆盖数（占比） | 节点启停次数 | 预估总耗时 | 对照存量热点提速目标 |
| --- | --- | --- | :-: | :---: | :---: | :---: | --- |
| **L0 Smoke**（PR 门禁） | 每次 PR 提交 / 合并前必跑 | `FG-POOL-01` 全量（100）+ `FG-POOL-02` 核心单节点快路径（93，仅将 `GT-OUT-20`/`GT-ST-09`、`STX-ST-09..12`、`TPQ-ST-04/07`、`TPO-OUT-12..15`/`TPO-ST-02/03/08` 15 点留至 L1） | **+193** | **193 / 297**（**65.0%**）<br>*(GT 50 / STX 52 / TPQ 47 / TPO 44)* | **1 次**（1 节点，预挖 15 块） | **~20–30s** | 相比原 `node_fixture.py` 仅 `test_get_transaction` + `test_tx_pool_info` + `test_get_pool_tx_detail_info` 3 文件（10 节点 3,300 块 ~270s），**耗时压缩 > 88%，有效原子点覆盖暴增 > 20×** |
| **L1 Core**（发版必跑） | Release / RC / 主干合并回归 | L0 全部（193）+ `FG-POOL-02` 余项（15：重启/并发/Batch链/费率统计冷启动与滑窗）+ `FG-POOL-03` 全量（17：双节点 Reorg/侧链/Orphan）+ `FG-POOL-04` 尺度核心（21：`512KB`/`550KB`/`597KB`/`1_500`/高 Cycles/2 MiB）+ `FG-POOL-05` 核心 RBF/费率配置（4：`GT-CFG-04..06,11`）+ `FG-POOL-06` 模块/WS-TCP/`extra_well_known`（17） | **+74** | **267 / 297**（**89.9%**）<br>*(GT 72 / STX 67 / TPQ 61 / TPO 67)* | **~9 次轻量启停**（均为 0–15 块，远轻于 1100 块集群） | **~75–115s** | **不到存量单个 1100 块 `get_cluster` 夹具耗时（90–150s）**，却覆盖域 2 近 90% 全部黑盒与跨接口契约！ |
| **L2 Full**（全量/夜间） | Nightly / 全量配置矩阵 | L1 全部（267）+ `FG-POOL-04` 重压项（5：`STX-OUT-06/12`, `STX-SC-05/07`, `STX-CFG-09` 1000+ 祖先链与 `v0.211.0` CPU 哨兵）+ `FG-POOL-05` 完整隔离矩阵（21：满池驱逐/`expiry_hours=0`/5-shard `shrink`/`recent_reject` 降级/`VerifyQueue`）+ `FG-POOL-06` 非挖矿模式与 Freezer（4：`GT-CFG-12/13`, `TPQ-CFG-08`, `TPO-CFG-10`） | **+30** | **297 / 297**（**100.0%**）<br>*(GT 78 / STX 78 / TPQ 69 / TPO 72)* | **+6 次启停**（共 ~15 次；Freezer 挂钩存量夜间夹具） | **~145–210s** | 相比原 `rpc/` + `tx_pool_refactor/` + `test_exceeded_maximum_cycles.py` 全量存量套件（> 15–20 分钟含 210s+ 盲等与万块预挖），**全量压缩 > 80%** |

---

## 5. `2.B` 实现阶段父子 Issue 拆分蓝图（1 夹具组 = 1 叶子 Issue = 1 小 PR）

所有执行叶子 Issue 均挂载于父 Issue **`#15`（`[2.B][Implementation]` 交易池域黄金共享夹具与自动化测试落地）** 下，严格遵守 [`docs/test-design/leaf-issue-template.md`](../leaf-issue-template.md) 模板 B 与「**并行叶子零文件冲突**」纪律。

### 5.1 执行依赖 DAG

```mermaid
flowchart LR
    I7["#7 Foundation: RPCClient.call_raw / call_full"] --> B0["2.B.0 域2底座: tx_pool_asserter + builder + conftest"]
    B0 --> B1["2.B.1 FG-POOL-01: 参数与协议边界 100点 (L0)"]
    B0 --> B2["2.B.2 FG-POOL-02: 单节点主状态机与对账 108点 (L0+L1)"]
    B0 --> B3["2.B.3 FG-POOL-03: 双节点Reorg与Orphan 17点 (L1)"]
    B0 --> B4["2.B.4 FG-POOL-04: 尺度与资源极值 26点 (L1+L2)"]
    B0 --> B5["2.B.5 FG-POOL-05: TxPool配置矩阵 25点 (L1+L2)"]
    B0 --> B6["2.B.6 FG-POOL-06: RPC与节点模式配置 21点 (L1+L2)"]
    B1 --> B7["2.B.7 域2收口清理: 拆解重型旧夹具与L0/L1/L2验收"]
    B2 --> B7
    B3 --> B7
    B4 --> B7
    B5 --> B7
    B6 --> B7
```

> **并行度优势**：`[2.B.0]` 合入后，**`[2.B.1]` ~ `[2.B.6]` 全部 6 个叶子 Issue 可 100% 无冲突并行推进**（各独占独立测试文件，零共享文件写入冲突），最后由 `[2.B.7]` 统一清理 `node_fixture.py` 与 `tx_pool_refactor/` 冗余重型文件并出具全量耗时对比验收证据。

### 5.2 `2.B` 叶子 Issue 精确拆分表

| 叶子编号 | 建议 GitHub Issue 标题 | 前置依赖 (`Blocked by`) | 精确允许修改/新增文件白名单（零冲突隔离） | 覆盖原子点 ID 与数量 | L0/L1/L2 标记 | 真节点耗时预算 | 同步修复 / 清理的存量资产 |
| :-: | --- | --- | --- | --- | :-: | :-: | --- |
| **`2.B.0`** | `[2.B.0][Impl] 建设域 2 对账器 tx_pool_asserter、纯 Python 交易构造器与黄金共享夹具底座` | `#7`（`call_raw`/`call_full`）、`#14`（本文） | • `framework/tx_pool_asserter.py`<br>• `framework/helper/tx_pool_builder.py`<br>• `test_cases/tx_pool_v2/__init__.py`<br>• `test_cases/tx_pool_v2/conftest.py` | 底座支撑全量 **297** 点与 `INV-POOL-01..09` | `L0` 底座 | 单元测试 < 2s；夹具冒烟 ≤ 10s | 新增纯 Python 精确字节填充与 `calc_tx_hash` 工具，消除对 `ckb-cli` 子进程的重度依赖 |
| **`2.B.1`** | `[2.B.1][Impl] 落地 FG-POOL-01 交易池域全量参数化协议与类型边界套件（100 点）` | `2.B.0` | • `test_cases/tx_pool_v2/test_pool_params_and_protocol.py` | **100 点**：`GT-IN-01..26`, `GT-ST-10`, `GT-CFG-02`；`STX-IN-01..09,12,14,15,19,20,22,23,26..30`, `STX-OUT-04,15`, `STX-CFG-02`；`TPQ-IN-01..22`, `TPQ-ST-05`, `TPQ-CFG-02`；`TPO-IN-01..22`, `TPO-ST-09`, `TPO-CFG-04` | **L0 (100)** | ≤ 10s（复用单节点，参数化毫秒级） | 锁定 `FIND-01`/`FIND-11`/`FIND-12` 协议与校验器边界 |
| **`2.B.2`** | `[2.B.2][Impl] 落地 FG-POOL-02 单节点默认配置全生命周期主状态机与多视图对账套件（108 点）` | `2.B.0` | • `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py`<br>• `test_cases/rpc/test_get_transaction.py`（修 Bug）<br>• `test_cases/feature/test_test_tx_pool_accept.py`（修缩进 Bug） | **108 点**：`GT-OUT-01..15,17..21`, `GT-ST-01,02,09,12`；`STX-IN-10,11,13,16..18,21,24,25`, `STX-OUT-01..03,05,08,09,11,13,14,16..18`, `STX-ST-01..05,07..12`；`TPQ-OUT-01..07,09..13,16..24`, `TPQ-ST-01,04,07,09`；`TPO-OUT-01..05,07..17,19,20,22..24`, `TPO-ST-01..03,06..08` | **L0 (93) + L1 (15)** | L0 ≤ 20s；L1 含重启/并发 ≤ 40s | **修复 `FIND-15`**（`test_get_transaction.py` L62/L90 重复传 `True`）与 **`FIND-16`**（`test_test_tx_pool_accept.py` L337-342 缩进不可达 Bug） |
| **`2.B.3`** | `[2.B.3][Impl] 落地 FG-POOL-03 双节点 Reorg、侧链隔离与 Orphan 孤儿池综合套件（17 点）` | `2.B.0` | • `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py` | **17 点**：`GT-OUT-16,22`, `GT-ST-03..08`；`STX-ST-06`；`TPQ-OUT-08,14`, `TPQ-ST-02,03`；`TPO-OUT-18,21`, `TPO-ST-04,05` | **L1 (17)** | ≤ 25s（1 对 15 块轻双节点，零硬编码 `sleep`） | 替代 `test_06_orphan_tx.py`（消除 L315 `time.sleep(150)` 与 300 块预挖，旧文件在 `2.B.7` 清理） |
| **`2.B.4`** | `[2.B.4][Impl] 落地 FG-POOL-04 Tx/Block 极限尺度、高 Cycles、1000+ 祖先链与 2 MiB 上限套件（26 点）` | `2.B.0` | • `test_cases/tx_pool_v2/test_pool_scale_and_limits.py` | **26 点**：`GT-SC-01..05`；`STX-OUT-06,10,12`, `STX-SC-01..05,07`, `STX-CFG-09`；`TPQ-SC-01..05`；`TPO-SC-01..06` | **L1 (21) + L2 (5)** | L1 ≤ 35s；L2 含 1000+ 祖先链 ≤ 60s | 覆盖 `FIND-03`（2 MiB）与 `FIND-04`（550KB Reorg→Restart）；取代 `test_exceeded_maximum_cycles.py` 2,000 块重夹具（在 `2.B.7` 瘦身） |
| **`2.B.5`** | `[2.B.5][Impl] 落地 FG-POOL-05 交易池费率、RBF、满池驱逐、过期与 recent_reject 配置矩阵（25 点）` | `2.B.0` | • `test_cases/tx_pool_v2/test_pool_config_matrix.py` | **25 点**：`GT-CFG-04..11`；`STX-OUT-07`, `STX-SC-06`, `STX-CFG-06..08,10`；`TPQ-OUT-15`, `TPQ-ST-08`, `TPQ-CFG-04..07,09`；`TPO-OUT-06`, `TPO-CFG-07..09` | **L1 (4) + L2 (21)** | L1 ≤ 15s；L2 含 3 组配置切换 ≤ 45s | 吸收 `test_test_tx_pool_accept.py:236` 原被 skip 的 `test_pool_full` 并锁定真实分歧 |
| **`2.B.6`** | `[2.B.6][Impl] 落地 FG-POOL-06 RPC 模块开关、WS/TCP 多传输、extra_well_known、非挖矿模式与 Freezer 套件（21 点）` | `2.B.0` | • `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py` | **21 点**：`GT-ST-11`, `GT-CFG-01,03,12,13`；`STX-ST-13`, `STX-CFG-01,03..05`；`TPQ-ST-06`, `TPQ-CFG-01,03,08`；`TPO-ST-10`, `TPO-CFG-01..03,05,06,10` | **L1 (17) + L2 (4)** | L1 ≤ 25s；L2 非挖矿 ≤ 15s（Freezer 挂钩夜间夹具） | 锁定 `FIND-01` `extra_well_known_*` 前缀 Bug 与 `FIND-11` 死配置，顺带补 `dry_run_transaction` 1 条冒烟 |
| **`2.B.7`** | `[2.B.7][Impl] 域 2 存量重型夹具清理（node_fixture / tx_pool_refactor）与全量 L0/L1/L2 验收` | `2.B.1`~`2.B.6` 全部合入 | • `test_cases/rpc/node_fixture.py`（解绑域 2 调用）<br>• `test_cases/rpc/test_tx_pool_info.py`<br>• `test_cases/rpc/test_get_pool_tx_detail_info.py`<br>• `test_cases/contracts/test_exceeded_maximum_cycles.py`<br>• `test_cases/tx_pool_refactor/` 已被完全替代的冗余用例 | 全量 **297 / 297** 原子点反标校验脚本 + 耗时对比报告 | `L0` + `L1` + `L2` | L0 ≤ 30s；L1 ≤ 115s；L2 ≤ 210s | 遵循 `subtract-before-you-add`：移除域 2 对 1,100 块 `node_fixture.py` 与 2,000 块预挖的依赖，保留 `test_15`/`test_16`/`test_17`/`test_18`/`test_20` 等专项回归并打标 |

### 5.3 域 2 实现阶段 DoD 统一门禁

每个 `2.B.*` 小 PR 合并前除满足 [`leaf-issue-template.md`](../leaf-issue-template.md) 模板 B 的 DoD 外，必须通过以下 4 条域级硬门禁：
1. **原子点反标 100% 可机检**：每条 pytest 用例须在 docstring 或自定义 marker（如 `@pytest.mark.atomic_ids("GT-OUT-10", "STX-ST-01")`）中显式声明覆盖的原子点 ID，`2.B.7` 验收时以脚本验证 `⋃ 代码反标 ID == 297 个文档原子点`。
2. **代码规范零违规**：所有新增 `framework/` 与 `test_cases/tx_pool_v2/` 代码通过 `.pylintrc`（含 `max-args=5`、`max-line-length=100`），严禁裸 `time.sleep()` 盲等（一律使用 deadline 条件轮询）。
3. **已知缺陷隔离标定**：针对 `FIND-01` ~ `FIND-05` 等疑似 CKB 真实 Bug 的现状锁定用例，必须显式打 `@pytest.mark.known_ckb_bug("FIND-XX")` 并在 docstring 注明对应 CKB 源码行号与预期上游修复后的翻转断言。
4. **真节点实跑证据（`prove-it-works`）**：PR 正文必须贴出真实本地 `pytest -m l0` / `l1` / `l2` 命令、退出码、通过数、执行耗时与 `ckb --version` 输出。

---

## 6. Domain 2 实测验收与 `explain-the-number` 耗时基线对比

> **验收归属**：`gpBlockchain/ckb-py-integration-test#35`（`[2.B.7][Impl]`，合入 `rewrite/blackbox-v2`）  
> **实测 CKB 节点版本**：`ckb 0.210.0 (2488774-dirty 2026-11-05)`（经 `CKB_BIN_PATH` 环境变量注入，零本机路径硬编码）

### 6.1 `297 / 297 (100.0%)` 原子点闭环与夹具双射核验

执行 `python3 scripts/check_test_design_matrix.py --strict`（`exit 0`），结果如下：

- `decisions.tsv` 结构校验通过（无缺列、无空时间戳）；
- 扫描设计文档 5 份、测试文件 142 份；
- 原子点定义与覆盖精确闭合：**`297 / 297 (100.0%)`**，**`0 errors`**、**`0 warnings`**；
- 6 个可执行文件与第 4.2 节蓝图保持 100% 唯一主归属双射：`test_pool_params_and_protocol.py`（100）+ `test_pool_lifecycle_and_reconcile.py`（108）+ `test_pool_reorg_and_orphan.py`（17）+ `test_pool_scale_and_limits.py`（26）+ `test_pool_config_matrix.py`（25）+ `test_pool_rpc_and_node_modes.py`（21）= **297**，且三级分层与第 4.4 节完全一致（L0 193 点、L1 增量 74 点、L2 增量 30 点）。

### 6.2 分级真节点实跑与全仓回归验收基线

| 验收套件 / 门禁 | 实跑 pytest 命令（均注入 `CKB_BIN_PATH`） | 用例通过数 | 覆盖原子点（占比） | 实测耗时 | 第 4.4 节预算 | 结论 |
| --- | --- | :---: | :---: | :---: | :---: | :-: |
| **L0 Smoke 门禁** | `pytest -m "domain_tx_pool and l0_smoke" -v --durations=10 test_cases/tx_pool_v2/` | **244 passed**（43 deselected） | **193 / 297**（65.0%） | **25.59s** | 20–30s | 达标 |
| **L0 + L1 Core 门禁** | `pytest -m "domain_tx_pool and (l0_smoke or l1_core)" -v --durations=15 test_cases/tx_pool_v2/` | **273 passed**（14 deselected） | **267 / 297**（89.9%） | **96.35s**（1m36s） | 75–115s | 达标 |
| **全量 L0 + L1 + L2** | `pytest -v --durations=15 test_cases/tx_pool_v2/` | **287 passed**（0 skipped） | **297 / 297**（100.0%） | **183.89s**（3m03s） | 145–210s | 达标 |
| **解绑后 3 个存量 RPC 文件** | `pytest -v --durations=10 test_cases/rpc/test_tx_pool_info.py test_cases/rpc/test_get_pool_tx_detail_info.py test_cases/rpc/test_get_transaction.py` | **6 passed** | 存量冒烟回归 | **5.77s** | ≤ 15s | 达标 |
| **底座 Foundation 套件** | `pytest -v --durations=10 test_cases/rpc/test_framework_foundation.py` | **35 passed** | 底座 & 校验器 | **14.91s** | ≤ 30s | 达标 |
| **存量框架单测套件** | `pytest -v test_cases/framework/test_{download,miner,normal_queue_wait,rpc_call,signed_transaction,contract_builder}.py` | **39 passed** | 框架纯单测 | **0.34s** | ≤ 5s | 达标 |
| **非域 2 `node_fixture.py` 兼容收集** | `pytest --collect-only -q test_cases/rpc/test_{generate_epochs,get_cells,get_cells_capacity,get_consensus,get_deployments_info,get_transactions,rich_indexer_prefix_boundary}.py` | **7 collected**（0 errors） | 非域 2 零破坏 | **0.14s** | — | 零破坏 |

> **跨模型 `interrogate` 对抗复核加固**：本轮实测基于修复跨模型对抗审查提出的 **5 项 Major + 4 项 Minor** 后的终版代码（`pylint` `10.00/10`），包括：`GT-CFG-09` 独立空库双阶段校验防全 `unknown` 误过、并发竞态严格校验 `remove_transaction` / `rank_in_pending` / 双花单胜者错误码、`TPO-IN-13/14` 精确 5 偏移费率阶梯验证 `1 != 2 == 3` / `19 != 20 == 21` / `100 == 101 == 102 == u64::MAX != 21`、非空 `verify_queue` 下 `clear_tx_pool` 隔离与 `remove_transaction` 单删、互联双节点 `test_tx_pool_accept` 零对端传播、以及 `enable_deprecated_rpc = true` 双值对照。

### 6.3 `explain-the-number`：新套件耗时 Top 瓶颈分解（基于全量 `--durations=15`）

全量 287 项用例（覆盖 297 / 297 原子点 + 24 项域 2 底座单测/冒烟）实测 **183.89s**，主要耗时构成透明可解释（零裸 `time.sleep` 盲等）：

| 耗时分段 | 代表用例（`--durations=15` 实测） | 实测耗时 | 占全量比重 | 根因说明（`explain-the-number`） |
| --- | --- | :---: | :---: | --- |
| **1. CKB Freezer 后台周期（L2 单点）** | `test_freezer_enabled_get_transaction_consistency` | **62.16s** | **33.8%** | CKB 内部 Freezer 后台线程硬编码 **60s** 固定冻结 tick 间隔，属被测系统物理等待下界；剔除此单点后其余 286 项用例实测仅 **121.73s** |
| **2. 高 Cycles 与极限尺度构造（L1/L2）** | `test_async_exceeded_maximum_cycles_rejected`（8.13s）、`test_cycles_limit_fork_reorg_and_v211_cpu_budget_sentinel`（7.03s）、`test_full_block_high_tx_index_proposals_and_pool_batch_scale`（6.91s）、`test_550kb_gap_tx_reorg_bypass_restart_and_fee_stats`（6.46s）、`test_max_ancestors_count_clamp_raise_and_cell_ref_eviction`（5.17s）、`test_512kb_boundary_and_five_bloat_sources`（4.63s）、`test_high_cycles_tiers_and_cycles_bound_weight`（3.55s） | **41.88s** | **22.8%** | 含循环合约部署与多档 VM cycles 执行、单块千笔级交易/1,500 提案组装、550 KB 夹缝交易双节点 Reorg + 重启、以及 **1,000 / 1,001 级祖先链**真实构链与池验 |
| **3. 轻量夹具冷启与同步开销** | 单节点 15 块冷启（1.73s–2.87s/次）；双节点 15 块建链同步（`test_preflight_accept_zero_peer_propagation` 4.68s、`test_real_node_pair_fixture_synced` 4.17s）；非挖矿模式节点冷启（3.99s）；`enable_deprecated_rpc=true` 对照节点（2.40s） | **~35s** | **~19.0%** | 动态空闲端口 + 15 块最小预挖 + Indexer 追平 + 优雅重启（`test_l1_graceful_restart_persistence_and_pool_ready` 2.89s） |
| **4. 其余 ~260 项协议/状态机/配置用例** | `FG-POOL-01` 210 项参数化协议边界 + `FG-POOL-02` 10 项主状态机多视图对账 + `FG-POOL-05/06` 常规用例 | **~44.9s** | **~24.4%** | 毫秒级 JSON-RPC 往返 + 8 状态点 `TxPoolAsserter` 跨 5 视图全量对账 |

### 6.4 `subtract-before-you-add`：存量重型夹具瘦身实测对比与留存清单

#### （1）3 个域 2 存量 RPC 文件解绑 `node_fixture.py` 前后实测对比（同一本机 + 同一 `ckb 0.210.0`）

| 存量文件 | 迁移前夹具（`node_fixture.py`） | 迁移前实测耗时与状态 | 迁移后夹具（`light_dev_node` + 纯 Python `tx_pool_builder`） | 迁移后实测耗时与状态 | 量化收益 |
| --- | --- | --- | --- | --- | --- |
| `test_cases/rpc/test_tx_pool_info.py` | `get_cluster_indexer`（**2 节点 / 1,100 块**） | **62.96s**（setup 56.06s + teardown 6.90s，1 passed） | `light_dev_node`（**1 节点 / 15 块**） | **1.92s**（setup 1.87s + teardown 0.05s，1 passed） | 节点 `-50%`、块数 `-98.6%`、耗时 **`-97.0%`（32.8×）** |
| `test_cases/rpc/test_get_pool_tx_detail_info.py` | `get_cluster`（**4 节点 / 1,100 块**）+ `source/ckb-cli` | **87.71s** 仅夹具（setup 73.64s + teardown 14.07s；缺 `source/ckb-cli` 直接失败） | `light_dev_node`（**1 节点 / 15 块**）+ 纯 Python 签名 | **1.77s**（setup 1.68s + call 0.04s + teardown 0.05s，1 passed） | 节点 `-75%`、块数 `-98.6%`、耗时 **`-98.0%`（49.6×）**，消除 `ckb-cli` 强依赖 |
| `test_cases/rpc/test_get_transaction.py` | `get_cluster`（**4 节点 / 1,100 块**）+ `source/ckb-cli` + `time.sleep(1)` 轮询 | **84.61s** 仅夹具（setup 70.98s + teardown 13.63s；缺 `source/ckb-cli` 3/4 失败） | `light_dev_node`（**1 节点 / 15 块**）+ 预拆分 4 独立 UTXO + 确定性 `mine_tx_to_state` | **1.95s**（setup 1.71s + 4 calls 0.19s + teardown 0.05s，4 passed） | 节点 `-75%`、块数 `-98.6%`、耗时 **`-97.7%`（43.4×）**，消除盲等与 `ckb-cli` |
| **3 文件实跑对比** | **10 节点 / 3,300 块** | **247.00s（4m07s）**（仅 2/6 通过，缺 `ckb-cli` 4/6 失败） | **3 节点 / 45 块** | **5.77s**（**6/6 全通过**） | **节点 -70.0% / 块数 -98.6% / 耗时 -97.7%（42.8× 提速）** |

#### （2）新套件 vs 存量慢夹具全局对比与 `tx_pool_refactor/` 留存裁定

- **对比 `node_fixture.py` 全仓历史开销**：旧 `node_fixture.py` 跨 10 文件累计 31 节点 / 12,100 块；本轮解绑 3 个域 2 文件后立即削减 **10 节点 / 3,300 块**（-32.3% 节点、-27.3% 块数），剩余 7 个非域 2 文件（`test_generate_epochs.py`、`test_get_cells*.py`、`test_get_consensus.py`、`test_get_deployments_info.py`、`test_get_transactions.py`、`test_rich_indexer_prefix_boundary.py`）保持 **100% 零破坏**，待各自所属域重写时按同模式平滑解绑。
- **对比 `test_06_orphan_tx.py`（150s 硬 sleep）与 `test_exceeded_maximum_cycles.py`（2,000 块预挖）**：
  - `test_cases/tx_pool_refactor/test_06_orphan_tx.py` 单文件启双节点预挖 300 块并含 13 处 `time.sleep`（其中 L315 硬编码 `time.sleep(150)`，单文件光盲等即超 210s）；新 `FG-POOL-03`（`test_pool_reorg_and_orphan.py`）仅需双节点 15 块（4.35s 建链同步）+ 0 处盲等即可闭环覆盖 Orphan + 双节点 Reorg + 侧链隔离全部 17 项原子点；
  - `test_cases/contracts/test_exceeded_maximum_cycles.py` 为单条超周期用例预挖 **2,000 块**；新 `FG-POOL-04`（`test_high_cycles_tiers_and_cycles_bound_weight`）仅需 **15 块**预挖并在 **4.04s** 内同时覆盖 70M/3.5B 分层与 cycles 主导 weight。
- **`test_cases/tx_pool_refactor/` 22 个存量文件分层留存裁定**（不粗暴删除以保护外部脚本与历史 CI 引用）：
  - **已轻量化解绑并纳入 `LEGACY_DECOUPLED_FILES` 的专项回归（V2 运行入口）**：`test_15_fee_estimator_user_behavior.py`（`estimate_fee_rate` 实验接口专项）、`test_16_relayer_retry_after_full_verify_queue.py` 与 `test_17_relay_backpressure_fail_fast.py`（Relayer 满队重试与背压专项，均已迁至 `light_dev_node` 并透传 `CKB_BIN_PATH`）。
  - **独立旧套件专项（历史/重型 legacy-only，未纳入 V2 `LEGACY_DECOUPLED_FILES`）**：`test_18_unbounded_memory_growth.py`（内存增长防护专项）、`test_19_stale_parent_ancestor_eviction.py`（陈旧父祖先驱逐专项）、`test_20_verify_queue_regressions.py`（VerifyQueue 回归专项）、`test_21_dao_pre_script_verification.py`（PR #5236 DAO 预检专项），以及依赖 `ckb-cli` 与多 VM 合约的 `test_cases/v209/test_5254_5262_vm_scheduler.py`。
  - **已被 `test_cases/tx_pool_v2/` 完整覆盖的通用存量用例（归档留存，新 CI 门禁以 `test_cases/tx_pool_v2/` 为主）**：`test_00_rbf_config.py` ~ `test_14_verify_queue_user_behavior.py`（涵盖 RBF、生命周期、满池、池查询、广播、Orphan 与基础 VerifyQueue；PR/发版门禁统一执行 `pytest -m "domain_tx_pool and l0_smoke"` 与 `pytest -m "domain_tx_pool and (l0_smoke or l1_core)"`）。
