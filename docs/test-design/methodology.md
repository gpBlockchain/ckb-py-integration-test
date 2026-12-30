# CKB 全方位黑盒集成测试分析理念与执行规范

> **文档定位**：`gpBlockchain/ckb-py-integration-test`（`rewrite/blackbox-v2` 重构主分支）全项目测试设计、分析评审、夹具建设与自动化落地的 **Single Source of Truth（唯一事实来源）**。  
> **适用基线**：`nervosnetwork/ckb@develop`（`81a97850650efb68620ae9796b52d5b3c56fd60a`）与 `v0.211.0`；测试代码基线为 `nervosnetwork/ckb-py-integration-test@0.211.0`（`64c34a248d2e5559f2cd06260df44e1ee9725efb`）。  
> **更新日期**：2026-12-23

---

## 0. 核心总纲与跨仓分工边界

### 0.1 核心总纲

> **「灰盒溯源定真值，黑盒六维全穷举；五域合流建对账，夹具复用压耗时；父子 Issue 防失真，pstack 精髓守底线。」**

六句总纲对应六条不可妥协的工程原则：

1. **灰盒溯源定真值**：测试分析阶段必须直接阅读 CKB 真实源码（标注仓库、commit SHA、文件与精确行号），确定入参反序列化规则、错误码、可空性、计算公式、状态机分支与配置陷阱；严禁凭过时文档或直觉猜测 Oracle。
2. **黑盒六维全穷举**：测试执行阶段严格站在外部用户/节点运维视角，仅通过配置文件、CLI、RPC（HTTP/WS/TCP）与多节点互联驱动系统，对每个接口/特性做完备的六维 CT 解剖。
3. **五域合流建对账**：拒绝孤立单点测试；将全量接口按 CKB 底层共享状态收口至五大状态域，通过域级同点多视图对账器与黄金业务闭环捕捉跨接口不一致。
4. **夹具复用压耗时**：原子测试点与可执行夹具解耦；用极简轻节点 + 线性状态机 + 共享黄金夹具实现 100% 覆盖反向映射，杜绝动辄启多节点预挖上千块跑只读参数测试。
5. **父子 Issue 防失真**：所有设计与实现以 GitHub 原生父子 Issue 为载体渐进展开、独立落仓、小 PR 交付，确保长周期并行推进不丢精度、不跑偏。
6. **pstack 精髓守底线**：精准内嵌 6 大高 ROI 工程组件（架构先行、项目专属验证清单、只追加决策台账、跨模型实证对抗、形式化状态机检验、8 条工程原则写入 DoD），守住质量底线。

### 0.2 跨仓库分工边界（`ckb-py-integration-test` vs `ckb-acceptance-tests`）

为避免能力错配与重复建设，明确两个测试仓库的职责边界：

| 仓库 | 语言 / 定位 | 负责测试面 | 明确不承接范围（Out of Scope） |
| --- | --- | --- | --- |
| **`gpBlockchain/ckb-py-integration-test`**（`rewrite/blackbox-v2`） | Python 黑盒集成测试框架（驱动真实 `ckb` 二进制进程） | **Layer 1**（Config & Lifecycle）+ **Layer 2**（全量 RPC 契约与多传输层）+ **Layer 4**（RPC/多节点可观测的链上语义与跨版本节点互通）；其中**域 4 收敛为「Net RPC 与多节点同步管控域」**，通过真实多节点互联验证 Net/Sync RPC 与 `[network]` 配置 | **不实现 Layer 3 底层 P2P 协议模块测试**（Python 侧不构造 Tentacle 原始帧、不模拟底层 P2P 协议状态机或畸形帧注入） |
| **`ckb-acceptance-tests`** | Rust 验收测试仓（具备 `ckb-network` / `tentacle` / molecule 协议栈直连能力） | **Layer 3**（底层 P2P 协议消息、协议状态机、乱序/重放/超时/畸形帧注入及节点断连/Misbehavior/Ban 副作用）及部分高密度 Rust 级专项验收 | 不重复承接 `ckb-py` 的全量 `ckb.toml` 配置矩阵与全量 RPC 参数边界回归 |

---

## 1. 四层黑盒测试面

CKB 作为一个完整的区块链节点系统，其外部可观测行为严格划分为四层测试面：

| 层级 | 测试面名称 | 核心覆盖对象 | 主责仓库 |
| --- | --- | --- | --- |
| **Layer 1** | **配置与运维生命周期层（Config & Lifecycle）** | `ckb.toml` / `ckb-miner.toml` / Chain Spec 全部配置项的默认、临界、非法与冲突组合；CLI 子命令（`init`/`run`/`import`/`export`/`reset-data`/`replay`/`migrate` 等）；优雅启停重启持久性（`persisted_data`、`recent_reject`、Indexer/RichIndexer 落盘）；`SIGKILL` 强杀恢复；跨版本存储升级迁移 | `ckb-py-integration-test` |
| **Layer 2** | **RPC 契约层（RPC Interface）** | 全量 RPC 模块（`Chain` / `Pool` / `Net` / `Stats` / `Indexer` / `RichIndexer` / `Miner` / `Subscription` / `Experiment` / `Debug` / `IntegrationTest` / `Terminal`）的入参反序列化、出参 Schema 与线编码、JSON-RPC 2.0 协议帧、Batch 请求、HTTP / WebSocket / TCP 多传输层一致性及 `rpc.modules` / `enable_deprecated_rpc` 开关 | `ckb-py-integration-test` |
| **Layer 3** | **底层 P2P 网络协议层（P2P Protocol）** | 全量 P2P 协议（Sync / Relay / Identify / Discovery / Feeler / DisconnectMessage / LightClient 等）原始消息编解码、协议状态机（乱序、重放、超时、畸形帧、越界字段）及节点可观测副作用（断连、Misbehavior 记分、Ban、同步推进、池变更） | **Rust `ckb-acceptance-tests`**（`ckb-py` 明确不承接） |
| **Layer 4** | **链上领域与跨版本兼容层（Chain Semantics & Compatibility）** | Cell 模型、Lock/Type Script 执行、CellDeps / HeaderDeps 解析、Since 时间锁（绝对/相对、块高/时间戳/Epoch）、Nervos DAO 存提与收益、WitnessLayout、软硬分叉（CKB2021 / CKB2023 等）激活前后行为切换、以及跨版本节点互通与同步兼容 | `ckb-py-integration-test`（RPC 与多节点端到端）+ `ckb-acceptance-tests`（协议级专项） |

---

## 2. 单点「六维 CT 解剖法」

对任意单个 RPC 接口、配置项或链上特性，必须严格按以下六个维度进行系统拆解，杜绝遗漏盲区。

### 维度 1：单参数技术与业务边界（1-wise BVA）

#### 2.1.1 CKB 7 类通用类型边界字典

所有 RPC 入参与配置字段按类型机械套用以下字典，逐项核对源码反序列化行为：

| 序号 | CKB 通用类型 | 必测合法边界与等价类 | 必测非法边界与异常输入 | 源码核验要点 |
| --- | --- | --- | --- | --- |
| 1 | **`Uint32` / `Uint64`**（含 `BlockNumber` / `Capacity` / `Cycle` / `Version` / `EpochNumber`） | `"0x0"`、常规合法值、上边界 `MAX`（`0xffffffff` / `0xffffffffffffffff`）、大小写 hex（若业务允许） | `MAX + 1` 整数溢出（`"0x100000000"`）；冗余前导零（`"0x00"`, `"0x01"`）；缺 `0x`（`"0"`, `"1"`）；大写前缀（`"0X1"`）；仅 `"0x"` / 空串 `""`；负号（`"-0x1"`, `"0x-1"`）；非 hex 字符（`"0xg"`, `"0x 1"`）；裸 JSON 数字（`0`, `1`, `-1`）；**正号陷阱（`"0x+1"`，Rust `from_str_radix` 允许前导 `+` 需显式核验！）** | `util/jsonrpc-types/src/uints.rs` |
| 2 | **`H256` / `Byte32`**（如 `tx_hash` / `block_hash` / `code_hash`） | 标准 `0x` + 64 位全小写 hex；全大写与大小写混合 hex（验证查询等价且响应规范为全小写）；下边界全零 `0x00..00`；上边界全 F `0xff..ff`（与 `0xFF..FF`） | 缺 `0x` 前缀、大写 `"0X"`、仅 `"0x"`、空串 `""`；长度 `64±1`（63/65 位）与 `64±2`（62/66 位）；含非 hex 字符（`'g'`、中间空格、`'-'`、非 ASCII）；**前后空白字符（`" 0x..."`、`"0x... "`、`"0x...\n"`）**；**超长字符串（如 10KB `"0x" + "a"*10240`，防 OOM/CPU 放大）**；非 string 类型（`null`/`0`/`true`/`{}`/`[]`） | `util/fixed-hash/core/src/serde.rs` 与 `std_str.rs` |
| 3 | **`JsonBytes`**（如 `args` / `outputs_data` / `witnesses` / `HexTx`） | 空字节 `"0x"`；单字节 `"0x00"` / `"0xff"`；关键协议长度（如 20B lock args、32B hash、65B secp256k1 签名、66B）；大写输入归一化；大字节载荷（至 `512KB`） | 缺 `0x`、大写 `"0X"`、空串 `""`；奇数位长度（`"0x0"`, `"0xabc"`）；非法 hex 字符；非 string 类型；超限载荷 | `util/jsonrpc-types/src/bytes.rs` |
| 4 | **`Option<T>`** | 位置省略（缩短 `params` 数组）；显式 `null`（验证与省略等价）；合法 `Some(v)`；与后续可选参数的组合（如 `[a, null, true]`） | 非法内部值 `Some(bad_v)`；错误 JSON 类型；多余位置参数（需核验 `jsonrpc-utils-macros` 是否静默忽略或报错 `-32602`） | `jsonrpc-utils-macros` + 目标模块 handler |
| 5 | **`Enum`**（如 `DepType` / `ScriptHashType` / `OutputsValidator` / `Order` / `Status`） | 枚举全部合法变体（100% 逐一覆盖） | 大小写变体（如 `"Code"` / `"DATA"`）；未知变体字符串；空串 `""`；非法类型（数字/布尔/对象/`null` 当必填时） | `#[serde(rename_all = ...)]` 定义处 |
| 6 | **`Range [from, to]` & 分页游标** | 单点区间 `from == to`；`from == 0` 含创世块；`to == tip`；`limit == 1` 与常规页大小；多页连续翻页直至空游标 | 倒置区间 `from > to`；越界上界 `to > tip`；`limit == 0`；超大 `limit` 触发服务端上限；伪造/篡改/畸形 `after_cursor` | Indexer / RichIndexer / Chain 区间查询实现 |
| 7 | **`Vec<T>` / `Struct`** | 空数组 `[]`（当合法时）；单元素；多元素；含合法可选字段缺省与显式 `null` | 空数组（当业务禁止空时，如 `inputs: []`）；重复元素（重复 `tx_hash` / `proposal_id` / `out_point`）；数组长度超业务上限；缺必填字段；**多余未知字段（核验是否标注 `#[serde(deny_unknown_fields)]`）**；嵌套元素单点畸形 | 目标 struct `serde` 属性与 verifier |

#### 2.1.2 业务语义边界与单错隔离原则

- **业务语义边界**：在类型合法的前提下，穷举业务域边界（如 `verbosity` 合法 `Uint32` 但仅允许 `0/1/2`，`3` 与 `u32::MAX` 报业务 `-32602`；`fee` 等于 `min_fee - 1` vs `min_fee`；`since` 等于 `lock_time - 1` vs `lock_time`）。
- **单错隔离原则（One-Fault Isolation）**：每条负向边界用例**只注入 1 个错误维度**，其余所有参数与链上前置条件均保持 100% 合法，确保触发的错误码与错误消息精确来自目标校验点，不被上游错误遮蔽。多错同时注入仅作为独立的「校验优先级哨兵」用例单独设计。

---

### 维度 2：出参与副作用真值（Output & Side-Effect Oracle）

1. **Schema 完整性与可空性**：核查源码结构体是否存在 `#[serde(skip_serializing_if)]`。若无，则必须断言全键集合恒定且缺省字段显式输出 JSON `null`，不得漏键。
2. **线编码严格校验**：对所有 `H256`、`JsonBytes`、`Uint32/64` 输出，验证 `0x` 前缀、全小写、偶数位 hex、无冗余前导零（除 `"0x0"`）；对 `verbosity=0` 等二进制 hex 输出，必须使用独立 molecule 解码器反解并重算哈希对账。
3. **独立公式 Oracle**：任何数值计算字段（如 `fee`、`min_replace_fee`、`cycles`、`dao` 收益、区块奖励、难度/Epoch 指标）必须根据源码公式由测试侧独立计算并逐最小单位（逐 Shannon / 逐 Cycle）精确断言，**严禁仅断言 `> 0` 或用同一接口自身返回值循环自证**。
4. **副作用核验**：写操作（`send_transaction`、`remove_transaction`、`clear_tx_pool`、`submit_block`、`truncate`、`set_ban` 等）除验证自身返回值外，必须核验对交易池、`recent_reject`、主链 Store、Indexer 索引、持久化文件、订阅推送的真实副作用（含「不应产生副作用」的反例，如 `Duplicated` 不写入 `recent_reject`）。

---

### 维度 3：参数联动 4 步剪枝漏斗（Multi-Param Interaction）

面对「多入参 × 多链态 × 多配置项」的组合爆炸，严禁盲目笛卡尔积或凭感觉抽样，强制执行 4 步剪枝漏斗：

1. **Step 1：源码级依赖分析 → 绘制参数联动邻接矩阵（`Ø / S / M / P`）**
   逐对审视「入参 ↔ 入参」「入参 ↔ 链/池状态」「入参 ↔ 配置项」在源码中的代码路径，标定 4 类关系之一：
   - **`Ø`（Independent，独立）**：代码路径完全正交、无共享分支或状态影响 → **安全剪枝，不做乘积组合**。
   - **`S`（Strong Semantic Coupling，强语义耦合）**：共同决定计算公式、分支结果或输出字段集（如 `verbosity × 链/池状态`、`min_rbf_rate × 交易状态`）→ **必须系统组合**。
   - **`M`（Masking / Short-Circuit，短路遮蔽）**：一方取值直接短路跳过另一方的求值或清空其输出（如 `only_committed=true` 遮蔽所有非 committed 状态含 `rejected.reason`；`verbosity=1` 隐式清空 `fee`/`min_replace_fee`/`time_added_to_pool`）→ **必须专项覆盖被遮蔽侧的全部关键态**。
   - **`P`（Pipeline Priority，流水线校验优先级）**：存在严格先后校验次序（如 `Chain` 模块禁用 `-4` > JSON 解析 `-32700` > 位置参数从左到右反序列化 `-32602` > 业务 `verbosity` 越界 `-32602` > `only_committed` 短路）→ **设计跨层优先级哨兵用例锁定次序**。
2. **Step 2：小枚举全组合**
   对核心交互维（通常 2–3 个小枚举维度，乘积 ≤ 36）执行 100% 笛卡尔积验证，固化为三维真值矩阵（如 `状态 × verbosity(0/1/2) × only_committed(false/true)`）。
3. **Step 3：多参数 Pairwise + 业务约束剪枝 + 优先级哨兵**
   当非独立维度 ≥ 4（如 `get_cells` / `get_transactions` 的 `script + filter + order + limit + after_cursor` 或复杂配置矩阵）时，采用 Pairwise（2-wise）覆盖全部两两合法组合，剔除互斥无效组合，并补齐跨层 `P` 优先级哨兵。
4. **Step 4：`S / M` 对定向补「双边界碰撞（Boundary × Boundary）」**
   针对所有 `S` 和 `M` 关系对，强制补充两边同时取极值/边界的碰撞点，例如：
   - `tx_hash = 0x00..00`（下边界）或 `0xff..ff`（上边界）× `verbosity = null` × `only_committed = null`；
   - `min_rbf_rate == min_fee_rate`（RBF 开关临界相等）× `pending` 交易 × `verbosity = 0/2`；
   - 高手续费后代链累加触发 `u64` 溢出（`replaced_sum_fee + extra_rbf_fee > u64::MAX`）× RBF 开启 × `pending` → `min_replace_fee` 优雅降级为 `null`；
   - `verbosity = "0x3"`（业务越界）× `only_committed = true` × 不存在哈希（验证仍报 `-32602` 而非返回 `unknown`）。

---

### 维度 4：CKB 尺度与容量极值标准（Tx Size / Block Size / Resource Limits）

区块链节点最隐蔽的线上故障往往发生在容量边界、共识与交易池上限夹缝、以及 JSON 序列化膨胀处。所有涉及交易、区块与大载荷传输的接口均须对照本节标准执行专项分析，且**每条尺度用例必须显式标注样本 Producer（生产入口）**。

#### 2.4.1 Transaction Size 尺度标准

| 尺度档位 | 目标字节数（`serialized_size_in_block`） | 源码常数与依据 | 样本 Producer | 核心核验点 |
| --- | --- | --- | --- | --- |
| **极小交易** | 最小合法 1-in-1-out（~300–400B） | — | `send_transaction` | 基线功能与最小 `fee`/`min_replace_fee` 计算 |
| **池上限临界** | **`512_000 B`**（精确相等） | `TRANSACTION_SIZE_LIMIT = 512 * 1_000`（`util/types/src/core/tx_pool.rs:309`、`tx-pool/src/util.rs:70-76`） | `send_transaction` | 成功入池、可提案上链；查询 `verbosity=0/1/2` 完整无截断；`min_replace_fee` 精确匹配 |
| **池上限超限** | **`512_001 B`**（临界 + 1B） | `Reject::ExceededTransactionSizeLimit` → `-1110`（`rpc/src/error.rs:113,191-193`） | `send_transaction` / `send_test_transaction` | 在 `non_contextual_verify` 提前拒收，**不经过 `after_process`、不写入 `recent_reject`** → `get_transaction` 返回 `"unknown"` |
| **共识与池上限夹缝** | **`512_000 < tx_size < 597_000`**（典型 ~550KB） | 共识不限制单笔交易大小（`tx-pool/src/util.rs:67-69`），仅受块上限 `MAX_BLOCK_BYTES = 597_000` 约束 | **`submit_block`**（绕过交易池直接随块提交） | 上链后正常 `committed`；**关键 Reorg 核验**：被 Reorg 回滚时对照 `readd_detached_tx`（`tx-pool/src/process.rs:885-922`）验证其是否绕过 `TRANSACTION_SIZE_LIMIT` 入池或因费率/cycles 失败被静默丢弃（不写 `recent_reject`），以及后续节点重启经 `load_persisted_data` 拒收的行为 |

**5 种交易撑大来源（必须覆盖多源，禁止只测单一 `outputs_data`）**：
1. **`outputs_data`**：单个或少量超大二进制数据 Cell；
2. **`inputs`**：大量 `CellInput`（同时检验 UTXO 解析与并发查库开销）；
3. **`outputs`**：大量 `CellOutput`（检验输出索引与序列化）；
4. **`witnesses`**：超大 `WitnessArgs` / 见证字节串（注意 `witnesses` 不影响 `tx_hash`，但计入 `serialized_size_in_block` 与 `witness_hash`！）；
5. **`cell_deps` / `header_deps`**：大量依赖项（同时探测依赖展开与解析上限）。

#### 2.4.2 Block Size & Proposals 尺度标准

| 尺度档位 | 目标规格 | 源码常数与依据 | 样本 Producer | 核心核验点 |
| --- | --- | --- | --- | --- |
| **空块** | 仅 1 笔 cellbase 交易（`txs.len() == 1`） | `CellbaseVerifier`（`verification/src/block_verifier.rs:121-225`） | `generate_block` / `submit_block` | `tx_index = "0x0"`，`cycles = null`，空 `block.cycles = []` |
| **单大交易满块** | cellbase + 1 笔 ~550KB–596KB 夹缝大交易，总块逼近 `597_000 B` | `MAX_BLOCK_BYTES = 597 * 1_000 = 597_000`（`spec/src/consensus.rs:72-83`） | `submit_block` | 块内单笔超大交易 `get_block` / `get_transaction` / Indexer 完整读写 |
| **千笔小交易满块** | 数百至近千笔小交易贴近 `597_000 B` | `BlockBytesVerifier`（`verification/src/block_verifier.rs:325-330`） | `submit_block` / `generate_block` | 高 `tx_index`（如 `"0x300+"`）连续递增、`get_block(with_cycles=true)` 与逐笔 `get_transaction.cycles` 全量对账 |
| **超限块** | `serialized_size_without_uncle_proposals == 597_001 B` | `BlockErrorKind::ExceededMaximumBlockBytes`（`verification/src/block_verifier.rs:326-330`） | `submit_block` | 被共识严格拒收，不入主链、不污染 `COLUMN_TRANSACTION_INFO` |
| **提案满块与超限** | `proposals.len() == 1_500` vs `1_501` | `MAX_BLOCK_PROPOSALS_LIMIT = 1_500`（`spec/src/consensus.rs:89`、`verification/src/block_verifier.rs:297-304`） | `submit_block` / `generate_block` | `1_500` 成功推进池中交易进入 `Gap`/`Proposed`；`1_501` 报 `ExceededMaximumProposalsLimit` |

#### 2.4.3 资源与传输上限标准

- **计算与池容量**：`tx_pool.max_tx_verify_cycles`（默认 `70_000_000`）、共识 `max_block_cycles`（`3_500_000_000`）、`tx_pool.max_tx_pool_size`（默认 `180_000_000`）、`tx_pool.max_ancestors_count`（源码下限钳制 `max(1_000, cfg)`，见 `util/app-config/src/legacy/tx_pool.rs:16,129`）。
- **RPC 传输与 hex 2× 膨胀**：
  - JSON-RPC 中所有字节串以 hex 文本传输，**体积至少膨胀 2×**（外加 JSON 键名/括号开销），一笔 `512_000 B` 的交易在 HTTP 请求或响应中超过 `1.02 MB`。
  - `rpc.rpc_batch_limit`（默认 `None`，启用后 `calls.len() > limit` 返 `-32602`）。
  - `rpc.max_request_body_size`（`resource/ckb.toml:182` 默认 `10_485_760` = 10 MiB）——**测试前必须核验目标版本的真实实现**（在 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 中，`rpc/src/server.rs` 迁移 Axum 后未将该配置挂载至 `DefaultBodyLimit`，HTTP 实际受 Axum 默认 **2 MiB** 上限约束返 `413 Payload Too Large`，TCP 受 `LinesCodec::new_with_max_length(2 * 1024 * 1024)` **2 MiB** 行长约束）。

---

### 维度 5：状态流转、Reorg、过期、重启持久性与并发竞态

1. **全生命周期状态流转**：覆盖全部合法迁移与回退边（如交易 `unknown -> pending -> gap -> proposed -> committed`、`proposed -> pending` 窗口过期、`pending -> rejected` 等）。
2. **Reorg 全分支矩阵**：构造受控分叉重组，一次性覆盖所有可能分叉落点（回退 `pending`、回退 `proposed`、与新主链冲突被静默丢弃、被回滚块 cellbase 消失、在新主链不同高度/不同 `tx_index` 重新确认、池中交易 `header_dep` 失效变 `rejected`、Indexer/RichIndexer/Subscription 同步回滚）。
3. **窗口与 TTL 过期**：提案窗口 `proposal_window = [closest, farthest]` 边界、交易池 `expiry_hours`（E2E 可设 `0` 秒级触发）、`recent_reject` 容量 `keep_rejected_tx_hashes_count` 驱逐（注意 5-shard 随机驱逐特性）、Peer Ban 过期时间。
4. **重启持久性与异常恢复**：优雅关闭重启验证 `persisted_data`、`recent_reject`、主链 Store、Indexer/RichIndexer 一致性；关键路径验证 `SIGKILL` 后重启恢复无数据损坏。
5. **并发竞态**：多线程并发读（验证快照隔离不撕裂）、读写并发（区块提交/重组瞬间并发查 Chain/Pool/Indexer RPC）、并发双花/RBF 提交竞态。

---

### 维度 6：异常对抗、预检与实操一致性、脏缓存校验、降级与抗 DoS

1. **协议与模块异常对抗**：非 UTF-8 字节流、畸形 JSON、HTTP `GET` 返回 `405`、`Params::Map`、禁用模块返回 `-4`（必须早于参数校验）、废弃接口开关返回 `-2`。
2. **预检与实操一致性**：所有 dry-run / 估算接口（`test_tx_pool_accept`、`estimate_cycles`、`dry_run_transaction`、`get_block_template`）的结果与实际执行接口（`send_transaction`、`submit_block`）在正常与异常分支下保持一致。
3. **破坏性操作脏缓存校验**：执行 `truncate`、`clear_tx_pool`、`remove_transaction`、`clear_banned_addresses`、`remove_node` 后，立即验证内存 LRU 缓存、TxPool 索引、Indexer、块模板中不存在陈旧脏数据（同时验证不该被清理的数据未被误删，如 `clear_tx_pool` 不清 `recent_reject`）。
4. **故障降级与抗 DoS**：配置指向不可写/冲突路径时的降级行为（如 `recent_reject` 指向普通文件时节点降级关闭而非崩溃）；超大请求、超大批次、超长字段、高频非法请求下节点响应正确且不 OOM、不卡死。

---

## 3. 五大共享状态域与多接口联动规范

单个 RPC 接口无法孤立证明系统正确性。依据 CKB 节点底层共享状态，将全量测试面收口为 **5 大共享状态域**：

### 3.1 五大共享状态域映射表

| 状态域 | 英文标识 | 底层核心共享状态 | 核心接口与配置群 | 主责与推进定位 |
| --- | --- | --- | --- | --- |
| **域 1：规范链与区块域** | `CHAIN` | `ChainStore`、`Snapshot`、Header/Block/Ext/TxInfo CF、`Freezer` | `get_tip_block_number` / `get_tip_header` / `get_block*` / `get_header*` / `get_transaction`（committed 侧）/ `get_live_cell` / `get_block_economic_state` / `get_consensus` / `get_blockchain_info` / `get_fork_block` / `get_block_template` / `submit_block` / `generate_block` / `truncate` / `[store]` | `ckb-py-integration-test` |
| **域 2：交易池与拒绝域** | `POOL` | `TxPool`（`PoolMap`: `Pending`/`Gap`/`Proposed`、`OrphanPool`、`VerifyQueue`、`ConflictsCache`）、`RecentReject`（5-shard RocksDB）、`FeeEstimator` | `send_transaction` / `send_test_transaction` / `test_tx_pool_accept` / `remove_transaction` / `clear_tx_pool` / `get_transaction`（pool/reject 侧）/ `tx_pool_info` / `get_raw_tx_pool` / `get_pool_tx_detail_info` / `tx_pool_ready` / `get_fee_rate_statics` / `estimate_cycles` / `[tx_pool]` | **`ckb-py-integration-test`（首个端到端试点域）** |
| **域 3：UTXO / Indexer / RichIndexer 域** | `IDX` | `Indexer` / `RichIndexer`（SQLite/Postgres 同步视图）、`LiveCell` 索引、Script/Tx 反向索引 | `get_indexer_tip` / `get_cells` / `get_transactions` / `get_cells_capacity` / `get_live_cell` / `[indexer]` / `[rich_indexer]` | `ckb-py-integration-test` |
| **域 4：Net RPC 与多节点同步管控域** | `NET` | `NetworkState`、Peer 表、BanList、Sync 状态、`[network]` 拓扑配置 | `local_node_info` / `get_peers` / `get_banned_addresses` / `set_ban` / `clear_banned_addresses` / `add_node` / `remove_node` / `set_network_active` / `ping_peers` / `sync_state` / `[network]`（通过真实多节点互联验证） | **`ckb-py-integration-test`（仅 RPC 与多节点管控；Layer 3 底层 P2P 协议归属 Rust `ckb-acceptance-tests`）** |
| **域 5：实时订阅域** | `SUB` | Pub/Sub `Session`、Block/Pool/Reject 事件回调管线（WS & TCP） | `subscribe` / `unsubscribe`（`new_tip_header` / `new_tip_block` / `new_transaction` / `proposed_transaction` / `rejected_transaction`）及 `ws_listen_address` / `tcp_listen_address` | `ckb-py-integration-test` |

### 3.2 域级同点多视图对账器（Domain Reconciler）

每个状态域必须建设统一的 **同点多视图对账器（Reconciler）**，在关键状态点一次性抓取域内全部视图并断言跨域/域内不变量（统一使用 `INV-<DOMAIN>-<NN>` 编号）：

- **`INV-CHAIN-01..03`（规范链对账）**：
  - `INV-CHAIN-01`：`get_tip_block_number` == `get_tip_header.number` == `get_block_by_number(tip).header.number` == `get_block_hash(tip)` 对应块头一致。
  - `INV-CHAIN-02`：块内每笔交易 `block.transactions[i]` 与 `get_transaction(tx_hash)` 的 `transaction`/`block_hash`/`block_number`/`tx_index` 完全一致；且 `i >= 1`（非创世块）时 `get_block(with_cycles=true).cycles[i-1] == get_transaction.cycles`，`i == 0` 或创世块时 `cycles == null`。
  - `INV-CHAIN-03`：侧链块通过 `get_fork_block` 可见，但其独有交易在 `get_transaction` 与规范链索引中严格隔离（返回 `"unknown"`）。
- **`INV-POOL-01..05`（交易池对账）**：
  - `INV-POOL-01`：`tx_pool_info` 计数（`pending` / `proposed` / `orphan` / `total_tx_size` / `total_tx_cycles`）与 `get_raw_tx_pool(true)` 逐笔汇总严格相等。
  - `INV-POOL-02`：`get_transaction` 与 `get_raw_tx_pool(true)`、`get_pool_tx_detail_info` 的状态映射严格一致（`pending`/`gap` → `"pending"`，`proposed` → `"proposed"`，`orphan` → `"unknown"`），且 `cycles` / `fee` / `time_added_to_pool` 逐单位相等。
  - `INV-POOL-03`：`min_replace_fee` 与独立公式 `sum(self + descendants fee) + floor(min_rbf_rate * size / 1000)` 逐 Shannon 一致，且仅在 `RBF 开启 && status ∈ {Pending, Gap} && verbosity ∈ {0, 2}` 时非空。
  - `INV-POOL-04`：预检一致性：`test_tx_pool_accept` / `estimate_cycles` 与 `send_transaction` 在正常与拒绝路径上结果一致。
  - `INV-POOL-05`：拒绝落库与非落库边界一致：`should_recorded() == true` 且经 `after_process` 的拒绝进入 `recent_reject`（`get_transaction` 为 `"rejected"` 且 `reason` 为合法 JSON 字符串）；`Duplicated`、`non_contextual_verify` 提前拒绝、`remove_transaction`、`clear_tx_pool`、Reorg 静默丢弃均不写 `recent_reject`（保持 `"unknown"`）。
- **`INV-IDX-01..03`（索引器对账）**：Indexer/RichIndexer tip 追平时，`get_cells` 汇总 capacity == `get_cells_capacity` == 链上 Live Cell 集合；`get_transactions` 与主链交易历史一致；Reorg/`truncate` 后无幽灵 Cell。
- **`INV-NET-01..03`（Net RPC 与多节点同步对账）**：`local_node_info`/`get_peers`/`sync_state` 与真实互联拓扑一致；`set_ban`/`clear_banned_addresses` 与实际建连阻断/恢复一致；`set_network_active(false/true)` 与连接停启一致。
- **`INV-SUB-01..03`（订阅对账）**：WS/TCP 推送的 `new_tip_header`/`new_tip_block`/`new_transaction`/`proposed_transaction`/`rejected_transaction` 事件序列与对应 RPC 查询结果严格匹配且无遗漏/错序。

### 3.3 五条黄金端到端业务闭环

1. **`E2E-01`（交易全生命周期闭环）**：`send_transaction` → `get_transaction`/`get_raw_tx_pool`/`tx_pool_info`（`pending`）→ `get_block_template` + `submit_block`（进 `gap` → `proposed`）→ 打包上链（`committed`）→ `get_block(with_cycles=true)` / `get_live_cell` / `get_cells` / Subscription 事件全视图对账。
2. **`E2E-02`（RBF 替换与子孙链联动闭环）**：构造父子/依赖链 → 验证 `min_replace_fee` 随子孙增删动态变化 → `min_replace_fee - 1` 失败 → 精确 `min_replace_fee` 替换成功 → 旧交易与连带后代同时变 `rejected(RBFRejected)` 并触发 `rejected_transaction` 订阅推送。
3. **`E2E-03`（多节点分叉与受控 Reorg 闭环）**：双节点同步 → 断连构造分叉与侧链 → 重连触发主链重组 → 一次性核验 6 类交易状态回滚 + 链高度/哈希切换 + Indexer 回滚 + `new_tip_block` 重推。
4. **`E2E-04`（极限尺度与背压闭环）**：`512_000B` / `512_001B` / `550KB` 夹缝交易 + `597_000B` 千笔满块 + `1_500` 提案满块 + `max_tx_pool_size` 满池驱逐 + `expiry_hours=0` 过期全链路校验。
5. **`E2E-05`（运维生命周期与恢复闭环）**：带池内交易 + 已确认块 + `recent_reject` + BanList + Indexer 索引 → 优雅重启与 `truncate` → 校验持久化数据完整恢复、脏缓存清零、多节点重新同步。

### 3.4 四类跨接口负向 / 竞态专项

1. **预检 vs 实操背离**：`test_tx_pool_accept` 通过后在提交前被双花或块高度推进导致 `send_transaction` 失败的精确状态处理。
2. **破坏性操作脏缓存**：`truncate`、`clear_tx_pool`、`remove_transaction`、`clear_banned_addresses` 后跨 RPC 检查残留脏数据。
3. **跨传输层一致性**：同一批合法与非法请求分别经 HTTP、WebSocket、TCP 调用，验证 `result` 与 `error`（code/message）一致（及传输层特有上限差异）。
4. **并发读写与状态切换竞态**：持续出块/重组/高频发交易同时并发读取 Chain/Pool/Indexer RPC，验证无内部错误 `-1`、无字段撕裂。

### 3.5 双层文档体系

- **底层（单点分析卡）**：
  - 单 RPC 分析卡：`docs/test-design/rpc/<method_name>.md`（标准 7 模块，逐字段、逐行源码溯源）
  - 配置/专题分析卡：`docs/test-design/config/<topic>.md`
- **顶层（5 份域级总图）**：
  - `docs/test-design/domains/domain-1-chain.md` ~ `domain-5-subscription.md`
  - 汇总域内全部单接口卡的交叉状态机、域级对账器规范、黄金共享夹具与端到端闭环，避免各单接口分析卡重复造轮子。

---

## 4. 双层测试资产、耗时治理与 L0 / L1 / L2 分级标准

### 4.1 双层测试资产与 100% 反向映射

为同时兼顾「审查可审计性」与「CI 执行高速度」，项目强制采用双层测试资产模型：

1. **文档层 — 原子测试点库**：每个独立可证伪的测试需求拥有全局唯一稳定 ID（如 `GT-IN-01`、`GT-SC-03`），用于存量 Gap Analysis、变更影响分析与覆盖率统计。
2. **代码层 — 合并可执行场景组（Fixture Groups, `FG-*`）**：按「相同 `ckb.toml` 配置 + 共享线性状态机」将多个原子点合并到同一轻夹具中执行；每条 pytest 用例的 docstring 或 pytest marker 中**必须显式反标其覆盖的全部原子测试点 ID**，保证 `⋃ FG(i) == 全量原子点集合`（0 重复计数偏差、0 覆盖丢失）。

**V2 落地**：ID 集合相等只是必要条件。每个定义行还须定位所有贡献该点的 pytest 节点、参数分支与对应断言，主用例和辅助用例都须反标；合并场景逐点写明各自的检查，不能共用一个成功返回值代替。格式与双向门禁见[验证规范](verify-ckb-py.md#case-links)。

### 4.2 毫秒级只读 vs 秒级配置启停耗时治理

- **严禁重型集群滥用**：禁止使用「4 节点 + 预挖 1100 块」（90–150s）这类重型夹具运行单节点只读或常规状态机测试。
- **轻夹具基线**：单节点常规测试仅预挖 **10–15 块**（满足 `cellbase_maturity = 4` + 少量成熟 UTXO 即可，启停+建链仅 ~5–8s）。
- **只读参数化合并**：所有协议/入参边界用例使用 `@pytest.mark.parametrize` 复用同一个已就绪轻节点，毫秒级批量跑完，零额外启停。
- **同配置聚合**：凡需修改 `ckb.toml` 重启节点的配置边界用例，按配置兼容度聚类合并，避免「1 个配置项启停 1 次独立集群」。
- **长周期时间条件秒级替代**：如 `expiry_hours` 设为 `0`（等待 >10ms + 1 空块触发过期），禁止在测试中 `sleep` 数分钟。

### 4.3 L0 / L1 / L2 三级回归标准

| 级别 | 名称 | 触发时机 | 覆盖内容 | 耗时与启停约束 |
| --- | --- | --- | --- | --- |
| **L0** | **Smoke（PR 门禁）** | 每次 PR 提交 / 合并前必跑 | 全量毫秒级只读参数化（`FG-01` 类）+ 各域单节点核心线性状态机快路径 + 域级对账器核心断言 | 单域 ≤ 20–30s，单节点启停 ≤ 1–2 次 |
| **L1** | **Core（发版必跑）** | Release / RC / 主干合并回归 | L0 全部 + 优雅重启持久性 + 双节点 Reorg 全分支 + **Tx/Block 极限尺度专项** + 核心配置切换 + 多传输层一致性 | 单域 ≤ 60–90s，轻量多实例可控启停 |
| **L2** | **Full（全量/夜间）** | Nightly / 全量配置矩阵回归 | L1 全部 + 全量 `ckb.toml` 隔离配置矩阵（满池驱逐、`expiry_hours=0`、5-shard `shrink`、`recent_reject` 降级）+ `store.freezer_enable` 长链冻结 + 长时间并发对抗与跨版本兼容 | 夜间全量执行，100% 覆盖全部原子点 |

---

## 5. 父子 Issue 防失真机制与 `pstack` 6 大工程组件融合

### 5.1 父子 Issue 防失真 5 条硬纪律

本项目在 `gpBlockchain/ckb-py-integration-test` 上启用 GitHub Issues + 原生 Sub-issues，合并目标统一为 `rewrite/blackbox-v2`（绝不向 `upstream` 推送或提 PR），强制执行 5 条硬纪律：

1. **分析必须落仓**：所有接口/域分析文档必须经 PR 合并入 `docs/test-design/`，成为可 diff、可审阅、可引用的仓库资产，严禁仅留在聊天记录或临时文件。
2. **分析 Issue 与实现 Issue 严格分离**：先交付 `[Analysis]` 叶子 Issue 并评审合入，再基于冻结分析卡启动 `[Impl]` 叶子 Issue，防止边写代码边缩水需求。
3. **叶子 Issue 强制 6 段式自包含模板**：所有叶子 Issue 必须严格套用 [`docs/test-design/leaf-issue-template.md`](./leaf-issue-template.md) 的 6 段结构（父 Issue 与依赖 / 冻结基线 / 范围边界 / 覆盖产出清单 / 必读上下文 / DoD），确保任意独立 Worker 仅凭 Issue 内容即可无失真交付。
4. **1 叶子 Issue = 1 独立小 PR**：禁止巨无霸 PR；每个小 PR 仅触碰自身范围白名单文件，并在 PR 正文以 `Closes #<id>` 精准关闭对应叶子 Issue。
5. **渐进展开当前域**：先完整跑通阶段 0 底座 + 首个试点域（域 2 交易池域）的「分析 → 实现 → 验证 → 复盘」闭环，再逐域展开其余 4 域，拒绝一次性生成上百个空壳 Issue。

### 5.2 精准内嵌 `pstack` 6 大工程组件

本项目并非机械照搬通用研发流程，而是精选 `pstack` 中对黑盒测试工程 ROI 最高的 6 个组件深度内嵌：

| 序号 | `pstack` 组件 | 在本项目中的具体落地方式 |
| --- | --- | --- |
| 1 | **`architect`** | 阶段 0 先行设计并落地测试基础设施底座（如 `RPCClient.call_raw` / `call_full`、域级对账器基类、轻量黄金夹具），防止后续数十个用例各自重复造轮子 |
| 2 | **`create-verification-skill` 范式（`verify-ckb-py`）** | 为本项目沉淀专属实跑验证清单/技能，固化 pytest 执行命令、L0/L1/L2 标记筛选、日志抓取、脏数据清理与通过证据采集标准 |
| 3 | **`show-me-your-work`** | 维护只追加 6 列 TAB 分隔决策台账 [`docs/test-design/decisions.tsv`](./decisions.tsv)（`ts\tphase\tdecision\twhy\tevidence\tresult`），所有关键架构/范围/规格决策均可回溯 |
| 4 | **`interrogate`** | 对关键分析卡、底座设计与高风险实现引入 **跨模型独立实证对抗审查**（优先调度独立模型/Codex 对照 CKB 真实源码逐条挑刺），质疑假设、验证边界、杜绝盲从 |
| 5 | **`create-formal-verification-skill` + `statechart`** | 对高复杂状态机（如 TxPool `Pending/Gap/Proposed/Orphan/RecentReject` + Reorg 交互、Subscription 事件顺序）使用状态图与 TLA+ 不变量建模校验，反哺黑盒状态转换用例 |
| 6 | **8 条核心工程原则写入 DoD** | 将以下原则直接固化到叶子 Issue DoD 与 PR 审查门禁：<br>• `sequence-verifiable-units`：按可独立验证的小单元顺序推进<br>• `test-behavior-not-implementation`：只断言外部黑盒契约与可观测状态，不耦合内部实现细节<br>• `prove-it-works`：必须提供真实运行/校验命令及输出证据，禁止口头声称通过<br>• `explain-the-number`：所有阈值、字节数、块高、计数、覆盖率必须给出源码公式或算术核验<br>• `build-the-lever`：优先沉淀可复用的 raw RPC helper、对账器与黄金夹具<br>• `subtract-before-you-add`：重构优先删除冗余重型夹具与重复逻辑，再增量扩展<br>• `encode-lessons-in-structure`：将踩坑（如 `rpc.modules`、`recent_reject` 5-shard 驱逐、Axum 2MiB 限制）固化进规范与结构化检查<br>• `correct`：发现源码与既有假设冲突时立即以源码事实纠偏并记录台账 |

### 5.3 为何不直接整包套用 `/poteto-mode`

`/poteto-mode` 是面向端到端独立软件产品研发的重型全流程框架，内置了大量面向产品需求澄清、单线程强门禁交互与通用研发阶段编排的开销。本项目的核心特征是：
1. 以 **GitHub 原生父子 Issue + Orca 并行多 Worker 编排** 驱动大规模文档分析与黑盒测试重构；
2. 强依赖 **CKB Rust 源码静态核验 + Python 多节点黑盒实跑** 的灰盒/黑盒双轨工作流。

因此，本项目明确决定：**不整包套用 `/poteto-mode`**，而是精准抽取上述 6 大高价值工程组件直接内嵌到方法论、叶子 Issue 模板、决策台账与 PR DoD 中，兼得工程严谨性与多 Worker 并行效率。

---

## 6. 单接口分析卡标准 7 模块结构与原子点 ID 命名规范

### 6.1 标准 7 模块结构

每份单接口分析卡（`docs/test-design/rpc/<method_name>.md`）必须严格包含以下 7 大模块，缺一不可：

1. **文档头元信息**：所属状态域、挂钩跨接口不变量 ID（`INV-*`）、冻结基线（CKB commit + 测试仓 commit）。
2. **第 1 节：接口契约与源码基线**：基线对照表、RPC 模块归属/开关/传输层、完整底层调用链 ASCII 图、完整入参契约表、完整出参 Schema 表。
3. **第 2 节：入参逐字段边界分析表**：套用 CKB 7 类通用类型边界字典 + 协议层帧边界 + 单错隔离原则 + 校验优先级，逐条分配 `<ABBR>-IN-NN`。
4. **第 3 节：出参逐字段状态分析表与三维真值矩阵**：完整三维真值矩阵（`链/池状态 × 关键控制参数`）、跨接口一致性 Oracle 清单（显式绑定 `INV-*` ID）、出参逐字段原子测试点表（`<ABBR>-OUT-NN`）。
5. **第 4 节：参数联动、尺度极值、状态流转与配置联动矩阵**：
   - **`4.0` 参数联动邻接矩阵（`Ø / S / M / P`）与双边界碰撞表**
   - **`4.1` Tx Size & Block Size 尺度边界专项**（`<ABBR>-SC-NN`，显式标注 Producer 与撑大来源）
   - **`4.2` 跨状态转换、Reorg、持久性与多传输层**（`<ABBR>-ST-NN`）
   - **`4.3` `ckb.toml` 配置项联动矩阵**（`<ABBR>-CFG-NN`，标明 Layer 1 挂钩点）
6. **第 5 节：`ckb-py-integration-test` 存量覆盖审计（Gap Analysis）**：存量文件分类（实质断言 vs 辅助轮询）、逐项 Gap 映射表（100% 原子点全盘点 + 精确算术核对）、测试框架封装瓶颈与轻量扩展建议。
7. **第 6 节：去重合并、夹具复用与分级回归方案**：存量耗时诊断、黄金共享夹具映射、合并后场景组表（`FG-NN`，100% 反向映射零遗漏算术校验）、L0 / L1 / L2 分级方案与耗时估算。
8. **第 7 节：源码与文档差异 / 规格模糊点 / 风险提示**：逐条列出灰盒溯源中发现的文档过期、隐蔽契约、源码陷阱、存量测试 Bug 与跨仓分工提醒。

### 6.2 统一命名规范

| 资产类型 | 命名格式 | 示例 | 说明 |
| --- | --- | --- | --- |
| **入参原子点** | `<ABBR>-IN-<NN>` | `GT-IN-01`, `STX-IN-01` | `<ABBR>` 为接口 2–4 字母大写缩写（如 `get_transaction` → `GT`，`send_transaction` → `STX`） |
| **出参原子点** | `<ABBR>-OUT-<NN>` | `GT-OUT-01`, `STX-OUT-01` | 覆盖 Schema、线编码、公式、全状态字段真值 |
| **尺度极值原子点** | `<ABBR>-SC-<NN>` | `GT-SC-01`, `STX-SC-01` | Tx Size / Block Size / Proposals / 传输体上限专项 |
| **状态/时序/传输原子点** | `<ABBR>-ST-<NN>` | `GT-ST-01`, `STX-ST-01` | Reorg、窗口过期、重启持久性、Batch、WS/TCP、竞态 |
| **配置联动原子点** | `<ABBR>-CFG-<NN>` | `GT-CFG-01`, `STX-CFG-01` | `ckb.toml` / Chain Spec 配置项与 Layer 1 挂钩 |
| **可执行场景组** | `FG-<NN>` | `FG-01` ~ `FG-08` | 与原子点建立 100% 双向映射 |
| **跨接口不变量** | `INV-<DOMAIN>-<NN>` | `INV-POOL-01`, `INV-CHAIN-01`, `INV-IDX-01`, `INV-NET-01`, `INV-SUB-01` | 域级对账器核心断言编号 |
| **黄金端到端闭环** | `E2E-<NN>` | `E2E-01` ~ `E2E-05` | 跨域或域内完整业务链路 |
