# CKB RPC 交易池预检、估算与管理 7 接口源码级黑盒测试分析文档

> **用例定位**：原子点末列列出实际 pytest 节点、参数及关键断言；同一行的各个分支共同验证该点。[读取与校验](../verify-ckb-py.md#case-links)。存量审计和 FG 规划不是当前用例清单。

> **文档性质**：终版组合接口黑盒测试分析卡（`docs/test-design/rpc/tx_pool_ops_and_estimation.md`），对应 `gpBlockchain/ckb-py-integration-test` Issue #13（`[2.A.4][Analysis]`），严格对齐 [`docs/test-design/methodology.md`](../methodology.md) 与样板卡 [`docs/test-design/rpc/get_transaction.md`](./get_transaction.md)。  
> **覆盖接口（7 组 / 含双拼写别名共 8 个方法名）**：
> - **预检与估算（3 组）**：`test_tx_pool_accept`、`estimate_cycles`、`get_fee_rate_statics`（及规范别名 `get_fee_rate_statistics`）
> - **管理、调试与就绪探针（4 组）**：`remove_transaction`、`clear_tx_pool`、`send_test_transaction`、`tx_pool_ready`  
>   *(附注：`Pool` 模块另一关联清理接口 `clear_tx_verify_queue` 在 1.2 节与第 7 节交叉标定其与 `clear_tx_pool` 的边界关系)*
> **分析日期**：2026-12-23  
> **所属状态域**：**域 2（交易池与拒绝域 `POOL`）**（其中 `estimate_cycles` 与 `get_fee_rate_stat*` 归属 `Chain` RPC 模块，读取规范链 `Snapshot`）  
> **挂钩跨接口不变量**：`INV-POOL-01`、`INV-POOL-02`、`INV-POOL-03`、`INV-POOL-04`、`INV-POOL-05`、`INV-CHAIN-01`、`INV-CHAIN-02`  
> **挂钩黄金闭环**：`E2E-01`、`E2E-02`、`E2E-03`、`E2E-04`、`E2E-05`  
> **严格溯源**：本文全部模块归属、入参反序列化规则、出参 Schema、错误码、计算公式、预检/实操分歧、脏缓存与配置行为均直接核验自冻结源码基线 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 与目标测试仓库文件。

---

## 1. 接口契约与源码基线

### 1.1 源码与测试仓库基线

| 仓库 / 来源 | 分支 / 标签 | Commit SHA | 用途与差异说明 |
| --- | --- | --- | --- |
| `nervosnetwork/ckb`（公开基线） | `develop` | `81a97850650efb68620ae9796b52d5b3c56fd60a` | 主源码核验基线（全文所有源码路径与行号均核验自该精确提交） |
| `nervosnetwork/ckb-py-integration-test`（存量覆盖基线） | `0.211.0`（`rewrite/blackbox-v2` 起点） | `64c34a248d2e5559f2cd06260df44e1ee9725efb` | 全仓存量 `test_cases/` Gap 审计与 `framework/rpc.py` 封装瓶颈分析基线 |
| `gpBlockchain/ckb-py-integration-test`（目标落仓基线） | `rewrite/blackbox-v2` | `c2e4f86` | 统一方法论、域图谱与 `get_transaction.md` 样板卡对齐基线 |

> **注**：下文未特别标注仓库的源码路径均指 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a`；参数解析宏核验自 `jsonrpc-utils-macros 0.3.0`；HTTP Server 核验自 `axum 0.8.9` 与 `rpc/src/server.rs`。

---

### 1.2 RPC 模块归属、开关、别名/废弃机制与传输层

> **【关键纠偏】** 核验源码确认：这 7 个接口**均不归属 `Experiment` 或 `Stats` 模块**！`estimate_cycles` 与 `get_fee_rate_statics`/`get_fee_rate_statistics` 均归属 **`Chain`** 模块；`test_tx_pool_accept`/`remove_transaction`/`clear_tx_pool`/`tx_pool_ready` 归属 **`Pool`** 模块；`send_test_transaction` 归属 **`IntegrationTest`** 模块。

| RPC 方法名 | 所属 `rpc.modules` | 源码定义位置 | 默认 `ckb.toml` 是否启用 | 废弃标记与 `enable_deprecated_rpc` 影响 | 特殊启动/运行前提 |
| --- | --- | --- | --- | --- | --- |
| **`test_tx_pool_accept`** | **`Pool`** | `rpc/src/module/pool.rs:213-218, 637-660` | 是（模板/dev/integration 均含 `Pool`） | 非废弃 | 无 |
| **`estimate_cycles`** | **`Chain`** *(非 `Experiment`!)* | `rpc/src/module/chain.rs:1530-1531, 2167-2170` | 是 | 非废弃（替代 `Experiment` 中已废弃的 `dry_run_transaction`） | 仅读规范链 `Snapshot`，不读 `tx_pool` |
| **`get_fee_rate_statics`** | **`Chain`** *(非 `Stats`!)* | `rpc/src/module/chain.rs:1572-1577, 2172-2175` | 是 | **Rust `#[deprecated(since = "0.109.0")]`，但未加 `"deprecated."` RPC 前缀！** `enable_deprecated_rpc = false` **不会禁用此方法**（`service_builder.rs:25,272-286`） | 与 `get_fee_rate_statistics` 底层实现完全一致 |
| **`get_fee_rate_statistics`** | **`Chain`** *(规范拼写)* | `rpc/src/module/chain.rs:1618-1619, 2177-2180` | 是 | 非废弃（推荐替代 `get_fee_rate_statics`） | 同上 |
| **`remove_transaction`** | **`Pool`** | `rpc/src/module/pool.rs:254-255, 662-669` | 是 | 非废弃 | 无 |
| **`clear_tx_pool`** | **`Pool`** | `rpc/src/module/pool.rs:322-323, 684-692` | 是 | 非废弃 | 通道错返 `-3 Invalid` 而非 `-1`（`pool.rs:689`） |
| **`send_test_transaction`** | **`IntegrationTest`** | `rpc/src/module/test.rs:587-592, 763-806` | **默认否**（仅 `integration` 模板启用，`resource/ckb.toml:185-188`） | 非废弃 | **强制要求 `consensus.pow == Pow::Dummy`**，否则节点启动直接 `assert_eq!` panic（`service_builder.rs:141-148`） |
| **`tx_pool_ready`** | **`Pool`** | `rpc/src/module/pool.rs:467-468, 607-610` | 是 | 非废弃 | 无（不依赖 `sync_state` 或 IBD） |

- **模块禁用统一错误契约（`-4`）**：若 `rpc.modules` 不包含对应模块名（`"Pool"` / `"Chain"` / `"IntegrationTest"`），`ServiceBuilder::update_disabled_methods`（`rpc/src/service_builder.rs:289-303`）注册同步拦截器，**在任何入参反序列化之前**返回错误码 **`-4`**（`RPCError::RPCModuleIsDisabled`，`rpc/src/error.rs:51,249-263`），消息精确为：
  `"RPCModuleIsDisabled: This RPC method is in the module \`<Module>\`. Please modify \`rpc.modules\` in ckb.toml and restart the ckb node to enable it."`
- **关联未纳主表方法附注**：`clear_tx_verify_queue`（`Pool`，`rpc/src/module/pool.rs:349-350, 694-701`）是 `clear_tx_pool` 的配套接口（因 `clear_tx_pool` 不清空 `verify_queue`），本文在 `TPO-OUT-21` 与第 7 节显式标注联动边界。
- **传输层与体长限制**：与 `get_transaction.md:1.2` 一致——支持 HTTP `POST`（`GET` 返 `405`，`axum 0.8.9` 默认 `DefaultBodyLimit = 2 MiB` 返 `413`，`rpc.max_request_body_size` 未挂载）、WebSocket（`rpc.ws_listen_address`）、行分隔 TCP（`rpc.tcp_listen_address`，`LinesCodec` 硬编码 `2 MiB`）及 Batch（受 `rpc.rpc_batch_limit` 约束，超限返 `-32602`）。

---

### 1.3 底层完整调用链

```text
HTTP/WS/TCP -> rpc/src/server.rs (2 MiB 限制 / -32700 帧解析 / rpc_batch_limit -32602)
  -> ServiceBuilder 模块开关 (-4 RPCModuleIsDisabled 优先于所有参数校验)
  -> #[rpc(openrpc)] 参数反序列化 (-32602):
       • 含尾部 Option (test_tx_pool_accept / send_test_transaction / get_fee_rate_stat*):
           仅接受 Array/None，静默忽略多余位置参数
       • 无尾部 Option (estimate_cycles / remove_transaction / clear_tx_pool / tx_pool_ready):
           严格校验参数个数，多余参数返 -32602

[1] test_tx_pool_accept(tx, outputs_validator)  [Pool] (rpc/src/module/pool.rs:637-660)
  ├─ PoolRpcImpl::check_output_validator (pool.rs:499-526):
  │    None | Some(Passthrough) -> Ok(())
  │    Some(WellKnownScriptsOnly) -> WellKnownScriptsOnlyValidator::validate -> 失败返 -1102
  └─ tx_pool.test_accept_tx(tx) -> Message::TestAcceptTx -> TxPoolService::test_accept_tx (process.rs:391-404)
       ├─ non_contextual_verify(&tx, None) (util.rs:59-86):
       │    NonContextualTransactionVerifier (-302) / tx_size > 512_000 (-1110) / is_cellbase (-1108)
       ├─ verify_queue_contains(&tx) -> Duplicated (-1107)
       ├─ orphan_contains(&tx) -> Duplicated (-1107)
       └─ _test_accept_tx(tx) (process.rs:784-805):
            ├─ pre_check(&tx) (process.rs:275-321, 读锁):
            │    • check_duplicate_proposal_id -> Duplicated (-1107)
            │    • resolve_tx(rbf=false) -> check_tx_fee (-1104 / -1108)
            │    • 若 Dead -> resolve_tx(rbf=true) -> check_tx_fee -> find_conflict_outpoint:
            │        有池冲突即返回 Ok! (⚠️ 不检查 enable_rbf 与 check_rbf!)
            ├─ verify_rtx(snapshot, rtx, tx_env, &verify_cache, max_block_cycles, None) (util.rs:100-139)
            │    • DaoScriptSizeVerifier + ContextualTransactionVerifier::verify -> Completed{cycles, fee}
            └─ ⚠️ 直接返回 Result<EntryCompleted, Reject>：
                 不调用 submit_entry (跳过 check_rbf / limit_size / max_ancestors_count)，
                 不调用 after_process (不写 recent_reject / 不广播 / 不唤醒 orphan / 不写 verify_cache)!

[2] estimate_cycles(tx)  [Chain] (rpc/src/module/chain.rs:2167-2170, 2390-2454)
  └─ CyclesEstimator::run(tx):
       ├─ resolve_transaction(tx, &mut HashSet::new(), self, self) (util/types/src/core/cell.rs:683-738)
       │    • CellProvider::cell -> 仅查 snapshot.get_cell() (COLUMN_CELL 活 Cell，不查 tx_pool!)
       │      已花费 dead cell / 池中未确认父输出 -> CellStatus::Unknown -> -301
       │    • cellbase-like 交易跳过 inputs 解析；同 tx 重复 input -> OutPointError::Dead -> -301
       │    • HeaderChecker -> snapshot.check_valid (非主链/未知块 -> InvalidHeader -> -301)
       └─ ScriptVerifier::new(resolved, snapshot, consensus, TxVerifyEnv::new_submit(tip))
            .verify(consensus.max_block_cycles)  (⚠️ 不检 fee / size / maturity / since / validator)
            ├─ Ok(cycles) -> Ok(EstimateCycles { cycles })
            └─ Err(err)   -> -302 TransactionFailedToVerify

[3] get_fee_rate_statics(target) & get_fee_rate_statistics(target)  [Chain] (chain.rs:2172-2180)
  └─ FeeRateCollector::new(snapshot).statistics(target) (rpc/src/util/fee_rate.rs:79-124):
       ├─ target = target.unwrap_or(21); if is_even(target) { target = target.saturating_add(1); }
       │  target = min(101, target);   (⚠️ 0->1, 2->3, 102->101, u64::MAX->101，绝不报错!)
       ├─ start = max(1, tip_number.saturating_add(1).saturating_sub(target))  (绝不含 genesis=0)
       ├─ 遍历 start..=tip_number 的 BlockExt:
       │    • 跳过 txs_sizes == None (兼容 #5252) 或 txs_sizes.len() <= 1 或 txs_fees.is_empty()
       │    • 跳过 cellbase (txs_sizes.iter().skip(1))
       │    • weight = max(size, floor(cycles * 0.000_170_571_4)); if weight > 0:
       │      rate = floor(fee * 1000 / weight)
       └─ fee_rates.is_empty() -> Ok(None) (JSON null)
          否则 -> Ok(Some(FeeRateStatistics { mean: u128_sum/len, median }))

[4] remove_transaction(tx_hash)  [Pool] (pool.rs:662-669 -> process.rs:445-460 -> pool.rs:355-360)
  └─ TxPoolService::remove_tx(tx_hash):
       ├─ 1. verify_queue.write().remove_tx_by_hash(&tx_hash).is_some() -> return true
       ├─ 2. orphan.write().remove_orphan_tx_by_hash(&tx_hash).is_some() -> return true
       └─ 3. tx_pool.write().pool_map.remove_entry_and_descendants_by_tx_hash(&tx_hash)
            • 级联移除自身 + 所有子孙 (input + cell_dep 边)，不写 recent_reject，不触发订阅
            • ⚠️ 未调用 notify_block_assembler -> get_block_template 可能残留已移除交易/提案!
            • 非空返回 true，否则返回 false

[5] clear_tx_pool()  [Pool] (pool.rs:684-692 -> process.rs:924-938 -> pool.rs:515-521)
  └─ TxPoolService::clear_pool(new_snapshot):
       ├─ tx_pool.write().clear(new_snapshot):
       │    清空 pool_map + committed_txs_hash_cache + conflicts_cache + conflicts_outputs_cache
       │    ⚠️ 不清空 recent_reject / orphan / verify_queue / txs_verify_cache!
       └─ block_assembler_sender.send(BlockAssemblerMessage::Reset(new_snapshot))
            (有 block_assembler 时立即同步 update_blank；无 block_assembler 时仅打 error 日志仍返 Ok(()))

[6] send_test_transaction(tx, outputs_validator)  [IntegrationTest] (test.rs:763-806 -> service.rs:827-838)
  ├─ 校验 outputs_validator (None | Passthrough 放行; WellKnownScriptsOnly 仅用 extra_well_known_* 返 -1102)
  └─ tx_pool.submit_local_test_tx(tx) -> resumeble_process_tx(tx, false, None) (process.rs:340-358):
       ├─ [同步阶段] non_contextual_verify (-302/-1110/-1108) -> orphan_contains (-1107)
       │    -> verify_queue_contains (-1107) -> verify_queue.add_tx (256MB 满返 -1106)
       │    ⚠️ 不检 pool_map Duplicated、不检 fee/resolve/script/RBF，立刻返回 Ok(tx_hash)!
       └─ [异步阶段] VerifyMgr::process_inner (verify_mgr.rs:147-159):
            _process_tx(tx, declared_cycles=None, command_rx=Some(...))  (verify_with_pause, max_block_cycles)
            -> after_process(tx, None, snapshot, ret):
                 • Ok -> 广播 & 唤醒 orphan
                 • Err(Duplicated) -> 仅重广播，不写 recent_reject
                 • Err(other) -> should_recorded()==true 写入 recent_reject -> get_transaction 变 "rejected"

[7] tx_pool_ready()  [Pool] (pool.rs:607-610 -> service.rs:203-205, 529, 745)
  └─ Ok(tx_pool.started.load(Ordering::Acquire))
       • ckb-bin/src/subcommand/run.rs:69 启动 RPC 时 started == false
       • run.rs:77 -> TxPoolServiceBuilder::start() 在 service.rs:745 置 started = true (在 load_persisted_data 前)
       • 此后单调恒为 true，与 IBD / sync_state / clear_tx_pool / Reorg 完全无关
```

---

### 1.4 7 接口完整入参契约总表

| 方法名 | 位置 | 参数名 | Rust / JSON 类型 | 必填 | 默认值（省略 / `null`） | 序列化与业务校验要点（源码依据） |
| --- | --- | --- | --- | --- | --- | --- |
| `test_tx_pool_accept` | 0 | `tx` | `Transaction`（JSON object） | **必填** | 无 | `#[serde(deny_unknown_fields)]`（`blockchain.rs:389`），含 7 个必填字段，不得含 `hash` |
| | 1 | `outputs_validator` | `Option<OutputsValidator>`（string \| `null`） | 可选 | `"passthrough"`（`pool.rs:504-506`） | `#[serde(rename_all = "snake_case")]`：`passthrough` \| `well_known_scripts_only`（`pool.rs:114-121`） |
| `estimate_cycles` | 0 | `tx` | `Transaction`（JSON object） | **必填** | 无 | 同上；无 `Option` 参数，多余位置参数报 `-32602` |
| `get_fee_rate_statics` / `get_fee_rate_statistics` | 0 | `target` | `Option<Uint64>`（string \| `null`） | 可选 | `"0x15"`（`21`，`fee_rate.rs:6,80`） | `0x` 前缀小写/大写 hex 无符号 64 位整数，禁冗余前导零；业务层偶数 `+1` 后钳制至 `[1, 101]`，不报业务错 |
| `remove_transaction` | 0 | `tx_hash` | `H256`（JSON string） | **必填** | 无 | `0x` + 精确 64 位 hex（大小写不敏感）；多余位置参数报 `-32602` |
| `clear_tx_pool` | — | 无参数 | `[]` 或省略 `params` | — | — | 零参方法，传入任意元素（含 `[null]`）或 `{}` 均报 `-32602` |
| `send_test_transaction` | 0 | `tx` | `Transaction`（JSON object） | **必填** | 无 | 同 `test_tx_pool_accept` |
| | 1 | `outputs_validator` | `Option<OutputsValidator>`（string \| `null`） | 可选 | `"passthrough"`（`test.rs:771-772`） | 同上；`well_known_scripts_only` 仅加载 `rpc.extra_well_known_*_scripts` |
| `tx_pool_ready` | — | 无参数 | `[]` 或省略 `params` | — | — | 同 `clear_tx_pool` |

---

### 1.5 7 接口完整出参 Schema 总表

所有返回结构体均**未标注** `#[serde(skip_serializing_if)]`，键集合恒定。

| 方法名 | Rust 返回类型 | JSON 返回类型 | 字段路径与精确约束（源码依据） |
| --- | --- | --- | --- |
| `test_tx_pool_accept` | `EntryCompleted`（`util/jsonrpc-types/src/pool.rs:359-364`） | `object`（非空） | 精确 2 键：`cycles: Cycle (Uint64)`、`fee: Capacity (Uint64)`；均为 `0x` 前缀全小写无冗余前导零 hex |
| `estimate_cycles` | `EstimateCycles`（`util/jsonrpc-types/src/experiment.rs:8-11`） | `object`（非空） | 精确 1 键：`cycles: Cycle (Uint64)`；`0x` 前缀全小写无冗余前导零 hex（最小为 `"0x0"`） |
| `get_fee_rate_statics` / `get_fee_rate_statistics` | `Option<FeeRateStatistics>`（`util/jsonrpc-types/src/blockchain.rs:1651-1656`） | `object` \| `null` | 无统计数据时返回 JSON `null`；有数据时返回精确 2 键对象：`mean: Uint64`、`median: Uint64`（单位 shannons/KW，`0x` 小写无前导零 hex） |
| `remove_transaction` | `bool`（`rpc/src/module/pool.rs:255`） | `boolean` | `true`（在 `verify_queue`/`orphan`/`pool_map` 中存在并已移除）或 `false`（未命中，含不存在/`committed`/仅 `recent_reject`） |
| `clear_tx_pool` | `()`（`rpc/src/module/pool.rs:323`） | `null` | 成功恒返回 JSON `null` |
| `send_test_transaction` | `H256`（`rpc/src/module/test.rs:592`） | `string` | `0x` + 64 位全小写 hex，等于交易的 `tx_hash`（与 `send_transaction` 严格一致） |
| `tx_pool_ready` | `bool`（`rpc/src/module/pool.rs:468`） | `boolean` | `false`（启动期 `tx_pool_builder.start()` 完成前）或 `true`（启动完成后单调恒为 `true`） |

---

## 2. 入参逐字段边界分析表

> 共 **22 个** 原子测试点（`TPO-IN-01` ~ `TPO-IN-22`）。所有负向用例均严格遵守「单错隔离原则」，除 `TPO-IN-21` / `TPO-IN-22` 优先级哨兵外，每条负向点仅注入单个异常维度。

| 测试点 ID | 适用接口 / 目标字段 | 输入构造（JSON-RPC `params` 或 HTTP body） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `TPO-IN-01` | 全部 7 接口（协议层） | 畸形 JSON body、非法 UTF-8 字节流、`params` 为标量（`"abc"`/`123`）、以及 HTTP `GET /` 请求 | 传输与帧解析异常 | 畸形 JSON/非 UTF-8 返回 HTTP 200 + code `-32700`（`Parse error`，`rpc/src/server.rs:231-255`）；标量 `params` 返回 `-32600`（`Invalid request`）；HTTP `GET` 返回 `405 Method Not Allowed`（`server.rs:211-216`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_01_protocol_framing_and_http_get_405` → `assert_jsonrpc_error(-32700)` |
| `TPO-IN-02` | 4 个带必填参接口（`test_tx_pool_accept` / `estimate_cycles` / `remove_transaction` / `send_test_transaction`） | (a) `params: []` 及省略 `params`；<br>(b) `Params::Map`（如 `{"tx_hash": "..."}` / `{"tx": {...}}`） | 缺必填参 & 不支持的 `Params::Map` | code `-32602`：含尾部 `Option` 接口缺参报 `"Missing required parameter \`tx\`"`、`Map` 报 `"Invalid params: invalid type map, expect an array or null"`；无 `Option` 接口经 `params.parse()` 报 `-32602` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_02_missing_required_param_and_params_map` → `assert_jsonrpc_error(-32602)` |
| `TPO-IN-03` | 全部 7 接口（多余位置参数不对称契约） | (a) 含尾部 `Option` 接口传多余末参：`test_tx_pool_accept([tx, null, "extra"])`、`send_test_transaction([tx, null, "extra"])`、`get_fee_rate_statistics(["0x15", "extra"])`；<br>(b) 无 `Option` 接口传多余末参：`estimate_cycles([tx, "extra"])`、`remove_transaction([tx_hash, "extra"])`、`clear_tx_pool(["extra"])`、`tx_pool_ready(["extra"])` | 宏层位置参数个数不对称边界 | (a) **成功返回**正常结果（`jsonrpc-utils-macros 0.3.0` 对尾部 `Option` 仅 `arr.next()` 消费定义个数）；<br>(b) **严格失败返回 `-32602`**（`params.parse()` / `expect_no_params()` 拒绝多余参数） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_03_extra_positional_arg_asymmetry` → `assert_jsonrpc_error(-32602)` |
| `TPO-IN-04` | `clear_tx_pool` & `tx_pool_ready`（零参边界） | (a) `params: []` 与完全省略 `params` 字段（`Params::None`）；<br>(b) `params: [null]`、`[0]`、`[true]`、`{}` | 零参合法等价类 vs 非法入参 | (a) 两者均成功分别返回 `null` 与 `true`；<br>(b) 均返回 `-32602`（`Invalid params`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_04_zero_arg_clear_and_ready_boundaries` → `assert_jsonrpc_result(params_env.client.call_full('clear_tx_pool', params)) is None` |
| `TPO-IN-05` | `Transaction` 对象（`test_tx_pool_accept` / `estimate_cycles` / `send_test_transaction`） | (a) 标准合法 7 字段 `Transaction`；<br>(b) 直接传入含 `"hash"` 的 `TransactionView`；<br>(c) 在顶层 `Transaction` 或嵌套 `Script` / `CellOutput` / `CellInput` / `CellDep` / `OutPoint` 中插入任意未知字段 `"extra_field": "0x0"` | `#[serde(deny_unknown_fields)]` 边界 | (a) 通过反序列化；<br>(b)(c) 均因 `#[serde(deny_unknown_fields)]`（`util/jsonrpc-types/src/blockchain.rs:106,162,222,267,352,389`）返回 `-32602`，message 含 `"unknown field"` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_05_transaction_deny_unknown_fields` → `assert_jsonrpc_error(-32602)` |
| `TPO-IN-06` | `Transaction` 对象（缺字段与错误 JSON 类型） | (a) 分别缺失 7 个必填字段之一（`version`/`cell_deps`/`header_deps`/`inputs`/`outputs`/`outputs_data`/`witnesses`）；<br>(b) 传 `null` / `[]` / `""` / `0` / `true` 替代 `Transaction` | 结构体完整性与类型异常 | code `-32602`，message 含 `"missing field \`<field>\`"` 或 `"invalid type:"` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_06_transaction_missing_fields_and_wrong_types` → `assert_jsonrpc_error(-32602)` |
| `TPO-IN-07` | `Transaction` 嵌套字段（7 类通用类型边界） | 逐项单错注入：`version`/`index`/`since`/`capacity` 传冗余前导零 `"0x00"`、裸数字 `0`、溢出 `"0x100000000"`/`"0x10000000000000000"`；`tx_hash`/`code_hash`/`header_deps` 传 63/65 位或无 `0x`；`outputs_data`/`witnesses`/`args` 传奇数位 `"0x0"`/`"0xabc"` 或缺 `0x`；`dep_type`/`hash_type` 传 `"Code"`/`"DATA"`/`"unknown"` | 嵌套通用类型边界 | 全部在 serde 反序列化层拦截返回 code `-32602`，message 精确指向对应字段与格式/溢出/枚举错误（`uints.rs`、`bytes.rs`、`fixed-hash`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_07_transaction_nested_common_type_boundaries` → `assert_jsonrpc_error(-32602)` |
| `TPO-IN-08` | `Transaction` 结构合法但语义空/畸形（三接口分歧） | (a) `inputs: [], outputs: [], outputs_data: []`；<br>(b) `outputs.len() != outputs_data.len()`；<br>(c) cellbase-like（单 input `previous_output = 0x00..00:0xffffffff`）；<br>(d) 同一 tx 含重复 `inputs`；<br>(e) `version: "0x1"` | 语义边界 × 三接口差异 | • `test_tx_pool_accept` & `send_test_transaction`：均在 `non_contextual_verify` 同步拒收：(a)/(b)/(d)/(e) 返 `-302`（`Empty`/`OutputsDataLengthMismatch`/`DuplicateCellDeps`/`InvalidVersion`），(c) 返 `-1108`（`Malformed cellbase like`）；<br>• `estimate_cycles`：(a) 与 (c) 返 **`{"cycles": "0x0"}`**！(e) 若无其他错误仍成功；(d) 在 `resolve_transaction` 返 `-301`（`Dead`）；(b) 若 `outputs_data` 短于 `outputs` 亦仅由脚本自行读取（`ScriptVerifier` 不校验长度一致） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_08_semantic_malformed_tx_three_method_divergence` → `assert_jsonrpc_error(-301)` |
| `TPO-IN-09` | `outputs_validator`（`test_tx_pool_accept` & `send_test_transaction`） | (a) 省略第 2 参 `[tx]`；<br>(b) 显式 `[tx, null]`；<br>(c) 显式 `[tx, "passthrough"]`（构造含自定义非 well-known lock/type 脚本的合法交易） | `Option<OutputsValidator>` 缺省等价类 | 三种写法在两个接口中**完全等价**，均走 `None \| Some(OutputsValidator::Passthrough) => Ok(())`（`pool.rs:504-506`、`test.rs:771-772`），放行自定义输出脚本 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_09_outputs_validator_default_and_passthrough` → `got == tx_hash` |
| `TPO-IN-10` | `outputs_validator = "well_known_scripts_only"`（`test_tx_pool_accept` & `send_test_transaction`） | 传入 `[tx, "well_known_scripts_only"]` 覆盖 5 类输出：<br>(a) 标准 secp256k1 sighash（20B args）；<br>(b) multisig（20B / 28B 合法 since / 28B 非法 since flags / 21B 错误长度）；<br>(c) DAO type（搭配普通 lock / 搭配 28B absolute epoch since / 搭配相对或非 epoch since）；<br>(d) 非 well-known lock（错 `hash_type`/`code_hash`）；<br>(e) 非 well-known type | 枚举合法分支 + 业务规则全矩阵 | 合法类通过校验；非法类在进入 tx_pool 前同步返回 **`-1102`**（`PoolRejectedTransactionByOutputsValidator`），`error.data` 含 `"output index: <i>, error: <Variant>"`（`HashType`/`CodeHash`/`ArgsLen`/`ArgsSince`/`NotWellKnownLockScript`/`NotWellKnownTypeScript`，`pool.rs:736-899`），且**不写 `recent_reject`** | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_10_well_known_scripts_only_matrix` → `assert_jsonrpc_error(-1102)` |
| `TPO-IN-11` | `outputs_validator`（非法枚举与类型） | `[tx, "Passthrough"]`、`[tx, "WELL_KNOWN_SCRIPTS_ONLY"]`、`[tx, "default"]`、`[tx, "other"]`、`[tx, ""]`、`[tx, 0]`、`[tx, true]`、`[tx, {}]`、`[tx, []]` | 枚举大小写/未知值/类型异常 | code `-32602`，message 含 `"Invalid parameter for \`outputs_validator\`"`，明确提示 `"expected one of \`passthrough\`, \`well_known_scripts_only\`"`（`util/jsonrpc-types/src/pool.rs:115-121`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_11_outputs_validator_invalid_enum_and_types` → `assert_jsonrpc_error(-32602)` |
| `TPO-IN-12` | `target`（`get_fee_rate_statics` & `get_fee_rate_statistics`） | (a) `params: []`；<br>(b) 省略 `params` 字段；<br>(c) `params: [null]` | `Option<Uint64>` 缺省等价类 | 三者均等价于 `target = 21`（`"0x15"`，`rpc/src/util/fee_rate.rs:6,80`），且两别名接口返回值逐字节一致 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_12_fee_rate_target_defaults_and_alias_equivalence` → `expected is not None and set(expected.keys()) == {'mean', 'median'}` |
| `TPO-IN-13` | `target`（下边界与偶数向上取奇） | `["0x0"]`、`["0x1"]`、`["0x2"]`、`["0x3"]`、`["0x14"]` (20)、`["0x15"]` (21) | 业务边界（`is_even -> +1`） | **全部合法不报错**！`fee_rate.rs:81-83` 将偶数 `+1`：`"0x0"` 与 `"0x1"` 均统计最近 1 块；`"0x2"` 与 `"0x3"` 均统计最近 3 块；`"0x14"` 与 `"0x15"` 均统计最近 21 块（在特定块高布置差异费率精确验证生效窗口长度） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_13_fee_rate_target_lower_bound_and_even_to_odd` → `assert_fee_rate_statistics_consistent(params_env.client, target=target)` |
| `TPO-IN-14` | `target`（上边界与 `MAX_TARGET=101` 钳制） | `["0x64"]` (100)、`["0x65"]` (101)、`["0x66"]` (102)、`["0xfffffffffffffffe"]` (`u64::MAX-1`)、`["0xffffffffffffffff"]` (`u64::MAX`) | 业务上边界与钳制规则 | **全部合法不报错**！`fee_rate.rs:81-84` 先 `saturating_add(1)`（偶数）再 `min(101, target)`：以上 5 个输入均等价于 `target = 101`（在高度 >105 处放置历史高费率块于第 102 块之前，验证 5 个输入结果一致且均不含第 102 块之前的交易） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_14_fee_rate_target_upper_bound_and_101_clamp` → `assert_fee_rate_statistics_consistent(params_env.client, target=101)` |
| `TPO-IN-15` | `target`（`u64` 整数溢出） | `["0x10000000000000000"]`（`u64::MAX + 1`） | `u64` 溢出边界 | serde 层拦截返回 code `-32602`，message 含 `"Invalid Uint64 0x10000000000000000: number too large to fit in target type"`（`util/jsonrpc-types/src/uints.rs:76-78`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_15_fee_rate_target_u64_overflow` → `assert_jsonrpc_error(-32602)` |
| `TPO-IN-16` | `target`（非法 `Uint64` 编码与类型） | 冗余前导零 `"0x00"`/`"0x01"`/`"0x015"`；缺 `0x` `"21"`；大写 `"0X15"`；仅 `"0x"`/`""`；负号 `"-0x1"`/`"0x-1"`；非 hex `"0xg"`/`"0x 1"`；裸 JSON 数字 `0`/`21`/`-1`；布尔/对象/数组 | `Uint64` 格式与类型异常 | 全部返回 code `-32602`，message 分别命中 `"with redundant leading zeros"` / `"without \`0x\` prefix"` / `"invalid digit found in string"` / `"expected a hex-encoded, 0x-prefixed Uint64"` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_16_fee_rate_target_invalid_uint64_encoding` → `assert_jsonrpc_error(-32602)` |
| `TPO-IN-17` | `target`（Rust `from_str_radix` 正号边界） | `["0x+1"]`、`["0x+15"]` | Rust stdlib 正号特性哨兵 | **已知实现行为**：`u64::from_str_radix("+1", 16)` 返回 `Ok(1)`（`uints.rs:76`），当前实现分别等价于 `"0x1"` 与 `"0x15"`（不报错，见第 7 节规格确认项） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_17_fee_rate_target_rust_plus_sign` → `assert_jsonrpc_result(params_env.client.call_full(method, ['0x+15'])) == assert_jsonrpc_result(params_env.client.call_full(method, ['0x15']))` |
| `TPO-IN-18` | `tx_hash`（`remove_transaction` 合法等价类与极值） | (a) 全小写 pending `tx_hash`；<br>(b) 全大写 `"0x" + tx_hash[2:].upper()` 及混合大小写；<br>(c) 全零 `"0x" + "0"*64` 与全 F `"0x" + "f"*64` / `"0x" + "F"*64` | 大小写等价与上下边界 | (a)/(b) 大小写不敏感，均命中并移除目标交易返回 `true`；<br>(c) 通过 `H256` 校验，因池中无此哈希返回 `false` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_18_remove_transaction_valid_case_and_extremes` → `assert_jsonrpc_result(params_env.client.call_full('remove_transaction', ['0x' + h_b[2:].upper()])) is True` |
| `TPO-IN-19` | `tx_hash`（`remove_transaction` 前缀与长度异常） | 缺 `0x` 的 64 位 hex、`"0X" + 64 hex`、仅 `"0x"`、`""`、长度 63/62/65/66 位 hex | `H256` 前缀与 `64±1/2` 长度边界 | code `-32602`，message 含 `"invalid format"` 或 `"invalid length"` 与 `"expected a 0x-prefixed hex string with 64 digits"`（`util/fixed-hash/core/src/serde.rs:42-51`） | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_19_remove_transaction_prefix_and_length_errors` `[missing_prefix]` `[upper_prefix]` `[prefix_only]` `[empty]` `[len_62]` `[len_63]` `[len_65]` `[len_66]` → `assert_jsonrpc_error(-32602)` |
| `TPO-IN-20` | `tx_hash`（`remove_transaction` 字符/类型/空白/超长串） | 非 hex 字符（`'g'`/`' '`、`'-'`、非 ASCII）；错误 JSON 类型（`null`/`0`/`true`/`{}`/`[]`）；前后空白（`" 0x..."`/`"0x... "`/`"0x...\n"`）；10KB 超长串 `"0x" + "a"*10240` | 字符/类型/空白与抗 DoS | 全部 O(1) 返回 code `-32602`，不发生内存/CPU 放大或服务异常 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_20_remove_transaction_chars_types_whitespace_dos` `[trailing_g]` `[inner_space]` `[inner_minus]` `[non_ascii]` `[null]` `[int]` `[bool]` `[dict]` `[list]` `[leading_space]` `[trailing_space]` `[trailing_newline]` `[oversized_10kb]` → `assert_jsonrpc_error(-32602)` |
| `TPO-IN-21` | `test_tx_pool_accept` & `send_test_transaction`（全链路校验优先级） | 单用例组合双错验证严格分层优先级：<br>(a) 禁用模块 + 畸形 `tx` -> `-4`；<br>(b) 低费率/512001B 交易 + 非 well-known 输出 + `"well_known_scripts_only"` -> `-1102`（早于 `non_contextual_verify`）；<br>(c) 512001B 超限交易 + 已在 `verify_queue` -> `-1110`（早于 `Duplicated`）；<br>(d) 池中已存在交易 + 签名错误 -> `-1107`（`check_duplicate_proposal_id` 早于 `verify_rtx`） | 跨层流水线优先级 `P` 哨兵 | 精确锁定执行序：`Module(-4) > JSON(-32700) > Serde(-32602) > OutputsValidator(-1102) > non_contextual_verify(-302/-1110/-1108) > orphan/verify_queue Duplicated(-1107) > pool_map Duplicated(-1107) > resolve(-301) > check_tx_fee(-1104/-1108) > verify_rtx(-302)` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupAVerifyCyclesAndQueue::test_verify_queue_size_observation_and_clear` → `serialized_size_in_block(oversized) == 512001` + `assert_jsonrpc_error(-1110)`<br>- [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_21_pipeline_validation_priority` → `assert_jsonrpc_error(-1104)` + `assert_jsonrpc_error(-1102)` + `assert_jsonrpc_error(-1110)` + `assert_jsonrpc_error(-1107)`<br>- [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_disable_pool_module_returns_minus_4` → `_assert_disabled_module_calls` + `assert_jsonrpc_error(-4)` + `'rpc.modules' in err['message']`<br>- [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_disable_integration_test_and_non_dummy_pow_panic` → `_assert_disabled_module_calls` + `assert_jsonrpc_error(-4)` + `'rpc.modules' in err['message']` |
| `TPO-IN-22` | `test_tx_pool_accept` & `send_test_transaction`（多参反序列化顺序） | (a) `["bad_tx", "bad_validator"]`（两参均错）；<br>(b) `[low_fee_tx, "bad_validator"]`（`tx` 合法结构但低费率，第 2 参非法枚举） | 位置参数解析顺序 `P` | (a) 按位置从左到右解析，优先报 `tx` 反序列化错误 `-32602`；<br>(b) 先完成全部参数反序列化再进业务层，报 `outputs_validator` 错误 `-32602` 而非 `-1104` | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_in_22_multi_arg_deserialization_order` → `assert_jsonrpc_error(-32602)` |

---

## 3. 出参逐字段状态分析表与核心真值矩阵

### 3.1 预检 / 估算 vs 实操分歧真值矩阵（`test_tx_pool_accept` × `estimate_cycles` × `send_test_transaction` × `send_transaction`）

> 本表是域 2 预检一致性的核心真值表，逐项对照 `tx-pool/src/process.rs` 与 `rpc/src/module/chain.rs`、`pool.rs`、`test.rs` 源码核验得出。**标注 `⚠️ 分歧` 的行均为源码级已知行为分歧点**，必须由黑盒测试显式锁定。

| 场景类别 | `test_tx_pool_accept`（同步干跑） | `estimate_cycles`（仅跑脚本） | `send_test_transaction`（异步 `VerifyQueue`） | `send_transaction`（同步入池基线） | 源码分歧根因 |
| --- | --- | --- | --- | --- | --- |
| 常规合法单笔交易（链上 Live Input） | `Ok({cycles, fee})`（无副作用） | `Ok({cycles})` | 同步 `Ok(tx_hash)` -> 异步进 `pending` | `Ok(tx_hash)` -> 进 `pending` | 一致（`INV-POOL-04`） |
| 依赖池中未确认父交易输出 | `Ok({cycles, fee})` | **`⚠️ -301 Resolve(Unknown)`** | 同步 `Ok` -> 异步进 `pending` | `Ok(tx_hash)` -> 进 `pending` | `CyclesEstimator` 只查 `Snapshot` `COLUMN_CELL`（`chain.rs:2397-2409`），不查 `PoolCell` |
| `outputs_validator = "well_known_scripts_only"` 违规 | 同步 `-1102` | **不校验，仍 `Ok`** | 同步 `-1102`（不含内置主/测试网脚本） | 同步 `-1102` | `estimate_cycles` 无 `outputs_validator`；`IntegrationTest` 未调 `build_well_known_*` |
| 零费率 / 低费率（`< min_fee_rate`） | 同步 `-1104`（不落库） | **`⚠️ Ok({cycles})`** | **`⚠️ 同步 Ok`** -> 异步落库 `rejected(LowFeeRate)` | 同步 `-1104` + 落库 `rejected(LowFeeRate)` | `estimate_cycles` 不算 fee；`send_test_transaction` 异步校验 |
| `outputs > inputs`（总输出超输入） | 同步 `-1108 Malformed` | **`⚠️ Ok({cycles})`** | **`⚠️ 同步 Ok`** -> 异步落库 `rejected(Malformed)` | 同步 `-1108` + 落库 `rejected(Malformed)` | `DaoCalculator::transaction_fee` 仅在 `check_tx_fee` 调用 |
| 未成熟 cellbase / 未满足 `since` | 同步 `-302 Verification` | **`⚠️ Ok({cycles})`** | **`⚠️ 同步 Ok`** -> 异步落库 `rejected(Verification)` | 同步 `-302` + 落库 `rejected(Verification)` | `CyclesEstimator` 仅跑 `ScriptVerifier`（`chain.rs:2431`），不跑 `ContextualTransactionVerifier` |
| `tx_size == 512_001 B`（超池上限） | 同步 `-1110`（不落库） | **`⚠️ Ok({cycles})`** | 同步 `-1110`（不落库） | 同步 `-1110`（不落库） | `estimate_cycles` 不调用 `non_contextual_verify` |
| 空 `inputs: []` / cellbase-like | 同步 `-302` / `-1108` | **`⚠️ Ok({"cycles":"0x0"})`** | 同步 `-302` / `-1108` | 同步 `-302` / `-1108` | `resolve_transaction` 跳过 cellbase 输入解析（`cell.rs:720`） |
| 交易已在 `pool_map`（重复提交） | 同步 `-1107 Duplicated` | **`⚠️ Ok({cycles})`** | **`⚠️ 同步 Ok(tx_hash)`** -> 异步 `Duplicated` 仅重广播不落库 | 同步 `-1107 Duplicated`（重广播不落库） | `resumeble_process_tx` 仅检 `orphan`/`verify_queue`，不检 `pool_map`（`process.rs:349-357`） |
| 交易已在 `orphan` / `verify_queue` | 同步 `-1107 Duplicated` | `Ok` 或 `-301`（若父未上链） | 同步 `-1107 Duplicated` | 同步 `-1107 Duplicated` | `test_accept_tx`/`process_tx`/`resumeble_process_tx` 均前置检查两者 |
| **池内输入冲突 + RBF 关闭**（`min_rbf_rate <= min_fee_rate`） | **`⚠️ Ok({cycles, fee})`** | **`⚠️ Ok({cycles})`** | **`⚠️ 同步 Ok`** -> 异步落库 `rejected(Resolve/Dead)` | **同步 `-301 Resolve(Dead)`** + 落库 | **`_test_accept_tx` 不调 `submit_entry`！`pre_check` 见池冲突即放行 `Ok`（`process.rs:297-315`）** |
| **池内输入冲突 + RBF 开启但违规**（费率不足/含新未确认输入/引用冲突 `cell_dep`/>100 后代） | **`⚠️ Ok({cycles, fee})`** | **`⚠️ Ok({cycles})`** | **`⚠️ 同步 Ok`** -> 异步落库 `rejected(RBFRejected)` | **同步 `-1111 PoolRejectedRBF`** + 落库 | **`check_rbf` 仅在 `submit_entry` 执行（`process.rs:112`），`_test_accept_tx` 完全跳过！** |
| **交易池已满（`max_tx_pool_size`）且新交易低费率** | **`⚠️ Ok({cycles, fee})`** | `Ok({cycles})` | **`⚠️ 同步 Ok`** -> 异步落库 `rejected(Full)` | **同步 `-1106 PoolIsFull`** + 落库 | **`limit_size` 仅在 `submit_entry` 执行（`process.rs:156-158`），`_test_accept_tx` 完全跳过！** |
| **祖先链超 `max_ancestors_count`**（`>= 1000`） | **`⚠️ Ok({cycles, fee})`** | `-301`（父未上链） | **`⚠️ 同步 Ok`** -> 异步落库 `rejected(ExceededMaximumAncestorsCount)` | **同步 `-1105`** + 落库 | `check_ancestors_count` 仅在 `_submit_entry` -> `pool_map.add_entry` 执行 |
| `tx_pool.max_tx_verify_cycles < cycles <= max_block_cycles` | `Ok({cycles, fee})` | `Ok({cycles})` | 同步 `Ok` -> 异步进 `pending` | `Ok(tx_hash)` -> 进 `pending` | 本地提交 `declared_cycles = None`，三者上限均为 `consensus.max_block_cycles`（`3_500_000_000`，`process.rs:725`） |
| `cycles > consensus.max_block_cycles` / 脚本返回非零 | 同步 `-302`（不落库） | 同步 `-302` | **`⚠️ 同步 Ok`** -> 异步落库 `rejected(Verification)` | 同步 `-302` + 落库 `rejected(Verification)` | `send_test_transaction` 异步执行 `VerifyMgr` + `after_process` |

### 3.2 破坏性管理操作副作用真值矩阵（`remove_transaction` vs `clear_tx_pool`）

| 底层状态 / 关联读接口 | `remove_transaction(tx_hash)`（命中目标） | `clear_tx_pool()` | 源码依据 |
| --- | --- | --- | --- |
| 返回值 | `true`（未命中返 `false`） | `null` | `pool.rs:255,323` |
| `pool_map`（`Pending`/`Gap`/`Proposed`） | 移除目标及**全部子孙依赖链**（`input` + `cell_dep`） | **全部清空**，`total_tx_size/cycles/last_txs_updated_at` 归 `0` | `pool.rs:355-360,515-521`、`pool_map.rs:260-283,410-419` |
| `orphan` 池 | **命中即移除并返 `true`**（优先级 2，次于 `verify_queue`） | **⚠️ 不清空！** `tx_pool_info().orphan` 保持不变 | `process.rs:452-457, 924-928` |
| `verify_queue` | **命中即移除并返 `true`**（优先级 1） | **⚠️ 不清空！** 需另调 `clear_tx_verify_queue()` | `process.rs:446-451, 924-928`、`service.rs:988-993` |
| `conflicts_cache` / `committed_txs_hash_cache` | 不清空（`get_raw_tx_pool(true).conflicted` 不受影响） | **全部重置为空**（`conflicted == []`） | `pool.rs:518-520` |
| `recent_reject`（5-shard RocksDB） | **不写入、不清除**（被移除交易在 `get_transaction` 变 `"unknown"`） | **不写入、不清除**（已有 `"rejected"` 记录保持不变） | `process.rs:445-460`、`pool.rs:515-521` |
| `get_block_template` 缓存 | **⚠️ 不通知 `block_assembler`！模板可能残留已移除交易/提案（脏缓存风险）** | **立即发送 `BlockAssemblerMessage::Reset(snapshot)` 清空模板（无脏缓存）** | `process.rs:445-460, 929-937`、`service.rs:680-683`、`block_assembler/mod.rs:485-488` |
| `get_transaction` / `tx_pool_info` / `get_raw_tx_pool` / `get_pool_tx_detail_info` | 立即同步更新（被移交易变 `"unknown"`；若仅移子交易，父交易 `min_replace_fee` 立即回落） | 立即同步归零（池中交易全变 `"unknown"`，`pending/proposed` 全空） | `service.rs:880-1019` |

---

### 3.3 跨接口一致性 Oracle 清单（挂钩 `INV-POOL-*` 与 `INV-CHAIN-*`）

| 挂钩不变量 ID | 校验维度 | 交叉比对 RPC 接口 | 必须满足的精确不变量 |
| --- | --- | --- | --- |
| **`INV-POOL-01`** | 交易池计数与容量守恒 | `tx_pool_info()` / `get_raw_tx_pool(true)` / `remove_transaction` / `clear_tx_pool` | 每次 `remove_transaction` 或 `clear_tx_pool` 后，`tx_pool_info` 的 `pending`/`proposed`/`total_tx_size`/`total_tx_cycles` 与 `get_raw_tx_pool(true)` 逐笔求和严格相等（清池后全为 `"0x0"`） |
| **`INV-POOL-02`** | `cycles` 与池状态跨接口等价 | `estimate_cycles` / `test_tx_pool_accept` / `get_transaction` / `get_raw_tx_pool(true)` / `get_pool_tx_detail_info` | 对链上活输入合法交易：`estimate_cycles.cycles == test_tx_pool_accept.cycles == get_transaction.cycles == get_raw_tx_pool(true)[tx].cycles`；移除或清池后 `get_pool_tx_detail_info.entry_status == "unknown"` |
| **`INV-POOL-03`** | 删子交易后 `min_replace_fee` 联动 | `remove_transaction` + `get_transaction(parent)` + `tx_pool_info` | 移除父交易 A 的子交易 C（`input` 或 `cell_dep`）后，A 的 `min_replace_fee` 立即减少精确的 `C.fee`（匹配 `sum(A + remaining_desc.fee) + floor(min_rbf_rate * A.size / 1000)`） |
| **`INV-POOL-04`** | 预检与实操一致性（及显式分歧边界） | `test_tx_pool_accept` / `estimate_cycles` / `send_transaction` / `send_test_transaction` | 无池冲突/未满池/未超祖先上限时，`test_tx_pool_accept` 与 `send_transaction` 在通过/拒绝与 `cycles`/`fee` 上逐单位一致；在 RBF 关闭/违规、满池、超祖先上限场景下按 3.1 节显式锁定分歧 |
| **`INV-POOL-05`** | 拒绝落库与非落库边界 | `test_tx_pool_accept` / `remove_transaction` / `clear_tx_pool` / `send_test_transaction` / `get_transaction` | `test_tx_pool_accept` 失败、`remove_transaction`、`clear_tx_pool`、`send_test_transaction` 同步拒绝或池内 `Duplicated` 均**不写 `recent_reject`**（`get_transaction` 为 `"unknown"`）；`clear_tx_pool` 不抹除既有 `recent_reject`；`send_test_transaction` 异步上下文失败必写 `recent_reject`（变 `"rejected"`） |
| **`INV-CHAIN-01` / `INV-CHAIN-02`** | 规范链统计与区块周期对账 | `get_fee_rate_statistics` / `get_block(with_cycles=true)` / `get_transaction` / `estimate_cycles` | `get_fee_rate_statistics` 统计的每笔非 cellbase 交易的 `cycles` 与 `get_block(with_cycles=true).cycles[i-1]`、`estimate_cycles` 完全一致；独立公式算得的 `mean`/`median` 逐 Shannon/KW 精确相等 |

---

### 3.4 出参逐字段与副作用原子测试点表（`TPO-OUT-*`）

> 共 **24 个** 原子测试点（`TPO-OUT-01` ~ `TPO-OUT-24`）。

| 测试点 ID | 目标接口 / 字段 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `TPO-OUT-01` | `test_tx_pool_accept` (`EntryCompleted`) | 对单输入与多输入/多输出合法交易先后调用 `test_tx_pool_accept` 与 `send_transaction` | 顶层精确 2 键：`cycles`、`fee`（全小写无冗余前导零 `0x` hex，无 `null`）；`fee` 精确等于独立计算 `sum(inputs) - sum(outputs)`，且 `cycles`/`fee` 与入池后 `get_transaction` / `get_raw_tx_pool(true)` 逐单位相等（`INV-POOL-04`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preflight_verify_cache_toctou_and_async_send` → `assert_preflight_matches_pool`<br>- [x] `test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py::test_real_node_pure_python_tx_full_lifecycle` → `assert_preflight_matches_pool` |
| `TPO-OUT-02` | `test_tx_pool_accept`（严格无副作用） | 在双节点互联环境中，分别对 (a) 合法交易、(b) 低费率失败交易、(c) 脚本验证失败交易调用 `test_tx_pool_accept` | 调用前后本节点与 peer 的 `tx_pool_info` 全部计数器（`pending`/`proposed`/`orphan`/`verify_queue_size`/`total_tx_size`/`total_tx_cycles`）、`get_raw_tx_pool` 零变动；三笔交易在 `get_transaction` 中均保持 **`"unknown"`**（失败路径绝不写入 `recent_reject`，`INV-POOL-05`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preflight_verify_cache_toctou_and_async_send` → `client.get_transaction(calc_tx_hash(child_tx), '0x2', False)['tx_status']['status'] == 'unknown'`<br>- [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_preflight_accept_zero_peer_propagation` → `assert_jsonrpc_error(-1104)` |
| `TPO-OUT-03` | `test_tx_pool_accept`（池内父子依赖链） | 先 `send_transaction` 提交父交易 A（处 `pending` 或 `proposed`），再对消费 A 输出的子交易 B 及 `cell_dep` 引用 A 输出的子交易 C 调用 `test_tx_pool_accept` | 均成功返回精确 `EntryCompleted { cycles, fee }`（验证 `OverlayCellProvider(PoolCell, Snapshot)` 解析池内输出），且 B/C 未实际入池 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preflight_verify_cache_toctou_and_async_send` → `int(res['fee'], 16) == 5000` + `client.get_transaction(calc_tx_hash(child_tx), '0x2', False)['tx_status']['status'] == 'unknown'` + `assert_preflight_matches_pool` + `admitted == res` |
| `TPO-OUT-04` | `test_tx_pool_accept`（错误路径一致性） | 单错构造并验证以下拒绝：`LowFeeRate (-1104)`、`Duplicated (-1107)`（覆盖 `pool_map` / `orphan` / `verify_queue` 三处）、`Malformed (-1108)`（cellbase-like / `outputs > inputs`）、`Resolve (-301)`（unknown input / dead on-chain cell / invalid `header_dep`）、`Verification (-302)`（错 witness / 未成熟 cellbase / 未满足 `since` / DAO pre-script size 错 / 超 `max_block_cycles`） | 返回与 `send_transaction` 相同的精确错误码与 `error.data` 类型特征，且预检全部不写入 `recent_reject` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preflight_verify_cache_toctou_and_async_send` → `preflight['data'] == sent['data']` + `assert_jsonrpc_error(-1107)` + `_assert_recent_reject`<br>- [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_input_validation_resolve_verify_and_reject_recording` → `_assert_preflight_rejection` + `status['status'] == 'unknown' and status['reason'] is None`<br>- [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_maturity_dao_precheck_and_rbf_off_boundaries` → `_assert_preflight_rejection` + `assert_jsonrpc_error(-302)`<br>- [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupAVerifyCyclesAndQueue::test_verify_queue_size_observation_and_clear` → `assert_jsonrpc_error(-1107)` + `client.get_transaction(bundle.tx_hash)['tx_status']['status'] == 'unknown'`<br>- [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_orphan_pool_isolation_clear_remove_and_wakeup` → `assert_jsonrpc_error(-1107)` + `client_b.get_transaction(staged.orphan_remove.tx_hash)['tx_status']['status'] == 'unknown'`<br>- [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_high_cycles_tiers_and_cycles_bound_weight` → `assert_jsonrpc_error(-302)` + `client.get_transaction(burn_h)['tx_status']['status'] == 'unknown'` |
| `TPO-OUT-05` | `test_tx_pool_accept`（**预检 vs 实操分歧-A：RBF**） | 池内存在 `pending` 交易 A（含子交易 A_child）；构造与 A 冲突的双花交易 B：<br>(a) RBF 关闭节点（`min_rbf_rate <= min_fee_rate`）；<br>(b) RBF 开启但 `B.fee == min_replace_fee - 1`；<br>(c) RBF 开启且 B 含新未确认输入或 `cell_dep` 引用 A/A_child | 在 (a)/(b)/(c) 全部 3 种场景下，**`test_tx_pool_accept(B)` 返回 `Ok(EntryCompleted)`**（因 `_test_accept_tx` 跳过 `submit_entry`/`check_rbf`），而紧接着 `send_transaction(B)` 分别返回 **`-301 Resolve(Dead)`** 与 **`-1111 PoolRejectedRBF`**！ | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_maturity_dao_precheck_and_rbf_off_boundaries` → `_verify_aux_rbf_off_unlock` |
| `TPO-OUT-06` | `test_tx_pool_accept`（**预检 vs 实操分歧-B：满池与超祖先**） | 在小 `max_tx_pool_size` 节点填满交易池，构造费率低于池内最低交易的合法交易 T_low（另关联超 `max_ancestors_count` 场景） | **`test_tx_pool_accept(T_low)` 返回 `Ok(EntryCompleted)`**（跳过 `limit_size`），而紧接着 `send_transaction(T_low)` 返回 **`-1106 PoolIsFull`** 并落库 `recent_reject(Full)` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupCFullPoolShrinkAndExpiry::test_full_pool_eviction_priority_and_preflight_divergence` → `assert_jsonrpc_result` + `assert_jsonrpc_error(-1106)`<br>- [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_max_ancestors_count_clamp_raise_and_cell_ref_eviction` → `int(preflight['fee'], 16) == 1000` |
| `TPO-OUT-07` | `estimate_cycles` (`EstimateCycles` 与一致性) | 对常规 secp256k1 交易及自定义脚本交易调用 `estimate_cycles`，随后提交并打包上链 | 顶层精确 1 键 `cycles`（`0x` 全小写无前导零 hex）；与 `test_tx_pool_accept.cycles`、`get_transaction(pending/proposed/committed).cycles`、`get_block(with_cycles=true).cycles[idx-1]` 逐 Cycle 相等（`INV-POOL-02`/`INV-CHAIN-02`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_estimate_cycles_matrix_and_limits` → `int(acc['cycles'], 16) == est_val` |
| `TPO-OUT-08` | `estimate_cycles`（跳过非脚本校验矩阵） | 分别构造：(a) 零手续费交易；(b) `outputs > inputs` 交易；(c) 非 well-known 输出脚本交易；(d) 消费未成熟 cellbase（块高差 `< cellbase_maturity`）；(e) 未满足 `since` 相对/绝对时间锁；(f) 已在 `tx_pool` 中或与 `pending` 交易双花的交易 | 6 类交易在 `estimate_cycles` 中**全部成功返回精确 `cycles`**（`CyclesEstimator` 仅运行 `resolve_transaction` + `ScriptVerifier`，不查池、不验费率/容量/成熟度/时间锁） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_estimate_cycles_matrix_and_limits` → `_verify_estimate_cycles_zero_and_skips` |
| `TPO-OUT-09` | `estimate_cycles`（零周期边界） | 构造 (a) `inputs: [], outputs: [], outputs_data: []`；(b) cellbase-like 交易（无 output type script） | 两者均成功返回 `{"cycles": "0x0"}`（验证 `"0x0"` 编码无冗余前导零） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_estimate_cycles_matrix_and_limits` → `client.estimate_cycles(zero_tx) == {'cycles': '0x0'}` |
| `TPO-OUT-10` | `estimate_cycles`（Resolve 失败 `-301`） | 单错构造 4 类解析失败：<br>(a) 输入引用 `pending`/`proposed` 池中父交易输出；<br>(b) 输入引用链上已确认消费（dead）的 Cell；<br>(c) `header_deps` 引用不存在哈希或侧链块哈希；<br>(d) 同一交易含重复 `inputs` | 全部返回 **`-301 TransactionFailedToResolve`**：(a)(b) 报 `OutPoint(Unknown(...))`（实证 `chain.rs:2407` 注释过时，dead cell 不被当 live）；(c) 报 `OutPoint(InvalidHeader(...))`；(d) 报 `OutPoint(Dead(...))` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_estimate_cycles_matrix_and_limits` → `assert_jsonrpc_error(-301)` |
| `TPO-OUT-11` | `estimate_cycles`（Verify 失败 `-302` 与 cycles 上限） | (a) 错误签名/脚本返回非零退出码；<br>(b) 消耗 cycles 介于 `tx_pool.max_tx_verify_cycles (70M)` 与 `consensus.max_block_cycles (3.5B)` 之间；<br>(c) 消耗 cycles 超过 `consensus.max_block_cycles` | (a) 与 (c) 返回 **`-302 TransactionFailedToVerify`**（含 `ValidationFailure` / `ExceededMaximumCycles`）；<br>(b) **成功返回真实 `cycles`**（证明不受 `tx_pool.max_tx_verify_cycles` 限制） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_estimate_cycles_matrix_and_limits` → `assert_jsonrpc_error(-302)` |
| `TPO-OUT-12` | `get_fee_rate_stat*`（冷启动/空块/缺失 `txs_sizes` 返 `null`） | (a) 刚启动仅创世块（`tip == 0`）；<br>(b) 连续挖 25 个空块（仅 cellbase）；<br>(c) 经 `ckb import --skip-all-verify` 导入 `BlockExt.txs_sizes == None` 的区块（CKB #5252） | 三种情况均安全返回 JSON **`null`**（不 panic、不报错、不返 `0` 默认对象） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l1_fee_rate_statistics_window_math_and_alias_parity` → `cold.tip0_fee_stats == cold.tip0_fee_statics and cold.tip0_fee_stats['result'] is None` + `assert_fee_rate_statistics_consistent(client, target=21) is None` |
| `TPO-OUT-13` | `get_fee_rate_stat*`（`mean`/`median` 精确数学 Oracle） | 在统计窗口内确认：<br>(a) 1 笔交易；(b) 2 笔不同费率交易（偶数中位数验证向下取整均值 `(r0+r1)//2`）；(c) 3 笔（奇数中位数）；(d) 含大 cycles 脚本交易使 `floor(cycles * 0.000_170_571_4) > tx_size`（验证 `weight = max(size, cycles_weight)`）；(e) 混合缺失 `txs_sizes` 块与正常块 | 顶层精确 2 键 `mean`、`median`（`0x` 全小写无前导零 hex）；独立按 `weight = max(tx_size, int(cycles * 0.000_170_571_4))`、`rate = (fee * 1000) // weight`、`mean = sum(rates) // N`、`median` 算出的值与响应逐单位完全相等（`INV-CHAIN-02`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l1_fee_rate_statistics_window_math_and_alias_parity` → `assert_fee_rate_statistics_consistent` |
| `TPO-OUT-14` | `get_fee_rate_stat*`（滑动窗口精确边界与排除创世块） | 在块高 `H` 确认 1 笔非 cellbase 交易，设 `target = 5`（有效窗口 `[tip-4 ..= tip]`）：分别在 `tip = H + 4`（恰好在窗内）与 `tip = H + 5`（恰好滑出）查询；另在 `tip = 1` 空块下查 `target = 21`（验证 genesis 块 `number = 0` 系统部署交易不计入） | `tip = H + 4` 包含该交易；`tip = H + 5` 立即滑出变 `null`；`tip = 1` 空块下返回 `null`（证明 `start = max(1, ...)` 永不含 genesis） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l1_fee_rate_statistics_window_math_and_alias_parity` → `assert_fee_rate_statistics_consistent(client, target=5) is not None` + `assert_fee_rate_statistics_consistent(client, target=5) is None` |
| `TPO-OUT-15` | `get_fee_rate_statics` vs `get_fee_rate_statistics`（双别名等价） | 在 `null`、单交易、多交易、不同 `target`（`null`/`"0x0"`/`"0x2"`/`"0x66"`）及非法 `target` 下成对调用两个方法 | 成功结果与错误对象（code/message）**100% 逐字节等价** | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l1_fee_rate_statistics_window_math_and_alias_parity` → `client.call_full('get_fee_rate_statistics', raw_params) == client.call_full('get_fee_rate_statics', raw_params)` |
| `TPO-OUT-16` | `remove_transaction`（单笔移除返回值 `true` vs `false`） | 依次对 (a) `pending` 交易、(b) `gap` 交易（`entry_status == "gap"`）、(c) `proposed` 交易调用 `remove_transaction`，并对同一哈希二次重复调用；另对 (d) 不存在哈希、(e) 已 `committed` 交易、(f) 仅在 `recent_reject` 的交易调用 | (a)(b)(c) 首次均返回 **`true`**，二次重复调用均返回 **`false`**；(d)(e)(f) 均返回 **`false`**（已 `committed` 与 `rejected` 状态不受任何影响） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_remove_clear_dirty_template_revival_and_8_point_reconcile` → `client.remove_transaction(tx_h) is True and client.remove_transaction(tx_h) is False` + `client.remove_transaction(gen_cb) is False` + `client.remove_transaction(h_low) is False` |
| `TPO-OUT-17` | `remove_transaction`（级联移除子孙链 & 局部移除） | 构造依赖树：父 A -> 子 B（`input` 依赖）-> 孙 D（`input` 依赖），且父 A -> 子 C（`cell_dep` 依赖）：<br>(a) 先移除叶子 C，核验 A/B/D 存活且 A 的 `min_replace_fee` 立即扣除 `C.fee`；<br>(b) 再移除父 A（覆盖 `pending`/`proposed` 态），核验级联移除 A/B/D | (a) `remove_transaction(C) == true`，`get_transaction(A).min_replace_fee` 精确回落（`INV-POOL-03`）；<br>(b) `remove_transaction(A) == true`，A/B/D 全部从 `get_raw_tx_pool` 消失且 `get_transaction` 均变为 `"unknown"`，随后再删 B/D 均返回 `false` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_remove_clear_dirty_template_revival_and_8_point_reconcile` → `_verify_cascade_remove_tree` |
| `TPO-OUT-18` | `remove_transaction`（移除 `orphan` 与 `verify_queue` 中交易） | (a) 双节点造出停留在 `orphan` 池的子交易（`tx_pool_info().orphan >= 1`），调用 `remove_transaction(orphan_hash)`；<br>(b) 构造进入 `verify_queue` 的排队交易（`verify_queue_size >= 1`），调用 `remove_transaction(queued_hash)` | 两者均返回 **`true`**，且 `tx_pool_info().orphan` / `verify_queue_size` 立即减 1（核验 `process.rs:445-457` 优先级顺序） | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupAVerifyCyclesAndQueue::test_verify_queue_size_observation_and_clear` → `remaining + admitted == vq_before_rem - 1`<br>- [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_orphan_pool_isolation_clear_remove_and_wakeup` → `client_b.remove_transaction(staged.orphan_remove.tx_hash) is True` + `int(client_b.tx_pool_info()['orphan'], 16) == 1` |
| `TPO-OUT-19` | `remove_transaction`（副作用隔离与 **`get_block_template` 脏缓存实证**） | 节点配置 `[block_assembler]`：`pending` 交易 P 已进入 `get_block_template().proposals`（或 `proposed` 交易 Q 已进入 `get_block_template().transactions`）；调用 `remove_transaction(P)` / `remove_transaction(Q)` 后立即检查全部读接口与 `get_block_template()` | 1. `get_transaction` 变 `"unknown"`（不写 `recent_reject`，`INV-POOL-05`），`tx_pool_info` / `get_raw_tx_pool` / `get_pool_tx_detail_info` 立即同步清零（`INV-POOL-01`/`02`）；<br>2. **【脏缓存实证】**在无新事件触发前，立即调用 `get_block_template()` 仍返回包含已移除 P/Q 的陈旧模板（`remove_tx` 未发 `BlockAssemblerMessage`，见第 7 节风险项！） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_remove_clear_dirty_template_revival_and_8_point_reconcile` → `proposal_short_id(h_p) in client.get_block_template()['proposals']` + `assert_block_template_consistent` |
| `TPO-OUT-20` | `clear_tx_pool`（全池清空与全视图/模板同步对账） | 池内同时保有 `pending`、`gap`、`proposed` 交易及 `conflicts_cache` 冲突记录（`get_raw_tx_pool(true).conflicted` 非空），且 `get_block_template` 含 proposals/transactions；调用 `clear_tx_pool()` | 返回 JSON **`null`**；立即核验：`tx_pool_info` 中 `pending`/`proposed`/`total_tx_size`/`total_tx_cycles`/`last_txs_updated_at` 全部归 `"0x0"`；`get_raw_tx_pool(true)` 的 `pending`/`proposed`/`conflicted` 全空；所有原池交易 `get_transaction` 变 `"unknown"`、`get_pool_tx_detail_info` 变 `"unknown"`；**`get_block_template` 立即清空 proposals 与 transactions（无脏缓存）**（`INV-POOL-01`/`02`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_remove_clear_dirty_template_revival_and_8_point_reconcile` → `client.clear_tx_pool() is None` + `snap_clr.pool_info['pending'] == '0x0' and snap_clr.pool_info['proposed'] == '0x0'` + `snap_clr.raw_verbose['conflicted'] == []` |
| `TPO-OUT-21` | `clear_tx_pool`（不误清 `recent_reject` / `orphan` / `verify_queue`） | 调用 `clear_tx_pool()` 前确保节点同时存在：(a) `recent_reject` 记录 T_rej；(b) `orphan` 池交易 T_orp（`orphan >= 1`）；(c) `verify_queue` 排队交易（若可观测） | `clear_tx_pool()` 后：(a) `get_transaction(T_rej)` **仍为 `"rejected"` 且 `reason` 原样保留**（`INV-POOL-05`）；(b) `tx_pool_info().orphan` **保持不变（未被清空）**；(c) `verify_queue` 不受 `clear_tx_pool` 影响（须由 `clear_tx_verify_queue` 清理） | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupAVerifyCyclesAndQueue::test_verify_queue_size_observation_and_clear` → `int(info_post_clear['verify_queue_size'], 16) >= 2`<br>- [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_orphan_pool_isolation_clear_remove_and_wakeup` → `_assert_orphan_invisibility_and_isolation` + `rej_after['tx_status']['reason'] == staged.rejected_b_reason` |
| `TPO-OUT-22` | `send_test_transaction`（异步入队成功与上下文拒绝落库） | (a) 提交合法交易 T_ok；<br>(b) 提交低费率 T_low、未知输入 T_res、错误签名 T_sig、RBF 费率不足 T_rbf、超 `max_block_cycles` T_cyc | 全部 6 笔均**同步返回 `Ok(tx_hash)`**（全小写 `0x` + 64 hex，等于真实交易哈希）；后台 `VerifyMgr` 执行后：T_ok 变为 `"pending"`；其余 5 笔全部在 `get_transaction` 中变为 **`"rejected"`** 且 `reason` 为合法 JSON（`type` 对应 `LowFeeRate`/`Resolve`/`Verification`/`RBFRejected`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preflight_verify_cache_toctou_and_async_send` → `_verify_async_send_test_transaction` |
| `TPO-OUT-23` | `send_test_transaction`（同步拒绝 vs 池内 `Duplicated` 分歧） | (a) 提交 `outputs_validator` 违规、512001B 超限、cellbase-like、已在 `orphan` 或 `verify_queue` 中的交易；<br>(b) 对**已在 `pool_map` 中**的交易重复调用 `send_test_transaction` | (a) 均**同步返回 RPC 错误**（`-1102`/`-1110`/`-1108`/`-1107`）且**不写入 `recent_reject`**（`get_transaction` 为 `"unknown"`）；<br>(b) **同步返回 `Ok(tx_hash)`**（与 `send_transaction` 同步报 `-1107` 相反！），后台 `after_process` 命中 `Duplicated` 仅重广播、不写 `recent_reject`、原池交易状态不变 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preflight_verify_cache_toctou_and_async_send` → `_verify_async_notify_transaction` |
| `TPO-OUT-24` | `tx_pool_ready`（布尔契约与 IBD/断网/清池解耦） | 节点正常启动后调用 `tx_pool_ready()`；再在 (a) 节点处于 IBD（`get_blockchain_info().is_initial_block_download == true` 且 `sync_state().ibd == true`）、(b) `set_network_active(false)`、(c) `clear_tx_pool()` 后分别调用 | 全部场景严格返回 JSON 布尔 **`true`**（实证 `tx_pool_ready` 仅映射 `TxPoolController.started` 标志，与 IBD/同步进度完全解耦） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_cold_start_genesis_and_pool_ready` → `client.tx_pool_ready() is True` |

---

## 4. 参数联动、尺度边界、状态流转与 `ckb.toml` 配置联动矩阵

### 4.0 参数联动邻接矩阵（`Ø / S / M / P`）与双边界碰撞表

#### 4.0.1 源码级 6 因子邻接矩阵

考察贯穿本组 7 接口的全部 6 类核心因子：`RPC 模块开关`、`tx / tx_hash / target（主入参）`、`outputs_validator`、`池/链状态（Pool/Chain State）`、`[tx_pool] 配置（费率/RBF/池上限）`、`[block_assembler] 配置`。

| 因子 | `RPC 模块开关` | `主入参 (tx/tx_hash/target)` | `outputs_validator` | `池/链状态` | `[tx_pool] 配置` | `[block_assembler]` |
| --- | --- | --- | --- | --- | --- | --- |
| **`RPC 模块开关`** | — | **`P` / `M`**（禁用直接 `-4`，短路反序列化） | **`P` / `M`**（同左） | **`M`**（禁用直接短路，不访问存储/池） | **`M`**（同左） | **`Ø`**（`Pool`/`Chain`/`IntegrationTest` 不受 `block_assembler` 开关禁用，区别于 `Miner`） |
| **`主入参`** | **`P` / `M`** | — | **`P`**（位置 0 先于位置 1 反序列化；业务层 `outputs_validator` 先于 `non_contextual_verify`） | **`S`**（`tx` 输入/依赖、`tx_hash` 查找、`target` 窗口长度共同决定结果） | **`S`**（`tx` 费率/大小/冲突与 `min_fee_rate`/`min_rbf_rate`/`max_tx_pool_size` 强耦合） | **`Ø`**（仅 `remove_transaction` 间接与块模板缓存交互） |
| **`outputs_validator`** | **`P` / `M`** | **`P`** | — | **`M`**（`-1102` 短路后续所有池/链解析与验证） | **`Ø`**（仅与 `rpc.extra_well_known_*_scripts` 耦合，与 `[tx_pool]` 独立） | **`Ø`** |
| **`池/链状态`** | **`M`** | **`S`** | **`M`** | — | **`S`**（池冲突 × RBF 开关、满池 × `max_tx_pool_size`、历史块 × `get_fee_rate_*`） | **`S`**（`clear_tx_pool` 复位模板 vs `remove_transaction` 遗留脏模板） |
| **`[tx_pool] 配置`** | **`M`** | **`S`** | **`Ø`** | **`S`** | — | **`Ø`** |
| **`[block_assembler]`** | **`Ø`** | **`Ø`** | **`Ø`** | **`S`** | **`Ø`** | — |

#### 4.0.2 剪枝策略与 `S / M / P` 双边界碰撞表

- **剪枝结论**：`outputs_validator × [tx_pool] 配置`、`outputs_validator × [block_assembler]`、`[tx_pool] 配置 × [block_assembler]` 为 `Ø`，安全剪枝不做乘积组合；高耦合对集中通过下表 6 个双边界碰撞点定向锁定。

| 碰撞编号 | 关系类型 | 双边界碰撞组合 | 源码依据与预期真值 | 落地关联测试点 |
| --- | --- | --- | --- | --- |
| `TPO-COL-01` | `P` + `M` | `rpc.modules` 缺少 `"Pool"`/`"Chain"`/`"IntegrationTest"` × 畸形入参（非法 JSON-RPC 参数类型 / 非法 `tx_hash`） | `service_builder.rs:289-303` 在反序列化之前返回 `-4 RPCModuleIsDisabled`，不得返回 `-32602` | `TPO-IN-21`、`TPO-CFG-01` ~ `03` |
| `TPO-COL-02` | `P` + `M` | `tx_size == 512_001 B`（超池上限）× 非 well-known 输出 × `outputs_validator = "well_known_scripts_only"` | `pool.rs:645` / `test.rs:771` 先执行 `outputs_validator`，必须返回 **`-1102`** 而非 `-1110` | `TPO-IN-21` |
| `TPO-COL-03` | `S` | `target = "0x0"`（最小偶值）或 `"0xfffffffffffffffe"`（`u64::MAX-1`）× `tip == 0`（创世冷启动）或 `tip > 105`（长链） | `fee_rate.rs:80-84` 先 `saturating_add(1)` 再 `min(101, target)`：`tip==0` 时恒返 `null`；长链时 `"0x0"` 仅含 `tip` 块、`"0xfffffffffffffffe"` 精确钳制为最近 101 块 | `TPO-IN-13`、`TPO-IN-14`、`TPO-OUT-12` |
| `TPO-COL-04` | `S` | `min_rbf_rate == min_fee_rate`（RBF 关闭临界）× 池冲突双花交易 × (`test_tx_pool_accept` vs `send_transaction`) | `pre_check` 忽略 RBF 开关返回 `Ok`，导致 `test_tx_pool_accept` 返回 `Ok(EntryCompleted)` 而 `send_transaction` 报 `-301 Dead` | `TPO-OUT-05`、`TPO-CFG-07` |
| `TPO-COL-05` | `S` | `tx_size == 512_001 B` × (`test_tx_pool_accept` vs `send_test_transaction` vs `estimate_cycles`) | 前两者在 `non_contextual_verify` 同步报 `-1110` 且不落库；`estimate_cycles` 跳过大小限制成功返回 `cycles` | `TPO-SC-02` |
| `TPO-COL-06` | `S` | 有 `[block_assembler]` 且模板已缓存 `pending`/`proposed` 交易 × (`remove_transaction` vs `clear_tx_pool`) | `clear_tx_pool` 发 `BlockAssemblerMessage::Reset` 立即清空模板；`remove_transaction` 未发消息，模板残留脏交易/提案 | `TPO-OUT-19`、`TPO-OUT-20`、`TPO-CFG-10` |

---

### 4.1 Tx Size / Block Size / Cycles 尺度边界专项（`TPO-SC-*`）

> 共 **6 个** 原子测试点（`TPO-SC-01` ~ `TPO-SC-06`）。严格对照 `TRANSACTION_SIZE_LIMIT = 512_000`、`MAX_BLOCK_BYTES = 597_000`、`tx_pool.max_tx_verify_cycles = 70_000_000`、`consensus.max_block_cycles = 3_500_000_000` 及 HTTP/TCP `2 MiB` 实测上限。

| 测试点 ID | 尺度维度 | Producer（样本生产入口） | 撑大来源与精确构造 | 预期行为与源码核验依据 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `TPO-SC-01` | **池上限临界大交易**<br>`tx_size == 512_000 B` | `test_tx_pool_accept` / `estimate_cycles` / `send_test_transaction` | 精确构造 `serialized_size_in_block() == 512_000` 的合法交易（覆盖 `outputs_data` 与 `witnesses` 两种撑大来源），附带足额 `fee >= floor(min_fee_rate * 512_000 / 1000)` | 三接口全部通过：`test_tx_pool_accept.cycles == estimate_cycles.cycles` 且 `fee` 精确匹配；`send_test_transaction` 异步入池后 `tx_pool_info().total_tx_size == 512_000`；随后 `remove_transaction` 返回 `true` 且 `total_tx_size` 归 `0` | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_512kb_boundary_and_five_bloat_sources` → `assert_wire_hex_uint(acc['cycles'], 'accept.cycles') == expected_cycles` + `assert_wire_hex_uint(acc['fee'], 'accept.fee') == fee` + `int(info_async['total_tx_size'], 16) == TX_SIZE_LIMIT` |
| `TPO-SC-02` | **池上限超限交易**<br>`tx_size == 512_001 B` | `test_tx_pool_accept` / `send_test_transaction` / `estimate_cycles` | 在 `TPO-SC-01` 基础上增加 1 字节载荷，使 `serialized_size_in_block() == 512_001` | 1. `test_tx_pool_accept` 与 `send_test_transaction` 均在 `non_contextual_verify`（`util.rs:70-76`）同步返回 **`-1110`**（`ExceededTransactionSizeLimit`），均不写入 `recent_reject`（`get_transaction` 为 `"unknown"`）；<br>2. **`estimate_cycles` 跳过池大小限制，成功返回精确 `cycles`**！ | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_512001b_and_597001b_size_rejection_boundaries` → `_assert_size_limit_1110_unrecorded` |
| `TPO-SC-03` | **共识与池夹缝大交易**<br>`~550 KB` 统计精度 | **`submit_block`**（绕过交易池） | 经 `submit_block` 将一笔 ~550KB（`512_000 < size < 597_000`）合法交易直接上链确认，随后调用 `get_fee_rate_statistics("0x1")` 与 `get_fee_rate_statics("0x1")` | 块内 `BlockExt.txs_sizes` 准确落盘；统计结果按 `weight = max(tx_size, floor(cycles * 0.000_170_571_4))` 与 `floor(fee * 1000 / weight)` 精确输出 `mean == median`，无截断或异常 | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_550kb_gap_tx_reorg_bypass_restart_and_fee_stats` → `asserter_a.assert_all` |
| `TPO-SC-04` | **千笔小交易满块**<br>逼近 `597_000 B` 聚合统计 | `submit_block` / `generate_block` | 单块打包数百笔不同费率小交易贴近 `597_000 B`（并可跨多块覆盖奇/偶样本数），调用 `get_fee_rate_statistics` | `mean`（`u128` 累加防溢出，`fee_rate.rs:14-18`）与 `median`（`sort_unstable`，L20-28）与测试侧独立计算逐 Shannon/KW 完全一致，无超时或内存异常 | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_full_block_high_tx_index_proposals_and_pool_batch_scale` → `_verify_full_block_and_oversize_rejection` |
| `TPO-SC-05` | **高 Cycles 区间分层**<br>`70M < cycles <= 3.5B` vs `> 3.5B` | `test_tx_pool_accept` / `estimate_cycles` / `send_test_transaction` + `generate_block` | 部署循环测试合约构造两档交易：<br>(a) `tx_pool.max_tx_verify_cycles (70M) < cycles <= consensus.max_block_cycles (3.5B)`（如 ~100M cycles，使 `cycles * 0.000_170_571_4 ≈ 17_057 B > tx_size`）；<br>(b) `cycles > 3.5B` | (a) `test_tx_pool_accept`、`estimate_cycles`、`send_test_transaction`（本地 `remote=None`）**全部通过**，上链后 `get_fee_rate_statistics` 命中 **cycles-bound weight**（`weight > tx_size`）并精确匹配公式；<br>(b) `test_tx_pool_accept` 与 `estimate_cycles` 同步返 **`-302`**（`ExceededMaximumCycles`），`send_test_transaction` 同步返 `tx_hash`、异步变 `rejected(Verification/ExceededMaximumCycles)` | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_high_cycles_tiers_and_cycles_bound_weight` → `_verify_100m_cycles_weight` |
| `TPO-SC-06` | **RPC 2 MiB 传输体上限与 Batch 边界** | `test_tx_pool_accept` / `estimate_cycles` / `send_test_transaction` | (a) 单笔 `512_000 B` 交易 JSON 请求体（hex 2× 膨胀 ~1.03MB < 2 MiB）；<br>(b) 单次 Batch 含 2 笔 `512_000 B` 交易预检请求（JSON 体 > 2 MiB）经 HTTP 与 TCP 发送 | (a) HTTP/WS/TCP 三通道成功；<br>(b) 因 `rpc/src/server.rs` 未挂载 `rpc.max_request_body_size`（默认 10 MiB），HTTP 命中 Axum 默认 `DefaultBodyLimit` **2 MiB** 返回 **`413 Payload Too Large`**，TCP 命中 `LinesCodec` 硬编码 **2 MiB** 上限断连 | - [x] `test_cases/tx_pool_v2/test_pool_scale_and_limits.py::test_rpc_2mib_body_limit_across_http_ws_and_tcp` → `_verify_2mib_payload_and_query_batches` |

---

### 4.2 跨状态转换、Reorg、持久性、并发与多传输层测试点（`TPO-ST-*`）

> 共 **10 个** 原子测试点（`TPO-ST-01` ~ `TPO-ST-10`）。

| 测试点 ID | 场景类别 | 前置与触发动作 | 预期结果（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `TPO-ST-01` | 预检 vs 实操时序背离（TOCTOU） | (a) 对合法交易 T 调用 `test_tx_pool_accept(T)` 返回 `Ok`；在提交前由竞争交易 T' 消费其输入并上链确认（或挖块推进使 `header_dep` 失效），再调用 `send_transaction(T)`；<br>(b) 同样验证 `estimate_cycles(T)` 通过后输入被上链消费再提交失败 | 预检无锁保留；后续 `send_transaction(T)` 精确返回 `-301 TransactionFailedToResolve` 并写入 `recent_reject`（`get_transaction(T)` 变 `"rejected"`），原已上链 T' 不受影响 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_preflight_verify_cache_toctou_and_async_send` → `assert_jsonrpc_error(-301)` |
| `TPO-ST-02` | `tx_pool_ready` 启动期 `false -> true` 与重启观测 | 构造含较多池内交易的 `persisted_data` 后重启节点，在 RPC 端口监听建立的瞬间起高频轮询 `tx_pool_ready()` | 若命中 `run.rs:69` 到 `service.rs:745` 窗口则先观测 `false` 后单调转为 `true`；一旦返回 `true`，后续反复调用恒为 `true` 且全部 Pool RPC 立刻可用（绝不回跳 `false`） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l1_graceful_restart_persistence_and_pool_ready` → `ready_seq and ready_seq[-1] is True` |
| `TPO-ST-03` | `remove_transaction` / `clear_tx_pool` 后优雅重启持久性 | 节点保有 `pending` 交易 P1/P2 及 `recent_reject` 记录 R1：先 `remove_transaction(P1)`，再停机重启检验 P1 不复活、P2 保留；随后 `clear_tx_pool()` 再停机重启 | 第一次重启后：P1 为 `"unknown"`、P2 恢复 `"pending"`、R1 保持 `"rejected"`；清池重启后：`tx_pool_info` 全零、P2 变 `"unknown"`、R1 仍为 `"rejected"`（`save_pool` 仅落盘当前 `pool_map`，`recent_reject` 独立持久化） | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l1_graceful_restart_persistence_and_pool_ready` → `info2['pending'] == '0x0' and info2['proposed'] == '0x0'` + `client.get_transaction(seeded['p2'], '0x2', False)['tx_status']['status'] == 'unknown'` |
| `TPO-ST-04` | 双节点 Reorg 对 `get_fee_rate_statistics` 的动态重算 | 双节点同步后断连：节点 A 挖 2 块含高费率交易（如 5000 shannons/KW），确认 `get_fee_rate_statistics` 返回 5000；节点 B 挖 4 个空块（或含低费率 1000 交易的块）成更长链，重连触发 A 重组 | 重组完成后节点 A 的 `get_fee_rate_statistics`（与 `get_fee_rate_statics`）立即切换为新主链统计（`null` 或 `1000`），绝不残留分叉链 A 的 5000 统计脏数据 | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_dual_node_side_chain_and_reorg_six_states` → `int(stats_after_15['mean'], 16) < int(chain_a.fee_stats_window_before['mean'], 16)` + `int(stats_after_15['median'], 16) < int(chain_a.fee_stats_window_before['median'], 16)` |
| `TPO-ST-05` | 双节点 Reorg 对 `estimate_cycles` 与 `test_tx_pool_accept` 的快照联动 | 同上分叉场景：节点 A 确认交易 T1（消费 UTXO X），链 A 高度 `hash_A` 被交易 T_hdep 作为 `header_dep`；节点 B 更长链回滚 T1 与 `hash_A` | 重组后：(a) UTXO X 在新 `Snapshot` 恢复 live，消费 X 的新交易在 `estimate_cycles` 中从 `-301` 恢复 `Ok`；(b) 引用被回滚块 `hash_A` 的 T_hdep 在 `estimate_cycles` 与 `test_tx_pool_accept` 中均立刻报 `-301 InvalidHeader` | - [x] `test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py::test_dual_node_side_chain_and_reorg_six_states` → `'result' in est_u4_after` + `assert_jsonrpc_error(-301)` |
| `TPO-ST-06` | `clear_tx_pool` 后同批交易全链路重新提交与上链 | 池中含多笔交易及 `conflicts_cache` 冲突记录 -> `clear_tx_pool()` -> 立即重新 `send_transaction` 提交同一批合法交易 -> 挖块提案并打包确认 | 重新提交全部成功入池（证明 `edges`/`conflicts_cache` 已彻底清空且未写 `recent_reject`），并正常经 `pending -> proposed -> committed` 上链 | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_remove_clear_dirty_template_revival_and_8_point_reconcile` → `_assert_recent_reject` + `client.send_transaction(tx_1, 'passthrough') == h_1` + `client.send_transaction(tx_2b, 'passthrough') == h_2b` |
| `TPO-ST-07` | `remove_transaction` 解除输入占锁解锁竞争交易 | RBF 关闭节点：先 `send_transaction(A)` 消费 UTXO X -> 提交双花 B 失败（`-301 Dead`）-> 调用 `remove_transaction(A)` 返回 `true` -> 立即重新 `send_transaction(B)` | B 成功入池（证明 `remove_entry_edges` 彻底释放了 `edges.inputs` 占锁），`get_transaction(A)` 为 `"unknown"`、`get_transaction(B)` 为 `"pending"` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l0_maturity_dao_precheck_and_rbf_off_boundaries` → `_verify_aux_rbf_off_unlock` |
| `TPO-ST-08` | 并发读写与破坏性操作竞态 | 多线程并发调用 `test_tx_pool_accept` / `estimate_cycles` / `get_fee_rate_statistics` / `tx_pool_ready`，同时后台交错执行 `send_transaction` / `remove_transaction` / `clear_tx_pool` / 挖块 | 全部响应均为合法 JSON-RPC 结果或预期业务错误（如 `-301`/`-1107`），**零 `-1 CKBInternalError`**、无死锁、无字段撕裂、`tx_pool_ready()` 恒 `true` | - [x] `test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py::test_l1_concurrent_submit_races_and_destructive_churn` → `_verify_destructive_churn` |
| `TPO-ST-09` | JSON-RPC Batch 混合请求 | 单次 Batch 数组混编：`tx_pool_ready()`、`get_fee_rate_statistics()`、`get_fee_rate_statics("0x1")`、`estimate_cycles(tx)`、`test_tx_pool_accept(tx)`、非法 `remove_transaction("bad")`、非法 `get_fee_rate_statistics("0x00")` | 返回等长 JSON 数组，每项按 `id` 精确对应，合法项返回预期 `result`，非法项独立返回 `-32602` 互不干扰 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_st_09_batch_mixed_ops_and_estimation` → `assert_jsonrpc_error(-32602)` |
| `TPO-ST-10` | 跨传输层一致性（HTTP vs WebSocket vs TCP） | 启用 `ws_listen_address` 与 `tcp_listen_address`，对 7 接口典型成功与异常请求（含 `-32602`/`-301`/`-1102`/`-1104`）分别经 HTTP、WS、TCP 调用 | 三种传输通道返回的 `result` 与 `error`（`code`、`message`、`data`）完全一致 | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_http_ws_tcp_parity_tx_pool_ops_and_dry_run_smoke` → `_assert_transport_parity` + `assert_jsonrpc_error(code)` |

---

### 4.3 `ckb.toml` 配置项联动矩阵（`TPO-CFG-*`）

> 共 **10 个** 原子测试点（`TPO-CFG-01` ~ `TPO-CFG-10`），并标明 Layer 1 配置层挂钩点。

| 测试点 ID | `ckb.toml` 配置项 | 默认值（源码依据） | 影响机制（源码行号） | 测试构造与预期行为 | Layer 1 配置层挂钩点 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- | --- |
| `TPO-CFG-01` | `rpc.modules`（移除 `"Pool"`） | 含 `"Pool"`（`resource/ckb.toml:185`） | `ServiceBuilder::enable_pool` -> `update_disabled_methods("Pool", ...)`（`service_builder.rs:62-74,289-303`） | 移除 `"Pool"`（保留 `"Chain"`）：调用 `test_tx_pool_accept`/`remove_transaction`/`clear_tx_pool`/`tx_pool_ready`（无论入参合法与否）均返回 **`-4`** 且消息含 ``module `Pool` ``；同节点调用 `estimate_cycles` / `get_fee_rate_statistics` 仍正常 | 挂钩 Layer 1 `rpc.modules` 矩阵 | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_disable_pool_module_returns_minus_4` → `_assert_disabled_module_calls` + `assert_jsonrpc_error(-4)` + `'rpc.modules' in err['message']` |
| `TPO-CFG-02` | `rpc.modules`（移除 `"Chain"`） | 含 `"Chain"`（`resource/ckb.toml:185`） | `ServiceBuilder::enable_chain` -> `update_disabled_methods("Chain", ...)`（`service_builder.rs:56-59,289-303`） | 移除 `"Chain"`（保留 `"Pool"`/`"Experiment"`/`"Stats"`）：调用 `estimate_cycles`/`get_fee_rate_statics`/`get_fee_rate_statistics` 均返回 **`-4`** 且消息含 ``module `Chain` ``（实证不归属 `Experiment`/`Stats`）；同节点 `Pool` 4 接口仍正常 | 挂钩 Layer 1 `rpc.modules` 矩阵 | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_disable_chain_module_returns_minus_4` → `_assert_disabled_module_calls` + `assert_jsonrpc_error(-4)` + `'rpc.modules' in err['message']` |
| `TPO-CFG-03` | `rpc.modules`（`"IntegrationTest"`）× `PoW` 类型 | 默认不含 `"IntegrationTest"`（仅 `integration` 模板含，`ckb.toml:187`） | `service_builder.rs:141-163`：禁用返 `-4`；启用时强制 `assert_eq!(pow, Pow::Dummy)` | (a) dev 链移除 `"IntegrationTest"` -> `send_test_transaction` 返回 **`-4`**（消息含 ``module `IntegrationTest` ``）；<br>(b) 非 `Pow::Dummy` spec 开启 `"IntegrationTest"` -> 节点启动直接 panic 退出并输出 `"Only run integration test on Dummy PoW chain"` | 挂钩 Layer 1 `rpc.modules` + Chain Spec 启动校验 | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_disable_integration_test_and_non_dummy_pow_panic` → `_assert_disabled_module_calls` + `assert_jsonrpc_error(-4)` + `'rpc.modules' in err['message']` + `'Only run integration test on Dummy PoW chain' in combined` |
| `TPO-CFG-04` | `rpc.enable_deprecated_rpc` | `false`（`configs/rpc.rs:55`、`ckb.toml:196`） | `service_builder.rs:25,272-286` 仅拦截 `"deprecated."` 前缀方法；`get_fee_rate_statics` **未带此前缀**（`chain.rs:1576`） | 在默认 `enable_deprecated_rpc = false`（及 `true` 对照）下调用 `get_fee_rate_statics`，验证均**正常成功而不返回 `-2 Deprecated`**（同步锁定该源码实证事实，见第 7 节） | 合并入默认节点测试，零额外启停 | - [x] `test_cases/tx_pool_v2/test_pool_params_and_protocol.py::test_tpo_cfg_04_deprecated_statics_not_disabled` → `statics is not None and set(statics.keys()) == {'mean', 'median'}`<br>- [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_deprecated_rpc_enabled_counterpart_parity` → `assert_jsonrpc_result(resp_statics) == assert_jsonrpc_result(resp_statistics)` |
| `TPO-CFG-05` | `rpc.extra_well_known_lock_scripts` & `extra_well_known_type_scripts` | `[]`（`configs/rpc.rs:57-61`） | `PoolRpcImpl::new`（`pool.rs:489-490`）与 `enable_integration_test`（`launcher/src/lib.rs:537-545`）注入自定义脚本，按 `hash_type`/`code_hash`/`args` 前缀匹配（`pool.rs:912-919`） | 配置自定义 lock 与 type 脚本后，使用 `"well_known_scripts_only"` 分别调用 `test_tx_pool_accept` 与 `send_test_transaction`：匹配前缀 `args` 的输出放行，不匹配 `args` 前缀或未知脚本报 `-1102` | 挂钩 Layer 1 `rpc.extra_well_known_*` | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_extra_well_known_scripts_and_prefix_bug_sentinel` → `assert_jsonrpc_error(-1102)` |
| `TPO-CFG-06` | `rpc.rpc_batch_limit` | `None`（`configs/rpc.rs:45`） | `rpc/src/server.rs:275-282` | 设 `rpc_batch_limit = 5`：5 条混合预检/统计/就绪 Batch 请求成功；6 条返回 `-32602`（`batch size is too large, expect it less than: 5`） | 挂钩 `test_cases/config/test_rpc_batch_limit.py` | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_rpc_batch_limit_across_queries_and_ops` → `_send_batch_and_check_limit` |
| `TPO-CFG-07` | `tx_pool.min_fee_rate` & `tx_pool.min_rbf_rate` | `1000` / `1500`（`ckb.toml:207-209`） | `check_tx_fee`（`util.rs:48-55`）与 `enable_rbf = min_rbf_rate > min_fee_rate`（`pool.rs:81-83`） | (a) 设 `min_fee_rate = 5000`：验证 `test_tx_pool_accept` 同步 `-1104`、`send_test_transaction` 异步落库 `rejected(LowFeeRate)`、`estimate_cycles` 仍成功；<br>(b) 设 `min_rbf_rate == min_fee_rate`（RBF 关闭）：验证冲突双花交易 `test_tx_pool_accept` 返 `Ok` vs `send_transaction` 报 `-301 Dead` | 挂钩 `test_cases/tx_pool_refactor/test_00_rbf_config.py` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupARbfDisabled::test_rbf_disabled_info_echo_conflicted_and_preflight_divergence` → `int(accept_res['fee'], 16) == tx_ds.fee`<br>- [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupBHighFeeAndRbf::test_high_fee_and_rbf_queries_preflight_async_and_estimate` → `int(est_res['cycles'], 16) > 0` + `high_fee_env.asserter.assert_inv_pool_05_reject_boundary` |
| `TPO-CFG-08` | `tx_pool.max_tx_pool_size` | `180_000_000`（`ckb.toml:206`） | `limit_size` 仅在 `submit_entry` 调用（`process.rs:156-158`） | 设极小池容量填满后：验证低费率新交易 `test_tx_pool_accept` 仍返 `Ok`、`send_transaction` 同步 `-1106 (PoolIsFull)`、`send_test_transaction` 异步落库 `rejected(Full)` | 挂钩 `test_cases/tx_pool_refactor/test_12_send_tx_when_tx_pool_limit.py` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupCFullPoolShrinkAndExpiry::test_full_pool_eviction_priority_and_preflight_divergence` → `self._assert_evicted_full` |
| `TPO-CFG-09` | `tx_pool.max_tx_verify_workers` & `tx_pool.max_tx_verify_cycles` | `max(3/4 cores, 1)` / `70_000_000`（`configs/tx_pool.rs:46-48`、`ckb.toml:210`） | `VerifyMgr` 用 `max_tx_verify_workers` 起 worker；本地 `send_test_transaction` 的 `remote = None`，`_process_tx` 用 `consensus.max_block_cycles()` 而非 `max_tx_verify_cycles`（`process.rs:725`） | 设 `max_tx_verify_workers = 1` 且 `max_tx_verify_cycles = 100_000`（低于常规交易 cycles ~500k）：提交常规交易经 `send_test_transaction`，验证仍能经单 worker `VerifyMgr` 异步通过入池（实证本地测试通道不受 `max_tx_verify_cycles` 截断） | 挂钩 Layer 1 `tx_pool.max_tx_verify_*` | - [x] `test_cases/tx_pool_v2/test_pool_config_matrix.py::TestConfigGroupAVerifyCyclesAndQueue::test_zero_fee_rate_and_single_worker_local_cycles_bypass` → `int(pending_view['cycles'], 16) > 100000` |
| `TPO-CFG-10` | `[block_assembler]` 开关与 `update_interval_millis` | 无 `[block_assembler]`（默认 `None`）；`update_interval_millis = 800`（`configs/tx_pool.rs:99-101`） | 无 `block_assembler` 时 `block_assembler_receiver` 被 drop，`clear_pool` 写 error 日志但返 `Ok(())`（`service.rs:648`、`process.rs:930-937`）；有时 `Reset` 立即清空模板而 `remove_tx` 不通知 | (a) 无 `[block_assembler]` 节点调用 `clear_tx_pool()` 正常返回 `null` 且清池生效；<br>(b) 有 `[block_assembler]`（`update_interval_millis = 800`）节点对比 `clear_tx_pool()` 立即清空 `get_block_template` vs `remove_transaction()` 遗留脏模板 | 挂钩 Layer 1 `[block_assembler]` | - [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_non_mining_node_skips_proposed_and_clear_pool_succeeds` → `assert_jsonrpc_result(cli_b.call_full('clear_tx_pool', [])) is None`<br>- [x] `test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py::test_block_assembler_clear_vs_remove_dirty_template_sentinel` → `cli_a.clear_tx_pool() is None` |

---

## 5. `ckb-py-integration-test` 存量覆盖审计（Gap Analysis）

### 5.1 存量文件全量盘点（区分「实质性语义断言」vs「辅助/清场工具」）

对 `nervosnetwork/ckb-py-integration-test@0.211.0`（`64c34a248d2e5559f2cd06260df44e1ee9725efb`）全仓 `test_cases/` 逐一检索这 7 个接口（含 `get_fee_rate_statistics` 别名），结果如下：

| 接口 | 全仓出现文件数 | 实质性语义断言文件 | 仅作辅助/清场调用文件 | 存量测试缺陷与盲区摘要 |
| --- | --- | --- | --- | --- |
| **`test_tx_pool_accept`** | 8 文件 | **2 文件**：<br>• `test_cases/feature/test_test_tx_pool_accept.py`（8 用例：正常/低费率/非法 validator/重复/3 级链/满池被 skip/验证失败/解析失败/改 witness）<br>• `test_cases/tx_pool_refactor/test_21_dao_pre_script_verification.py`（DAO pre-script 对照与 peer 无入池） | **6 文件**：`test_clean_verify_queue_byckbcli.py`、`test_get_live_cell.py`、`test_exec_memory_limit.py`、`test_spawn_memory_limit.py`、`test_oom.py`、`test_20_verify_queue_regressions.py` | **2 处严重存量测试 Bug**：<br>1. `test_test_tx_pool_accept.py:236-286` `test_pool_full` 被 `@pytest.mark.skip` 跳过（原预期与源码相反，因 `_test_accept_tx` 不调 `limit_size`）；<br>2. `test_test_tx_pool_accept.py:325-343` `test_TransactionFailedToVerify` 存在**缩进 Bug**，L337-342 的断言被缩进到 `with pytest.raises` 块内触发异常之后，**永远不会执行**！ |
| **`estimate_cycles`** | 2 代码文件 + 1 mock | **2 文件**：<br>• `test_cases/tx_pool_refactor/test_04_tx_query.py::test_estimate_cycles_pending_tx_successful`（经 `ckb-cli` 测 pending 交易一致性）<br>• `test_cases/ckb_cli/test_support_ckbrpc_106_111.py::test_02_estimate_cycles`（经 `ckb-cli` 测 cellbase 返 0） | 0（另 `test_cases/mocking/estimate_cycles/request.json` 为静态 JSON 样本） | **全仓从未直接通过 RPC 客户端调用 `estimate_cycles`**（均绕道 `ckb-cli`）！零费率/未成熟/池内父交易 `-301`/dead cell `-301`/脚本失败 `-302`/超 `max_block_cycles` 完全空白 |
| **`get_fee_rate_statics`** | 1 文件 | **1 文件**：`test_cases/get_fee_rate_statistics/test_get_fee_rate_statistics.py`（测 3 笔均值/中位数、空块返 `null`、默认 21 块滑出） | 0 | 从未传过任何非 `None` 的 `target` 参数！ |
| **`get_fee_rate_statistics`** | 1 文件 | **1 文件**：`test_cases/get_fee_rate_statistics/test_5252_missing_tx_sizes.py`（CKB #5252 缺失 `txs_sizes` 回归，仅传 `target=5` 与 `6`） | 0 | 未测 `0/1/2/20/21/100/101/102/u64::MAX`/溢出/非法 hex、未测创世冷启动、未测 cycles-bound weight、未与 `statics` 对等比对 |
| **`remove_transaction`** | 10 文件 | **2 文件**：<br>• `test_cases/tx_pool_refactor/test_04_tx_query.py`（验移除 pending 返 `True`）<br>• `test_cases/tx_pool_refactor/test_19_stale_parent_ancestor_eviction.py:318-329`（验移除返 `True` 与二次重复移除返 `False`） | **8 文件**：`test_06_orphan_tx.py`、`test_08_many_tx.py`、`test_13_orphan_tx.py`、`test_16_relayer_retry_after_full_verify_queue.py`、`test_4698.py`、`test_test_tx_pool_accept.py`、`test_rich_indexer_rollback.py`、`test_rich_indexer_state_regressions.py` | 缺失 `gap`/`proposed`/`orphan`/`verify_queue` 移除、父子+`cell_dep` 级联移除、不写 `recent_reject` 验证、以及 `get_block_template` 脏缓存实证 |
| **`clear_tx_pool`** | 20 文件 | **0 文件**（无任何文件专门断言 `clear_tx_pool` 契约！） | **20 文件**全部仅在 `setup_method` 或测试间隙调用作清场工具 | 从未断言返回 `null`、清空 `conflicted`、立即清空 `get_block_template`、以及**不误清 `recent_reject`/`orphan`/`verify_queue`** |
| **`send_test_transaction`** | 1 文件 | **1 文件**：`test_cases/contracts/test_exceeded_maximum_cycles.py`（仅测超 cycles 异步变 `rejected`） | 0 | 预挖 **2000 块** 仅跑 1 个用例；缺失合法异步入池、同步拒绝 vs 异步拒绝分界、池内 `Duplicated` 同步返 `Ok` 分歧、`IntegrationTest` 开关与非 `Dummy` PoW 约束 |
| **`tx_pool_ready`** | 1 文件 | **1 文件（仅冒烟）**：`test_cases/feature/test_alert_removal.py:528`（仅轮询断言 `is True`） | 0 | 缺失启动期窗口观测、IBD/断网/清池下恒 `true` 验证、以及非法入参 `-32602` 与 `Pool` 禁用 `-4` |

---

### 5.2 逐项 Gap Analysis 映射表（72 / 72 全覆盖盘点）

| 分类 | 测试点 ID | 覆盖状态 | 存量位置（文件与用例） | 差距说明 |
| --- | --- | --- | --- | --- |
| **入参**（22） | `TPO-IN-01` ~ `TPO-IN-08` | **未覆盖** | 无 | 缺失 JSON-RPC 帧错误、`Params::Map`、多余位置参数不对称契约、零参边界、`Transaction` `deny_unknown_fields`/缺字段/嵌套类型/语义空畸形三接口对照 |
| | `TPO-IN-09` | **部分覆盖** | `test_test_tx_pool_accept.py`、`test_exceeded_maximum_cycles.py` | 仅传显式 `"passthrough"`，从未覆盖 1 参省略与显式 `null` |
| | `TPO-IN-10` | **未覆盖** | 无 | 全仓从未对 `test_tx_pool_accept` / `send_test_transaction` 测试 `"well_known_scripts_only"` |
| | `TPO-IN-11` | **部分覆盖** | `test_test_tx_pool_accept.py::test_err_outputs_validator` | 仅测 `"other"` 报错文案，缺错误码 `-32602`、大小写、错误类型及 `send_test_transaction` |
| | `TPO-IN-12` | **部分覆盖** | `test_get_fee_rate_statistics.py` | 仅经封装发 `[None]` 给 `get_fee_rate_statics`，未测 `[]`/省略 `params` 及两别名一致 |
| | `TPO-IN-13` ~ `TPO-IN-17` | **未覆盖** | 无（`test_5252` 仅传 `5`/`6`） | 缺失 `target` `0/1/2/20/21/100/101/102/u64::MAX`/溢出/非法 `Uint64`/`0x+1` 边界 |
| | `TPO-IN-18` | **部分覆盖** | `test_04_tx_query.py`、`test_19_stale_parent_ancestor_eviction.py` | 仅覆盖常规小写 `tx_hash`，缺大写/混合大小写与全零/全 F 边界 |
| | `TPO-IN-19` ~ `TPO-IN-22` | **未覆盖** | 无 | 缺失 `tx_hash` 格式/长度/字符/空白/10KB 抗 DoS 及跨层优先级 `P` 哨兵 |
| **出参**（24） | `TPO-OUT-01` | **部分覆盖** | `test_test_tx_pool_accept.py::test_normal_tx`、`test_21_dao_pre_script_verification.py` | 校验了 `cycles`/`fee` 与池一致，未验精确 2 键 Schema、线编码与独立手续费公式 |
| | `TPO-OUT-02` | **部分覆盖** | `test_21_dao_pre_script_verification.py:415-430` | 验了本节点与 peer 未入池，缺失败路径不写 `recent_reject` 与全计数器零变动断言 |
| | `TPO-OUT-03` | **已覆盖** | `test_test_tx_pool_accept.py::test_send_link_tx` | 已覆盖池内 3 级父子链 `test_tx_pool_accept`（可补充 `cell_dep` 依赖子交易） |
| | `TPO-OUT-04` | **部分覆盖** | `test_test_tx_pool_accept.py`、`test_21_dao_pre_script_verification.py` | 测了低费率/重复/解析/DAO（但 `test_TransactionFailedToVerify` L337-342 缩进 Bug 导致断言未跑！），缺 cellbase-like/outputs>inputs/immature/`since`/orphan/verify_queue |
| | `TPO-OUT-05` ~ `TPO-OUT-06` | **未覆盖** | 无（`test_pool_full` 被 skip 且原断言相反） | 完全缺失 RBF 关闭/违规与满池/超祖先上限下的**预检 vs 实操分歧** |
| | `TPO-OUT-07` | **部分覆盖** | `test_04_tx_query.py::test_estimate_cycles_pending_tx_successful` | 绕道 `ckb-cli` 验 `pending` 周期，未直调 RPC 验 1 键 Schema 及 `get_block(with_cycles=true)` 对账 |
| | `TPO-OUT-08` | **未覆盖** | 无 | 缺失 `estimate_cycles` 放行零费率/超输出/未成熟 cellbase/未满 `since`/池双花验证 |
| | `TPO-OUT-09` | **部分覆盖** | `test_support_ckbrpc_106_111.py::test_02_estimate_cycles` | 绕道 `ckb-cli` 测 cellbase 返 `0`，缺空输入交易与直调 RPC 验 `"0x0"` |
| | `TPO-OUT-10` ~ `TPO-OUT-11` | **未覆盖** | 无 | 完全缺失 `estimate_cycles` 的 `-301`（池内父交易/dead cell/invalid header/dup inputs）与 `-302`（脚本失败/超 `max_block_cycles`） |
| | `TPO-OUT-12` | **部分覆盖** | `test_get_fee_rate_statistics.py::test_02`、`test_5252_missing_tx_sizes.py` | 覆盖空块窗口与缺失 `txs_sizes` 返 `null`，缺创世 `tip == 0` 冷启动 |
| | `TPO-OUT-13` | **部分覆盖** | `test_get_fee_rate_statistics.py::test_01, test_02` | 覆盖奇/偶笔简单均值中位数，缺 cycles-bound `weight > tx_size` 分支与 Schema 线编码断言 |
| | `TPO-OUT-14` | **部分覆盖** | `test_get_fee_rate_statistics.py::test_02` | 仅测默认 21 块滑动滑出，缺自定义 `target` 精确边界与排除 genesis 块验证 |
| | `TPO-OUT-15` | **未覆盖** | 无 | 从未成对断言 `get_fee_rate_statics` 与 `get_fee_rate_statistics` 逐字节等价 |
| | `TPO-OUT-16` | **部分覆盖** | `test_19_stale_parent_ancestor_eviction.py:318-329`、`test_04_tx_query.py` | 覆盖 `pending` 移除返 `True` 与二次移除返 `False`，缺 `gap`/`proposed`/`committed`/仅 `recent_reject`/未知 hash |
| | `TPO-OUT-17` ~ `TPO-OUT-19` | **未覆盖** | 无 | 完全缺失父子+`cell_dep` 级联移除、`min_replace_fee` 回落、`orphan`/`verify_queue` 移除返 `true`、不写 `recent_reject` 及 `get_block_template` 脏缓存实证 |
| | `TPO-OUT-20` ~ `TPO-OUT-21` | **未覆盖** | 20 文件仅作清场工具，无契约断言 | 完全缺失 `clear_tx_pool` 返回 `null`、全视图/模板同步清空、以及不误清 `recent_reject`/`orphan`/`verify_queue` 验证 |
| | `TPO-OUT-22` | **部分覆盖** | `test_exceeded_maximum_cycles.py` | 仅覆盖超 cycles 异步变 `rejected`，缺合法交易异步入池与其余上下文拒绝类型 |
| | `TPO-OUT-23` | **未覆盖** | 无 | 缺失 `send_test_transaction` 同步拒绝（不落库）vs 池内 `Duplicated` 同步返 `Ok` 分歧 |
| | `TPO-OUT-24` | **部分覆盖** | `test_alert_removal.py:528` | 仅冒烟断言 `is True`，缺 IBD/断网/清池下恒 `true` 验证 |
| **尺度极值**（6） | `TPO-SC-01` ~ `TPO-SC-04` | **未覆盖** | 无 | 缺失 `512_000B`/`512_001B` 三接口分歧、~550KB 夹缝大交易统计、千笔满块聚合统计 |
| | `TPO-SC-05` | **部分覆盖** | `test_exceeded_maximum_cycles.py`、`test_20_verify_queue_regressions.py:186-189` | 覆盖了局部高 cycles 场景，缺三接口分层对照与 `get_fee_rate_statistics` cycles-bound weight 校验 |
| | `TPO-SC-06` | **未覆盖** | 无 | 缺失 2 MiB HTTP/TCP 传输体与 Batch 载荷边界 |
| **状态/联动**（10） | `TPO-ST-01` ~ `TPO-ST-10` | **未覆盖** | 无 | TOCTOU 背离、启动窗口观测、移除/清池重启持久性、双节点 Reorg 联动、清池/移除恢复、并发竞态、Batch、WS/TCP 一致性全部未覆盖 |
| **配置**（10） | `TPO-CFG-01` ~ `TPO-CFG-10` | **未覆盖** | 无 | 模块开关 `-4`（`Pool`/`Chain`/`IntegrationTest`+非 Dummy PoW panic）、`enable_deprecated_rpc` 实证、`extra_well_known_*`、`rpc_batch_limit`、费率/RBF/满池/Worker/`block_assembler` 配置矩阵全部未覆盖 |

**覆盖率统计汇总（共 72 个原子测试点）**：
- **已覆盖**：**1**（1.4%，IN: 0；OUT: 1 [`TPO-OUT-03`]；SC: 0；ST: 0；CFG: 0）
- **部分覆盖**：**16**（22.2%，IN: 4 [`TPO-IN-09, 11, 12, 18`]；OUT: 11 [`TPO-OUT-01, 02, 04, 07, 09, 12, 13, 14, 16, 22, 24`]；SC: 1 [`TPO-SC-05`]；ST: 0；CFG: 0）
- **未覆盖**：**55**（76.4%，IN: 18；OUT: 12；SC: 5；ST: 10；CFG: 10）
- **精确算术核对**：
  - 按状态加总：`1 + 16 + 55 = 72`（`1.4% + 22.2% + 76.4% = 100.0%`）
  - 按类别加总：IN `22`（`0+4+18`）+ OUT `24`（`1+11+12`）+ SC `6`（`0+1+5`）+ ST `10`（`0+0+10`）+ CFG `10`（`0+0+10`）= **`72`**。

---

### 5.3 `framework/rpc.py` 现有封装瓶颈分析（仅分析，不改代码）

除 [`get_transaction.md` 第 5.3 节](./get_transaction.md) 已指出的 5 处全局瓶颈（吞错误码/`error.data`、丢失 HTTP 状态、不支持 Batch、默认 15×2s 重试）外，针对本组 7 个接口额外存在 **4 处参数封装硬伤**：

1. **`get_fee_rate_statics(self, target=None)` 与 `get_fee_rate_statistics(self, target=None)` 行为不一致且无法发空数组 `[]`**（`framework/rpc.py:96-102`）：
   - 两者均固定发送 `[target]`（`target=None` 时发 `[null]` 而非 `[]`），无法测 `params: []` 与省略 `params`；
   - `get_fee_rate_statistics` 自动将 `int` 转为 `hex(target)`，而 `get_fee_rate_statics` 未做转换，且两者均无法自由透传原始字符串/非法类型以测边界。
2. **`test_tx_pool_accept(self, tx, outputs_validator)` 将可选参数写死为必填**（`framework/rpc.py:257-258`）：缺少默认值，无法发送 1 参 `[tx]` 测试默认 `outputs_validator`。
3. **`send_test_transaction(self, tx, outputs_validator="passthrough")` 始终发送 2 参**（`framework/rpc.py:182-183`）：无法发送 1 参 `[tx]` 或 `[tx, None]` 验证默认行为。
4. **`clear_tx_pool()` / `tx_pool_ready()` / `remove_transaction()` / `estimate_cycles()` 均无法传入多余/缺失参数或非数组 `params`**。

**落地建议**：直接复用阶段 0 底座在 `RPCClient` 新增的 `call_raw` 与 `call_full` helper（见 `get_transaction.md:5.3`），并同步修复 `test_cases/feature/test_test_tx_pool_accept.py` 中 `test_TransactionFailedToVerify` L337-342 的缩进 Bug 与过时的 `test_pool_full` 跳过用例。

---

## 6. 去重合并、夹具复用与分级回归方案

### 6.1 存量耗时痛点诊断与黄金共享夹具映射

- **存量痛点**：
  - `test_cases/contracts/test_exceeded_maximum_cycles.py:17` 仅测 1 条 `send_test_transaction` 超 cycles 用例竟预挖 **2000 个区块**！
  - `test_cases/feature/test_test_tx_pool_accept.py:24` 预挖 **200 块**，`test_04_tx_query.py:15` 预挖 **100 块**，`test_get_fee_rate_statistics.py:15` 预挖 **50 块**；实际上 dev 链 `cellbase_maturity = 4`，预挖 **10–15 块** 即可开始全量交易池预检/管理测试（仅 `target = 101` 上边界测试需按需推进至 ~106 块）。
- **域 2 黄金共享夹具映射**：
  - `GoldenPoolSingleNodeFixture`（1 节点，默认 RBF `1000/1500`，启用 `IntegrationTest` + `[block_assembler]`，预挖 15 块）→ 复用于 `FG-01`、`FG-02` 与 `FG-04` 快路径，挂载域 2 对账器（`INV-POOL-01..05`）；
  - `GoldenReorgPairFixture`（2 节点同步至 15 块后断连分叉）→ 复用于 `FG-05`；
  - `GoldenScaleFixture`（1 节点，启用 WS/TCP + 循环合约，预挖 15 块）→ 复用于 `FG-08`；
  - `IsolatedConfigFixture`（轻量按配置组聚类启停）→ 复用于 `FG-03`（含创世 `tip=0` 观测）、`FG-06`、`FG-07`。

### 6.2 合并后的 8 个高内聚测试场景组（Fixture Groups）

按**「相同 `ckb.toml` 配置 + 共享状态机」**将全部 **72 个** 原子测试点划分为 **8 个场景组**，**100% 双向精确映射、零重叠零遗漏**：

| 场景组 ID | 实际文件（按右列 ID 汇总，分支见各点） | 节点拓扑与夹具 | 夹具生命周期与执行策略 | 覆盖的原子测试点 ID（精确列表） | 数量 |
| --- | --- | --- | --- | --- | --- |
| **`FG-01`**<br>参数解析、协议帧与 Batch 边界组 | [`test_pool_config_matrix.py`](../../../test_cases/tx_pool_v2/test_pool_config_matrix.py)<br>[`test_pool_params_and_protocol.py`](../../../test_cases/tx_pool_v2/test_pool_params_and_protocol.py)<br>[`test_pool_rpc_and_node_modes.py`](../../../test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py) | **1 节点**，复用 `GoldenPoolSingleNodeFixture`（零额外启停） | `@pytest.mark.parametrize` 毫秒级覆盖 7 接口全部协议帧、缺/多余参不对称契约、零参、`Transaction` 结构体、`outputs_validator`、`target`（含 `0/1/2/20/21/100/101/102/u64::MAX`/溢出/`0x+1`）、`tx_hash`、优先级哨兵、Batch 混合请求及 `enable_deprecated_rpc=false` 实证 | `TPO-IN-01` ~ `TPO-IN-22`、`TPO-ST-09`、`TPO-CFG-04` | **24** |
| **`FG-02`**<br>预检与估算核心语义组 | [`test_pool_config_matrix.py`](../../../test_cases/tx_pool_v2/test_pool_config_matrix.py)<br>[`test_pool_lifecycle_and_reconcile.py`](../../../test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py)<br>[`test_pool_reorg_and_orphan.py`](../../../test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py)<br>[`test_pool_scale_and_limits.py`](../../../test_cases/tx_pool_v2/test_pool_scale_and_limits.py)<br>[`test_pool_v2_foundation_smoke.py`](../../../test_cases/tx_pool_v2/test_pool_v2_foundation_smoke.py) | **1 节点**，复用 `GoldenPoolSingleNodeFixture`（含 1 个轻量 peer 验无广播） | 线性状态机串联：`test_tx_pool_accept` 正常/无副作用/池内父子链/6 类拒绝一致性/RBF 违规分歧 + TOCTOU 时序背离；`estimate_cycles` 一致性/跳过非脚本校验矩阵/零周期/`-301`（池内父交易/dead cell/invalid header/dup inputs）/`-302` | `TPO-OUT-01` ~ `TPO-OUT-05`、`TPO-OUT-07` ~ `TPO-OUT-11`、`TPO-ST-01` | **11** |
| **`FG-03`**<br>费率统计双别名与滑动窗口组 | [`test_pool_lifecycle_and_reconcile.py`](../../../test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py) | **1 节点**（从 `tip=0` 创世冷启动观测 -> 推进窗口）+ 复用 `test_5252` 导入路径 | ① `tip=0` 返 `null`；② `tip=1` 空块验证排除 genesis；③ 奇/偶笔交易 + cycles-bound weight 独立公式验算；④ 自定义 `target` 滑动窗口滑出边界；⑤ 全程双别名 `statics` vs `statistics` 逐字节等价；⑥ `skip-all-verify` 缺失 `txs_sizes` 回归 | `TPO-OUT-12` ~ `TPO-OUT-15` | **4** |
| **`FG-04`**<br>破坏性管理、异步测试提交与就绪探针组 | [`test_pool_config_matrix.py`](../../../test_cases/tx_pool_v2/test_pool_config_matrix.py)<br>[`test_pool_lifecycle_and_reconcile.py`](../../../test_cases/tx_pool_v2/test_pool_lifecycle_and_reconcile.py)<br>[`test_pool_reorg_and_orphan.py`](../../../test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py) | **1 主节点 + 1 辅助节点**（按需造 `orphan` 与 IBD `tx_pool_ready` 对照） | 线性状态机串联：`remove_transaction`（`pending`/`gap`/`proposed`/不存在/`committed`/`rejected`、父子+`cell_dep` 级联与 `min_replace_fee` 回落、`orphan`/`verify_queue`、不写 `recent_reject` 与 **`get_block_template` 脏缓存实证**、解除输入锁）；`clear_tx_pool`（全视图+模板复位、不误清 `recent_reject`/`orphan`/`verify_queue`、清池重提恢复）；`send_test_transaction`（异步成功/拒绝落库 vs 同步拒收/池内 `Duplicated` 分歧）；`tx_pool_ready`（重启启动窗口 + IBD/断网/清池恒 `true`）；优雅重启持久性 + 并发读写竞态 | `TPO-OUT-16` ~ `TPO-OUT-24`、`TPO-ST-02`、`TPO-ST-03`、`TPO-ST-06`、`TPO-ST-07`、`TPO-ST-08` | **14** |
| **`FG-05`**<br>双节点 Reorg 联动组 | [`test_pool_reorg_and_orphan.py`](../../../test_cases/tx_pool_v2/test_pool_reorg_and_orphan.py) | **2 节点**，`GoldenReorgPairFixture`（同步至 15 块后断连分叉） | 一次受控分叉重组同步验证：`get_fee_rate_statistics`（含 `statics`）随主链切换动态重算；`estimate_cycles` 与 `test_tx_pool_accept` 随新 `Snapshot` 立即恢复回滚 UTXO 并拒绝失效 `header_dep` | `TPO-ST-04`、`TPO-ST-05` | **2** |
| **`FG-06`**<br>RPC 模块开关、校验器与多传输配置组 | [`test_pool_rpc_and_node_modes.py`](../../../test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py) | **1 节点**，按配置聚类轻量启停（0–10 块）：<br>(a) 启用 WS/TCP + `rpc_batch_limit=5` + `extra_well_known_*`；<br>(b) 逐组禁用 `Pool` / `Chain` / `IntegrationTest` + 非 `Dummy` PoW 启动 panic 验证 | 一次性测完 HTTP/WS/TCP 一致性、Batch 限流、自定义 well-known 脚本放行/拒收、以及三类模块禁用 `-4` 与非 Dummy PoW 崩溃保护 | `TPO-ST-10`、`TPO-CFG-01` ~ `TPO-CFG-03`、`TPO-CFG-05`、`TPO-CFG-06` | **6** |
| **`FG-07`**<br>交易池参数与 BlockAssembler 配置矩阵组 | [`test_pool_config_matrix.py`](../../../test_cases/tx_pool_v2/test_pool_config_matrix.py)<br>[`test_pool_rpc_and_node_modes.py`](../../../test_cases/tx_pool_v2/test_pool_rpc_and_node_modes.py)<br>[`test_pool_scale_and_limits.py`](../../../test_cases/tx_pool_v2/test_pool_scale_and_limits.py) | **1 节点**，预挖 15 块，按配置组轻量切换：<br>(a) 高 `min_fee_rate` + `min_rbf_rate == min_fee_rate`；<br>(b) 极小 `max_tx_pool_size` + `max_tx_verify_workers=1` + 低 `max_tx_verify_cycles`；<br>(c) 无 `[block_assembler]` 对照有 `[block_assembler]` | 完整锁定：低费率三接口分歧、RBF 关闭预检分歧、满池 `test_tx_pool_accept` 通过 vs `send_transaction` `-1106` 分歧、本地 `send_test_transaction` 不受 `max_tx_verify_cycles` 截断、无 `block_assembler` 时 `clear_tx_pool` 仍正常返回 `null` | `TPO-OUT-06`、`TPO-CFG-07` ~ `TPO-CFG-10` | **5** |
| **`FG-08`**<br>Tx/Block 尺度极值、高 Cycles 与 2 MiB 上限组 | [`test_pool_scale_and_limits.py`](../../../test_cases/tx_pool_v2/test_pool_scale_and_limits.py) | **1 节点**，`GoldenScaleFixture`（启用 WS/TCP，预挖 15 块，复用循环合约） | 一次夹具完整验证：`512_000B` 临界、`512_001B` 三接口分歧、~550KB 夹缝交易统计、千笔小交易满块聚合统计、`70M < cycles <= 3.5B` 与 `> 3.5B` 分层及 cycles-bound weight、以及 2 MiB HTTP `413` / TCP 行长上限 | `TPO-SC-01` ~ `TPO-SC-06` | **6** |

**零覆盖丢失数学校验**：
- **按 FG 加总**：`FG-01` (24) + `FG-02` (11) + `FG-03` (4) + `FG-04` (14) + `FG-05` (2) + `FG-06` (6) + `FG-07` (5) + `FG-08` (6) = **`72` 个原子测试点**。
- **按类别双向集合校验**：
  - `TPO-IN-01..22` (22) = `FG-01` (22)
  - `TPO-OUT-01..24` (24) = `FG-02` (10: `01..05, 07..11`) ∪ `FG-03` (4: `12..15`) ∪ `FG-04` (9: `16..24`) ∪ `FG-07` (1: `06`)
  - `TPO-SC-01..06` (6) = `FG-08` (6)
  - `TPO-ST-01..10` (10) = `FG-01` (1: `09`) ∪ `FG-02` (1: `01`) ∪ `FG-04` (5: `02, 03, 06, 07, 08`) ∪ `FG-05` (2: `04, 05`) ∪ `FG-06` (1: `10`)
  - `TPO-CFG-01..10` (10) = `FG-01` (1: `04`) ∪ `FG-06` (5: `01, 02, 03, 05, 06`) ∪ `FG-07` (4: `07, 08, 09, 10`)
  - 合计：`22 + 24 + 6 + 10 + 10 = 72`，**无重复、无遗漏、100% 精确自洽**。

---

### 6.3 L0 / L1 / L2 分级回归方案与成本估算

| 回归分级 | 触发时机 | 包含场景组 / 子集 | 节点启停次数 | 覆盖原子点数 | 预估相对耗时 |
| --- | --- | --- | --- | --- | --- |
| **L0 Smoke（PR 门禁）** | 每次 PR 提交 | `FG-01`（24，复用单节点零额外启停）+ `FG-02`（11，同单节点）+ `FG-04` 无重启无双节点核心快路径（9：`TPO-OUT-16,17,19,20,22,23,24`, `TPO-ST-06,07`） | **1 次**（1 节点，预挖 15 块） | **44 / 72**（61.1%） | **~15–20s**（1x 基线） |
| **L1 Core Regression（发版必跑）** | Release / RC 门禁 | L0 全部（44）+ `FG-03`（4，费率统计双别名与滑窗）+ `FG-04` 余项（5：`TPO-OUT-18,21`, `TPO-ST-02,03,08`）+ `FG-05`（2，双节点 Reorg）+ `FG-06`（6，模块开关/校验器/WS/TCP）+ `FG-08`（6，尺度极值/高 Cycles/2 MiB） | **8 次启停**（均为轻量 0–15 块实例，含 Reorg 双节点） | **67 / 72**（93.1%） | **~60–85s**（远低于原单测预挖 2000 块耗时） |
| **L2 Full & Config Matrix（全量/夜间）** | Nightly / 全量回归 | L1 全部（67）+ `FG-07`（5：`TPO-OUT-06`, `TPO-CFG-07..10` 交易池与 BlockAssembler 隔离配置矩阵） | **+3 次启停**（共 11 次） | **72 / 72**（100.0%） | **~85–115s** |

---

## 7. 源码与文档差异 / 规格模糊点 / 风险提示

以下全部发现均已在冻结源码基线 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 与目标仓库 `ckb-py-integration-test@64c34a248d2e5559f2cd06260df44e1ee9725efb` 中逐行核实：

1. **【重大预检 vs 实操分歧】`test_tx_pool_accept` 跳过 `submit_entry`，对 RBF 违规/RBF 关闭双花、满池与超祖先上限返回假阳性 `Ok`！**
   - **源码依据**：`tx-pool/src/process.rs:784-805`（`_test_accept_tx`）仅执行 `pre_check` + `verify_rtx`，**完全不调用 `submit_entry`（`process.rs:102-176`）**。而 `pre_check`（`process.rs:297-315`）只要在池中找到冲突 outpoint 就直接返回 `Ok`，将 `enable_rbf` / `check_rbf`（L111-122）、`limit_size`（L156-158）与 `check_ancestors_count`（L143 -> `pool_map.add_entry`）全部延迟到 `submit_entry`。
   - **直接后果**：与 `rpc/src/module/pool.rs:114` 文档声称 *"The parameters and errors of this method are the same as `send_transaction`"* **严重不符**！在以下 4 种真实线上场景中，`test_tx_pool_accept` 返回 `Ok(EntryCompleted)`，紧接着 `send_transaction` 却报错：
     - RBF 关闭时双花池内交易（实操报 `-301 Dead`）；
     - RBF 开启但费率不足/含新未确认输入/引用冲突 `cell_dep`/>100 后代（实操报 `-1111 PoolRejectedRBF`）；
     - 交易池已满且新交易费率偏低（实操报 `-1106 PoolIsFull`，存量 `test_test_tx_pool_accept.py:236` 因此被 `@pytest.mark.skip`）；
     - 祖先链超 `max_ancestors_count`（实操报 `-1105`）。

2. **【高风险脏缓存缺陷】`remove_transaction` 未通知 `block_assembler`，导致 `get_block_template` 残留已移除交易/提案**
   - **源码依据**：`TxPoolService::remove_tx`（`tx-pool/src/process.rs:445-460`）仅从 `verify_queue` / `orphan` / `pool_map` 删除条目，**从未向 `self.block_assembler_sender` 发送任何消息**；而 `get_block_template`（`tx-pool/src/block_assembler/mod.rs:485-488`）直接返回缓存的 `self.current.lock().await.template`！
   - **对比**：`clear_tx_pool`（`process.rs:929-937`）显式发送 `BlockAssemblerMessage::Reset(new_snapshot)` 并立即触发 `update_blank`，因此清池后 `get_block_template` 无脏缓存；而 `remove_transaction` 后，矿工在下次新交易入池或出块前会继续拿到含已移除交易/提案的陈旧模板。建议上报核心团队评估是否应在 `remove_tx` 命中 `pool_map` 时触发 `notify_block_assembler` 或 `Reset`。

3. **【隐蔽管理边界】`clear_tx_pool()` 不清空 `orphan` 池、`verify_queue` 与 `recent_reject`**
   - **源码依据**：`TxPoolService::clear_pool`（`process.rs:924-938`）与 `TxPool::clear`（`pool.rs:515-521`）仅清空 `pool_map`、`committed_txs_hash_cache`、`conflicts_cache` 与 `conflicts_outputs_cache`，**既不动 `recent_reject`，也不动 `self.orphan` 与 `self.verify_queue`**。
   - **对比**：`rpc/src/module/pool.rs:298` 文档写着 *"Removes all transactions from the transaction pool"*，极易误导测试与运维以为清池后 `tx_pool_info().orphan` 与 `verify_queue_size` 均归零。实际上 `verify_queue` 必须另调 `clear_tx_verify_queue()`（`pool.rs:349,694`），`orphan` 池则无批量清空 RPC，只能逐笔 `remove_transaction(hash)`。另注：`clear_tx_pool` 在内部通道异常时返回已废弃的错误码 `-3 Invalid`（`pool.rs:689`），而非 `-1 CKBInternalError`。

4. **【模块归属与废弃开关双重纠偏】`estimate_cycles`/`get_fee_rate_stat*` 归属 `Chain`；`get_fee_rate_statics` 不受 `enable_deprecated_rpc = false` 禁用**
   - **源码依据**：
     - `estimate_cycles`（`rpc/src/module/chain.rs:1530,2167`）与 `get_fee_rate_statics` / `get_fee_rate_statistics`（`chain.rs:1572-1619,2172-2180`）均归属 **`Chain`** 模块，并非 `Experiment` 或 `Stats`；
     - `ServiceBuilder::add_methods`（`rpc/src/service_builder.rs:25,272-286`）仅对方法名带 `"deprecated."` 前缀的方法应用 `rpc.enable_deprecated_rpc` 拦截（返 `-2`）。而当前源码中 **`get_fee_rate_statics`（及 `Experiment::dry_run_transaction`）仅有 Rust `#[deprecated]` 属性、方法名并无 `"deprecated."` 前缀**，因此即使 `enable_deprecated_rpc = false` 也照常可用。

5. **【源码过时注释与隐蔽行为】`CyclesEstimator`（`estimate_cycles`）对 dead cell 实际报 `-301 Unknown` 而非当作 live 处理**
   - **源码依据**：`rpc/src/module/chain.rs:2407` 注释写着 `// treat as live cell, regardless of live or dead`，但 `snapshot.get_cell(out_point)`（`store/src/store.rs:351-357`）查询仅保存当前未花费 Cell 的 `COLUMN_CELL`。因此已上链花费的 dead cell 与池中未确认父交易输出均返回 `None -> CellStatus::Unknown -> -301 TransactionFailedToResolve`；此外 `CyclesEstimator` 不调用 `non_contextual_verify` 与 `ContextualTransactionVerifier`，因此会放行 `> 512KB`、零费率、`outputs > inputs`、未成熟 cellbase、未满 `since` 及空输入/cellbase-like（返 `"0x0"`）交易。

6. **【`send_test_transaction` 与 `send_transaction` 语义差异及文档纠偏】**
   - **源码依据**：
     - `send_transaction` 走同步 `SubmitLocalTx -> process_tx`（`rpc/src/module/pool.rs:24-25` 声称其异步实为过时注释！）；真正走异步 `VerifyQueue` + `VerifyMgr`（`verify_with_pause`）的是 `send_test_transaction`（`SubmitLocalTestTx -> resumeble_process_tx`，`service.rs:827-838`）！
     - 本地 `send_test_transaction` 的 `remote = None`，在 `VerifyMgr` 中 `declared_cycles = None`，因此其周期上限仍是 **`consensus.max_block_cycles()`（3.5B）而非 `tx_pool.max_tx_verify_cycles`（70M）**（`process.rs:725`）；
     - 重复提交已在 `pool_map` 中的交易时，`send_test_transaction` **同步返回 `Ok(tx_hash)`**（仅在 `orphan`/`verify_queue` 中才同步报 `-1107`）；
     - `outputs_validator` 默认值在 `pool.rs:504-506` 与 `test.rs:771-772` 均已改为 `Passthrough`，但错误消息格式化分支（`pool.rs:518-520`、`test.rs:785-787`）仍遗留死代码 `.unwrap_or(OutputsValidator::WellKnownScriptsOnly)`；且 `IntegrationTestRpcImpl`（`launcher/src/lib.rs:533-545`）未加载 mainnet/testnet 内置 well-known 脚本；
     - `rpc.reject_ill_transactions`（`configs/rpc.rs:50`）在当前源码基线中为**未被引用的死配置项**（`-1103` 不会被任何路径触发）。

7. **【`tx_pool_ready` 与 `sync_state` / IBD 无关】**
   - **源码依据**：`tx_pool_ready()`（`rpc/src/module/pool.rs:607-610`、`tx-pool/src/service.rs:203-205,529,745`、`ckb-bin/src/subcommand/run.rs:69-78`）仅读取 `AtomicBool` `started`：只在节点启动期间（RPC 先行监听后、`tx_pool_builder.start()` 完成前）为 `false`，一旦置 `true` 即单调恒为 `true`，**与 IBD、节点同步进度或 `sync_state` 完全无关**。

8. **【`get_fee_rate_stat*` 钳制、正号解析与存量测试缺陷】**
   - `get_fee_rate_stat*` 对 `target = 0`（取 `1`）、偶数（`+1`）、`> 101`（含 `u64::MAX`，钳制 `101`）**均不报错**；且 `uints.rs:76` 受 `u64::from_str_radix` 影响会放行 `"0x+1"`。
   - **存量测试 Bug 备忘**：`test_cases/feature/test_test_tx_pool_accept.py:325-343` 的 `test_TransactionFailedToVerify` 存在缩进错误导致全部断言不可达；L236 `test_pool_full` 被 skip 且原预期与源码相反，建议在后续 `[Impl]` Issue 中一并修复。
