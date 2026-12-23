# CKB 全量 Config / RPC / P2P 资产清单与 5 大共享状态域地图

> **所属 Issue**：`gpBlockchain/ckb-py-integration-test#6`（Parent: `#4` / Epic: `#3`）  
> **文档定位**：`rewrite/blackbox-v2` 黑盒测试体系重写工程的**全量资产单一真相源（Single Source of Truth）**，为 5 大共享状态域（`#8`、`#16`、`#17`、`#18`、`#19`）与横切收口（`#20`）提供精确源码口径、跨仓边界与耗时压缩基线。  
> **核验方式**：全部 RPC 方法、配置项与 P2P 协议均直接提取自冻结基线源码并经脚本交叉核对，无凭记忆补全项；存量覆盖与耗时热点均扫描自本仓库当前工作区真实代码。

---

## 1. 基线与总览统计表

### 1.1 冻结基线

| 基线维度 | 仓库 / 分支 | 精确 Commit SHA | 版本 / 说明 |
| --- | --- | --- | --- |
| **CKB 源码基线** | `nervosnetwork/ckb` (`develop`) | `81a97850650efb68620ae9796b52d5b3c56fd60a` | `v0.211.0` 开发主干（Alert RPC 与 P2P Alert 协议已移除，Relay 升级为 `RelayV3`，新增 `Terminal` 模块与 `block_assembler.notify_auth_token`） |
| **测试仓基线** | `gpBlockchain/ckb-py-integration-test` (`rewrite/blackbox-v2`) | `64c34a248d2e5559f2cd06260df44e1ee9725efb` | 本次盘点与存量热点审计对应的本地工作区基线 |

### 1.2 全量资产量化盘点卡片

| 资产层面 | 核心指标 | 精确数量 | 细分口径与源码依据 |
| --- | --- | :---: | --- |
| **Layer 2: JSON-RPC** | `rpc.modules` 枚举项 / 现役模块数 | **13 / 12** | `util/app-config/src/configs/rpc.rs` 定义 13 个 `Module` 变体；`Module::Alert` 已废弃移除并忽略，现役模块为 `rpc/src/module/` 下 12 个模块 |
| **Layer 2: JSON-RPC** | 模块注册方法总数（含废弃/实验/调试/测试） | **71** | 对应 70 个 `#[rpc]` 宏属性（`SubscriptionRpc::subscribe` 同时注册 `subscribe` 与 `unsubscribe` 2 个方法）；含 **2** 个 `#[deprecated]`、**3** 个 `Experiment`、**3** 个 `Debug`、**1** 个 `Terminal`、**8** 个 `IntegrationTest`；`Indexer`/`RichIndexer` 同名 4 方法去重后为 **67** 个模块方法名，另 `rpc/src/service_builder.rs:L308` 无条件内置 1 个心跳方法 `ping`（共 **68** 个唯一 JSON-RPC 方法名） |
| **Layer 1: `ckb.toml`** | 配置分组（Section / Subtable）总数 | **21（19 现役 + 2 遗留）** | 顶层 `(root)` + 14 个现役顶层 Section + 4 个现役嵌套子表（`[network.sync.header_map]`、`[network.proxy]`、`[network.onion]`、`[indexer_v2.rich_indexer]`）+ 2 个遗留兼容占位 Section（`[indexer]`、`[alert_signature]`）；不含独立文件 `ckb-miner.toml`（单列附注） |
| **Layer 1: `ckb.toml`** | 用户可配置项总数 | **125（115 现役 + 10 遗留）** | 核验自 `util/app-config/src/legacy/mod.rs`、`app_config.rs`、`configs/*.rs`、`sentry_config.rs`、`util/logger-config/src/lib.rs`、`util/metrics-config/src/lib.rs` 与 `resource/ckb.toml`（已排除 `#[serde(skip)]` 内部运行期字段） |
| **Layer 3: P2P 协议** | 现役 Tentacle P2P 协议 / 核心消息类型数 | **11 / 37** | `network/src/protocols/support_protocols.rs` 定义 11 个现役协议（原 `Alert` 已移除）；36 个 Molecule union/table 消息 + 1 个 `DisconnectMessage` 文本帧（`Feeler` 无消息载荷）。**注：Layer 3 底层 P2P 帧/消息级测试归属 Rust 仓 `ckb-acceptance-tests`，本仓标记 Out-of-Scope** |
| **存量测试资产** | `test_cases/` 文件数与用例函数数 | **119 测试文件 / 346 用例函数** | `test_cases/` 下共 **132** 个 `.py` 文件（119 个 `test_*.py` 测试文件 + 13 个辅助/fixture/包初始化文件），分布于 25 个一级子目录；`def test_*` 共 **346** 个（含 5 处 `@pytest.mark.parametrize`）；`framework/` 下共 **24** 个 `.py` 模块 |

### 1.3 五大共享状态域总览与跨层边界图

```mermaid
flowchart LR
    subgraph L1["Layer 1: Config & Lifecycle (ckb.toml 115 现役项)"]
        CFG["各域关联配置随域测试<br/>剩余横切配置由 #20 收口"]
    end

    subgraph L2["Layer 2: 本仓 5 大共享状态域 (ckb-py-integration-test)"]
        D1["域 1: 规范链与区块域 (#16)<br/>30 RPCs (Chain/Stats/Miner/Exp/Test)"]
        D2["域 2: 交易池与拒绝域 (#8 试点)<br/>17 RPCs (Pool/Chain/Exp/Test)"]
        D3["域 3: UTXO / Indexer / RichIndexer (#17)<br/>8 RPCs (4 方法 × 2 后端)"]
        D4["域 4: Net RPC 与多节点同步管控 (#18)<br/>10 RPCs (Net + 多节点黑盒拓扑)"]
        D5["域 5: 实时订阅域 (#19)<br/>2 RPCs (WS/TCP, 6 Topics)"]
        OPS["运维调试域 (#20 收口)<br/>4 RPCs (Debug/Terminal) + ping"]
    end

    subgraph L3["Layer 3: 底层 P2P 协议栈 (跨仓 Out-of-Scope)"]
        P2P["11 个 Tentacle 协议 / 37 类消息<br/>归属 Rust 仓 ckb-acceptance-tests"]
    end

    CFG --> D1
    CFG --> D2
    CFG --> D3
    CFG --> D4
    CFG --> D5
    CFG --> OPS

    D2 -- "submit_block / generate_block 打包上链" --> D1
    D1 -- "Reorg / truncate 触发池重算与回滚" --> D2
    D1 -- "新块/回滚驱动索引同步" --> D3
    D2 -- "index_tx_pool 驱动未确认池索引" --> D3
    D1 -- "new_tip_header / new_tip_block" --> D5
    D2 -- "new/proposed/rejected_transaction" --> D5
    D4 -. "Net RPC 管控与多节点黑盒观测<br/>(不发底层 P2P 原始帧)" .-> P2P
```

---

## 2. 全量 RPC 接口清单与 5 大共享状态域归属地图

> **读法说明**：
> - **读写属性**：`Mutator`（变更链/池/网络/进程状态）、`View`（纯只读查询）、`Precheck`（模拟执行或预校验，不落池/不落链）、`Stream`（双工订阅流，仅 WS/TCP 可用）。
> - **存量覆盖粗评**：区分为 **「实质断言」**（存量测试明确校验该 RPC 契约、字段或错误分支）、**「仅作工具调用」**（仅在 setup/helper 中顺带调用以造块/查询高度/连节点，未测契约边界）与 **「未覆盖」**（全仓 `test_cases/` 零引用）。
> - **状态域编号**：域 1（`#16` 规范链与区块域）、域 2（`#8` 交易池与拒绝域）、域 3（`#17` UTXO / Indexer / RichIndexer 域）、域 4（`#18` Net RPC 与多节点同步管控域）、域 5（`#19` 实时订阅域）、运维调试（`#20` Phase Final 横切收口）。

### 2.1 全量 RPC 接口明细表（71 个模块注册方法 + 1 个内置 `ping`）

| # | RPC 方法名 | 所属 RPC 模块 (`rpc.modules`) | 源码位置 | 读写属性 | 归属共享状态域 | 本仓库存量覆盖粗评（`test_cases/` 精确引用） | 优先级 | 父 Issue |
| :-: | --- | --- | --- | :---: | --- | --- | :---: | :---: |
| 1 | `get_block` | `Chain` | `rpc/src/module/chain.rs:L182` | `View` | 域 1 规范链 | 弱覆盖（7 文件多作数据提取，无 verbosity/with_cycles 边界）：`test_cases/ckb_cli/test_support_ckbrpc_106_111.py`、`test_cases/feature/test_alert_removal.py`、`test_cases/rpc/test_transaction_proof_indices.py`、`test_cases/poc/test_dao_low_byte_header_dep_index.py` | P0 | `#16` |
| 2 | `get_block_by_number` | `Chain` | `rpc/src/module/chain.rs:L316` | `View` | 域 1 规范链 | 部分覆盖（14 文件，含 `test_cases/replace_rpc/test_rpc.py`、`test_cases/ckb_cli/test_ckbcli_rpc_114.py`、`test_cases/config/test_rpc_batch_limit.py`；缺 verbosity=0/2 与 with_cycles 组合） | P0 | `#16` |
| 3 | `get_header` | `Chain` | `rpc/src/module/chain.rs:L395` | `View` | 域 1 规范链 | 仅作工具调用（1 文件）：`test_cases/tx_pool_refactor/test_21_dao_pre_script_verification.py` | P0 | `#16` |
| 4 | `get_header_by_number` | `Chain` | `rpc/src/module/chain.rs:L476` | `View` | 域 1 规范链 | **未覆盖** | P0 | `#16` |
| 5 | `get_block_filter` | `Chain` | `rpc/src/module/chain.rs:L530` | `View` | 域 1 规范链 | **未覆盖** | P1 | `#16` |
| 6 | `get_transaction` | `Chain` | `rpc/src/module/chain.rs:L656` | `View` | 域 2 交易池（跨读域 1） | 实质断言（36 文件，核心：`test_cases/rpc/test_get_transaction.py`、`test_cases/feature/test_get_transaction.py`、`test_cases/tx_pool_refactor/test_04_tx_query.py`；缺 `verbosity`/`only_committed` 全矩阵与六维边界） | P0 | `#8` (`#10`) |
| 7 | `get_block_hash` | `Chain` | `rpc/src/module/chain.rs:L704` | `View` | 域 1 规范链 | 仅作工具调用（7 文件）：`test_cases/feature/test_alert_removal.py`、`test_cases/light_client/test_freezer_get_blocks_proof.py`、`test_cases/rpc/test_get_transaction.py`、`test_cases/v209/test_5280_header_sync_eta_log.py` | P0 | `#16` |
| 8 | `get_tip_header` | `Chain` | `rpc/src/module/chain.rs:L770` | `View` | 域 1 规范链 | 仅作工具调用（14 文件，无 `verbosity=0` 边界）：`test_cases/feature/test_alert_removal.py`、`test_cases/rpc/test_rich_indexer_rollback.py`、`test_cases/rpc/test_rich_indexer_state_regressions.py` | P0 | `#16` |
| 9 | `get_live_cell` | `Chain` | `rpc/src/module/chain.rs:L838` | `View` | 域 1 规范链（跨读域 2） | 实质断言（3 文件）：`test_cases/feature/test_get_live_cell.py`（覆盖 `include_tx_pool`）、`test_cases/rpc/test_rich_indexer_rollback.py`、`test_cases/tx_pool_refactor/test_04_tx_query.py` | P0 | `#16` |
| 10 | `get_tip_block_number` | `Chain` | `rpc/src/module/chain.rs:L873` | `View` | 域 1 规范链 | 高频工具调用（43 文件，几乎所有套间均依赖，缺参数异常边界） | P0 | `#16` |
| 11 | `get_current_epoch` | `Chain` | `rpc/src/module/chain.rs:L909` | `View` | 域 1 规范链 | 实质断言（7 文件）：`test_cases/rpc/test_generate_epochs.py`、`test_cases/feature/test_generate_epochs.py`、`test_cases/ckb2023/test_02_after_hardfork.py` | P1 | `#16` |
| 12 | `get_epoch_by_number` | `Chain` | `rpc/src/module/chain.rs:L955` | `View` | 域 1 规范链 | **未覆盖** | P1 | `#16` |
| 13 | `get_block_economic_state` | `Chain` | `rpc/src/module/chain.rs:L1019` | `View` | 域 1 规范链 | 仅作工具调用（1 文件）：`test_cases/poc/test_dao_low_byte_header_dep_index.py` | P1 | `#16` |
| 14 | `get_transaction_proof` | `Chain` | `rpc/src/module/chain.rs:L1060` | `View` | 域 1 规范链 | 实质断言（1 文件）：`test_cases/rpc/test_transaction_proof_indices.py` | P1 | `#16` |
| 15 | `verify_transaction_proof` | `Chain` | `rpc/src/module/chain.rs:L1106` | `View` | 域 1 规范链 | 实质断言（1 文件）：`test_cases/rpc/test_transaction_proof_indices.py` | P1 | `#16` |
| 16 | `get_transaction_and_witness_proof` | `Chain` | `rpc/src/module/chain.rs:L1152` | `View` | 域 1 规范链 | 实质断言（2 文件）：`test_cases/rpc/test_transaction_proof_indices.py`、`test_cases/ckb_cli/test_support_ckbrpc_106_111.py` | P1 | `#16` |
| 17 | `verify_transaction_and_witness_proof` | `Chain` | `rpc/src/module/chain.rs:L1203` | `View` | 域 1 规范链 | 实质断言（2 文件）：`test_cases/rpc/test_transaction_proof_indices.py`、`test_cases/ckb_cli/test_support_ckbrpc_106_111.py` | P1 | `#16` |
| 18 | `get_fork_block` | `Chain` | `rpc/src/module/chain.rs:L1317` | `View` | 域 1 规范链 | **未覆盖** | P1 | `#16` |
| 19 | `get_consensus` | `Chain` | `rpc/src/module/chain.rs:L1411` | `View` | 域 1 规范链 | 实质断言（12 文件）：`test_cases/rpc/test_get_consensus.py`、`test_cases/ckb2023/test_02_after_hardfork.py`、`test_cases/ckb2023/test_06_ckb_testnet.py`、`test_cases/ckb2023/test_08_ckb_mainnet.py` | P1 | `#16` |
| 20 | `get_block_median_time` | `Chain` | `rpc/src/module/chain.rs:L1451` | `View` | 域 1 规范链 | 弱覆盖（1 文件仅冒烟）：`test_cases/feature/test_alert_removal.py` | P1 | `#16` |
| 21 | `estimate_cycles` | `Chain` | `rpc/src/module/chain.rs:L1530` | `Precheck` | 域 2 交易池 | 实质断言（2 文件）：`test_cases/tx_pool_refactor/test_04_tx_query.py`、`test_cases/ckb_cli/test_support_ckbrpc_106_111.py` | P0 | `#8` (`#13`) |
| 22 | `get_fee_rate_statics` *(Deprecated since 0.109.0)* | `Chain` | `rpc/src/module/chain.rs:L1576` | `View` | 域 2 交易池 | 实质断言（1 文件）：`test_cases/get_fee_rate_statistics/test_get_fee_rate_statistics.py` | P1 | `#8` (`#13`) |
| 23 | `get_fee_rate_statistics` | `Chain` | `rpc/src/module/chain.rs:L1618` | `View` | 域 2 交易池 | 实质断言（1 文件）：`test_cases/get_fee_rate_statistics/test_5252_missing_tx_sizes.py` | P0 | `#8` (`#13`) |
| 24 | `send_transaction` | `Pool` | `rpc/src/module/pool.rs:L106` | `Mutator` | 域 2 交易池 | 实质断言（23 文件）：`test_cases/tx_pool_refactor/test_01..21`、`test_cases/feature/test_test_tx_pool_accept.py`、`test_cases/contracts/test_exceeded_maximum_cycles.py`（缺 Tx Size `512_000`/`512_001` 边界与 `outputs_validator` 全矩阵） | P0 | `#8` (`#11`) |
| 25 | `test_tx_pool_accept` | `Pool` | `rpc/src/module/pool.rs:L213` | `Precheck` | 域 2 交易池 | 实质断言（8 文件）：`test_cases/feature/test_test_tx_pool_accept.py`、`test_cases/tx_pool_refactor/test_21_dao_pre_script_verification.py`、`test_cases/memory/test_exec_memory_limit.py` | P0 | `#8` (`#13`) |
| 26 | `remove_transaction` | `Pool` | `rpc/src/module/pool.rs:L254` | `Mutator` | 域 2 交易池 | 实质断言（10 文件）：`test_cases/tx_pool_refactor/test_04_tx_query.py`、`test_cases/tx_pool_refactor/test_06_orphan_tx.py`、`test_cases/tx_pool_refactor/test_13_orphan_tx.py`、`test_cases/issue/test_4698.py` | P0 | `#8` (`#13`) |
| 27 | `tx_pool_info` | `Pool` | `rpc/src/module/pool.rs:L295` | `View` | 域 2 交易池 | 实质断言（20 文件）：`test_cases/rpc/test_tx_pool_info.py`、`test_cases/tx_pool_refactor/test_02..20`、`test_cases/ckb_cli/test_clean_verify_queue_byckbcli.py` | P0 | `#8` (`#12`) |
| 28 | `clear_tx_pool` | `Pool` | `rpc/src/module/pool.rs:L322` | `Mutator` | 域 2 交易池 | 实质断言+清场（20 文件）：`test_cases/tx_pool_refactor/test_01..21`、`test_cases/feature/test_test_tx_pool_accept.py`、`test_cases/issue/test_4698.py` | P0 | `#8` (`#13`) |
| 29 | `clear_tx_verify_queue` | `Pool` | `rpc/src/module/pool.rs:L349` | `Mutator` | 域 2 交易池 | 实质断言（5 文件）：`test_cases/ckb_cli/test_clean_verify_queue_byckbcli.py`、`test_cases/tx_pool_refactor/test_16..20` | P1 | `#8` (`#13`) |
| 30 | `get_raw_tx_pool` | `Pool` | `rpc/src/module/pool.rs:L394` | `View` | 域 2 交易池 | 实质断言（14 文件）：`test_cases/tx_pool_refactor/test_01_tx_replace_rule.py`、`test_cases/tx_pool_refactor/test_02_txs_lifecycle_chain.py`、`test_cases/tx_pool_refactor/test_03_tx_pool_limit.py`、`test_cases/tx_pool_refactor/test_04_tx_query.py` | P0 | `#8` (`#12`) |
| 31 | `get_pool_tx_detail_info` | `Pool` | `rpc/src/module/pool.rs:L440` | `View` | 域 2 交易池 | 实质断言（2 文件）：`test_cases/rpc/test_get_pool_tx_detail_info.py`、`test_cases/get_fee_rate_statistics/test_get_fee_rate_statistics.py` | P0 | `#8` (`#12`) |
| 32 | `tx_pool_ready` | `Pool` | `rpc/src/module/pool.rs:L467` | `View` | 域 2 交易池 | 弱覆盖（1 文件仅冒烟）：`test_cases/feature/test_alert_removal.py` | P1 | `#8` (`#13`) |
| 33 | `local_node_info` | `Net` | `rpc/src/module/net.rs:L81` | `View` | 域 4 Net 与同步管控 | 实质断言（8 文件）：`test_cases/config/test_listen_address.py`、`test_cases/ws/test_ws_port.py`、`test_cases/feature/test_alert_removal.py`、`test_cases/v208/test_5277_upgrade_tentacle.py`、`test_cases/v209/test_5168_5271_onion_liveness.py` | P0 | `#18` |
| 34 | `get_peers` | `Net` | `rpc/src/module/net.rs:L225` | `View` | 域 4 Net 与同步管控 | 实质断言（5 文件）：`test_cases/ws/test_ws_port.py`、`test_cases/feature/test_alert_removal.py`、`test_cases/node_compatible/test_v204_v209_v210_current_compatible.py`、`test_cases/rpc/test_rich_indexer_rollback.py` | P0 | `#18` |
| 35 | `get_banned_addresses` | `Net` | `rpc/src/module/net.rs:L259` | `View` | 域 4 Net 与同步管控 | 实质断言（2 文件）：`test_cases/v209/test_security_boundary_regressions.py`、`test_cases/issue/test_4702.py` | P0 | `#18` |
| 36 | `clear_banned_addresses` | `Net` | `rpc/src/module/net.rs:L286` | `Mutator` | 域 4 Net 与同步管控 | **未覆盖** | P1 | `#18` |
| 37 | `set_ban` | `Net` | `rpc/src/module/net.rs:L335` | `Mutator` | 域 4 Net 与同步管控 | 实质断言（1 文件）：`test_cases/v209/test_security_boundary_regressions.py`（仅测安全边界，缺 insert/delete/absolute/reason 全组合） | P0 | `#18` |
| 38 | `sync_state` | `Net` | `rpc/src/module/net.rs:L386` | `View` | 域 4 Net 与同步管控 | 实质断言（5 文件）：`test_cases/ckb_cli/test_sync_state_by_ckbcli.py`、`test_cases/replace_rpc/test_4309.py`、`test_cases/v208/test_5277_upgrade_tentacle.py`、`test_cases/v210/test_5309_5314_5324_regressions.py` | P0 | `#18` |
| 39 | `set_network_active` | `Net` | `rpc/src/module/net.rs:L419` | `Mutator` | 域 4 Net 与同步管控 | 仅作工具调用（4 文件用于断网构造分叉/孤儿）：`test_cases/rpc/test_rich_indexer_rollback.py`、`test_cases/rpc/test_rich_indexer_state_regressions.py`、`test_cases/tx_pool_refactor/test_08_many_tx.py`、`test_cases/light_client/test_diff_overflow.py` | P1 | `#18` |
| 40 | `add_node` | `Net` | `rpc/src/module/net.rs:L479` | `Mutator` | 域 4 Net 与同步管控 | 实质断言+工具调用（5 文件）：`test_cases/ws/test_ws_port.py`、`test_cases/v208/test_5277_upgrade_tentacle.py`、`test_cases/v209/test_5280_header_sync_eta_log.py`、`test_cases/v210/test_5309_5314_5324_regressions.py` | P0 | `#18` |
| 41 | `remove_node` | `Net` | `rpc/src/module/net.rs:L516` | `Mutator` | 域 4 Net 与同步管控 | 实质断言（2 文件）：`test_cases/ws/test_ws_port.py`、`test_cases/rpc/test_rich_indexer_rollback.py` | P1 | `#18` |
| 42 | `ping_peers` | `Net` | `rpc/src/module/net.rs:L543` | `Mutator` | 域 4 Net 与同步管控 | 实质断言（3 文件）：`test_cases/replace_rpc/test_rpc.py`、`test_cases/v208/test_5277_upgrade_tentacle.py`、`test_cases/v210/test_5309_5314_5324_regressions.py` | P1 | `#18` |
| 43 | `get_blockchain_info` | `Stats` | `rpc/src/module/stats.rs:L44` | `View` | 域 1 规范链 | 实质断言（3 文件）：`test_cases/feature/test_alert_removal.py`、`test_cases/node_compatible/test_v204_v209_v210_current_compatible.py`、`test_cases/v209/test_5280_header_sync_eta_log.py` | P0 | `#16` |
| 44 | `get_deployments_info` | `Stats` | `rpc/src/module/stats.rs:L89` | `View` | 域 1 规范链 | 实质断言（4 文件）：`test_cases/rpc/test_get_deployments_info.py`、`test_cases/soft_fork/test_devnet_soft_fork.py`、`test_cases/soft_fork/test_mainnet_soft_fork_successful.py`、`test_cases/ckb_cli/test_support_ckbrpc_106_111.py` | P1 | `#16` |
| 45 | `get_block_template` | `Miner` | `rpc/src/module/miner.rs:L136` | `View` | 域 1 规范链（跨读域 2） | 实质断言+造块工具（13 文件）：`test_cases/miner/test_01_miner_wrong_witness.py`、`test_cases/soft_fork/test_devnet_soft_fork.py`、`test_cases/tx_pool_refactor/test_01_tx_replace_rule.py`（缺 `bytes_limit`/`proposals_limit`/`max_version` 参数边界） | P0 | `#16` |
| 46 | `submit_block` | `Miner` | `rpc/src/module/miner.rs:L225` | `Mutator` | 域 1 规范链（级联域 2/3/4/5） | 实质断言+造块工具（6 文件）：`test_cases/miner/test_01_miner_wrong_witness.py`、`test_cases/tx_pool_refactor/test_02_txs_lifecycle_chain.py`、`test_cases/tx_pool_refactor/test_21_dao_pre_script_verification.py`（缺无效头/父块缺失/超限块体积 `597_000`/`597_001` 边界） | P0 | `#16` |
| 47 | `get_indexer_tip` *(Indexer)* | `Indexer` | `rpc/src/module/indexer.rs:L45` | `View` | 域 3 Indexer | 弱覆盖（1 文件）：`test_cases/ckb_cli/test_ckbcli_rpc_114.py` | P0 | `#17` |
| 48 | `get_cells` *(Indexer)* | `Indexer` | `rpc/src/module/indexer.rs:L396` | `View` | 域 3 Indexer | 实质断言（4 文件）：`test_cases/rpc/test_get_cells.py`、`test_cases/rpc/test_get_cells_capacity.py`、`test_cases/config/test_request_limit.py`、`test_cases/ckb_cli/test_ckbcli_rpc_114.py` | P0 | `#17` |
| 49 | `get_transactions` *(Indexer)* | `Indexer` | `rpc/src/module/indexer.rs:L812` | `View` | 域 3 Indexer | 实质断言（2 文件）：`test_cases/rpc/test_get_transactions.py`、`test_cases/ckb_cli/test_ckbcli_rpc_114.py` | P0 | `#17` |
| 50 | `get_cells_capacity` *(Indexer)* | `Indexer` | `rpc/src/module/indexer.rs:L879` | `View` | 域 3 Indexer | 实质断言（3 文件）：`test_cases/rpc/test_get_cells_capacity.py`、`test_cases/ckb_cli/test_ckbcli_rpc_114.py`、`test_cases/poc/test_dao_low_byte_header_dep_index.py` | P0 | `#17` |
| 51 | `get_indexer_tip` *(RichIndexer)* | `RichIndexer` | `rpc/src/module/rich_indexer.rs:L24` | `View` | 域 3 Indexer | 实质断言（3 文件）：`test_cases/rpc/test_rich_indexer_mixed_inputs.py`、`test_cases/rpc/test_rich_indexer_rollback.py`、`test_cases/rpc/test_rich_indexer_state_regressions.py` | P0 | `#17` |
| 52 | `get_cells` *(RichIndexer)* | `RichIndexer` | `rpc/src/module/rich_indexer.rs:L65` | `View` | 域 3 Indexer | 实质断言（4 文件）：`test_cases/rpc/test_rich_indexer_mixed_inputs.py`、`test_cases/rpc/test_rich_indexer_prefix_boundary.py`、`test_cases/rpc/test_rich_indexer_rollback.py`、`test_cases/rpc/test_rich_indexer_state_regressions.py` | P0 | `#17` |
| 53 | `get_transactions` *(RichIndexer)* | `RichIndexer` | `rpc/src/module/rich_indexer.rs:L116` | `View` | 域 3 Indexer | 实质断言（2 文件）：`test_cases/rpc/test_get_transactions.py`、`test_cases/rpc/test_rich_indexer_rollback.py` | P0 | `#17` |
| 54 | `get_cells_capacity` *(RichIndexer)* | `RichIndexer` | `rpc/src/module/rich_indexer.rs:L153` | `View` | 域 3 Indexer | 实质断言（3 文件）：`test_cases/rpc/test_get_cells_capacity.py`、`test_cases/rpc/test_rich_indexer_rollback.py`、`test_cases/rpc/test_rich_indexer_state_regressions.py` | P0 | `#17` |
| 55 | `subscribe` | `Subscription` | `rpc/src/module/subscription.rs:L189` | `Stream` | 域 5 实时订阅 | 实质断言（2 文件，覆及前 5 个 topic，**未测 `log` topic**）：`test_cases/replace_rpc/test_sub_telnet_with_websocket.py`、`test_cases/replace_rpc/test_telnet.py` | P0 | `#19` |
| 56 | `unsubscribe` | `Subscription` | `rpc/src/module/subscription.rs:L189` | `Stream` | 域 5 实时订阅 | 实质断言（1 文件，仅测 TCP 正常退订，缺 WS/重复退订/非法 ID）：`test_cases/replace_rpc/test_telnet.py` | P0 | `#19` |
| 57 | `dry_run_transaction` *(Deprecated since 0.105.1)* | `Experiment` | `rpc/src/module/experiment.rs:L103` | `Precheck` | 域 2 交易池 | 实质断言（1 文件，仅测基础调用）：`test_cases/replace_rpc/test_rpc.py`（缺 `enable_deprecated_rpc=false` 拒绝断言） | P2 | `#8` (`#13`) |
| 58 | `calculate_dao_maximum_withdraw` | `Experiment` | `rpc/src/module/experiment.rs:L160` | `View` | 域 1 规范链 | 实质断言（2 文件）：`test_cases/poc/test_dao_low_byte_header_dep_index.py`、`test_cases/tx_pool_refactor/test_21_dao_pre_script_verification.py` | P1 | `#16` |
| 59 | `estimate_fee_rate` | `Experiment` | `rpc/src/module/experiment.rs:L215` | `View` | 域 2 交易池 | 实质断言（1 文件）：`test_cases/tx_pool_refactor/test_15_fee_estimator_user_behavior.py` | P1 | `#8` (`#13`) |
| 60 | `jemalloc_profiling_dump` | `Debug` | `rpc/src/module/debug.rs:L19` | `Mutator` | 运维调试 | **未覆盖**（依赖 jemalloc profiling 编译特性） | P2 | `#20` |
| 61 | `update_main_logger` | `Debug` | `rpc/src/module/debug.rs:L22` | `Mutator` | 运维调试 | 仅作工具调用（1 文件）：`test_cases/tx_pool_refactor/test_18_unbounded_memory_growth.py` | P2 | `#20` |
| 62 | `set_extra_logger` | `Debug` | `rpc/src/module/debug.rs:L34` | `Mutator` | 运维调试 | **未覆盖** | P2 | `#20` |
| 63 | `get_overview` | `Terminal` | `rpc/src/module/terminal.rs:L427` | `View` | 运维调试 | **未覆盖**（TUI 聚合接口，支持 `refresh` 位掩码） | P2 | `#20` |
| 64 | `process_block_without_verify` | `IntegrationTest` | `rpc/src/module/test.rs:L111` | `Mutator` | 域 1 规范链 | **未覆盖** | P2 | `#16` |
| 65 | `truncate` | `IntegrationTest` | `rpc/src/module/test.rs:L144` | `Mutator` | 域 1 规范链（联动域 2） | 仅作工具调用（1 文件直接调用 + `framework/helper/miner.py` 封装）：`test_cases/v209/test_5280_header_sync_eta_log.py` | P1 | `#16` |
| 66 | `generate_block` | `IntegrationTest` | `rpc/src/module/test.rs:L173` | `Mutator` | 域 1 规范链 | 仅作工具调用（5 文件）：`test_cases/feature/test_alert_removal.py`、`test_cases/tx_pool_refactor/test_01_tx_replace_rule.py`、`test_cases/v209/test_5254_5262_vm_scheduler.py` | P1 | `#16` |
| 67 | `generate_epochs` | `IntegrationTest` | `rpc/src/module/test.rs:L225` | `Mutator` | 域 1 规范链 | 实质断言+工具调用（10 文件）：`test_cases/rpc/test_generate_epochs.py`、`test_cases/feature/test_generate_epochs.py`、`test_cases/light_client/test_freezer_get_blocks_proof.py` | P1 | `#16` |
| 68 | `notify_transaction` | `IntegrationTest` | `rpc/src/module/test.rs:L294` | `Mutator` | 域 2 交易池 | 实质断言（3 文件，模拟中继验签路径）：`test_cases/tx_pool_refactor/test_16_relayer_retry_after_full_verify_queue.py`、`test_cases/tx_pool_refactor/test_17_relay_backpressure_fail_fast.py`、`test_cases/v209/test_5254_5262_vm_scheduler.py` | P1 | `#8` (`#13`) |
| 69 | `generate_block_with_template` | `IntegrationTest` | `rpc/src/module/test.rs:L399` | `Mutator` | 域 1 规范链 | 仅作工具调用（2 文件）：`test_cases/rpc/test_rich_indexer_rollback.py`、`test_cases/v209/test_5280_header_sync_eta_log.py` | P2 | `#16` |
| 70 | `calculate_dao_field` | `IntegrationTest` | `rpc/src/module/test.rs:L502` | `View` | 域 1 规范链 | **未覆盖** | P2 | `#16` |
| 71 | `send_test_transaction` | `IntegrationTest` | `rpc/src/module/test.rs:L587` | `Mutator` | 域 2 交易池 | 实质断言（1 文件）：`test_cases/contracts/test_exceeded_maximum_cycles.py` | P1 | `#8` (`#13`) |

> **附注（无模块归属内置方法 + 已移除模块）**：
> - `ping`（`rpc/src/service_builder.rs:L308`，`View`，归属运维调试 `#20`，返回固定字符串 `"pong"`）：不属任何 `rpc.modules` 模块，随 RPC 服务器启动无条件挂载，存量 `test_cases/` **未覆盖**（建议在 `#20` 补 1 条 L0 冒烟断言）。
> - `Module::Alert`（`util/app-config/src/configs/rpc.rs:L15`）：源码明确注释 `Deprecated. The alert RPC module has been removed and this value is ignored.`，不再暴露任何 `send_alert` / `get_raw_alert` 方法；存量回归测试 `test_cases/feature/test_alert_removal.py` 已验证其移除行为。
> - `Subscription` Topic 核验（`util/jsonrpc-types/src/subscription.rs`）：源码共 6 个枚举值：`new_tip_header`、`new_tip_block`、`new_transaction`、`proposed_transaction`、`rejected_transaction`、`log`（注意 `log` topic 尚未被任何存量测试覆盖，需在 `#19` 补齐）。

### 2.2 按 5 大状态域汇总的接口数与推进排期表

| 状态域 | 对应父 Issue | 覆盖模块来源 | 注册方法数 | Mutator / Precheck / View / Stream | 存量零覆盖方法数 | 推进排期与定位 |
| --- | :---: | --- | :---: | :---: | :---: | --- |
| **域 2：交易池与拒绝域** | `#8` | `Pool`(9) + `Chain`(4) + `Experiment`(2) + `IntegrationTest`(2) | **17** | 6 / 3 / 8 / 0 | 0（但缺深度边界与状态机对账） | **Wave 1（首个端到端试点域，已展开 `#9`–`#15`）** |
| **域 1：规范链与区块域** | `#16` | `Chain`(19) + `Stats`(2) + `Miner`(2) + `Experiment`(1) + `IntegrationTest`(6) | **30** | 6 / 0 / 24 / 0 | 6（`get_header_by_number`、`get_block_filter`、`get_epoch_by_number`、`get_fork_block`、`process_block_without_verify`、`calculate_dao_field`） | **Wave 2（域 2 试点收口后按本清单动态拆分子 Issue）** |
| **域 3：UTXO / Indexer / RichIndexer 域** | `#17` | `Indexer`(4) + `RichIndexer`(4) | **8** | 0 / 0 / 8 / 0 | 0（缺多参 Pairwise、游标与 SQLite/PG 一致性对账） | **Wave 3（紧随域 1 之后展开，复用轻量链夹具）** |
| **域 4：Net RPC 与多节点同步管控域** | `#18` | `Net`(10) | **10** | 6 / 0 / 4 / 0 | 1（`clear_banned_addresses`） | **Wave 4（收敛为 Net RPC + 多节点拓扑管控；Layer 3 底层 P2P 引流至 Rust 仓）** |
| **域 5：实时订阅域** | `#19` | `Subscription`(2) | **2** | 0 / 0 / 0 / 2 | 0（但 `log` topic 与异常退订未覆盖） | **Wave 5（WS/TCP 6 Topic 强一致回查对账）** |
| **运维调试域（横切收口）** | `#20` | `Debug`(3) + `Terminal`(1) *(+内置 `ping`)* | **4** *(+1)* | 3 / 0 / 1 / 0 | 3（`jemalloc_profiling_dump`、`set_extra_logger`、`get_overview`）*(+`ping`)* | **Wave 6 / Phase Final（连同剩余 Config 与全仓 CI 验收收口）** |
| **总计** | — | **12 个现役 RPC 模块** | **71** *(+1)* | **21 / 3 / 45 / 2** | **10** *(+1)* | 严格核对：`17+30+8+10+2+4 = 71` |

---

## 3. 全量 `ckb.toml` 配置项清单（Layer 1 配置层底账）

> **核验说明**：
> - `ckb.toml` 经 `util/app-config/src/legacy/mod.rs` 中的 `legacy::CKBAppConfig`（带 `#[serde(deny_unknown_fields)]`）反序列化后再转换为 `app_config::CKBAppConfig`；标 `#[serde(skip)]` 的纯运行期字段（如 `bin_name`、`root_dir`、`logger.file`、`logger.log_dir`、`network.secret_key`、`network.sync.assume_valid_targets`、`network.sync.min_chain_work`、`block_assembler.binary_version`）**不可由用户配置**，不计入本表。
> - 默认值优先标明 **Rust 代码反序列化默认值**，若 `resource/ckb.toml` 模板给出不同初始值则以 `模板:` 显式注明。
> - 启停成本分三级：**低**（单节点秒级重启/CLI 校验即可）、**中**（需双节点/索引后端/脚本或外部进程配合）、**高**（需外部服务如 Tor/PostgreSQL/Prometheus/特定编译特性 `with_sentry` 或 `jemalloc`）。

### 3.1 顶层与基础运行配置（15 项现役：`root` 3 + `[chain]` 1 + `[logger]` 6 + `[sentry]` 3 + `[metrics]` 1 + `[memory_tracker]` 1）

| # | Section.Key | 类型与默认值（源码路径） | 归属 / 挂钩状态域 | 存量测试覆盖 | 测试难度与启停成本 |
| :-: | --- | --- | --- | --- | --- |
| 1 | `data_dir` | `PathBuf`；必填（模板 `"data"`，`util/app-config/src/app_config.rs:L39`） | `#20` Phase Final（生命周期） | 间接使用（`test_cases/v209/test_5168_5271_onion_liveness.py` 及框架默认） | 低（单节点冷启验证路径解析） |
| 2 | `ancient` | `PathBuf`；`#[serde(default)]` 空路径 -> 调整为 `data_dir/ancient`（`app_config.rs:L42`） | 域 1 `#16`（与 `store.freezer_enable` 联动） | 未测自定义路径 | 低（单节点 + freezer 开启） |
| 3 | `tmp_dir` | `Option<PathBuf>`；`None` -> 调整为 `data_dir/tmp`（`app_config.rs:L44`） | `#20` Phase Final | 未测 | 低（单节点启动目录校验） |
| 4 | `chain.spec` | `Resource`（`{ file = ... }` 或 `{ bundled = ... }`）；必填（模板 `{ file = "specs/dev.toml" }`，`app_config.rs:L117`） | 域 1 `#16` / `#20` | 间接覆盖（全仓 dev/testnet/mainnet spec 切换） | 低（单节点启动校验错误 spec） |
| 5 | `logger.filter` | `Option<String>`；`None`（模板 `"info"`，`util/logger-config/src/lib.rs:L26`） | 运维调试 `#20` | 已测（11 文件覆盖 `ckb_logger_filter`，如 `test_cases/tx_pool_refactor/test_18_unbounded_memory_growth.py`、`test_cases/v209/test_5280_header_sync_eta_log.py`） | 低（单节点查日志级别生效） |
| 6 | `logger.color` | `bool`；`!cfg!(windows)`（非 Win 为 `true`，`util/logger-config/src/lib.rs:L29`） | `#20` Phase Final | 弱覆盖（`test_cases/tx_pool_refactor/test_18_unbounded_memory_growth.py` 仅作配置透传） | 低（单节点查 stdout ANSI 转义） |
| 7 | `logger.log_to_file` | `bool`；`false`（模板 `true`，`util/logger-config/src/lib.rs:L38`） | `#20` Phase Final | 框架默认开启，未专项测 `false` 抑制写文件 | 低（单节点查 `data/logs/`） |
| 8 | `logger.log_to_stdout` | `bool`；`true`（`util/logger-config/src/lib.rs:L41`） | `#20` Phase Final | 未专项测 `false` | 低（单节点捕获 stdout） |
| 9 | `logger.emit_sentry_breadcrumbs` | `Option<bool>`；`None`（`util/logger-config/src/lib.rs:L47`） | `#20` Phase Final | 未测 | 高（依赖 `with_sentry` 编译特性） |
| 10 | `logger.extra` *(子项 `extra.<name>.filter`)* | `HashMap<String, ExtraLoggerConfig { filter: String }>`；空 Map（`util/logger-config/src/lib.rs:L50`） | 运维调试 `#20`（与 `set_extra_logger` RPC 联动） | 未测 | 低（单节点查额外日志文件） |
| 11 | `sentry.dsn` | `String`；`""`（`util/app-config/src/sentry_config.rs:L14`） | `#20` Phase Final | 未测 | 高（依赖 `with_sentry`；空值/非法值可测低成本启动） |
| 12 | `sentry.org_ident` | `Option<String>`；`None`（`sentry_config.rs:L15`） | `#20` Phase Final | 未测 | 高（依赖 `with_sentry`） |
| 13 | `sentry.org_contact` | `Option<String>`；`None`（`sentry_config.rs:L16`） | `#20` Phase Final | 未测 | 高（依赖 `with_sentry`） |
| 14 | `metrics.exporter` *(子项 `exporter.<name>.target = { type = "prometheus", listen_address }`)* | `HashMap<String, Exporter>`；空 Map（`util/metrics-config/src/lib.rs:L26`） | `#20` Phase Final | 未测 | 低（单节点开 Prometheus 端口 HTTP GET `/metrics`） |
| 15 | `memory_tracker.interval` | `u64`（秒）；`0`（禁用，模板注释 `600`，`util/app-config/src/configs/memory_tracker.rs:L8`） | `#20` Phase Final | 未测 | 中（需验证开启日志与 0 值禁用，受 jemalloc 特性影响） |

### 3.2 存储与数据库配置（11 项现役 + 1 项遗留：`[db]` 4 + `[store]` 7+1）

| # | Section.Key | 类型与默认值（源码路径） | 归属 / 挂钩状态域 | 存量测试覆盖 | 测试难度与启停成本 |
| :-: | --- | --- | --- | --- | --- |
| 16 | `db.path` | `PathBuf`；`""` -> 调整为 `data_dir/db`（`util/app-config/src/configs/db.rs:L12`） | `#20` Phase Final | 未专项测自定义路径 | 低（单节点验证 DB 生成目录） |
| 17 | `db.cache_size` | `Option<usize>`；`None`（源码注释 128MB，模板 `268435456` 即 256MB，`configs/db.rs:L15`） | `#20` Phase Final | 未测边界（如 `0`） | 低（单节点启停与基本读写） |
| 18 | `db.options` | `HashMap<String, String>`；空 Map（`configs/db.rs:L20`） | `#20` Phase Final | 未测 | 低（单节点传合法/非法 RocksDB option） |
| 19 | `db.options_file` | `Option<PathBuf>`；`None`（模板 `"default.db-options"`，`configs/db.rs:L25`） | `#20` Phase Final | 仅默认模板，未测缺失/损坏文件拒启 | 低（单节点启停负向校验） |
| 20 | `store.header_cache_size` | `usize`；`4096`（`util/app-config/src/legacy/store.rs:L35`） | 域 1 `#16` / `#20` | 未专项测极小值/0 | 低（单节点配置极小缓存后查 `get_header`） |
| 21 | `store.cell_data_cache_size` | `usize`；`128`（`legacy/store.rs:L36`） | 域 1 `#16` / `#20` | 未专项测 | 低（单节点查 `get_live_cell`） |
| 22 | `store.block_proposals_cache_size` | `usize`；`30`（`legacy/store.rs:L37`） | 域 1 `#16` / `#20` | 未专项测 | 低（单节点） |
| 23 | `store.block_tx_hashes_cache_size` | `usize`；`30`（`legacy/store.rs:L38`） | 域 1 `#16` / `#20` | 未专项测 | 低（单节点） |
| 24 | `store.block_uncles_cache_size` | `usize`；`30`（`legacy/store.rs:L39`） | 域 1 `#16` / `#20` | 仅辅助配置（`test_cases/light_client/test_freezer_get_blocks_proof.py`） | 低（单节点） |
| 25 | `store.block_extensions_cache_size` | `usize`；`30`（`legacy/store.rs:L19`） | 域 1 `#16` / `#20` | 仅辅助配置（`test_cases/light_client/test_freezer_get_blocks_proof.py`） | 低（单节点） |
| 26 | `store.freezer_enable` | `bool`；`false`（`legacy/store.rs:L23`） | 域 1 `#16` | 已测（`test_cases/light_client/test_freezer_get_blocks_proof.py`） | 中（需产足够多区块触发冻结归档） |
| L1 | `store.cellbase_cache_size` *(遗留兼容, deprecated 0.100.0)* | `Option<usize>`；`None`（`legacy/store.rs:L11`，解析后丢弃并告警） | `#20` Phase Final（向后兼容） | 未测 | 低（单节点启动验证告警不崩溃） |

### 3.3 网络与同步配置（35 项现役：`[network]` 23 + `[network.sync.header_map]` 3 + `[network.proxy]` 2 + `[network.onion]` 7）

| # | Section.Key | 类型与默认值（源码路径） | 归属 / 挂钩状态域 | 存量测试覆盖 | 测试难度与启停成本 |
| :-: | --- | --- | --- | --- | --- |
| 27 | `network.whitelist_only` | `bool`；`false`（`util/app-config/src/configs/network.rs:L25`） | 域 4 `#18` | 未测 | 中（双节点验证非白名单被拒） |
| 28 | `network.max_peers` | `u32`；必填（模板 `125`，`configs/network.rs:L29`） | 域 4 `#18` | 未专项测上限（如 `max_peers = 1`） | 中（3 节点验证连接上限与驱逐） |
| 29 | `network.max_outbound_peers` | `u32`；必填（模板 `8`，`configs/network.rs:L33`） | 域 4 `#18` | 未专项测 | 中（多节点验证出站连接配额） |
| 30 | `network.path` | `PathBuf`；`""` -> 调整为 `data_dir/network`（`configs/network.rs:L36`） | `#20` Phase Final | 未专项测 | 低（单节点查 `secret_key`/`peer_store` 落盘位置） |
| 31 | `network.dns_seeds` | `Vec<String>`；`[]`（`configs/network.rs:L39`） | `#20` Phase Final | 弱覆盖（`test_cases/feature/test_alert_removal.py` 置空） | 高（真实 DNS 种子受外网限制，本地仅测解析配置） |
| 32 | `network.discovery_local_address` | `bool`；`false`（dev 模板 `true`，`configs/network.rs:L42`） | 域 4 `#18` | 模板默认，未测 `false` 对比 | 中（双节点本地网发现验证） |
| 33 | `network.discovery_announce_check_interval_secs` | `Option<u64>`；`None`（`configs/network.rs:L45`） | 域 4 `#18` / `#20` | 未测 | 中（需定时触发观察日志/发现） |
| 34 | `network.ping_interval_secs` | `u64`；必填（模板 `120`，`configs/network.rs:L49`） | 域 4 `#18` | 未专项测短周期 | 中（双节点配短周期看 `get_peers` 延迟刷新） |
| 35 | `network.ping_timeout_secs` | `u64`；必填（模板 `1200`，`configs/network.rs:L53`） | 域 4 `#18` | 未测 | 中（需阻塞对端响应触发超时断开） |
| 36 | `network.connect_outbound_interval_secs` | `u64`；必填（模板 `15`，`configs/network.rs:L55`；`0` 禁用出站拨号服务） | 域 4 `#18` | 弱覆盖（`test_cases/feature/test_alert_removal.py` 设为低值） | 中（双节点验证 `0` 禁用与短周期自动重连） |
| 37 | `network.listen_addresses` | `Vec<Multiaddr>`；必填（模板 `["/ip4/0.0.0.0/tcp/8115"]`，`configs/network.rs:L57`） | 域 4 `#18` | 已测（`test_cases/config/test_listen_address.py`、`test_cases/ws/test_ws_port.py`） | 低（单节点校验 `local_node_info().addresses`） |
| 38 | `network.public_addresses` | `Vec<Multiaddr>`；`[]`（`configs/network.rs:L62`） | 域 4 `#18` | 未测 | 低（单节点查 `local_node_info` 公告地址） |
| 39 | `network.bootnodes` | `Vec<Multiaddr>`；必填（dev 模板 `[]`，`configs/network.rs:L66`） | 域 4 `#18` | 弱覆盖（`test_cases/feature/test_alert_removal.py` 置空，未测自动建连） | 中（双节点冷启验证自动发现连接） |
| 40 | `network.whitelist_peers` | `Vec<Multiaddr>`；`[]`（`configs/network.rs:L71`） | 域 4 `#18` | 未测 | 中（配合 `whitelist_only` 双节点验证） |
| 41 | `network.upnp` | `bool`；`false`（`configs/network.rs:L74`） | `#20` Phase Final | 未测 | 高（依赖局域网 IGD 路由器，CI 仅测配置加载容错） |
| 42 | `network.bootnode_mode` | `bool`；`false`（`configs/network.rs:L80`） | 域 4 `#18` / `#20` | 未测 | 中（需入站连接超限触发清理行为） |
| 43 | `network.support_protocols` | `Vec<SupportProtocol>`；默认全部 11 现役协议（含兼容废弃枚举 `Alert`，`configs/network.rs:L83`） | 域 4 `#18` | 已测（`test_cases/feature/test_alert_removal.py` 验证含 `Alert` 兼容加载、`test_cases/node_compatible/test_v204_v209_v210_current_compatible.py`） | 低（单/双节点查 `local_node_info().protocols` 与缺必选协议 `Sync`/`Identify` 行为） |
| 44 | `network.max_send_buffer` | `Option<usize>`；`None` -> 代码默认 `24 MiB`（`configs/network.rs:L85`） | `#20` Phase Final | 未测 | 低（单节点配置校验） |
| 45 | `network.reuse_port_on_linux` | `bool`；`true`（`configs/network.rs:L88`） | `#20` Phase Final | 未测 | 中（仅 Linux 生效） |
| 46 | `network.reuse_tcp_with_ws` | `bool`；`true`（`configs/network.rs:L91`） | 域 4 `#18` | 已测（`test_cases/config/test_listen_address.py`、`test_cases/ws/test_ws_port.py`） | 低（单节点查 `local_node_info` 是否同时暴露 `/tcp/...` 与 `/ws`） |
| 47 | `network.disable_block_relay_only_connection` | `bool`；`false`（`configs/network.rs:L94`） | 域 4 `#18` | 未测 | 中（双节点连接后观测协议集） |
| 48 | `network.channel_size` | `Option<usize>`；`None` -> 代码默认 `1024`（`configs/network.rs:L96`） | `#20` Phase Final | 未测 | 低（单节点启动校验） |
| 49 | `network.trusted_proxies` | `Vec<IpAddr>`；`[127.0.0.1, ::1]`（`configs/network.rs:L99`） | `#20` Phase Final | 未测 | 高（需 HAProxy PROXY protocol 代理接入） |
| 50 | `network.sync.header_map.primary_limit` | `Option<usize>`；`None`（`configs/network.rs:L196`） | 域 4 `#18` / `#20` | 未测 | 中（需大量区块头同步验证内存/落盘切换） |
| 51 | `network.sync.header_map.backend_close_threshold` | `Option<usize>`；`None`（`configs/network.rs:L198`） | 域 4 `#18` / `#20` | 未测 | 中（同上） |
| 52 | `network.sync.header_map.memory_limit` | `ByteUnit`；`256MB`（`configs/network.rs:L201`） | 域 4 `#18` / `#20` | 未测 | 低/中（单节点解析校验 + 多块同步） |
| 53 | `network.proxy.proxy_url` | `Option<String>`；`None`（`configs/network.rs:L120`） | `#20` Phase Final | 未测 | 高（需本地 mock SOCKS5 代理） |
| 54 | `network.proxy.proxy_random_auth` | `bool`；`true`（`configs/network.rs:L123`） | `#20` Phase Final | 未测 | 高（需本地 mock SOCKS5 代理断言鉴权头） |
| 55 | `network.onion.listen_on_onion` | `bool`；`false`（`configs/network.rs:L136`） | `#20` Phase Final | 已测（`test_cases/v209/test_5168_5271_onion_liveness.py` 使用 mock Tor controller） | 中（需 mock Tor ControlPort） |
| 56 | `network.onion.onion_server` | `Option<String>`；`None`（`configs/network.rs:L138`） | `#20` Phase Final | 已测（`test_cases/v209/test_5168_5271_onion_liveness.py`） | 中（同上） |
| 57 | `network.onion.p2p_listen_address` | `Option<String>`；`None`（`configs/network.rs:L142`） | `#20` Phase Final | 已测（`test_cases/v209/test_5168_5271_onion_liveness.py`） | 中（同上） |
| 58 | `network.onion.onion_private_key_path` | `Option<String>`；`None` -> `data/network/onion_private_key`（`configs/network.rs:L144`） | `#20` Phase Final | 已测（`test_cases/v209/test_5168_5271_onion_liveness.py`） | 中（同上） |
| 59 | `network.onion.tor_controller` | `String`；`"127.0.0.1:9051"`（`configs/network.rs:L147`） | `#20` Phase Final | 已测（`test_cases/v209/test_5168_5271_onion_liveness.py`） | 中（同上） |
| 60 | `network.onion.tor_password` | `Option<String>`；`None`（`configs/network.rs:L149`） | `#20` Phase Final | 未测带密码鉴权 | 中（mock Tor ControlPort 可覆盖） |
| 61 | `network.onion.onion_external_port` | `u16`；`8115`（`configs/network.rs:L154`） | `#20` Phase Final | 已测（`test_cases/v209/test_5168_5271_onion_liveness.py`） | 中（同上） |

### 3.4 RPC 服务配置（11 项现役：`[rpc]`）

| # | Section.Key | 类型与默认值（源码路径） | 归属 / 挂钩状态域 | 存量测试覆盖 | 测试难度与启停成本 |
| :-: | --- | --- | --- | --- | --- |
| 62 | `rpc.listen_address` | `String`；必填（模板 `"127.0.0.1:8114"`，`util/app-config/src/configs/rpc.rs:L28`） | 横切 / `#20` | 全仓默认使用，缺非法地址/端口占用负向测试 | 低（单节点） |
| 63 | `rpc.tcp_listen_address` | `Option<String>`；`None`（`configs/rpc.rs:L33`） | 域 5 `#19` | 已测（`test_cases/replace_rpc/test_telnet.py`、`test_sub_telnet_with_websocket.py`、`test_rpc.py`） | 低（单节点） |
| 64 | `rpc.ws_listen_address` | `Option<String>`；`None`（`configs/rpc.rs:L38`） | 域 5 `#19` | 已测（`test_cases/replace_rpc/test_websocket.py`、`test_sub_telnet_with_websocket.py`、`test_rpc.py`） | 低（单节点） |
| 65 | `rpc.max_request_body_size` | `usize`；必填（模板 `10485760` 即 10MiB，`configs/rpc.rs:L40`） | 横切 / 域 2 `#8` / `#20` | 仅作调大辅助（`test_cases/tx_pool_refactor/test_17..18`），缺精确 `N` / `N+1` 字节超限拦截断言 | 低（单节点发送边界大小 HTTP body） |
| 66 | `rpc.threads` | `Option<usize>`；`None`（`configs/rpc.rs:L42`） | `#20` Phase Final | 未测 | 低（单节点配置 `1`/大值启动） |
| 67 | `rpc.rpc_batch_limit` | `Option<usize>`；`None`（无限制，模板注释 `2000`，`configs/rpc.rs:L44`） | `#20` Phase Final | 已测（`test_cases/config/test_rpc_batch_limit.py` 测 10/11 边界） | 低（单节点） |
| 68 | `rpc.modules` | `Vec<Module>`；必填（模板 8 项，dev 9 项，integration 8 项，`configs/rpc.rs:L46`） | 横切（各域共享） | 部分覆盖（`test_cases/feature/test_alert_removal.py`、`test_cases/v209/test_683_ckb_cli_tui.py`；缺未启用模块统一返回 `-32601`/disabled error 矩阵） | 低（单节点） |
| 69 | `rpc.reject_ill_transactions` | `bool`；`false`（模板 `true`，`configs/rpc.rs:L49`） | 域 2 `#8` | 未专项测 `true`/`false` 对比 | 低（单节点构造畸形脚本交易对比） |
| 70 | `rpc.enable_deprecated_rpc` | `bool`；`false`（integration 模板 `true`，`configs/rpc.rs:L54`） | 域 2 `#8` / `#20` | 未专项测 `false` 禁用 `get_fee_rate_statics`/`dry_run_transaction` | 低（单节点双配置对比） |
| 71 | `rpc.extra_well_known_lock_scripts` | `Vec<Script>`；`[]`（`configs/rpc.rs:L57`） | 域 2 `#8`（与 `send_transaction(well_known_scripts_only)` 联动） | 未测 | 低（单节点配自定义 lock 后测默认校验器放行） |
| 72 | `rpc.extra_well_known_type_scripts` | `Vec<Script>`；`[]`（`configs/rpc.rs:L60`） | 域 2 `#8`（同上） | 未测 | 低（单节点配自定义 type 后测默认校验器放行） |

### 3.5 交易池、矿工组装与费率估算配置（22 项现役 + 5 项遗留：`[tx_pool]` 11+5 + `[block_assembler]` 10 + `[fee_estimator]` 1）

| # | Section.Key | 类型与默认值（源码路径） | 归属 / 挂钩状态域 | 存量测试覆盖 | 测试难度与启停成本 |
| :-: | --- | --- | --- | --- | --- |
| 73 | `tx_pool.max_tx_pool_size` | `usize`（字节）；`180_000_000`（`util/app-config/src/legacy/tx_pool.rs:L20`） | 域 2 `#8` | 已测（10 文件，核心 `test_cases/tx_pool_refactor/test_03_tx_pool_limit.py`、`test_12_send_tx_when_tx_pool_limit.py`、`test_19_stale_parent_ancestor_eviction.py`） | 低（单节点缩容即可触发驱逐） |
| 74 | `tx_pool.min_fee_rate` | `FeeRate`（shannons/KB）；`1_000`（`legacy/tx_pool.rs:L10`） | 域 2 `#8` | 已测（`test_cases/tx_pool_refactor/test_18..19`） | 低（单节点低费率拒收边界） |
| 75 | `tx_pool.min_rbf_rate` | `FeeRate`（shannons/KB）；`1_500`（`legacy/tx_pool.rs:L12`；`<= min_fee_rate` 禁用 RBF） | 域 2 `#8` | 已测（`test_cases/tx_pool_refactor/test_00_rbf_config.py`、`test_18`） | 低（单节点 RBF 开关与阶梯费率） |
| 76 | `tx_pool.max_tx_verify_cycles` | `Cycle`；`TWO_IN_TWO_OUT_CYCLES * 20`（模板 `70_000_000`，`legacy/tx_pool.rs:L14`） | 域 2 `#8` | 已测（`test_cases/tx_pool_refactor/test_20_verify_queue_regressions.py`） | 低（单节点调低上限验证 `ExceededMaximumCycles`） |
| 77 | `tx_pool.max_tx_verify_workers` | `usize`；`max(cpu_cores * 3 / 4, 1)`（`configs/tx_pool.rs:L47`） | 域 2 `#8` | 已测（4 文件：`test_cases/tx_pool_refactor/test_16..17,20`、`test_cases/v209/test_5254_5262_vm_scheduler.py`） | 低（单节点设 `1` 配合大交易测队列背压） |
| 78 | `tx_pool.max_ancestors_count` | `usize`；代码默认 `1_000` 且在 `From` 中强制取 `max(1_000, config)`（模板写 `25` 实际会被抬升至 `1_000`！`legacy/tx_pool.rs:L129`） | 域 2 `#8` | 弱覆盖（`test_cases/tx_pool_refactor/test_03_tx_pool_limit.py`、`test_19`；需重点补测 `max(1000, val)` 真实行为） | 中（需构造长依赖链交易） |
| 79 | `tx_pool.keep_rejected_tx_hashes_days` | `u8`（天）；`7`（`legacy/tx_pool.rs:L54`） | 域 2 `#8` | 未测 | 中（短 TTL 难加速，仅测 `0` 或配置边界） |
| 80 | `tx_pool.keep_rejected_tx_hashes_count` | `u64`；`10_000_000`（`legacy/tx_pool.rs:L58`） | 域 2 `#8` | 未测 | 低（设极小值如 `2` 后连发 3 笔拒收交易查 `get_transaction`） |
| 81 | `tx_pool.persisted_data` | `PathBuf`；`""` -> `data_dir/tx_pool/persisted_data`（`configs/tx_pool.rs:L119`） | 域 2 `#8` | 未专项测重启恢复池数据与自定义路径 | 低（单节点入池 -> 优雅重启 -> 查池恢复） |
| 82 | `tx_pool.recent_reject` | `PathBuf`；`""` -> `data_dir/tx_pool/recent_reject`（`configs/tx_pool.rs:L125`） | 域 2 `#8` | 未专项测重启保留拒绝记录与自定义路径 | 低（单节点拒收 -> 重启 -> 查 `get_transaction`） |
| 83 | `tx_pool.expiry_hours` | `u8`（小时）；`12`（`legacy/tx_pool.rs:L18`） | 域 2 `#8` | 未测 | 高（按小时计时，仅测配置解析或 `0` 边界） |
| L2 | `tx_pool.max_mem_size` *(遗留静默丢弃)* | `Option<usize>`；`None`（`legacy/tx_pool.rs:L28`） | `#20` Phase Final | 未测 | 低（旧配置兼容性加载） |
| L3 | `tx_pool.max_cycles` *(遗留静默丢弃)* | `Option<Cycle>`；`None`（`legacy/tx_pool.rs:L29`） | `#20` Phase Final | 未测 | 低（同上） |
| L4 | `tx_pool.max_verify_cache_size` *(遗留, deprecated 0.100.0)* | `Option<usize>`；`None`（`legacy/tx_pool.rs:L30`） | `#20` Phase Final | 未测 | 低（加载告警不崩溃） |
| L5 | `tx_pool.max_conflict_cache_size` *(遗留, deprecated 0.100.0)* | `Option<usize>`；`None`（`legacy/tx_pool.rs:L31`） | `#20` Phase Final | 未测 | 低（同上） |
| L6 | `tx_pool.max_committed_txs_hash_cache_size` *(遗留, deprecated 0.100.0)* | `Option<usize>`；`None`（`legacy/tx_pool.rs:L32`） | `#20` Phase Final | 未测 | 低（同上） |
| 84 | `block_assembler.code_hash` | `H256`；开启 section 时必填（`util/app-config/src/configs/tx_pool.rs:L57`） | 域 1 `#16`（与 `get_block_template` 联动） | 模板通用 + `test_cases/tx_pool_refactor/test_18_unbounded_memory_growth.py` | 低（单节点查 cellbase lock） |
| 85 | `block_assembler.args` | `JsonBytes`；开启 section 时必填（`configs/tx_pool.rs:L59`） | 域 1 `#16` | 同上 | 低（同上） |
| 86 | `block_assembler.message` | `JsonBytes`；开启 section 时必填（`configs/tx_pool.rs:L61`） | 域 1 `#16` | 已测（`test_cases/rpc/test_rich_indexer_rollback.py`、`test_cases/tx_pool_refactor/test_18`） | 低（单节点查 cellbase witness） |
| 87 | `block_assembler.hash_type` | `ScriptHashType`（`data`/`type`/`data1`/`data2`）；必填（`configs/tx_pool.rs:L63`） | 域 1 `#16` | 模板通用 + `test_18` | 低（单节点查 cellbase lock） |
| 88 | `block_assembler.use_binary_version_as_message_prefix` | `bool`；`true`（`configs/tx_pool.rs:L66`） | 域 1 `#16` / `#20` | 未测 `false` 对比 | 低（单节点查 cellbase witness 前缀） |
| 89 | `block_assembler.update_interval_millis` | `u64`（ms）；`800`（`configs/tx_pool.rs:L72`） | 域 1 `#16` / `#20` | 未测 | 低（单节点查模板刷新频率） |
| 90 | `block_assembler.notify` | `Vec<Url>`；`[]`（`configs/tx_pool.rs:L75`） | `#20` Phase Final | 已测（`test_cases/v209/test_5257_miner_notify_auth.py`） | 低（单节点 + 本地 HTTP 接收器） |
| 91 | `block_assembler.notify_scripts` | `Vec<String>`；`[]`（`configs/tx_pool.rs:L78`） | `#20` Phase Final | 未测 | 低（单节点 + 临时 shell 脚本落盘） |
| 92 | `block_assembler.notify_timeout_millis` | `u64`（ms）；`800`（`configs/tx_pool.rs:L81`） | `#20` Phase Final | 已测（`test_cases/v209/test_5257_miner_notify_auth.py`） | 低（本地慢响应 HTTP 验证超时） |
| 93 | `block_assembler.notify_auth_token` | `Option<String>`；`None`（若设置须非空且无首尾空白，否则节点拒启，`configs/tx_pool.rs:L92`） | `#20` Phase Final | 已测（`test_cases/v209/test_5257_miner_notify_auth.py`） | 低（单节点 + `ckb-miner` Bearer 鉴权与非法空白拒启） |
| 94 | `fee_estimator.algorithm` | `Option<Algorithm>`（`ConfirmationFraction` / `WeightUnitsFlow`）；`None`（`util/app-config/src/configs/fee_estimator.rs:L8`） | 域 2 `#8`（与 `estimate_fee_rate` 联动） | 已测（`test_cases/tx_pool_refactor/test_15_fee_estimator_user_behavior.py`） | 低（单节点切换两种算法对比） |

### 3.6 通知脚本、Indexer / RichIndexer 与遗留兼容占位配置（21 项现役 + 4 项遗留：`[notify]` 3+2 + `[indexer_v2]` 11 + `[indexer_v2.rich_indexer]` 7 + 2 遗留 Section）

| # | Section.Key | 类型与默认值（源码路径） | 归属 / 挂钩状态域 | 存量测试覆盖 | 测试难度与启停成本 |
| :-: | --- | --- | --- | --- | --- |
| 95 | `notify.new_block_notify_script` | `Option<String>`；`None`（`util/app-config/src/configs/notify.rs:L9`） | 域 1 `#16` / `#20` | 未测 | 低（单节点产块验证脚本收到 block_hash 参数） |
| 96 | `notify.notify_tx_timeout` | `Option<u64>`（ms，校验 `>= 100`）；`None`（`configs/notify.rs:L16`） | `#20` Phase Final | 未测（缺 `< 100` 拒启测试） | 低（单节点边界 `99` 拒启 / `100` 通过） |
| 97 | `notify.script_timeout` | `Option<u64>`（ms，校验 `>= 100`）；`None`（`configs/notify.rs:L28`） | `#20` Phase Final | 部分覆盖（`test_cases/feature/test_alert_removal.py`） | 低（单节点边界 `99` 拒启 + 超时脚本终止） |
| L7 | `notify.network_alert_notify_script` *(遗留忽略)* | `Option<String>`；`None`（`configs/notify.rs:L12`） | `#20` Phase Final | 已测（`test_cases/feature/test_alert_removal.py`） | 低（旧配置兼容加载） |
| L8 | `notify.notify_alert_timeout` *(遗留忽略, 仍校验 `>= 100`)* | `Option<u64>`；`None`（`configs/notify.rs:L24`） | `#20` Phase Final | 已测（`test_cases/feature/test_alert_removal.py`） | 低（旧配置兼容加载） |
| 98 | `indexer_v2.store` | `PathBuf`；`""` -> `data_dir/indexer/store`（`util/app-config/src/configs/indexer.rs:L13`） | 域 3 `#17` | 未专项测自定义路径 | 低（单节点启用 `Indexer`） |
| 99 | `indexer_v2.secondary_path` | `PathBuf`；`""` -> `data_dir/indexer/secondary_path`（`configs/indexer.rs:L16`） | 域 3 `#17` | 未专项测自定义路径 | 低（单节点启用 `Indexer`） |
| 100 | `indexer_v2.poll_interval` | `u64`（秒）；`2`（`configs/indexer.rs:L19`） | 域 3 `#17` | 未专项测 | 低（设 `1` 加速索引同步） |
| 101 | `indexer_v2.index_tx_pool` | `bool`；`false`（`configs/indexer.rs:L22`） | 域 3 `#17`（跨联动域 2） | 已测（`test_cases/rpc/test_rich_indexer_rollback.py`、`test_rich_indexer_state_regressions.py`；缺标准 `Indexer` 侧专项） | 低（单节点发未确认交易查 `get_cells`/`get_transactions`） |
| 102 | `indexer_v2.block_filter` | `Option<String>`（Rhai 表达式）；`None`（`configs/indexer.rs:L25`） | 域 3 `#17` | 已测（`test_cases/rpc/test_rich_indexer_rollback.py`） | 低（单节点测合法过滤与语法错误拒启） |
| 103 | `indexer_v2.cell_filter` | `Option<String>`（Rhai 表达式）；`None`（`configs/indexer.rs:L28`） | 域 3 `#17` | 已测（`test_cases/rpc/test_rich_indexer_mixed_inputs.py`） | 低（同上） |
| 104 | `indexer_v2.db_background_jobs` | `Option<NonZeroUsize>`；`None`（`configs/indexer.rs:L31`） | 域 3 `#17` / `#20` | 未测（缺 `0` 拒启测试） | 低（单节点配置校验） |
| 105 | `indexer_v2.db_keep_log_file_num` | `Option<NonZeroUsize>`；`None`（`configs/indexer.rs:L34`） | 域 3 `#17` / `#20` | 未测（缺 `0` 拒启测试） | 低（单节点配置校验） |
| 106 | `indexer_v2.init_tip_hash` | `Option<H256>`；`None`（`configs/indexer.rs:L37`） | 域 3 `#17` | 未测 | 中（需先产块再以指定块哈希冷启索引跳过历史块） |
| 107 | `indexer_v2.request_limit` | `Option<usize>`；`None`（模板注释推荐 `400`，`configs/indexer.rs:L40`） | 域 3 `#17` | 已测（`test_cases/config/test_request_limit.py` 测 `10` 与 `0xff` 边界） | 低（单节点） |
| 108 | `indexer_v2.timeout_limit` | `Option<u64>`（秒）；`None`（模板注释 `10`，`configs/indexer.rs:L43`） | 域 3 `#17` | 未测 | 中（需大扫描集或极短超时触发） |
| 109 | `indexer_v2.rich_indexer.db_type` | `DBDriver`（`"sqlite"` / `"postgres"`）；`"sqlite"`（`util/app-config/src/configs/rich_indexer.rs:L29`） | 域 3 `#17` | 已测 SQLite（`test_cases/rpc/test_rich_indexer_*.py`）；Postgres 仅在 `test_rich_indexer_rollback.py` 有条件配置 | 低（SQLite）/ 高（Postgres 需外部 DB 实例） |
| 110 | `indexer_v2.rich_indexer.store` | `PathBuf`；`""` -> `data_dir/indexer/sqlite/sqlite.db`（`configs/rich_indexer.rs:L33`） | 域 3 `#17` | 隐式默认覆盖，缺自定义路径断言 | 低（单节点） |
| 111 | `indexer_v2.rich_indexer.db_name` | `String`；`"ckb-rich-indexer"`（`configs/rich_indexer.rs:L36`） | 域 3 `#17` | 仅条件路径引用（`test_cases/rpc/test_rich_indexer_rollback.py`） | 高（仅 Postgres 模式生效） |
| 112 | `indexer_v2.rich_indexer.db_host` | `String`；`"127.0.0.1"`（`configs/rich_indexer.rs:L39`） | 域 3 `#17` | 同上 | 高（仅 Postgres 模式） |
| 113 | `indexer_v2.rich_indexer.db_port` | `u16`；代码默认 `8532`（**注意**：`resource/ckb.toml` 注释示例为 `5432`，`configs/rich_indexer.rs:L76`） | 域 3 `#17` | 同上 | 高（仅 Postgres 模式） |
| 114 | `indexer_v2.rich_indexer.db_user` | `String`；`"postgres"`（`configs/rich_indexer.rs:L45`） | 域 3 `#17` | 同上 | 高（仅 Postgres 模式） |
| 115 | `indexer_v2.rich_indexer.db_password` | `String`；`"123456"`（`configs/rich_indexer.rs:L48`） | 域 3 `#17` | 同上 | 高（仅 Postgres 模式） |
| L9 | `[indexer]` *(遗留占位 Section)* | `Option<serde_json::Value>`；`None`（`util/app-config/src/legacy/mod.rs:L47`，解析后丢弃） | `#20` Phase Final | 未测 | 低（旧版配置兼容加载校验） |
| L10 | `[alert_signature]` *(遗留占位 Section)* | `Option<serde_json::Value>`；`None`（`app_config.rs:L77`、`legacy/mod.rs:L58`，Alert 移除后保留兼容） | `#20` Phase Final | 已测（`test_cases/feature/test_alert_removal.py`） | 低（旧版配置兼容加载校验） |

> **附注（独立配置文件 `ckb-miner.toml`）**：`ckb miner` 子命令独立加载 `util/app-config/src/app_config.rs` 中的 `MinerAppConfig`（`data_dir`、`chain`、`logger`、`sentry`、`metrics`、`memory_tracker` 复用上述结构体，独有 `[miner]` 见 `util/app-config/src/configs/miner.rs`：`miner.client.{rpc_url, poll_interval, block_on_submit, listen, auth_token}` 与 `miner.workers[{worker_type, delay_type/threads/extra_hash_function}]`）。本仓 `test_cases/v209/test_5257_miner_notify_auth.py` 已覆盖 `miner.client.{listen, auth_token, block_on_submit}`；其余 `ckb-miner.toml` 项留待 `#20` 与 CLI 生命周期一并收口，不混入上表 `ckb.toml` 125 项统计。

### 3.7 `ckb.toml` 配置项汇总计数校验表

| 配置分组 | 现役项数 | 遗留兼容项数 | 合计 | 主要承接 Issue |
| --- | :---: | :---: | :---: | --- |
| 顶层 `(root)` + `[chain]` + `[logger]` + `[sentry]` + `[metrics]` + `[memory_tracker]` | 15 | 0 | 15 | `#20`（`ancient`/`chain.spec` 联动 `#16`） |
| `[db]` + `[store]` | 11 | 1 | 12 | `#16` / `#20` |
| `[network]` + `[network.sync.header_map]` + `[network.proxy]` + `[network.onion]` | 35 | 0 | 35 | `#18`（基础网络）/ `#20`（proxy/onion/调优） |
| `[rpc]` | 11 | 0 | 11 | 横切（`#8` / `#19` / `#20`） |
| `[tx_pool]` + `[block_assembler]` + `[fee_estimator]` | 22 | 5 | 27 | `#8`（tx_pool/fee_estimator）/ `#16`（block_assembler）/ `#20` |
| `[notify]` + `[indexer_v2]` + `[indexer_v2.rich_indexer]` + 遗留 Section | 21 | 4 | 25 | `#17`（indexer_v2/rich_indexer）/ `#20`（notify/遗留兼容） |
| **总计（19 现役分组 + 2 遗留 Section = 21 分组）** | **115** | **10** | **125** | 严格核对：`15+11+35+11+22+21 = 115`，`1+5+4 = 10` |

---

## 4. 跨仓库边界说明与 P2P 协议归属表（Layer 3 底账）

### 4.1 明确跨仓库测试边界

> **架构裁决（Out-of-Scope 跨仓引流）**：
> - **`ckb-py-integration-test`（本仓）不测底层 P2P 协议模块**：Python 黑盒框架通过 JSON-RPC、WS/TCP 订阅与进程级多节点编排观测 CKB，**不实现也不应维护 Tentacle 加密握手（SecIO/Noise）、Yamux 多路复用与 Molecule 底层 P2P 协议帧构造器**。
> - **Layer 3 底层 P2P 协议消息/帧级测试归属 Rust 仓 `ckb-acceptance-tests`**（包括畸形帧解析、乱序/重放消息、协议版本协商、peer 惩罚分数与断连理由、CompactBlock 重建对抗、LightClient/Filter/HolePunching 协议交互等）。
> - **本仓域 4（`#18`）收敛为「Net RPC 与多节点同步管控域」**：仅覆盖 `Net` 模块 10 个 JSON-RPC 接口、`[network]` 相关配置以及多节点进程级同步/分叉/断网恢复等黑盒可观测行为；本节所列 11 个 P2P 协议在 `ckb-py-integration-test` 侧**一律标记为 Out-of-Scope 跨仓引流，不建实现子 Issue**。

### 4.2 CKB 全量 P2P 协议与归属台账（11 现役协议 / 37 核心消息类型）

*源码核验路径：`network/src/protocols/support_protocols.rs`、`util/gen-types/schemas/protocols.mol`、`util/gen-types/schemas/extensions.mol`、`sync/src/`、`util/light-client-protocol-server/src/lib.rs`。所有现役协议版本均为 `"3"`（`LASTEST_VERSION = "3"`）；原 `Alert` 协议已从 `SupportProtocols` 移除。*

| ProtocolId | 协议枚举 / 协议名 | 最大帧长 | 核心消息类型（数量 & 源码 Schema） | 可观测副作用（跨层触点） | 测试归属与本仓口径 |
| :-: | --- | :---: | --- | --- | --- |
| `0` | `Ping`<br>`/ckb/ping` | 1 KB | **2** 类：`Ping`、`Pong`（`protocols.mol:L4` `PingPayload`） | 刷新 `get_peers().last_ping_duration`；超时驱逐 peer | **Layer 3 归属 `ckb-acceptance-tests`（Out-of-Scope）**；本仓 `#18` 仅借 `ping_peers` RPC 与 `ping_interval_secs` 间接观测 |
| `1` | `Discovery`<br>`/ckb/discovery` | 512 KB | **2** 类：`GetNodes`*(wire 编码 `GetNodes2`)*、`Nodes`*(wire 编码 `Nodes2`)*（`protocols.mol:L26` `DiscoveryPayload`） | 更新 `peer_store` 地址表，影响自动出站连接 | **Layer 3 归属 `ckb-acceptance-tests`（Out-of-Scope）**；本仓 `#18` 仅经 `bootnodes`/`discovery_local_address` 观测 `get_peers` |
| `2` | `Identify`<br>`/ckb/identify` | 2 KB | **1** 类：`IdentifyMessage`（内含 `Identify{flag, name, client_version}`，`protocols.mol:L69` / `extensions.mol:L460`） | 交换节点版本/网络名/协议能力，写入 `get_peers().version/protocols`；异网断开 | **Layer 3 归属 `ckb-acceptance-tests`（Out-of-Scope）**；本仓 `#18` 仅通过 `get_peers`/`local_node_info` 间接验证 |
| `3` | `Feeler`<br>`/ckb/flr` | 1 KB | **0** 类（无独立载荷；`network/src/protocols/feeler.rs` 握手后即发送 `"feeler connection"` 断连） | 探测候选地址可达性并刷新 `peer_store` 有效地址 | **Layer 3 归属 `ckb-acceptance-tests`（Out-of-Scope）** |
| `4` | `DisconnectMessage`<br>`/ckb/disconnectmsg` | 1 KB | **1** 类：裸 UTF-8 原因字节串（`network/src/protocols/disconnect_message.rs:L27`） | 断连前传递调试原因并记录日志 | **Layer 3 归属 `ckb-acceptance-tests`（Out-of-Scope）** |
| `100` | `Sync`<br>`/ckb/syn` | 2 MB | **5** 类：`GetHeaders`、`SendHeaders`、`GetBlocks`、`SendBlock`、`InIBD`（`extensions.mol:L243` `SyncMessage`） | 驱动 IBD 与历史区块同步，更新 `sync_state()` 与规范链高度 | **Layer 3 归属 `ckb-acceptance-tests`（Out-of-Scope）**；本仓 `#18` 仅通过多节点追高 + `sync_state` RPC 间接观测 |
| `101` | `RelayV3`<br>`/ckb/relay3` | 4 MB | **8** 类：`CompactBlock`*(含 `CompactBlockV1`)*、`RelayTransactions`、`RelayTransactionHashes`、`GetRelayTransactions`、`GetBlockTransactions`、`BlockTransactions`、`GetBlockProposal`、`BlockProposal`（`extensions.mol:L128` `RelayMessage`） | 广播新块与交易至全网，驱动对端节点交易池入池与出块追平 | **Layer 3 归属 `ckb-acceptance-tests`（Out-of-Scope）**；本仓 `#8`/`#18` 仅经双节点发交易/出块观察传播结果（`test_05_node_broadcast.py`、`test_16..17`） |
| `102` | `Time`<br>`/ckb/tim` | 1 KB | **1** 类：`Time`（`extensions.mol:L443`） | 采样对端时间戳，偏差超阈值触发本地时钟偏移告警 | **Layer 3 归属 `ckb-acceptance-tests`（Out-of-Scope）** |
| `120` | `LightClient`<br>`/ckb/lightclient` | 2 MB | **8** 类：`GetLastState`、`SendLastState`、`GetLastStateProof`、`SendLastStateProof`、`GetBlocksProof`、`SendBlocksProof`*(含 `V1`)*、`GetTransactionsProof`、`SendTransactionsProof`*(含 `V1`)*（`extensions.mol:L298` `LightClientMessage`） | 响应轻客户端 MMR 状态证明与交易/区块证明查询，并在 `submit_block` 时推送 `SendLastState` | **Layer 3 归属 `ckb-acceptance-tests`（Out-of-Scope）**；本仓存量 `test_cases/light_client/` 仅以真实 `ckb-light-client` 进程做端到端集成验证 |
| `121` | `Filter`<br>`/ckb/filter` | 2 MB | **6** 类：`GetBlockFilters`、`BlockFilters`、`GetBlockFilterHashes`、`BlockFilterHashes`、`GetBlockFilterCheckPoints`、`BlockFilterCheckPoints`（`extensions.mol:L202` `BlockFilterMessage`） | 向轻客户端下发 GCS BlockFilter 数据与检查点 | **Layer 3 归属 `ckb-acceptance-tests`（Out-of-Scope）**；本仓域 1 仅测 `get_block_filter` RPC |
| `130` | `HolePunching`<br>`/ckb/holepunching` | 512 KB | **3** 类：`ConnectionRequest`、`ConnectionRequestDelivered`、`ConnectionSync`（`protocols.mol:L79` `HolePunchingMessage`） | 协助 NAT/防火墙后节点建立直连旁路通道 | **Layer 3 归属 `ckb-acceptance-tests`（Out-of-Scope）** |

> **核对**：现役协议 **11** 个；核心消息类型：`2 + 2 + 1 + 0 + 1 + 5 + 8 + 1 + 8 + 6 + 3 = 37` 类。存量 `test_cases/` 中仅有 `test_cases/feature/test_alert_removal.py`（验证移除 Alert 协议后的配置兼容性）、`test_cases/v208/test_5277_upgrade_tentacle.py`、`test_cases/ws/test_ws_port.py` 与 `test_cases/light_client/` 5 个进程级联调文件，均未直接构造底层 Tentacle 协议帧。

---

## 5. `ckb-py-integration-test` 存量测试结构与耗时热点审计基线

### 5.1 全仓测试目录分布统计（`test_cases/` + `framework/`）

- `framework/`：共 **24** 个 `.py` 文件（顶层 12 个：`basic.py`、`config.py`、`rpc.py`、`test_node.py`、`test_cluster.py`、`test_light_client.py`、`test_fiber.py`、`ckb_light_client_rpc.py`、`fiber_rpc.py`、`segwit_addr.py`、`util.py`、`__init__.py`；`framework/helper/` 下 12 个模块）。
- `test_cases/`：共 **132** 个 `.py` 文件，含 **119** 个 pytest 测试文件（`test_*.py`）与 **346** 个测试函数（`def test_*`）：

| 目录（`test_cases/<dir>`） | 总 `.py` 文件 | `test_*.py` 文件数 | `def test_*` 用例数 | 主要覆盖方向与典型夹具模式 |
| --- | :---: | :---: | :---: | --- |
| `(root)` | 3 | 0 | 0 | `__init__.py`、`conftest.py`、`poc.py`（空文件） |
| `ckb2023` | 9 | 8 | 22 | CKB2023 硬分叉/轻客户端/JS-VM/Lua-VM；多文件 4 节点 + `1000`–`20000` 块 |
| `ckb_cli` | 7 | 7 | 26 | `ckb-cli` 子命令与 RPC 联调；单节点 + `2`–`20` 块 |
| `ckb_command` | 1 | 1 | 11 | `ckb export` / `import`；2 节点 + `100` 块 |
| `config` | 3 | 3 | 3 | 仅测 3 项配置（`listen_address`/`request_limit`/`rpc_batch_limit`） |
| `contracts` | 3 | 3 | 4 | 合约/UDT/超 cycles；3 个文件各自重复预挖 `2000` 块 |
| `example` | 3 | 2 | 8 | 框架示例 demo |
| `feature` | 7 | 5 | 22 | Alert 移除、epochs、live_cell、get_transaction、test_tx_pool_accept（`100`–`200` 块） |
| `fiber` | 1 | 1 | 1 | Fiber testnet 冒烟 |
| `framework` | 10 | 10 | 37 | 测试框架自身单测/集成验证（含 `test_01_impl_node.py` 硬编码 `sleep(10)*2`） |
| `get_fee_rate_statistics` | 2 | 2 | 4 | 费率统计与 `#5252` 回归 |
| `issue` | 4 | 4 | 4 | 历史 issue 回归（含 `test_4702.py` 预挖 `5500` 块） |
| `light_client` | 5 | 5 | 6 | 轻客户端同步/断连/freezer（含 `test_light_sync.py` 预挖 `13000` 块） |
| `memory` | 3 | 3 | 18 | exec/spawn 内存限制与 OOM；3 文件各自起单节点挖 `100` 块 |
| `miner` | 1 | 1 | 2 | 矿工错误 witness |
| `node_compatible` | 3 | 3 | 10 | 跨版本兼容（`test_duration_ckb_2023_*` 4 节点分别逐块挖 `12293` / `9690` 块） |
| `poc` | 4 | 4 | 8 | 安全/panic PoC（含 `test_invoke_panic_2.py` 3 节点挖 `1000` 块） |
| `preview` | 1 | 1 | 1 | preview 链冒烟 |
| `replace_rpc` | 6 | 6 | 24 | WS/TCP 订阅、压测与 cycling attack（`test_websocket.py` 循环 10000 次建连 + 300 轮 sleep） |
| `rpc` | 16 | 14 | 24 | RPC 与 RichIndexer 套件；**10 个文件依赖 `node_fixture.py` 的 `scope="module"` 1100 块夹具** |
| `soft_fork` | 3 | 3 | 5 | 软分叉激活（逐块挖至 `8655` 与 `10000` 块） |
| `tx_pool_refactor` | 23 | 22 | 72 | 交易池重构大套件；22 文件各自独立建链，含 `sleep(150)`、1500 次循环发送与大量 `300` 块预挖 |
| `v208` | 3 | 2 | 4 | v0.208 回归（export/import、Tentacle 升级） |
| `v209` | 8 | 7 | 22 | v0.209 回归（onion、vm_scheduler、miner_notify_auth、安全边界等，已采用轻量 `10`–`30` 块） |
| `v210` | 2 | 1 | 2 | v0.210 回归（`24` 块轻量节点） |
| `ws` | 1 | 1 | 6 | P2P WebSocket 端口监听与互连 |
| **合计（25 个子目录 + root）** | **132** | **119** | **346** | 核对：`test_*.py` 合计 `119`，`def test_*` 合计 `346` |

### 5.2 框架级结构性慢根因剖析

审计 `framework/` 底座后，发现存量耗时居高不下的 **3 个结构性倍增器**：

1. **`make_tip_height_number` 逐块同步轮询放大 6 倍 HTTP 开销**（`framework/helper/miner.py:L4-L21, L81-L106`）：
   - 每次产 1 个块都会调用 `miner_with_version()`，顺序发起 **6 次同步 HTTP RPC**（`get_block_template` → `submit_block` → `tx_pool_info` → `get_tip_header` → `tx_pool_info` → `get_tip_block_number`），且 `framework/rpc.py:L271-L279` 默认 `verbose=True` 每次调用打印完整请求/响应 JSON；一旦 `tx_pool` 高度短暂滞后即 `time.sleep(1)`。
   - **量化后果**：预挖 `1100` 块 ≈ **6,600 次串行 HTTP 请求**；预挖 `20000` 块 ≈ **120,000 次串行 HTTP 请求**！绝大多数 dev 链测试完全可以用 `generate_epochs` 或按需预挖 `20`–`30` 块（只需越过 cellbase 成熟期 `cellbase_maturity = 4` epoch 或 dev 链少量块）替代。
2. **`node_fixture.py` 错误使用 `scope="module"` 导致 10 倍重复冷启与建链**（`test_cases/rpc/node_fixture.py:L10-L60`）：
   - `get_cluster`（4 节点 + `make_tip_height_number(..., 1100)`，L10-L33）与 `get_cluster_indexer`（2 节点含 RichIndexer + `make_tip_height_number(..., 1100)`，L36-L60）均为 `scope="module"`，在 `test_cases/rpc/` 下被 **10 个测试文件独立触发**（`get_cluster` 被 5 个文件调用、`get_cluster_indexer` 被 5 个文件调用），再加 `test_transaction_proof_indices.py:L8-L19` 另起 1 节点自挖 `1100` 块。
   - **量化后果**：仅 `test_cases/rpc/` 一个目录就会冷启 **31 个 CKB 节点**、逐块挖出 **12,100 个区块（约 72,600 次串行 HTTP RPC）**，而其中大量用例（如 `test_get_consensus.py`、`test_get_deployments_info.py`、`test_tx_pool_info.py`）本质上 **0 块或 <20 块单节点** 即可完成！
3. **`test_cases/conftest.py` 无共享黄金夹具，22 个 `tx_pool_refactor` 文件与多目录各自重复启停 + 硬编码 `time.sleep()`**：
   - `test_cases/conftest.py`（仅 10 行）只挂了 `pytest_runtest_makereport` 钩子，未提供任何 session/package 级轻量黄金节点夹具。
   - `tx_pool_refactor/` 下 22 个文件全部在各自 `setup_class` 中独立冷启 1–3 节点、重复预挖 `30`–`300` 块，并夹杂大量无条件长休眠（如 `test_06_orphan_tx.py:L315` 单次 `time.sleep(150)`）。

### 5.3 优先替换 / 合并的 Top 10 耗时大户清单（`explain-the-number` 压缩基线）

| 排名 | 文件与精确行号 | 重型模式（节点数 / 预挖块数 / 阻塞等待） | 估算开销特征 | 重写替换与压缩策略（归属 Issue） |
| :-: | --- | --- | --- | --- |
| **1** | `test_cases/rpc/node_fixture.py:L10-L60`（连带 10 个调用文件 + `test_transaction_proof_indices.py:L8-L19`） | `scope="module"`：5 文件 × (4 节点 + `1100` 块) + 5 文件 × (2 节点 + `1100` 块) + 1 文件 × (1 节点 + `1100` 块) | **31 次节点启动 + 12,100 块逐块挖矿（~72,600 HTTP RPC）** | 拆分为 `#7` 底座的 session 级轻量黄金单节点（`20`–`30` 块）+ 独立 RichIndexer 共享夹具，预计该目录耗时压缩 **>90%**（`#7`/`#8`/`#16`/`#17`） |
| **2** | `test_cases/ckb2023/test_06_ckb_testnet.py:L23-L31, L58` | 4 节点集群 + 逐块 `make_tip_height_number(..., 20000)`（因 L60 注释了 `generate_epochs`） | **20,000 块逐块挖矿（~120,000 HTTP RPC）+ 4 节点全网同步** | 拆入 L2 专项硬分叉层级；调低测试 spec 硬分叉激活 epoch 或修复 `generate_epochs` 跳进，避免 2 万块串行挖矿（`#20`） |
| **3** | `test_cases/node_compatible/test_duration_ckb_2023_mainnet.py:L25-L66, L95` 与 `test_duration_ckb_2023_testnet.py:L25-L66, L95` | 两个文件各起 4 个跨版本节点，分别逐块挖 `12_293` 块与 `9690` 块 + `wait_cluster_height(..., 200)` | **8 节点 + 21,983 块逐块挖矿（~131,900 HTTP RPC）** | 划归 L2 夜间/发布门禁矩阵，自定义短激活周期 spec 替代万级真实高度（`#20`） |
| **4** | `test_cases/ckb2023/test_08_ckb_mainnet.py:L23-L31, L61` 与 `test_09_ckb_light_client_mainnet.py:L25-L33, L44, L96` | 4 节点集群，分别逐块挖 `12_293` 块与 `2000` + `main_number` 块并启 `start_miner()` | **8 节点 + >14,293 块逐块挖矿 + 轻客户端长同步** | 同上，收归 L2 专项硬分叉回归并压缩测试 spec epoch 长度（`#20`） |
| **5** | `test_cases/light_client/test_light_sync.py:L20-L29, L47-L49` | 2 节点 + 逐块 `make_tip_height_number(..., 13000)` + `wait_cluster_height(..., 13000)` + 持续 `start_miner()` | **13,000 块逐块挖矿（~78,000 HTTP RPC）+ 轻客户端追高** | 使用 `generate_epochs` 批量推进 + 短 epoch 参数，划归 L2 轻客户端专项（`#20`） |
| **6** | `test_cases/soft_fork/test_mainnet_soft_fork_successful.py:L49, L76-L100` 与 `test_mainnet_soft_fork_with_ckb_light_client.py:L48, L106` | 2 节点分段逐块挖至 `8655` 块；另一文件逐块挖至 `10000` 块 | **18,655 块逐块挖矿（~111,900 HTTP RPC）** | 改用 dev/自定义短激活窗口 spec（如 `start=4, timeout=8`）在 <100 块内完整验证 BIP9 状态机（`#16`/`#20`） |
| **7** | `test_cases/tx_pool_refactor/test_06_orphan_tx.py:L27-L28, L221, L234, L307, L315, L319` | 2 节点 + `300` 块预挖 + **硬编码 `time.sleep(150)`（L315）** + 4×`sleep(10)` + 多次 `sleep(3)` | **单文件硬编码空等 >210 秒 + 300 块预挖** | 在 `#8` 域 2 重写中改为条件轮询等待（deadline polling）+ 合理隔离长过期场景至 L2，L0/L1 零盲等（`#8`/`#15`） |
| **8** | `test_cases/issue/test_4702.py:L37-L46` | 2 节点 + `make_tip_height_number(..., 5500)` + 循环 20 轮同步等待 | **5,500 块逐块挖矿（~33,000 HTTP RPC）** | 验证 peer ban 行为无需 5500 块历史链，压缩至轻量双节点 + 短链并在 `#18` 吸收（`#18`） |
| **9** | `test_cases/contracts/test_01_contract.py:L73`、`test_02_udt.py:L14`、`test_exceeded_maximum_cycles.py:L17` 与 `ckb2023/test_02..05,07`（7 文件集群） | 3 个合约文件各自独立预挖 `2000` 块；`ckb2023` 另 5 个文件各自起 4 节点预挖 `1000`–`2000` 块 | **>13,000 块重复预挖 + 24 次节点启动** | 合约与 VM 用例复用同一 session 级 dev 节点（只需 `<30` 块获取成熟 UTXO），消除无意义 `1000`–`2000` 块预挖（`#7`/`#16`/`#20`） |
| **10** | `test_cases/tx_pool_refactor/test_02_txs_lifecycle_chain.py:L78-L98, L154`、`test_13_orphan_tx.py:L31-L876` 与 `replace_rpc/test_websocket.py:L55-L82` | `test_02` 串行发 `1500` 笔交易 + `sleep(10)` + `100` 轮 `sleep(1)`；`test_13` 3 节点 `300` 块 + 8×`sleep(5)` + 7×`sleep(3)`；`test_websocket` `10000` 连接循环 + `300` 轮 `sleep(1)` | **大循环压测与数百秒硬编码 `sleep` 混在常规回归中** | 常规契约断言与压力/长稳测试严格按 **L0/L1/L2 markers** 分离：`test_02`/`test_13` 合并进域 2 黄金夹具（`#8`/`#15`），WS 压测分离至 L2（`#19`） |

---

## 6. 后续推进与使用指引

1. **Domain 2 试点（`#8` / `#9`–`#15`）**：严格按第 2 节归属域 2 的 **17 个 RPC** 与第 3 节 `[tx_pool]`（11 现役项）+ `[fee_estimator]`（1 项）+ `[rpc]` 关联项（`reject_ill_transactions`、`enable_deprecated_rpc`、`extra_well_known_*`）推进六维源码分析与共享黄金夹具实现，落地后立刻以第 5 节 Top 1 / Top 7 / Top 10 为基线做 `explain-the-number` 耗时对比并清理冗余夹具。
2. **Domain 1 / 3 / 4 / 5（`#16`–`#19`）**：均以本文件为单一真相源按需细拆叶子 Issue；其中 `#18` 仅覆盖第 2 节 10 个 `Net` RPC 与第 3 节关联 `[network]` 配置，不承接第 4 节 Layer 3 底层 P2P 协议帧测试（跨仓引流至 `ckb-acceptance-tests`）。
3. **Phase Final（`#20`）**：核销第 2 节剩余 4 个运维调试 RPC（+内置 `ping`）与第 3 节标注 `#20` 的剩余 Config / 遗留兼容项，并完成全仓 L0/L1/L2 分级 CI 提速验收。
