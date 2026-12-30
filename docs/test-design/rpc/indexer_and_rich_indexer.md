# CKB RPC Indexer & RichIndexer 八接口（`get_indexer_tip` / `get_cells` / `get_transactions` / `get_cells_capacity` × 2 后端）源码级黑盒测试分析文档

> **用例定位**：原子点末列列出实际 pytest 节点、参数及关键断言；同一行的各个分支共同验证该点。[读取与校验](../verify-ckb-py.md#case-links)。存量审计和 FG 规划不是当前用例清单。

> **文档性质**：域 3（UTXO / Indexer / RichIndexer 域 `IDX`）全量 8 接口源码级六维黑盒测试分析卡（`docs/test-design/rpc/indexer_and_rich_indexer.md`），对应 Issue `#56`（`[3.A][Analysis]`；Parent: `#17`）。  
> **分析日期**：2026-12-23  
> **覆盖接口**：`Indexer`（RocksDB）与 `RichIndexer`（SQLite / PostgreSQL）双后端同名 4 方法（共 **8 个模块注册接口**）：  
> 1. `get_indexer_tip()`  
> 2. `get_cells(search_key, order, limit, after)`  
> 3. `get_transactions(search_key, order, limit, after)`  
> 4. `get_cells_capacity(search_key)`  
> **所属状态域**：**域 3（UTXO / Indexer / RichIndexer 域 `IDX`）**（汇总总图见 [`docs/test-design/domains/indexer.md`](../domains/indexer.md)）  
> **挂钩跨接口不变量**：`INV-IDX-01`、`INV-IDX-02`、`INV-IDX-03`、`INV-IDX-04`、`INV-IDX-05`、`INV-IDX-06`、`INV-IDX-07`、`INV-CHAIN-01`、`INV-POOL-09`  
> **挂钩黄金闭环**：`E2E-01`、`E2E-03`、`E2E-04`、`E2E-05`  
> **严格溯源**：本文全部字段名、枚举值、错误码、默认配置、RocksDB 键布局、SQL 生成逻辑、前缀上界算法、游标编码、尺度上限与状态机行为均直接核验自冻结源码基线与目标测试仓文件。

---

## 1. 接口契约与源码基线

### 1.1 源码与测试仓库基线

| 仓库 / 来源 | 分支 / 标签 | Commit SHA | 用途与说明 |
| --- | --- | --- | --- |
| `nervosnetwork/ckb`（公开基线） | `develop` | `81a97850650efb68620ae9796b52d5b3c56fd60a` | 主源码核验基线（全部源码路径与行号均核验自该精确提交，对照发版 `v0.211.0`） |
| `nervosnetwork/ckb-py-integration-test`（目标落地仓基线） | `0.211.0`（`gpBlockchain/ckb-py-integration-test:rewrite/blackbox-v2` 起点） | `64c34a248d2e5559f2cd06260df44e1ee9725efb` | 存量测试覆盖审计（`test_cases/rpc/test_get_*.py`、`test_rich_indexer_*.py`、`test_request_limit.py`、`framework/rpc.py`）与夹具设计基线 |
| 参数反序列化依赖 | `jsonrpc-utils-macros 0.3.0` / `jsonrpc-core 18.0.0` | `Cargo.lock` 锁定版本 | 核验 `#[rpc(openrpc)]` 对 0 参（`get_indexer_tip`）、1 必填参（`get_cells_capacity`）、3 必填 + 1 可选参（`get_cells`/`get_transactions`）三类方法的差异化解析路径 |
| HTTP / TCP Server 依赖 | `axum 0.8.9` / `tokio-util` | `Cargo.lock` 锁定版本 | 核验 HTTP 默认 `DefaultBodyLimit` 2 MiB 请求体上限（`rpc.max_request_body_size` 未挂载）及 TCP `LinesCodec` 2 MiB 行长限制（`rpc/src/server.rs:119-129,165`） |

> **核心核验源码文件清单**（均属 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a`）：
> - RPC 契约与路由：`rpc/src/module/indexer.rs`、`rpc/src/module/rich_indexer.rs`、`rpc/src/service_builder.rs`、`rpc/src/error.rs`、`util/jsonrpc-types/src/indexer.rs`、`util/jsonrpc-types/src/blockchain.rs`；
> - 共享同步层：`util/indexer-sync/src/lib.rs`、`util/indexer-sync/src/store.rs`、`util/indexer-sync/src/pool.rs`、`util/indexer-sync/src/custom_filters.rs`、`util/indexer-sync/src/error.rs`；
> - RocksDB Indexer：`util/indexer/src/indexer.rs`、`util/indexer/src/service.rs`、`util/indexer/src/store/mod.rs`、`util/indexer/src/store/rocksdb.rs`；
> - SQLite/PG RichIndexer：`util/rich-indexer/src/service.rs`、`util/rich-indexer/src/store.rs`、`util/rich-indexer/src/indexer/mod.rs`、`util/rich-indexer/src/indexer/insert.rs`、`util/rich-indexer/src/indexer/remove.rs`、`util/rich-indexer/src/indexer_handle/mod.rs`、`util/rich-indexer/src/indexer_handle/async_indexer_handle/{mod,get_cells,get_transactions,get_cells_capacity}.rs`、`util/rich-indexer/resources/*.sql`；
> - 配置与启动/清库：`util/app-config/src/configs/{indexer,rich_indexer,rpc}.rs`、`util/app-config/src/legacy/mod.rs`、`util/launcher/src/lib.rs`、`ckb-bin/src/subcommand/{run,reset_data}.rs`、`resource/ckb.toml`。

---

### 1.2 RPC 模块归属、互斥开关与传输层

- **方法名与源码位置（8 个模块注册方法，4 个唯一 JSON-RPC 方法名）**：
  - `Indexer` 模块（`rpc/src/module/indexer.rs` 同步方法）：`get_indexer_tip`（L45-46, L899-903）、`get_cells`（L396-403, L905-915）、`get_transactions`（L812-819, L917-927）、`get_cells_capacity`（L879-883, L929-936）。
  - `RichIndexer` 模块（`rpc/src/module/rich_indexer.rs` `async` 方法）：`get_indexer_tip`（L24-25, L173-178）、`get_cells`（L65-72, L180-191）、`get_transactions`（L116-123, L193-204）、`get_cells_capacity`（L153-157, L206-214）。
- **模块启用与互斥硬约束**：
  - 默认 `resource/ckb.toml` 的 `rpc.modules` **不包含** `"Indexer"` 与 `"RichIndexer"`；可通过 `rpc.modules` 添加 `"Indexer"` / `"RichIndexer"`，或通过 CLI 参数 `ckb run --indexer` / `ckb run --rich-indexer` 注入（`util/launcher/src/lib.rs:249-258`）。
  - **强互斥启动校验**：`Launcher::check_indexer_config()`（`util/launcher/src/lib.rs:261-270`）在节点启动阶段校验 `(args.indexer || rpc.indexer_enable()) && (args.rich_indexer || rpc.rich_indexer_enable())`，若同时开启则向 stderr 输出 `"Config Error: indexer and rich-indexer cannot be both set"` 并直接以 `ExitCode::Config` 退出！
  - **重大行为差异（禁用不返 `-4` 而返 `-32601`！）**：`ServiceBuilder::enable_indexer`（`rpc/src/service_builder.rs:192-251`）将 `set_rpc_module_methods!` 包裹在 `if self.config.indexer_enable()` 与 `if self.config.rich_indexer_enable()` 内部，未注册 disabled stub。因此当两个模块均未开启时，调用上述 4 个接口返回标准 JSON-RPC **`-32601 Method not found`**，**绝非**其他模块返回的 `-4 RPCModuleIsDisabled`！且即使两者均禁用，`service_builder.rs:199` 仍无条件打开 `new_secondary_db` 并在磁盘生成 `data/indexer/secondary_path`。
- **错误码映射**：两后端所有业务/数据库错误均通过 `.map_err(|e| RPCError::custom(RPCError::Indexer, e))`（`indexer.rs:902,914,926,935`、`rich_indexer.rs:177,190,203,213`）统一映射为 **`-1200`**（`RPCError::Indexer`，`rpc/src/error.rs:119,141-147`），`error.data = null`，`error.message` 恒为 `"Indexer: Invalid params <msg>"` 或 `"Indexer: Db error <msg>"`。
- **废弃开关（`rpc.enable_deprecated_rpc`）**：8 个接口均无 `"deprecated."` 前缀，不受 `-2` 影响。
- **支持传输与批量/体长限制**：支持 HTTP `POST /`（`GET` 返 `405`）、WebSocket（`rpc.ws_listen_address`）、行分隔 TCP（`rpc.tcp_listen_address`）。HTTP 请求体受 Axum 0.8.9 默认 `2 MiB` 拦截（`413`，响应体不受限）；TCP 行长硬编码 `2 MiB`；Batch 受 `rpc.rpc_batch_limit` 限制（超限 `-32602`）。

---

### 1.3 双后端底层完整调用链

```text
HTTP / WS / TCP 请求
  │
  ▼ (1) 传输与 JSON-RPC 帧解析 (rpc/src/server.rs:119-129,165,218-298)
  │     - HTTP body > 2 MiB -> 413 Payload Too Large；TCP 行 > 2 MiB -> 断连
  │     - 非 UTF-8 / 非法 JSON -> -32700；非法 Request -> -32600；Batch > rpc_batch_limit -> -32602
  │     - 未启用 Indexer 且未启用 RichIndexer -> -32601 Method not found (非 -4!)
  │
  ▼ (2) #[rpc(openrpc)] 差异化参数反序列化 (jsonrpc-utils-macros 0.3.0)
  │     ┌── get_indexer_tip()                                 [0 参 expect_no_params]
  │     │     • 仅接受 省略 / null / []；非空数组(含 [null]) 或 Map(含 {}) -> -32602
  │     ├── get_cells_capacity(search_key)                    [1 必填参 params.parse::<(IndexerSearchKey,)>()]
  │     │     • 严格 1 元组：缺参 / null / [] / Map / 多余第 2+ 参 -> -32602
  │     └── get_cells / get_transactions(key, order, lim, after?)  [3 必填 + 1 尾部 Option]
  │           • 接受 Array (长 >= 3)；Map / 缺必填 / 类型错 -> -32602
  │           • 第 4 参 after 省略或 null -> None；**第 5+ 多余位置参数被静默忽略!**
  │     • Struct 差异: Script 有 #[serde(deny_unknown_fields)] (拒未知键 -32602)；
  │       IndexerSearchKey 与 IndexerSearchKeyFilter 无 deny_unknown_fields (未知键静默忽略!)
  │
  ▼ (3) 共享后台同步管线 (util/indexer-sync/src/lib.rs & pool.rs)
  │     - SecondaryDB 只读尾随主链 RocksDB (try_catch_up_with_primary)
  │     - spawn_poll: 启动先 apply_init_tip() + try_loop_sync()，随后 tokio::select! 监听
  │       watch_new_block (实时) + poll_interval (默认 2s)
  │     - try_loop_sync: 查 get_block_by_number(tip_number + 1):
  │         • Some(blk) 且 blk.parent_hash == tip_hash -> indexer.append(&blk)
  │         • Some(blk) 且 blk.parent_hash != tip_hash -> indexer.rollback() 循环退至公共祖先
  │         • None -> 直接 break (**truncate 回退主链后不会回滚，直到新链出块达到 old_tip + 1!**)
  │     - index_tx_pool=true: 等 node_tip - indexer_tip <= 10 后订阅 new_transaction (写入 dead_cells)
  │       与 reject_transaction (移出 dead_cells)；append 确认时 transactions_committed 移出 dead_cells
  │       (**不订阅 remove_transaction / clear_tx_pool -> 内存 dead_cells 残留脏隐藏!**)
  │
  ▼ (4) 双后端查询分叉
  │
  ├── [后端 A: Indexer (RocksDB)] util/indexer/src/service.rs (同步调用)
  │     • Key 布局 (indexer.rs:30-168):
  │         0:   OutPoint(36B) -> Cell(block_num_le[8] | tx_idx_le[4] | CellOutput | Bytes)
  │         32:  ConsumedOutPoint(block_num_be[8] | OutPoint) -> Cell (keep_num=100, prune_interval=1000)
  │         64:  CellLockScript(code_hash[32]|hash_type[1]|args|block_be[8]|tx_be[4]|out_be[4]) -> TxHash
  │         96:  CellTypeScript(同上) -> TxHash
  │         128: TxLockScript(同上 | io_type[1: 0=in, 1=out]) -> TxHash
  │         160: TxTypeScript(同上 | io_type[1]) -> TxHash
  │         192: TxHash(32B) -> Vec<OutPoint>
  │         224: Header(block_num_be[8]|block_hash[32]|[filtered?1]) -> Vec<(tx_hash, out_len, opt_tx_idx)>
  │     • 校验与特性:
  │         - 拒绝 script_search_mode == Partial (-1200)；args.len() > 65535 (-1200)
  │         - TimeoutIterator 强制受 indexer_v2.timeout_limit (默认 10s) 约束，超时返 -1200
  │         - get_cells_capacity: script_len_range 误用 > r1 (闭区间 Bug!)；0 匹配返 Some({capacity:"0x0", tip})
  │         - get_transactions: 拒收 4 个 filter 子字段；filter.script 走 snapshot.get 精确匹配；
  │           group_by_transaction=true 在过滤前赋 last_key (空集返非空游标 Bug!)
  │         - after_cursor: 原样作 RocksDB seek 键 + skip(1) (零格式校验；游标 cell 被删导致跳丢 1 项!)
  │
  └── [后端 B: RichIndexer (SQLite / PostgreSQL)] util/rich-indexer/src/indexer_handle/async_indexer_handle/
        • 关系表 (resources/create_{sqlite,postgres}_table.sql + migrations):
            block(id, block_hash, block_number, ...) / ckb_transaction(id, tx_hash, block_id, tx_index, ...)
            output(id, tx_id, output_index, capacity, lock_script_id, type_script_id, data, is_spent)
            input(output_id PK, since, consumed_tx_id, input_index)
            script(id, code_hash, hash_type, args, UNIQUE(code_hash, hash_type, args))
        • 校验与特性:
            - 全量支持 script_search_mode ∈ {prefix, exact, partial} 与 get_transactions 全 7 个 filter 子字段
            - 无 args 65535 限制；**完全忽略 timeout_limit**；filter 范围界 > i64::MAX 静默钳制至 i64::MAX
            - 前缀查询使用 get_binary_upper_boundary(args): 空切片返 [0xff;32]，全 0xff 返 [0xff;N+1] (残留漏查!)
            - get_cells: 游标 = output.id (8B LE i64)，WHERE output.id >/< after ORDER BY output.id
            - get_transactions(grouped=false): 游标 = (tx_id:8B LE || offset:4B LE) = 12B (空集返 12 零字节；
              同 tx 跨 >2 页时 count 未累加传入 offset 导致死循环 Bug!)
            - get_transactions(grouped=true): 游标 = tx_id (8B LE i64，空集返 8 零字节)；SQL 聚合无 io 顺序保证
            - get_cells_capacity: CAST(SUM(output.capacity) AS BIGINT)，0 匹配时 SUM 为 NULL -> **返回 null!**
```

---

### 1.4 八接口完整入参契约

```rust
// rpc/src/module/indexer.rs:45-46, 396-403, 812-819, 879-883
// rpc/src/module/rich_indexer.rs:24-25, 65-72, 116-123, 153-157 (同名同签名, async)
fn get_indexer_tip(&self) -> Result<Option<IndexerTip>>;
fn get_cells(&self, search_key: IndexerSearchKey, order: IndexerOrder, limit: Uint32, after: Option<JsonBytes>) -> Result<IndexerPagination<IndexerCell>>;
fn get_transactions(&self, search_key: IndexerSearchKey, order: IndexerOrder, limit: Uint32, after: Option<JsonBytes>) -> Result<IndexerPagination<IndexerTx>>;
fn get_cells_capacity(&self, search_key: IndexerSearchKey) -> Result<Option<IndexerCellsCapacity>>;
```

| 参数 / 嵌套字段路径 | Rust / JSON 类型 | 适用接口 | 必填 / 默认值 | `Indexer` (RocksDB) 语义 | `RichIndexer` (SQLite/PG) 语义 |
| --- | --- | --- | --- | --- | --- |
| `search_key` | `IndexerSearchKey` (`object`) | `get_cells` / `get_transactions` / `get_cells_capacity` | 必填 | 无 `deny_unknown_fields`（未知顶层键静默忽略） | 同左 |
| `search_key.script` | `Script` (`{code_hash, hash_type, args}`) | 同上 | 必填 | `Script` 有 `#[serde(deny_unknown_fields)]`；`args.len() > 65535` 报 `-1200` | 同 `deny_unknown_fields`；无 `65535` 限制 |
| `search_key.script_type` | `IndexerScriptType` (`"lock"` \| `"type"`) | 同上 | 必填 | 查 `CellLockScript`/`TxLockScript` 或 `CellTypeScript`/`TxTypeScript` | 关联 `output.lock_script_id` 或 `output.type_script_id` |
| `search_key.script_search_mode` | `Option<IndexerSearchMode>` (`"prefix"` \| `"exact"` \| `"partial"`) | 同上 | 可选 / 默认 `"prefix"` | 仅支持 `prefix`/`exact`；**`"partial"` 恒报 `-1200`** | 全支持 `prefix`/`exact`/`partial`（SQLite `instr > 0`；PG `LIKE` 转义 `%`/`\`/`_`） |
| `search_key.filter` | `Option<IndexerSearchKeyFilter>` (`object`) | 同上 | 可选 / 默认全空 | 无 `deny_unknown_fields`；`get_transactions` 仅支持 `script` 与 `block_range` | 无 `deny_unknown_fields`；全部 3 接口均支持全部 7 子字段；数值界 `> i64::MAX` 钳制至 `i64::MAX` |
| `filter.script` | `Option<Script>` | 同上 | 可选 | 对偶脚本过滤：`get_cells`/`get_cells_capacity` 前缀匹配（`args > 65535` 报 `-1200`）；**`get_transactions` 走 `snapshot.get` 精确匹配** | 对偶脚本过滤：全部 3 接口均走前缀匹配（`args >= p AND args < upper(p)`） |
| `filter.script_len_range` | `Option<[Uint64; 2]>` | `get_cells` / `get_cells_capacity` / (Rich)`get_transactions` | 可选 | 对偶脚本 raw 长度 `32+1+args.len()`（无 type 为 `0`）；`get_cells` 为 `[r0, r1)`，**`get_cells_capacity` 误用闭区间 `[r0, r1]`**；`get_transactions` 报 `-1200` | 全部 3 接口均严格半开 `[r0, r1)`（`COALESCE(LENGTH(code_hash),0)+(CASE hash_type NULL 0 ELSE 1)+COALESCE(LENGTH(args),0)`） |
| `filter.output_data` | `Option<JsonBytes>` | 同上 | 可选 | `get_cells`/`get_cells_capacity` 支持；`get_transactions` 报 `-1200` | 全部 3 接口支持（`get_transactions` 对 `input` 亦过滤所消耗前序 `output.data`） |
| `filter.output_data_filter_mode` | `Option<IndexerSearchMode>` | 同上 | 可选 / 默认 `"prefix"` | 仅当 `filter.output_data` 非空时生效；`prefix`/`exact`/`partial`（`memmem::find`）全支持；单独传入在 `get_transactions` 不报错 | 仅当 `filter.output_data` 非空时生效；`prefix`/`exact`/`partial`（SQLite `instr` / PG `LIKE`）全支持 |
| `filter.output_data_len_range` | `Option<[Uint64; 2]>` | 同上 | 可选 | `output_data.len()` 半开 `[r0, r1)`；`get_transactions` 报 `-1200` | `LENGTH(output.data)` 半开 `[r0, r1)`，全部 3 接口支持 |
| `filter.output_capacity_range` | `Option<[Uint64; 2]>` | 同上 | 可选 | `output.capacity` 半开 `[r0, r1)`（单位 Shannon）；`get_transactions` 报 `-1200` | `output.capacity` 半开 `[r0, r1)`，全部 3 接口支持 |
| `filter.block_range` | `Option<[Uint64; 2]>` | 全部 3 查询接口 | 可选 | `block_number` 半开 `[r0, r1)`（`from==to` 与 `from>to` 均静默返回空集） | `block.block_number` 半开 `[r0, r1)`（同左，受 `i64::MAX` 钳制） |
| `search_key.with_data` | `Option<bool>` | `get_cells`（其余 2 接口静默忽略） | 可选 / 默认 `true` | `false` 时 `IndexerCell.output_data = null`，不影响 `filter.output_data*` 过滤 | 同左（SQL 返回 `NULL as output_data`） |
| `search_key.group_by_transaction` | `Option<bool>` | `get_transactions`（其余 2 接口静默忽略） | 可选 / 默认 `false` | `false` 返回 `IndexerTxWithCell`；`true` 归并为 `IndexerTxWithCells`（按相邻相同 `tx_hash` 归并） | `false` 返回 `IndexerTxWithCell`；`true` 用 SQL `GROUP BY tx_id` + `GROUP_CONCAT`/`ARRAY_AGG` 归并 |
| `order` | `IndexerOrder` (`"asc"` \| `"desc"`) | `get_cells` / `get_transactions` | 必填 | RocksDB 键字典序正/反扫（`args` 优先于 `block_number`！） | `ORDER BY output.id` / `tx_id` 升/降序（插入顺序优先于 `args`！） |
| `limit` | `Uint32` (`"0x..."`) | `get_cells` / `get_transactions` | 必填 | `limit == 0` 或 `limit > request_limit` 报 `-1200`；默认 `request_limit = usize::MAX` | 同左 |
| `after` | `Option<JsonBytes>` | `get_cells` / `get_transactions` | 可选 / 默认 `None` | 原始 RocksDB key 字节 + `skip(1)`；无长度校验；`"0x"` 与 `null` 不等价 | `get_cells`/`grouped=true` 严格 **8B LE `i64`**；`grouped=false` 严格 **12B (`i64 LE \|\| i32 LE`)**；非法长度（含 `"0x"`）报 `-1200` |

---

### 1.5 八接口完整出参 Schema（`util/jsonrpc-types/src/indexer.rs:6-259`）

> 所有响应结构体均**无 `#[serde(skip_serializing_if)]`**，全部字段键恒定输出，可空字段显式序列化为 JSON `null`。

| 接口 | 返回类型 | 字段路径与类型 | 线编码与双后端精确真值说明 |
| --- | --- | --- | --- |
| **`get_indexer_tip`** | `Option<IndexerTip>` | `null` 或精确 2 键对象：`block_hash: H256`、`block_number: BlockNumber` | 空库未同步创世块前为 `null`；同步后与 `get_tip_header()` 对齐；`block_hash` 为 `0x` + 64 小写 hex，`block_number` 为无冗余前导零 hex |
| **`get_cells`** | `IndexerPagination<IndexerCell>` | 顶层精确 2 键：`objects: Vec<IndexerCell>`、`last_cursor: JsonBytes`；<br>每项精确 5 键：`output: CellOutput`（3 键 `capacity`/`lock`/`type`）、`output_data: Option<JsonBytes>`、`out_point: OutPoint`（2 键 `tx_hash`/`index`）、`block_number: BlockNumber`、`tx_index: Uint32` | `with_data=false` 时 `output_data` 为显式 `null`；无 type script 时 `output.type` 为显式 `null`；空结果两后端 `last_cursor` 均为 `"0x"`；非空时 Indexer 返回变长 RocksDB key（`50 + args.len()` 字节），RichIndexer 返回固定 8 字节 `output.id` LE |
| **`get_transactions`** (`grouped=false`) | `IndexerPagination<IndexerTx>` (`#[serde(untagged)]` → `IndexerTxWithCell`) | 顶层精确 2 键：`objects`、`last_cursor`；<br>每项精确 5 键：`tx_hash: H256`、`block_number: BlockNumber`、`tx_index: Uint32`、`io_index: Uint32`、`io_type: "input" \| "output"` | 空结果时 RocksDB Indexer 返 `last_cursor: "0x"`，**RichIndexer 返 12 字节全零 `"0x000000000000000000000000"`**；非空时 Indexer 为 `51 + args.len()` 字节，RichIndexer 为 12 字节 `(tx_id_le, count_le)` |
| **`get_transactions`** (`grouped=true`) | `IndexerPagination<IndexerTx>` (`#[serde(untagged)]` → `IndexerTxWithCells`) | 顶层精确 2 键：`objects`、`last_cursor`；<br>每项精确 4 键：`tx_hash: H256`、`block_number: BlockNumber`、`tx_index: Uint32`、`cells: Vec<("input" \| "output", Uint32)>` | 空结果时 RocksDB Indexer 无 filter 返 `"0x"`（**有 filter 过滤空集时因 `FIND-IDX-02` 返非空游标！**），**RichIndexer 返 8 字节全零 `"0x0000000000000000"`** |
| **`get_cells_capacity`** | `Option<IndexerCellsCapacity>` | `null` 或精确 3 键对象：`capacity: Capacity`、`block_hash: H256`、`block_number: BlockNumber` | 空库两后端均返 `null`；**非空库零匹配时 RocksDB Indexer 返 `{"capacity":"0x0", block_hash, block_number}`，RichIndexer 返 `null`（`FIND-IDX-01`）** |

---

## 2. 入参逐字段边界分析表

> 本节严格套用方法论 CKB 7 类通用类型边界字典与单错隔离原则（One-Fault Isolation），覆盖协议帧、宏层位置参数差异、`search_key` 全字段、12+ 过滤参数及分页游标，共 **32 个原子测试点**（`IDX-IN-01` ~ `IDX-IN-32`）。除非注明单后端专属，否则默认需在 `Indexer` 与 `RichIndexer` 双后端对称验证。

### 2.1 JSON-RPC 协议层与位置参数宏边界（4 点）

| 原子测试点 ID | 目标接口 / 字段 | 输入等价类与边界值 | 预期行为与精确源码依据 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| **`IDX-IN-01`** | 4 接口协议帧 | 非 UTF-8 原始字节、畸形 JSON `{bad`、非法 Request（缺 `method`/`jsonrpc: "1.0"`）、HTTP `GET /`、`Params::Map`（`{"search_key": ...}`） | 非 UTF-8 / 畸形 JSON 返 `-32700`；非法 Request 返 `-32600`；HTTP `GET` 返 `405`；`Params::Map` 返 `-32602`（`rpc/src/server.rs:218-298`） | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_01_protocol_framing_and_http_get` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-02`** | `get_indexer_tip()` 0 参校验 | 合法：省略 `params`、`params: null`、`params: []`；<br>非法：`[null]`、`[0]`、`[""]`、`{}` | `no_params` 路径调 `params.expect_no_params()`：合法 3 态等价成功；任意非空数组与 Map 均返 `-32602`（含 `error.data`） | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_02_get_indexer_tip_zero_param_contract` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-03`** | `get_cells_capacity(search_key)` 1 必填参校验 | 合法：`[valid_search_key]`；<br>非法：省略 `params`、`null`、`[]`、`[null]`、`{}`、**多余第 2 参 `[valid_key, "extra"]`** | `optional_params == 0` 走 `params.parse::<(IndexerSearchKey,)>()`：严控长度为 1，全部非法态（含多余第 2 参）均报 `-32602` | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_03_get_cells_capacity_strict_single_param` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-04`** | `get_cells` / `get_transactions`（3 必填 + 1 `Option`）宏层边界 | 缺第 1/2/3 参（`[]`/`[k]`/`[k,"asc"]`）或任一必填位传 `null`；<br>第 4 参 `after` 省略 `[k,"asc","0x1"]` vs 显式 `[k,"asc","0x1",null]`；<br>**多余第 5/6 参 `[k,"asc","0x1",null,"extra",123]`** | 缺必填或必填位 `null` 报 `-32602`；第 4 参省略与 `null` 等价；因 `optional_params = 1 > 0`，`jsonrpc-utils-macros` 仅消费前 4 项，**第 5+ 多余位置参数被两后端静默忽略并正常返回** | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_04_paginated_macro_arity_and_extra_trailing_args` `[get_cells-indexer]` `[get_cells-rich_indexer]` `[get_transactions-indexer]` `[get_transactions-rich_indexer]` → `assert_jsonrpc_error(-32602)` |

### 2.2 `search_key` 核心字段边界（9 点）

| 原子测试点 ID | 目标接口 / 字段 | 输入等价类与边界值 | 预期行为与精确源码依据 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| **`IDX-IN-05`** | `search_key` 顶层对象 | 非对象（`null`/`[]`/`"str"`/`1`）；缺 `script`；缺 `script_type`；含未知顶层键（如 `"foo": 123`） | 非对象与缺必填键报 `-32602`；因 `IndexerSearchKey`（`jsonrpc-types/src/indexer.rs:50-64`）无 `deny_unknown_fields`，**未知顶层键静默忽略并成功** | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_05_search_key_top_level_and_unknown_keys` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-06`** | `search_key.script` 结构体 | 缺 `code_hash` / `hash_type` / `args`；非对象；**含未知键 `{"code_hash":..., "hash_type":"type", "args":"0x", "extra":1}`** | 因 `Script` 标注 `#[serde(deny_unknown_fields)]`（`jsonrpc-types/src/blockchain.rs:106`），全部缺键、错类型及**含未知键**均严格报 `-32602` | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_06_script_struct_deny_unknown_fields` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-07`** | `search_key.script.code_hash` (`H256`) | 合法：全小写、全大写、混合大小写（验证等价）、全零 `0x00..00`、全 F `0xff..ff`；<br>非法：缺 `0x`、大写 `0X`、空串、`0x`、长度 62/63/65/66、非 hex `'g'`、前后空白 `" 0x..."`/`"0x...\n"`、10KB 超长串、非 string | 合法全通过（大小写等价）；全部非法输入均在反序列化阶段报 `-32602`，10KB 超长串快速拒收不 OOM | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_07_script_code_hash_h256_boundaries` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-08`** | `search_key.script.hash_type` (`ScriptHashType`) | 合法：`"data"`、`"type"`、`"data1"`、`"data2"`，以及隐蔽穿透变体 `"data3"` / `"data127"`；<br>非法：`"Data"`、`"TYPE"`、`"data0"`、`"data128"`、`""`、`null`、`0` | 合法 4 变体正常查询；`"data3"`..`"data127"` 合法反序列化（`blockchain.rs:43-47`）并正常返回空集；全部非法值报 `-32602` | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_08_script_hash_type_variants_and_invalid` `[indexer]` `[rich_indexer]` → `cells['objects']` + `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-09`** | `search_key.script.args` (`JsonBytes` + `65535B` 阈值) | 合法：`"0x"`、单字节 `"0x00"`/`"0xff"`、20B/32B、大写 hex 归一化；<br>非法：缺 `0x`、`"0X01"`、`""`、奇数位 `"0x0"`/`"0xabc"`、非 hex `'z'`、非 string；<br>长度阈值：`args.len() == 65535` vs `65536` | 非法 hex 报 `-32602`；`args.len() == 65536` 在 RocksDB `Indexer` 报 `-1200`（`"search_key.script.args len should be less than 65535"`，`service.rs:873-877`），`65535` 允许；`RichIndexer` 对 `65536` 合法放行（无此限制） | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_09_script_args_jsonbytes_and_65535_limit` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-10`** | `search_key.script_type` (`IndexerScriptType`) | 合法：`"lock"`、`"type"`；<br>非法：`"Lock"`、`"TYPE"`、`"both"`、`""`、`null`、`0` | 仅 `"lock"`/`"type"` 合法（`jsonrpc-types/src/indexer.rs:150-157`）；其余均报 `-32602` | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_10_script_type_enum_boundaries` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-11`** | `search_key.script_search_mode` (`Option<IndexerSearchMode>`) | 合法：省略、`null`（均等价 `"prefix"`）、`"prefix"`、`"exact"`；<br>非法：`"Prefix"`、`"EXACT"`、`"fuzzy"`、`""`、`0` | 省略与 `null` 行为 100% 等价 `"prefix"`；非法枚举报 `-32602` | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_11_script_search_mode_prefix_exact_and_invalid` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-12`** | **`script_search_mode = "partial"` 双后端分歧** | 在 `get_cells`、`get_transactions`、`get_cells_capacity` 三接口传入 `"script_search_mode": "partial"` | **RocksDB `Indexer` 三接口均返 `-1200`**（`"Indexer: Invalid params the CKB indexer doesn't support search_key.script_search_mode partial search mode, please use the CKB rich-indexer for such search"`，`service.rs:200-210,399-409,690-700`）；**`RichIndexer` 三接口均合法放行** | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_12_script_search_mode_partial_dual_backend_divergence` `[indexer]` → `_assert_indexer_error`<br>- [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_12_script_search_mode_partial_dual_backend_divergence` `[rich_indexer]` → `result is not None and int(result['capacity'], 16) > 0` + `len(result['objects']) >= 3` |
| **`IDX-IN-13`** | `with_data` 与 `group_by_transaction` (`Option<bool>`) | 类型非法：`"true"`、`1`、`0`、`{}`；<br>合法跨接口静默忽略：`get_transactions`/`get_cells_capacity` 传 `with_data: false`；`get_cells`/`get_cells_capacity` 传 `group_by_transaction: true` | 非 bool 报 `-32602`；合法 bool 在非目标接口不报错且静默忽略（与未传结果 100% 一致） | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_13_with_data_and_group_by_transaction_bool_boundaries` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_error(-32602)` |

### 2.3 `search_key.filter` 全量 7 子字段边界（10 点）

| 原子测试点 ID | 目标接口 / 字段 | 输入等价类与边界值 | 预期行为与精确源码依据 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| **`IDX-IN-14`** | `filter` 容器边界 | 省略、`null`、`{}`（全空过滤对象）；含未知子键 `{"unknown_filter": 1}`；非对象（`[]`/`"x"`/`1`） | 省略、`null`、`{}` 与含未知子键均等价无过滤（`IndexerSearchKeyFilter` 无 `deny_unknown_fields`，`jsonrpc-types/src/indexer.rs:131-147`）；非对象报 `-32602` | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_14_filter_container_and_unknown_subkeys` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-15`** | `filter.script` (`Option<Script>`) | `null`/省略；合法对偶脚本；含未知字段（`Script` `deny_unknown_fields`）；缺字段；**`filter.script.args.len() == 65536`** | 缺字段/未知字段/非法 hex 报 `-32602`；`args.len() == 65536` 在 RocksDB `Indexer` 的 `get_cells`/`get_cells_capacity` 报 `-1200`（`service.rs:924-928`），在 `Indexer` `get_transactions` 不触发 65535 限制直接走 `snapshot.get` 返空，`RichIndexer` 均放行 | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_15_filter_script_deny_unknown_and_65536_threshold` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-16`** | `filter.script_len_range` (`Option<[Uint64; 2]>`) | 数组长 `0`/`1`/`3`；元素缺 `0x`/前导零 `"0x00"`/`"0x01"`/溢出 `u64::MAX+1`/裸数字 `0`；正号穿透 `["0x0", "0x+1"]`；合法边界 `[0, 0]`、`[0, 1]`、`[53, 33]`（倒置）、`[0, u64::MAX]` | 结构/编码非法报 `-32602`；`"0x+1"` 因 `Uint64` `from_str_radix` 放行；倒置 `[53, 33]` 不报错返回空集；`[0, 0]` 揭示 RocksDB `get_cells_capacity` 闭区间 Bug（`IDX-OUT-29`） | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_16_filter_script_len_range_boundaries` `[indexer]` `[rich_indexer]` → `_assert_search_ok_schema`<br>- [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_16_find_idx_07_script_len_range_zero_zero_capacity_sentinel` → `assert_cells_capacity_schema` |
| **`IDX-IN-17`** | `filter.output_data` 与 `filter.output_data_filter_mode` | `output_data`：`"0x"`、单字节、含 `0x00` NUL 字节、含 SQL 通配符 `0x25` (`%`) / `0x5c` (`\`) / `0x5f` (`_`)、非法奇数位 `"0x1"`；<br>`mode`：省略/`null`/`"prefix"`/`"exact"`/`"partial"`、非法 `"PREFIX"`/`"sub"`；<br>仅传 `mode` 不传 `output_data` | 非法 hex 或非法枚举报 `-32602`；`output_data` 为空串/NUL/SQL 通配符两后端均安全处理不报错；仅传 `mode` 无 `output_data` 两后端静默忽略 | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_17_filter_output_data_and_mode_boundaries` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-18`** | `filter.output_data_len_range` (`Option<[Uint64; 2]>`) | 非法长度 `[a]`/`[a,b,c]` 或非法 `Uint64`；合法 `[0, 1)`、`[L, L+1)`、`[L, L)`（等界）、`[L+5, L)`（倒置）、`[0, u64::MAX]` | 类型/长度非法报 `-32602`；等界与倒置均不报错静默返空集（`service.rs:338-342`、`async_indexer_handle/mod.rs:210-213`） | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_18_filter_output_data_len_range_boundaries` `[indexer]` `[rich_indexer]` → `_assert_invalid_range_rejected` |
| **`IDX-IN-19`** | `filter.output_capacity_range` (`Option<[Uint64; 2]>`) | 非法数组/编码；合法 `[0, 0]`、`[cap, cap]`、`[cap+1, cap]`、`[0, u64::MAX]`、`[i64::MAX, u64::MAX]` | 类型/编码非法报 `-32602`；倒置/等界不报错返空；`> i64::MAX` 在 RichIndexer 被 `convert_max_values_in_search_filter`（`mod.rs:301-331`）静默钳制至 `i64::MAX` | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_19_filter_output_capacity_range_boundaries` `[indexer]` `[rich_indexer]` → `_assert_invalid_range_rejected` |
| **`IDX-IN-20`** | `filter.block_range` (`Option<[Uint64; 2]>`) | 非法数组/编码；合法 `[0, 0]`（空）、`[0, 1]`（仅创世块 0）、`[H, H]`（空）、`[H, H+1]`（仅块 `H`）、`[H+2, H]`（倒置空）、`[0, tip+1000]`、`[0, u64::MAX]`、`[tip+1, tip+10]`（未来空） | 精确验证左闭右开 `[from, to)` 语义：`from == to` 与 `from > to` 均**不报错**静默返回空集；`to > tip` 安全截断至当前已索引 tip | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_20_filter_block_range_half_open_boundaries` `[indexer]` `[rich_indexer]` → `_assert_invalid_range_rejected` |
| **`IDX-IN-21`** | **`Indexer` `get_transactions` 4 个不支持 filter 子字段单错拒收** | 在 RocksDB `Indexer` `get_transactions` 分别单错传入 `script_len_range`、`output_data`、`output_data_len_range`、`output_capacity_range`（其余全合法）；在 `RichIndexer` 传入相同请求 | RocksDB `Indexer` 逐一返回 `-1200`（`"doesn't support search_key.filter.<field> parameter"`，`service.rs:420-439`）；`RichIndexer` 全部合法通过！ | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_21_get_transactions_4_unsupported_filters_divergence` `[indexer]` → `_assert_indexer_error`<br>- [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_21_get_transactions_4_unsupported_filters_divergence` `[rich_indexer]` → `_assert_search_ok_schema` |
| **`IDX-IN-22`** | `Indexer` `get_transactions` 仅传 `output_data_filter_mode` | RocksDB `Indexer` `get_transactions` 传入 `filter: {"output_data_filter_mode": "partial"}`（不传 `output_data`） | 源码 `service.rs:425` 仅检 `filter.output_data.is_some()`，故**不报 `-1200`**，正常静默忽略并返回全量匹配交易 | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_22_get_transactions_output_data_filter_mode_alone` `[indexer]` `[rich_indexer]` → `_assert_search_ok_schema` |
| **`IDX-IN-23`** | 业务校验顺序优先级哨兵（`P` 关系） | ① `Indexer` `get_cells` 同时传 `script_search_mode="partial"` + `limit="0x0"`；<br>② `Indexer` `get_transactions` 同时传 `script_search_mode="partial"` + `limit="0x0"`；<br>③ `Indexer` `get_transactions` 同时传 `script_len_range` + `output_data` + `output_capacity_range` | ① `get_cells` 先验 `partial`（`service.rs:200`）早于 `limit==0`（L213）；<br>② `get_transactions` **相反**：先验 `limit==0`（L389）与 `request_limit`（L392）早于 `partial`（L399）！<br>③ 4 过滤拒绝顺序严格为 `script_len_range` > `output_data` > `output_data_len_range` > `output_capacity_range`（L420-439） | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_23_rocksdb_business_validation_precedence` → `_assert_indexer_error` |

### 2.4 分页参数（`order` / `limit` / `after_cursor`）与全链路校验优先级（9 点）

| 原子测试点 ID | 目标接口 / 字段 | 输入等价类与边界值 | 预期行为与精确源码依据 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| **`IDX-IN-24`** | `order` (`IndexerOrder`) | 合法：`"asc"`、`"desc"`；<br>非法：`"ASC"`、`"DESC"`、`"ascending"`、`""`、`null`、`0`、`true` | 仅 `"asc"`/`"desc"` 合法（`jsonrpc-types/src/indexer.rs:160-167`）；其余报 `-32602` | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_24_order_enum_boundaries` `[get_cells-indexer]` `[get_cells-rich_indexer]` `[get_transactions-indexer]` `[get_transactions-rich_indexer]` → `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-25`** | `limit` (`Uint32` 类型与数值边界) | 合法：`"0x1"`、常规 `"0xa"`、`"0xffffffff"`（默认 `request_limit=None` 时）；<br>业务非法：`"0x0"`；<br>编码非法：`"0x100000000"`（`u32::MAX+1`）、`"0x00"`、`"0x01"`、`"1"`、`"-0x1"`、裸数字 `1`、`null`；正号穿透 `"0x+1"` | `"0x0"` 在两后端均报 `-1200`（`"limit should be greater than 0"`，`indexer/service.rs:213,389`、`rich-indexer/get_cells.rs:26`、`get_transactions.rs:24`）；编码非法报 `-32602`；`"0x+1"` 穿透等价 `1` | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_25_limit_uint32_and_zero_boundaries` `[get_cells-indexer]` `[get_cells-rich_indexer]` `[get_transactions-indexer]` `[get_transactions-rich_indexer]` → `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-26`** | `limit` × `indexer_v2.request_limit` 临界碰撞 | 当 `request_limit = N`（如 `10`）：测试 `limit = N - 1`、`N`、`N + 1`、`0xff`（覆 `get_cells` 与 `get_transactions`） | `<= N` 合法返回最多 `limit` 条；`N + 1` 在两后端均报 `-1200`（`"limit must be less than N"`，注意文案写 `less than` 实际允许相等！） | - [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_request_limit_ten_exact_boundary_on_both_backends` `[indexer]` `[rich_indexer]` → `len(page['objects']) == ok_limit` + `assert_jsonrpc_error(-1200)` |
| **`IDX-IN-27`** | `after` (`Option<JsonBytes>`) 类型与 hex 边界 | 合法：省略、`null`；<br>非法：`""`、`"1234"`（缺 `0x`）、`"0X00"`、`"0x0"`（奇数位）、`"0xzz"`、数字 `0`、`[]`、`{}` | 全部非法 hex / 非 string 类型均在反序列化阶段报 `-32602` | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_27_after_cursor_type_and_hex_boundaries` `[get_cells-indexer]` `[get_cells-rich_indexer]` `[get_transactions-indexer]` `[get_transactions-rich_indexer]` → `assert_jsonrpc_error(-32602)` |
| **`IDX-IN-28`** | **`after = "0x"`（空 `JsonBytes`）双后端分歧** | 在 `get_cells` 与 `get_transactions`（`grouped=false/true`）显式传 `after = "0x"`（与 `null` 对照） | **RocksDB `Indexer`**：`Some(b"")` 触发 `IteratorMode::From(&[], dir).skip(1)`，起始键不匹配目标前缀，**返回空 `objects: []`（与 `null` 绝不等价！）**；<br>**`RichIndexer`**：长度 `0 != 8 / 12`，直接报 **`-1200`**！ | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_28_after_empty_hex_0x_dual_backend_divergence` `[indexer]` `[rich_indexer]` → `_assert_search_ok_schema` |
| **`IDX-IN-29`** | **截断 / 超长 / 伪造 `after_cursor` 双后端分歧** | 传 1B/7B/9B/11B/13B/64B 随机或截断合法游标；对 `RichIndexer` 额外传合法长度但伪造极值（`i64::MAX`、`i64::MIN`、`-1`、负 `offset = -1` 的 12B 游标） | **RocksDB `Indexer`**：零格式校验，任何合法 hex 均返 `200 OK`（通常空集或定位至相邻键）；<br>**`RichIndexer`**：非精确 `8B`（`get_cells` & `grouped=true`）或 `12B`（`grouped=false`）一律报 `-1200`；合法长度极值 `i64::MAX` 在 `Asc` 返空集，**12B 含负 `offset`（如 `-1`）触发 SQLite/PG 行为核验**（SQLite `OFFSET -1` 等价无偏移，PG 报 `DB error: OFFSET must not be negative`！） | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_29_malformed_and_extreme_after_cursor_divergence` `[indexer]` `[rich_indexer]` → `_assert_search_ok_schema` |
| **`IDX-IN-30`** | **换 `order` 或换 `search_key` 复用合法 `after_cursor`** | ① 先以 `order="asc"` 取第 1 页 `last_cursor`，保持 `search_key` 不变改为 `order="desc"` 传入该游标；<br>② 取脚本 A 的合法 `last_cursor`，换为脚本 B 传入该游标 | ① `asc -> desc` 反向查询游标之前记录，两后端均安全返回不崩溃；<br>② **跨脚本复用差异**：RocksDB 游标内嵌脚本前缀 A，传给脚本 B 时 `starts_with(prefix_B)` 立即为 false 返回空；RichIndexer 游标仅含全局递增 `output.id`/`tx_id`，传给脚本 B 会**直接跳过脚本 B 中 ID <= cursor 的历史条目**！ | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_30_cursor_reuse_across_order_and_search_key` `[indexer]` `[rich_indexer]` → `_assert_search_ok_schema(rpc.call_full('get_cells', [wave1_key, 'asc', '0x20', full_asc['last_cursor']]), 'get_cells', backend)['objects'] == []` |
| **`IDX-IN-31`** | **跨接口 / 跨 `group_by_transaction` 错用游标** | ① `get_cells` 游标传给 `get_transactions(grouped=false)` 与 `get_transactions(grouped=true)`；<br>② `get_transactions(grouped=false)` 游标传给 `get_transactions(grouped=true)` 与 `get_cells` | **RocksDB `Indexer`**：因前缀字节不同（`64/96` vs `128/160`）均返回空集；<br>**`RichIndexer`**：`8B` 传给 `12B`（或反向）报 `-1200`；但 `get_cells`（8B `output.id`）与 `get_transactions(grouped=true)`（8B `tx_id`）同为 8B，**无错误静默按错表 ID 过滤**！ | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_31_cross_method_and_cross_grouping_cursor_misuse` `[indexer]` → `_assert_search_ok_schema(r_cells_to_ungrp, 'get_transactions', backend)['objects'] == []` + `_assert_search_ok_schema(r_cells_to_grp, 'get_transactions', backend, grouped=True)['objects'] == []`<br>- [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_31_cross_method_and_cross_grouping_cursor_misuse` `[rich_indexer]` → `_assert_indexer_error` + `_assert_search_ok_schema` |
| **`IDX-IN-32`** | 全链路分层校验优先级哨兵（`P` 关系） | 同时注入：① 禁用模块 + 畸形参数；② 畸形 JSON + 未知方法；③ 非法 `order` + `limit="0x0"` + `partial` | 锁定严格次序：HTTP `413`/`405` > JSON 解析 `-32700` > 路由（禁用模块返 `-32601` 早于参数反序列化）> 位置参数从左到右反序列化 `-32602` > 业务规则校验 `-1200` | - [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_32_full_stack_validation_precedence` → `assert_jsonrpc_error(-32601)` |

---

## 3. 出参逐字段状态分析表与三维真值矩阵

### 3.1 双后端 × 接口 × 关键场景联合真值矩阵

| 场景维度 | 查询条件 / 状态 | `Indexer`（RocksDB）真值 | `RichIndexer`（SQLite / PG）真值 | 源码差异根因 |
| --- | --- | --- | --- | --- |
| **空库（未同步创世块）** | `get_indexer_tip` / `get_cells_capacity` | 均返回 `null` | 均返回 `null` | 无 Header 记录 / `block` 表为空 |
| **非空库零匹配** | `get_cells` / `get_cells_capacity` | `get_cells`: `{objects:[], last_cursor:"0x"}`；<br>**`get_cells_capacity`: `{capacity:"0x0", block_hash:tip, block_number:tip}`** | `get_cells`: `{objects:[], last_cursor:"0x"}`；<br>**`get_cells_capacity`: `null`** | `FIND-IDX-01`：SQL `SUM()` 无行返 `NULL`（`get_cells_capacity.rs:191-195`） |
| **非空库零匹配** | `get_transactions`（`grouped=false` / `true`） | `grouped=false` 返 `"0x"`；<br>`grouped=true` 无 filter 返 `"0x"`，**有 filter 过滤空集返非空游标**（`FIND-IDX-02`） | `grouped=false` 返 **12B 全零 `"0x00..00"`**；<br>`grouped=true` 返 **8B 全零 `"0x00..00"`** | `FIND-IDX-02`（`indexer/service.rs:485`）；`FIND-IDX-06`（`get_transactions.rs:66-93,111-138`） |
| **`script_search_mode="partial"`** | `get_cells` / `get_transactions` / `get_cells_capacity` | 三接口均报 **`-1200`** | 三接口均正常子串匹配 | `indexer/service.rs:200,399,690` 显式拒绝 |
| **`get_transactions` 过滤集** | `filter.{script, script_len_range, output_data*, output_capacity_range, block_range}` | 仅支持 `script`（**精确匹配!**）与 `block_range`；其余 4 项报 `-1200` | 全部 7 项均支持；`filter.script` 为**前缀匹配** | `FIND-IDX-03`（`indexer/service.rs:420-439,507-545` vs `get_transactions.rs:543-622`） |
| **`script_len_range = [L, L]`** | `get_cells` vs `get_cells_capacity` | `get_cells` 为 `[r0, r1)` 返空；<br>**`get_cells_capacity` 误用 `[r0, r1]` 命中 `len == L`！** | 两接口均严格 `[r0, r1)` 返空 / `null` | `FIND-IDX-07`（`indexer/service.rs:780,790` `>` vs `>=`） |
| **多 `args` 前缀查询排序** | `get_cells` / `get_transactions`（`prefix` 模式） | 按 `(args 字典序, block_number, tx_index, io_index)` 排 | 按 `output.id` / `tx_id`（即 `(block_number, tx_index, output_index)` 插入序）排 | `FIND-IDX-14`：RocksDB 复合键 vs SQL 主键 |
| **同交易内多匹配 Cell 排序** | `get_transactions`（同 `tx_hash` 多 io） | 按 `(io_index, io_type)` 排（`Asc`: `input 0, output 0, input 1...`） | `output UNION ALL input` 仅 `ORDER BY tx_id`（无次级排序） | `indexer.rs:124-139` vs `get_transactions.rs:175-178,439-538` |
| **单交易跨 >2 页翻页** | `get_transactions(grouped=false, limit=2)`（tx 含 5 匹配 cell） | 正常推进至全部 5 条后结束 | **第 2 页起返回相同 `(tx_id, 2)` 游标，陷入死循环！** | `FIND-IDX-04`（`get_transactions.rs:66-93` 未累加 `offset`） |
| **翻页中途花费游标 Cell** | `get_cells` 第 1 页后花费末条 Cell 再查第 2 页 | **静默跳过紧随其后的 1 条存活 Cell！** | 无跳过，准确返回紧随其后的存活 Cell | `FIND-IDX-10`（RocksDB `From().skip(1)` vs SQL `id > after`） |
| **`truncate` 回退主链** | `truncate(hash_k)` 后停在 `k` 或补挖至 `<= old_tip` | 均停滞于 `old_tip` 返幽灵 Cell，直至出块达到 `old_tip + 1` 触发回滚 | 同左（共用 `IndexerSyncService::try_loop_sync`） | `FIND-IDX-09`（`indexer-sync/src/lib.rs:150-182`） |

---

### 3.2 跨接口一致性 Oracle 清单（挂钩 `INV-IDX-01` ~ `INV-IDX-07`、`INV-CHAIN-01`、`INV-POOL-09`）

完整权威定义见域 3 总图 [`docs/test-design/domains/indexer.md`](../domains/indexer.md) 第 2 节；本分析卡各原子测试点统一挂钩以下不变量：
- **`INV-IDX-01`**：`get_indexer_tip` 与 `get_tip_header` / `get_block_hash` / `get_cells_capacity.(block_hash, block_number)` 锚点完全一致（挂钩 `INV-CHAIN-01`）。
- **`INV-IDX-02`**：`get_cells` 全分页集合 == 纯 Python 独立链扫描 UTXO Oracle 集合，且 `Σ output.capacity == get_cells_capacity.capacity`（锁定 `FIND-IDX-01` 零匹配差异与 `FIND-IDX-07` 闭区间 Bug 例外）。
- **`INV-IDX-03`**：`get_transactions(grouped=false)` 与 `get_transactions(grouped=true)` 在去序展开后的 `(tx_hash, block_number, tx_index, io_type, io_index)` 多重集与主链全区块交易历史 100% 相等。
- **`INV-IDX-04`**：每个 `get_cells` 返回的 `out_point` 经 `get_live_cell(op, true, include_tx_pool)` 查询均为 `"live"` 且 `output`/`data` 逐字节相等；开启 `index_tx_pool=true` 时 pending tx 消耗的输入在 `get_cells`/`get_cells_capacity` 中与 `get_raw_tx_pool` 对齐隐藏（挂钩 `INV-POOL-09`）。
- **`INV-IDX-05`**：互联双节点（RocksDB `Indexer` vs SQLite/PG `RichIndexer`）在同 tip 处，所有共同语义查询的 Live Cell 集合、交易历史集合与容量聚合 100% 相等，显式分歧区严格匹配表 3.1。
- **`INV-IDX-06`**：分页游标完备性与单调拼接守恒（零重复、零遗漏，`asc` 与 `desc` 单脚本精确互逆，锁定 `FIND-IDX-02`/`FIND-IDX-04`/`FIND-IDX-10` 哨兵）。
- **`INV-IDX-07`**：Reorg / `truncate`（超越 `old_tip` 后）/ 优雅重启 / `SIGKILL` / `reset-data` 后零幽灵 Cell、零缺失历史，恢复满足 `INV-IDX-01..04`。

---

### 3.3 出参逐字段原子测试点表

> 共 **32 个原子测试点**（`IDX-OUT-01` ~ `IDX-OUT-32`），涵盖 4 方法双后端全字段 Schema、线编码、12+ 过滤参数 Pairwise 联动、分页游标与双后端差异。

#### 3.3.1 `get_indexer_tip` 出参（2 点）

| 原子测试点 ID | 目标接口 / 场景 | 前置条件与操作 | 独立 Oracle 与精确预期 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| **`IDX-OUT-01`** | `get_indexer_tip` 正常同步态 Schema 与线编码 | 节点同步至高度 `H >= 1`（双后端），调用 `get_indexer_tip()` | 返回精确 2 键对象 `{"block_hash", "block_number"}`；`block_hash` 符合 `^0x[0-9a-f]{64}$`、`block_number` 无冗余前导零，且与 `get_tip_header()` 精确相等（`INV-IDX-01`） | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_01_indexer_tip_schema_and_anchor` → `tip_num == indexer_golden_pair.oracle.tip_number` + `validated['block_hash'] == indexer_golden_pair.oracle.tip_hash` |
| **`IDX-OUT-02`** | `get_indexer_tip` 初始空库返回 `null` | 全新空索引库冷启动尚未追平创世块前（或极高 `init_tip_hash` 未落块前）调用 `get_indexer_tip()` | 返回 JSON `null`（HTTP 200 无 error）；待追平创世块 `0` 后立返 `block_number == "0x0"` 且 `block_hash == get_block_hash("0x0")` | - [x] `test_cases/indexer_v2/test_indexer_reorg_and_lifecycle.py::test_empty_store_tip_and_capacity_return_null_then_sync_genesis` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_result(rpc.call_full('get_indexer_tip', [])) is None` + `assert_indexer_tip_synced(rpc, 0, genesis_hash) == {'block_hash': genesis_hash, 'block_number': '0x0'}` |

#### 3.3.2 `get_cells` 出参与过滤联动（12 点）

| 原子测试点 ID | 目标接口 / 场景 | 前置条件与操作 | 独立 Oracle 与精确预期 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| **`IDX-OUT-03`** | `get_cells` Schema、线编码与链上对账 | 构造含与不含 `type` script、含空与非空 `output_data` 的 live cells，双后端调用 `get_cells` | 顶层精确 2 键 `objects`/`last_cursor`；每项精确 5 键（`output` 3 键、`out_point` 2 键），无 `type` 时显式 `"type": null`；所有数值与 hex 严格线编码，逐字段与 `get_transaction` / `get_live_cell` 100% 一致（`INV-IDX-02`、`INV-IDX-04`） | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_03_get_cells_schema_and_chain_reconcile` → `any((cell['output']['type'] is None for cell in idx_cells))` |
| **`IDX-OUT-04`** | `with_data` 布尔开关 × `filter.output_data*` 正交性 | 对含非空 `output_data` 的 Cell 分别传 `with_data = true / null / 省略 / false`，并组合 `filter.output_data` 与 `filter.output_data_len_range` | `true`/`null`/省略返回完整 `output_data`（空数据为 `"0x"`）；`false` 时 `output_data` 显式为 `null`（键保留），且 **`filter.output_data` / `output_data_len_range` 过滤结果与 `with_data=true` 100% 相同** | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_04_with_data_orthogonality` → `all(('output_data' in cell and cell['output_data'] is None for cell in with_false))` |
| **`IDX-OUT-05`** | `script_type` (`lock`/`type`) × `script_search_mode` (`prefix`/`exact`) | 部署共享 `code_hash` 但 `args` 为 `0x`、`0xaa`、`0xaabb`、`0xaabbcc` 的多组 lock 与 type Cell，交叉查 `prefix` 与 `exact` | `prefix` 查 `0x` 命中全部 4 组、查 `0xaa` 命中后 3 组；`exact` 查 `0xaa` 仅命中 `0xaa`（剔除 `0xaabb`/`0xaabbcc`）；`lock` 与 `type` 互不串扰（`INV-IDX-02`、`INV-IDX-05`） | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_05_script_type_and_prefix_exact_modes` → `_check_both_cells_and_cap` |
| **`IDX-OUT-06`** | **`RichIndexer` `script_search_mode = "partial"` 专项真值** | 构造 `args` 含首/中/尾子串、含 NUL 字节 `0x00`（如 `0xaa00bb`）、含 SQL 通配符 `0x25('%')`/`0x5c('\')`/`0x5f('_')` 的 Cell，在 `RichIndexer` 查 `partial` | 精准命中包含目标子字节序列的 Cell；`0x25`/`0x5c`/`0x5f` 按字面字节匹配**不触发 SQL 通配符误匹配**；含 `0x00` 子串精确匹配；`args: "0x"` 匹配同 `code_hash+hash_type` 全部 Cell | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_06_rich_indexer_partial_search_mode` → `rich_a.assert_inv_idx_02_cells_and_capacity` |
| **`IDX-OUT-07`** | **`RichIndexer` 前缀上界边界（PR #5166 + `FIND-IDX-05` 残留缺陷哨兵）** | 构造 `args`：`0x00aabb`、`0x00aacc`、`0x01aabb`、`0xffff`、`0xffffcc`、`0xffffff`、`0xff*32`、`0xff*33`；对比 RocksDB 与 RichIndexer 的 `prefix` 查询 | ① `0x00aa` 精准命中 `0x00aabb`/`0x00aacc` 不误含 `0x01aabb`；`0xffff` 命中 `0xffff`/`0xffffcc`；<br>② **残留缺陷哨兵（`FIND-IDX-05`）**：锁定 RichIndexer 在 `prefix="0xffff"` 漏查 `0xffffff`、在 `prefix="0x"` 漏查 `0xff*32`/`0xff*33`，而 RocksDB `Indexer` 全部正确命中！ | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_07_prefix_upper_bound_pr5166_positive` → `ff_args == {'0xffff', '0xffffcc'}`<br>- [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_07_all_ff_prefix_upper_bound_find_idx_05` → `{c['output']['lock']['args'] for c in idx_cells} == _ALL_FF_SET` |
| **`IDX-OUT-08`** | `filter.script` 对偶脚本前缀过滤 | ① `script_type="lock"` + `filter.script`（前缀 `type`）查同时含无 `type`、匹配 `type`、不匹配 `type` 的 Cell；<br>② `script_type="type"` + `filter.script`（前缀 `lock`） | ① 自动排除 `type == null` 的 Cell，仅保留匹配 `type` 前缀者；<br>② 仅保留匹配 `lock` 前缀者；`filter.script` 走前缀匹配，双后端 100% 一致 | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_08_filter_script_dual_prefix` → `all((cell['output']['type'] is not None for cell in idx_cells))` |
| **`IDX-OUT-09`** | `filter.script_len_range` 精确公式与空 `type` 语义 | 构造 `type = None`（`len=0`）、`type.args = 0x`（`len=33`）、`type.args = 20B`（`len=53`）；查 `[0, 1)`、`[33, 34)`、`[53, 54)`、`[33, 53)`、`[53, 53)` | 独立公式 `len = 0 if script is None else 32 + 1 + len(args)`：`[0, 1)` 仅命中无 `type` Cell；`[33, 53)` 命中 `33` 排除 `53`；`[53, 53)` 返空（`get_cells` 两后端一致） | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_09_filter_script_len_range_formula` → `idx_mid and all((cell['output']['type'] is not None and len(bytes.fromhex(cell['output']['type']['args'][2:])) < 20 for cell in idx_mid))` |
| **`IDX-OUT-10`** | `filter.output_data` × `output_data_filter_mode` (`prefix`/`exact`/`partial`) | 构造 `output_data` 含 `0x`、`0x0102`、`0x010203`、`0xff000102ff`、`0x255c5f`（`%\_`）与 `0x00aa00`；双后端测 3 模式 + 默认省略模式 | 默认与 `null` 等价 `"prefix"`；`exact` 严格等长等字节；`partial` 在两后端（`memmem` vs SQLite `instr` / PG `LIKE` 转义）均对 NUL 与 `%`/`\`/`_` 精确字面匹配 | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_10_filter_output_data_modes_and_special_bytes` → `_check_both_cells_and_cap` |
| **`IDX-OUT-11`** | `filter.output_data_len_range` 与 `filter.output_capacity_range` 半开边界 | 构造 `data_len ∈ {0, 2, 10}` 与 `capacity ∈ {C1, C2, C3}` 的 Cell；分别测 `[0, 1)`、`[2, 2)`、`[2, 3)`、`[2, 10)` 与 `[C1, C2)`、`[C2, C2+1)`、`[C2, C2)`、`[C3, C1)` | 严格半开 `[lo, hi)`：包含下界 `lo`、排除上界 `hi`；等界与倒置均返空集；两后端结果 100% 一致 | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_11_data_len_and_capacity_half_open_ranges` → `_check_both_cells_and_cap` |
| **`IDX-OUT-12`** | `filter.block_range` 精确半开 `[from, to)` 边界 | 在块 `0`、`H1`、`H2`、`H3`（`H1 < H2 < H3`）分别产生目标 Cell；测 `[0, 1)`、`[H1, H2)`、`[H2, H2+1)`、`[H2, H2)`、`[H3, H1)`、`[H1, H3+100)` | `[0, 1)` 仅含创世块 Cell；`[H1, H2)` 含 `H1` 不含 `H2`；`[H2, H2)` 与 `[H3, H1)` 均空；`[H1, H3+100)` 含 `H1..H3`；两后端一致 | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_12_block_range_half_open_boundaries` → `_check_both_cells_and_cap` |
| **`IDX-OUT-13`** | **12+ 过滤参数 Pairwise 组合（AND 叠加全量对账）** | 构造 2-wise 正交覆盖矩阵（12 组组合覆盖全部非独立参数两两合法取值，含 7 个 filter 子字段同时开启 + `with_data=false/true` + `lock/type` + `prefix/exact/partial`） | 每组查询结果集合与纯 Python 全链扫描过滤 Oracle 100% 精确相等，零多返、零漏返（`INV-IDX-02`、`INV-IDX-05`） | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_13_pairwise_12_filter_combinations` → `_check_both_cells_and_cap` |
| **`IDX-OUT-14`** | **两后端排序差异与空结果 `last_cursor` 对比** | 块 `H1` 创建 `args=0xaa02`，块 `H2`（`H2 > H1`）创建 `args=0xaa01`，以 `prefix="0xaa"` 查 `asc` 与 `desc`；另查不匹配脚本 | **排序差异**：`Asc` 下 RocksDB 返 `[0xaa01(H2), 0xaa02(H1)]`（`args` 字典序优先），RichIndexer 返 `[0xaa02(H1), 0xaa01(H2)]`（`output.id` 块序优先），但两者**集合 100% 相等**（`INV-IDX-05`）；空结果两后端 `last_cursor` 均为 `"0x"` | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_14_dual_backend_sort_order_and_empty_cursor` → `[c['output']['lock']['args'] for c in idx_asc] == ['0xaa01', '0xaa02']` |

#### 3.3.3 `get_transactions` 出参与分组/过滤/分页真值（11 点）

| 原子测试点 ID | 目标接口 / 场景 | 前置条件与操作 | 独立 Oracle 与精确预期 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| **`IDX-OUT-15`** | `group_by_transaction = false / null / 省略` Schema 与线编码 | 双后端查询含多笔历史交易的脚本 | 返回 `IndexerTxWithCell`（精确 5 键 `tx_hash`/`block_number`/`tx_index`/`io_index`/`io_type`），`io_type ∈ {"input", "output"}`，3 种假值等价，逐笔与 `get_block_by_number` 对账（`INV-IDX-03`） | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_15_get_transactions_ungrouped_schema_and_falsy_variants` → `res_omitted == res_none == res_false` + `_flatten_ungrouped(res_false) == _flatten_ungrouped(expected)` |
| **`IDX-OUT-16`** | `group_by_transaction = true` Schema 与无损归并 | 同上样本传 `group_by_transaction: true` | 返回 `IndexerTxWithCells`（精确 4 键 `tx_hash`/`block_number`/`tx_index`/`cells`），`cells` 为 `[[io_type, io_index], ...]` 二维数组，展开后多重集与 `IDX-OUT-15` 100% 一致（`INV-IDX-03`） | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_16_get_transactions_grouped_schema_and_lossless_merge` → `asserter.assert_inv_idx_03_transactions` |
| **`IDX-OUT-17`** | 交易历史单调累积、同 tx 双向匹配与 Cellbase 特例 | 依次执行：① cellbase 产出 lock Cell（`tx_index=0`）；② 普通 tx 既以该 lock 作 `input[0]` 又产出 `output[0]`、`output[1]`；③ 花费其中 1 个输出 | cellbase 仅记 `("output", "0x0")` 无 `input`（`indexer.rs:339`、`rich-indexer/mod.rs:228` 跳过 `tx_index == 0` 输入）；普通 tx 记录全部 3 条 io（ungrouped 3 行 / grouped 1 行含 3 对）；后续消费仅追加新 tx 的 `input` 不删旧 `output` | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_17_tx_history_monotonic_bidirectional_and_cellbase` → `all((item['io_type'] == 'output' and item['io_index'] == '0x0' for item in cb_entries))` |
| **`IDX-OUT-18`** | **`get_transactions` `filter.script` 两后端语义分歧（`FIND-IDX-03`）** | Cell 具有 `lock=L` 与 `type={code_hash, hash_type, args: 0xaabb}`；查 `script=L, script_type="lock"` 并设 `filter.script.args` 分别为完整 `"0xaabb"` 与前缀 `"0xaa"` | 完整 `"0xaabb"` 两后端均命中；**前缀 `"0xaa"` 时 RocksDB `Indexer` 因走 `snapshot.get` 精确查键返回空集，而 `RichIndexer` 走前缀区间查询正常命中！** | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_18_get_transactions_filter_script_divergence_find_idx_03` → `[t['tx_hash'] for t in idx_exact] == [w1_tx]` |
| **`IDX-OUT-19`** | **`RichIndexer` `get_transactions` 全 7 过滤子字段对 `input` & `output` 双向过滤** | 在 `RichIndexer` 对 `get_transactions`（`grouped=false/true`）分别施加 `script_len_range`、`output_data`（3 模式）、`output_data_len_range`、`output_capacity_range`、`block_range` | 全部 7 子字段精确生效；特别验证**花费交易的 `input` 行**是按被消耗的前序 `output` 的 `type_script`/`data`/`capacity` 过滤，而 `block_range` 按消费交易所在区块高度过滤（`get_transactions.rs:163-168,482-525`） | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_19_rich_indexer_get_transactions_all_7_filters_io` → `grouped[0]['cells'] == [['input', '0x0']]` |
| **`IDX-OUT-20`** | **同交易内 `io_type`/`io_index` 排序两后端差异** | 构造单笔交易对同一 lock 匹配 `input[0]`、`output[0]`、`input[1]`、`output[1]`，双后端查 `get_transactions(grouped=false, order="asc")` | **RocksDB `Indexer`**：按键尾 `(io_index_be, io_type)` 严格输出 `(input,0), (output,0), (input,1), (output,1)`（`indexer.rs:124-139`）；<br>**`RichIndexer`**：SQL `output UNION ALL input` + `ORDER BY tx_id` 无次级排序（通常 outputs 在前 inputs 在后），但多重集 100% 相等（`INV-IDX-05`） | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_20_same_tx_io_ordering_dual_backend` → `assert_dual_backend_parity` |
| **`IDX-OUT-21`** | `get_cells` & `get_transactions` 多页完整遍历（`asc`/`desc` × `limit=1/2/3`） | 对含 `M >= 7` 条匹配记录的单脚本（`exact` 模式），分别以 `limit=1, 2, 3, M, M+5` 沿 `asc` 与 `desc` 翻页直至末页 | 拼接结果与单页 `limit=M+5` 严格逐项相等（零重复、零遗漏）；单脚本 `exact` 下 `desc` 为 `asc` 精确逆序；当 `len(objects) < limit` 时下一页返空（`INV-IDX-06`） | - [x] `test_cases/indexer_v2/test_indexer_pagination_and_cursor.py::test_idx_out_21_multi_page_traversal_asc_desc_and_limits` `[indexer]` `[rich_indexer]` → `asserter.assert_inv_idx_06_pagination_invariants` |
| **`IDX-OUT-22`** | `get_transactions(grouped=true)` 跨页按交易计数与单 tx 完整归并 | 构造 3 笔交易（其中第 1 笔含 5 个匹配 cell，第 2/3 笔各含 2 个），以 `limit = 1` 与 `limit = 2` 分页遍历 | `limit = 1` 第 1 页完整返回第 1 笔交易全部 5 个 `(io_type, io_index)`（不被拆分截断），第 2 页返回第 2 笔，第 3 页返回第 3 笔，第 4 页返空（两后端均正确！） | - [x] `test_cases/indexer_v2/test_indexer_pagination_and_cursor.py::test_idx_out_22_grouped_transactions_cross_page_intact_grouping` `[indexer]` `[rich_indexer]` → `[obj['tx_hash'] for obj in asc_lim2[0]['objects']] == [tx1_hash, tx2_hash]` + `asserter.assert_inv_idx_03_transactions` |
| **`IDX-OUT-23`** | **`Indexer` `get_transactions(grouped=true)` 过滤空集返非空游标哨兵（`FIND-IDX-02`）** | 在 RocksDB `Indexer` 对存在匹配脚本记录的查询附加不命中的 `filter.block_range`（如 `[9999, 10000)`）并设 `group_by_transaction = true` | 锁定 `util/indexer/src/service.rs:485` 缺陷：`objects == []`，但 `last_cursor != "0x"`（指向过滤前扫描的最后一个 RocksDB key）；对照 `grouped=false` 返 `last_cursor == "0x"` | - [x] `test_cases/indexer_v2/test_indexer_pagination_and_cursor.py::test_idx_out_23_rocksdb_grouped_filtered_empty_returns_non_empty_cursor` → `never_seen_resp['objects'] == [] and never_seen_resp['last_cursor'] == '0x'` |
| **`IDX-OUT-24`** | **`RichIndexer` `get_transactions` 空结果返回 12B / 8B 全零游标差异（`FIND-IDX-06`）** | 在 `RichIndexer` 对无匹配记录的脚本分别调用 `get_transactions(grouped=false)` 与 `get_transactions(grouped=true)` | `grouped=false` 返回 `objects: [], last_cursor: "0x000000000000000000000000"`（12B）；`grouped=true` 返回 `objects: [], last_cursor: "0x0000000000000000"`（8B），均非 `"0x"`！ | - [x] `test_cases/indexer_v2/test_indexer_pagination_and_cursor.py::test_idx_out_24_rich_indexer_empty_tx_zero_cursors_vs_rocksdb` → `idx_resp['objects'] == [] and idx_resp['last_cursor'] == '0x'` |
| **`IDX-OUT-25`** | **`RichIndexer` `get_transactions(grouped=false)` 单交易超 2 页无限循环缺陷哨兵（`FIND-IDX-04`）** | 1 笔交易对同一 lock 含 5 个匹配 cell，在 `RichIndexer` 以 `grouped=false, order="asc", limit="0x2"` 连续翻 3 页 | 锁定 `get_transactions.rs:66-93` 缺陷：第 1 页返前 2 条与 `cursor=(tx_id, 2)`；第 2 页返第 3-4 条但 `count` 重置为 `2` 未累加，**仍返回相同 `cursor=(tx_id, 2)`**；第 3 页重复返回第 3-4 条陷入死循环！（对照 RocksDB `Indexer` 正常 3 页收完 5 条） | - [x] `test_cases/indexer_v2/test_indexer_pagination_and_cursor.py::test_idx_out_25_rich_indexer_ungrouped_multi_page_cursor_loop` → `_assert_find_idx_04_rich_loop` |

#### 3.3.4 `get_cells_capacity` 出参与两后端差异（7 点）

| 原子测试点 ID | 目标接口 / 场景 | 前置条件与操作 | 独立 Oracle 与精确预期 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| **`IDX-OUT-26`** | `get_cells_capacity` 正常响应 Schema 与线编码 | 对含 `>= 2` 个 live cells 的脚本调用 `get_cells_capacity` | 返回精确 3 键对象 `{"capacity", "block_hash", "block_number"}`，全小写无前导零 hex，`(block_hash, block_number) == get_indexer_tip()`（`INV-IDX-01`） | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_26_get_cells_capacity_schema_and_tip_anchor` → `cap_resp['block_hash'] == tip['block_hash']` + `int(cap_resp['capacity'], 16) > 0` |
| **`IDX-OUT-27`** | **容量守恒对账（全过滤条件 × 双后端）** | 对多组 `search_key`（覆盖 `lock`/`type`、`prefix`/`exact`/`partial`、7 个 filter 子字段）分别执行 `get_cells_capacity` 与全分页 `get_cells` | `int(cap_resp["capacity"], 16) == sum(int(c["output"]["capacity"], 16) for c in all_cells)` 逐 Shannon 精确相等（`INV-IDX-02`） | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_27_capacity_conservation_across_filters` → `sum((int(c['output']['capacity'], 16) for c in idx_cells)) == expected_sum` |
| **`IDX-OUT-28`** | **零匹配时两后端重大分歧（`FIND-IDX-01`）** | 在已同步非空链上对 3 类零匹配查询（不存在脚本、全被花费脚本、空 `block_range`）双后端调用 `get_cells_capacity` | **RocksDB `Indexer`**：返回 `{"capacity": "0x0", "block_hash": tip_hash, "block_number": tip_number}`；<br>**`RichIndexer`**：返回 JSON **`null`**！ | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_28_empty_capacity_divergence_find_idx_01` → `validated == {'capacity': '0x0', 'block_hash': tip['block_hash'], 'block_number': tip['block_number']}` |
| **`IDX-OUT-29`** | **RocksDB `Indexer` `get_cells_capacity` `script_len_range` 闭区间 Bug 哨兵（`FIND-IDX-07`）** | 对含 `type=None`（`len=0`）与 `type`（`len=L`）的 live cells，分别传 `script_len_range = ["0x0", "0x0"]` 与 `[hex(L), hex(L)]` 对照 `get_cells` 与 `get_cells_capacity` | 锁定 `util/indexer/src/service.rs:780,790` 缺陷：RocksDB `Indexer` 下 `get_cells` 返回 `[]`，而 **`get_cells_capacity` 返回非零容量（包含 `len == r1`）**，违背 `INV-IDX-02`；`RichIndexer` 下 `get_cells` 返 `[]` 且 `get_cells_capacity` 返 `null` 严格一致！ | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_29_rocksdb_capacity_script_len_range_closed_bug_find_idx_07` → `int(idx_a.rpc.get_cells_capacity(mid_key)['capacity'], 16) == closed_sum`<br>- [x] `test_cases/indexer_v2/test_indexer_params_and_protocol.py::test_idx_in_16_find_idx_07_script_len_range_zero_zero_capacity_sentinel` → `rocksdb_cap is not None and int(rocksdb_cap['capacity'], 16) > 0` + `rich_cap is None` |
| **`IDX-OUT-30`** | 消费与创建动态容量对账（联动 `get_live_cell`） | 创建新 Cell 产块追平 → 花费其中 1 个 Cell 产块追平 | 创建后 `capacity` 精确增加 `new_cell.capacity` 且 `get_live_cell` 为 `"live"`；花费后精确减少 `spent_cell.capacity` 且 `get_live_cell` 为 `"unknown"`（`INV-IDX-04`） | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_30_dynamic_create_spend_capacity_and_live_cell` → `rpc.get_live_cell('0x0', create_hash, True)['status'] == 'unknown'` |
| **`IDX-OUT-31`** | 大额 64 位容量累加无 `u32` 溢出 | 累加多个 Cell 使总容量 `> 2^32` shannons（devnet 常规 > `10^14` shannons，验证超出 `0xffffffff`） | 返回精确 64 位无前导零 hex，与 Python 精确大整数求和 100% 相等 | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_out_31_large_64bit_capacity_no_u32_overflow` → `_check_both_cells_and_cap` |
| **`IDX-OUT-32`** | 空库（未同步创世块）`get_cells_capacity` 返回 `null` | 全新空索引库冷启动尚未追平块 0 时（两后端）调用 `get_cells_capacity` | 两后端均返回 JSON `null`（RocksDB `tip_iter.next()` 为 `None`；RichIndexer `SUM` 为 `NULL`） | - [x] `test_cases/indexer_v2/test_indexer_reorg_and_lifecycle.py::test_empty_store_tip_and_capacity_return_null_then_sync_genesis` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_result(rpc.call_full('get_cells_capacity', [genesis_key])) is None` + `assert_jsonrpc_result(rpc.call_full('get_cells_capacity', [unmatched_key])) is None` |

---

## 4. 参数联动、尺度极值、状态流转与 `ckb.toml` 配置联动矩阵

### 4.0 参数联动邻接矩阵（`Ø / S / M / P`）与双边界碰撞表

#### 4.0.1 12+ 关键维度的参数联动邻接矩阵（4 步剪枝漏斗 Step 1）

| 维度 | `backend` (Idx/Rich) | `script_type` | `script_search_mode` | `filter.script` | `filter.script_len_range` | `filter.output_data` | `output_data_filter_mode` | `output_data_len` / `cap` / `block` | `with_data` | `group_by_tx` | `order` | `limit` / `request_limit` | `after` | `index_tx_pool` |
| --- | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |
| **`backend`** | — | Ø | **S/M** | **S** | **S** | **S** | Ø | **S** | Ø | **S** | **S** | **P** | **S** | **S** |
| **`script_type`** | **Ø** | — | Ø | **S** | **S** | Ø | Ø | Ø | Ø | Ø | Ø | Ø | **S** | Ø |
| **`script_search_mode`** | **S/M** | Ø | — | Ø | Ø | Ø | Ø | Ø | Ø | **S** | **S** | **P** | **S** | Ø |
| **`filter.script`** | **S** | **S** | Ø | — | **S** | Ø | Ø | Ø | Ø | **S** | Ø | Ø | **S** | Ø |
| **`filter.script_len_range`** | **S** | **S** | Ø | **S** | — | Ø | Ø | Ø | Ø | **M** | Ø | Ø | Ø | Ø |
| **`filter.output_data`** | **S** | Ø | Ø | Ø | Ø | — | **M** | **S** | Ø | **M** | Ø | Ø | Ø | **S** |
| **`output_data_filter_mode`** | Ø | Ø | Ø | Ø | Ø | **M** | — | Ø | Ø | **M** | Ø | Ø | Ø | Ø |
| **`data_len`/`cap`/`block`** | **S** | Ø | Ø | Ø | Ø | **S** | Ø | — | Ø | **M** | Ø | Ø | **S** | Ø |
| **`with_data`** | Ø | Ø | Ø | Ø | Ø | Ø | Ø | Ø | — | Ø | Ø | Ø | Ø | Ø |
| **`group_by_tx`** | **S** | Ø | **S** | **S** | **M** | **M** | **M** | **M** | Ø | — | **S** | **S** | **S** | Ø |
| **`order`** | **S** | Ø | **S** | Ø | Ø | Ø | Ø | Ø | Ø | **S** | — | Ø | **S** | Ø |
| **`limit` / `request_limit`** | **P** | Ø | **P** | Ø | Ø | Ø | Ø | Ø | Ø | **S** | Ø | — | **S** | Ø |
| **`after`** | **S** | **S** | **S** | **S** | Ø | Ø | Ø | **S** | Ø | **S** | **S** | **S** | — | **S** |
| **`index_tx_pool`** | **S** | Ø | Ø | Ø | Ø | **S** | Ø | Ø | Ø | Ø | Ø | Ø | **S** | — |

> **关键剪枝依据（Step 1 → Step 3）**：
> - **`Ø` 安全剪枝**：`with_data` 与全部过滤子字段及 `order`/`limit` 正交（仅决定最终输出列 `output_data` 是否置 `null`）；`output_data_len_range` / `output_capacity_range` / `block_range` 相互独立做 AND 过滤，按 Pairwise 合并（`IDX-OUT-13`），避免 $2^7$ 笛卡尔积爆炸。
> - **`M` 短路遮蔽**：① `filter.output_data = None` 完全短路 `output_data_filter_mode`（`IDX-IN-17`, `IDX-IN-22`）；② `backend = Indexer` 下 `script_search_mode = partial` 短路拒收（`IDX-IN-12`）；③ `backend = Indexer` 下 `get_transactions` 短路拒绝 4 个 filter 子字段（`IDX-IN-21`）。
> - **`P` 校验优先级**：`get_cells`（`partial` > `limit==0` > `request_limit` > `args>65535`）与 `get_transactions`（`limit==0` > `request_limit` > `partial` > `args>65535` > 4 filter）校验次序互异（`IDX-IN-23`, `IDX-IN-32`）。

#### 4.0.2 `S / M` 双边界碰撞表（Step 4 专项补点）

| 碰撞编号 | 碰撞维度（双极值同时触发） | 精准预期与对应原子点 |
| --- | --- | --- |
| **COL-01** | `Indexer` + `get_cells_capacity` + `script_len_range = [0, 0]` × `type = None` Cell | 触发 `FIND-IDX-07` 闭区间 Bug（`get_cells` 返空，`get_cells_capacity` 返非零）→ `IDX-OUT-29` |
| **COL-02** | `RichIndexer` + `prefix` + `args = "0xffff"` × 链上 `args = "0xffffff"`（及 `args = "0x"` × `0xff*32`） | 触发 `FIND-IDX-05` 前缀上界截断缺陷（RichIndexer 漏查、RocksDB 命中）→ `IDX-OUT-07` |
| **COL-03** | `Indexer` + `args.len() == 65535` × `order = "desc"` × `after = None` | 触发 `FIND-IDX-08` 反向迭代器起始键落在目标键前返空（`Asc` 正常命中）→ `IDX-SC-04` |
| **COL-04** | `RichIndexer` + `get_transactions(grouped=false)` + 单 tx 5 个匹配 cell × `limit = "0x2"` × 翻第 3 页 | 触发 `FIND-IDX-04` `offset` 不累加游标原地死循环 → `IDX-OUT-25` |
| **COL-05** | `Indexer` + `get_transactions(grouped=true)` + 不命中 `block_range` × 存在历史脚本记录 | 触发 `FIND-IDX-02` `objects == []` 却返回非空 `last_cursor` → `IDX-OUT-23` |
| **COL-06** | `RichIndexer` + `index_tx_pool = true`（非空 `dead_cells`）× `filter.output_data`（SQL 绑定序号占位符 `$N` 偏移） | 回归 commit `13c96b0`：验证 `dead_cells` 绑定在 `output_data` 之前不发生参数错位 → `IDX-ST-10` |
| **COL-07** | `Indexer` vs `RichIndexer` + `after = "0x"`（空 `JsonBytes`）× `order = "asc"` / `"desc"` | RocksDB 返回空集（与 `null` 不等价）；RichIndexer 报 `-1200` → `IDX-IN-28` |
| **COL-08** | `Indexer` + `get_cells` vs `get_transactions` + `script_search_mode = "partial"` × `limit = "0x0"` | `get_cells` 报不支持 `partial`；`get_transactions` 报 `limit should be greater than 0` → `IDX-IN-23` |

---

### 4.1 尺度与容量极值边界专项（`IDX-SC-*`）

> 共 **10 个原子测试点**（`IDX-SC-01` ~ `IDX-SC-10`），严格标注样本 Producer 与源码常数依据。

| 原子测试点 ID | 尺度档位与目标规格 | 样本 Producer | 源码常数与核验要点 | 预期行为与双后端验证 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| **`IDX-SC-01`** | **超大 `outputs_data`（`512_000 B` 池临界 + `~550 KB` 夹缝单 Cell）** | `send_transaction`（512KB）+ `submit_block`（~550KB） | `TRANSACTION_SIZE_LIMIT = 512_000`；`MAX_BLOCK_BYTES = 597_000` | `get_cells(with_data=true)` 完整返回 1.02MB+ hex 无截断（`with_data=false` 返回 `null`）；`output_data` `prefix`/`exact`/`partial`（匹配末尾 16B）与 `output_data_len_range` 在两后端均精确命中 | - [x] `test_cases/indexer_v2/test_indexer_scale_and_limits.py::test_idx_sc_01_large_outputs_data_pool_512kb_and_block_550kb` → `_assert_large_cell_queries` |
| **`IDX-SC-02`** | **千 output 满块（单块 `1_050` outputs 贴近 `597_000 B` 上限，跨越 `BATCH_SIZE_THRESHOLD = 1_000`）** | `submit_block` / `send_transaction` | `util/rich-indexer/src/indexer/insert.rs:28`（`BATCH_SIZE_THRESHOLD = 1_000`）；`remove.rs:67,179`（无分批） | 两后端完整索引全部 1,050 个 live cells；`get_cells(limit=100)` 11 页翻完无重复无遗漏；`get_cells_capacity` 与总和逐 Shannon 一致；另验证该大块 Reorg 回滚是否触及 SQLite 绑定参数上限 | - [x] `test_cases/indexer_v2/test_indexer_scale_and_limits.py::test_idx_sc_02_thousand_outputs_full_block_cross_batch_and_reorg` → `_assert_sc02_1050_live_state` |
| **`IDX-SC-03`** | **高 `tx_index` 满块（数百笔小交易贴近 `597_000 B`）+ 同块链式父子花费（`tx[i+1]` 花费同块 `tx[i]`）** | `submit_block` | `util/indexer/src/indexer.rs:347-362,544-676`；`util/rich-indexer/src/indexer/mod.rs:198-201` | 两后端 `tx_index` 高值精确；同块即生即花 Cell 不出现在 `get_cells`、`get_transactions` 完整记录父 `output` 与子 `input`；**Reorg 回滚该块后零幽灵 Cell、初始父 Cell 精确恢复为 live** | - [x] `test_cases/indexer_v2/test_indexer_scale_and_limits.py::test_idx_sc_03_high_tx_index_full_block_intra_block_chain_spend_and_reorg` → `len(chain_block['transactions']) == CHAIN_SPEND_DEPTH + 1` |
| **`IDX-SC-04`** | **长 `script.args` 边界（`65_535 B` vs `65_536 B`）** | `send_transaction`（构造 `65_535 B` `args` 的 output） | `util/indexer/src/service.rs:857,873-899`（`MAX_PREFIX_SEARCH_SIZE = u16::MAX = 65_535`） | `65_535 B`：`RichIndexer` `Asc`/`Desc` 均正常命中；RocksDB `Indexer` `Asc` 命中、**`Desc` 触发 `FIND-IDX-08` 漏返回空集**；`65_536 B`：RocksDB 报 `-1200`，RichIndexer 正常查询返空 | - [x] `test_cases/indexer_v2/test_indexer_scale_and_limits.py::test_idx_sc_04_long_script_args_65535_desc_miss_and_65536_rejection` → `_assert_sc04_65536_rejection` |
| **`IDX-SC-05`** | **单交易百余匹配 Cell（`100+` outputs/inputs 共享同一 lock）** | `send_transaction` + 出块 | `get_transactions.rs:307-318`（SQLite `GROUP_CONCAT` / PG `ARRAY_AGG`） | `get_transactions(grouped=true)` 单条对象无截断返回全部 100+ `(io_type, io_index)` 对（两后端集合相等）；对照 `grouped=false` 翻页 | - [x] `test_cases/indexer_v2/test_indexer_scale_and_limits.py::test_idx_sc_05_single_tx_hundred_plus_cells_grouping_and_pagination` → `scale_env.asserter_for('indexer').assert_inv_idx_05_dual_backend_parity` |
| **`IDX-SC-06`** | **大 HTTP 响应体（> 10 MiB）与 2 MiB 请求体/行长上限** | `send_transaction` 造 10 个 ~500KB Cell；单请求传 > 2 MiB `filter.output_data` | `rpc/src/server.rs:119-129,165`（Axum 2 MiB `DefaultBodyLimit` / TCP 2 MiB `LinesCodec`） | 响应体 > 10 MiB 正常 HTTP 200 返回（证明 Axum 仅限请求体）；请求体 > 2 MiB 触发 HTTP `413` / TCP 断连 | - [x] `test_cases/indexer_v2/test_indexer_scale_and_limits.py::test_idx_sc_06_large_http_response_over_10mib_and_2mib_request_limits` → `_assert_sc06_backend_io_limits` |
| **`IDX-SC-07`** | **RocksDB `Indexer` 深度裁剪常量边界（`keep_num=100, prune_interval=1_000`）** | 批量空块（L2 专项） | `util/indexer/src/service.rs:136-140`、`indexer.rs:753-810` | 在高度到达 `1_000` 触发 `prune()` 后，早于 `tip - 101` 的 `ConsumedOutPoint`/`Header`/`TxHash` 被裁剪（常规 live cell 查询不受影响，超 100 块深度回滚受架构限制）；`RichIndexer` 永不裁剪 | - [x] `test_cases/indexer_v2/test_indexer_scale_and_limits.py::test_idx_sc_07_rocksdb_prune_window_1000_blocks_vs_rich_indexer` → `_assert_sc07_post_prune_parity` |
| **`IDX-SC-08`** | **`RichIndexer` `i64::MAX`（`0x7fffffffffffffff`）范围界钳制对照** | 常规轻节点 | `util/rich-indexer/src/indexer_handle/async_indexer_handle/mod.rs:301-331` | 传入 `["0x0", "0xffffffffffffffff"]` 两后端正常命中常规 Cell；传入 `["0x7fffffffffffffff", "0x8000000000000000"]`（两后端均为空但 RichIndexer 被钳制为 `[i64::MAX, i64::MAX)`）；传入 `["0x8000000000000000", "0xffffffffffffffff"]` 均安全返空不报 SQL 溢出 | - [x] `test_cases/indexer_v2/test_indexer_scale_and_limits.py::test_idx_sc_08_rich_indexer_i64_max_range_clamping_parity` → `_assert_sc08_full_range_hits` |
| **`IDX-SC-09`** | **`index_tx_pool = true` 批量 `100` 笔 pending tx `dead_cells` SQL `NOT IN` 压力** | `send_transaction` 批量提交 100 笔独立 UTXO 消费交易 | `get_cells.rs:110-135`、`get_cells_capacity.rs:74-102`（动态生成 `NOT IN (($k, idx), ...)`） | 100 笔 pending tx 在 `RichIndexer` 与 `Indexer` 均正常隐藏对应 100 个输入 Cell 且无 SQL 绑定参数错、容量精确扣减 | - [x] `test_cases/indexer_v2/test_indexer_scale_and_limits.py::test_idx_sc_09_index_tx_pool_100_pending_txs_dead_cells_stress` → `_assert_sc09_pending_overlay_state` |
| **`IDX-SC-10`** | **混合 Batch 请求与 `rpc_batch_limit` 边界** | HTTP/WS/TCP JSON-RPC Batch | `rpc/src/server.rs:240-262` | 同批混合 4 个合法接口 + 1 个 `-32602` + 1 个 `-1200` 按请求序逐一返回互不干扰；`calls.len() == rpc_batch_limit` 成功、`+1` 返 `-32602` | - [x] `test_cases/indexer_v2/test_indexer_scale_and_limits.py::test_idx_sc_10_mixed_batch_requests_and_rpc_batch_limit` `[indexer]` `[rich_indexer]` → `_assert_mixed_batch_responses` + `isinstance(exact_json, list) and len(exact_json) == RPC_BATCH_LIMIT` + `assert_jsonrpc_error(-32602)` |

---

### 4.2 跨状态转换、Reorg、`truncate`、持久性、并发与多传输层测试点（`IDX-ST-*`）

> 共 **14 个原子测试点**（`IDX-ST-01` ~ `IDX-ST-14`）。

| 原子测试点 ID | 场景分类 | 操作序列与观测点 | 精确预期与挂钩不变量 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| **`IDX-ST-01`** | 同步追平与实时事件驱动 | 从高度 0 起逐块出块并提交创建/花费交易，观测 `get_indexer_tip` 经 `watch_new_block` 自动推进 | 追平后 `get_indexer_tip` == `get_tip_header`，新产出 Cell 立即可见、已花费 Cell 立即消失、交易历史实时追加（`INV-IDX-01..04`） | - [x] `test_cases/indexer_v2/test_indexer_reorg_and_lifecycle.py::test_sync_catchup_and_realtime_watch_new_block` `[indexer]` `[rich_indexer]` → `asserter.assert_inv_idx_01_tip` |
| **`IDX-ST-02`** | **双节点受控 Reorg 全回滚一致性（双后端对称）** | 同步至公共祖先 → 断连 → 旧分叉花费历史 Cell `X` 产生 `Y`、同块链式花费、并新增与历史 Cell 共享 `type_script` 的 Cell（回归 #1f4a9a）→ 竞争节点挖更长链（消费辅助输入阻塞旧 tx 并产出 `W`）→ 重连重组 | 两后端（RocksDB + RichIndexer）均完整回滚：`X` 恢复为 live、`Y` 与旧 tx 彻底消失（零幽灵 Cell）、历史共享 `type_script` 仍保留在 `script` 表可查、`W` 正常收录，且可继续花费恢复的 `X`（`INV-IDX-01..04`, `INV-IDX-07`） | - [x] `test_cases/indexer_v2/test_indexer_reorg_and_lifecycle.py::test_dual_node_controlled_reorg_full_rollback_and_shared_type` `[indexer]` `[rich_indexer]` → `tgt_rpc.get_live_cell('0x0', spend_x_hash)['status'] == 'live'` |
| **`IDX-ST-03`** | **过滤块连续回滚 + 混合过滤/正常块双序回滚（PR #5300 双后端对称）** | 配置 `block_filter` 排除指定分叉高度，分别测：① 单过滤块回滚；② 连续 3 过滤块回滚；③ `[indexed, filtered]` 与 `[filtered, indexed]` 双序回滚，再继续花费 `X` | 两后端空交易列表回滚均不崩溃、不中断，`X` 恢复且可再花费（`INV-IDX-07`） | - [x] `test_cases/indexer_v2/test_indexer_reorg_and_lifecycle.py::test_filtered_blocks_single_consecutive_and_mixed_rollback` `[indexer]` `[rich_indexer]` → `_assert_filtered_indexed_state` |
| **`IDX-ST-04`** | **`truncate` 滞留幽灵态与超越旧高后自动回滚闭环（`FIND-IDX-09`）** | 主链 `H=15`（索引器追平至 `15`，含 `11..15` 产出的 Cell `U`）→ 调用 `truncate(hash_10)` 回退主链至 `10` → 观测状态 → 重新挖新链 `11..15` 观测 → 再挖至 **`16`（`old_tip + 1`）** 观测 | ① 截断后（主链 `10` 及新链 `11..15`）：两后端 `get_indexer_tip` **停滞于旧 `15`**，`U` 仍作为幽灵 Cell 出现（锁定 `indexer-sync/src/lib.rs:150-182` 现状）；<br>② 新链达到 **`16`** 时触发 `parent_hash != tip_hash` 级联回滚 `15 -> 10` 并追加新 `11..16`，`U` 彻底清除，恢复 `INV-IDX-01..04`！ | - [x] `test_cases/indexer_v2/test_indexer_reorg_and_lifecycle.py::test_truncate_stalls_with_ghost_cells_then_heals_after_old_tip_plus_one` `[indexer]` `[rich_indexer]` → `rpc.get_tip_header()['hash'] == fix.hash_10` |
| **`IDX-ST-05`** | **翻页中途花费游标 Cell 跳项对比（`FIND-IDX-10`）** | 准备 4 个同脚本 live cell `[C1, C2, C3, C4]` → `get_cells(asc, limit=2)` 得 `[C1, C2]` 与 `cursor_2` → 花费 `C2` 并出块追平 → 带 `cursor_2` 查第 2 页 | **RocksDB `Indexer`**：因 `From(key_C2, Forward).skip(1)` 落在 `C3` 后跳 1 项，**静默丢掉 `C3` 仅返回 `[C4]`**；<br>**`RichIndexer`**：`WHERE output.id > id_C2` 完整返回 **`[C3, C4]`**！ | - [x] `test_cases/indexer_v2/test_indexer_pagination_and_cursor.py::test_idx_st_05_mid_pagination_spend_cursor_cell_skip_divergence` → `_assert_find_idx_10_page2_divergence` |
| **`IDX-ST-06`** | 翻页中途发生 Reorg 游标行为 | 在旧分叉取得第 1 页 `last_cursor`（指向旧分叉 Cell），触发 Reorg 切至新链后带旧游标请求第 2 页 | 两后端均安全返回 HTTP 200（无 `-1`/`-1200` 崩溃），且返回结果严格仅含当前新主链真实存在的 Cell（无已回滚幽灵 Cell） | - [x] `test_cases/indexer_v2/test_indexer_reorg_and_lifecycle.py::test_mid_pagination_reorg_old_cursor_returns_only_canonical_cells` `[indexer]` `[rich_indexer]` → `assert_cells_page_schema` |
| **`IDX-ST-07`** | 优雅重启（`SIGTERM`）持久性与增量续同步（双后端对称） | 完成普通交易 + Reorg 后抓取全量 4 接口快照 → `SIGTERM` 优雅停机重启（不删数据）→ 立即对比快照 → 再提交新交易出块 | 重启前后全量快照 100% 逐字节相等（`INV-IDX-07`），重启后可继续增量索引新块与花费操作 | - [x] `test_cases/indexer_v2/test_indexer_reorg_and_lifecycle.py::test_graceful_sigterm_restart_preserves_reorg_state_and_incremental_sync` `[indexer]` `[rich_indexer]` → `asserter.assert_inv_idx_07_recovery_matches_oracle` |
| **`IDX-ST-08`** | `SIGKILL` 异常强杀恢复一致性（双后端） | 持续出块同步期间发送 `SIGKILL` 强杀进程 → 重启节点并等待追平 | RocksDB WAL 与 SQLite 事务原子性保证库不损坏，重启追平后与独立链扫描 Oracle 100% 一致（`INV-IDX-01..04`, `INV-IDX-07`） | - [x] `test_cases/indexer_v2/test_indexer_reorg_and_lifecycle.py::test_sigkill_crash_recovery_consistency` `[indexer]` `[rich_indexer]` → `asserter.assert_inv_idx_07_recovery_matches_oracle` |
| **`IDX-ST-09`** | `ckb reset-data --indexer` / `--rich-indexer` 清库重建 | 停机执行 `ckb reset-data --indexer --force`（或 `--rich-indexer --force`）确认目标索引目录已清空且主链 `data/db` 完好 → 重启节点追平 | 索引器自动从创世块全量重索引至当前主链 tip，重建后 4 接口全视图与清库前 100% 一致（`INV-IDX-07`） | - [x] `test_cases/indexer_v2/test_indexer_reorg_and_lifecycle.py::test_reset_data_wipes_indexer_only_and_rebuilds_from_genesis` `[indexer]` `[rich_indexer]` → `IndexerAsserter(rpc, backend=backend).assert_inv_idx_07_recovery_matches_oracle` |
| **`IDX-ST-10`** | **`index_tx_pool = true` 完整 Overlay 生命周期** | 启用 `index_tx_pool=true`（双后端）：① 提交 pending tx 消费 live cell `C` → 查 `get_cells`/`get_cells_capacity`（含附加 `filter.output_data` 回归 #13c96b0）与 `get_transactions`；② 分支 A：打包上链；③ 分支 B：双花/RBF 拒绝触发 `reject_transaction` | ① `C` 立即从 `get_cells`/`get_cells_capacity` 隐藏，pending tx 不进 `get_transactions`，其新输出不进 `get_cells`；<br>② 打包上链后 `C` 持久化已消费、新输出立即可见；<br>③ 交易被拒绝后 `C` 立即恢复可见且容量恢复（`INV-IDX-04`） | - [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_index_tx_pool_full_overlay_lifecycle` `[indexer]` `[rich_indexer]` → `_out_point_dict(setup.cells['c_commit']) not in _cell_out_points(rpc, tracked_key)` |
| **`IDX-ST-11`** | **`index_tx_pool = true` 下 `remove_transaction` / `clear_tx_pool` 脏隐藏哨兵（`FIND-IDX-11`）** | 启用 `index_tx_pool=true`（双后端）：提交 pending tx 消费 `C` → 确认 `C` 被隐藏 → 调用 `remove_transaction`（或 `clear_tx_pool`）→ 查 `get_live_cell(C)` vs `get_cells`/`get_cells_capacity` → 重启节点再查 | 锁定 `util/indexer-sync/src/pool.rs:116-136` 缺陷：`remove_transaction`/`clear_tx_pool` 不触发 `reject_transaction`，`get_live_cell(C)` 为 `"live"` 但 **`C` 在 `get_cells`/`get_cells_capacity` 持续被误隐藏**，直至重启清空内存 `dead_cells` 后恢复！ | - [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_index_tx_pool_remove_and_clear_stale_hiding_sentinel` `[indexer]` `[rich_indexer]` → `rpc.get_live_cell_with_include_tx_pool(hex(cell_remove.index), cell_remove.tx_hash, True, True)['status'] == 'live'` |
| **`IDX-ST-12`** | 并发读写快照隔离与抗竞态（双后端） | 后台线程持续出块+消费 Cell，同时 8 个并发读线程循环调用 4 个索引器 RPC | 全程零 `-1`/`-1200` 错误（验证 SQLite 10 连接池无 `database is locked`）；单次 `get_cells_capacity` 内部事务保证 `capacity` 与 `(block_hash, block_number)` 一致无撕裂 | - [x] `test_cases/indexer_v2/test_indexer_pagination_and_cursor.py::test_idx_st_12_concurrent_read_write_snapshot_isolation` → `not writer_errors` + `_assert_concurrent_backend_metrics` |
| **`IDX-ST-13`** | HTTP / WebSocket / TCP 多传输层一致性 | 启用 `ws_listen_address` 与 `tcp_listen_address`，对 4 接口合法与非法（`-32602`/`-1200`）请求分别经 HTTP/WS/TCP 发送（双后端） | 三种传输层返回的 `result` 与 `error.{code, message, data}` 100% 逐字段相等 | - [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_multi_transport_http_ws_tcp_parity` `[indexer]` `[rich_indexer]` → `_assert_transport_result_parity` |
| **`IDX-ST-14`** | **双后端同链镜像对账（`INV-IDX-05`）** | 互联双节点（Node A `--indexer`，Node B `--rich-indexer` SQLite）同步全量黄金样本至同 tip，执行全套兼容查询与显式分歧查询 | 共同语义区：Live Cell 集合、交易历史多重集、非零容量与 tip 100% 相等；显式分歧区：精确符合表 3.1 全部差异条目 | - [x] `test_cases/indexer_v2/test_indexer_filters_and_parity.py::test_idx_st_14_dual_backend_mirror_reconciliation` → `_assert_mirror_compatible_queries` |

---

### 4.3 `ckb.toml` / CLI 配置项联动矩阵（`IDX-CFG-*`）

> 共 **16 个原子测试点**（`IDX-CFG-01` ~ `IDX-CFG-16`），完整覆盖 `[indexer_v2]`（11 项）、`[indexer_v2.rich_indexer]`（7 项）、遗留 `[indexer]`、`rpc.modules`、`rpc.enable_deprecated_rpc` 及 CLI 启动旗标（Layer 1 挂钩点）。

| 原子测试点 ID | 配置项 / CLI 入口 | 源码位置与默认值 | 测试档位（正常 / 临界 / 非法） | 预期行为与 Layer 1 挂钩 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| **`IDX-CFG-01`** | `rpc.modules` (`"Indexer"` / `"RichIndexer"`) | `configs/rpc.rs:19-20`；`service_builder.rs:203-250`（默认均关闭） | ① 默认不启（无 CLI 旗标）；② 仅在 `rpc.modules` 加 `"Indexer"`；③ 仅在 `rpc.modules` 加 `"RichIndexer"` | ① **调用 4 接口均返 `-32601 Method not found`（非 `-4`！`FIND-IDX-12`）**，且磁盘仍生成 `data/indexer/secondary_path`；②③ 无需 CLI 旗标即可独立工作 | - [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_disabled_indexer_modules_return_32601_and_create_secondary_db` → `assert_jsonrpc_error(-32601)` + `secondary_path.exists()`<br>- [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_rpc_modules_enables_indexer_without_cli_flags` `[indexer]` `[rich_indexer]` → `expected_mod in modules` + `_assert_all_four_methods_valid` |
| **`IDX-CFG-02`** | CLI `--indexer` / `--rich-indexer` 与互斥冲突 | `util/launcher/src/lib.rs:249-270` | ① 仅 `--indexer`；② 仅 `--rich-indexer`；③ 4 种双开组合（`toml` 双开 / CLI 双传 / `toml Indexer + CLI --rich-indexer` / `toml RichIndexer + CLI --indexer`） | ①② 正常注入对应模块；③ 全部 4 种冲突组合均拒绝启动，stderr 含 `"Config Error: indexer and rich-indexer cannot be both set"` 且非零退出（`ExitCode::Config`） | - [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_cli_flags_enable_indexer_without_rpc_modules` `[indexer]` `[rich_indexer]` → `'Indexer' not in modules and 'RichIndexer' not in modules` + `_assert_all_four_methods_valid`<br>- [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_cli_and_toml_mutual_exclusion_rejects_startup` `[toml_both-toml_mods0-cli_args0]` `[cli_both-toml_mods1-cli_args1]` `[toml_indexer_cli_rich-toml_mods2-cli_args2]` `[toml_rich_cli_indexer-toml_mods3-cli_args3]` → `_run_ckb_expect_startup_failure` |
| **`IDX-CFG-03`** | `indexer_v2.request_limit` | `configs/indexer.rs:40`（`Option<usize>`，默认 `None` → `usize::MAX`） | ① 省略（允许 `limit="0xffffffff"`）；② 设为 `10`（`10` 通、`11` 报 `-1200`）；③ 设为 `0`（`limit="0x1"` 也报 `-1200`）；④ 非法负数 `-1` 拒启动 | 两后端 `get_cells` 与 `get_transactions` 严格一致受控（注：真实键名为 `request_limit`，非历史误传的 `search_limit`） | - [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_request_limit_omitted_allows_u32_max` `[indexer]` `[rich_indexer]` → `page['objects']`<br>- [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_request_limit_ten_exact_boundary_on_both_backends` `[indexer]` `[rich_indexer]` → `len(page['objects']) == ok_limit` + `assert_jsonrpc_error(-1200)`<br>- [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_request_limit_zero_rejects_limit_one` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_error(-1200)`<br>- [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_request_limit_negative_rejects_startup` → `_run_ckb_expect_startup_failure` |
| **`IDX-CFG-04`** | `indexer_v2.timeout_limit` | `configs/indexer.rs:43`（`Option<u64>`，Indexer 默认 `10s`；RichIndexer 忽略） | ① RocksDB `Indexer` 设为 `0`（`Duration::ZERO`，`elapsed() > 0` 必超时）；② `RichIndexer` 设为 `0` 对照；③ 非法字符串拒启动 | ① RocksDB `get_cells`/`get_transactions`/`get_cells_capacity` 均立返 **`-1200`** `"Indexer request timeout"`（`indexer/service.rs:56,374,575,678,839`）；② **`RichIndexer` 完全忽略此项，仍正常返回 `200 OK`（`FIND-IDX-13`）** | - [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_timeout_limit_zero_dual_backend_divergence` `[indexer]` → `assert_jsonrpc_error(-1200)`<br>- [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_timeout_limit_zero_dual_backend_divergence` `[rich_indexer]` → `result is not None`<br>- [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_timeout_limit_invalid_string_rejects_startup` → `_run_ckb_expect_startup_failure` |
| **`IDX-CFG-05`** | `indexer_v2.poll_interval` | `configs/indexer.rs:19,49-51`（`u64`，默认 `2` 秒） | ① `poll_interval = 1`；② `poll_interval = 3600`（验证新块由 `watch_new_block` 实时触发不盲等 1 小时）；③ 非法负值拒启动 | `watch_new_block` 在大 `poll_interval` 下依然秒级追平；负值反序列化报错退出 | - [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_poll_interval_and_realtime_watch_new_block` `[1-indexer]` `[1-rich_indexer]` `[3600-indexer]` `[3600-rich_indexer]` → `assert_indexer_tip_synced`<br>- [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_poll_interval_negative_rejects_startup` → `_run_ckb_expect_startup_failure` |
| **`IDX-CFG-06`** | `indexer_v2.index_tx_pool` | `configs/indexer.rs:22`（`bool`，默认 `false`） | `false` vs `true` 对照；启动追平门控 `node_tip - indexer_tip <= 10`（`indexer-sync/src/lib.rs:38,289`） | `false` 时池内已消费 Cell 仍可见；`true` 时隐藏；且启动追平进入 10 块窗口后开始监听交易池事件 | - [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_index_tx_pool_false_vs_true_and_startup_catchup_gate` `[indexer]` `[rich_indexer]` → `_verify_index_tx_pool_disabled` |
| **`IDX-CFG-07`** | `indexer_v2.block_filter` | `configs/indexer.rs:25`（`Option<String>`，Rhai 表达式，默认 `None`） | ① 合法 Rhai（如过滤偶数块或指定块高）；② 非法 Rhai 语法（如 `"block.header.."`）；③ 运行期类型错（如返回整数非 bool） | ① 不匹配块仅落空头表（推进 `get_indexer_tip`），其交易/Cell 不入索引（双后端一致）；② 非法语法启动 panic 退出；③ 运行期求值错触发同步线程 panic | - [x] `test_cases/indexer_v2/test_indexer_filters_and_db_config.py::test_block_filter_valid_rhai_both_backends` `[indexer]` `[rich_indexer]` → `_assert_block_filter_odd_even_views`<br>- [x] `test_cases/indexer_v2/test_indexer_filters_and_db_config.py::test_block_filter_invalid_syntax_and_runtime_type_error` `[indexer]` `[rich_indexer]` → `rpc.get_indexer_tip() is None` |
| **`IDX-CFG-08`** | `indexer_v2.cell_filter` | `configs/indexer.rs:28`（`Option<String>`，Rhai 表达式，默认 `None`） | ① 合法 Rhai（按 `output.type?.args` / `output_data` / `output.capacity` 过滤，覆盖混合输入回归 PR #5245）；② **缺陷哨兵（`FIND-IDX-13`）**：`cell_filter = "output.type == ()"` 消费无 `type` 的已索引 Cell；③ 非法语法拒启动 | ① 仅索引匹配 Cell，混合未索引+已索引输入不阻断后续输入标记 spent；② **锁定 RichIndexer `insert.rs:636` 缺陷**：被消费的无 `type` Cell 误构 `Some(Script::default())` 导致 `output.type == ()` 在 input 侧为 `false`、漏记 `input` 交易历史（RocksDB 正常）！ | - [x] `test_cases/indexer_v2/test_indexer_filters_and_db_config.py::test_cell_filter_valid_rhai_mixed_inputs_and_invalid_syntax` `[indexer]` `[rich_indexer]` → `cap_resp is not None and int(cap_resp['capacity'], 16) == 750 * _CKB`<br>- [x] `test_cases/indexer_v2/test_indexer_filters_and_db_config.py::test_cell_filter_find_idx_13_typeless_input_sentinel` `[indexer]` → `cells_after['objects'] == []` + `observed == [(create_hash, 'output', '0x0'), (spend_hash, 'input', '0x0')]`<br>- [x] `test_cases/indexer_v2/test_indexer_filters_and_db_config.py::test_cell_filter_find_idx_13_typeless_input_sentinel` `[rich_indexer]` → `cells_after['objects'] == []` + `observed == [(create_hash, 'output', '0x0')]` |
| **`IDX-CFG-09`** | `indexer_v2.init_tip_hash` | `configs/indexer.rs:37`（`Option<H256>`，默认 `None`） | ① 全新索引库设为块 `H=5` 的哈希；② 已有索引 tip `= 10 > 5` 时重启配置 `init_tip_hash = hash(5)`；③ 非法非 H256 拒启动 | ① 跳过 `0..=5` 直接从块 `6` 起索引（`0..=5` 的 Cell 不可见，`get_indexer_tip` 追平至主链 tip）；② 已有更高 tip 时忽略该配置不回退（`indexer-sync/src/lib.rs:111-116`） | - [x] `test_cases/indexer_v2/test_indexer_filters_and_db_config.py::test_init_tip_hash_fresh_jump_and_existing_higher_tip_ignored` `[indexer]` `[rich_indexer]` → `assert_cells_page_schema(rpc.get_cells(before_key, 'asc', '0x64', None), backend=backend)['objects'] == []`<br>- [x] `test_cases/indexer_v2/test_indexer_filters_and_db_config.py::test_init_tip_hash_invalid_format_rejected` `[not_a_hash]` `[0x1234]` `[aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa]` → `_run_ckb_expect_startup_failure` |
| **`IDX-CFG-10`** | `indexer_v2.store` 与 `indexer_v2.secondary_path` | `configs/indexer.rs:13,16,84-107`（默认 `data_dir/indexer/{store,secondary_path}`） | 自定义相对路径与自定义绝对路径（双目录隔离）；重启验证持久化 | 索引数据精确落盘于自定义目录（默认目录不产生 RocksDB 文件），重启后完整保留数据 | - [x] `test_cases/indexer_v2/test_indexer_filters_and_db_config.py::test_custom_store_and_secondary_path_isolation_and_restart` `[relative]` `[absolute]` → `_assert_custom_rocksdb_dirs` |
| **`IDX-CFG-11`** | `indexer_v2.db_background_jobs` 与 `db_keep_log_file_num` | `configs/indexer.rs:31,34`（`Option<NonZeroUsize>`；默认 `6` 与 `1`） | ① 合法正整数 `2`、`2`；② 非法 `0`（`NonZeroUsize` 拒绝零） | 正整数正常启动并在 RocksDB 生效；`0` 在配置反序列化即失败拒启动 | - [x] `test_cases/indexer_v2/test_indexer_filters_and_db_config.py::test_rocksdb_background_jobs_and_keep_log_file_num` → `asserter.assert_inv_idx_07_recovery_matches_oracle` |
| **`IDX-CFG-12`** | `indexer_v2.rich_indexer.db_type = "sqlite"` 与 `store` | `configs/rich_indexer.rs:29-36`（默认 `"sqlite"`、`data_dir/indexer/sqlite/sqlite.db`） | ① 自定义 SQLite 文件路径（含不存在的嵌套父目录）；② 非法 `db_type = "mysql"` / `"SQLite"`（大小写敏感） | ① 自动 `create_dir_all` 并建 `.db` 文件，重启持久化完好；② 非法 `db_type` 拒启动 | - [x] `test_cases/indexer_v2/test_indexer_filters_and_db_config.py::test_rich_indexer_sqlite_custom_nested_path_and_invalid_db_type` → `IndexerAsserter(rpc, backend='rich_indexer').assert_inv_idx_07_recovery_matches_oracle` |
| **`IDX-CFG-13`** | `indexer_v2.rich_indexer` PostgreSQL 参数组（`db_type/db_name/db_host/db_port/db_user/db_password`） | `configs/rich_indexer.rs:32-86`（**代码默认 `db_port = 8532`**，注释为 `5432`！） | ① 不可达 `db_host`/`db_port` 负向启动失败；② 有外部 PG 环境时（按 env 启用）：自动建库/迁移、与 SQLite 语义等价及 `LIKE` 转义（`%`/`\`/`_`） | ① 不可达 PG 连接失败启动 panic 退出；② PG 模式下 `get_indexer_tip`/`get_cells`/`get_transactions`/`get_cells_capacity`（含 `partial` `LIKE` 转义）与 SQLite 100% 语义一致；锁定默认端口 `8532` 偏差 | - [x] `test_cases/indexer_v2/test_indexer_filters_and_db_config.py::test_rich_indexer_postgres_default_port_8532_sentinel` → `_run_ckb_expect_startup_failure`<br>- [x] `test_cases/indexer_v2/test_indexer_filters_and_db_config.py::test_rich_indexer_postgres_config_matrix_and_optional_live` → `_run_ckb_expect_startup_failure` |
| **`IDX-CFG-14`** | 遗留 `[indexer]` 占位 Section | `util/app-config/src/legacy/mod.rs:47,116`（解析为 `Option<serde_json::Value>` 后丢弃） | 在 `ckb.toml` 写入旧版 `[indexer]` 任意键值并同时配置 `[indexer_v2]` | 节点兼容启动不报错，旧 `[indexer]` 内容完全被忽略，实际行为 100% 遵循 `[indexer_v2]` | - [x] `test_cases/indexer_v2/test_indexer_filters_and_db_config.py::test_legacy_indexer_section_ignored_in_favor_of_indexer_v2` `[indexer]` `[rich_indexer]` → `assert_jsonrpc_error(-1200)` |
| **`IDX-CFG-15`** | `rpc.enable_deprecated_rpc` 无关性 | `rpc/src/service_builder.rs:25,272-286` | `enable_deprecated_rpc = false` vs `true` 调 8 接口 | 8 接口均无 `"deprecated."` 前缀，两档均正常返回不报 `-2` | - [x] `test_cases/indexer_v2/test_indexer_runtime_config_and_pool.py::test_enable_deprecated_rpc_does_not_affect_indexer_methods` `[false-indexer]` `[false-rich_indexer]` `[true-indexer]` `[true-rich_indexer]` → `cfg['rpc']['enable_deprecated_rpc'] is (enable_deprecated == 'true')` + `_assert_all_four_methods_valid` |
| **`IDX-CFG-16`** | `[indexer_v2]` 与 `[indexer_v2.rich_indexer]` 未知配置键宽容（含历史 `search_limit` 纠偏） | `configs/indexer.rs:9`、`configs/rich_indexer.rs:28`（均**无 `#[serde(deny_unknown_fields)]`**） | 在 `[indexer_v2]` 写入 `search_limit = 5` 与 `unknown_foo = 1`（不写 `request_limit`） | 节点正常启动静默忽略未知键；调用 `get_cells(limit="0xa")` **成功返回（证明 `search_limit` 无效，真配置为 `request_limit`！）** | - [x] `test_cases/indexer_v2/test_indexer_filters_and_db_config.py::test_unknown_config_keys_and_ineffective_search_limit` `[indexer]` `[rich_indexer]` → `assert_cells_page_schema` |

---

## 5. `ckb-py-integration-test` 存量覆盖审计（Gap Analysis）

### 5.1 存量文件全量盘点（区分「实质性语义断言」vs「工具/辅助调用」）

在目标基线 `64c34a248d2e5559f2cd06260df44e1ee9725efb`（及已合入 `rewrite/blackbox-v2` 的 `test_cases/tx_pool_v2/`）中，全仓涉及 `get_indexer_tip` / `get_cells` / `get_transactions` / `get_cells_capacity` 或 `rich_indexer` 的 15 个文件分类盘点如下：

| 类别 | 文件路径 | 涉及接口 / 后端 | 夹具与开销 | 存量测试实质内容与已知缺陷 |
| --- | --- | --- | --- | --- |
| **实质断言（9）** | `test_cases/rpc/test_get_cells.py` | `get_cells`（Indexer + RichIndexer） | **`node_fixture.py:get_cluster_indexer`（2 节点 / 1,100 块，~60-90s）** | 测 `output_data_filter_mode`（`prefix`/`exact`/`partial`）与 `script_search_mode`（`prefix`/`exact` + Indexer `partial` 拒收）；**缺陷**：L93-102 用 `try/except` 无 `pytest.fail`，仅断言第 0 项 `output_data` |
| | `test_cases/rpc/test_get_cells_capacity.py` | `get_cells_capacity`（Indexer + RichIndexer） | **同上（2 节点 / 1,100 块）** | 测 `output_data_filter_mode`（3 模式）与 Indexer `partial` 拒收；**缺陷**：L314-336 `try/except` 无 `pytest.fail`，未测 0 匹配差异、闭区间 Bug 及其他 5 个 filter |
| | `test_cases/rpc/test_get_transactions.py` | `get_transactions`（Indexer + RichIndexer） | **同上（2 节点 / 1,100 块）** | 测 `script_search_mode`（`prefix`/`exact`/`partial`）与 Indexer 拒绝 `filter.output_data`；**缺陷**：L92-101 `try/except` 无 `pytest.fail`；L176-200 `get_transactions_with_output_data_byRichIndexer` 为死代码从未调用；未测 `group_by_transaction` 与分页 |
| | `test_cases/rpc/test_rich_indexer_prefix_boundary.py` | `get_cells`（RichIndexer） | **同上（2 节点 / 1,100 块）** | PR #5166 回归：测 `0x00aa` 前导零与 `0xffff` 溢出前缀上界；未测残留 `0xffffff` 与空前缀 `0x` 漏查 |
| | `test_cases/rpc/test_rich_indexer_mixed_inputs.py` | `get_cells` + `cell_filter`（RichIndexer） | 2 节点 / 100 块（独立 `setup_class`） | PR #5245 回归：测 `cell_filter` 下混合未索引+已索引输入（首部与中部）；仅覆盖 RichIndexer |
| | `test_cases/rpc/test_rich_indexer_rollback.py` | 4 接口全套 + `block_filter` + Reorg + 重启（RichIndexer SQLite/PG） | 2 节点 / 33 块轻夹具（每用例隔离临时目录，高质量！） | PR #5300 回归：6 条参数化用例覆盖单/3 过滤块、正常消费回滚、正反混合回滚、恢复再花费、重启持久化，含 SQLite/PG 双后端；**仅限 RichIndexer，未覆 RocksDB Indexer** |
| | `test_cases/rpc/test_rich_indexer_state_regressions.py` | `get_cells` / `get_cells_capacity` / `get_indexer_tip` + `index_tx_pool`（RichIndexer） | 2 节点 / 30 块 | 回归 commit `1f4a9a`（Reorg 保留共享 `type_script`）与 `13c96b0`（`index_tx_pool` + `filter.output_data` SQL 绑定顺序）；仅限 RichIndexer |
| | `test_cases/config/test_request_limit.py` | `get_cells` + `indexer_v2.request_limit`（Indexer） | 1 节点 / 100 块 | 测 `request_limit=10` 下 `0xff` 拒收与 `0xa` 成功；仅测 Indexer `get_cells`，未测 `11`、`0`、`get_transactions` 与 RichIndexer |
| | `test_cases/ckb_cli/test_ckbcli_rpc_114.py` | 4 接口（经 `ckb-cli` 间接调 Indexer） | 1 节点 | 测 `ckb-cli` 包装下的基本 `lock`/`type`/对偶脚本/`output_data`/`get_transactions`/`get_cells_capacity`，属 CLI 兼容烟测 |
| **工具/辅助调用（6）** | `test_cases/tx_pool_v2/conftest.py`、`test_cases/framework/test_miner.py`、`test_cases/light_client/test_light_sync.py`、`test_cases/soft_fork/test_mainnet_soft_fork_with_ckb_light_client.py`、`test_cases/poc/test_dao_low_byte_header_dep_index.py`、`test_cases/v209/test_683_ckb_cli_tui.py` | 仅作追平等待或查余额辅助 | — | 不构成域 3 接口契约覆盖 |

### 5.2 逐项 Gap Analysis 映射表（104 / 104 全覆盖盘点）

| 分类 | 测试点 ID | 覆盖状态 | 存量位置（文件与用例） | 差距说明 |
| --- | --- | --- | --- | --- |
| **入参**（32） | `IDX-IN-01` ~ `IDX-IN-11` | **未覆盖** | 无 | 完全缺失协议帧、宏层三路径（0 参/1 参/3+1 参多余位置参宽容）、`Script` `deny_unknown_fields` vs `SearchKey` 宽容、`H256`/`ScriptHashType`/`JsonBytes`（`65535B`）全类型边界 |
| | `IDX-IN-12` | **部分覆盖** | `test_get_cells.py:92-102`、`test_get_cells_capacity.py:314-336`、`test_get_transactions.py:82-87` | `try/except` 缺 `pytest.fail` 兜底（不抛错会误绿），且未在 `get_transactions` 断言 Indexer 报 `-1200` |
| | `IDX-IN-13` ~ `IDX-IN-20` | **未覆盖** | 无 | 完全缺失 `with_data`/`group_by_transaction` 非目标接口静默忽略、`filter` 容器与 7 子字段边界（含 `block_range`/`script_len_range`/`capacity_range` 的 `from==to`、`from>to`、`u64::MAX`、NUL 与 SQL 通配符） |
| | `IDX-IN-21` | **部分覆盖** | `test_get_transactions.py:90-101` | 仅测了 `filter.output_data` 且 `try/except` 缺 `pytest.fail`；完全漏测 `script_len_range`/`output_data_len_range`/`output_capacity_range` 在 Indexer 的 `-1200` 拒收与 RichIndexer 支持 |
| | `IDX-IN-22` ~ `IDX-IN-25` | **未覆盖** | 无 | 缺失仅传 `output_data_filter_mode` 不报错、校验顺序优先级哨兵、`order` 与 `limit=0`/`u32::MAX` 边界 |
| | `IDX-IN-26` | **部分覆盖** | `test_request_limit.py:39-74` | 仅测 Indexer `get_cells` 的 `10` 与 `0xff`，漏测精确临界 `11`、`get_transactions` 与 RichIndexer |
| | `IDX-IN-27` ~ `IDX-IN-32` | **未覆盖** | 无 | 完全缺失 `after="0x"` 分歧、截断/超长/伪造游标、换 `order`/换 `search_key`/跨接口错用游标及全链路校验优先级 |
| **出参**（32） | `IDX-OUT-01` | **已覆盖** | `test_rich_indexer_rollback.py`、`test_rich_indexer_state_regressions.py`、`test_ckbcli_rpc_114.py` | 双后端正常同步态 `block_hash`/`block_number` 已覆盖 |
| | `IDX-OUT-02` | **未覆盖** | 无 | 未测空库未同步时 `get_indexer_tip` 返回 `null` |
| | `IDX-OUT-03` | **部分覆盖** | `test_get_cells.py`、`test_rich_indexer_rollback.py` | 缺完整 5 键线编码校验与无 `type` 显式 `null` 断言 |
| | `IDX-OUT-04` | **未覆盖** | 无 | 全仓从未测 `with_data = false` 置 `null` 及与 `filter.output_data*` 正交性 |
| | `IDX-OUT-05` | **部分覆盖** | `test_get_cells.py`、`test_get_transactions.py`、`test_ckbcli_rpc_114.py` | 缺空 `args: "0x"` 全匹配与多长度前缀区分（仅用单长度 `"0x02"`） |
| | `IDX-OUT-06` | **部分覆盖** | `test_get_transactions.py:82-87` | 仅测 RichIndexer `get_transactions` 简单子串，漏测 `get_cells`/`get_cells_capacity` 完整子串、NUL 与 SQL `%`/`\`/`_` |
| | `IDX-OUT-07` | **部分覆盖** | `test_rich_indexer_prefix_boundary.py` | 覆 PR #5166 `0x00aa`/`0xffff`，缺残留缺陷 `0xffffff` 与空前缀 `0x` 漏查 `0xff*32` 哨兵 |
| | `IDX-OUT-08` | **部分覆盖** | `test_ckbcli_rpc_114.py:142-218` | 仅通过 `ckb-cli` 测 Indexer，缺 RichIndexer 与 `type=null` 排除断言 |
| | `IDX-OUT-09` | **未覆盖** | 无 | 全仓从未测 `filter.script_len_range`（`[0, 1)`、`[33, 34)`、`[33+k, 33+k+1)`） |
| | `IDX-OUT-10` | **部分覆盖** | `test_get_cells.py`、`test_get_cells_capacity.py`、`test_ckbcli_rpc_114.py` | 测了常规 hex 三模式，漏测空 `"0x"`、含 `0x00` NUL 与 SQL `%`/`\`/`_` |
| | `IDX-OUT-11` ~ `IDX-OUT-14` | **未覆盖** | 无 | 完全缺失 `output_data_len_range`、`output_capacity_range`、`block_range`、12+ 参数 Pairwise 联动及两后端排序差异对照 |
| | `IDX-OUT-15` | **部分覆盖** | `test_get_transactions.py`、`test_ckbcli_rpc_114.py` | 仅验首个 `block_number`/`tx_hash`，缺 `io_type`/`io_index` 全字段对账 |
| | `IDX-OUT-16` ~ `IDX-OUT-17` | **部分覆盖** | `test_rich_indexer_rollback.py:356-365,638-641,663-717` | 仅在 RichIndexer 覆盖 `grouped=true` 与花费历史，缺 RocksDB Indexer、cellbase 特例与同 tx 多 io |
| | `IDX-OUT-18` ~ `IDX-OUT-20` | **未覆盖** | 无 | 完全缺失 `get_transactions` `filter.script` 精确 vs 前缀分歧、RichIndexer 全 7 filter 过滤 `input`/`output` 及同 tx io 排序差异 |
| | `IDX-OUT-21` | **部分覆盖** | `test_rich_indexer_rollback.py:666-677` | 仅测 RichIndexer `asc` `limit=2`，缺 `desc`、多档 `limit` 与双后端对称遍历 |
| | `IDX-OUT-22` ~ `IDX-OUT-25` | **未覆盖** | 无 | 完全缺失跨页分组完整性、Indexer 过滤空集非空游标 Bug、RichIndexer 空全零游标、RichIndexer ungrouped 死循环 Bug 哨兵 |
| | `IDX-OUT-26` | **已覆盖** | `test_get_cells_capacity.py`、`test_rich_indexer_rollback.py`、`test_ckbcli_rpc_114.py` | 正常响应 3 键与容量值已覆盖 |
| | `IDX-OUT-27` | **部分覆盖** | `test_get_cells_capacity.py`、`test_rich_indexer_rollback.py:720-725` | 仅测少量 cell，缺全 7 filter 组合下与 `get_cells` 全分页求和守恒 |
| | `IDX-OUT-28` | **部分覆盖** | `test_rich_indexer_state_regressions.py:198` | 仅验 RichIndexer 零匹配返 `None`，未对照 RocksDB Indexer 返 `capacity: "0x0"` |
| | `IDX-OUT-29` | **未覆盖** | 无 | 全仓从未发现或测试 RocksDB `get_cells_capacity` `script_len_range` 闭区间 Bug（`FIND-IDX-07`） |
| | `IDX-OUT-30` | **部分覆盖** | `test_rich_indexer_rollback.py:619-627` | 仅在回滚后对照 `get_live_cell`，缺常规创建/花费双后端实时对账 |
| | `IDX-OUT-31` ~ `IDX-OUT-32` | **未覆盖** | 无 | 缺 `> 2^32` 64 位容量累加与空库 `get_cells_capacity` 返 `null` 显式断言 |
| **尺度极值**（10） | `IDX-SC-01` ~ `IDX-SC-10` | **未覆盖** | 无 | 完全缺失 512KB/550KB 大 `outputs_data`、千 output 满块（跨 1000 SQL 批次）、同块链式花费、65535B args `Desc` 漏查、100+ cell 单 tx、2 MiB 请求体、裁剪窗口、`i64::MAX` 钳制、百笔 pool 压力与 Batch 限流 |
| **状态/联动**（14） | `IDX-ST-01` | **已覆盖** | `test_rich_indexer_mixed_inputs.py`、`test_rich_indexer_rollback.py`、`test_rich_indexer_state_regressions.py` | 同步追平与事件驱动在多文件覆盖 |
| | `IDX-ST-02` ~ `IDX-ST-03` | **部分覆盖** | `test_rich_indexer_rollback.py`、`test_rich_indexer_state_regressions.py:98-154` | 仅覆盖 RichIndexer，完全缺失 RocksDB Indexer 对称回滚与同块链式花费回滚 |
| | `IDX-ST-04` ~ `IDX-ST-06` | **未覆盖** | 无 | 完全缺失 `truncate` 滞留幽灵态与超越旧高自动回滚闭环、翻页中途花费游标跳项对比及翻页中途 Reorg |
| | `IDX-ST-07` | **部分覆盖** | `test_rich_indexer_rollback.py:189-212` | 仅覆盖 RichIndexer 优雅重启，缺失 RocksDB Indexer |
| | `IDX-ST-08` ~ `IDX-ST-09` | **未覆盖** | 无 | 完全缺失 `SIGKILL` 强杀恢复与 `ckb reset-data --indexer/--rich-indexer` 清库重建 |
| | `IDX-ST-10` | **部分覆盖** | `test_rich_indexer_state_regressions.py:156-203` | 仅测 RichIndexer pending 隐藏与 SQL 绑定回归，缺打包确认、拒绝恢复与 RocksDB Indexer |
| | `IDX-ST-11` ~ `IDX-ST-14` | **未覆盖** | 无 | 完全缺失 `remove_transaction`/`clear_tx_pool` 脏隐藏哨兵、并发读写隔离、WS/TCP 多传输层一致性与双后端同链镜像对账器 |
| **配置**（16） | `IDX-CFG-01` ~ `IDX-CFG-02` | **未覆盖** | 无 | 缺失禁用模块 `-32601` 验证、`rpc.modules` 独立启停与 4 种互斥冲突拒启动 |
| | `IDX-CFG-03` | **部分覆盖** | `test_request_limit.py` | 仅测 Indexer `request_limit=10`，缺 RichIndexer、`request_limit=0` 与 `get_transactions` |
| | `IDX-CFG-04` ~ `IDX-CFG-06` | **未覆盖** | 无 | 完全缺失 `timeout_limit=0` 两后端差异、`poll_interval` 与 `index_tx_pool` 开关对照 |
| | `IDX-CFG-07` | **部分覆盖** | `test_rich_indexer_rollback.py:302-305` | 仅测 RichIndexer 合法 `block_filter`，缺 Indexer 与非法 Rhai 语法启动失败 |
| | `IDX-CFG-08` | **部分覆盖** | `test_rich_indexer_mixed_inputs.py` | 仅测 RichIndexer 合法 `cell_filter` 混合输入，缺 Indexer 与无 `type` 输入缺陷哨兵（`FIND-IDX-13`） |
| | `IDX-CFG-09` ~ `IDX-CFG-12` | **未覆盖** | 无 | 完全缺失 `init_tip_hash`、自定义 `store`/`secondary_path`、`db_background_jobs`/`db_keep_log_file_num` 与 SQLite 自定义路径/非法 `db_type` |
| | `IDX-CFG-13` | **部分覆盖** | `test_rich_indexer_rollback.py:397-434` | 仅条件覆盖 PG 回滚，缺不可达负向启动、默认端口 `8532` 偏差与 `LIKE` 转义专项 |
| | `IDX-CFG-14` ~ `IDX-CFG-16` | **未覆盖** | 无 | 缺失遗留 `[indexer]` 兼容加载、`enable_deprecated_rpc` 无关性与 `[indexer_v2]` 未知键（`search_limit` 无效）验证 |

**覆盖率统计汇总（共 104 个原子测试点）**：
- **已覆盖**：**3**（2.9%，IN: 0；OUT: 2 [`IDX-OUT-01, 26`]；SC: 0；ST: 1 [`IDX-ST-01`]；CFG: 0）
- **部分覆盖**：**24**（23.1%，IN: 3 [`IDX-IN-12, 21, 26`]；OUT: 13 [`IDX-OUT-03, 05, 06, 07, 08, 10, 15, 16, 17, 21, 27, 28, 30`]；SC: 0；ST: 4 [`IDX-ST-02, 03, 07, 10`]；CFG: 4 [`IDX-CFG-03, 07, 08, 13`]）
- **未覆盖**：**77**（74.0%，IN: 29；OUT: 17；SC: 10；ST: 9；CFG: 12）
- **精确算术核对**：
  - 按状态加总：`3 + 24 + 77 = 104`（`2.9% + 23.1% + 74.0% = 100.0%`）；
  - 按类别加总：IN `32`（`0+3+29`）+ OUT `32`（`2+13+17`）+ SC `10`（`0+0+10`）+ ST `14`（`1+4+9`）+ CFG `16`（`0+4+12`）= **`104`**。

---

### 5.3 `framework/` 现有封装瓶颈分析（仅分析，不改代码）

查阅 `framework/rpc.py:45-46,123-124,168-169,249-250`、`framework/test_node.py:261-303` 与 `framework/light_fixture.py:463-468`：
1. **`framework/rpc.py` 固定位置参数列表**：`get_cells(search_key, order, limit, after)` 与 `get_transactions(...)` 写死 4 元数组，无法测省略第 4 参 `[k, order, limit]`、缺必填参、多余第 5 参或 `Params::Map`；`get_indexer_tip()` 写死 `[]`；`get_cells_capacity(script)` 写死 `[script]`。→ **`3.B` 直接复用阶段 0 底座 `RPCClient.call_raw` / `call_full` 即可彻底解决**。
2. **`framework/light_fixture.py` 写死 `--indexer` 旗标**（`light_fixture.py:464`）：`LightNodeOptions` 尚不支持选择 `indexer_mode ∈ {"indexer", "rich_indexer", "none"}` 与自定义 `[indexer_v2]` 配置注入。→ **`3.B.0` 须在域 3 夹具层提供轻量双节点工厂（支持 `--indexer` / `--rich-indexer` / 无旗标与任意 `[indexer_v2]` TOML 注入）**。
3. **`test_cases/rpc/node_fixture.py:get_cluster_indexer` 重型夹具瓶颈**：每模块独立启动 2 节点并串行预挖 **1,100 块**，被 4 个 Indexer/RichIndexer 文件重复调用（累计 8 节点 / 4,400 块 / ~280–360s）。→ **`3.B` 将其全部迁移至 15 块轻量双节点夹具（提速 > 85%）**。

---

## 6. 去重合并、夹具复用与分级回归方案

### 6.1 存量耗时诊断与域 3 黄金共享夹具挂钩

- 存量 4 个基于 `get_cluster_indexer` 的文件（`test_get_cells.py`、`test_get_cells_capacity.py`、`test_get_transactions.py`、`test_rich_indexer_prefix_boundary.py`）仅查询十余个自定义 Cell，却各自预挖 1,100 块；`test_rich_indexer_mixed_inputs.py` 与 `test_request_limit.py` 亦各自预挖 100 块并硬编码 `time.sleep(3)`。
- 域 3 统一收敛为 **7 个高内聚黄金共享夹具组（`FG-IDX-01` ~ `FG-IDX-07`）**，常规双节点仅预挖 **15 块**（启停+追平 ~8–12s），且 `FG-IDX-01` / `FG-IDX-02` / `FG-IDX-03` **三组共享同一对轻双节点实例（零额外启停）**！

### 6.2 合并后的 7 个高内聚测试场景组（104 / 104 唯一主归属精确映射）

| 夹具组 ID | 夹具拓扑与共享策略 | 主归属原子测试点集合（精确无重叠） | 数量 | 回归级别 |
| --- | --- | --- | :-: | :-: |
| **`FG-IDX-01`** | `GoldenIndexerDualNodeFixture`（1 对互联 15 块轻双节点：Node A `--indexer` + Node B `--rich-indexer`，与 `FG-IDX-02`/`03` 共享） | `IDX-IN-01` ~ `IDX-IN-25`、`IDX-IN-27` ~ `IDX-IN-32` | **31** | **L0 (31)** |
| **`FG-IDX-02`** | 复用 `GoldenIndexerDualNodeFixture` + 黄金 Cell 矩阵（全量 Pairwise 过滤 + 双后端同链对账） | `IDX-OUT-01`、`IDX-OUT-03` ~ `IDX-OUT-20`、`IDX-OUT-26` ~ `IDX-OUT-31`、`IDX-ST-14` | **26** | **L0 (26)** |
| **`FG-IDX-03`** | 复用 `GoldenIndexerDualNodeFixture`（多页遍历、分组完整性、游标缺陷哨兵、游标花费撕裂与并发读） | `IDX-OUT-21` ~ `IDX-OUT-25`、`IDX-ST-05`、`IDX-ST-12` | **7** | **L0 (5) + L1 (2)** |
| **`FG-IDX-04`** | `GoldenIndexerReorgPairFixture`（轻双节点 15 块 Reorg、`truncate` 滞留闭环、冷启空库、重启、`SIGKILL`、`reset-data`） | `IDX-OUT-02`、`IDX-OUT-32`、`IDX-ST-01` ~ `IDX-ST-04`、`IDX-ST-06` ~ `IDX-ST-09` | **10** | **L1 (9) + L2 (1)** |
| **`FG-IDX-05`** | `GoldenIndexerScaleFixture`（轻双节点 15 块：512KB/550KB 大 data、1050 outputs 满块、高 `tx_index`、65535B args、2 MiB、裁剪、`i64::MAX`、百笔池压力、Batch） | `IDX-SC-01` ~ `IDX-SC-10` | **10** | **L1 (7) + L2 (3)** |
| **`FG-IDX-06`** | `IsolatedIndexerRuntimeConfigFixture`（聚合轻量切换：模块禁用/互斥、`request_limit`、`timeout_limit=0`、`poll_interval`、`index_tx_pool` 生命周期与脏隐藏、WS/TCP、`enable_deprecated_rpc`） | `IDX-IN-26`、`IDX-ST-10`、`IDX-ST-11`、`IDX-ST-13`、`IDX-CFG-01` ~ `IDX-CFG-06`、`IDX-CFG-15` | **11** | **L1 (9) + L2 (2)** |
| **`FG-IDX-07`** | `IsolatedIndexerFilterAndDbFixture`（聚合轻量切换：`block_filter`/`cell_filter`/`init_tip_hash`/自定义路径/RocksDB 参数/SQLite 路径/PostgreSQL 条件矩阵/遗留 `[indexer]`/未知键） | `IDX-CFG-07` ~ `IDX-CFG-14`、`IDX-CFG-16` | **9** | **L1 (3) + L2 (6)** |
| **合计** | **共享 1 对 L0 双节点 + 4 类按需轻夹具** | **覆盖全部 104 个 `IDX-*` 原子测试点（0 遗漏、0 重复）** | **104** | **L0 62 / L1 +30 / L2 +12** |

> **算术双向核对**：`31 + 26 + 7 + 10 + 10 + 11 + 9 = 104`；其中 IN `31 + 1 = 32`、OUT `25 + 5 + 2 = 32`、SC `10`、ST `1 + 2 + 8 + 3 = 14`、CFG `7 + 9 = 16`，总计 `32 + 32 + 10 + 14 + 16 = 104`。

### 6.3 L0 / L1 / L2 分级回归方案与成本估算

| 级别 | 触发时机 | 纳入范围 | 增量 / 累计点数（占比） | 节点启停次数 | 预估耗时 |
| --- | --- | --- | :---: | :-: | :-: |
| **L0 Smoke** | 每次 PR 门禁 | `FG-IDX-01` (31) + `FG-IDX-02` (26) + `FG-IDX-03` 只读子集 (5) | **+62 / 62 (59.6%)** | **1 次**（1 对 15 块轻双节点） | **~20–30s** |
| **L1 Core** | 发版 / 主干合并 | L0 + `FG-IDX-03` 余项 (2) + `FG-IDX-04` 核心 (9) + `FG-IDX-05` 核心 (7) + `FG-IDX-06` 核心 (9) + `FG-IDX-07` 过滤与 `init_tip_hash` (3) | **+30 / 92 (88.5%)** | **~8 次轻启停** | **~75–110s** |
| **L2 Full** | Nightly 全量 | L1 + `SIGKILL` (1) + 裁剪/`i64::MAX`/百笔 pool (3) + `poll_interval`/`deprecated` (2) + 路径/DB 参数/PG/遗留/未知键 (6) | **+12 / 104 (100.0%)** | **+5 次轻启停** | **~130–185s** |

---

## 7. 源码与文档差异 / 规格模糊点 / 风险提示

本节逐条沉淀灰盒溯源核实的 **15 项高价值发现（`FIND-IDX-01` ~ `FIND-IDX-15`）**，详细处置台账同步收录于域 3 总图 [`docs/test-design/domains/indexer.md`](../domains/indexer.md) 第 1.2 节：

1. **`FIND-IDX-01`（零匹配 `get_cells_capacity` 语义分裂）**：RocksDB `Indexer` 返回 `{"capacity":"0x0", block_hash, block_number}`（`util/indexer/src/service.rs:841-852`），`RichIndexer` 因 SQL `SUM()` 为 `NULL` 返回 **`null`**（`get_cells_capacity.rs:191-195`）。
2. **`FIND-IDX-02`（RocksDB `get_transactions(grouped=true)` 过滤空集非空游标 Bug）**：`util/indexer/src/service.rs:485` 在 `filter_script` 与 `filter_block_range` 之前更新 `last_key`，导致过滤全为空时仍返非空 `last_cursor`。
3. **`FIND-IDX-03`（`get_transactions` `filter.script` 精确 vs 前缀分歧与 4 过滤拒绝）**：RocksDB `Indexer` 文档（`rpc/src/module/indexer.rs:412`）未标明精确匹配，实际 L507-545 走 `snapshot.get` 精确查键且拒绝 `script_len_range`/`output_data`/`output_data_len_range`/`output_capacity_range`；`RichIndexer` 全部支持且 `filter.script` 为前缀匹配。
4. **`FIND-IDX-04`（RichIndexer `get_transactions(grouped=false)` 分页死循环 Bug）**：`get_transactions.rs:66-93` 计算下一页 `offset` 时重置 `count = 0` 未累加旧 `offset`，单交易含 `> 2 * limit` 个匹配 cell 时第 2 页起陷入死循环；且 SQL 缺次级排序键。
5. **`FIND-IDX-05`（RichIndexer `get_binary_upper_boundary` 残留漏查 Bug）**：`async_indexer_handle/mod.rs:251-270` 空前缀返 `[0xff; 32]` 漏查 `>= [0xff; 32]` 值；全 `0xff`（长 `N`）返 `[0xff; N+1]` 漏查长 `>= N+1` 且前缀 `[0xff; N+1]` 的值（如 `0xffff` 漏查 `0xffffff`）。
6. **`FIND-IDX-06`（RichIndexer `get_transactions` 空全零游标与 `after="0x"` 拒收）**：空结果返 12B/8B 全零而非 `"0x"`；传 `after="0x"` 时 RichIndexer 报 `-1200`，RocksDB 返空集（均与 `null` 不等价）。
7. **`FIND-IDX-07`（RocksDB `get_cells_capacity` `script_len_range` 闭区间 Bug）**：`util/indexer/src/service.rs:780,790` 误写 `script_len > r1`（而同文件 `get_cells` L303,313 为 `>= r1`），导致上界处违背容量守恒 `INV-IDX-02`。
8. **`FIND-IDX-08`（RocksDB `args_len == 65535` `Desc` 漏查与文案偏差）**：`service.rs:857,873-899` 允许 `<= 65535`（报错文案称 `less than 65535`），且 `args_len == 65535` 在 `Desc` 构造 `from_key == prefix` 导致反向迭代静默返空。
9. **`FIND-IDX-09`（`truncate` 滞留幽灵 Cell 直至 `old_tip + 1` & 启动无符号下溢风险）**：`indexer-sync/src/lib.rs:150-182` 仅查 `tip_number + 1`，导致 `truncate` 后两后端停滞于旧高并持续服务幽灵 Cell，直至新链出块超越旧高才级联回滚；若重启时 `node_tip < indexer_tip` 且启用 `index_tx_pool`，L289 `node_tip - indexer_tip` 存在 `u64` 下溢风险。
10. **`FIND-IDX-10`（RocksDB 翻页中途花费游标 Cell 跳丢 1 条存活 Cell）**：`service.rs:880-899` 的 `From(cursor_key, dir).skip(1)` 在 `cursor_key` 被删除时会跳过紧随其后的存活 Cell；`RichIndexer` 用 `output.id > after` 免疫。
11. **`FIND-IDX-11`（`index_tx_pool=true` 下 `remove_transaction`/`clear_tx_pool` 永久脏隐藏）**：`indexer-sync/src/pool.rs:116-136` 不监听移除/清池事件，导致输入残留于内存 `dead_cells` 直至上链或重启。
12. **`FIND-IDX-12`（禁用模块返 `-32601` 而非 `-4` & 无条件打开 `SecondaryDB`）**：`rpc/src/service_builder.rs:198-250` 未为禁用的 `Indexer`/`RichIndexer` 注册 disabled stub，且无条件打开 `new_secondary_db`。
13. **`FIND-IDX-13`（配置与过滤器三处真实源码偏差）**：① `RichIndexer` `insert.rs:636` 对无 `type` 的已消费 Cell 误构 `Some(Script::default())` 破坏 `cell_filter`；② `RichIndexerService` 未接入 `timeout_limit`；③ `RichIndexerConfig::default_db_port` 代码默认 `8532` 与 `resource/ckb.toml:299` 注释 `5432` 冲突；④ 历史名 `search_limit` 不存在，真实配置键为 `indexer_v2.request_limit`（因无 `deny_unknown_fields`，写 `search_limit` 静默失效）。
14. **`FIND-IDX-14`（排序语义差异、`i64::MAX` 钳制与 `deny_unknown_fields` 不对称）**：多脚本 `prefix` 查询两后端排序键不同（`args` 优先 vs `id` 优先）；RichIndexer 范围界静默钳制 `i64::MAX`；`Script` 有 `deny_unknown_fields` 而 `IndexerSearchKey`/`IndexerSearchKeyFilter` 无。
15. **`FIND-IDX-15`（存量测试缺陷与重夹具痛点）**：`test_get_cells.py`、`test_get_cells_capacity.py`、`test_get_transactions.py` 三处 `try/except` 缺 `pytest.fail` 兜底；`test_get_transactions.py:176-200` 含死函数；4 个文件复用 `get_cluster_indexer` 1,100 块重夹具。
