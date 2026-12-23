# 域 3：UTXO / Indexer / RichIndexer 域（`IDX`）跨接口联动、状态机检验与黄金共享夹具总图

> **所属 Issue**：`gpBlockchain/ckb-py-integration-test#56`（`[3.A][Analysis]`；Parent: `#17`）  
> **文档定位**：域 3（UTXO / Indexer / RichIndexer 域 `IDX`）的**顶层域级总图与 `3.B` 实现阶段唯一架构蓝图**，对标 [`docs/test-design/methodology.md`](../methodology.md) 与 [`docs/test-design/inventory-and-domain-map.md`](../inventory-and-domain-map.md)，无损收口域 3 全部 8 个注册接口（4 方法 × 2 后端，共 **104 个原子测试点**）。  
> **冻结基线**：
> - **CKB 源码基线**：`nervosnetwork/ckb@develop`（`81a97850650efb68620ae9796b52d5b3c56fd60a`）与发版对照 `v0.211.0`
> - **测试仓目标分支**：`gpBlockchain/ckb-py-integration-test:rewrite/blackbox-v2`（存量基线 `64c34a248d2e5559f2cd06260df44e1ee9725efb`）
> - **汇总分析卡来源**：
>   1. [`docs/test-design/rpc/indexer_and_rich_indexer.md`](../rpc/indexer_and_rich_indexer.md)（`#56`，`IDX-*` 104 点，覆盖 `Indexer` RocksDB 与 `RichIndexer` SQLite/PostgreSQL 共 8 接口）
> **更新日期**：2026-12-23

---

## 1. 域 3 全景汇总与源码级高危发现台账

### 1.1 104 原子测试点精确汇总表（脚本实查校验）

依据 [`docs/test-design/inventory-and-domain-map.md`](../inventory-and-domain-map.md) 第 2 节，域 3 共归属 **8 个** RPC 模块注册方法（`Indexer` 4 方法 + `RichIndexer` 4 方法，去重为 4 个唯一 JSON-RPC 方法名），外加跨域联动的 `get_live_cell`（主归属域 1）与 `[indexer_v2]` / `[indexer_v2.rich_indexer]` / 遗留 `[indexer]` 全部 19 项配置（11 + 7 + 1 占位）：

| 序号 | 分析卡文档（Issue） | 覆盖 RPC 接口（模块） | ID 前缀 | `IN` | `OUT` | `SC` | `ST` | `CFG` | **原子点小计** | 存量已覆盖 | 存量部分覆盖 | 存量未覆盖 |
| :-: | --- | --- | :---: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |
| 1 | [`indexer_and_rich_indexer.md`](../rpc/indexer_and_rich_indexer.md)（`#56`） | `get_indexer_tip`、`get_cells`、`get_transactions`、`get_cells_capacity`（`Indexer` RocksDB + `RichIndexer` SQLite/PG，共 8 接口） | `IDX-*` | 32 | 32 | 10 | 14 | 16 | **104** | 3 | 24 | 77 |
| **合计** | **1 份全量分析卡** | **8 个模块注册方法（4 方法 × 2 后端）** | **`IDX-*`** | **32** | **32** | **10** | **14** | **16** | **104** | **3 (2.9%)** | **24 (23.1%)** | **77 (74.0%)** |

> **算术精确核对（`explain-the-number`）**：
> - 按六维类别加总：`32 (IN) + 32 (OUT) + 10 (SC) + 14 (ST) + 16 (CFG) = 104`；
> - 按存量 Gap 状态加总：`3 (已覆盖) + 24 (部分覆盖) + 77 (未覆盖) = 104`；
> - 双边界碰撞索引 `COL-01..08` 已全部映射到对应标准 `IDX-*` 原子点，不重复计入 104 总数。

---

### 1.2 源码级高危发现、双后端语义分歧与存量缺陷台账（`FIND-IDX-01` ~ `FIND-IDX-15`）

下表集中归档在 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 与目标仓库 `64c34a248d2e5559f2cd06260df44e1ee9725efb` 中逐行核实的 **15 项高价值发现**，并裁定每项在 `3.B` 自动化用例中的标准处置策略：

| 台账 ID | 类型 | 严重度 | 源码 / 仓库精确依据 | 问题描述与影响 | 涉及原子点 | `3.B` 自动化处置策略 |
| :-: | --- | :-: | --- | --- | --- | --- |
| **`FIND-IDX-01`** | 双后端核心语义分裂 | **P1** | `util/indexer/src/service.rs:841-852`；`util/rich-indexer/src/indexer_handle/async_indexer_handle/get_cells_capacity.rs:187-195` | 已同步非空链上零匹配时，RocksDB `Indexer` 返回 `{"capacity":"0x0", block_hash, block_number}`，而 `RichIndexer` 因 SQL `SUM()` 返 `NULL` 导致整响应返回 JSON **`null`** | `IDX-OUT-28`, `IDX-ST-14` | **固化进 `INV-IDX-02` / `INV-IDX-05`**：双后端对账器显式断言零匹配分歧，避免误用单一断言导致跨后端失败 |
| **`FIND-IDX-02`** | 真实 CKB 疑似 Bug | **P1** | `util/indexer/src/service.rs:485,507-551` | RocksDB `Indexer` `get_transactions(grouped=true)` 在过滤条件（`filter_script`/`block_range`）**之前**执行 `last_key = key.to_vec()`，导致过滤结果为空（`objects == []`）时仍返非空 `last_cursor` | `IDX-OUT-23` | **锁定现状哨兵（`@pytest.mark.known_ckb_bug`）**：与 `grouped=false` 返 `"0x"` 并排对照，上游修复后一键翻转 |
| **`FIND-IDX-03`** | 双后端过滤语义分歧 + 文档偏差 | **P1** | `util/indexer/src/service.rs:420-439,507-545,616-657`；`util/rich-indexer/.../get_transactions.rs:543-622` | ① RocksDB `Indexer` `get_transactions` 拒绝 `script_len_range`/`output_data`/`output_data_len_range`/`output_capacity_range`（报 `-1200`），而 `RichIndexer` 全量支持；② `filter.script` 在 RocksDB `get_transactions` 走 `snapshot.get` **精确匹配**，而在 `RichIndexer` 走**前缀匹配** | `IDX-IN-21`, `IDX-OUT-18`, `IDX-OUT-19` | **固化进 `INV-IDX-05`**：分别验证 RocksDB 4 项单错拒收 + 精确匹配，以及 RichIndexer 7 项全支持 + 前缀匹配 |
| **`FIND-IDX-04`** | 真实 CKB 分页无限循环 Bug | **P0** | `util/rich-indexer/src/indexer_handle/async_indexer_handle/get_transactions.rs:66-94,169-182` | `RichIndexer` `get_transactions(grouped=false)` 每页重置 `count = 0` 且**未累加传入游标的 `offset`**，导致单笔交易含 `> 2 * limit` 个匹配 cell 时第 2 页起返回相同 `(tx_id, limit)` 游标，陷入**无限循环**！且 SQL `ORDER BY tx_id` 缺次级排序键 | `IDX-OUT-25`, `IDX-OUT-20` | **锁定现状哨兵（`@pytest.mark.known_ckb_bug`）**：3 页精确复现 `(tx_id, 2) == (tx_id, 2)` 死循环，常规全分页对账在 RichIndexer 上使用 `grouped=true` 规避 |
| **`FIND-IDX-05`** | 真实 CKB 残留前缀上界 Bug | **P1** | `util/rich-indexer/src/indexer_handle/async_indexer_handle/mod.rs:251-270` | `get_binary_upper_boundary` 在 PR #5166 后仍残留两处截断漏查：① 空切片 `b""` 硬编码返 `[0xff; 32]`，漏查任何 `>= [0xff; 32]` 的 `args`/`output_data`；② 全 `0xff`（长 `N`）返 `[0xff; N+1]`，漏查 `0xffff` 下的 `0xffffff` | `IDX-OUT-07` | **独立标记哨兵**：保留 PR #5166 正向断言（`0x00aa`/`0xffffcc`），新增独立 `@pytest.mark.known_ckb_bug` 锁定 `0xffffff` 与 `0xff*32` 漏查 |
| **`FIND-IDX-06`** | 双后端游标编码与校验分裂 | **P2** | `util/rich-indexer/.../get_transactions.rs:44-54,91-98,111-139`；`util/indexer/src/service.rs:880-899` | ① `RichIndexer` `get_transactions` 空结果返 12B/8B 全零游标而非 `"0x"`；② 传 `after="0x"` 时 RichIndexer 报 `-1200`，RocksDB 静默返空（均与 `null` 不等价）；③ RocksDB 对畸形游标零校验 | `IDX-IN-28`, `IDX-IN-29`, `IDX-IN-31`, `IDX-OUT-24` | **固化进 `FG-IDX-01` / `FG-IDX-03`**：逐项锁定双后端游标长度与空游标契约 |
| **`FIND-IDX-07`** | 真实 CKB 越界 Bug | **P0** | `util/indexer/src/service.rs:303,313,780,790` | RocksDB `Indexer` `get_cells_capacity` 对 `filter.script_len_range` 误写闭区间 `script_len > r1`（而同文件 `get_cells` 为 `>= r1`），导致 `[0, 0]` 与 `[L, L]` 上 `get_cells` 返空而 `get_cells_capacity` 返非零，直接打破容量守恒 `INV-IDX-02` | `IDX-IN-16`, `IDX-OUT-29` | **锁定现状哨兵（`@pytest.mark.known_ckb_bug`）**：直接构造 `script_len_range = [0, 0]` 复现 RocksDB 自相矛盾，并对照 RichIndexer 严格一致 |
| **`FIND-IDX-08`** | 真实 CKB 边界漏查 + 错误文案偏差 | **P1** | `util/indexer/src/service.rs:857,873-899` | RocksDB `Indexer` 在 `args.len() == 65535 (MAX_PREFIX_SEARCH_SIZE)` 且 `order = "desc"` 时，构造 `from_key = prefix + [0xff; 0] == prefix`，反向迭代器落在目标键前导致 **`Desc` 静默漏查返空**；且 `> 65535` 报错称 `less than 65535` | `IDX-IN-09`, `IDX-SC-04` | **锁定现状哨兵（`@pytest.mark.known_ckb_bug`）**：构造 65535B args output，对照 RocksDB `Asc` 命中 vs `Desc` 返空及 RichIndexer 双向命中 |
| **`FIND-IDX-09`** | 重大 `truncate` 滞留行为 + 下溢隐患 | **P0** | `util/indexer-sync/src/lib.rs:150-182,285-292` | `IndexerSyncService::try_loop_sync` 仅检查 `get_block_by_number(tip_number + 1)`；`truncate` 回退主链后返回 `None` 直接退出，导致**两后端停滞于旧高并持续服务幽灵 Cell，直至新链出块达到 `old_tip + 1` 才触发回滚**！且重启若 `node_tip < indexer_tip` 加 `index_tx_pool=true` 触发 L289 `node_tip - indexer_tip` 无符号下溢 | `IDX-ST-04` | **锁定现状闭环（`INV-IDX-07`）**：完整验证 `truncate` → 滞留旧高 → 补挖至 `old_tip` 仍滞留 → 挖 `old_tip + 1` 自动级联回滚清除幽灵 Cell |
| **`FIND-IDX-10`** | 真实翻页一致性瑕疵 | **P1** | `util/indexer/src/service.rs:880-899`；`util/rich-indexer/.../get_cells.rs:137-143` | RocksDB `Indexer` 使用 `From(cursor_key, dir).skip(1)`，若第 1 页 `last_cursor` 指向的 Cell 在第 2 页前被花费删除，`From` 定位到下一条存活 Cell 再被 `skip(1)` **静默丢弃 1 条存活 Cell**；`RichIndexer` 用 `output.id > after` 免疫 | `IDX-ST-05` | **锁定现状对照**：在 `FG-IDX-03` 双后端同场景对比 RocksDB 丢 1 条 vs RichIndexer 无损 |
| **`FIND-IDX-11`** | 真实 `index_tx_pool` 脏隐藏 Bug | **P1** | `util/indexer-sync/src/pool.rs:116-136` | `PoolService` 仅订阅 `new_transaction` 与 `reject_transaction`，不订阅 `remove_transaction` / `clear_tx_pool`；被手动移除或清池的 pending tx 输入永久残留内存 `dead_cells`，在 `get_cells`/`get_cells_capacity` 被误隐藏直至上链或重启 | `IDX-ST-11` | **锁定现状哨兵（`@pytest.mark.known_ckb_bug`）**：与 `reject_transaction` 正常恢复并排对照，验证重启后脏隐藏解除 |
| **`FIND-IDX-12`** | 禁用模块返回码不对称 & 冗余开库 | **P1** | `rpc/src/service_builder.rs:198-251` | 禁用 `Indexer`/`RichIndexer` 时调用 4 接口返 **`-32601 Method not found`**（而非其他模块的 `-4 RPCModuleIsDisabled`）；且两者均禁用时仍无条件打开 `new_secondary_db` | `IDX-CFG-01`, `IDX-IN-32` | **固化进 Oracle**：在 `FG-IDX-06` 严格断言 `-32601`（切勿误写 `-4`） |
| **`FIND-IDX-13`** | 真实 `cell_filter` Bug + 配置偏差 3 连 | **P1** | `util/rich-indexer/src/indexer/insert.rs:621-637`；`util/rich-indexer/src/service.rs:16-53`；`configs/rich_indexer.rs:76`；`configs/indexer.rs:40` | ① RichIndexer `build_cell_output` 对无 `type` 消费输入误构 `Some(Script::default())` 破坏 `cell_filter`；② RichIndexer 忽略 `timeout_limit`；③ PG 默认端口代码 `8532` vs `ckb.toml` 注释 `5432`；④ 历史配置名 `search_limit` 不存在，真名为 `indexer_v2.request_limit`（无 `deny_unknown_fields` 导致写 `search_limit` 静默失效） | `IDX-CFG-04`, `IDX-CFG-08`, `IDX-CFG-13`, `IDX-CFG-16` | **分别锁定现状与哨兵**：`cell_filter` 标 `@pytest.mark.known_ckb_bug`，其余 3 项作为确定性契约写入 `FG-IDX-06`/`FG-IDX-07` |
| **`FIND-IDX-14`** | 排序语义差、`i64::MAX` 钳制与 serde 不对称 | **P2** | `util/indexer/src/indexer.rs:116-139`；`util/rich-indexer/.../mod.rs:301-331`；`jsonrpc-types/src/{indexer,blockchain}.rs` | ① 多脚本 `prefix` 查询 RocksDB 按 `args` 优先、RichIndexer 按 `id` 优先；同 tx 内 RocksDB 按 `(io_index, io_type)` 排而 RichIndexer 无次级序；② RichIndexer 范围界静默钳制 `i64::MAX`；③ `Script` 有 `deny_unknown_fields` 而 `IndexerSearchKey`/`Filter` 无 | `IDX-IN-05`, `IDX-IN-06`, `IDX-IN-14`, `IDX-OUT-14`, `IDX-OUT-20`, `IDX-SC-08` | **固化进对账器**：双后端比较在 `prefix` 多脚本与同 tx io 时按集合/多重集比较，单脚本 `exact` 按严格顺序比较 |
| **`FIND-IDX-15`** | **存量测试缺陷（3 处静默误绿 + 死代码 + 重夹具）** | **P1** | `test_cases/rpc/test_get_cells.py:92-102`、`test_get_cells_capacity.py:314-336`、`test_get_transactions.py:91-101,176-200`、`node_fixture.py:46-69` | ① 3 个存量文件使用 `try: ... except Exception:` 无 `pytest.fail()` 兜底（RPC 意外成功直接误绿）；② `test_get_transactions.py:176-200` 含未调用死函数；③ 4 个文件复用 `get_cluster_indexer` 各自预挖 1,100 块（累计 8 节点 4,400 块 ~280–360s） | 存量清理与重构 | **在 `3.B.8` 统一清理/解绑**：迁移至 15 块轻夹具，消除 `try/except` 误绿与 4,400 块预挖浪费 |

---

## 2. 域级跨接口不变量清单（`INV-IDX-01` ~ `INV-IDX-07`）与同点多视图对账器设计

### 2.1 域 3 跨接口不变量唯一权威定义表

| 不变量 ID | 名称 | 参与对账的 RPC 接口集合 | 必须成立的精确数学与状态不变量（基于冻结源码真值） | 跨域挂钩 |
| --- | --- | --- | --- | --- |
| **`INV-IDX-01`** | **索引 Tip 与规范链锚点守恒** | `get_indexer_tip()`、`get_tip_header()`、`get_block_hash()`、`get_cells_capacity()` | 同步稳定且未处未触发回滚的 `truncate` 滞留态时：<br>1. `idx_tip = get_indexer_tip()` 非空，满足 `idx_tip.block_number == tip_header.number` 且 `idx_tip.block_hash == tip_header.hash == get_block_hash(tip_header.number)`；<br>2. 任一非空 `cap = get_cells_capacity(key)` 满足 `(cap.block_hash, cap.block_number) == (idx_tip.block_hash, idx_tip.block_number)` | `INV-CHAIN-01` |
| **`INV-IDX-02`** | **Live Cell 集合、容量聚合与独立链扫描 Oracle 守恒** | `get_cells()`、`get_cells_capacity()`、全链 `get_block_by_number(0..=tip)` 独立扫描 Oracle | 令 `E(key)` 为纯 Python 从创世块至 `idx_tip` 独立模拟 UTXO 与 7 过滤子字段得到的精确 Live Cell 集合，`C(key)` 为 `get_cells` 全分页收集集合（排除 `FIND-IDX-05` 已知漏查与 `FIND-IDX-07` 闭区间哨兵用例）：<br>1. `key_set(C(key)) == key_set(E(key))` 且每个 `out_point` 的 `output`、`output_data`（当 `with_data != false`）、`block_number`、`tx_index` 逐字段相等；<br>2. 当 `E(key)` 非空：`int(get_cells_capacity(key).capacity, 16) == Σ int(c.output.capacity, 16)`；<br>3. 当 `E(key)` 为空且链非空：RocksDB `Indexer` 返 `capacity == "0x0"`，`RichIndexer` 返 `null`（`FIND-IDX-01`） | `INV-CHAIN-02` |
| **`INV-IDX-03`** | **交易历史双向归并守恒（`ungrouped` ↔ `grouped` ↔ 主链区块）** | `get_transactions(grouped=false)`、`get_transactions(grouped=true)`、`get_block_by_number()` | 令 `H(key)` 为独立扫描 `0..=idx_tip` 全部区块交易（跳过 `tx_index == 0` 的输入）并按 `key` 过滤得到的 `(tx_hash, block_number, tx_index, io_type, io_index)` 多重集：<br>1. `flatten(get_transactions(grouped=true)) == H(key)`（`tx_hash` 唯一、每条 `cells` 展开后精确匹配）；<br>2. 非触发 `FIND-IDX-04` 场景下：`multiset(get_transactions(grouped=false)) == H(key)` | `INV-CHAIN-02` |
| **`INV-IDX-04`** | **跨域 UTXO 活死一致与 `index_tx_pool` Overlay 边界** | `get_cells()`、`get_cells_capacity()`、`get_live_cell()`、`get_raw_tx_pool()` | 1. 未启用 `index_tx_pool` 时：对任意 `c ∈ get_cells(key)`，`get_live_cell(c.out_point, true, false).status == "live"` 且 `cell.output == c.output`、`cell.data.content == c.output_data`；已消费 Cell 在 `get_cells` 中绝不出现；<br>2. 启用 `index_tx_pool=true` 且无手动 `remove_transaction`/`clear_tx_pool` 脏隐藏（`FIND-IDX-11`）时：pending tx 的输入集合 `P_in` 从 `get_cells` 与 `get_cells_capacity` 中精确剔除，且 pending tx 自身及其新输出永不进入 `get_transactions` / `get_cells` | `INV-POOL-09` |
| **`INV-IDX-05`** | **双后端同链语义等价与显式分歧契约** | Node A (`Indexer`) 4 接口 × Node B (`RichIndexer`) 4 接口 | 当互联双节点追平同一 `tip`（`tip_A == tip_B`）：<br>1. 共同语义查询区：`set(cells_A) == set(cells_B)`、`multiset(txs_A) == multiset(txs_B)`、非零 `capacity_A == capacity_B`；<br>2. 显式分歧区严格符合表 3.1（`partial` 拒收 vs 支持、0 匹配 `"0x0"` vs `null`、`get_transactions` 4 filter 拒收 vs 支持、`filter.script` 精确 vs 前缀、多 `args` 排序键、空游标格式） | — |
| **`INV-IDX-06`** | **分页游标完备性、单调性与无损拼接守恒** | `get_cells(asc/desc, limit, after)`、`get_transactions(asc/desc, limit, after)` | 静态链上（排除 `FIND-IDX-04` 与 `FIND-IDX-02` 哨兵用例）：<br>1. 任意 `limit >= 1` 完整翻页拼接列表与单页全量列表逐项相等（零重复、零遗漏），末页后继续翻页返回 `objects == []`；<br>2. `script_search_mode == "exact"` 单脚本下，`desc` 全量序列为 `asc` 全量序列的精确逆序（`get_cells` 与 `get_transactions(grouped=true)`） | — |
| **`INV-IDX-07`** | **Reorg / `truncate` / 重启 / `reset-data` 后无幽灵 Cell 与状态可恢复性** | 4 索引接口 × `get_tip_header()` × `get_live_cell()` × `truncate` / `reset-data` | 1. 双节点 Reorg 后：旧分叉产出 Cell 与独有交易从 `get_cells`/`get_transactions`/`get_cells_capacity` 100% 彻底消失，旧分叉花费的历史 Cell 完整恢复，重新满足 `INV-IDX-01..04`；<br>2. `truncate` 回退后：锁定旧高滞留态（`FIND-IDX-09`），主链重新出块达到 `old_tip + 1` 后自动回滚并恢复 `INV-IDX-01..04`；<br>3. 优雅重启、`SIGKILL` 恢复与 `reset-data` 重建后，全视图快照与独立链扫描 Oracle 100% 一致 | `INV-CHAIN-01`<br>`INV-CHAIN-03` |

---

### 2.2 复用对账器 `framework/indexer_asserter.py` 架构设计

严格遵守 `.pylintrc`（**`max-args=5`** 含 `self`、`max-line-length=100`）与独立 Oracle 原则（禁止用同一后端自证，所有过滤与汇总均由纯 Python 链扫描 Oracle 独立计算）：

```python
"""Domain 3 (IDX) multi-view reconciler & independent UTXO/history oracles.

Adheres strictly to .pylintrc (max-args=5, max-line-length=100).
"""
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

OutPointKey = Tuple[str, int]


@dataclass(frozen=True)
class IndexerQuerySpec:
    """Normalized query specification for independent oracle & RPC execution."""

    search_key: Dict[str, Any]
    order: str = "asc"
    limit: int = 100
    backend: str = "indexer"  # "indexer" | "rich_indexer"


@dataclass(frozen=True)
class ChainOracleState:
    """Independent ground truth derived purely from Chain RPC get_block_by_number."""

    tip_number: int
    tip_hash: str
    live_cells: Dict[OutPointKey, Dict[str, Any]]
    tx_history: List[Dict[str, Any]]
    pool_consumed: Sequence[OutPointKey] = field(default_factory=tuple)


def calc_script_raw_len(script: Optional[Dict[str, Any]]) -> int:
    """Independent CKB indexer script_len formula: 0 if None else 32 + 1 + len(args)."""
    if script is None:
        return 0
    args_hex = script["args"]
    args_bytes_len = (len(args_hex) - 2) // 2
    return 33 + args_bytes_len


def match_bytes_mode(actual: bytes, target: bytes, mode: str) -> bool:
    """Independent byte matcher for prefix / exact / partial modes."""
    if mode == "exact":
        return actual == target
    if mode == "partial":
        return target in actual
    return actual.startswith(target)


def in_half_open(val: int, range_pair: Sequence[str]) -> bool:
    """Independent [start, end) half-open range predicate."""
    lo = int(range_pair[0], 16)
    hi = int(range_pair[1], 16)
    return lo <= val < hi


class IndexerAsserter:
    """Domain 3 multi-view reconciler verifying INV-IDX-01..07."""

    def __init__(self, rpc_client: Any, backend: str = "indexer") -> None:
        self.rpc = rpc_client
        self.backend = backend

    def build_chain_oracle(self, max_height: Optional[int] = None) -> ChainOracleState:
        """Scan blocks 0..=tip via Chain RPC only (zero circular self-proof)."""
        ...

    def collect_all_pages(
        self, method: str, spec: IndexerQuerySpec, max_pages: int = 200
    ) -> List[Dict[str, Any]]:
        """Paginate get_cells / get_transactions until empty while asserting cursor advance."""
        ...

    def assert_inv_idx_01_tip(self) -> Dict[str, Any]:
        """Verify INV-IDX-01: get_indexer_tip == get_tip_header == get_block_hash."""
        ...

    def assert_inv_idx_02_cells_and_capacity(
        self, oracle: ChainOracleState, spec: IndexerQuerySpec
    ) -> None:
        """Verify INV-IDX-02: get_cells & get_cells_capacity vs independent chain oracle."""
        ...

    def assert_inv_idx_03_transactions(
        self, oracle: ChainOracleState, spec: IndexerQuerySpec
    ) -> None:
        """Verify INV-IDX-03: grouped & ungrouped get_transactions vs block history."""
        ...

    def assert_inv_idx_04_live_cell_cross_check(
        self, cells: Sequence[Dict[str, Any]], include_tx_pool: bool = False
    ) -> None:
        """Verify INV-IDX-04: every indexed live cell matches get_live_cell."""
        ...

    def assert_inv_idx_05_dual_backend_parity(
        self, peer_asserter: "IndexerAsserter", spec: IndexerQuerySpec
    ) -> None:
        """Verify INV-IDX-05: Indexer vs RichIndexer set/capacity parity at same tip."""
        ...
```

---

## 3. 核心状态机形式化建模与高危违例路径筛查

### 3.1 `IndexerSync + LiveCell + PoolOverlay + Reorg + Truncate + Lifecycle` 联合状态机

```mermaid
stateDiagram-v2
    [*] --> EmptyUnindexed : 节点冷启动(或reset-data后)

    EmptyUnindexed --> SyncedAtTip : apply_init_tip跳过0..init_tip或从创世块0追平至主链tip
    EmptyUnindexed --> EmptyUnindexed : get_indexer_tip与get_cells_capacity均返回null

    SyncedAtTip --> SyncedAtTip : watch_new_block/poll_interval触发append(新块匹配block_filter/cell_filter)
    SyncedAtTip --> PoolOverlayHidden : index_tx_pool=true且收到new_transaction(输入加入dead_cells)

    PoolOverlayHidden --> SyncedAtTip : 交易打包上链append触发transactions_committed移除dead_cells
    PoolOverlayHidden --> SyncedAtTip : 交易被拒绝触发reject_transaction移除dead_cells(Cell恢复可见)
    PoolOverlayHidden --> StaleHiddenInPool : remove_transaction或clear_tx_pool(不发reject事件,dead_cells残留)

    StaleHiddenInPool --> SyncedAtTip : 优雅重启清空内存dead_cells(或该输入被其他交易打包上链)

    SyncedAtTip --> RollingBack : 收到更高竞争分叉(get_block_by_number(tip+1).parent_hash != tip_hash)
    RollingBack --> RollingBack : 循环rollback()撤销旧分叉块(恢复已消费Cell,删旧产出与孤立script)
    RollingBack --> SyncedAtTip : 退至公共祖先后连续append新主链块(零幽灵Cell)

    SyncedAtTip --> TruncateStalled : 主链执行truncate(hash_k)回退至k < old_tip(get_block(old_tip+1)==None)
    TruncateStalled --> TruncateStalled : 主链新出块k+1..old_tip期间仍停滞旧高并服务幽灵Cell
    TruncateStalled --> RollingBack : 主链出块达到old_tip+1触发parent_hash不匹配级联回滚

    SyncedAtTip --> SyncedAtTip : SIGTERM优雅重启或SIGKILL强杀后WAL/事务原子恢复
    SyncedAtTip --> EmptyUnindexed : 停机执行ckb reset-data --indexer/--rich-indexer
```

### 3.2 10 条高危交错违例路径筛查（`PATH-IDX-01` ~ `PATH-IDX-10`）

| 路径 ID | 高危交错序列 | 违背的直觉不变量 / 隐藏陷阱 | 源码根因定位 | 承接黄金夹具与原子点 |
| :-: | --- | --- | --- | --- |
| **`PATH-IDX-01`** | 主链 `H=15` 追平 → `truncate(hash_10)` → 查 `get_cells` → 新链补挖 `11..15` → 挖至 `16` | **违例**：直觉以为 `truncate` 立即回滚索引；实际在到达 `16 (old_tip+1)` 前索引持续停滞于旧 `15` 并返回幽灵 Cell | `indexer-sync/src/lib.rs:150-182` 仅判 `get_block_by_number(tip_number + 1)` | `FG-IDX-04`：`IDX-ST-04` |
| **`PATH-IDX-02`** | `RichIndexer` 单 tx 5 个匹配 cell → `get_transactions(grouped=false, limit=2)` 连续翻 3 页 | **违例**：分页游标单调前进不变量被打破，第 2 页起原地死循环 | `rich-indexer/.../get_transactions.rs:66-93` 未累加旧 `offset` | `FG-IDX-03`：`IDX-OUT-25` |
| **`PATH-IDX-03`** | RocksDB `Indexer` → `get_cells_capacity` × `script_len_range = [0, 0]` / `[L, L]` | **违例**：`get_cells_capacity == Σ get_cells`（`INV-IDX-02`）被打破 | `indexer/src/service.rs:780,790` 误写 `>` 而非 `>=` | `FG-IDX-02`：`IDX-OUT-29` |
| **`PATH-IDX-04`** | `index_tx_pool=true` → `send_transaction`（隐藏 `C`）→ `remove_transaction` / `clear_tx_pool` → `get_cells` | **违例**：`C` 仍为链上 live cell 且池已空，却持续被索引器隐藏直至重启 | `indexer-sync/src/pool.rs:116-136` 不订阅移除/清池事件 | `FG-IDX-06`：`IDX-ST-11` |
| **`PATH-IDX-05`** | RocksDB `get_cells` 第 1 页得 `cursor_C2` → 花费 `C2` 出块追平 → 带 `cursor_C2` 查第 2 页 | **违例**：分页遍历静默跳过存活的 `C3`，造成资产漏查 | `indexer/src/service.rs:880-899` `From(deleted_key).skip(1)` | `FG-IDX-03`：`IDX-ST-05` |
| **`PATH-IDX-06`** | `RichIndexer` `prefix` 查询 `args="0xffff"`（链上存在 `0xffffff`）或 `args="0x"`（存在 `0xff*32`） | **违例**：前缀匹配漏查合法超长全 `0xff` 扩展值 | `rich-indexer/.../mod.rs:251-270` 上界哨兵长度不足 | `FG-IDX-02`：`IDX-OUT-07` |
| **`PATH-IDX-07`** | RocksDB `Indexer` 写入 `65535B` args Cell → `get_cells(order="desc", after=None)` | **违例**：`Asc` 可见而 `Desc` 静默返空 | `indexer/src/service.rs:888-895` `65535 - 65535 = 0` 使 `from_key == prefix` | `FG-IDX-05`：`IDX-SC-04` |
| **`PATH-IDX-08`** | RocksDB `get_transactions(grouped=true)` + 不命中 `filter.block_range` | **违例**：空结果 `objects == []` 却返回非空 `last_cursor` | `indexer/src/service.rs:485` 在过滤前写入 `last_key` | `FG-IDX-03`：`IDX-OUT-23` |
| **`PATH-IDX-09`** | `RichIndexer` `cell_filter = "output.type == ()"` → 索引无 `type` Cell → 后续交易花费该 Cell | **违例**：消费交易的 `input` 历史丢失（因 `build_cell_output` 伪造了 `Some(Script::default())`） | `rich-indexer/src/indexer/insert.rs:621-637` | `FG-IDX-07`：`IDX-CFG-08` |
| **`PATH-IDX-10`** | 单块含同块链式花费（`tx[2]` 花 `tx[1]` 输出）+ 共享 `type_script` 新 Cell → 竞争分叉触发 Reorg | **高危回滚路径**：验证 RocksDB 逆序回滚 `tx[2] -> tx[1]` 与 RichIndexer `script_exists_in_output` 均不留幽灵 Cell 且不误删历史共享 script | `indexer/src/indexer.rs:544-676`；`rich-indexer/src/indexer/remove.rs:14-40` | `FG-IDX-04`：`IDX-ST-02`；`FG-IDX-05`：`IDX-SC-03` |

---

## 4. 104 原子点无损合并：域 3 黄金共享夹具架构（`FG-IDX-01` ~ `FG-IDX-07`）

### 4.1 压缩原理与存量耗时对比基线

- **存量痛点**：4 个存量 RPC 文件（`test_get_cells.py`、`test_get_cells_capacity.py`、`test_get_transactions.py`、`test_rich_indexer_prefix_boundary.py`）各自通过 `node_fixture.py:get_cluster_indexer` 启动 2 节点并串行预挖 **1,100 块**（累计 **8 节点 / 4,400 块 / ~280–360s**）；另 `test_rich_indexer_mixed_inputs.py` 与 `test_request_limit.py` 各自预挖 100 块。
- **无损合并策略**：构建 1 对轻量 15 块双后端共享节点 **`GoldenIndexerDualNodeFixture`**（Node A `--indexer` + Node B `--rich-indexer` SQLite，冷启+追平 ~8–12s），令 `FG-IDX-01`、`FG-IDX-02`、`FG-IDX-03`（共 **64 点**，占全量 61.5%）共享同一实例**零额外启停**！其余 Reorg、尺度、运行期配置与过滤器/DB 矩阵聚合成 4 个按需轻量夹具（均为 0–15 块），全量 L0 Smoke 压至 **~20–30s**（耗时压缩 > 90%）！

### 4.2 7 大黄金共享夹具组总表（104 / 104 唯一主归属精确映射）

| 夹具组 ID | 黄金夹具名称与节点拓扑 | 核心执行编排与一鱼多吃策略 | 主归属原子点精确集合 | 数量分布 (`IN/OUT/SC/ST/CFG`) | 合计 |
| --- | --- | --- | --- | :---: | :-: |
| **`FG-IDX-01`**<br>双后端纯参数化协议与输入边界快跑组 | **`GoldenIndexerDualNodeFixture`**<br>1 对互联 15 块轻双节点（Node A `--indexer` + Node B `--rich-indexer` SQLite，**与 `FG-IDX-02`/`03` 共享零额外启停**） | `@pytest.mark.parametrize` 双后端毫秒级批跑：协议帧/HTTP 405/`Params::Map`、0 参/1 参/3+1 参宏层差异（第 5+ 多余参宽容）、`Script` `deny_unknown_fields` vs `SearchKey`/`Filter` 宽容、`H256`/`ScriptHashType`/`JsonBytes`(65535B)/枚举/`Range` 全部边界、`partial` 拒收 vs 支持、Indexer `get_transactions` 4 filter 拒收、`order`/`limit=0`/游标 `"0x"` 与畸形/跨模式错用、校验优先级哨兵 | `IDX-IN-01`~`25`, `IDX-IN-27`~`32` | `31 / 0 / 0 / 0 / 0` | **31** |
| **`FG-IDX-02`**<br>12+ 过滤参数 Pairwise 联动、区间边界与双后端镜像对账组 | 复用 **`GoldenIndexerDualNodeFixture`**（在 15 块上一次注入结构化黄金 Cell 矩阵） | 注入覆盖多 lock/type、空/前导零/全 `0xff`/NUL/SQL 通配符 `args` & `output_data`、多档长度与容量、cellbase 与同 tx 多 io 的黄金样本；以 `IndexerAsserter` 一次性跑通 4 接口 Schema/线编码、`with_data` 正交性、`partial` 全真值、PR #5166 + `FIND-IDX-05` 哨兵、7 过滤子字段半开区间与 Pairwise 12 组 AND 叠加、`get_transactions` 精确 vs 前缀分歧、容量守恒、0 匹配分歧（`FIND-IDX-01`）、闭区间 Bug 哨兵（`FIND-IDX-07`）与双后端同链镜像对账（`INV-IDX-05`） | `IDX-OUT-01`, `IDX-OUT-03`~`20`, `IDX-OUT-26`~`31`, `IDX-ST-14` | `0 / 25 / 0 / 1 / 0` | **26** |
| **`FG-IDX-03`**<br>分页遍历、分组完整性、游标缺陷哨兵与并发读组 | 复用 **`GoldenIndexerDualNodeFixture`**（L0 静态分页；L1 末尾执行花费游标撕裂 + 并发压测） | L0：`asc`/`desc` × `limit=1/2/3/M/M+5` 完整分页拼接、跨页按 tx 计数与单 tx 5-cell 完整归并、RocksDB 过滤空集非空游标（`FIND-IDX-02`）、RichIndexer 空 12B/8B 游标（`FIND-IDX-06`）、RichIndexer ungrouped 3 页死循环（`FIND-IDX-04`）；<br>L1：翻页中途花费游标 Cell 跳项对比（`FIND-IDX-10`）+ 8 线程并发读写快照隔离 | `IDX-OUT-21`~`25`, `IDX-ST-05`, `IDX-ST-12` | `0 / 5 / 0 / 2 / 0` | **7** |
| **`FG-IDX-04`**<br>双节点 Reorg、`truncate` 滞留、冷启空库、重启与 `reset-data` 生命周期组 | **`GoldenIndexerReorgPairFixture`**<br>轻双节点 15 块分叉重组（分别对 RocksDB Indexer 与 SQLite RichIndexer 对称执行） | ① 冷启未同步空库验 `get_indexer_tip`/`get_cells_capacity` 返 `null` + 追平观测；<br>② 双节点受控 Reorg（旧分叉含消费 `X->Y`、同块链式花费、共享 `type_script` 回归）+ 过滤块单/3 块/双序混合回滚（PR #5300 双后端对称）+ 翻页中途 Reorg 游标；<br>③ **`truncate` 回退滞留幽灵态 → 补挖至 `old_tip` 仍滞留 → 挖 `old_tip + 1` 自动回滚闭环（`FIND-IDX-09`）**；<br>④ 优雅重启（`SIGTERM`）+ `ckb reset-data --indexer/--rich-indexer` 清库重建 + L2 `SIGKILL` 强杀恢复 | `IDX-OUT-02`, `IDX-OUT-32`, `IDX-ST-01`~`04`, `IDX-ST-06`~`09` | `0 / 2 / 0 / 8 / 0` | **10** |
| **`FG-IDX-05`**<br>大 `outputs_data`、千 output 满块、65535B args、2 MiB 与 Batch 尺度极值组 | **`GoldenIndexerScaleFixture`**<br>1 对轻双节点 15 块（含 `rpc_batch_limit` 轻量配置） | ① `512_000 B` & `~550 KB` 夹缝单 Cell 读写与尾部 `partial` 匹配 + > 10 MiB 响应体 vs 2 MiB 请求体 `413`/TCP 断连；<br>② 单块 `1_050` outputs 贴近 `597_000 B`（跨 `BATCH_SIZE_THRESHOLD = 1_000`）+ 多页汇总 + 回滚探测；<br>③ 高 `tx_index` 满块 + 同块链式花费 + 回滚；<br>④ `65_535 B` args 边界（`FIND-IDX-08` `Desc` 漏查哨兵）+ 100+ cell 单 tx 分组聚合 + Batch 限流；<br>⑤ L2：`i64::MAX` 钳制、100 笔 pending tx `dead_cells` SQL `NOT IN` 压力与 RocksDB 1,000 块 `prune()` 窗口 | `IDX-SC-01`~`10` | `0 / 0 / 10 / 0 / 0` | **10** |
| **`FG-IDX-06`**<br>运行期配置、`request_limit`/`timeout_limit`、`index_tx_pool` 与多传输层组 | **`IsolatedIndexerRuntimeConfigFixture`**<br>单/双轻节点按配置聚类 3 组轻量切换 | • **Config-R1**：禁用模块 `-32601`（`FIND-IDX-12`）、`rpc.modules` 独立启用、CLI 4 种互斥冲突拒启动、`ws`/`tcp` 多传输层一致性、`enable_deprecated_rpc` 双值；<br>• **Config-R2**：`request_limit = 10`（`10` 通 / `11` 报 `-1200`）& `request_limit = 0`、`timeout_limit = 0`（RocksDB 超时 `-1200` vs RichIndexer 忽略）、`poll_interval = 3600` 实时唤醒；<br>• **Config-R3**：`index_tx_pool = true` vs `false` 对照、pending 隐藏 + `filter.output_data` SQL 绑定回归（#13c96b0）+ 打包确认 + 拒绝恢复 + **`remove_transaction`/`clear_tx_pool` 脏隐藏哨兵（`FIND-IDX-11`）** | `IDX-IN-26`, `IDX-ST-10`, `IDX-ST-11`, `IDX-ST-13`, `IDX-CFG-01`~`06`, `IDX-CFG-15` | `1 / 0 / 0 / 3 / 7` | **11** |
| **`FG-IDX-07`**<br>自定义过滤器、`init_tip_hash`、路径、RocksDB 参数与 SQLite/PG 后端配置组 | **`IsolatedIndexerFilterAndDbFixture`**<br>单/双轻节点按配置聚类 3 组轻量切换（+ PG 条件路径） | • **Config-F1**：`block_filter` 合法与非法语法、`cell_filter` 合法与混合输入回归（PR #5245 双后端）+ RichIndexer 无 `type` 输入缺陷哨兵（`FIND-IDX-13`）、`init_tip_hash` 全新跳跃与高 tip 忽略；<br>• **Config-F2（L2）**：自定义 `store`/`secondary_path`/SQLite `store` 路径、`db_background_jobs`/`db_keep_log_file_num`（正整数 vs `0` 拒启动）、非法 `db_type` 拒启动、遗留 `[indexer]` 兼容加载、`[indexer_v2]` 未知键（`search_limit` 静默失效）；<br>• **Config-F3（L2）**：PostgreSQL 不可达端口拒启动 + 环境变量存在时跑通 PG 自动建库/迁移/`LIKE` 转义与默认端口 `8532` 核验 | `IDX-CFG-07`~`14`, `IDX-CFG-16` | `0 / 0 / 0 / 0 / 9` | **9** |
| **总计** | **1 对共享 L0 双节点 + 4 类轻量夹具 / 7 场景组** | **零冲突 100% 双射无损合并** | **覆盖全部 104 个 `IDX-*` 原子点（0 遗漏、0 重复）** | **`32 / 32 / 10 / 14 / 16`** | **104** |

### 4.3 硬性数学校验（100% 双射）

- **按夹具组加总**：`31 (FG-IDX-01) + 26 (FG-IDX-02) + 7 (FG-IDX-03) + 10 (FG-IDX-04) + 10 (FG-IDX-05) + 11 (FG-IDX-06) + 9 (FG-IDX-07) = 104`。
- **按六维类别横向加总**：IN `31 + 1 = 32`、OUT `25 + 5 + 2 = 32`、SC `10`、ST `1 + 2 + 8 + 3 = 14`、CFG `7 + 9 = 16`，总计 `32 + 32 + 10 + 14 + 16 = 104`。
- **按回归级别加总**：`62 (L0) + 30 (L1 增量) + 12 (L2 增量) = 104`（`59.6%` → `88.5%` → `100.0%`）。
- **双向集合校验**：`⋃(FG-IDX-01..07) == ALL_104_IDS` 且两两交集为空。

---

## 5. `3.B` 实现阶段父子 Issue 拆分蓝图（1 夹具组 = 1 叶子 Issue = 1 小 PR）

所有执行叶子 Issue 均挂载于域 3 父 Issue **`#17`**（或独立 `[3.B][Implementation]` 阶段父 Issue）下，严格遵守 [`docs/test-design/leaf-issue-template.md`](../leaf-issue-template.md) 模板 B 与「**并行叶子零文件冲突**」纪律。

### 5.1 执行依赖 DAG

```mermaid
flowchart LR
    A56["#56 3.A: Indexer/RichIndexer 分析卡与域3总图 (104点)"] --> B0["3.B.0 域3底座: indexer_asserter + golden_matrix + conftest"]
    B0 --> B1["3.B.1 FG-IDX-01: 双后端参数与协议边界 31点 (L0)"]
    B0 --> B2["3.B.2 FG-IDX-02: Pairwise过滤与镜像对账 26点 (L0)"]
    B0 --> B3["3.B.3 FG-IDX-03: 分页/分组/游标撕裂与并发 7点 (L0+L1)"]
    B0 --> B4["3.B.4 FG-IDX-04: Reorg/Truncate/重启/Reset生命周期 10点 (L1+L2)"]
    B0 --> B5["3.B.5 FG-IDX-05: 512KB/千Output/65535B/2MiB尺度极值 10点 (L1+L2)"]
    B0 --> B6["3.B.6 FG-IDX-06: 运行期配置/PoolOverlay/WS-TCP 11点 (L1+L2)"]
    B0 --> B7["3.B.7 FG-IDX-07: Filter/InitTip/路径/SQLite与PG矩阵 9点 (L1+L2)"]
    B1 --> B8["3.B.8 域3收口清理: 解绑node_fixture重夹具与L0/L1/L2验收"]
    B2 --> B8
    B3 --> B8
    B4 --> B8
    B5 --> B8
    B6 --> B8
    B7 --> B8
```

> **并行度优势**：`3.B.0` 合入后，**`3.B.1` ~ `3.B.7` 全部 7 个叶子 Issue 可 100% 无冲突并行推进**（各独占独立测试文件，零共享文件写入冲突），最后由 `3.B.8` 统一清理 `node_fixture.py:get_cluster_indexer` 4 个存量重文件（消除 4,400 块预挖与 3 处 `try/except` 误绿 Bug）并出具 `check_test_design_matrix.py --strict` + 真节点实跑验收证据。

### 5.2 `3.B` 叶子 Issue 精确拆分表

| 叶子编号 | 建议 GitHub Issue 标题 | 前置依赖 (`Blocked by`) | 精确允许修改/新增文件白名单（零冲突隔离） | 覆盖原子点 ID 与数量 | L0/L1/L2 标记 | 真节点耗时预算 | 同步修复 / 清理的存量资产 |
| :-: | --- | --- | --- | --- | :-: | :-: | --- |
| **`3.B.0`** | `[3.B.0][Impl] 建设域 3 对账器 indexer_asserter、纯 Python 黄金 Cell 矩阵构造器与双后端轻夹具底座` | `#56`（本文）、`#7`（`call_raw`/`call_full`） | • `framework/indexer_asserter.py`<br>• `framework/helper/indexer_builder.py`<br>• `test_cases/indexer_v2/__init__.py`<br>• `test_cases/indexer_v2/conftest.py` | 底座支撑全量 **104** 点与 `INV-IDX-01..07` | `L0` 底座 | 单元测试 < 2s；双节点 15 块夹具冒烟 ≤ 12s | 提供 `indexer`/`rich_indexer`/`none` 轻节点启动选项与纯 Python 独立 UTXO/历史扫描 Oracle |
| **`3.B.1`** | `[3.B.1][Impl] 落地 FG-IDX-01 Indexer/RichIndexer 双后端全量参数化协议与输入边界套件（31 点）` | `3.B.0` | • `test_cases/indexer_v2/test_indexer_params_and_protocol.py` | **31 点**：`IDX-IN-01`~`25`, `IDX-IN-27`~`32` | **L0 (31)** | ≤ 10s（复用轻双节点，参数化毫秒级） | 锁定宏层 3 路径差异、`Script` `deny_unknown_fields`、`after="0x"` 分歧与校验优先级 |
| **`3.B.2`** | `[3.B.2][Impl] 落地 FG-IDX-02 12+ 过滤参数 Pairwise 联动、区间边界与双后端镜像对账套件（26 点）` | `3.B.0` | • `test_cases/indexer_v2/test_indexer_filters_and_parity.py` | **26 点**：`IDX-OUT-01`, `IDX-OUT-03`~`20`, `IDX-OUT-26`~`31`, `IDX-ST-14` | **L0 (26)** | ≤ 15s（复用轻双节点 + 1 组黄金 Cell 矩阵） | 锁定 `FIND-IDX-01`/`03`/`05`/`07`（0 匹配分歧、精确 vs 前缀、全 `0xff` 漏查、闭区间 Bug） |
| **`3.B.3`** | `[3.B.3][Impl] 落地 FG-IDX-03 分页遍历、跨页分组完整性、游标撕裂与并发读写套件（7 点）` | `3.B.0` | • `test_cases/indexer_v2/test_indexer_pagination_and_cursor.py` | **7 点**：`IDX-OUT-21`~`25`, `IDX-ST-05`, `IDX-ST-12` | **L0 (5) + L1 (2)** | L0 ≤ 8s；L1 含花费撕裂+并发 ≤ 20s | 锁定 `FIND-IDX-02`/`04`/`06`/`10`（过滤非空游标、ungrouped 死循环、空全零游标、花费跳项） |
| **`3.B.4`** | `[3.B.4][Impl] 落地 FG-IDX-04 双节点 Reorg、truncate 滞留闭环、重启、SIGKILL 与 reset-data 套件（10 点）` | `3.B.0` | • `test_cases/indexer_v2/test_indexer_reorg_and_lifecycle.py` | **10 点**：`IDX-OUT-02`, `IDX-OUT-32`, `IDX-ST-01`~`04`, `IDX-ST-06`~`09` | **L1 (9) + L2 (1)** | L1 ≤ 35s；L2 含 `SIGKILL` ≤ 45s | 补齐 RocksDB Indexer 对称回滚（对标 `test_rich_indexer_rollback.py`）并锁定 `FIND-IDX-09` `truncate` 滞留闭环 |
| **`3.B.5`** | `[3.B.5][Impl] 落地 FG-IDX-05 大 outputs_data、千 output 满块、65535B args 与 2 MiB 尺度极值套件（10 点）` | `3.B.0` | • `test_cases/indexer_v2/test_indexer_scale_and_limits.py` | **10 点**：`IDX-SC-01`~`10` | **L1 (7) + L2 (3)** | L1 ≤ 30s；L2 含裁剪与百笔池压 ≤ 65s | 锁定 `FIND-IDX-08`（65535B `Desc` 漏查）、1000 SQL 批次边界、2 MiB 请求体上限与 Batch 限流 |
| **`3.B.6`** | `[3.B.6][Impl] 落地 FG-IDX-06 运行期配置、request_limit/timeout_limit、index_tx_pool 与 WS/TCP 套件（11 点）` | `3.B.0` | • `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py` | **11 点**：`IDX-IN-26`, `IDX-ST-10`, `IDX-ST-11`, `IDX-ST-13`, `IDX-CFG-01`~`06`, `IDX-CFG-15` | **L1 (9) + L2 (2)** | L1 ≤ 25s；L2 ≤ 35s | 锁定 `FIND-IDX-11`（`remove`/`clear` 脏隐藏）、`FIND-IDX-12`（禁用 `-32601`）与 `timeout_limit=0` 双后端差异 |
| **`3.B.7`** | `[3.B.7][Impl] 落地 FG-IDX-07 自定义过滤器、init_tip_hash、路径、RocksDB 参数与 SQLite/PG 配置矩阵（9 点）` | `3.B.0` | • `test_cases/indexer_v2/test_indexer_filters_and_db_config.py` | **9 点**：`IDX-CFG-07`~`14`, `IDX-CFG-16` | **L1 (3) + L2 (6)** | L1 ≤ 18s；L2 ≤ 40s | 锁定 `FIND-IDX-13`（`cell_filter` 无 `type` 缺陷、PG 默认端口 `8532`、`search_limit` 无效）并兼容 PG 条件执行 |
| **`3.B.8`** | `[3.B.8][Impl] 域 3 存量重型夹具清理（解绑 get_cluster_indexer 与修复 3 处 try/except 误绿）与全量 L0/L1/L2 验收` | `3.B.1`~`3.B.7` 全部合入 | • `test_cases/rpc/node_fixture.py`（按需解绑）<br>• `test_cases/rpc/test_get_cells.py`<br>• `test_cases/rpc/test_get_cells_capacity.py`<br>• `test_cases/rpc/test_get_transactions.py`<br>• `test_cases/rpc/test_rich_indexer_prefix_boundary.py`<br>• `test_cases/config/test_request_limit.py` | 全量 **104 / 104** 原子点反标核验（`check_test_design_matrix.py --strict`）与耗时对比报告 | `L0` + `L1` + `L2` | L0 ≤ 30s；L1 ≤ 110s；L2 ≤ 185s | **修复 `FIND-IDX-15`**：彻底移除 4 个 RPC 文件对 1,100 块 `get_cluster_indexer` 的依赖，修复 3 处 `try/except` 缺 `pytest.fail` 误绿 Bug，保留 `test_rich_indexer_{rollback,mixed_inputs,state_regressions}.py` 专项回归 |

### 5.3 域 3 实现阶段 DoD 统一门禁

每个 `3.B.*` 小 PR 合并前除满足 [`leaf-issue-template.md`](../leaf-issue-template.md) 模板 B 的 DoD 外，必须通过以下 4 条域级硬门禁：
1. **原子点反标 100% 可机检**：每条 pytest 用例必须使用 `@pytest.mark.atomic_ids("IDX-...")` 显式反标覆盖的原子点 ID，`3.B.8` 收口时实跑 `python3 scripts/check_test_design_matrix.py --strict` 达到 **`104 / 104 (100.0%)`**、`0 errors`、`0 warnings`。
2. **代码规范零违规**：所有新增 `framework/` 与 `test_cases/indexer_v2/` 代码通过 `.pylintrc`（含 `max-args=5`、`max-line-length=100`），严禁裸 `time.sleep()` 盲等（一律使用 deadline 条件轮询 `wait_for_indexer`）。
3. **已知缺陷隔离标定**：针对 `FIND-IDX-02`/`04`/`05`/`07`/`08`/`10`/`11`/`13` 等真实源码缺陷的现状锁定用例，必须显式打 `@pytest.mark.known_ckb_bug("FIND-IDX-XX")` 并在 docstring 注明对应 CKB 源码行号与上游修复后的预期断言。
4. **真节点实跑证据（`prove-it-works`）**：PR 正文必须贴出真实本地 `pytest`（L0/L1/L2）命令、退出码、通过数、执行耗时与 `ckb --version` 输出（零本机路径硬编码）。

---

## 6. Domain 3 实测验收与 `explain-the-number` 耗时基线对比

> **验收归属**：`gpBlockchain/ckb-py-integration-test#88`（`[3.B.8][Impl]`，合入 `rewrite/blackbox-v2`）
> **实测 CKB 节点版本**：`ckb 0.210.0 (2488774-dirty 2026-11-05)`（经 `CKB_BIN_PATH` 环境变量注入，零本机路径硬编码）

### 6.1 `104 / 104 (100.0%)` 原子点闭环与夹具双射核验

执行 `python3 scripts/check_test_design_matrix.py --strict`（`exit 0`），结果如下：

- `decisions.tsv` 结构校验通过（6 列 TAB 分隔、无空时间戳）；
- 域 3 `IDX-*` 原子点定义与反标覆盖精确闭合：**`104 / 104 (100.0%)`**，**`0 errors`**、**`0 warnings`**；
- 7 个可执行套件文件与第 4.2 节蓝图保持 100% 唯一主归属双射：`test_indexer_params_and_protocol.py`（31）+ `test_indexer_filters_and_parity.py`（26）+ `test_indexer_pagination_and_cursor.py`（7）+ `test_indexer_reorg_and_lifecycle.py`（10）+ `test_indexer_scale_and_limits.py`（10）+ `test_indexer_runtime_config_and_pool.py`（11）+ `test_indexer_filters_and_db_config.py`（9）= **104**；
- 三级分层与第 4.3 节完全一致：**L0 `62 / 104 (59.6%)`** → **L0+L1 `92 / 104 (88.5%)`**（+30）→ **L0+L1+L2 `104 / 104 (100.0%)`**（+12）；
- 代码质量门禁：`black --check` 17/17 零差异；`pylint --rcfile=.pylintrc --disable=bad-plugin-value` 在 `test_cases/indexer_v2/`、`framework/indexer_asserter.py`、`framework/helper/indexer_builder.py` 与全部 6 个改动存量文件均达 **`10.00/10`**（0 errors）。

### 6.2 分级真节点实跑与全仓回归验收基线

| 验收套件 / 门禁 | 实跑 pytest 命令（均注入 `CKB_BIN_PATH`） | 用例通过数 | 覆盖原子点（占比） | 实测耗时 | 第 5.2 节预算 | 结论 |
| --- | --- | :---: | :---: | :---: | :---: | :-: |
| **L0 Smoke 门禁** | `pytest -m "domain_indexer and l0_smoke" -v --durations=15 test_cases/indexer_v2/` | **103 passed**（90 deselected） | **62 / 104**（59.6%） | **45.64s** | ≤ 30s（见 §6.3 归因） | 通过 |
| **L0 + L1 Core 门禁** | `pytest -m "domain_indexer and (l0_smoke or l1_core)" -v --durations=15 test_cases/indexer_v2/` | **169 passed**（24 deselected） | **92 / 104**（88.5%） | **347.14s**（5m47s） | ≤ 110s（见 §6.3 归因） | 通过 |
| **全量 L0 + L1 + L2** | `pytest -v --durations=15 test_cases/indexer_v2/` | **193 passed**（0 skipped, 0 xfailed） | **104 / 104**（100.0%） | **389.85s**（6m29s） | ≤ 185s（见 §6.3 归因） | 通过 |
| **解绑后 4 个存量 RPC 文件** | `pytest -v --durations=15 test_cases/rpc/test_get_cells.py test_cases/rpc/test_get_cells_capacity.py test_cases/rpc/test_get_transactions.py test_cases/rpc/test_rich_indexer_prefix_boundary.py` | **4 passed**（0 skipped） | 存量双后端回归 + 修复 `FIND-IDX-15` | **17.29s** | ≤ 30s | 达标 |
| **瘦身后配置存量文件** | `pytest -v --durations=0 test_cases/config/test_request_limit.py` | **1 passed** | `request_limit=10` 回归 | **1.86s** | ≤ 10s | 达标 |
| **域 3 底座 Foundation 套件** | `pytest -v --durations=10 test_cases/framework/test_indexer_foundation.py` | **31 passed** | 底座单测 + 双后端冒烟 | **14.90s** | ≤ 25s | 达标 |
| **域 1 `node_fixture.py` 兼容收集** | `pytest --collect-only -q test_cases/rpc/test_generate_epochs.py test_cases/rpc/test_get_consensus.py test_cases/rpc/test_get_deployments_info.py` | **3 collected**（0 errors） | 域 1 零破坏兼容 | **0.11s** | — | 零破坏 |

### 6.3 `explain-the-number`：实测耗时构成与预算偏差透明拆解

全量 **193 项**用例（0 SKIP、0 XFAIL，零裸 `time.sleep` 盲等）实测 **389.85s**（L0 **45.64s**、L0+L1 **347.14s**），较早期第 5.2 节估算偏高，全部可由 `--durations=15` 精确归因：

| 耗时分段 | 代表用例（全量 `--durations=15` 实测） | 实测耗时 | 占全量比重 | 根因说明（`explain-the-number`） |
| --- | --- | :---: | :---: | --- |
| **1. 极限尺度与 1,000 块裁剪窗口（`FG-IDX-05`）** | `test_idx_sc_07_rocksdb_prune_window_1000_blocks_vs_rich_indexer`（**36.17s**）、`test_idx_sc_03_high_tx_index_full_block_intra_block_chain_spend_and_reorg`（**28.01s**）、`test_idx_sc_02_thousand_outputs_full_block_cross_batch_and_reorg`（**25.82s**）、`test_idx_sc_09_index_tx_pool_100_pending_txs_dead_cells_stress`（**7.46s**） | **97.46s** | **25.0%** | 真实挖满 1,000+ 块跨 RocksDB `prune_interval=1_000` / `keep_num=100` 裁剪窗口、单块 1,050 outputs 跨 SQLite `BATCH_SIZE_THRESHOLD=1000` 批量写入并执行双节点 Reorg、以及 100 笔 pending tx `dead_cells` SQL 压力，属物理链上构造耗时 |
| **2. 双后端对称 Reorg / Truncate / 重启生命周期（`FG-IDX-04`）** | `test_filtered_blocks_single_consecutive_and_mixed_rollback[rich_indexer]`（**8.88s**）、`[indexer]`（**8.58s**）、`test_graceful_sigterm_restart_preserves_reorg_state_and_incremental_sync[rich_indexer]`（**7.76s**）及 `controlled_reorg` / `truncate` / `mid_pagination_reorg` / `SIGKILL` / `reset-data` 双后端对称执行 | **~82s** | **~21.0%** | 每条破坏性状态机用例均以独立轻双节点对在 RocksDB `Indexer` 与 SQLite `RichIndexer` 两侧对称验证，杜绝跨用例状态污染 |
| **3. 隔离配置矩阵与 Pool Overlay（`FG-IDX-06` + `FG-IDX-07`）** | `test_index_tx_pool_false_vs_true_and_startup_catchup_gate[indexer]`（**7.33s**）/`[rich_indexer]`（**6.35s**）、`test_cell_filter_valid_rhai_mixed_inputs_and_invalid_syntax[indexer]`（**6.38s**）及 WS/TCP、`request_limit`/`timeout_limit`/`poll_interval`、CLI 互斥、Rhai `block_filter`/`init_tip_hash`/自定义路径/RocksDB 参数/PG 端口拒启 | **~154s** | **~39.5%** | 每次配置组合按需启动独立双后端轻节点（单次启停+同步 15 块约 2–7s），保障配置测试零串扰、零端口冲突、SQLite 文件锁严格隔离 |
| **4. L0 Smoke 3 模块夹具与 103 项协议/过滤/分页断言（`FG-IDX-01`..`03`）** | `params_and_protocol` setup（**10.82s**）、`pagination_and_cursor` setup（**9.35s**）、`all_ff_prefix_upper_bound` 隔离 setup（**7.64s**）、`filters_and_parity` setup（**6.54s**）；其余 103 项 RPC 断言合计 **~8.9s** | **45.64s**（L0 单独实测） | **~11.7%** | `indexer_golden_pair` 当前为 `scope="module"`，3 个 L0 文件各自冷启 1 对双后端黄金矩阵（~26.7s）+ `FIND-IDX-05` 独立防污染对（~7.64s）；实际 103 项断言仅耗时 **~8.9s**，后续如将只读黄金对提升至 `scope="session"` 可将 L0 直接压至 **< 20s** |

### 6.4 `subtract-before-you-add`：存量重型夹具瘦身实测对比与留存清单

#### （1）4 个存量 `get_cluster_indexer` RPC 文件与 `test_request_limit.py` 解绑前后实测对比

> **迁移前基线说明**：同本机同 `ckb 0.210.0` 下单次 `get_cluster_indexer`（2 节点 / 1,100 块）夹具实测耗时为 **62.96s**（setup 56.06s + teardown 6.90s，详见 [`tx-pool.md` §6.4](tx-pool.md)）；4 个文件串行复用该 `scope="module"` 夹具仅启停建链即需 **~251.8s**（8 节点 / 4,400 块），且因强依赖 `source/ckb-cli` 合约命令在无 `ckb-cli` 环境下 4/4 失败，并存在 3 处 `try/except` 缺 `pytest.fail` 静默误绿（`FIND-IDX-15`）。

| 存量文件 | 迁移前夹具与缺陷 | 迁移前规模 / 基线耗时 | 迁移后夹具（轻量 `indexer_light_node` + 纯 Python） | 迁移后实测耗时与状态 | 量化收益 |
| --- | --- | --- | --- | --- | --- |
| `test_cases/rpc/test_get_cells.py` | `get_cluster_indexer` + `ckb-cli` + `try/except` 缺 `pytest.fail` | 2 节点 / 1,100 块（仅夹具 ~62.96s） | 2 轻节点 / 15 块 + `pytest.raises` | **4.37s**（setup 4.11s + call 0.11s + teardown 0.15s，**1 passed**） | 块数 **`-98.6%`**、耗时 **`-93.1%`（14.4×）**、修复 `FIND-IDX-15` |
| `test_cases/rpc/test_get_cells_capacity.py` | `get_cluster_indexer` + `ckb-cli` + `try/except` 缺 `pytest.fail` | 2 节点 / 1,100 块（仅夹具 ~62.96s） | 2 轻节点 / 15 块 + `pytest.raises` | **5.39s**（setup 5.12s + call 0.12s + teardown 0.15s，**1 passed**） | 块数 **`-98.6%`**、耗时 **`-91.4%`（11.7×）**、修复 `FIND-IDX-15` |
| `test_cases/rpc/test_get_transactions.py` | `get_cluster_indexer` + `ckb-cli` + `try/except` 误绿 + 死函数 | 2 节点 / 1,100 块（仅夹具 ~62.96s） | 2 轻节点 / 15 块 + `pytest.raises` + 删死函数 | **5.53s**（setup 5.22s + call 0.15s + teardown 0.16s，**1 passed**） | 块数 **`-98.6%`**、耗时 **`-91.2%`（11.4×）**、修复 `FIND-IDX-15` |
| `test_cases/rpc/test_rich_indexer_prefix_boundary.py` | `get_cluster_indexer`（开 2 节点但仅查 RichIndexer）+ `ckb-cli` | 2 节点 / 1,100 块（仅夹具 ~62.96s） | **1** 轻 RichIndexer 节点 / 15 块 | **1.71s**（setup 1.57s + call 0.08s + teardown 0.06s，**1 passed**） | 节点 `-50%`、块数 **`-98.6%`**、耗时 **`-97.3%`（36.8×）** |
| **4 个 RPC 文件联合实跑** | **8 节点 / 4,400 块** + `ckb-cli` + 3 处误绿 | **~251.8s（4m12s）**（无 `ckb-cli` 0/4 通过） | **7 节点 / 60 块** + 纯 Python | **17.29s**（**4/4 全绿**） | **块数 -98.6% / 耗时 -93.1%（~14.6× 提速），零 `ckb-cli` 依赖** |
| `test_cases/config/test_request_limit.py` | 固定端口 8118/8119 + 100 块 + 二次启停 | 1 节点 / 100 块 / 2 次启停 | 1 轻节点 / 20 块 / 1 次启停 + 动态端口 | **1.86s**（setup 1.72s + teardown 0.06s，**1 passed**） | 块数 **`-80.0%`**、支持 `CKB_BIN_PATH` 与动态端口 |

#### （2）`node_fixture.py` 清理与存量专项文件留存裁定

- **`test_cases/rpc/node_fixture.py`**：全部 4 个域 3 文件解绑后，`get_cluster_indexer` 在全仓引用归零并已移除死代码；`get_cluster` 保持 100% 向后兼容，供尚未解绑的域 1 存量 3 文件（`test_generate_epochs.py`、`test_get_consensus.py`、`test_get_deployments_info.py`）无损使用（已通过 `pytest --collect-only` 3/3 零误差验证）。
- **存量专项回归留存**：`test_cases/rpc/test_rich_indexer_rollback.py`、`test_cases/rpc/test_rich_indexer_mixed_inputs.py`、`test_cases/rpc/test_rich_indexer_state_regressions.py` 按设计原样留存作为历史 PR 专项回归资产；域 3 PR / 发版 / 全量回归门禁统一以 `test_cases/indexer_v2/`（`104 / 104` 原子点）为准。
