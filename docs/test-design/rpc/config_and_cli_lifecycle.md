# CKB Layer 1 `ckb.toml` 剩余配置矩阵、CLI 生命周期、崩溃恢复与跨版本兼容源码级黑盒测试分析文档

> **用例定位**：原子点末列列出实际 pytest 节点、参数及关键断言；同一行的各个分支共同验证该点。[读取与校验](../verify-ckb-py.md#case-links)。存量审计和 FG 规划不是当前用例清单。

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
| 非创世 spec 变更 + `--overwrite-spec` | 覆写 DB 中 `chain_spec_hash` | `launcher/src/lib.rs:163-169`、`run.rs:260-261` | 正常启动并持久化新 hash（`FIND-CFG-03`：因 `build_shared()` 早于 `ckb_logger_service::init()`，误打印 `to true` 的覆写日志在运行期被静默丢弃）；后续不带 flag 默认 `ckb run` 成功且保留全链 |
| 创世参数变更 + `--skip-spec-check` / `--overwrite-spec` | `init_snapshot` / `verify_genesis` 失败 | `launcher/src/lib.rs:232` | 强制拒启并报 `GenesisMismatch`（同样命中 `FIND-CFG-06` 退出死锁） |

---

## 2. 原子测试点全量定义表（`CFG-*` 五维矩阵）

### 2.1 入参、TOML 解析与 Fail-Fast 边界（`CFG-IN-*`）

本节共 10 个原子测试点（`CFG-IN-01` ~ `CFG-IN-10`）：

| 原子点 ID | 测试目标与边界条件 | 挂钩不变量 | 强业务/状态 Oracle（禁止弱断言） | 回归分级 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | :-: | --- |
| `CFG-IN-01` | 语法损坏 TOML（未闭合引号、非法表头、截断键值） | `INV-CFG-01` | 退出码精确为 `65`（`ExitCode::Config`），stderr 含 `Config Error` 及 TOML 解析错误细节 | `L0` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_in_01_corrupted_toml_syntax_fail_fast` `[unterminated_string]` `[malformed_section_header]` `[truncated_key_value]` → `'Config Error:' in res.stderr` |
| `CFG-IN-02` | 缺失必填顶级与子表字段（`data_dir`、`[chain]`/`chain.spec`、`[logger]`、`[network]`、`[rpc]`/`rpc.listen_address`/`rpc.modules`、`[tx_pool]`） | `INV-CFG-01` | 每项退出码精确为 `65`，stderr 精确包含 `missing field` 与对应缺失字段名 | `L0` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_in_02_missing_required_fields_fail_fast` `[data_dir]` `[chain]` `[chain.spec]` `[logger]` `[network]` `[rpc]` `[rpc.listen_address]` `[rpc.modules]` `[tx_pool]` → `res.returncode == EXIT_CONFIG` |
| `CFG-IN-03` | 配置值类型错、无符号溢出与非法枚举（`memory_tracker.interval` 负数/字符串、`db.cache_size` 负数、`rpc.threads` 字符串、`logger.emit_sentry_breadcrumbs` 非布尔、`network.reuse_port_on_linux` 非布尔、`network.proxy.proxy_random_auth` 非布尔、`network.onion.onion_external_port = 70000`、`fee_estimator.algorithm = "InvalidAlgo"`、`rpc.modules = ["UnknownMod"]`） | `INV-CFG-01` | 全部退出码精确为 `65`，stderr 精准包含类型不匹配/溢出或 `unknown variant` 诊断 | `L0` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_in_03_type_mismatch_overflow_and_invalid_enum` `[memory_tracker_negative]` `[memory_tracker_string]` `[db_cache_size_negative]` `[rpc_threads_string]` `[logger_emit_sentry_non_bool]` `[network_reuse_port_non_bool]` `[proxy_random_auth_non_bool]` `[onion_port_u16_overflow]` `[fee_estimator_invalid_enum]` `[rpc_unknown_module]` → `res.returncode == EXIT_CONFIG` |
| `CFG-IN-04` | 全配置段 `#[serde(deny_unknown_fields)]` 严格/宽容二分验证（16 个严格段含 `[network.onion]`、`[network.sync.header_map]` 与 `[rpc]` 非法 `tls_cert` 均返 `65` 且报 `unknown field`；5 个宽容段静默忽略且返 `0`） | `INV-CFG-01` | 逐段断言退出码与精确字段名；宽容段通过 `list-hashes` 完整解析并输出有效 `spec_hash` | `L0` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_in_04_deny_unknown_fields_strict_vs_lenient_matrix` → `exact_msg in res.stderr and exact_path in res.stderr` + `res.returncode == 0` |
| `CFG-IN-05` | 缺失 `ckb.toml` 的空目录与缺失 `specs/dev.toml` 的目录启动/解析 fail-fast | `INV-CFG-01`, `INV-CFG-02` | 缺 `ckb.toml` 退出 `65` 且报 `Not a CKB directory`；缺 `specs/dev.toml` 退出 `65` 且精确报 `ChainSpec: file not found` | `L0` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_in_05_missing_ckb_toml_and_missing_chain_spec_fail_fast` → `'ChainSpec: file not found' in res_no_spec.stderr` |
| `CFG-IN-06` | `ckb init` 非法 `--chain` 名与非 dev 链传 `--genesis-message` 快速失败 | `INV-CFG-04` | 非法 `--chain` 退出 `2`（clap 校验）且不生成任何文件；`--chain testnet --genesis-message foo` 退出 `113` 且报 `only works for dev chains` | `L0` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_in_06_init_invalid_chain_and_non_dev_genesis_message_fail_fast` → `'only works for dev chains' in res_msg.stderr` |
| `CFG-IN-07` | `ckb stats` 非法区间（`from >= to`、`to > tip`）与 `ckb replay` 非法/缺失 `--tmp-target` 快速失败 | `INV-CFG-04` | `stats` 满足 `from >= to` 退出 `64`、`to > tip` 退出 `66`；`replay` 不存在 `--tmp-target` 退出 `113` 并报 `does not exist or not directory`，缺 `--tmp-target` 退出 `2` | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_in_07_stats_and_replay_invalid_range_and_args_fail_fast` → `'does not exist or not directory' in res_bad_tmp.stderr` |
| `CFG-IN-08` | `ckb import` 损坏/截断 JSONL、空文件、异链导出与中段/末行失败路径（含 `FIND-CFG-09` 4 条独立哨兵） | `INV-CFG-05` | **期望契约**：非法导入拒收且零污染。**CKB `0.210.0` 实测现状**：首行坏 JSON/截断退出 `101`（`parse first block from json`）、空文件退出 `113`、异链 `#1..3` 退出 `113`（精确核对源 `#1` 块哈希、源 `#0` 父哈希与目标 `#0` 哈希）且目标库 `tip == 0`、`genesis_hash` 不变；4 条 `@pytest.mark.known_ckb_bug("FIND-CFG-09")` 独立哨兵分别锁定：① 异链全量 `#0..12`（13 行）静默挂起（`timed_out=True`/`-9`/无 `After import`/`tip == 0` + 原创世不变）；② 末行 `#4` 坏 JSON（5 行）子线程 panic `parse block from json` 却误返退出码 `0` 且部分落库 `tip == 3`；③ 真正中段 `#4` 坏 JSON（13 行保留 `#5..12` 后缀）报 `parse block from json` 并挂起（`timed_out=True`/`-9`/无 `After import`）且部分落库 `tip == 3`；④ 真正中段 `#4` 错父块（13 行保留 `#5..12` 后缀）静默挂起（`timed_out=True`/`-9`/无 `After import`）且部分落库 `tip == 3` | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_in_08_import_corrupted_truncated_wrong_spec_and_hang_sentinels` → `_assert_wrong_spec_range_import_rejected` |
| `CFG-IN-09` | `ckb run --assume-valid-target` 非法哈希快速失败（退出 `2`）与合法零哈希/指定区块哈希生效 | `INV-CFG-04` | 非法十六进制/短哈希退出 `2`；合法零哈希与指定 32 字节哈希启动后 `sync_state().assume_valid_target` 精确匹配入参 | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_in_09_run_assume_valid_target_valid_and_invalid_cli` → `state_zero['assume_valid_target'] == ZERO_H256` |
| `CFG-IN-10` | `ckb init --import-spec -` stdin base64 规格导入哨兵（锁定 `FIND-CFG-01`） | `INV-CFG-04` | 标记 `@pytest.mark.known_ckb_bug("FIND-CFG-01")`：断言当前退出 `65`、stderr 精确含 `expected an equals, found eof` 且落盘 `specs/dev.toml` 被双重 base64 编码 | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_in_10_init_import_spec_stdin_base64_bug_sentinel` → `'expected an equals, found eof' in res.stderr` |

### 2.2 CLI 输出契约与运行产物对账（`CFG-OUT-*`）

本节共 10 个原子测试点（`CFG-OUT-01` ~ `CFG-OUT-10`）：

| 原子点 ID | 测试目标与边界条件 | 挂钩不变量 | 强业务/状态 Oracle（禁止弱断言） | 回归分级 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | :-: | --- |
| `CFG-OUT-01` | `ckb --version` 精确版本号格式解析与节点 RPC `local_node_info().version` 对账 | `INV-CFG-04` | 严格匹配 `^ckb \d+\.\d+\.\d+`，去掉 `ckb ` 前缀后与运行节点 `local_node_info()["version"]` 逐字节相等 | `L0` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_out_01_ckb_version_matches_rpc_local_node_info` → `assert_version_matches_rpc` |
| `CFG-OUT-02` | `ckb init --list-chains` 输出精确链名清单 | `INV-CFG-04` | 退出码 `0`，stdout 行列表严格等于 `["mainnet", "testnet", "staging", "dev"]`（CKB 0.211.0 已去掉 `preview`） | `L0` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_out_02_init_list_chains_exact_inventory` → `chains == ['mainnet', 'testnet', 'staging', 'dev']` |
| `CFG-OUT-03` | `ckb init --chain dev` / `testnet` / `mainnet` 产物结构、端口、`--ba-arg` 与 `--log-to` 校验 | `INV-CFG-04` | 校验 `ckb.toml`、`ckb-miner.toml`、`default.db-options` 存在且可被 TOML 解析；`dev` 生成 `specs/dev.toml` 且 `chain.spec.file == "specs/dev.toml"`，`testnet`/`mainnet` 为 `bundled`；端口、`block_assembler.args` 与 `log_to_file`/`log_to_stdout` 严格匹配参数 | `L0` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_out_03_init_chains_dev_testnet_mainnet_and_flags` → `cfg['chain']['spec'] == {'file': 'specs/dev.toml'}` |
| `CFG-OUT-04` | `ckb list-hashes`（`-f json`、`-f toml`、`-b/--bundled`）与实跑节点创世哈希逐字节对账 | `INV-CFG-04` | JSON 与 TOML 输出解析一致，含 `spec_hash`/`genesis`/`cellbase`/`system_cells`/`dep_groups` 完整 Schema；`dev` 的 `genesis` 严格等于活节点 `get_block_hash("0x0")`；`-b` 含全部 4 条内置链：`ckb`、`ckb_testnet`、`ckb_staging`、`ckb_dev`（CKB 0.211.0 已去掉 `ckb_preview`） | `L0` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_out_04_list_hashes_json_toml_bundled_and_live_genesis_parity` → `assert_list_hashes_schema` + `json_entry == toml_entry` + `set(bundled_json.keys()) == BUNDLED_CHAINS` + `set(bundled_toml.keys()) == BUNDLED_CHAINS` |
| `CFG-OUT-05` | `ckb init` 无 `--force` 覆写保护 vs `--force` 覆写及 `--import-spec <file>` 外部规格导入 | `INV-CFG-04` | 无 `--force` 退出 `113` 且原 `ckb.toml` SHA256 与字节内容 100% 未变；`--force` 退出 `0` 且端口更新生效；`--import-spec <file>` 复制自定义 spec 并以该自定义创世哈希成功启动节点 | `L0` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_out_05_init_overwrite_protection_force_and_import_spec_file` → `_verify_import_spec_file` |
| `CFG-OUT-06` | `ckb export --target <dir>` 全量与 `--from`/`--to` 区间导出 JSONL 结构与内容对账 | `INV-CFG-05` | 校验精确文件名 `<chain>-<from>-<to>.jsonl`、精确物理行数 `to - from + 1`（禁止空行）、逐块保留并校验 `header.hash` 与每笔交易 `transactions[i].hash` / 叔块头 `hash` 存在且与源 RPC 逐字相等，以及完整区块内容（含 `header`/`uncles`/`proposals`/`extension`/全交易与 cellbase `witnesses`）100% 一致 | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_out_06_export_full_and_range_jsonl_verification` → `assert_export_jsonl_matches_source` |
| `CFG-OUT-07` | `ckb stats --from 1 --to N` 离线链统计输出与矿工脚本/消息字段校验（锁定 `FIND-CFG-02`） | `INV-CFG-04` | 完整列解析断言 `uncle_rate`（含比值列拒绝异常值）、`by_miner_script` 的 `total == N` 且 `args`/`code_hash`/`hash_type` 精确匹配 `[block_assembler]`、以及 `by_miner_message` 实际数据行；标记 `@pytest.mark.known_ckb_bug("FIND-CFG-02")` 锁定当前 `100.0 * N / (N - 1)` 百分比公式 | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_out_07_stats_output_and_miner_script_parity` → `assert_stats_output` |
| `CFG-OUT-08` | `ckb replay --tmp-target <dir> --profile 1 <N>` 与 `--sanity-check` 离线重放校验 | `INV-CFG-04` | 两者均退出 `0`；词边界正则精确匹配 `re-process blocks 1..<N>:` 及与实际用户交易总数一致的 `txs:<count>, tps:<n>`（防止前缀子串误判）；校验 `--tmp-target` 目录前后均清洁无残留 | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_out_08_replay_profile_and_sanity_check` → `assert_replay_profile_output` |
| `CFG-OUT-09` | `ckb migrate --check` 与 `ckb migrate --force` 在已初始化最新数据库上的退出码与数据保护 | `INV-CFG-04` | `--check` 严格返回 `64`（`ExitCode::Cli`）；`--force` 返回 `0`；随后重启节点 `tip_number` 与 `tip_hash` 零变化 | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_out_09_migrate_check_and_force_on_initialized_db` → `node.start() == seeded_source_chain.snapshot.tip_number` |
| `CFG-OUT-10` | Prometheus `[metrics]` HTTP `GET /` 指标与节点状态实时对账 + `GET /metrics` / `POST /` 404 契约（`FIND-CFG-04`） | `INV-CFG-03` | 每次抓取均断言 HTTP `200` 且 `Content-Type` 精确为 `text/plain; version=0.0.4`，拒绝重复样本/小数截断/`NaN`/`Inf`；与实时 RPC `get_tip_block_number()`、`tx_pool_info().pending` 动态精确对账；`GET /metrics` 与 `POST /` 返 `404 Page Not Found` | `L1` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_out_10_and_cfg_04_metrics_prometheus_live_and_fail_fast` → `live_tip == 3 and live_pending >= 1` + `assert_prometheus_http_matches_node` |

### 2.3 尺度与运行期边界（`CFG-SC-*`）

本节共 4 个原子测试点（`CFG-SC-01` ~ `CFG-SC-04`）：

| 原子点 ID | 测试目标与边界条件 | 挂钩不变量 | 强业务/状态 Oracle（禁止弱断言） | 回归分级 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | :-: | --- |
| `CFG-SC-01` | `db.cache_size = 0`（8MB 内部回退）与显式非默认小值（`16777216`）持续读写一致性 | `INV-CFG-02`, `INV-CFG-03` | 两种配置均可冷启、挖出多块、提交真实转账交易至 `committed`，重启后区块哈希与 `get_live_cell` 状态 100% 一致 | `L1` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_sc_01_db_cache_size_zero_and_small_value_persistence` → `before.live_cells[tracked_outpoints[1]]['status'] == 'live'` |
| `CFG-SC-02` | `rpc.threads = 1` 单线程并发 RPC 压测与 `rpc.threads = 2` 启动日志线程数精确核验 | `INV-CFG-03` | 日志精确出现 `run rpc server with 1 threads` / `with 2 threads`；`threads = 1` 下 16 个并发 RPC 请求（线程池并发提交）全部成功且与基准高度一致 | `L1` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_sc_02_and_cfg_08_rpc_threads_and_listen_address_boundaries` → `results == [2] * 16` |
| `CFG-SC-03` | 多高度（>= 12 块）+ 多笔多输出用户交易链 `export` → `import --num-threads 2` 全量状态对账 | `INV-CFG-05` | 多线程导入后逐块核对 `0..=tip` 全部区块哈希、每笔用户交易（含 `tx_status.tx_index`、输入消费关系、输出与 witness）及 `get_live_cell`（新输出 `live`、已花费输入在 `0.210.0` 返回 `unknown`）100% 逐字段相等 | `L2` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_sc_03_multithreaded_export_import_full_utxo_reconciliation` → `assert_chain_snapshots_equal` |
| `CFG-SC-04` | 连续 2 轮活跃写入期间 `SIGKILL` 硬杀与原地重启自愈稳定性 | `INV-CFG-06` | 每轮 `SIGKILL`（退出 `-9`）后均无需手删锁文件即自愈重启，已确认主链高度绝不低于强杀前最后一次确认高度、累计区块头哈希链连续且新交易可继续打包确认 | `L2` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_sc_04_repeated_sigkill_crash_recovery_stability` → `assert_chain_snapshots_equal` |

### 2.4 状态转换、崩溃恢复与跨版本兼容（`CFG-ST-*`）

本节共 10 个原子测试点（`CFG-ST-01` ~ `CFG-ST-10`）：

| 原子点 ID | 测试目标与边界条件 | 挂钩不变量 | 强业务/状态 Oracle（禁止弱断言） | 回归分级 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | :-: | --- |
| `CFG-ST-01` | `ckb export` → 全新空白目标节点 `ckb import` 端到端全状态闭环（>= 10 块 + 用户交易 + Cell 状态） | `INV-CFG-05` | 目标节点启动后 `tip_number`、`tip_hash`、全高度 `get_block_hash`、全部已提交交易（含 `tx_status.tx_index` 与消费输入）及 `get_live_cell`（新输出 `live`、已花费输入 `unknown`）与源节点 100% 逐字段一致 | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_st_01_export_import_full_state_roundtrip` → `target.start() == seeded_source_chain.snapshot.tip_number` |
| `CFG-ST-02` | 优雅停机 `SIGTERM`（退出码 `0`）原地重启：已确认主链 + `tx_pool.persisted_data` 待确认交易完整恢复 | `INV-CFG-06` | 停机退出码为 `0` 且 `data/tx_pool/persisted_data.v1` 非空落盘；重启后已确认 `tip_number`/`tip_hash`/Cell 一致且 pending 交易仍在 `get_raw_tx_pool()`，继续挖块后该交易推进至 `committed` | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_st_02_graceful_sigterm_preserves_chain_and_pending_tx_pool` → `node.start() == before_snap.tip_number` |
| `CFG-ST-03` | 强制崩溃 `SIGKILL`（退出码 `-9`）原地重启：RocksDB 自愈、已确认主链零回退且可持续出块交易 | `INV-CFG-06` | 强杀后原地重启无需干预即就绪，已确认 `tip_number`、`tip_hash`、全高度块哈希与已确认交易/Cell 零回退、零损坏（不要求未落盘 pending 交易保留），随后可继续挖块并提交新交易至 `committed` | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_st_03_hard_sigkill_crash_recovery_and_continued_mining` → `recovered_tip == before_kill.tip_number` |
| `CFG-ST-04` | `ckb reset-data --force` 全树精确差集矩阵（`--database`、`--network-peer-store`、`--network-secret-key`、`--network`、`--indexer`、`--rich-indexer`、`--logs`、`--all`）+ 不支持 `--tx-pool` 负例 | `INV-CFG-06` | 在含完整 `db`/`network`/`tx_pool`/`indexer/store`/`indexer/sqlite`/`logs`/`ckb.toml` 的停机副本上，执行前后采集整棵目录树 `(rel_path, kind, sha256)` 全量快照，断言 `after_tree == before_tree - target_subtree`（含 `--indexer` 与 `--rich-indexer` 相互保留）；`--tx-pool` 精确退出 `2`（`unexpected argument '--tx-pool'`）且零树变更 | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_st_04_reset_data_full_tree_exact_diff_and_unsupported_tx_pool` → `"unexpected argument '--tx-pool'" in res_bad.stderr` |
| `CFG-ST-05` | 非创世 `specs/dev.toml` 参数漂移后默认 `ckb run` 拒绝启动（锁定 `FIND-CFG-06`） | `INV-CFG-07` | 标记 `@pytest.mark.known_ckb_bug("FIND-CFG-06")`：独立计算新旧 `spec_hash`，精确断言有序 `chain_spec_hash mismatch: Config(<new>), storage(<old>)`、业务拒启（`rpc_reachable=False`）及完整 1.5s 连续观察窗确认的挂起哨兵（`hung_on_tokio_exit=True` 且 `returncode is None`，不与自然退出 65 混判）后安全回收 | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_st_05_06_07_non_genesis_spec_drift_gate_skip_and_overwrite` → `_assert_spec_mismatch_probe` |
| `CFG-ST-06` | 非创世 spec 漂移后 `ckb run --skip-spec-check` 临时放行且不覆写库中 spec hash | `INV-CFG-07` | 带 `--skip-spec-check` 启动成功、原 `tip_number`/`tip_hash` 完整保留；撤回该参数重启后再次精确触发有序 `chain_spec_hash mismatch: Config(<new>), storage(<old>)` 拒启与 `FIND-CFG-06` 挂起哨兵 | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_st_05_06_07_non_genesis_spec_drift_gate_skip_and_overwrite` → `rpc_call(node.client, 'get_block_hash', ['0x3']) == expected_tip_hash` + `_assert_spec_mismatch_probe` |
| `CFG-ST-07` | 非创世 spec 漂移后 `ckb run --overwrite-spec` 覆写持久化（锁定 `FIND-CFG-03`）且后续默认启动恢复 | `INV-CFG-07` | 带 `--overwrite-spec` 启动成功（`FIND-CFG-03`：覆写日志因早于 logger 初始化被丢弃）；优雅停机后不带任何 flag 默认 `ckb run` 干净启动并保留全链高度与所有块哈希 | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_st_05_06_07_non_genesis_spec_drift_gate_skip_and_overwrite` → `rpc_call(node.client, 'get_block_hash', ['0x3']) == expected_tip_hash` |
| `CFG-ST-08` | 创世参数漂移（修改 `genesis.genesis_cell.message`）在 `--skip-spec-check` 与 `--overwrite-spec` 下均被 `GenesisMismatch` 强制拦截（锁定 `FIND-CFG-06`） | `INV-CFG-07` | 独立计算新旧 `genesis_hash`，两种 flag 均精确解析并断言有序 `GenesisMismatch(expected: ..., actual: ...)`、完整 1.5s 观察窗确认 `rpc_reachable=False` 与 `hung_on_tokio_exit=True` / `returncode is None` 并安全回收进程 | `L1` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_st_08_genesis_mismatch_rejected_even_with_skip_or_overwrite` → `probe.hung_on_tokio_exit is True and probe.returncode is None` |
| `CFG-ST-09` | 跨版本配置模板 `source/template/ckb/v200/ckb.toml.j2` vs `v210/ckb.toml.j2` 在 `0.210.0` 同启、P2P 互连与双向同步一致 | `INV-CFG-07` | A（`v200`）与 B（`v210`）均干净启动并建立双向 P2P；A 挖块+确认交易后 B 追平一致；随后 B 反向挖出 2 块（强制校验 `new_tip == old_tip + 2`、两块哈希非空且异于旧 tip），A 反向追平且 `old_tip + 1`/`old_tip + 2` 双端哈希一致 | `L2` | - [x] `test_cases/config_v2/test_cli_lifecycle_and_compat.py::test_cfg_st_09_cross_version_v200_and_v210_templates_bidirectional_sync` → `assert_chain_snapshots_equal` |
| `CFG-ST-10` | 自定义绝对与相对 `tx_pool.persisted_data` 路径与 `SIGTERM` 重启恢复待确认交易闭环 | `INV-CFG-02`, `INV-CFG-06` | 分别配置绝对路径与相对路径 `tx_pool.persisted_data`，优雅停机后断言文件均生成于目标自定义路径（默认 `data/tx_pool/persisted_data*` 不存在），重启后待确认交易完整恢复并可打包上链 | `L2` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_st_10_custom_tx_pool_persisted_data_path_graceful_restart` → `_verify_custom_persisted_data_case` |

### 2.5 Layer 1 剩余 `ckb.toml` 配置矩阵（`CFG-CFG-*`）

本节共 14 个原子测试点（`CFG-CFG-01` ~ `CFG-CFG-14`）：

| 原子点 ID | 测试目标与边界条件 | 挂钩不变量 | 强业务/状态 Oracle（禁止弱断言） | 回归分级 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | :-: | --- |
| `CFG-CFG-01` | 顶层 `data_dir`（相对 vs 绝对）、`tmp_dir`（相对 vs 绝对）与 `-C <dir>` 工作目录解析（锁定 `FIND-CFG-08`） | `INV-CFG-02` | 验证 `data_dir` 相对 `-C` 锚定、`db`/`network`/`tx_pool` 落盘位置精确匹配；标记 `@pytest.mark.known_ckb_bug("FIND-CFG-08")` 锁定相对 `tmp_dir` 未拼接 `root_dir` 而落于 `cwd` 的上游缺陷 | `L0` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_cfg_01_data_dir_tmp_dir_relative_absolute_and_dash_c` → `(node_rel.root_dir / 'custom_rel_data' / 'network' / 'secret_key').is_file()` |
| `CFG-CFG-02` | `[db]` 自定义 `db.path`（相对与绝对路径）RocksDB 落盘隔离验证 | `INV-CFG-02` | 节点启动产块后自定义 `db.path` 下存在 RocksDB `CURRENT`/`MANIFEST-*`，默认 `<data_dir>/db` 未创建；重启后链高度从自定义路径完整恢复 | `L0` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_cfg_02_custom_db_path_relative_and_absolute` → `not (node.root_dir / 'data' / 'db' / 'CURRENT').exists()` |
| `CFG-CFG-03` | `[db]` `db.options`（合法 CF 选项 vs 非法 option）与 `db.options_file`（自定义文件、缺失文件、损坏文件 + 删除 `default.db-options` 自动补建） | `INV-CFG-01`, `INV-CFG-02` | 合法 `write_buffer_size = "16777216"` 与自定义 `options_file` 正常启动；删除 `default.db-options` 启动自动重建；非法 option 退出 `101`（`failed to set database option`）、缺失 `options_file` 退出 `101`（含文件名与 `No such file`）、损坏 `options_file` 退出 `101`（`RocksDBOptionsParser Error`，均为 `FIND-CFG-07`） | `L1` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_cfg_03_db_options_and_options_file_matrix` → `'failed to load the options file' in probe_corrupt.output and 'RocksDBOptionsParser Error' in probe_corrupt.output` |
| `CFG-CFG-04` | `[metrics]` `metrics.exporter` 启用（随机本地端口）vs 省略禁用（零端口暴露）vs 非法 exporter 名称 / 非法 `listen_address` fail-fast | `INV-CFG-01`, `INV-CFG-03` | 启用后 TCP 监听且 `GET /` 返 `200`；省略 `[metrics]` 时日志无 `Start prometheus exporter` 且无端口监听；非法名称（`"bad name!"`）报 `Invalid identifier "bad name!"`、非法地址（`"not-an-addr"`）报 `failed to parse listen_address` + `invalid socket address syntax`，均退出 `65` | `L1` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_out_10_and_cfg_04_metrics_prometheus_live_and_fail_fast` → `not is_tcp_listening('127.0.0.1', metrics_port)` + `_assert_metrics_disabled_and_fail_fast` |
| `CFG-CFG-05` | `[memory_tracker]` `interval = 0`（禁用）与 `interval = 1`（启用）真实启停与平台日志契约（`FIND-CFG-05`） | `INV-CFG-03` | 两种配置均干净启动并正常出块；macOS 日志精确含 `track current process: unsupported`（Linux 区分 `disable`/`enable`） | `L1` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_cfg_05_memory_tracker_interval_disabled_and_enabled` → `int(rpc_call(node.client, 'get_tip_block_number'), 16) == 1` |
| `CFG-CFG-06` | `[sentry]` `dsn`（空串 / 本地不可达合法 DSN / 畸形 DSN 降级）、`org_ident`、`org_contact` 与 `logger.emit_sentry_breadcrumbs`（`true`/`false`）本地解析启停 | `INV-CFG-01`, `INV-CFG-03` | 空串与畸形 DSN 均不阻断启动（日志 `sentry is disabled`）；合法格式本地不可达 DSN + `org_ident`/`org_contact` + `emit_sentry_breadcrumbs = true` 离线干净启动无外网依赖 | `L1` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_cfg_06_sentry_dsn_org_fields_and_logger_breadcrumbs` → `'sentry is disabled' in rep.combined` |
| `CFG-CFG-07` | `[logger]` 补充行为矩阵：`log_to_file = false`、`log_to_stdout = false`、`color = false` vs `color = true`、`[logger.extra.<name>]` 及 `CKB_LOG` 覆盖 `filter` | `INV-CFG-03` | `log_to_file = false` 不生成 `data/logs/run.log`；`log_to_stdout = false` 搭配 `CKB_LOG=info` 时分离采集的纯 `stdout` 为空且不含任何 `INFO`/`WARN`/`ERROR`/`DEBUG`/`ckb_` 日志行，同时 `run.log` 含 `CKB service started`；`color = false` 无 `\x1b[` 而 `color = true` 含 `\x1b[`；`extra` 生成 `data/logs/<name>.log`；`CKB_LOG=info` 覆盖 `filter = "off"` | `L1` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_cfg_07_logger_file_stdout_color_extra_and_env_override` → `stdout_text == '' and (not any((tok in stdout_text for tok in ('INFO', 'WARN', 'ERROR', 'DEBUG', 'ckb_'))))` |
| `CFG-CFG-08` | `[rpc]` `rpc.threads`（合法值 vs `threads = 0` 触发 `FIND-CFG-07` panic 退出 `101`）与 `rpc.listen_address` 非法端口 / 端口占用 fail-fast | `INV-CFG-01`, `INV-CFG-03` | `threads = 0` 退出 `101` 报 `Worker threads cannot be set to 0`；非法端口退出 `101` 报 `config listen_address parsed` + `invalid port value`；已占用端口退出 `101` 报 `AddrInUse` + `Address already in use` | `L1` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_sc_02_and_cfg_08_rpc_threads_and_listen_address_boundaries` → `probe_t0.returncode == EXIT_PANIC` + `_assert_rpc_address_failures` |
| `CFG-CFG-09` | `[fee_estimator]` `algorithm = "ConfirmationFraction"` vs `"WeightUnitsFlow"` vs 省略（`None`）三态真实启动与 `estimate_fee_rate` RPC 联动 | `INV-CFG-03` | 三种配置均干净启动并可出块；三种模式下 `estimate_fee_rate("medium_priority")` 均无 JSON-RPC `"error"`（拒绝 `-32603`）且返回合法 `Uint64 >= 1000`（短 dev 链回退默认费率） | `L1` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_cfg_09_fee_estimator_algorithms_and_none_mode` → `isinstance(resp, dict) and 'error' not in resp` + `int(resp['result'], 16) >= 1000`<br>- [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_l0_estimate_fee_rate_high_fee_bounds_stability_and_priorities` → `_assert_bounded_fee_rate` + `rates_with_fb == sorted(rates_with_fb)` |
| `CFG-CFG-10` | `[network]` 未覆盖横切项：`network.reuse_port_on_linux`、`network.proxy.proxy_random_auth`、`network.onion.{onion_private_key_path,tor_password,onion_external_port}` 本地解析启停 | `INV-CFG-01`, `INV-CFG-03` | 全项组合（`listen_on_onion = false` 无需外部 Tor/SOCKS5）干净启动，`local_node_info()` 正常返回有效 `node_id` 与监听地址 | `L1` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_cfg_10_remaining_network_reuse_port_proxy_and_onion_keys` → `isinstance(info['node_id'], str) and len(info['node_id']) >= 20` + `len(info['addresses']) >= 1` |
| `CFG-CFG-11` | 遗留键 `store.cellbase_cache_size` 向后兼容加载与弃用告警验证 | `INV-CFG-01` | 退出码正常启动并可出块；stderr 精确输出 `WARN: the option "store.cellbase_cache_size" in configuration files is deprecated since v0.100.0.` | `L0` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_cfg_11_legacy_store_cellbase_cache_size_compat` → `'WARN: the option "store.cellbase_cache_size" in configuration files is deprecated since v0.100.0.' in res.stderr` |
| `CFG-CFG-12` | 遗留 `[tx_pool]` 5 键（`max_mem_size`/`max_cycles`/`max_verify_cache_size`/`max_conflict_cache_size`/`max_committed_txs_hash_cache_size`）向后兼容加载 | `INV-CFG-01` | 节点干净启动并正常出块；后 3 项精确输出 `deprecated since v0.100.0.` 告警，前 2 项静默忽略无报错 | `L0` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_cfg_12_legacy_tx_pool_five_keys_compat` → `res.returncode == 0` |
| `CFG-CFG-13` | 遗留 `[notify]` 2 键（`network_alert_notify_script`、`notify_alert_timeout`）兼容加载与 `>= 100` 强校验边界 | `INV-CFG-01` | `notify_alert_timeout = 100` 与 `network_alert_notify_script` 正常启动；`notify_alert_timeout = 99` 依然以退出码 `65` 拒启并报 `a value at least 100` | `L0` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_cfg_13_legacy_notify_alert_keys_and_timeout_floor` → `res_bad.returncode == EXIT_CONFIG` |
| `CFG-CFG-14` | 遗留占位 Section `[alert_signature]` 与 `[indexer]` 任意嵌套配置向后兼容加载 | `INV-CFG-01` | 同时配置含嵌套字段的 `[alert_signature]` 与 `[indexer]` 时节点正常启动并响应 `get_tip_block_number` | `L0` | - [x] `test_cases/config_v2/test_ckb_toml_config_matrix.py::test_cfg_cfg_14_legacy_alert_signature_and_indexer_sections_compat` → `int(rpc_call(node.client, 'get_tip_block_number'), 16) == 1` |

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
