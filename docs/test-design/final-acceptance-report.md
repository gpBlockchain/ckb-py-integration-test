# CKB Black-Box V2 集成测试体系最终验收报告（Phase Final `F.2`）

> **历史口径**：以下是 F.2 当时的记录。919/919 仅指 ID 集合交集，不证明辅助用例、每个参数分支或断言覆盖。当前对应关系以 [RPC 卡片的用例列及收集门禁](verify-ckb-py.md#case-links) 为准。

> **验收分支**：`gpBlockchain/ckb-py-integration-test` → `rewrite/blackbox-v2`
> **实测 CKB 版本**：`ckb 0.210.0 (2488774-dirty 2026-11-05)`
> **实测环境**：Python 3.12.7 / pytest 7.4.3 / Black 26.5.1 / Pylint 2.17.4
> **数据口径**：本报告所有用例数、覆盖率、耗时与缺陷台账 **100% 源自仓库机检资产与本轮真节点实跑日志**，零估算、零跳过（0 skipped / 0 xfailed / 0 failed）。

---

## 1. 项目总览与核心达标指标

`rewrite/blackbox-v2` 重构工程基于「**灰盒源码定真值 + 黑盒六维 CT 解剖法 + 黄金共享夹具双射合并 + L0/L1/L2 分级回归**」方法论（详见 [`methodology.md`](methodology.md) 与 [`inventory-and-domain-map.md`](inventory-and-domain-map.md)），围绕 **6 大共享状态域**（5 个 Layer 2 RPC 状态域 + 1 个 Layer 1 Config/CLI 生命周期域）完成全量重写与存量重型夹具解绑收口。

### 1.1 核心量化达标总表

| 验收维度 | 目标口径 | 最终实测达标值 | 验证入口 / 证据 |
| :--- | :--- | :--- | :--- |
| **共享状态域覆盖** | 5 RPC 域 + Layer 1 Config/CLI 域 | **6 / 6 域（100.0%）** | `chain_v2` / `tx_pool_v2` / `indexer_v2` / `net_v2` / `subscription_v2` / `config_v2` |
| **原子测试点覆盖** | 全部设计文档定义的原子测试点 | **919 / 919（100.0%）** | `make test-v2-matrix`（`--strict --require-full-coverage`，0 errors / 0 warnings） |
| **设计资产文档数** | 单卡分析卡 + 域总图 | **18 份**（12 份 `rpc/*.md` + 6 份 `domains/*.md`） | `scripts/check_test_design_matrix.py` 自动扫描核验 |
| **域级跨接口不变量** | `INV-*` 权威定义与零悬空引用 | **50 条（0 悬空）** | `INV-CHAIN-01..14`(14)、`INV-POOL-01..09`(9)、`INV-IDX-01..07`(7)、`INV-NET-01..07`(7)、`INV-SUB-01..06`(6)、`INV-CFG-01..07`(7) |
| **Layer 1 `ckb.toml` 配置键追溯** | 21 分组 / 125 项用户可配置键 | **125 / 125（100.0%）** | 115 现役键 + 10 遗留键全量闭环（[`domains/config_and_cli.md`](domains/config_and_cli.md)） |
| **Layer 2 JSON-RPC 接口清单与自动化覆盖** | 12 现役模块 71 注册项（去重 67 唯一方法名）+ 内置 `ping` | **清单 71+1 / 自动化 69+1**（唯一名 **65/67 + `ping`**） | 按域：规范链 30、交易池 17（含 `Pool` 9）、索引 8（4 唯一名：`Indexer` 4 + `RichIndexer` 4）、网络 10、订阅 2+`ping`、运维/调试/终端 4（`Debug` 3 + `Terminal` 1，已测 `update_main_logger`/`set_extra_logger`）；**2 项已知缺口**：`Debug.jemalloc_profiling_dump`（需 jemalloc profiling 编译特性）、`Terminal.get_overview`（TUI 聚合接口暂未纳入自动化） |
| **黄金共享夹具组** | 域级无损双射合并夹具组 | **31 个 `FG-*`** | 域 1(6) + 域 2(6) + 域 3(7) + 域 4(6) + 域 5(4) + 域 6(2) |
| **源码级真实发现台账** | 灰盒溯源实证缺陷与行为差异 | **82 条 `FIND-*`** | 62 条唯一 `FIND-*` 已通过 `@pytest.mark.known_ckb_bug(...)` 固化哨兵 |
| **静态质量门禁** | Black + Pylint + Diff 空白 + 脚本/YAML | **10.00 / 10（全绿）** | `black --check` 62/62 零改动、`pylint` **10.00/10**、`git diff --check` exit 0 |
| **真节点实测通过率** | V2 全量 + Foundation + 17 存量解绑文件 | **1,269 / 1,269（100.0%）** | 1,082 V2 业务用例 + 162 Foundation 用例 + 25 解绑存量用例，0 skip / 0 xfail / 0 fail |
| **决策账本完整性** | 6 列规范 TSV 记录全工程关键裁决 | **25 条记录（`phase-0` ~ `phase-f2`）** | [`decisions.tsv`](decisions.tsv) 通过 `--strict --require-full-coverage` 机检 |

### 1.2 跨仓架构边界清晰路由

- **本仓（`ckb-py-integration-test`）负责**：Layer 1 `ckb.toml` 全量配置矩阵、CKB CLI 子命令/启停/崩溃恢复/跨版本模板兼容，以及 Layer 2 JSON-RPC（HTTP / WebSocket / TCP 多传输、12 现役模块 71 注册项 / 67 唯一方法名 + `ping` 清单中 69/71 + `ping` 业务自动化与 2 项明确记录缺口、跨接口多视图不变量对账与多节点同步管控）。
- **Layer 3 底层 P2P 线协议清晰路由**：原始 Tentacle 帧注入、11 个 P2P 协议的 37 类底层消息状态机与畸形字节流对抗统一归属 Rust 原生验收仓 **`nervosnetwork/ckb-acceptance-tests`**，不在 Python 黑盒集成层重复建设脆弱模拟层（详见 [`decisions.tsv`](decisions.tsv) 第 5 条决策与 [`methodology.md`](methodology.md) 第 0.2 节）。

---

## 2. 六域全景明细与真实 CKB `0.210.0` 全量实测基线

### 2.1 六域架构、覆盖与实测耗时全景表

> **说明**：所有测试均针对本地真实 `ckb 0.210.0` 二进制串行执行（`PYTEST_ARGS="-o addopts="`），`pytest --collect-only` 统计六域合集为 **1,082** 项，逐域之和 `235 + 287 + 193 + 167 + 137 + 63 = 1,082`，零漏标（`not (l0_smoke or l1_core or l2_full)` 收集为 **0**）。

| 共享状态域 | 测试目录 | 原子点 | 夹具组 (`FG-*`) | 不变量 (`INV-*`) | `L0 Smoke` 用例 / 原子点 / 实测耗时 | `L0+L1 Core` 用例 / 原子点 / 实测耗时 | `Full (L0+L1+L2)` 用例 / 实测耗时 | 主要 PR 与 Codex `interrogate` 轮次 |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **域 1：Chain / Miner / Proof / DAO** | `test_cases/chain_v2/` | **300** | 6 | 14 | 177 / 179 (59.7%) / **22.74s** | 216 / 271 (90.3%) / **191.87s** | **235** / **306.52s** | 分析 #52–#55, #62；底座 #99；实现 #111, #120–#124；收口 #127；Codex 2 Blocker + 5 Major + 7 Minor |
| **域 2：TxPool 与拒绝域** | `test_cases/tx_pool_v2/` | **297** | 6 | 9 | 244 / 193 (65.0%) / **20.54s** | 273 / 267 (89.9%) / **81.58s** | **287** / **176.97s** | 分析 #22, #24–#27；底座 #37；实现 #38–#43；收口 #44；Codex 5 Major + 4 Minor |
| **域 3：Indexer & RichIndexer 双后端域** | `test_cases/indexer_v2/` | **104** | 7 | 7 | 103 / 62 (59.6%) / **28.56s** | 169 / 92 (88.5%) / **255.66s** | **193** / **347.04s** | 分析 #72；底座 #98；实现 #106–#108, #112–#113, #117, #119；收口 #125 |
| **域 4：Net RPC 与多节点同步管控域** | `test_cases/net_v2/` | **92** | 6 | 7 | 126 / 49 (53.3%) / **41.52s** | 156 / 81 (88.0%) / **199.42s** | **167** / **298.32s** | 分析 #79；底座 #100；实现 #102, #109–#110, #114–#115, #118；收口 #126；Codex 1 Blocker + 5 Major + 4 Minor |
| **域 5：Subscription WS/TCP 推送与通知域** | `test_cases/subscription_v2/` | **78** | 4 | 6 | 110 / 52 (66.7%) / **24.22s** | 133 / 74 (94.9%) / **84.80s** | **137** / **169.76s** | 分析 #71；底座 #97；实现 #101, #103–#105；收口 #116；Codex 8 Major + 5 Minor |
| **域 6：Layer 1 Config 125 键 & CLI 生命周期** | `test_cases/config_v2/` | **48** | 2 | 7 | 36 / 17 (35.4%) / **13.94s** | 59 / 44 (91.7%) / **84.72s** | **63** / **93.72s** | 分析 + 底座 + 实现 + 3 轮复跑验收 #130（125/125 键闭环） |
| **六域逐域串行合计** | `test_cases/*_v2/` | **919** | **31** | **50** | **796 / 552 (60.1%) / 151.52s** | **1,006 / 829 (90.2%) / 898.05s** | **1,082 / 1,392.33s** | **56 个前置已合入 PR**（阶段 0 共 4 个 `#21/#22/#23/#36` + 6 大域 52 个，截至 `#130`，按 `git first-parent` 历史统计）+ 本收口 PR（`Closes #129`） |
| **全仓单进程合集直跑（抗污染核验）** | `make test-v2-l0` / `make test-v2-l1` | **919** | **31** | **50** | **796 passed / 152.91s**（0 fail/skip） | **1,006 passed / 906.96s**（0 fail/skip） | CI 6 路并行理论估算 **~5m47s**（按最慢单域 347.04s 推算，尚未在 GitHub hosted runner 实测） | 单进程合跑与逐域之和用例 100% 吻合、耗时偏差 <1%、零跨域状态污染 |

> **L2 物理耗时拆解（Explain-the-Number）**：`Full` 较 `L0+L1` 新增的 ~494s 主要来自真实物理时钟与大尺度压力用例，非框架冗余等待——包括 `chain_v2` 6-in-1 Freezer 物理 60s 冻结周期（`62.32s`）、`tx_pool_v2` Freezer 冻结验证（`61.98s`）、`subscription_v2` WS ≥65s Keepalive 空闲断连验证（`67.33s`）、`indexer_v2` 1,000 块 prune 窗口与双后端千 output 满块重组、以及 `net_v2` 512 块同步延迟分位数与多节点 15s `GetHeaders` 限流冷却。

### 2.2 Foundation 框架与域底座套件实测明细（`make test-v2-foundation`）

| Foundation 测试文件 | 覆盖职责 | 实测用例数 | 独立实测耗时 | 最终状态 |
| :--- | :--- | :---: | :---: | :---: |
| `test_cases/rpc/test_framework_foundation.py` | 7 类边界池、`call_raw`/`call_full`、矩阵门禁（含新 `--require-full-coverage` 负测）、`light_dev_node` 安全与归档 | **36** | **15.98s** | 36 passed (0 skip) |
| `test_cases/framework/test_chain_foundation.py` | `chain_asserter` 14 不变量、`chain_builder` 与双节点分叉重组底座 | **28** | **12.50s** | 28 passed (0 skip) |
| `test_cases/framework/test_indexer_foundation.py` | `indexer_asserter`、双后端黄金矩阵构造器与三启动模式 | **31** | **13.25s** | 31 passed (0 skip) |
| `test_cases/framework/test_net_foundation.py` | `net_asserter` 7 不变量、v200/v210 模板与双节点对账/跨链自动封禁 | **17** | **13.60s** | 17 passed (0 skip) |
| `test_cases/framework/test_subscription_foundation.py` | `subscription_client`（WS/TCP 双工）、`subscription_asserter` 与零 FD 泄漏 | **50** | **7.10s** | 50 passed (0 skip) |
| **Foundation 合集直跑（`make test-v2-foundation`）** | 全部 5 份 Foundation 套件单进程联跑 | **162** | **60.87s** | **162 passed** (0 skip/xfail/fail) |

### 2.3 本轮全仓合跑捕获并修复的 3 项真实竞态 Flake

本轮按严苛标准对全仓合跑中偶现的 3 处失败逐一追踪日志、定位根因并做最小必要修复，修复后均 100% 复跑全绿且保持 Pylint `10.00/10`：

1. **`test_cases/framework/test_net_foundation.py`（跨链回环 Identify 双向封禁竞态）**：两节点在 `127.0.0.1` 并发交换 `IdentifyMessage` 时，若入站端 `alt_node` 早于出站端 `base_node` 完成网络 ID 校验，会立即封禁并关闭会话；当 `base_node` 执行 `ban_peer` 时会话已处于 `closed: true` 被移出 `PeerRegistry`，导致封禁仅落在 `alt_node` 而单查 `base_node` 超时。修复为轮询 `base_node` 与 `alt_node` 任一侧落库 `127.0.0.1/32` 且断言 `ban_reason` 含 `"not on the same network"`。
2. **`test_cases/framework/test_subscription_foundation.py`（Mock TCP Server 线程 FD 关闭时序竞态）**：`test_ws_server_close_zero_fd_leak_across_eight_cycles` 原先在 `with _mock_tcp_server(...)` 上下文**内部**统计 `/dev/fd`，第 8 轮客户端关闭瞬间服务端工作线程可能尚未退出 `with conn:`，产生 +1 FD 瞬态误报。修复为在 `with _mock_tcp_server(...)` 外侧（服务端 `thread.join()` 完成后）采集基线与结束 FD 数，完整保留零 FD 泄漏断言。
3. **`test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py`（`clear_tx_pool()` 触发 `block_assembler` 异步模板刷新竞态）**：`clear_tx_pool()` 同步清池后异步通知 `block_assembler` 重建模板，立即调用 `get_block_template()` 在高负载下偶发读到刷新前的旧模板。新增 `_wait_template_empty(client)` 轮询等待空模板生效（不削弱 `FIND-02` 在 `remove_transaction` 后的脏模板哨兵断言）。

---

## 3. 存量重型夹具解绑提速对比表（`make test-v2-legacy-decoupled`）

重构严格遵循 `subtract-before-you-add` 原则：在不破坏非目标域存量套件与历史专项回归的前提下，将 **17 个** 依赖重型 `get_cluster`（1,100 块/节点）、`source/ckb-cli` 外呼、固定端口或 333+s 盲等/爆 FD 的存量文件全部轻量化解绑至 `light_dev_node` / `indexer_light_node` 与纯 Python 构造器，并移除 3 个已被 `subscription_v2` 功能等价替代的旧 `replace_rpc` 慢/爆 FD/依赖 Python 3.13 已删除 `telnetlib` 的文件（`test_sub_telnet_with_websocket.py`、`test_telnet.py`、`test_websocket.py`）。

| 所属域 | 已解绑轻量化存量文件（共 17 个） | 解绑前重型基线 | 解绑后规模（`light_dev_node`） | 本轮实测结果与耗时 | 提速 / 压缩比 |
| :--- | :--- | :--- | :--- | :---: | :---: |
| **域 1 RPC（4 文件）** | `rpc/test_get_consensus.py`、`rpc/test_get_deployments_info.py`、`rpc/test_generate_epochs.py`、`rpc/test_transaction_proof_indices.py` | 13 节点 / 4,400 块（~330–375s） | 4 节点 / 60 块（纯 Python） | **5 passed / 9.10s** | **~36.3x–41.2x**（耗时 -97.2%~-97.6%） |
| **域 1 Feature（2 文件）** | `feature/test_generate_epochs.py`、`feature/test_get_live_cell.py` | 固定端口 + `ckb-cli` 外呼 | 轻量隔离节点 + 纯 Python | **4 passed / 16.45s** | 消除环境脆性与端口冲突 |
| **域 2 RPC（3 文件）** | `rpc/test_get_transaction.py`、`rpc/test_tx_pool_info.py`、`rpc/test_get_pool_tx_detail_info.py` | 10 节点 / 3,300 块（247.00s，缺 `ckb-cli` 4/6 失败） | 3 节点 / 45 块（纯 Python） | **6 passed / 5.87s** | **42.1x**（耗时 -97.6%，块数 -98.6%） |
| **域 3 RPC（4 文件）** | `rpc/test_get_cells.py`、`rpc/test_get_cells_capacity.py`、`rpc/test_get_transactions.py`、`rpc/test_rich_indexer_prefix_boundary.py` | 8 节点 / 4,400 块（~251.8s，含 3 处 `try/except` 误绿） | 7 节点 / 60 块（修复误绿） | **4 passed / 19.74s** | **~12.8x**（耗时 -92.2%，块数 -98.6%） |
| **域 3 Config（1 文件）** | `config/test_request_limit.py` | 100 块二次冷启 | 20 块单启 | **1 passed / 1.93s** | 预挖块数 -80.0% |
| **域 4 Net（2 文件）** | `config/test_listen_address.py`、`replace_rpc/test_4309.py` | 固定端口 + `curl` + 不可注入 `CKB_BIN_PATH` | 动态空闲端口 + `requests` | **2 passed / 3.59s** | 消除端口冲突与外部依赖 |
| **域 5 Sub（1 保留 + 3 删除）** | 瘦身 `replace_rpc/test_rpc.py`；删除 3 个旧 WS/Telnet 慢文件 | 400 块预挖 + 333+s 盲等 + 10k WS 爆 FD + `telnetlib` | 0 块单节点（并发收口至 `subscription_v2`） | **3 passed / 1.85s** | 消除 >333s 盲等与 Py3.13 断裂 |
| **11 个原 1,100 块 RPC 汇总** | 域 1(4) + 域 2(3) + 域 3(4) | **31 节点 / 12,100 块（~828.8–873.8s）** | **14 节点 / 165 块** | **15 passed / 34.71s** | **~23.9x–25.2x**（耗时 -95.8%~-96.0%，块数 -98.6%） |
| **全部 17 文件合跑** | `make test-v2-legacy-decoupled` | 历史串行需十余分钟且缺 `ckb-cli` 大面积失败 | 全部动态端口、`CKB_BIN_PATH` 透传 | **25 passed / 81.01s** | **100% 稳定绿灯（0 skip/fail）** |

---

## 4. 全仓 82 条源码级 CKB 真缺陷与行为差异台账总览（`FIND-*`）

灰盒源码核验共在 6 大域沉淀 **82 条**有精确 Rust 文件/行号佐证的真实缺陷、文档偏差与存量测试缺陷，其中 **62 条唯一 `FIND-*`** 已在 V2 测试代码中通过 `@pytest.mark.known_ckb_bug(...)` 锁定当前行为哨兵（上游一旦修复即可精准捕获并翻转断言），存量测试/框架自身缺陷（`FIND-15`/`16`、`FIND-CH-16`/`17`/`18`、`FIND-IDX-15`、`FIND-SUB-10`）则已全部在重构中直接修复。

### 4.1 六域 `FIND-*` 数量分布总览

| 共享状态域 | 编号范围 | 发现总数 | P0 高危数 | P1 重要数 | P2 差异数 | 详表出处 |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| **域 1（Chain）** | `FIND-CH-01` ~ `FIND-CH-18` | **18** | 7 | 9 | 2 | [`domains/chain.md`](domains/chain.md) 第 1.2 节 |
| **域 2（TxPool）** | `FIND-01` ~ `FIND-16` | **16** | 3 | 8 | 5 | [`domains/tx-pool.md`](domains/tx-pool.md) 第 1.2 节 |
| **域 3（Indexer）** | `FIND-IDX-01` ~ `FIND-IDX-15` | **15** | 3 | 10 | 2 | [`domains/indexer.md`](domains/indexer.md) 第 1.2 节 |
| **域 4（Net）** | `FIND-NET-01` ~ `FIND-NET-14` | **14** | 2 | 6 | 6 | [`domains/net.md`](domains/net.md) 第 1.2 节 |
| **域 5（Subscription）** | `FIND-SUB-01` ~ `FIND-SUB-10` | **10** | 3 | 5 | 2 | [`domains/subscription.md`](domains/subscription.md) 第 1.2 节 |
| **域 6（Config/CLI）** | `FIND-CFG-01` ~ `FIND-CFG-09` | **9** | 1 | 3 | 5 | [`domains/config_and_cli.md`](domains/config_and_cli.md) 第 1.2 节 |
| **全仓总计** | **6 域全量** | **82** | **19** | **41** | **22** | **62 条已挂 `@pytest.mark.known_ckb_bug`** |

### 4.2 高危 P0 / 典型 P1 真实 CKB 缺陷哨兵清单（已固化 `@pytest.mark.known_ckb_bug`）

| 哨兵 ID | 级别 | 真实缺陷 / 风险简述 | 源码根因定位 | 固化测试文件（`@pytest.mark.known_ckb_bug`） |
| :--- | :---: | :--- | :--- | :--- |
| **`FIND-01`** | **P0** | `is_well_known_script` 误用 `packed::Bytes::as_slice()`（含 4B 长度头）做 `starts_with`，致内置脚本识别失效 | `rpc/src/module/pool.rs:912-919` | `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py` |
| **`FIND-02`** | **P0** | `remove_transaction` 未通知 `block_assembler`，`get_block_template` 持续返回已删交易脏缓存 | `tx-pool/src/process.rs:445-460` | `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py`、`test_cases/chain_v2/test_chain_lifecycle_and_reconcile.py` |
| **`FIND-03`** | **P0** | Axum 迁移后 `rpc.max_request_body_size`（默认 10 MiB）未挂载 `DefaultBodyLimit`，HTTP 实际硬限 2 MiB | `rpc/src/server.rs:52-154,165` | `test_cases/tx_pool_v2/test_pool_scale_and_limits.py`、`test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py` |
| **`FIND-04`** | **P1** | `readd_detached_tx` 跳过 `non_contextual_verify`，经重组回池的 >512 KB 交易可绕过池体上限 | `tx-pool/src/process.rs:885-922` | `test_cases/tx_pool_v2/test_pool_scale_and_limits.py` |
| **`FIND-05`** | **P1** | `remove_entry_and_descendants` 先删 `links` 再删节点，遗留存活祖先脏 `EvictKey` 权重 | `tx-pool/src/component/pool_map.rs:260-273` | `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py` |
| **`FIND-CH-01`** | **P0** | `ChainStore::get_packed_block` 漏接 `freezer()` 回读，冷缓存下查询已冻结块静默返回 `null` | `store/src/store.rs:498-543` | `test_cases/chain_v2/test_chain_destructive_and_sentinels.py` |
| **`FIND-CH-02`** | **P0** | `get_cellbase` 等读接口漏查 Freezer，调用 `get_block_economic_state` 触发 Rust **Panic** | `store/src/store.rs:469-477` | `test_cases/chain_v2/test_chain_destructive_and_sentinels.py` |
| **`FIND-CH-03`** | **P0** | 0.211.0 上侧链写入、跨 Epoch 重组和跨 epoch `truncate` 不再污染 `COLUMN_EPOCH`：侧链 epoch 头不改写主链索引，重组或 `truncate` 卸下的未来 epoch 查不到，`get_epoch_by_number` 返回 `null` | `chain/src/verify.rs:326-328,867-907` | `test_cases/chain_v2/test_chain_reorg_and_truncate.py` |
| **`FIND-CH-04`** | **P0** | `truncate` 误遍历空 `fork.attached_blocks()` 残留已截断块且导致 Indexer 停滞于旧高度 | `chain/src/verify.rs:886-888` | `test_cases/chain_v2/test_chain_reorg_and_truncate.py` |
| **`FIND-CH-05`** | **P0** | `get_block_template` 的 `bytes_limit` / `proposals_limit` / `max_version` 三参数在源码中被模式匹配静默丢弃 | `tx-pool/src/service.rs:809-813` | `test_cases/chain_v2/test_chain_params_and_protocol.py` |
| **`FIND-CH-06`** | **P0** | `calculate_dao_field` 对不存在 `parent_hash` 等输入调 `.expect()` 引发节点线程 **Panic** | `rpc/src/module/test.rs:722-760` | `test_cases/chain_v2/test_chain_destructive_and_sentinels.py` |
| **`FIND-CH-07`** | **P0** | `process_block_without_verify` 遇孤块时 RPC 永久阻塞且验证失败仍对外广播块 | `rpc/src/module/test.rs:612-626` | `test_cases/chain_v2/test_chain_destructive_and_sentinels.py` |
| **`FIND-IDX-04`** | **P0** | `RichIndexer` `get_transactions(grouped=false)` 每页重置 `count=0` 未累加游标 `offset`，单笔多匹配交易陷入分页死循环 | `util/rich-indexer/.../get_transactions.rs:66-94` | `test_cases/indexer_v2/test_indexer_pagination_and_cursor.py` |
| **`FIND-IDX-07`** | **P0** | RocksDB `Indexer` `get_cells_capacity` 对 `script_len_range` 误写闭区间 `>`，与 `get_cells` (`>=`) 矛盾 | `util/indexer/src/service.rs:303,780` | `test_cases/indexer_v2/test_indexer_filters_and_parity.py`、`test_cases/indexer_v2/test_indexer_params_and_protocol.py` |
| **`FIND-IDX-09`** | **P0** | `IndexerSyncService` 在 `truncate` 回退后停滞于旧高度并持续服务幽灵 Cell，直至新链超过 `old_tip` | `util/indexer-sync/src/lib.rs:150-182` | `test_cases/indexer_v2/test_indexer_reorg_and_lifecycle.py` |
| **`FIND-NET-01`** | **P0** | `set_ban("insert")` 跨层双加 `now_ms`，导致相对封禁时长实际延长约 57 年（2×当前时间戳） | `rpc/src/module/net.rs:706-720`、`network.rs:1425-1431` | `test_cases/net_v2/test_net_lifecycle_and_sync.py`、`test_cases/net_v2/test_net_params_and_protocol.py` |
| **`FIND-NET-05`** | **P0** | `set_network_active(false)` 不断开既有 peer，停网期 `add_node` 新建连接永驻 `sync_state: null` | `network/src/network.rs:1592-1594` | `test_cases/net_v2/test_net_lifecycle_and_sync.py` |
| **`FIND-SUB-01`** | **P0** | `ServiceBuilder::enable_subscription` 漏调 `update_disabled_methods`，禁用模块后报 `-32601` 而非 `-4` | `rpc/src/service_builder.rs:253-263` | `test_cases/subscription_v2/test_sub_config_and_keepalive.py` |
| **`FIND-SUB-02`** | **P0** | HTTP POST 调 `subscribe` 与 `unsubscribe` 校验次序相反（先判 `session` 返 `-32601` vs 先 parse 返 `-32602`） | `jsonrpc-utils 0.6.0/src/pub_sub.rs:156,201-206` | `test_cases/subscription_v2/test_sub_protocol_and_session.py` |
| **`FIND-SUB-03`** | **P0** | 597 KB 满块经双重 JSON 转义出站超 2 MiB（实测 2,172,126 B），`LinesCodec::encode` 不拦截致下游 TCP 帧溢出 | `rpc/src/server.rs:165,182-188` | `test_cases/subscription_v2/test_sub_reorg_scale_and_backpressure.py` |
| **`FIND-CFG-01`** | **P1** | `ckb init --import-spec -` 误调 `base64_engine.encode` 而非 `decode`，破坏 stdin 导入链规格 | `ckb-bin/src/subcommand/init.rs:532-541` | `test_cases/config_v2/test_cli_lifecycle_and_compat.py` |
| **`FIND-CFG-06`** | **P0** | `ckb run` 在 `chain_spec_hash` / `GenesisMismatch` 失败退出路径未触发 `StopHandler` 导致进程死锁挂起 | `ckb-bin/src/lib.rs:180-198` | `test_cases/config_v2/test_cli_lifecycle_and_compat.py` |
| **`FIND-CFG-09`** | **P1** | `ckb import` 首行截断 JSON 直接 `expect()` Panic（101），异链全量导入拒收后主循环无限等待挂起 | `util/instrument/src/import.rs:94,174,219-227` | `test_cases/config_v2/test_cli_lifecycle_and_compat.py` |

> 其余 59 条 `FIND-*`（含 `FIND-06..14`、`FIND-CH-08..15`、`FIND-IDX-01..03/05/06/08/10..14`、`FIND-NET-02..04/06..14`、`FIND-SUB-04..09`、`FIND-CFG-02..05/07/08` 及全部已修复的存量测试/框架缺陷）均可在上表对应的 6 份 `docs/test-design/domains/*.md` 第 1.2 节查阅完整源码行号与验证用例映射。

---

## 5. 分级 CI 与本地复现手册

### 5.1 矩阵门禁强化（`--require-full-coverage`）

`scripts/check_test_design_matrix.py` 在 100% 保持既有 `--strict` 向后兼容的基础上，新增 **`--require-full-coverage`** 门禁开关：

- 仅传 `--strict`：沿用原契约，对悬空 ID、重复定义、统计数不一致和 `decisions.tsv` 格式错误报错，允许阶段性未达 100% 覆盖的中间提交。
- 同时传 `--strict --require-full-coverage`（`make test-v2-matrix` 与 CI 默认门禁）：**若 `docs/test-design/decisions.tsv` 缺失、定义原子点为 0、或存在任意 1 个未覆盖原子点（`uncovered_ids > 0`），立即输出明细并返回 `exit 1`**，彻底堵住误删唯一覆盖标记仍绿灯的 CI 盲区。

### 5.2 本地统一运行入口（`Makefile` & `scripts/run_blackbox_v2.sh`）

所有原有 `Makefile` 目标（`prepare`、`test`、`develop_test`、`clean`、`docs`）、`test.sh` 与历史 `.github/workflows/*.yml` 均保持 100% 原样向后兼容。新体系提供如下统一入口：

```bash
# 1. 静态门禁（无需 CKB 二进制，~50s）
make test-v2-matrix                    # 919/919 全覆盖 + 18 文档 + 50 INV + decisions.tsv 机检
make test-v2-lint                      # Black --check (62 文件) + Pylint 10.00/10 门禁

# 2. 指定真实 CKB 二进制后运行分层真节点回归
export CKB_BIN_PATH=/path/to/ckb

make test-v2-foundation                # 5 份 Foundation 底座套件（162 用例，~61s）
make test-v2-l0                        # 全仓 6 域 L0 Smoke 快速门禁（796 用例 / 552 原子点，~2.5m）
make test-v2-l1                        # 全仓 6 域 L0+L1 Core 回归（1,006 用例 / 829 原子点，~15m）
make test-v2-l2                        # 全仓 6 域 Full 回归（1,082 用例 / 919 原子点，~23m）
make test-v2-legacy-decoupled          # 全部 17 个已解绑轻量化存量套件（25 用例，~81s）
make test-v2-all                       # 串行全链路：matrix -> lint -> foundation -> l2 -> legacy-decoupled

# 3. 按单域定向执行（支持 chain_v2 / tx_pool_v2 / indexer_v2 / net_v2 / subscription_v2 / config_v2）
bash scripts/run_blackbox_v2.sh l0 chain_v2
bash scripts/run_blackbox_v2.sh l1 indexer_v2
bash scripts/run_blackbox_v2.sh l2 config_v2

# 4. 透传额外 pytest 参数（例如跳过 HTML 报告或按关键字过滤）
PYTEST_ARGS="-o addopts= -k test_cfg_out_01" bash scripts/run_blackbox_v2.sh l0 config_v2
```

### 5.3 GitHub Actions 分级工作流（`.github/workflows/blackbox-v2-tiered.yml`）

- **触发范围与 GitHub Actions 激活前提（`#135` 策略定稿）**：
  - `push` / `pull_request`（限定 `branches: ["rewrite/blackbox-v2"]`）：合入 `rewrite/blackbox-v2` 即刻生效，**仅执行快检门禁**（`static-gates`、`foundation`、`l0-smoke`、`legacy-decoupled`）；
  - `workflow_dispatch`（无 `schedule` 自动定时触发；支持选择 `tier`：`l0` / `l1` / `l2` / `all` 以及经正则校验的 `ckb_version`，默认 `v0.211.0`）：按 GitHub Actions 平台规则，**仅当该工作流文件存在于仓库默认分支（或 `rewrite/blackbox-v2` 合入/切换为默认分支后）才会出现在手动触发 UI 中**。
- **分层作业拓扑（下述 CI 并行墙钟均为按本机单域实测峰值推算的理论估算，尚未在 GitHub hosted runner 实测）**：
  1. `static-gates`（无二进制快检，固定版本 `black` + `pylint`）：`bash -n`、`yaml.safe_load`、`make test-v2-matrix`、`make test-v2-lint`。
  2. `foundation` + `l0-smoke`（6 域并行矩阵）+ `legacy-decoupled`：每次 `push` / `pull_request` 自动运行，理论估算并行墙钟约 **2–3 分钟** 完成 60.1% 原子点 + 全部底座 + 全部 17 存量解绑文件门禁。
  3. `l1-core`（6 域并行矩阵）与 `l2-full`（6 域并行矩阵）：**仅在手动 `workflow_dispatch`** 选择对应 `tier`（`l1` / `l2` / `all`）时运行，全量 1,082 用例 6 路并行理论估算墙钟约 **6 分钟**（按最慢单域 `indexer_v2` 347.04s 推算）；任意失败自动上传 `report/` 日志产物供排查。
