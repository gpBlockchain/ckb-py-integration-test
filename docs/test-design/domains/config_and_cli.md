# Phase Final `F.1`：Layer 1 `ckb.toml` 125 键全量追溯、CLI 生命周期与跨版本兼容域总图（`CFG`）

> **所属 Issue**：`gpBlockchain/ckb-py-integration-test#128`（`[F.1][Analysis+Impl]`；Parent: `#20`）
> **文档定位**：Layer 1 `ckb.toml` 全量配置补齐（125 键 100% 追溯闭环）与 CKB CLI / 启停崩溃恢复 / 跨版本配置模板与链规格兼容黑盒测试域总图。
> **冻结基线**：
> - **CKB 源码基线**：`nervosnetwork/ckb@develop`（`81a97850650efb68620ae9796b52d5b3c56fd60a`）
> - **汇总分析卡来源**：[`docs/test-design/rpc/config_and_cli_lifecycle.md`](../rpc/config_and_cli_lifecycle.md)（共 **48 个** 原子测试点：`CFG-IN-01..10`、`CFG-OUT-01..10`、`CFG-SC-01..04`、`CFG-ST-01..10`、`CFG-CFG-01..14`）
> **资产真值源**：[`docs/test-design/inventory-and-domain-map.md`](../inventory-and-domain-map.md)（21 个配置分组 / 125 项用户可配置键：115 现役 + 10 遗留）

---

## 1. 域全景汇总与真实 CKB 上游发现台账（`FIND-CFG-01` ~ `FIND-CFG-09`）

### 1.1 原子测试点汇总表

| 序号 | 分析卡文档（Issue） | 覆盖主题 | ID 前缀 | `IN` | `OUT` | `SC` | `ST` | `CFG` | **原子点小计** |
| :-: | --- | --- | :---: | :-: | :-: | :-: | :-: | :-: | :-: |
| 1 | [`config_and_cli_lifecycle.md`](../rpc/config_and_cli_lifecycle.md)（`#128`） | Layer 1 剩余 `ckb.toml` 键、TOML Fail-Fast、CLI 子命令、崩溃恢复与跨版本兼容 | `CFG-*` | 10 | 10 | 4 | 10 | 14 | **48** |
| **合计** | **1 份分析卡** | **Layer 1 Config + CLI + Lifecycle + Compat** | **`CFG-*`** | **10** | **10** | **4** | **10** | **14** | **48** |

> **算术精确核对**：总计共 **48 个** 原子测试点（`10 + 10 + 4 + 10 + 14 = 48`），分级为 **17 L0 Smoke + 27 L1 Core + 4 L2 Full = 48**。

### 1.2 源码级真实发现与上游缺陷台账（`FIND-CFG-01` ~ `FIND-CFG-09`）

下表全部项均在 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 逐行核验，并在本地真实 `ckb 0.210.0` 二进制上实测复现：

| 台账 ID | 类型 | 严重度 | 源码精确依据 | 问题描述与影响 | 涉及原子点 | 自动化处置策略 |
| :-: | --- | :-: | --- | --- | --- | --- |
| **`FIND-CFG-01`** | **真实 CKB 上游 Bug** | **P1** | `ckb-bin/src/subcommand/init.rs:532-541` | **`ckb init --import-spec -` 误调 `base64_engine.encode` 而非 `decode`**：CLI 帮助明确声明 `-` 表示从 stdin 读入 base64 编码的 spec，源码却对输入再次执行 `encode` 并写入 `specs/<chain>.toml`，随即在 L562 加载配置时以退出码 `65`（`expected an equals, found eof`）失败 | `CFG-IN-10` | 标记 `@pytest.mark.known_ckb_bug("FIND-CFG-01")` 锁定当前失败行为与被二次编码的文件内容 |
| **`FIND-CFG-02`** | **真实 CKB 上游 Bug** | **P2** | `ckb-bin/src/subcommand/stats.rs:772, 791, 803` | **`ckb stats` 矿工占比分母少 1 致百分比超 100%**：循环为闭区间 `for i in from..=self.to`（共 `to - from + 1` 块），分母却计算为 `let total = self.to - from;`（如 `--from 1 --to 5` 统计 5 块却除以 4，输出 `125.0%`） | `CFG-OUT-07` | 标记 `@pytest.mark.known_ckb_bug("FIND-CFG-02")` 精确锁定 `100.0 * count / (to - from)` 当前公式 |
| **`FIND-CFG-03`** | **真实 CKB 日志与初始化顺序 Bug** | **P2** | `util/launcher/src/lib.rs:166-169`、`ckb-bin/src/subcommand/run.rs:260-261` | **`ckb run --overwrite-spec` 覆写日志误打印布尔值且早于日志初始化被静默丢弃**：`info!("Overwrite chain spec hash from {} to {}", stored_hash, self.args.overwrite_chain_spec)` 既把新 hash 误写为 `true`，又因 `build_shared()` 早于 `ckb_logger_service::init()` 导致该日志永不输出 | `CFG-ST-07` | 在 `CFG-ST-07` 中以最强状态 Oracle（覆写后撤去 flag 再次默认 `ckb run` 成功保留全链）验证持久化生效 |
| **`FIND-CFG-04`** | 契约差异 | **P2** | `util/metrics-service/src/lib.rs:363-376` | **Prometheus Exporter 仅挂载根路径 `GET /`**：非标准 Prometheus 默认 `/metrics` 路径，`GET /metrics` 与非 `GET` 请求均返回 `404 Page Not Found` | `CFG-OUT-10`, `CFG-CFG-04` | 固化进 `INV-CFG-03` 与 `CFG-OUT-10`，同时断言 `GET /` `200` 真实指标与 `GET /metrics` `404` |
| **`FIND-CFG-05`** | 平台与编译特性差异 | **P2** | `util/memory-tracker/src/lib.rs:23-39`、`util/app-config/src/legacy/mod.rs:35-41`、`sentry_config.rs:291` | ① macOS 上 `track_current_process` 恒输出 `track current process: unsupported`（Linux 按 `interval == 0` 区分 `disable`/`enable`）；② `0.210.0` 编译启用 `with_sentry`（未知键返 `65`），但 `dsn.parse().ok()` 对畸形 DSN 静默降级为 disabled | `CFG-CFG-05`, `CFG-CFG-06` | 按 `sys.platform` 精确断言平台日志契约，不写脆弱假阳性断言 |
| **`FIND-CFG-06`** | **真实 CKB 高危死锁 Bug** | **P0** | `ckb-bin/src/lib.rs:180-198`、`ckb-bin/src/subcommand/run.rs:260` | **`ckb run` 在 `chain_spec_hash mismatch` 或 `GenesisMismatch` 失败后死锁挂起**：`build_shared()` 返回 `Err(ExitCode::Config)` 时未调用 `broadcast_exit_signals()`，而 `run_app_inner` 无条件阻塞于 `handle_stop_rx.blocking_recv()`（打印 `Waiting for all tokio tasks to exit...` 后永久挂起无法退出） | `CFG-ST-05`, `CFG-ST-08` | 标记 `@pytest.mark.known_ckb_bug("FIND-CFG-06")`：完整走完 1.5s 连续观测窗确认进程存活且 RPC 不可达，严格断言 `hung_on_tokio_exit is True` 且 `returncode is None`（绝不与受控退出 65 混判或截断窗推断），并在 `finally` 中可靠终止子进程零泄露 |
| **`FIND-CFG-07`** | **运行期 Panic 替代配置错** | **P1** | `util/runtime/src/native.rs:88`、`db/src/db.rs:122` | `rpc.threads = 0`、非法 `db.options` 键与缺失/损坏 `db.options_file` 触发 Rust `panic!`（退出码 `101`）而非受控 `ExitCode::Config (65)` | `CFG-CFG-03`, `CFG-CFG-08` | 显式断言退出码 `101` 与精确 panic 诊断消息 |
| **`FIND-CFG-08`** | **真实 CKB 路径解析 Bug** | **P2** | `util/app-config/src/app_config.rs:293-318` | **相对 `tmp_dir` 忽略 `-C <root_dir>`**：`derive_options` 对相对 `data_dir`、`db.path` 均按 `root_dir` 拼接，却对显式配置的相对 `tmp_dir` 直接调用 `mkdir(tmp_dir)`，导致其落盘于进程 `cwd` 而非 `-C` 目录 | `CFG-CFG-01` | 标记 `@pytest.mark.known_ckb_bug("FIND-CFG-08")`：断言相对 `data_dir` 锚定 `root_dir` 而相对 `tmp_dir` 落于 `cwd`，绝对 `tmp_dir` 精确生效 |
| **`FIND-CFG-09`** | **真实 CKB `import` 无限等待、部分落库与 Panic Bug** | **P1** | `util/instrument/src/import.rs:94, 174, 219-227` | ① 首行非法/截断 JSON 直接 `expect("parse first block from json")` 退出 `101`；② 异链全量 `#0..12`（13 行）导入在 `verify_callback` 拒收后主循环 `while get_block_hash(largest_block_number).is_none()` 静默挂起（`import` 未初始化 logger，无 `After import` 输出；`-9` 收尸重启后 `tip == 0` 零污染）；③ 末行 `#4` 坏 JSON（5 行）工作线程 panic `parse block from json` 却因主循环以 `largest_block_number=3` 退出而误返退出码 `0`（重启后 `tip == 3` 部分落库）；④ 真正中段 `#4` 坏 JSON（13 行保留 `#5..12` 后缀）触发 `parse block from json` 并永久挂起（`-9` 收尸后 `tip == 3`）；⑤ 真正中段 `#4` 换入异链合法块（13 行保留 `#5..12` 后缀）静默挂起并部分落库至 `tip == 3`；仅空文件与非创世异链 `#1..3` 可快退 `113` | `CFG-IN-08` | 标记 `@pytest.mark.known_ckb_bug("FIND-CFG-09")`：覆检 4 条快退路径 + 4 条独立限时哨兵（严格拆分 5 行末行误退 `0`、13 行中段 panic 挂起、13 行中段错父块挂起、13 行全量异链挂起，绝不混判），全部核验目标链 `genesis_hash` 身份与实际落库高度 |

---

## 2. 域级跨接口不变量唯一权威定义表（`INV-CFG-01` ~ `INV-CFG-07`）

| 不变量 ID | 名称 | 参与校验对象 | 必须成立的精确数学与状态不变量（基于冻结源码与实证） |
| --- | --- | --- | --- |
| **`INV-CFG-01`** | **TOML 解析、必填校验与 `deny_unknown_fields` 二分守恒** | `ckb.toml` 全部 21 个配置分组 | 语法错误、缺失必填字段、类型/无符号溢出、非法枚举及 **16 个严格段**未知键必以 `ExitCode::Config (65)` 拒绝；**5 个宽容段**与 10 项遗留兼容键静默/告警放行且不影响正常启动出块；`notify_alert_timeout < 100` 依然强制拒绝 |
| **`INV-CFG-02`** | **目录与路径锚定守恒** | `-C`、`data_dir`、`tmp_dir`、`db.path`、`tx_pool.persisted_data` | `data_dir`、`db.path`、绝对/相对 `tx_pool.persisted_data` 相对 `-C` 指定 `root_dir` 解析、绝对路径按原值解析并持久化于目标路径（区别于域 4 `NET-CFG-13` 已实证的 `network.path` 锚定行为；相对 `tmp_dir` 存在已知偏差 `FIND-CFG-08`：未拼接 `root_dir` 而落盘于 `cwd`） |
| **`INV-CFG-03`** | **可观测性与子系统配置真状态对账守恒** | `[metrics]`、`[logger]`、`[memory_tracker]`、`[sentry]`、`[rpc]`、`[fee_estimator]`、`[network]` 横切项 | Prometheus `GET /` 严格返 `200` + `text/plain; version=0.0.4`，`ckb_chain_tip` 与 `get_tip_block_number()`、`ckb_tx_pool_entry{type="pending"}` 与 `tx_pool_info().pending` 动态整数精确相等（拒小数截断/重复样本/`NaN`/`Inf`），`GET /metrics` 返 `404`；`rpc.threads` 与启动日志线程数精确匹配；`logger` 开关与 `CKB_LOG` 准确反映至 stdout/文件/ANSI 码 |
| **`INV-CFG-04`** | **CLI 初始化、元数据与离线维护确定性守恒** | `--version`、`init`、`list-hashes`、`stats`、`replay`、`migrate`、`--assume-valid-target` | `list-hashes` 输出的 `genesis` 与实跑节点 `get_block_hash("0x0")` 逐字节相等、`-b` 覆盖全部 4 条内置链且无 `null` 元素（CKB 0.211.0 已去掉 `ckb_preview`）；无 `--force` 的重复 `init` 退出 `113` 且原 `ckb.toml` SHA256 不变；最新库 `migrate --check` 精确返回 `64`；`stats`/`replay` 参数、列值与边界错误码严格对齐 `ExitCode` |
| **`INV-CFG-05`** | **数据导出/导入闭环全状态等价守恒** | `ckb export` ↔ `ckb import` ↔ 节点 RPC 状态 | `export` 生成精确文件名与精确物理行数（无空行）的完整区块 JSONL（保留并逐字对账 `header.hash`、交易 `hash` 与叔块头 `hash`）；全新同规格节点 `import` 后，`tip_number`、`tip_hash`、全高度 `get_block_hash(h)`、全部用户交易（含 `tx_status.tx_index` 与消费输入）及 `get_live_cell`（新输出 `live`、已花费输入在 `0.210.0` 返回 `unknown`）与源节点 100% 逐字段相等。**负向期望契约**：非法导入拒收且零污染；**`0.210.0` 实测现状（`FIND-CFG-09`）**：首行损坏 `101`、空文件/异链 `#1..3` `113`、全量异链 `#0..12`（13 行）挂起但 `tip == 0`、5 行末行坏 JSON 误退 `0` 且 `tip == 3`、13 行中段坏 JSON/错父块挂起并部分落库至 `tip == 3`（所有路径均保持目标 `genesis_hash` 不变） |
| **`INV-CFG-06`** | **进程启停、崩溃自愈与细粒度清理隔离守恒** | `SIGTERM`、`SIGKILL`、`ckb reset-data` | `SIGTERM` 返回退出码 `0` 且完整持久化已确认主链与 `tx_pool.persisted_data` 待确认交易；`SIGKILL`（`-9`）重启后 RocksDB 无需干预自动自愈，已确认主链区块与 Cell 零回退、零损坏且可持续出块（不要求未落盘 pending 交易保留）；`reset-data --force <flag>`（含 `--rich-indexer`）执行前后全树 `(rel_path, kind, sha256)` 精确等于 `before - target_subtree`，不支持的 `--tx-pool` 退出 `2` 且零变更 |
| **`INV-CFG-07`** | **跨版本模板兼容与链规格校验门禁守恒** | `v200`/`v210` 模板、`--skip-spec-check`、`--overwrite-spec`、`GenesisMismatch` | `v200` 与 `v210` 模板均可在 `0.210.0` 干净启动并双向 P2P 同步一致区块（含反向递增与逐高度哈希核验）；非创世 spec 漂移默认报有序 `chain_spec_hash mismatch: Config(new), storage(old)`、`--skip-spec-check` 临时放行不改库、`--overwrite-spec` 持久化覆写后默认启动恢复；创世漂移无论任何 flag 均被有序 `GenesisMismatch` 阻断 |

---

## 3. 125 项 `ckb.toml` 全量配置键覆盖追溯矩阵（125 / 125 = 100.0%）

> **核验说明**：下表逐项对应 [`docs/test-design/inventory-and-domain-map.md`](../inventory-and-domain-map.md) 第 3 节全部 **115 个现役键（#1–#115）+ 10 个遗留兼容键（L1–L10）= 125 项**，按三类验证层级清晰标注：
> 1. **本地真节点行为实测**：直接在本地 CKB `0.210.0` 节点端到端验证运行时状态/RPC/磁盘产物；
> 2. **本地解析/fail-fast/安全启停（远端能力外部待验）**：对依赖外部远端服务（Sentry 远端、PostgreSQL、Tor 守护进程、SOCKS5 代理、IGD 路由器、外网 DNS、Linux 内核 `SO_REUSEPORT`）的键，完成本地配置解析、非法值 fail-fast 与安全启停验证，并明确标注远端行为受外部依赖限制；
> 3. **Section 级未知键门禁（独立于键级功能）**：`CFG-IN-04` 覆盖全部 21 个 Section 的 `#[serde(deny_unknown_fields)]` 二分行为（16 严格段拒启 vs 5 宽容段静默忽略），仅对无固定子键的宽容占位 Section（`[indexer]`、`[alert_signature]`）记作键级引用，不冒充单个业务键的运行时功能覆盖。

| 编号 | Section.Key | 归属域 | 精确覆盖原子点 ID | 本地验证口径 / 外部依赖说明 |
| :-: | --- | --- | --- | --- |
| 1 | `data_dir` | 域 4 + **`CFG` 协同** | `CFG-IN-02`, `CFG-CFG-01`, `NET-CFG-13` | 相对/绝对路径解析、缺失必填 fail-fast 与落盘位置全实测 |
| 2 | `ancient` | 域 1 | `CBH-CFG-06`, `CPD-CFG-06` | 自定义路径 + Freezer 归档回读已由域 1 全实测 |
| 3 | `tmp_dir` | **`CFG` 补齐** | `CFG-CFG-01` | 自定义相对/绝对路径目录自动创建与解析实测 |
| 4 | `chain.spec` | 域 1 + **`CFG` 补齐** | `CES-CFG-05`, `CES-CFG-06`, `CES-CFG-07`, `CES-CFG-08`, `CES-CFG-09`, `CFG-IN-02`, `CFG-IN-05`, `CFG-ST-05`, `CFG-ST-06`, `CFG-ST-07`, `CFG-ST-08` | 3 链规格、缺失文件、非创世/创世漂移门禁全实测 |
| 5 | `logger.filter` | 域 5 + **`CFG` 补齐** | `SUB-CFG-10`, `SUB-CFG-11`, `CFG-CFG-07` | 日志过滤级别与 `CKB_LOG` 环境变量覆盖全实测 |
| 6 | `logger.color` | 域 5 + **`CFG` 补齐** | `SUB-CFG-11`, `CFG-CFG-07` | `color = false` 去除 ANSI 转义码 vs `true` 全实测 |
| 7 | `logger.log_to_file` | 域 5 + **`CFG` 补齐** | `SUB-CFG-11`, `CFG-CFG-07` | `false` 禁写 `data/logs/run.log` vs `true` 落盘全实测 |
| 8 | `logger.log_to_stdout` | 域 5 + **`CFG` 补齐** | `SUB-CFG-11`, `CFG-CFG-07` | `false` 静默 stdout vs `true` 输出全实测 |
| 9 | `logger.emit_sentry_breadcrumbs` | **`CFG` 补齐** | `CFG-IN-03`, `CFG-CFG-06` | 本地 `true`/`false`/非法类型 fail-fast 全实测（远端 Sentry 上报依赖外部 Sentry 服务） |
| 10 | `logger.extra` | 域 5 + **`CFG` 补齐** | `SUB-CFG-11`, `CFG-CFG-07` | 静态 `[logger.extra.<name>]` 独立日志文件生成与过滤实测 |
| 11 | `sentry.dsn` | **`CFG` 补齐** | `CFG-CFG-06` | 本地空串/不可达合法 DSN/畸形 DSN 降级与安全启停实测（远端上报外部待验） |
| 12 | `sentry.org_ident` | **`CFG` 补齐** | `CFG-CFG-06` | 本地配置解析与安全启停实测（远端标签外部待验） |
| 13 | `sentry.org_contact` | **`CFG` 补齐** | `CFG-CFG-06` | 本地配置解析与安全启停实测（远端附加信息外部待验） |
| 14 | `metrics.exporter` | **`CFG` 补齐** | `CFG-OUT-10`, `CFG-CFG-04` | 本地随机端口 Prometheus `GET /` 真实指标对账、`GET /metrics` 404、省略关闭与非法名称/地址 fail-fast 全实测 |
| 15 | `memory_tracker.interval` | **`CFG` 补齐** | `CFG-IN-03`, `CFG-CFG-05` | `0`/`1` 真节点启停与平台日志实测（`FIND-CFG-05`）+ 非法类型 fail-fast |
| 16 | `db.path` | **`CFG` 补齐** | `CFG-CFG-02` | 自定义相对/绝对 RocksDB 路径创建与重启恢复实测 |
| 17 | `db.cache_size` | **`CFG` 补齐** | `CFG-IN-03`, `CFG-SC-01` | `0`（8MB 回退）与小值读写持久化 + 非法类型 fail-fast 全实测 |
| 18 | `db.options` | **`CFG` 补齐** | `CFG-CFG-03` | 合法 RocksDB option 启动 vs 非法 option 触发 `FIND-CFG-07` fail-fast 全实测 |
| 19 | `db.options_file` | **`CFG` 补齐** | `CFG-CFG-03` | 自定义文件加载、缺失/损坏文件 fail-fast（`FIND-CFG-07`）与 `default.db-options` 自动重建全实测 |
| 20 | `store.header_cache_size` | 域 1 | `CBH-CFG-07`, `CPD-CFG-07` | 极小值/默认缓存一致性已由域 1 全实测 |
| 21 | `store.cell_data_cache_size` | 域 1 | `CPD-CFG-05` | LRU 极小值/缓存回读已由域 1 全实测 |
| 22 | `store.block_proposals_cache_size` | 域 1 | `CBH-CFG-08`, `CPD-CFG-07` | 缓存配置一致性已由域 1 全实测 |
| 23 | `store.block_tx_hashes_cache_size` | 域 1 | `CBH-CFG-09`, `CPD-CFG-07` | 缓存配置一致性已由域 1 全实测 |
| 24 | `store.block_uncles_cache_size` | 域 1 | `CBH-CFG-08`, `CPD-CFG-07` | 缓存配置一致性已由域 1 全实测 |
| 25 | `store.block_extensions_cache_size` | 域 1 | `CBH-CFG-08` | 缓存配置一致性已由域 1 全实测 |
| 26 | `store.freezer_enable` | 域 1 + 域 2 | `CBH-CFG-04`, `CBH-CFG-05`, `CBH-CFG-06`, `CES-CFG-10`, `CMM-CFG-11`, `CPD-CFG-06`, `GT-CFG-13` | Freezer 归档、侧链清除、`verbosity=0` 缺陷哨兵与 `truncate` 已全实测 |
| L1 | `store.cellbase_cache_size` | **`CFG` 补齐** | `CFG-CFG-11` | 遗留键兼容加载、`deprecated since v0.100.0` 告警与正常出块全实测 |
| 27 | `network.whitelist_only` | 域 4 | `NET-CFG-05` | 双节点非白名单拒连与白名单放行已由域 4 全实测 |
| 28 | `network.max_peers` | 域 4 | `NET-CFG-03`, `NET-CFG-05`, `NET-CFG-12` | 入站配额与超限拒连已由域 4 全实测 |
| 29 | `network.max_outbound_peers` | 域 4 | `NET-CFG-03`, `NET-CFG-04`, `NET-CFG-05`, `NET-CFG-12` | 出站配额与 `BlockRelayOnly` 协同已由域 4 全实测 |
| 30 | `network.path` | 域 4 | `NET-CFG-13` | `derive_options` 锚定于 `data_dir/network` 实证已由域 4 全实测 |
| 31 | `network.dns_seeds` | 域 4 | `NET-CFG-15` | 本地配置解析与容错启动已由域 4 实测（真实 DNS 种子依赖外网解析） |
| 32 | `network.discovery_local_address` | 域 4 | `NET-CFG-10` | 本地网发现开关对比已由域 4 全实测 |
| 33 | `network.discovery_announce_check_interval_secs` | 域 4 | `NET-CFG-10` | 短公告周期发现广播已由域 4 全实测 |
| 34 | `network.ping_interval_secs` | 域 4 | `NET-CFG-09` | 短周期心跳 RTT 刷新已由域 4 全实测 |
| 35 | `network.ping_timeout_secs` | 域 4 | `NET-CFG-09` | 心跳超时参数配置与边界已由域 4 全实测 |
| 36 | `network.connect_outbound_interval_secs` | 域 4 | `NET-CFG-08`, `NET-CFG-10` | `0` 禁用与短周期自动回连已由域 4 全实测 |
| 37 | `network.listen_addresses` | 域 4 | `NET-CFG-06`, `NET-SC-02` | 多监听地址、端口冲突与 50 地址截断已由域 4 全实测 |
| 38 | `network.public_addresses` | 域 4 | `NET-CFG-07`, `NET-SC-02` | 公网宣告、私网/RFC 5737 过滤与异 ID `exit(1)` 已由域 4 全实测 |
| 39 | `network.bootnodes` | 域 4 | `NET-CFG-01`, `NET-CFG-08` | 自动冷启拨号建连已由域 4 全实测 |
| 40 | `network.whitelist_peers` | 域 4 | `NET-CFG-05` | 白名单豁免配额与 Ban 重连不对称已由域 4 全实测 |
| 41 | `network.upnp` | 域 4 | `NET-CFG-15` | 本地开启容错启动已由域 4 实测（真实端口映射依赖局域网 IGD 路由器） |
| 42 | `network.bootnode_mode` | 域 4 | `NET-CFG-12` | 引导模式入站清理行为已由域 4 全实测 |
| 43 | `network.support_protocols` | 域 1 + 域 4 | `CBH-CFG-10`, `NET-CFG-11` | 协议裁剪、`Sync`/`Identify` 强制项与 `Alert` 兼容已全实测 |
| 44 | `network.max_send_buffer` | 域 4 | `NET-CFG-15` | 缓冲大小配置与启动校验已由域 4 全实测 |
| 45 | `network.reuse_port_on_linux` | **`CFG` 补齐** | `CFG-IN-03`, `CFG-CFG-10` | `true`/`false` 跨平台解析启动与非布尔 fail-fast 全实测（`SO_REUSEPORT` 仅 Linux 内核生效） |
| 46 | `network.reuse_tcp_with_ws` | 域 4 | `NET-CFG-06` | TCP+WS 复用开关对比已由域 4 全实测 |
| 47 | `network.disable_block_relay_only_connection` | 域 4 | `NET-CFG-04` | 关闭/开启 `BlockRelayOnly` 连接配额与 `is_outbound` 行为已由域 4 全实测 |
| 48 | `network.channel_size` | 域 4 | `NET-CFG-15` | 通道容量配置与启动校验已由域 4 全实测 |
| 49 | `network.trusted_proxies` | 域 4 | `NET-CFG-16` | 本地解析与非法 IP 校验已由域 4 实测（真实 PROXY protocol 依赖外部代理） |
| 50 | `network.sync.header_map.primary_limit` | 域 4 | `NET-CFG-14` | `header_map` 参数解析与同步已由域 4 全实测 |
| 51 | `network.sync.header_map.backend_close_threshold` | 域 4 | `NET-CFG-14` | `header_map` 参数解析与同步已由域 4 全实测 |
| 52 | `network.sync.header_map.memory_limit` | 域 4 | `NET-CFG-14` | 合法 `ByteUnit` 与非法单位拒启已由域 4 全实测 |
| 53 | `network.proxy.proxy_url` | 域 4 | `NET-CFG-16` | 合法/非法 URL 容错边界已由域 4 实测（真实代理转发依赖外部 SOCKS5 服务） |
| 54 | `network.proxy.proxy_random_auth` | **`CFG` 补齐** | `CFG-IN-03`, `CFG-CFG-10` | `true`/`false` 本地解析启动与非布尔 fail-fast 实测（实际鉴权头依赖外部 SOCKS5 代理，外部待验） |
| 55 | `network.onion.listen_on_onion` | 域 4 + `CFG` | `NET-CFG-16`, `CFG-CFG-10` | 本地开关与无 Tor 容错降级已实测（真实隐藏服务依赖外部 Tor ControlPort） |
| 56 | `network.onion.onion_server` | 域 4 | `NET-CFG-16` | 本地配置解析容错已由域 4 实测（真实隐藏服务依赖外部 Tor） |
| 57 | `network.onion.p2p_listen_address` | 域 4 | `NET-CFG-16` | 端口 0 优雅降级与本地解析已由域 4 实测 |
| 58 | `network.onion.onion_private_key_path` | **`CFG` 补齐** | `CFG-CFG-10` | 自定义密钥路径配置解析与安全启停全实测（真实 Tor 注册依赖外部 Tor） |
| 59 | `network.onion.tor_controller` | 域 4 | `NET-CFG-16` | 控制器地址配置解析与无 Tor 降级已由域 4 实测 |
| 60 | `network.onion.tor_password` | **`CFG` 补齐** | `CFG-CFG-10` | 控制口令配置解析与安全启停全实测（真实认证依赖外部 Tor ControlPort） |
| 61 | `network.onion.onion_external_port` | **`CFG` 补齐** | `CFG-IN-03`, `CFG-CFG-10` | 合法端口解析启停与 `u16` 溢出（`70000`）fail-fast 全实测 |
| 62 | `rpc.listen_address` | 域 1/5 + **`CFG` 协同** | `CFG-IN-02`, `CFG-CFG-08`, `CBH-CFG-11`, `SUB-CFG-02` | 主由 `CFG-IN-02`/`CFG-CFG-08` 完成必填校验、非法端口与占用 fail-fast 全实测；域 1/5 辅助覆盖监听联动 |
| 63 | `rpc.tcp_listen_address` | 域 1/2/5 | `CBH-CFG-11`, `SUB-CFG-03`, `SUB-CFG-04`, `SUB-CFG-05` | TCP 开关、单通道启用与端口冲突降级已由域 5 全实测 |
| 64 | `rpc.ws_listen_address` | 域 1/2/5 | `CBH-CFG-11`, `SUB-CFG-02`, `SUB-CFG-04`, `SUB-CFG-05` | WS 开关、单通道启用与端口冲突降级已由域 5 全实测 |
| 65 | `rpc.max_request_body_size` | 域 1 + 域 2 | `CBH-CFG-11`, `CMM-CFG-10`, `STX-CFG-05` | 配置解析与 axum 2 MiB 实际体长上限已由域 1/2 全实测 |
| 66 | `rpc.threads` | **`CFG` 补齐** | `CFG-IN-03`, `CFG-SC-02`, `CFG-CFG-08` | `1`/`2` 启动日志精确核验、单线程并发压测与 `0` 触发 `FIND-CFG-07` fail-fast 全实测 |
| 67 | `rpc.rpc_batch_limit` | 域 1–5 | `CBH-CFG-03`, `CES-CFG-04`, `CMM-CFG-10`, `CPD-CFG-04`, `GT-CFG-03`, `NET-CFG-02`, `STX-CFG-05`, `SUB-CFG-07`, `TPO-CFG-06`, `TPQ-CFG-03` | `N` / `N+1` Batch 边界与 WS/TCP 绕过行为已由 5 域全实测 |
| 68 | `rpc.modules` | 域 1–5 + **`CFG` 补齐** | `CBH-CFG-01`, `CES-CFG-01`, `CMM-CFG-01`, `IDX-CFG-01`, `NET-CFG-01`, `STX-CFG-01`, `SUB-CFG-01`, `CFG-IN-02`, `CFG-IN-03` | 全模块禁用 `-4` 拦截、`Alert` 兼容与未知模块名 fail-fast 全实测 |
| 69 | `rpc.reject_ill_transactions` | 域 2 | `STX-CFG-04` | 遗留 No-Op 开关对照已由域 2 全实测 |
| 70 | `rpc.enable_deprecated_rpc` | 域 1–5 | `CBH-CFG-02`, `CES-CFG-03`, `CPD-CFG-03`, `GT-CFG-02`, `IDX-CFG-15`, `STX-CFG-02`, `SUB-CFG-06`, `TPO-CFG-04`, `TPQ-CFG-02` | `false`/`true` 废弃方法开关对照已由 5 域全实测 |
| 71 | `rpc.extra_well_known_lock_scripts` | 域 2 | `STX-CFG-03`, `TPO-CFG-05` | 自定义 lock 脚本默认校验器放行已由域 2 全实测 |
| 72 | `rpc.extra_well_known_type_scripts` | 域 2 | `STX-CFG-03`, `TPO-CFG-05` | 自定义 type 脚本默认校验器放行已由域 2 全实测 |
| 73 | `tx_pool.max_tx_pool_size` | 域 2 | `GT-CFG-07`, `STX-CFG-08`, `TPO-CFG-08`, `TPQ-CFG-06` | 池容上限驱逐与拒绝已由域 2 全实测 |
| 74 | `tx_pool.min_fee_rate` | 域 2 | `GT-CFG-04`, `GT-CFG-05`, `GT-CFG-06`, `STX-CFG-06`, `TPO-CFG-07`, `TPQ-CFG-04`, `TPQ-CFG-05` | 最低费率边界与拒收已由域 2 全实测 |
| 75 | `tx_pool.min_rbf_rate` | 域 2 | `GT-CFG-04`, `GT-CFG-05`, `STX-CFG-07`, `TPO-CFG-07`, `TPQ-CFG-04`, `TPQ-CFG-05` | RBF 开关与替换阶梯已由域 2 全实测 |
| 76 | `tx_pool.max_tx_verify_cycles` | 域 2 | `GT-CFG-11`, `STX-CFG-10`, `TPO-CFG-09`, `TPQ-CFG-09` | 验证 cycles 上限与大交易分桶已由域 2 全实测 |
| 77 | `tx_pool.max_tx_verify_workers` | 域 2 | `TPO-CFG-09` | 验签 worker 并发与背压已由域 2 全实测 |
| 78 | `tx_pool.max_ancestors_count` | 域 2 | `STX-CFG-09` | `max(1000, cfg)` 下界抬升与祖先链上限已由域 2 全实测 |
| 79 | `tx_pool.keep_rejected_tx_hashes_days` | 域 2 | `GT-CFG-10` | 拒绝记录保留天数与下限钳制已由域 2 全实测 |
| 80 | `tx_pool.keep_rejected_tx_hashes_count` | 域 2 | `GT-CFG-09` | 拒绝记录容量缩容边界已由域 2 全实测 |
| 81 | `tx_pool.persisted_data` | **`CFG` 补齐** | `CFG-ST-02`, `CFG-ST-10` | 默认路径与自定义绝对/相对路径 `SIGTERM` 优雅持久化 + 原地重启恢复 pending 交易全实测 |
| 82 | `tx_pool.recent_reject` | 域 2 | `GT-CFG-06`, `GT-CFG-09`, `GT-CFG-10`, `STX-CFG-10` | 拒绝库持久化与自定义路径已由域 2 全实测 |
| 83 | `tx_pool.expiry_hours` | 域 2 | `GT-CFG-08`, `TPQ-CFG-07` | 过期边界与配置解析已由域 2 全实测 |
| L2 | `tx_pool.max_mem_size` | **`CFG` 补齐** | `CFG-CFG-12` | 遗留静默丢弃键兼容加载与正常出块全实测 |
| L3 | `tx_pool.max_cycles` | **`CFG` 补齐** | `CFG-CFG-12` | 遗留静默丢弃键兼容加载与正常出块全实测 |
| L4 | `tx_pool.max_verify_cache_size` | **`CFG` 补齐** | `CFG-CFG-12` | 遗留弃用键兼容加载与 `v0.100.0` 告警全实测 |
| L5 | `tx_pool.max_conflict_cache_size` | **`CFG` 补齐** | `CFG-CFG-12` | 遗留弃用键兼容加载与 `v0.100.0` 告警全实测 |
| L6 | `tx_pool.max_committed_txs_hash_cache_size` | **`CFG` 补齐** | `CFG-CFG-12` | 遗留弃用键兼容加载与 `v0.100.0` 告警全实测 |
| 84 | `block_assembler.code_hash` | 域 1 | `CMM-CFG-03`, `CMM-CFG-04` | Cellbase 锁定与 `--ba-advanced` 已由域 1 全实测 |
| 85 | `block_assembler.args` | 域 1 + `CFG` | `CMM-CFG-03`, `CMM-CFG-04`, `CFG-OUT-03`, `CFG-OUT-07` | Cellbase args、`init --ba-arg` 与 `stats` 统计已全实测 |
| 86 | `block_assembler.message` | 域 1 | `CMM-CFG-04` | Cellbase witness message 已由域 1 全实测 |
| 87 | `block_assembler.hash_type` | 域 1 | `CMM-CFG-03`, `CMM-CFG-04` | `data`/`type`/`data1`/`data2` 已由域 1 全实测 |
| 88 | `block_assembler.use_binary_version_as_message_prefix` | 域 1 | `CMM-CFG-04` | `true`/`false` 前缀开关对比已由域 1 全实测 |
| 89 | `block_assembler.update_interval_millis` | 域 1 + 域 2 | `CMM-CFG-05`, `TPO-CFG-10` | 模板刷新间隔已由域 1/2 全实测 |
| 90 | `block_assembler.notify` | 域 1 | `CMM-CFG-05` | 本地 HTTP 回调通知已由域 1 全实测 |
| 91 | `block_assembler.notify_scripts` | 域 1 | `CMM-CFG-05` | 外部回调脚本触发已由域 1 全实测 |
| 92 | `block_assembler.notify_timeout_millis` | 域 1 | `CMM-CFG-05` | 慢 HTTP 回调超时控制已由域 1 全实测 |
| 93 | `block_assembler.notify_auth_token` | 域 1 | `CMM-CFG-05` | Bearer 鉴权与首尾空白拒启已由域 1 全实测 |
| 94 | `fee_estimator.algorithm` | **`CFG` 补齐** | `CFG-IN-03`, `CFG-CFG-09` | `ConfirmationFraction`/`WeightUnitsFlow`/`None` 三态启停与 `estimate_fee_rate` 联动 + 非法枚举 fail-fast 全实测 |
| 95 | `notify.new_block_notify_script` | 域 1 + 域 5 | `CMM-CFG-12`, `SUB-CFG-09` | 新块脚本回调入参已由域 1/5 全实测 |
| 96 | `notify.notify_tx_timeout` | 域 5 | `SUB-CFG-08` | `99` 拒启 / `100` 下界已由域 5 全实测 |
| 97 | `notify.script_timeout` | 域 5 | `SUB-CFG-09` | `99` 拒启 / `100` 下界与脚本超时已由域 5 全实测 |
| L7 | `notify.network_alert_notify_script` | **`CFG` 补齐** | `CFG-CFG-13` | 遗留忽略键兼容加载与安全启动全实测 |
| L8 | `notify.notify_alert_timeout` | **`CFG` 补齐** | `CFG-CFG-13` | 遗留键 `100` 放行与 `99` 仍强制 `ExitCode::Config (65)` 拒启全实测 |
| 98 | `indexer_v2.store` | 域 3 | `IDX-CFG-10` | 自定义索引 RocksDB 目录已由域 3 全实测 |
| 99 | `indexer_v2.secondary_path` | 域 3 | `IDX-CFG-10` | 自定义 secondary 目录已由域 3 全实测 |
| 100 | `indexer_v2.poll_interval` | 域 3 | `IDX-CFG-05` | 短/长轮询间隔对照已由域 3 全实测 |
| 101 | `indexer_v2.index_tx_pool` | 域 3 | `IDX-CFG-06` | 未确认交易池索引开关与追平门控已由域 3 全实测 |
| 102 | `indexer_v2.block_filter` | 域 3 | `IDX-CFG-07` | 合法 Rhai 块过滤与语法错拒启已由域 3 全实测 |
| 103 | `indexer_v2.cell_filter` | 域 3 | `IDX-CFG-08` | 合法 Rhai Cell 过滤与语法错拒启已由域 3 全实测 |
| 104 | `indexer_v2.db_background_jobs` | 域 3 | `IDX-CFG-11` | `NonZeroUsize` 合法值与 `0` 拒启已由域 3 全实测 |
| 105 | `indexer_v2.db_keep_log_file_num` | 域 3 | `IDX-CFG-11` | `NonZeroUsize` 合法值与 `0` 拒启已由域 3 全实测 |
| 106 | `indexer_v2.init_tip_hash` | 域 3 | `IDX-CFG-09` | 跳过历史块初始化与高 tip 保护已由域 3 全实测 |
| 107 | `indexer_v2.request_limit` | 域 3 | `IDX-CFG-03`, `IDX-CFG-16` | 上限拦截与默认不限已由域 3 全实测 |
| 108 | `indexer_v2.timeout_limit` | 域 3 | `IDX-CFG-04` | RocksDB Indexer 超时 vs RichIndexer 忽略已由域 3 全实测 |
| 109 | `indexer_v2.rich_indexer.db_type` | 域 3 | `IDX-CFG-12`, `IDX-CFG-13` | SQLite 实跑与 Postgres 驱动解析/不可达 fail-fast 已由域 3 全实测 |
| 110 | `indexer_v2.rich_indexer.store` | 域 3 | `IDX-CFG-12` | 自定义 SQLite 文件路径已由域 3 全实测 |
| 111 | `indexer_v2.rich_indexer.db_name` | 域 3 | `IDX-CFG-13` | Postgres 连接配置解析与不可达 fail-fast 已由域 3 实测（运行需外部 PG） |
| 112 | `indexer_v2.rich_indexer.db_host` | 域 3 | `IDX-CFG-13` | Postgres 连接配置解析与不可达 fail-fast 已由域 3 实测（运行需外部 PG） |
| 113 | `indexer_v2.rich_indexer.db_port` | 域 3 | `IDX-CFG-13` | 代码默认 `8532` 与端口解析已由域 3 实测（运行需外部 PG） |
| 114 | `indexer_v2.rich_indexer.db_user` | 域 3 | `IDX-CFG-13` | Postgres 用户配置解析与 fail-fast 已由域 3 实测（运行需外部 PG） |
| 115 | `indexer_v2.rich_indexer.db_password` | 域 3 | `IDX-CFG-13` | Postgres 口令配置解析与 fail-fast 已由域 3 实测（运行需外部 PG） |
| L9 | `[indexer]` | 域 3 + **`CFG` 补齐** | `IDX-CFG-14`, `CFG-IN-04`, `CFG-CFG-14` | 遗留占位 Section 任意嵌套键值兼容加载全实测 |
| L10 | `[alert_signature]` | **`CFG` 补齐** | `CFG-IN-04`, `CFG-CFG-14` | 遗留占位 Section 任意嵌套键值兼容加载全实测 |

### 3.1 125 键覆盖统计汇总

| 归属分类 | 键数量 | 占比 | 说明 |
| --- | :-: | :-: | --- |
| 域 1–5 原已覆盖（无需重复） | 85 | 68.0% | 含 `ancient`、`store`、`network`、`rpc`、`tx_pool`、`block_assembler`、`notify`、`indexer_v2` 主业务键（表中仅引用域 1–5 原子点） |
| 本域 `CFG-*` 新补齐（原未覆盖） | 28 | 22.4% | `tmp_dir`、`logger.emit_sentry_breadcrumbs`、`sentry.*`(3)、`metrics.exporter`、`memory_tracker.interval`、`db.{path,cache_size,options,options_file}`、`store.cellbase_cache_size`、`network.reuse_port_on_linux`、`network.proxy.proxy_random_auth`、`network.onion.{onion_private_key_path,tor_password,onion_external_port}`、`rpc.threads`、`tx_pool.persisted_data`、`tx_pool.{max_mem_size,max_cycles,max_verify_cache_size,max_conflict_cache_size,max_committed_txs_hash_cache_size}`、`fee_estimator.algorithm`、`notify.{network_alert_notify_script,notify_alert_timeout}`、`[alert_signature]`（表中仅引用 `CFG-*` 原子点） |
| 域 1–5 与 `CFG-*` 协同加固（补齐路径/边界/持久化盲区） | 12 | 9.6% | `data_dir`、`chain.spec`、`logger.{filter,color,log_to_file,log_to_stdout,extra}`、`network.onion.listen_on_onion`、`rpc.{listen_address,modules}`、`block_assembler.args`、`[indexer]`（表中同时引用域 1–5 与 `CFG-*` 原子点） |
| **125 键全量覆盖闭环** | **125 / 125** | **100.0%** | **零遗漏（`85 + 28 + 12 = 125`）；外部服务依赖键均已完成本地解析/fail-fast/安全启停验证并单列标注远端待验** |

---

## 4. Fixture Group 架构与测试文件映射

| 场景组 | 落地文件 | 共享夹具与进程安全策略 | 覆盖原子点 | 数量 | 分级分布 |
| --- | --- | --- | --- | :-: | --- |
| **`FG-CFG-01`**<br>Layer 1 `ckb.toml` 配置矩阵与 Fail-Fast | `test_cases/config_v2/test_ckb_toml_config_matrix.py` | `ConfigNodeFactory` + `ManagedConfigNode`（按用例 `tmp_path` + 独占 `TMPDIR` 隔离 + 动态空闲端口 + `AddrInUse` 有界重试 + `BaseException` 严格收尸 + 零裸 `time.sleep()`） | `CFG-IN-01` ~ `CFG-IN-05`、`CFG-OUT-10`、`CFG-SC-01`、`CFG-SC-02`、`CFG-ST-10`、`CFG-CFG-01` ~ `CFG-CFG-14` | **23** | `L0 (11)` + `L1 (11)` + `L2 (1)` |
| **`FG-CFG-02`**<br>CLI 生命周期、导出导入、崩溃自愈与跨版本兼容 | `test_cases/config_v2/test_cli_lifecycle_and_compat.py` | `ConfigNodeFactory` + `ManagedConfigNode` + 预置源链模块级只读模板（复用于 `export`/`stats`/`replay`/`migrate`）+ 独立破坏性沙箱（`reset-data`/`SIGTERM`/`SIGKILL`/spec 漂移/`v200`↔`v210`） | `CFG-IN-06` ~ `CFG-IN-10`、`CFG-OUT-01` ~ `CFG-OUT-09`、`CFG-SC-03`、`CFG-SC-04`、`CFG-ST-01` ~ `CFG-ST-09` | **25** | `L0 (6)` + `L1 (16)` + `L2 (3)` |

> **双向精确校验**：`23 (FG-CFG-01) + 25 (FG-CFG-02) = 48`；`L0: 11 + 6 = 17`，`L1: 11 + 16 = 27`，`L2: 1 + 3 = 4`。

---

## 5. 复用断言器 `framework/config_asserter.py` 与夹具 `test_cases/config_v2/conftest.py`

- `framework/config_asserter.py`：提供 Prometheus 文本解析与 HTTP 200/`Content-Type` 精确整数对账器（`parse_prometheus_metrics`、`assert_prometheus_http_matches_node`）、`ckb list-hashes` / `ckb stats` / `ckb replay` / `ckb export` JSONL 强结构断言器（含精确文件名、物理行数与完整块对账），以及跨节点/跨重启全状态逐字段对账器（`capture_chain_snapshot`、`assert_chain_snapshots_equal`，覆盖 `tx_index` 与 `get_live_cell`），严格遵守 `.pylintrc`（`max-args=5`、`max-line-length=100`）。
- `test_cases/config_v2/conftest.py`：提供 `resolve_ckb_binary()`（仅经 `CKB_BIN_PATH` 环境变量或默认回退解析，严禁硬编码本地绝对路径）、`run_ckb_cli()`、`run_ckb_cli_bounded()`（非 `with Popen`，`SystemExit` 下无界 `wait(None)` 为 0）、`BoundedRPCClient(RPCClient)` 与 `rpc_call()`（确保含 `tx_pool_builder` 在内的全部 HTTP 发送边界 `timeout=None` 为 0 并支持 `deadline_budget` 钳制）、`ConfigNodeFactory` 与 `ManagedConfigNode`（分离 `stdout`/`stderr` 日志、独占 `TMPDIR`、`127.0.0.1` P2P 绑定、正常启动动态端口 `AddrInUse` 重试、`SIGTERM`/`SIGKILL`/完整 1.5s 观察窗挂起死锁探针、全过程追踪列表与 `wait()` 后置清空的 `BaseException` 绝对回收），以及零裸 `time.sleep()` 的 `wait_until()` 单调截止时间轮询器。

---

## 6. 真实 CKB `0.210.0` 实测验收基线

> **验收归属**：`gpBlockchain/ckb-py-integration-test#128`（`[F.1][Analysis+Impl]`，目标分支 `rewrite/blackbox-v2`）
> **实测 CKB 节点版本**：`ckb 0.210.0 (2488774-dirty 2026-11-05)`（经 `CKB_BIN_PATH` 环境变量注入，零本机路径硬编码）

### 6.1 分级真节点实跑与连续 3 轮全量复跑稳定性结果

| 验收套件 / 门禁 | 实跑 pytest 命令（均经 `CKB_BIN_PATH` 注入） | 用例通过数 | 覆盖原子点（占比） | 实测耗时 | 结论 |
| --- | --- | :---: | :---: | :---: | :-: |
| **L0 Smoke 门禁** | `pytest -o addopts="" -m "domain_config and l0_smoke" -v --durations=5 test_cases/config_v2/` | **36 passed**（27 deselected，0 skipped） | **17 / 48**（35.4%） | **14.48s** | 通过 |
| **L0 + L1 Core 门禁** | `pytest -o addopts="" -m "domain_config and (l0_smoke or l1_core)" -v --durations=5 test_cases/config_v2/` | **59 passed**（4 deselected，0 skipped） | **44 / 48**（91.7%） | **115.95s** | 通过 |
| **连续全量第 1 轮（L0+L1+L2）** | `pytest -o addopts="" -v --durations=10 test_cases/config_v2/` | **63 passed**（0 skipped，0 xfailed） | **48 / 48**（100.0%） | **96.04s** | 通过 |
| **连续全量第 2 轮（L0+L1+L2）** | `pytest -o addopts="" -v --durations=10 test_cases/config_v2/` | **63 passed**（0 skipped，0 xfailed） | **48 / 48**（100.0%） | **96.99s** | 通过 |
| **连续全量第 3 轮（L0+L1+L2）** | `pytest -o addopts="" -v --durations=10 test_cases/config_v2/` | **63 passed**（0 skipped，0 xfailed） | **48 / 48**（100.0%） | **95.56s** | 0 Flake |
| **框架基础门禁回归** | `pytest -o addopts="" -v test_cases/rpc/test_framework_foundation.py` | **35 passed**（0 skipped） | 框架/矩阵脚本基线 | **18.67s** | 通过 |

### 6.2 全质量门禁核验汇总

- **`scripts/check_test_design_matrix.py --strict`**：退出码 `0`，全仓 **`919 / 919 (100.0%)`** 原子点覆盖（原有 871 + 新增 48 个 `CFG-*`），`0 errors`、`0 warnings`；
- **125 键 `ckb.toml` 全量覆盖闭环**：**`125 / 125 (100.0%)`** 明确归属（85 域 1–5 原覆盖 + 28 本域新补齐 + 12 协同加固）；
- **代码格式与静态分析**：`black --check` 全部 6 个文件 unchanged；`pylint --rcfile=.pylintrc --disable=bad-plugin-value` 评分 **`10.00/10`**；
- **Diff 与环境清洁**：`git diff --check origin/rewrite/blackbox-v2...HEAD` 退出码 `0`；连续 3 轮全量零端口冲突、零 wait 超时、零临时目录泄漏；零裸 `time.sleep()`；零本机绝对路径硬编码；零 `._*` AppleDouble 文件；本工作区零残留 `ckb` 进程。
