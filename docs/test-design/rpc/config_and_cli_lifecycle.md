# CKB Layer 1 `ckb.toml` 剩余配置矩阵、CLI 生命周期、崩溃恢复与跨版本兼容源码级黑盒测试分析文档

> **文档性质**：Phase Final `F.1` 黑盒测试分析卡（`docs/test-design/rpc/config_and_cli_lifecycle.md`），对应 `gpBlockchain/ckb-py-integration-test#128`（Parent: `#20`），严格对齐 [`docs/test-design/methodology.md`](../methodology.md) 与 [`docs/test-design/inventory-and-domain-map.md`](../inventory-and-domain-map.md)。
> **覆盖范围（Layer 1 剩余 `ckb.toml` 配置项 + CKB CLI 全核心子命令 + 进程启停/崩溃恢复 + 跨版本模板与链规格兼容门禁）**：
> - **Layer 1 剩余配置补齐**：覆盖 `inventory-and-domain-map.md` 中 21 个 section / 125 个 `ckb.toml` 配置项里所有未被域 1–5 覆盖的剩余现役键与遗留兼容键（`data_dir`、`tmp_dir`、`[logger]` 补充项与 `emit_sentry_breadcrumbs`、`[sentry]`、`[metrics]`、`[memory_tracker]`、`[db]` 全 4 键、`store.cellbase_cache_size`、`network.reuse_port_on_linux`、`network.proxy.proxy_random_auth`、`[network.onion]` 剩余键、`rpc.threads`、`tx_pool.persisted_data` 与 5 个遗留键、`fee_estimator.algorithm`、`[notify]` 2 个遗留键、`[alert_signature]`、`[indexer]`），以及全配置段 TOML 解析/必填校验/类型边界与 `#[serde(deny_unknown_fields)]` 严格/宽容二分真值表。
> - **CLI 子命令与生命周期**：`ckb --version`、`ckb list-hashes`、`ckb init`（`--list-chains`/`--chain`/`--force`/覆写保护/`--import-spec`/`--rpc-port`/`--p2p-port`/`--ba-arg`/`--genesis-message`/`--log-to`）、`ckb run`（`-C`/`--skip-spec-check`/`--overwrite-spec`/`--assume-valid-target`/`--indexer`）、`ckb export` & `ckb import` 数据闭环、`ckb reset-data` 细粒度隔离清理、`ckb replay`、`ckb stats`、`ckb migrate --check` / `--force`。
> - **崩溃恢复与跨版本兼容**：`SIGTERM` 优雅停机与 `tx_pool.persisted_data` 恢复、`SIGKILL` 硬断电自愈与数据零回退、`v200` 与 `v210` 模板向后兼容互连同步，以及非创世 spec 漂移 vs 创世漂移门禁。
> **所属域总图**：[`docs/test-design/domains/config_and_cli.md`](../domains/config_and_cli.md)
> **挂钩域级不变量**：`INV-CFG-01`、`INV-CFG-02`、`INV-CFG-03`、`INV-CFG-04`、`INV-CFG-05`、`INV-CFG-06`、`INV-CFG-07`
> **严格溯源**：全部结构定义、默认值、`serde` 属性、退出码与 CLI 参数语义均核验自冻结源码基线 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a`，并在本地真实 `ckb 0.210.0` 二进制（经 `CKB_BIN_PATH` 注入）实测验证。

---

## 1. 源码真值基准与退出码/Serde 真值表

### 1.1 冻结源码核验路径

| 模块 | 精确源码路径（`nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a`） | 核验要点 |
| --- | --- | --- |
| 顶层配置与遗留转换 | `util/app-config/src/legacy/mod.rs`、`util/app-config/src/app_config.rs` | `CKBAppConfig` 必填/可选字段、`derive_options` 路径锚定规则、`canonicalize_data_dir` |
| 退出码契约 | `util/app-config/src/exit_code.rs` | `Cli = 64`、`Config = 65`、`IO = 66`、`Failure = 113`；`clap` 解析错为 `2`；Rust `panic!` 为 `101` |
| 子系统配置结构 | `util/app-config/src/configs/{db,memory_tracker,notify,rpc,network,fee_estimator,store,indexer,rich_indexer}.rs`、`util/app-config/src/sentry_config.rs`、`util/logger-config/src/lib.rs`、`util/metrics-config/src/lib.rs` | 各结构体 `#[serde(deny_unknown_fields)]` 分布、默认值与自定义反序列化校验（如 `at_least_100`） |
| 运行时服务实现 | `util/metrics-service/src/lib.rs`、`util/memory-tracker/src/{lib,process}.rs`、`util/launcher/src/lib.rs` | Prometheus 仅响应 `GET /`；macOS `track_current_process` 固定日志 `unsupported`；`verify_genesis` 先于 `check_spec` |
| CLI 子命令实现 | `ckb-bin/src/lib.rs`、`ckb-bin/src/subcommand/{init,run,export,import,reset_data,replay,stats,list_hashes,migrate}.rs` | `init.rs:540` base64 编码缺陷、`stats.rs:772/791` 分母少 1、`lib.rs:180-198` 启动失败后 tokio 任务退出死锁 |

### 1.2 `ckb.toml` 各 Section `#[serde(deny_unknown_fields)]` 真值表

| 配置 Section | 源码结构体位置 | `deny_unknown_fields` | 未知键实测行为（CKB `0.210.0`） |
| --- | --- | :---: | --- |
| `(root)` | `util/app-config/src/legacy/mod.rs:27` | **严格启用** | 退出码 `65`，报 `unknown field` |
| `[chain]` | `util/app-config/src/app_config.rs:146` | **严格启用** | 退出码 `65`，报 `unknown field` |
| `[logger]` | `util/logger-config/src/lib.rs:21` | **严格启用** | 退出码 `65`，报 `unknown field` |
| `[sentry]` | `util/app-config/src/sentry_config.rs:11` | **启用**（`with_sentry` 特性开启时） | `0.210.0` 启用 `with_sentry`，退出码 `65`；非 `with_sentry` 构建退化为 `Value` |
| `[metrics]` | `util/metrics-config/src/lib.rs:23` | **严格启用** | 退出码 `65`，报 `unknown field` |
| `[memory_tracker]` | `util/app-config/src/configs/memory_tracker.rs:5` | **严格启用** | 退出码 `65`，报 `unknown field` |
| `[db]` | `util/app-config/src/configs/db.rs:7` | **严格启用** | 退出码 `65`，报 `unknown field` |
| `[store]` | `util/app-config/src/legacy/store.rs:4` | **严格启用** | 退出码 `65`，报 `unknown field`（遗留 `cellbase_cache_size` 在白名单内并告警） |
| `[network]` | `util/app-config/src/configs/network.rs:19` | **严格启用** | 退出码 `65`，报 `unknown field` |
| `[network.onion]` | `util/app-config/src/configs/network.rs:132` | **严格启用** | 退出码 `65`，报 `unknown field` |
| `[network.sync.header_map]` | `util/app-config/src/configs/network.rs:193` | **严格启用** | 退出码 `65`，报 `unknown field` |
| `[rpc]` | `util/app-config/src/configs/rpc.rs:26` | **严格启用** | 退出码 `65`，报 `unknown field`（注：`[rpc]` 无 TLS 配置字段） |
| `[tx_pool]` | `util/app-config/src/legacy/tx_pool.rs:21` | **严格启用** | 退出码 `65`，报 `unknown field`（5 个遗留键在白名单内） |
| `[block_assembler]` | `util/app-config/src/configs/tx_pool.rs:53` | **严格启用** | 退出码 `65`，报 `unknown field` |
| `[fee_estimator]` | `util/app-config/src/configs/fee_estimator.rs:5` | **严格启用** | 退出码 `65`，报 `unknown field` |
| `[notify]` | `util/app-config/src/configs/notify.rs:4` | **严格启用** | 退出码 `65`，报 `unknown field`（`notify_alert_timeout` 仍强制 `>= 100`） |
| `[indexer_v2]` / `[indexer_v2.rich_indexer]` | `configs/indexer.rs:9`、`configs/rich_indexer.rs:28` | 宽容（未启用） | 静默忽略未知键，退出码 `0` |
| `[network.proxy]` | `configs/network.rs:117` | 宽容（未启用） | 静默忽略未知键，退出码 `0` |
| `[indexer]` / `[alert_signature]` | `legacy/mod.rs:52,63` | 宽容（`Option<Value>`） | 任意嵌套键值均静默忽略，退出码 `0` |

### 1.3 CLI 退出码与 `check_spec` / `verify_genesis` 真值表

| 场景 | 触发条件 | 源码位置 | 真实 CKB `0.210.0` 行为与 Oracle |
| --- | --- | --- | --- |
| 语法/字段/类型/未知键错 | `ckb.toml` 解析失败 | `exit_code.rs:29` | 退出码 `65`（`Config Error:`） |
| 缺 `ckb.toml` / 缺 spec 文件 | 未初始化目录或缺失 `specs/dev.toml` | `app_config.rs:221,390` | 退出码 `65`（`Not a CKB directory` / `No such file`） |
| `ckb init` 已有文件无 `--force` | `Resource::exported_in(&root_dir)` | `init.rs:380-391` | 退出码 `113`（`Config files already exist; use --force to overwrite.`），原文件字节不变 |
| `ckb init --import-spec -` | stdin base64 导入 spec | `init.rs:532-541` | **`FIND-CFG-01` 上游缺陷**：误调用 `encode` 致退出码 `65` |
| `ckb migrate --check` | DB 版本已最新（`Ordering::Equal`） | `migrate.rs:638-645` | 退出码 `64`（`ExitCode::Cli`；返回 `0` 仅表示需要迁移） |
| `ckb stats` 越界/反序 | `from >= to` / `to > tip` | `stats.rs:735,748` | `from >= to` 退出 `64`；`to > tip` 退出 `66`；正常输出锁定 `FIND-CFG-02` 分母少 1 缺陷 |
| `rpc.threads = 0` / 非法 `db.options` / 缺 `db.options_file` | 运行期初始化 unwrap 崩溃 | `native.rs:88`、`db.rs:122` | **`FIND-CFG-07`**：触发 Rust `panic!`（退出码 `101`）而非 `ExitCode::Config (65)` |
| 非创世 spec 变更（默认 `run`） | `stored_spec_hash != chain_spec_hash` | `launcher/src/lib.rs:175` | 打印 `chain_spec_hash mismatch` 后因 **`FIND-CFG-06`** 在 `Waiting for all tokio tasks to exit...` 死锁 |
| 非创世 spec 变更 + `--skip-spec-check` | 跳过校验但不覆写 DB | `launcher/src/lib.rs:170` | 正常启动且保留全部块；撤去参数后再次 `run` 仍触发 `chain_spec_hash mismatch` |
| 非创世 spec 变更 + `--overwrite-spec` | 覆写 DB 中 `chain_spec_hash` | `launcher/src/lib.rs:163-169` | 正常启动并持久化新 hash（日志锁定 `FIND-CFG-03` 打印 `to true`）；后续默认 `run` 成功 |
| 创世参数变更 + `--skip-spec-check` / `--overwrite-spec` | `init_snapshot` / `verify_genesis` 失败 | `launcher/src/lib.rs:232` | 强制拒启并报 `GenesisMismatch`（同样命中 `FIND-CFG-06` 退出死锁） |

---

## 2. 原子测试点全量定义表（`CFG-*` 五维矩阵）

### 2.1 入参、TOML 解析与 Fail-Fast 边界（`CFG-IN-*`）

本节共 10 个原子测试点（`CFG-IN-01` ~ `CFG-IN-10`）：

| 原子点 ID | 测试目标与边界条件 | 挂钩不变量 | 强业务/状态 Oracle（禁止弱断言） | 回归分级 | 归属文件 |
| --- | --- | --- | --- | :-: | --- |
| `CFG-IN-01` | 语法损坏 TOML（未闭合引号、非法表头、截断键值） | `INV-CFG-01` | 退出码精确为 `65`（`ExitCode::Config`），stderr 含 `Config Error` 及 TOML 解析错误细节 | `L0` | `test_ckb_toml_config_matrix.py` |
| `CFG-IN-02` | 缺失必填顶级与子表字段（`data_dir`、`[chain]`/`chain.spec`、`[logger]`、`[network]`、`[rpc]`/`rpc.listen_address`/`rpc.modules`、`[tx_pool]`） | `INV-CFG-01` | 每项退出码精确为 `65`，stderr 精确包含 `missing field` 与对应缺失字段名 | `L0` | `test_ckb_toml_config_matrix.py` |
| `CFG-IN-03` | 配置值类型错、无符号溢出与非法枚举（`memory_tracker.interval` 负数/字符串、`db.cache_size` 负数、`rpc.threads` 字符串、`logger.emit_sentry_breadcrumbs` 非布尔、`network.reuse_port_on_linux` 非布尔、`network.proxy.proxy_random_auth` 非布尔、`network.onion.onion_external_port = 70000`、`fee_estimator.algorithm = "InvalidAlgo"`、`rpc.modules = ["UnknownMod"]`） | `INV-CFG-01` | 全部退出码精确为 `65`，stderr 精准包含类型不匹配/溢出或 `unknown variant` 诊断 | `L0` | `test_ckb_toml_config_matrix.py` |
| `CFG-IN-04` | 全配置段 `#[serde(deny_unknown_fields)]` 严格/宽容二分验证（16 个严格段含 `[network.onion]`、`[network.sync.header_map]` 与 `[rpc]` 非法 `tls_cert` 均返 `65` 且报 `unknown field`；5 个宽容段静默忽略且返 `0`） | `INV-CFG-01` | 逐段断言退出码与精确字段名；宽容段通过 `list-hashes` 完整解析并输出有效 `spec_hash` | `L0` | `test_ckb_toml_config_matrix.py` |
| `CFG-IN-05` | 缺失 `ckb.toml` 的空目录与缺失 `specs/dev.toml` 的目录启动/解析 fail-fast | `INV-CFG-01`, `INV-CFG-02` | 缺 `ckb.toml` 退出 `65` 且报 `Not a CKB directory`；缺 `specs/dev.toml` 退出 `65` 且精确报 `ChainSpec: file not found` | `L0` | `test_ckb_toml_config_matrix.py` |
| `CFG-IN-06` | `ckb init` 非法 `--chain` 名与非 dev 链传 `--genesis-message` 快速失败 | `INV-CFG-04` | 非法 `--chain` 退出 `2`（clap 校验）且不生成任何文件；`--chain testnet --genesis-message foo` 退出 `113` 且报 `only works for dev chains` | `L0` | `test_cli_lifecycle_and_compat.py` |
| `CFG-IN-07` | `ckb stats` 非法区间（`from >= to`、`to > tip`）与 `ckb replay` 非法/缺失 `--tmp-target` 快速失败 | `INV-CFG-04` | `stats` 满足 `from >= to` 退出 `64`、`to > tip` 退出 `66`；`replay` 不存在 `--tmp-target` 退出 `113` 并报 `does not exist or not directory`，缺 `--tmp-target` 退出 `2` | `L1` | `test_cli_lifecycle_and_compat.py` |
| `CFG-IN-08` | `ckb import` 损坏/截断 JSONL、非法 JSON 与异链规格导出文件拒收且零污染 | `INV-CFG-05` | 3 类非法输入均退出 `113`（含 `Import error:`）；启动空白目标节点验证 `get_tip_block_number() == 0` 且创世哈希不变 | `L1` | `test_cli_lifecycle_and_compat.py` |
| `CFG-IN-09` | `ckb run --assume-valid-target` 非法哈希快速失败（退出 `2`）与合法零哈希/指定区块哈希生效 | `INV-CFG-04` | 非法十六进制/短哈希退出 `2`；合法零哈希与指定 32 字节哈希启动后 `sync_state().assume_valid_target` 精确匹配入参 | `L1` | `test_cli_lifecycle_and_compat.py` |
| `CFG-IN-10` | `ckb init --import-spec -` stdin base64 规格导入哨兵（锁定 `FIND-CFG-01`） | `INV-CFG-04` | 标记 `@pytest.mark.known_ckb_bug("FIND-CFG-01")`：断言当前退出 `65` 且落盘 `specs/dev.toml` 被双重 base64 编码导致 TOML 解析失败 | `L1` | `test_cli_lifecycle_and_compat.py` |

### 2.2 CLI 输出契约与运行产物对账（`CFG-OUT-*`）

本节共 10 个原子测试点（`CFG-OUT-01` ~ `CFG-OUT-10`）：

| 原子点 ID | 测试目标与边界条件 | 挂钩不变量 | 强业务/状态 Oracle（禁止弱断言） | 回归分级 | 归属文件 |
| --- | --- | --- | --- | :-: | --- |
| `CFG-OUT-01` | `ckb --version` 精确版本号格式解析与节点 RPC `local_node_info().version` 对账 | `INV-CFG-04` | 严格匹配 `^ckb \d+\.\d+\.\d+`，去掉 `ckb ` 前缀后与运行节点 `local_node_info()["version"]` 逐字节相等 | `L0` | `test_cli_lifecycle_and_compat.py` |
| `CFG-OUT-02` | `ckb init --list-chains` 输出精确链名清单 | `INV-CFG-04` | 退出码 `0`，stdout 行列表严格等于 `["mainnet", "testnet", "preview", "staging", "dev"]` | `L0` | `test_cli_lifecycle_and_compat.py` |
| `CFG-OUT-03` | `ckb init --chain dev` / `testnet` / `mainnet` 产物结构、端口、`--ba-arg` 与 `--log-to` 校验 | `INV-CFG-04` | 校验 `ckb.toml`、`ckb-miner.toml`、`default.db-options` 存在且可被 TOML 解析；`dev` 生成 `specs/dev.toml` 且 `chain.spec.file == "specs/dev.toml"`，`testnet`/`mainnet` 为 `bundled`；端口、`block_assembler.args` 与 `log_to_file`/`log_to_stdout` 严格匹配参数 | `L0` | `test_cli_lifecycle_and_compat.py` |
| `CFG-OUT-04` | `ckb list-hashes`（`-f json`、`-f toml`、`-b/--bundled`）与实跑节点创世哈希逐字节对账 | `INV-CFG-04` | JSON 与 TOML 输出解析一致，含 `spec_hash`/`genesis`/`cellbase`/`system_cells`/`dep_groups` 完整 Schema；`dev` 的 `genesis` 严格等于活节点 `get_block_hash("0x0")`；`-b` 含全部 5 条内置链 | `L0` | `test_cli_lifecycle_and_compat.py` |
| `CFG-OUT-05` | `ckb init` 无 `--force` 覆写保护 vs `--force` 覆写及 `--import-spec <file>` 外部规格导入 | `INV-CFG-04` | 无 `--force` 退出 `113` 且原 `ckb.toml` SHA256 与字节内容 100% 未变；`--force` 退出 `0` 且端口更新生效；`--import-spec <file>` 复制自定义 spec 并以该自定义创世哈希成功启动节点 | `L0` | `test_cli_lifecycle_and_compat.py` |
| `CFG-OUT-06` | `ckb export --target <dir>` 全量与 `--from`/`--to` 区间导出 JSONL 结构与内容对账 | `INV-CFG-05` | 生成 `<chain>-<from>-<to>.jsonl`，行数精确等于 `to - from + 1`，每行含 `header`/`uncles`/`transactions`/`proposals`，块高连续且每块哈希/交易数与源节点一致 | `L1` | `test_cli_lifecycle_and_compat.py` |
| `CFG-OUT-07` | `ckb stats --from 1 --to N` 离线链统计输出与矿工脚本/消息字段校验（锁定 `FIND-CFG-02`） | `INV-CFG-04` | 断言 `uncle_rate: 0/<N-1>(0)`、`by_miner_script` 的 `total == N` 且 `args`/`code_hash`/`hash_type` 精确匹配 `[block_assembler]`；标记 `@pytest.mark.known_ckb_bug("FIND-CFG-02")` 锁定当前 `100.0 * N / (N - 1)` 百分比公式 | `L1` | `test_cli_lifecycle_and_compat.py` |
| `CFG-OUT-08` | `ckb replay --tmp-target <dir> --profile 1 <N>` 与 `--sanity-check` 离线重放校验 | `INV-CFG-04` | 两者均退出 `0`；`--profile` 输出精确包含 `re-process blocks 1..<N>` 及与实际用户交易总数一致的 `txs:<count>`；临时目录清理干净 | `L1` | `test_cli_lifecycle_and_compat.py` |
| `CFG-OUT-09` | `ckb migrate --check` 与 `ckb migrate --force` 在已初始化最新数据库上的退出码与数据保护 | `INV-CFG-04` | `--check` 严格返回 `64`（`ExitCode::Cli`）；`--force` 返回 `0`；随后重启节点 `tip_number` 与 `tip_hash` 零变化 | `L1` | `test_cli_lifecycle_and_compat.py` |
| `CFG-OUT-10` | Prometheus `[metrics]` HTTP `GET /` 指标与节点状态实时对账 + `GET /metrics` / `POST /` 404 契约（`FIND-CFG-04`） | `INV-CFG-03` | `GET /` 返 `200`、`text/plain; version=0.0.4`，解析 `ckb_chain_tip` 与 `get_tip_block_number()` 严格相等、挖块后同步递增、`ckb_tx_pool_entry{type="pending"}` 与入池笔数一致；`GET /metrics` 与 `POST /` 返 `404 Page Not Found` | `L1` | `test_ckb_toml_config_matrix.py` |

### 2.3 尺度与运行期边界（`CFG-SC-*`）

本节共 4 个原子测试点（`CFG-SC-01` ~ `CFG-SC-04`）：

| 原子点 ID | 测试目标与边界条件 | 挂钩不变量 | 强业务/状态 Oracle（禁止弱断言） | 回归分级 | 归属文件 |
| --- | --- | --- | --- | :-: | --- |
| `CFG-SC-01` | `db.cache_size = 0`（8MB 内部回退）与显式非默认小值（`16777216`）持续读写一致性 | `INV-CFG-02`, `INV-CFG-03` | 两种配置均可冷启、挖出多块、提交真实转账交易至 `committed`，重启后区块哈希与 `get_live_cell` 状态 100% 一致 | `L1` | `test_ckb_toml_config_matrix.py` |
| `CFG-SC-02` | `rpc.threads = 1` 单线程并发 RPC 压测与 `rpc.threads = 2` 启动日志线程数精确核验 | `INV-CFG-03` | 日志精确出现 `run rpc server with 1 threads` / `with 2 threads`；`threads = 1` 下 16 并发 RPC 请求全部成功且与串行结果完全一致 | `L1` | `test_ckb_toml_config_matrix.py` |
| `CFG-SC-03` | 多高度（>= 12 块）+ 多笔多输出用户交易链 `export` → `import --num-threads 2` 全量状态对账 | `INV-CFG-05` | 多线程导入后逐块核对 `0..=tip` 全部区块哈希、每笔用户交易输入/输出/witness 与 `get_live_cell`（`live` + `dead`）100% 逐字段相等 | `L2` | `test_cli_lifecycle_and_compat.py` |
| `CFG-SC-04` | 连续 2 轮活跃写入期间 `SIGKILL` 硬杀与原地重启自愈稳定性 | `INV-CFG-06` | 每轮 `SIGKILL`（退出 `-9`）后均无需手删锁文件即自愈重启，高度绝不低于强杀前最后一次确认高度，累计区块头哈希链连续且新交易可继续打包确认 | `L2` | `test_cli_lifecycle_and_compat.py` |

### 2.4 状态转换、崩溃恢复与跨版本兼容（`CFG-ST-*`）

本节共 10 个原子测试点（`CFG-ST-01` ~ `CFG-ST-10`）：

| 原子点 ID | 测试目标与边界条件 | 挂钩不变量 | 强业务/状态 Oracle（禁止弱断言） | 回归分级 | 归属文件 |
| --- | --- | --- | --- | :-: | --- |
| `CFG-ST-01` | `ckb export` → 全新空白目标节点 `ckb import` 端到端全状态闭环（>= 10 块 + 用户交易 + Cell 状态） | `INV-CFG-05` | 目标节点启动后 `tip_number`、`tip_hash`、全高度 `get_block_hash`、全部已提交交易及 `get_live_cell`（新输出 `live`、已花费输入 `dead`）与源节点 100% 逐字段一致 | `L1` | `test_cli_lifecycle_and_compat.py` |
| `CFG-ST-02` | 优雅停机 `SIGTERM`（退出码 `0`）原地重启：主链 + `tx_pool.persisted_data` 待确认交易完整恢复 | `INV-CFG-06` | 停机退出码为 `0` 且 `data/tx_pool/persisted_data` 非空落盘；重启后 `tip_number`/`tip_hash`/Cell 一致且 pending 交易仍在 `get_raw_tx_pool()`，继续挖块后该交易推进至 `committed` | `L1` | `test_cli_lifecycle_and_compat.py` |
| `CFG-ST-03` | 强制崩溃 `SIGKILL`（退出码 `-9`）原地重启：RocksDB 自愈、已落盘链零回退且可持续出块交易 | `INV-CFG-06` | 强杀后原地重启无需干预即就绪，已确认 `tip_number`、`tip_hash`、全高度块哈希与已确认交易/Cell 零损坏，随后可继续挖块并提交新交易至 `committed` | `L1` | `test_cli_lifecycle_and_compat.py` |
| `CFG-ST-04` | `ckb reset-data --force` 细粒度标志隔离矩阵（`--database`、`--network-peer-store`、`--network-secret-key`、`--network`、`--indexer`、`--logs`、`--all`） | `INV-CFG-06` | 每种标志运行后断言目标目录/文件已被彻底删除，且所有非目标子目录（含 `data/tx_pool`、`db`、`network`、`indexer`、`logs` 中未被选定项）字节与存在性 100% 保留；`--all` 清空整个 `data/`（含 `tx_pool`） | `L1` | `test_cli_lifecycle_and_compat.py` |
| `CFG-ST-05` | 非创世 `specs/dev.toml` 参数漂移后默认 `ckb run` 拒绝启动（锁定 `FIND-CFG-06`） | `INV-CFG-07` | 标记 `@pytest.mark.known_ckb_bug("FIND-CFG-06")`：捕获精确 `chain_spec_hash mismatch: Config(...), storage(...)` 报错并验证服务绝不进入就绪态，同时安全回收阻塞于 tokio 退出的子进程 | `L1` | `test_cli_lifecycle_and_compat.py` |
| `CFG-ST-06` | 非创世 spec 漂移后 `ckb run --skip-spec-check` 临时放行且不覆写库中 spec hash | `INV-CFG-07` | 带 `--skip-spec-check` 启动成功、原 `tip_number`/`tip_hash` 完整保留；停止后不带该参数重启仍触发 `chain_spec_hash mismatch` | `L1` | `test_cli_lifecycle_and_compat.py` |
| `CFG-ST-07` | 非创世 spec 漂移后 `ckb run --overwrite-spec` 覆写持久化（锁定 `FIND-CFG-03`）且后续默认启动恢复 | `INV-CFG-07` | 带 `--overwrite-spec` 启动成功且日志出现 `Overwrite chain spec hash from ... to true`（`FIND-CFG-03`）；优雅停机后不带任何 flag 默认 `ckb run` 干净启动并保留全链高度 | `L1` | `test_cli_lifecycle_and_compat.py` |
| `CFG-ST-08` | 创世参数漂移（修改 `genesis.genesis_cell.message`）在 `--skip-spec-check` 与 `--overwrite-spec` 下均被 `GenesisMismatch` 强制拦截（锁定 `FIND-CFG-06`） | `INV-CFG-07` | 两种 flag 均捕获 `GenesisMismatch(expected: ..., actual: ...)` 且绝不暴露 RPC，安全回收进程 | `L1` | `test_cli_lifecycle_and_compat.py` |
| `CFG-ST-09` | 跨版本配置模板 `source/template/ckb/v200/ckb.toml.j2` vs `v210/ckb.toml.j2` 在 `0.210.0` 同启、P2P 互连与双向同步一致 | `INV-CFG-07` | A（`v200`）与 B（`v210`）均干净启动并建立双向 P2P；A 挖块+确认交易后 B 追平至完全相同的 `tip_number`/`tip_hash`/Live Cell；随后 B 挖块 A 反向追平一致 | `L2` | `test_cli_lifecycle_and_compat.py` |
| `CFG-ST-10` | 自定义 `tx_pool.persisted_data` 路径与 `SIGTERM` 重启恢复待确认交易闭环 | `INV-CFG-02`, `INV-CFG-06` | 配置自定义绝对/相对 `tx_pool.persisted_data`，优雅停机后断言文件生成于自定义路径（默认 `data/tx_pool/persisted_data` 不存在），重启后待确认交易完整恢复并可打包上链 | `L2` | `test_ckb_toml_config_matrix.py` |

### 2.5 Layer 1 剩余 `ckb.toml` 配置矩阵（`CFG-CFG-*`）

本节共 14 个原子测试点（`CFG-CFG-01` ~ `CFG-CFG-14`）：

| 原子点 ID | 测试目标与边界条件 | 挂钩不变量 | 强业务/状态 Oracle（禁止弱断言） | 回归分级 | 归属文件 |
| --- | --- | --- | --- | :-: | --- |
| `CFG-CFG-01` | 顶层 `data_dir`（相对 vs 绝对）、`tmp_dir`（相对 vs 绝对）与 `-C <dir>` 工作目录解析（锁定 `FIND-CFG-08`） | `INV-CFG-02` | 验证 `data_dir` 相对 `-C` 锚定、`db`/`network`/`tx_pool` 落盘位置精确匹配；标记 `@pytest.mark.known_ckb_bug("FIND-CFG-08")` 锁定相对 `tmp_dir` 未拼接 `root_dir` 而落于 `cwd` 的上游缺陷 | `L0` | `test_ckb_toml_config_matrix.py` |
| `CFG-CFG-02` | `[db]` 自定义 `db.path`（相对与绝对路径）RocksDB 落盘隔离验证 | `INV-CFG-02` | 节点启动产块后自定义 `db.path` 下存在 RocksDB `CURRENT`/`MANIFEST-*`，默认 `<data_dir>/db` 未创建；重启后链高度从自定义路径完整恢复 | `L0` | `test_ckb_toml_config_matrix.py` |
| `CFG-CFG-03` | `[db]` `db.options`（合法 vs 非法 option）与 `db.options_file`（自定义文件 vs 缺失/损坏文件 + 删除 `default.db-options` 自动补建） | `INV-CFG-01`, `INV-CFG-02` | 合法 `max_open_files = "256"` 与自定义 `options_file` 正常启动；删除 `default.db-options` 启动自动重建；非法 option 与缺失/损坏 `options_file` 退出 `101` 报 `failed to set database option` / `failed to load the options file`（`FIND-CFG-07`） | `L1` | `test_ckb_toml_config_matrix.py` |
| `CFG-CFG-04` | `[metrics]` `metrics.exporter` 启用（随机本地端口）vs 省略禁用（零端口暴露）vs 非法 exporter 名称 / 非法 `listen_address` fail-fast | `INV-CFG-01`, `INV-CFG-03` | 启用后 TCP 监听且 `GET /` 返 `200`；省略 `[metrics]` 时日志无 `Start prometheus exporter` 且无端口监听；非法名称（`"bad name!"`）与非法地址（`"not-an-addr"`）均退出 `65` 报 `Config Error` | `L1` | `test_ckb_toml_config_matrix.py` |
| `CFG-CFG-05` | `[memory_tracker]` `interval = 0`（禁用）与 `interval = 1`（启用）真实启停与平台日志契约（`FIND-CFG-05`） | `INV-CFG-03` | 两种配置均干净启动并正常出块；macOS 日志精确含 `track current process: unsupported`（Linux 区分 `disable`/`enable`） | `L1` | `test_ckb_toml_config_matrix.py` |
| `CFG-CFG-06` | `[sentry]` `dsn`（空串 / 本地不可达合法 DSN / 畸形 DSN 降级）、`org_ident`、`org_contact` 与 `logger.emit_sentry_breadcrumbs`（`true`/`false`）本地解析启停 | `INV-CFG-01`, `INV-CFG-03` | 空串与畸形 DSN 均不阻断启动（日志 `sentry is disabled`）；合法格式本地不可达 DSN + `org_ident`/`org_contact` + `emit_sentry_breadcrumbs = true` 离线干净启动无外网依赖 | `L1` | `test_ckb_toml_config_matrix.py` |
| `CFG-CFG-07` | `[logger]` 补充行为矩阵：`log_to_file = false` 禁写文件、`log_to_stdout = false` 静默 stdout、`color = false` 无 ANSI 转义、`[logger.extra.<name>]` 额外日志文件及 `CKB_LOG` 环境变量覆盖 `filter` | `INV-CFG-03` | `log_to_file = false` 时 `data/logs/run.log` 不存在；`log_to_stdout = false` 时 stdout 为空；`color = false` 时输出不含 `\x1b[`；`extra` 生成 `data/logs/<name>.log`；`CKB_LOG=info` 覆盖 `filter = "off"` | `L1` | `test_ckb_toml_config_matrix.py` |
| `CFG-CFG-08` | `[rpc]` `rpc.threads`（合法值 vs `threads = 0` 触发 `FIND-CFG-07` panic 退出 `101`）与 `rpc.listen_address` 非法地址 / 端口占用 fail-fast | `INV-CFG-01`, `INV-CFG-03` | `threads = 0` 退出 `101` 报 `Worker threads cannot be set to 0`；非法 `listen_address` 与已占用端口均启动失败并输出地址解析/占用错误 | `L1` | `test_ckb_toml_config_matrix.py` |
| `CFG-CFG-09` | `[fee_estimator]` `algorithm = "ConfirmationFraction"` vs `"WeightUnitsFlow"` vs 省略（`None`）三态真实启动与 `estimate_fee_rate` RPC 联动 | `INV-CFG-03` | 三种配置均干净启动并可出块；启用两种算法时 `estimate_fee_rate("medium_priority")` 返回合法 RPC 响应（无算法配置时返回合理费率/不可用错误且与启用态可区分） | `L1` | `test_ckb_toml_config_matrix.py` |
| `CFG-CFG-10` | `[network]` 未覆盖横切项：`network.reuse_port_on_linux`、`network.proxy.proxy_random_auth`、`network.onion.{onion_private_key_path,tor_password,onion_external_port}` 本地解析启停 | `INV-CFG-01`, `INV-CFG-03` | 全项组合（`listen_on_onion = false` 无需外部 Tor/SOCKS5）干净启动，`local_node_info()` 正常返回有效 `node_id` 与监听地址 | `L1` | `test_ckb_toml_config_matrix.py` |
| `CFG-CFG-11` | 遗留键 `store.cellbase_cache_size` 向后兼容加载与弃用告警验证 | `INV-CFG-01` | 退出码正常启动并可出块；stderr 精确输出 `WARN: the option "store.cellbase_cache_size" in configuration files is deprecated since v0.100.0.` | `L0` | `test_ckb_toml_config_matrix.py` |
| `CFG-CFG-12` | 遗留 `[tx_pool]` 5 键（`max_mem_size`/`max_cycles`/`max_verify_cache_size`/`max_conflict_cache_size`/`max_committed_txs_hash_cache_size`）向后兼容加载 | `INV-CFG-01` | 节点干净启动并正常出块；后 3 项精确输出 `deprecated since v0.100.0.` 告警，前 2 项静默忽略无报错 | `L0` | `test_ckb_toml_config_matrix.py` |
| `CFG-CFG-13` | 遗留 `[notify]` 2 键（`network_alert_notify_script`、`notify_alert_timeout`）兼容加载与 `>= 100` 强校验边界 | `INV-CFG-01` | `notify_alert_timeout = 100` 与 `network_alert_notify_script` 正常启动；`notify_alert_timeout = 99` 依然以退出码 `65` 拒启并报 `a value at least 100` | `L0` | `test_ckb_toml_config_matrix.py` |
| `CFG-CFG-14` | 遗留占位 Section `[alert_signature]` 与 `[indexer]` 任意嵌套配置向后兼容加载 | `INV-CFG-01` | 同时配置含嵌套字段的 `[alert_signature]` 与 `[indexer]` 时节点正常启动并响应 `get_tip_block_number` | `L0` | `test_ckb_toml_config_matrix.py` |

---

## 3. 原子点数量精确核对

| 分类 | ID 区间 | L0 Smoke | L1 Core | L2 Full | **小计** |
| --- | --- | :-: | :-: | :-: | :-: |
| 入参 / Fail-Fast (`IN`) | `CFG-IN-01` ~ `CFG-IN-10` | 6 | 4 | 0 | 10 |
| 出参 / CLI 产物 (`OUT`) | `CFG-OUT-01` ~ `CFG-OUT-10` | 5 | 5 | 0 | 10 |
| 尺度与边界 (`SC`) | `CFG-SC-01` ~ `CFG-SC-04` | 0 | 2 | 2 | 4 |
| 状态 / 崩溃 / 兼容 (`ST`) | `CFG-ST-01` ~ `CFG-ST-10` | 0 | 8 | 2 | 10 |
| 剩余配置矩阵 (`CFG`) | `CFG-CFG-01` ~ `CFG-CFG-14` | 6 | 8 | 0 | 14 |
| **合计** | **`CFG-IN-01` ~ `CFG-CFG-14`** | **17** | **27** | **4** | **48** |

> **算术精确核对**：全文共 **48 个** 原子测试点（`10 + 10 + 4 + 10 + 14 = 48`；分级：`17 L0 + 27 L1 + 4 L2 = 48`）。
