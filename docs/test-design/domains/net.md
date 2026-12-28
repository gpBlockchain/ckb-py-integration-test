# 域 4：Net RPC 与多节点同步管控域（`NET`）跨接口联动、状态机检验与黄金共享夹具总图

> **所属 Issue**：`gpBlockchain/ckb-py-integration-test#58`（`[4.A][Analysis]`；Parent: `#18`）  
> **文档定位**：域 4（Net RPC 与多节点同步管控域 `NET`）的**顶层域级总图与 `4.B` 实现阶段唯一架构蓝图**，对标 [`docs/test-design/methodology.md`](../methodology.md) 与 [`docs/test-design/inventory-and-domain-map.md`](../inventory-and-domain-map.md)，无损收口 Net RPC 10 接口与 `[network]` 配置源码级分析卡（**共 92 个原子测试点**）。  
> **跨仓边界硬声明**：域 4 在 `ckb-py-integration-test` 中严格限定为 **Layer 2 Net RPC 10 接口 + Layer 1 `[network]`/`[rpc]` 配置 + 真实多节点进程互联与同步管控**；Layer 3 底层 Tentacle P2P 协议消息、协议状态机与畸形帧构造测试归属 Rust 仓 `ckb-acceptance-tests`，本域绝不越界承接。  
> **冻结基线**：
> - **CKB 源码基线**：`nervosnetwork/ckb@develop`（`81a97850650efb68620ae9796b52d5b3c56fd60a`） / `v0.211.0`
> - **测试仓目标分支**：`gpBlockchain/ckb-py-integration-test:rewrite/blackbox-v2`（存量基线 `64c34a248d2e5559f2cd06260df44e1ee9725efb`）
> - **汇总分析卡来源**：
>   1. [`docs/test-design/rpc/net_and_sync_control.md`](../rpc/net_and_sync_control.md)（`#58`，`NET-*` 92 点：覆盖全部 10 个 Net RPC 方法与 `[network]` 核心配置项，另含 7 条映射至 `NET-*` 的双边界碰撞索引 `NET-COL-01..07`）
> **更新日期**：2026-12-23

---

## 1. 域 4 全景汇总与源码级高危发现台账

### 1.1 92 原子测试点精确汇总表（脚本实查校验）

依据 [`docs/test-design/inventory-and-domain-map.md`](../inventory-and-domain-map.md) 第 2.2 节，域 4 归属 `Net` 模块全部 10 个注册 RPC 方法（4 个 `View` + 6 个 `Mutator`）以及关联 `[network]`/`[rpc]` 配置项，全部由分析卡 [`net_and_sync_control.md`](../rpc/net_and_sync_control.md) 完成六维源码级解剖（共 **92 个** 原子测试点）：

| 序号 | 分析卡文档（Issue） | 覆盖主 RPC 接口与配置群 | ID 前缀 | `IN` | `OUT` | `SC` | `ST` | `CFG` | **原子点小计** | 存量已覆盖 | 存量部分覆盖 | 存量未覆盖 |
| :-: | --- | --- | :---: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |
| 1 | [`net_and_sync_control.md`](../rpc/net_and_sync_control.md)（`#58`） | `local_node_info`、`get_peers`、`get_banned_addresses`、`clear_banned_addresses`、`set_ban`、`sync_state`、`set_network_active`、`add_node`、`remove_node`、`ping_peers`（`Net` 模块）及 `[network]` 核心配置 | `NET-*` | 26 | 30 | 6 | 14 | 16 | **92** | 1 | 21 | 70 |
| **合计** | **1 份终版分析卡** | **10 个 Net RPC 方法 + `[network]` 配置** | **`NET-*`** | **26** | **30** | **6** | **14** | **16** | **92** | **1 (1.1%)** | **21 (22.8%)** | **70 (76.1%)** |

> **算术精确核对（`explain-the-number`）**：
> - 按六维类别加总：`26 (IN) + 30 (OUT) + 6 (SC) + 14 (ST) + 16 (CFG) = 92`；
> - 按存量 Gap 状态加总：`1 (已覆盖) + 21 (部分覆盖) + 70 (未覆盖) = 92`（`1.1% + 22.8% + 76.1% = 100.0%`）；
> - `clear_banned_addresses` 为存量 **0 覆盖**接口、`set_network_active` 为存量 **0 专项断言**接口；`net_and_sync_control.md` 第 4.0.2 节的 7 条碰撞索引 `NET-COL-01..07` 均映射至标准 `NET-*` 原子点，不重复计入 92 总数。

---

### 1.2 源码级高危发现、文档严重偏差与存量测试缺陷台账（`FIND-NET-01` ~ `FIND-NET-14`）

下表集中归档在 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 与目标仓库 `64c34a248d2e5559f2cd06260df44e1ee9725efb` 中逐行核实的 **14 项高价值发现**，并裁定每项在 `4.B` 自动化测试中的标准处置策略：

| 台账 ID | 类型 | 严重度 | 源码 / 仓库精确依据 | 问题描述与影响 | 涉及原子点 | `4.B` 自动化处置策略 |
| :-: | --- | :-: | --- | --- | --- | --- |
| **`FIND-NET-01`** | **真实 CKB 高危 Bug** | **P0** | `rpc/src/module/net.rs:706-720`；`network/src/network.rs:1425-1431`；`network/src/peer_store/peer_store_impl.rs:294-303` | **`set_ban("insert")` 双加 `now_ms` 导致封禁 57 年**：`net.rs` 先把 `ban_until` 算作绝对时间戳传入 `NetworkController::ban`，而下游 `PeerStore::ban_network` 误把第 2 参当作相对 `timeout_ms` 再次 `now_ms.saturating_add(timeout_ms)`！导致 `ban_time = 0`/`60s`/过去时间戳均落库约 `2 * now`（~57 年后）。存量 `test_security_boundary_regressions.py:117` 仅弱断言 `ban_until > created_at` 漏检此缺陷！ | `NET-IN-10`, `NET-IN-11`, `NET-OUT-11` | **独立标记 `@pytest.mark.known_ckb_bug("FIND-NET-01")` + 精确锁定现状公式**：按当前源码公式校验 `ban_until ≈ created_at.saturating_add(arg_from_net_rs)`，上游修复后一键切换为理想公式 |
| **`FIND-NET-02`** | **真实 CKB Bug** | **P1** | `rpc/src/module/net.rs:727-729` | **`set_ban` 非法 `command` 报错误打印 `{address}`**：源码写成 `format!("Expected \`params[1]\` to be in the list [insert, delete], got {address}")`，未打印 `command` | `NET-IN-08` | **标记 `@pytest.mark.known_ckb_bug("FIND-NET-02")`**：断言返回 `-32602` 且锁定当前错误文案，待上游修复后翻转 |
| **`FIND-NET-03`** | 文档与实现冲突 | **P1** | `rpc/src/module/net.rs:297, 707-708` | 文档声称 `ban_time = null` 使用默认 24h，实则当 `absolute = true` 时走 `ban_time.unwrap_or_default()` 得到 **`0`**，落库 `ban_until == created_at` 立即失效 | `NET-IN-09`, `NET-IN-11`, `NET-OUT-15` | **以源码定真值（`INV-NET-06`）**：显式对照 `(false, null)` vs `(true, null)` 两条路径 |
| **`FIND-NET-04`** | 隐蔽契约冲突 | **P1** | `network/src/network.rs:250, 1459-1473`；`network/src/peer_registry.rs:101-111` | **白名单 × `set_ban` 不对称**：`disconnect_peers_in_ip_range` 未像 `ban_session` 过滤 `!peer.is_whitelist`，故 `set_ban` 会立即断开已连白名单节点；但 `accept_peer` 对白名单跳过 `is_addr_banned`，导致被断开的白名单节点在 IP 仍在 `ban_list` 时即可立刻重连 | `NET-ST-09`, `NET-CFG-05` | **固化进状态机用例**：完整断言“被 `set_ban` 断连 → `ban_list` 仍含 IP → 白名单仍可重连”三步闭环 |
| **`FIND-NET-05`** | **文档严重误导** | **P0** | `rpc/src/module/net.rs:389`；`util/jsonrpc-types/src/net.rs:58`；`network/src/network.rs:1592-1594`；`network/src/protocols/mod.rs:327-390` | **`set_network_active(false)` 不断开既有 peer，停网期 `add_node` 新建连接永驻 `sync_state: null`，且恢复 `true` 后静止链不自动拉取积压块**：仅 `CKBHandler` 检查 `is_active()`；`EventHandler`/`PingHandler`/`Identify`/`Discovery`/`add_node`/`set_ban` 均不拦截。停网期新连 peer 跳过 `CKBHandler::connected` 致 `PeerState` 缺失（恢复 `true` 后仍不同步须重连）；另因停网期 `CompactBlock` 广播已丢弃，`0.210.0` 实测恢复 `active=true` 后静止链不会主动追平，须对端新块广播触发全量积压同步 | `NET-OUT-23`, `NET-OUT-24`, `NET-ST-04`, `NET-ST-05`, `NET-ST-10` | **固化进对账器（`INV-NET-03`）与 `@pytest.mark.known_ckb_bug("FIND-NET-05")`**：纠正“停网即断连”误解，显式验证不断连、停同步、Ping/Ban 照常、停网期 `add_node` 陷阱及恢复后“静止态不追平 → 新广播触发追平”双阶段 |
| **`FIND-NET-06`** | 隐蔽入参短路 | **P1** | `rpc/src/module/net.rs:781-803`；`network/src/network.rs:392-495` | `add_node(peer_id, address)` 当 `address` 已含 `/p2p/<id>` 时**完全跳过并忽略 `params[0]`**（传空串/非法乱码亦成功）；且拨号全异步，`can_dial` 过滤自连/重复/错误 `peer_id`/空端口均同步返 `null` | `NET-IN-18`, `NET-IN-21` | **固化进参数协议组（`FG-NET-01`）**：单列 `NET-IN-18` 与 `NET-IN-21` 锁定现状 |
| **`FIND-NET-07`** | 静默运维语义 | **P2** | `network/src/network.rs:1383-1398`；`services/outbound_peer.rs:248-255` | `remove_node` 对不存在或自身 `peer_id` 均静默返 `null`；且不清 `peer_store`/`whitelist_peers`，在 `connect_outbound_interval_secs > 0` 下可能被后台自动回连 | `NET-IN-23`, `NET-OUT-27`, `NET-CFG-08` | 在需要持久断连的测试中配 `connect_outbound_interval_secs = 0` 或采用短周期对照验证自动重连 |
| **`FIND-NET-08`** | 隐蔽出参语义 | **P1** | `network/src/peer.rs:46-48, 115-117`；`network/src/peer_registry.rs:123-133`；`rpc/src/module/net.rs:612` | **`BlockRelayOnly` 出站连接在 `get_peers()` 报告 `is_outbound: false`**：超出 `max_outbound_peers` 的前 2 个额外出站变为 `SessionType::BlockRelayOnly`，`Peer::is_outbound()` 仅匹配 `SessionType::Outbound` 致其伪装成入站且无 Discovery 协议 | `NET-OUT-30`, `NET-CFG-04` | **固化进 `INV-NET-01` / `INV-NET-05`**：测试配额时严格区分 `disable_block_relay_only_connection = false` vs `true` |
| **`FIND-NET-09`** | 配额隐蔽公式 | **P2** | `util/app-config/src/configs/network.rs:355-357`；`peer_registry.rs:105-122` | `max_inbound = max_peers.saturating_sub(max_outbound_peers)`；当 `max_peers <= max_outbound_peers` 时 `max_inbound == 0` 拒绝全部非白名单入站；白名单绕过所有上限，可令 `connections > max_peers` | `NET-CFG-03`, `NET-CFG-05` | 在 `FG-NET-05` 按精确公式覆盖 `max_inbound = 1`、`0` 及白名单突破 `0` 配额 |
| **`FIND-NET-10`** | 文档示例过时 | **P2** | `network/src/network.rs:102-121, 363-377`；`rpc/src/module/net.rs:52` | `local_node_info().addresses` 每条 `score` 硬编码 `"0x1"`（非文档 `"0xff"`）；`public_addresses` 用 `is_reachable` 静默丢弃私网/回环与 **RFC 5737 文档网段**（`192.0.2.0/24`、`198.51.100.0/24`、`203.0.113.0/24`），含他人 `peer_id` 时直接 `std::process::exit(1)` | `NET-OUT-02`, `NET-SC-02`, `NET-CFG-07` | **以源码与 `0.210.0` 实证定真值**：严格断言 `score == "0x1"`，公网构造使用全局可路由单播 IPv4（如 `93.184.216.x`），验证私网/RFC 5737 过滤与异 ID `exit(1)` |
| **`FIND-NET-11`** | 文档字段误述 | **P2** | `util/jsonrpc-types/src/net.rs:167`；`network/src/protocols/ping.rs:75`；`rpc/src/module/net.rs:626-628` | `get_peers().last_ping_duration` 文档写“距上次收到 pong 耗时”，实际源码返回 **Ping-Pong RTT（ms）**；且 `ping_peers()` 在 0 连接、队列满（buffer=2）或移除 `Ping` 协议时均静默返 `null` | `NET-OUT-08`, `NET-OUT-28`, `NET-CFG-11` | 断言 `last_ping_duration` 为合理 RTT（`< 1000ms` 本地回环），绝不假设其随时间单调增长 |
| **`FIND-NET-12`** | **高危 Oracle 陷阱** | **P1** | `sync/src/types/mod.rs:1004-1011, 1141, 1438-1448`；`shared/src/shared.rs:382-394`；`rpc/src/module/net.rs:739-744` | **孤立本地挖块不更新 `sync_state().best_known_block_number`**：`shared_best_header` 仅在启动初始化与 P2P `insert_valid_header` 更新，本地 `generate_block`/`submit_block` 后仍保持 `"0x0"` 至重启或 P2P 同步；另 `ibd` 为单向锁存（`truncate` 不回退 `true`），`min_chain_work` 截取 `U256` 低 128 位 | `NET-OUT-18`, `NET-OUT-19`, `NET-OUT-20`, `NET-OUT-22` | **固化进 `INV-NET-04`**：严格区分孤立挖块 vs P2P 同步的 `best_known` Oracle，防止误报 |
| **`FIND-NET-13`** | 过期滞留与 CIDR 键语义 | **P2** | `network/src/peer_store/ban_list.rs:10, 34-46, 75-83`；`util/jsonrpc-types/src/net.rs:241` | `get_banned_addresses()` 直接返回 `inner.values()` 不过滤过期条目（每 `1024` 次 `ban()` 才 `clear_expires()`）；CKB 0.211.0 的 `delete` 先把键归一化再删除，仍不拆分 CIDR；`BannedAddr.address` 为 CIDR 串非文档中的 multiaddr；且 `BanList` 仅每小时或优雅关机 `Drop` 写盘（`SIGKILL` 丢失内存增量） | `NET-OUT-10`, `NET-OUT-14`, `NET-OUT-15`, `NET-SC-01`, `NET-ST-01`, `NET-ST-02` | **固化进 `INV-NET-06`**：显式检验过期可见但放行、第 1024 次自动清除、以及优雅重启 vs `SIGKILL` 差异 |
| **`FIND-NET-14`** | 协议强制项与模板偏差 | **P2** | `network/src/protocols/support_protocols.rs:9, 94-113`；`util/launcher/src/lib.rs:430-488`；`source/template/ckb/v200/ckb.toml.j2:67, 77, 79` | ① `Sync` 与 `Identify` 不可经 `support_protocols` 禁用；全 11 现役协议版本为 `"3"`（非文档 `"0.0.1"`/`"1"`）；② 本仓 `ckb.toml.j2` 硬编码 `connect_outbound_interval_secs = 15` 与过时 `support_protocols`（含 `Alert` 缺 `HolePunching`），且 `reuse_tcp_with_ws` 模板默认 `false` 与源码默认 `true` 相反 | `NET-OUT-03`, `NET-CFG-06`, `NET-CFG-08`, `NET-CFG-11` | 在 `4.B.0` 底座先补齐模板渲染变量或独立域 4 TOML 覆写器，再开展并行实现 |

---

## 2. 域级跨接口不变量清单（`INV-NET-01` ~ `INV-NET-07`）与复用对账器设计

### 2.1 域 4 跨接口不变量唯一权威定义表

本表整合 [`methodology.md`](../methodology.md) 的 `INV-NET-01..03` 并补充同步视图、配额白名单、过期可见性与跨传输不变量 `INV-NET-04..07`，形成域 4 **唯一权威定义源**（无悬空引用）：

| 不变量 ID | 名称 | 参与对账的 RPC 接口集合 | 必须成立的精确数学与状态不变量（基于冻结源码真值） | 跨域挂钩 |
| --- | --- | --- | --- | --- |
| **`INV-NET-01`** | **拓扑与连接对称守恒** | `local_node_info`、`get_peers`、`add_node`、`remove_node` | 1. 任意时刻 `int(local_node_info().connections, 16) == len(get_peers())`；<br>2. 对任意标准建连边 `A -> B`（非 `BlockRelayOnly`）：A 侧 `get_peers()` 存在唯一 `node_id == B.node_id` 且 `is_outbound == true`、`version == B.version`，同时 B 侧 `get_peers()` 存在唯一 `node_id == A.node_id` 且 `is_outbound == false`、`version == A.version`；<br>3. `remove_node(B)` 生效后，A、B 双方 `get_peers()` 均清除对端且 `connections` 各减 1 | — |
| **`INV-NET-02`** | **BanList 阻断、清空与重启持久性守恒** | `set_ban`、`get_banned_addresses`、`clear_banned_addresses`、`get_peers`、`add_node` | 1. 对非白名单已连 peer IP/CIDR 调用 `set_ban(addr, "insert", ...)`（且 `ban_until > now`）后：目标立即从双方 `get_peers()` 消失、`addr` 出现在 `get_banned_addresses()`、且 Ban 期间双向 `add_node` 均被 `PeerError::Banned` 拒绝；<br>2. 调用 `set_ban(exact_key, "delete")` 或 `clear_banned_addresses()` 后：条目立即消失且 `add_node` 恢复连接与同步；<br>3. 优雅关机重启后 `get_banned_addresses()` 完整持久化（`ban_list.db`），清空后重启不复活 | `E2E-05` |
| **`INV-NET-03`** | **网络激活开关控制面 vs 数据面守恒** | `set_network_active`、`local_node_info`、`get_peers`、`sync_state`、`ping_peers`、`set_ban` | 1. `set_network_active(flag)` 立即令 `local_node_info().active == flag`；<br>2. `active == false` **不强断既有连接**（`get_peers()` 保留），完全暂停 `Sync`/`RelayV3` 块与交易同步，但不阻塞 `ping_peers`（仍刷新 `last_ping_duration`）与 `set_ban`/`clear_banned_addresses`；<br>3. `active == false` 期间新 `add_node` 建连的 peer 保持 `sync_state is None`；恢复 `true` 后在 `0.210.0` 静止链上维持停网高度，待对端广播新块后无需重连即自动追平全部积压 | `E2E-03` |
| **`INV-NET-04`** | **`sync_state` 全视图、IBD 单向锁存与高度守恒** | `sync_state`、`get_tip_header`、`get_tip_block_number`、`get_blockchain_info`、`get_peers` | 1. `sync_state.tip_number == get_tip_block_number()`、`sync_state.tip_hash == get_tip_header().hash`、`unverified_tip_number >= tip_number`；<br>2. `sync_state.ibd == get_blockchain_info().is_initial_block_download`，且一旦翻为 `false` 终身不可逆（含 `truncate`）；<br>3. 孤立本地挖块不更新 `best_known_block_number`；P2P 追平后 `best_known_block_number == unverified_tip_number == tip_number`、`best_known_block_timestamp == tip.timestamp`、`inflight_blocks_count == 0`、`orphan_blocks_count == 0`；<br>4. 全程满足 `fast_time <= normal_time <= low_time`（同步 `< 512` 块恒为 `1000/1250/1500`） | `INV-CHAIN-01` |
| **`INV-NET-05`** | **`[network]` 配额、白名单与协议裁剪守恒** | `local_node_info`、`get_peers`、`[network]` | 1. 非白名单入站上限 `== max_peers.saturating_sub(max_outbound_peers)`；<br>2. 非白名单出站上限：当 `disable_block_relay_only_connection == true` 时严格 `<= max_outbound_peers`；为 `false` 时额外允许最多 `2` 个 `BlockRelayOnly`（且其在 `get_peers()` 中 `is_outbound == false`、无 Discovery `0x1`）；<br>3. `whitelist_only == true` 拒一切非白名单（入站 `PeerError::NonReserved`；出站 0.211.0+ 在 `can_dial` 以 `ignore dialing addr` 提前拒绝），而 `whitelist_peers` 豁免 `max_peers`/`max_outbound_peers` 与 `is_addr_banned`；<br>4. 无论 `support_protocols` 如何配置，`Sync (0x64)` 与 `Identify (0x2)` 恒存在于 `local_node_info().protocols` | — |
| **`INV-NET-06`** | **`set_ban` 过期拦截与列表可见性分离守恒** | `set_ban`、`get_banned_addresses`、`add_node` | 1. 连接拦截严格按 `ban_until > now_ms` 判定（相等即放行）；<br>2. `get_banned_addresses()` 不过滤过期条目，直至累计第 `1024` 次 `ban()` 触发 `clear_expires()` 自动清理或显式 `delete`/`clear_banned_addresses`；<br>3. CKB 0.211.0 的 `delete` 先归一化 `IpNetwork` 键再匹配，不拆分父 CIDR；<br>4. 已知缺陷哨兵 `FIND-NET-01` 精确锁定当前 `ban_network` 双加 `now_ms` 公式 | — |
| **`INV-NET-07`** | **跨传输层一致与模块禁用最高优先级守恒** | 全部 10 Net RPC（HTTP / WS / TCP） | 1. HTTP、WS、TCP 三传输层对全部 10 接口合法与 `-32602` 请求返回一致的 `result`/`error`；<br>2. `rpc.modules` 移除 `"Net"` 时，10 接口（含畸形参数）均先于反序列化返回 `-4 RPCModuleIsDisabled`，且后台 P2P 互联同步仍正常运作 | — |

---

### 2.2 复用对账器 `framework/net_asserter.py` 架构设计

严格遵循 `.pylintrc`（**`max-args=5`**、`max-line-length=100`；类方法除 `self` 外最多 4 个参数，以 `@dataclass` 聚合断言选项），复用 `framework/rpc.py` 的 `call_raw`/`call_full` 与 `framework/light_fixture.py` 的动态端口底座：

```python
"""Domain 4 (NET) multi-node reconciler & independent oracles.

Adheres strictly to .pylintrc (max-args=5, max-line-length=100).
"""
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

DEFAULT_BAN_DURATION_MS = 24 * 60 * 60 * 1000
CLEAR_INTERVAL_COUNTER = 1024
MAX_LOCAL_ADDRS = 50
INIT_BLOCKS_IN_TRANSIT_PER_PEER = 32
DEFAULT_TIME_QUANTILES = (1000, 1250, 1500)

LOCAL_NODE_KEYS = frozenset(
    {"version", "node_id", "active", "addresses", "protocols", "connections"}
)
REMOTE_NODE_KEYS = frozenset(
    {
        "version", "node_id", "addresses", "is_outbound",
        "connected_duration", "last_ping_duration", "sync_state", "protocols",
    }
)
PEER_SYNC_KEYS = frozenset(
    {
        "best_known_header_hash", "best_known_header_number",
        "last_common_header_hash", "last_common_header_number",
        "unknown_header_list_size", "inflight_count", "can_fetch_count",
    }
)
BANNED_ADDR_KEYS = frozenset({"address", "ban_until", "ban_reason", "created_at"})
SYNC_STATE_KEYS = frozenset(
    {
        "ibd", "assume_valid_target_reached", "assume_valid_target",
        "min_chain_work_reached", "min_chain_work",
        "best_known_block_number", "best_known_block_timestamp",
        "orphan_blocks_count", "inflight_blocks_count",
        "unverified_tip_number", "unverified_tip_hash",
        "tip_number", "tip_hash", "fast_time", "normal_time", "low_time",
    }
)


@dataclass(frozen=True)
class NetSnapshot:
    """Point-in-time multi-RPC snapshot for a single node."""

    local_info: Dict[str, Any]
    peers: List[Dict[str, Any]]
    banned: List[Dict[str, Any]]
    sync_state: Dict[str, Any]
    tip_header: Dict[str, Any]
    tip_number: int
    blockchain_info: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class SyncOracleSpec:
    """Controls INV-NET-04 assertions without exceeding max-args=5."""

    expect_ibd: Optional[bool] = None
    expect_p2p_synced: bool = False
    expect_default_quantiles: bool = True
    expected_tip_number: Optional[int] = None


def assert_hex_uint(value: Any, name: str) -> int:
    """Verify strict CKB Uint64/Uint128 lowercase 0x-hex without leading zeros."""
    assert isinstance(value, str) and value.startswith("0x"), f"{name}: {value!r}"
    body = value[2:]
    assert body and body == body.lower(), f"{name} not lowercase hex: {value!r}"
    assert body == "0" or not body.startswith("0"), f"{name} leading zero: {value!r}"
    return int(value, 16)


def select_local_p2p_addr(local_info: Dict[str, Any], want_ws: bool = False) -> str:
    """Pick a loopback-dialable TCP or WS multiaddr from local_node_info."""
    for entry in local_info["addresses"]:
        addr = entry["address"]
        is_ws = "/ws" in addr
        if is_ws == want_ws and ("/ip4/0.0.0.0/" in addr or "/ip4/127.0.0.1/" in addr):
            return addr.replace("/ip4/0.0.0.0/", "/ip4/127.0.0.1/")
    raise AssertionError(f"No matching P2P addr (want_ws={want_ws}) in {local_info['addresses']}")


class NetAsserter:
    """Domain 4 multi-node reconciler checking INV-NET-01..07 & INV-CHAIN-01."""

    def __init__(self, rpc_client: Any) -> None:
        self.rpc = rpc_client

    def capture(self, include_stats: bool = True) -> NetSnapshot:
        """Capture consistent multi-RPC snapshot for one node."""
        local_info = self.rpc.local_node_info()
        peers = self.rpc.get_peers()
        banned = self.rpc.get_banned_addresses()
        sync_state = self.rpc.sync_state()
        tip_header = self.rpc.get_tip_header()
        tip_number = self.rpc.get_tip_block_number()
        bc_info = self.rpc.get_blockchain_info() if include_stats else None
        return NetSnapshot(
            local_info=local_info,
            peers=peers,
            banned=banned,
            sync_state=sync_state,
            tip_header=tip_header,
            tip_number=tip_number,
            blockchain_info=bc_info,
        )

    def assert_schemas(self, snap: NetSnapshot) -> None:
        """Validate exact key sets & wire encoding of all 4 Net view RPCs."""
        assert set(snap.local_info.keys()) == LOCAL_NODE_KEYS
        assert set(snap.sync_state.keys()) == SYNC_STATE_KEYS
        assert "orphan_blocks_size" not in snap.sync_state
        for peer in snap.peers:
            assert set(peer.keys()) == REMOTE_NODE_KEYS
            if peer["sync_state"] is not None:
                assert set(peer["sync_state"].keys()) == PEER_SYNC_KEYS
        for entry in snap.banned:
            assert set(entry.keys()) == BANNED_ADDR_KEYS

    def assert_inv_net_01_local(self, snap: NetSnapshot) -> None:
        """Verify INV-NET-01: connections == len(get_peers()) & address caps."""
        assert assert_hex_uint(snap.local_info["connections"], "connections") == len(snap.peers)
        assert len(snap.local_info["addresses"]) <= MAX_LOCAL_ADDRS

    def assert_inv_net_01_pair(
        self,
        dialer_snap: NetSnapshot,
        listener_snap: NetSnapshot,
        is_block_relay_only: bool = False,
    ) -> None:
        """Verify INV-NET-01 symmetric edge between dialer and listener."""
        ...

    def assert_inv_net_04_sync(
        self, snap: NetSnapshot, spec: Optional[SyncOracleSpec] = None
    ) -> None:
        """Verify INV-NET-04: sync_state <-> tip_header <-> blockchain_info."""
        ...
```

---

## 3. 核心状态机形式化建模与违例路径筛查

### 3.1 `Peer Session + BanList + NetworkActive + Sync/IBD` 联合状态迁移图

以下 Mermaid `stateDiagram-v2` 精确刻画域 4 中单个对端连接、BanList、网络激活开关与节点 Sync/IBD 在黑盒视角下的联合状态迁移：

```mermaid
stateDiagram-v2
    [*] --> Disconnected : 初始未连(connections=0)

    state "Peer 会话状态机" as PeerFSM {
        Disconnected --> ConnectedFull : add_node / bootnodes / whitelist 拨号成功(active=true, 配额内)
        Disconnected --> ConnectedBlockRelay : 出站超 max_outbound_peers 且 disable_block_relay_only=false (is_outbound=false!)
        Disconnected --> ConnectedNoSync : active=false 期间 add_node 建连(CKBHandler::connected 短路, sync_state=null!)
        Disconnected --> RejectedOrBanned : whitelist_only拦截 / 满配额 / IP在BanList(非白名单) / 异链Identify自动Ban

        ConnectedFull --> ActiveSyncing : Sync+RelayV3 正常收发(active=true)
        ActiveSyncing --> PausedConnected : set_network_active(false) [不断连! Ping/Ban 仍生效]
        PausedConnected --> ActiveSyncing : set_network_active(true) [自动恢复同步]

        ConnectedNoSync --> ConnectedNoSync : set_network_active(true) [⚠️ 仍无PeerState! 须重连]
        ConnectedNoSync --> Disconnected : remove_node / set_ban

        ActiveSyncing --> Disconnected : remove_node(不写BanList) / 对端断开 / bootnode_mode驱逐
        PausedConnected --> Disconnected : remove_node / set_ban(立即断连!)
        ConnectedFull --> BannedDisconnected : set_ban(insert, 命中IP/CIDR) [含白名单亦被断连!]
        ConnectedBlockRelay --> Disconnected : remove_node / set_ban

        BannedDisconnected --> Disconnected : set_ban(delete规范键) / clear_banned_addresses / 过期(ban_until<=now)
        BannedDisconnected --> ConnectedFull : 白名单节点绕过 is_addr_banned 立即重连(FIND-NET-04!)
    }

    state "Sync/IBD 与 BanList 持久化" as SyncAndBan {
        IBD_True --> IBD_False : 任一tip时间戳距今<=24h (单向锁存!)
        IBD_False --> IBD_False : truncate(genesis) [绝不回退IBD_True]
        BanInMemory --> BanPersisted : 优雅关闭 Drop / 1h定时 dump -> ban_list.db
        BanInMemory --> BanLost : SIGKILL 强杀(未达1h dump)
    }
```

### 3.2 8 条高危交错违例路径筛查（`PATH-NET-01` ~ `PATH-NET-08`）

对照冻结源码逐行核验，以下 8 条高危交错路径均会打破客户端/测试人员直觉，必须在 `4.B` 中通过独立用例与哨兵断言显式锁定：

| 路径 ID | 高危交错序列 | 违背的直觉不变量 / 隐藏陷阱 | 源码根因定位 | 承接夹具与原子点 |
| :-: | --- | --- | --- | --- |
| **`PATH-NET-01`** | `set_ban("192.0.2.1", "insert", "0xea60", false)` 或 `(true, past_ts)` → `get_banned_addresses()` | **违例**：直觉以为相对 `60s` 1 分钟后过期、过去绝对时间戳立即过期；实则 **`ban_until ≈ 2 * now`（57 年后）**，长期封禁！ | `net.rs:707-718` 传绝对时间戳给 `ban()`，`peer_store_impl.rs:298` 当相对时长再加 `now_ms`（`FIND-NET-01`） | `FG-NET-02`：`NET-OUT-11`；`FG-NET-01`：`NET-IN-10`, `NET-IN-11` |
| **`PATH-NET-02`** | `set_network_active(false)` → 查 `get_peers()` → `add_node(C)` → `set_network_active(true)` → 观察 C 同步 | **双违例**：① 既有 peer 未断连；② 停网期间新连的 C 虽在 `get_peers()` 中，但 `sync_state == null`，即使恢复 `active=true` 仍永不与 C 同步，直到 `remove_node(C)` + 重连！ | `network.rs:1592-1594` 仅写 `AtomicBool`；`protocols/mod.rs:327` 在 `CKBHandler::connected` 短路跳过 `Synchronizer::connected`（`FIND-NET-05`） | `FG-NET-02`：`NET-OUT-23`, `NET-OUT-24` |
| **`PATH-NET-03`** | `whitelist_peers=[B]` 互联 → `set_ban("127.0.0.1", "insert")` → 观察 B → B 重连 | **不对称违例**：B 会被 `set_ban` 立即断开，却在 IP 仍处于 `get_banned_addresses()` 期间绕过检查立刻重连！ | `disconnect_peers_in_ip_range`（`network.rs:1461`）未跳过 `is_whitelist`，而 `accept_peer`（`peer_registry.rs:105`）对白名单跳过 `is_addr_banned`（`FIND-NET-04`） | `FG-NET-05`：`NET-ST-09` |
| **`PATH-NET-04`** | `set_ban("127.0.0.1", "insert", "0x0", true)` → `get_banned_addresses()` → `add_node(B)` → 连续再插入 1023 条 | **可见性与拦截分离**：`ban_until == created_at` 立即不阻断连接（B 成功连入），但列表持续展示该过期项直到第 1024 次 `ban()` 才突然消失！ | `ban_list.rs:51`（严格 `>`）与 `ban_list.rs:38-40, 75-77`（仅每 1024 次 `clear_expires()`）（`FIND-NET-13`） | `FG-NET-02`：`NET-OUT-15`；`FG-NET-04`：`NET-SC-01` |
| **`PATH-NET-05`** | `max_outbound_peers=1`（默认 `disable_block_relay_only=false`）→ 主动 `add_node` B1, B2, B3, B4 → 查 `get_peers()` | **身份伪装违例**：主动拨号的 B2、B3 被归为 `BlockRelayOnly`，在 `get_peers()` 中报告 `is_outbound == false`（看似入站），且总出站达 3 而非 1！ | `peer_registry.rs:123-133` 与 `peer.rs:46-48`（`FIND-NET-08`） | `FG-NET-05`：`NET-OUT-30`, `NET-CFG-04` |
| **`PATH-NET-06`** | 孤立节点冷启(`tip=0`) → 本地 `generate_block` 5 块 → 查 `sync_state()` → `truncate(genesis)` → 优雅重启 | **双反直觉**：① 本地挖 5 块后 `best_known_block_number` 仍为 `"0x0"`（重启前不更新）；② `truncate(genesis)` 后 `ibd` 仍保持 `false` 不回退 `true`！ | `sync/src/types/mod.rs:1011, 1141` 与 `shared.rs:382-394`（`FIND-NET-12`） | `FG-NET-02`：`NET-OUT-19`, `NET-OUT-20` |
| **`PATH-NET-07`** | `set_ban("192.0.2.0/24", "insert")` → `set_ban("192.0.2.1", "delete")`；另 `set_ban("192.0.2.5/24", "insert")` → `set_ban("192.0.2.0/24", "delete")` | 删单个地址 `192.0.2.1` 不会拆掉父网段 `/24`。CKB 0.211.0 会把 `"192.0.2.5/24"` 存成 `"192.0.2.0/24"`，再 `delete("192.0.2.0/24")` 会删掉这条规范键 | `unban_network` 先 `canonicalize_ip_network` 再 `HashMap::remove`；删除 `/32` 仍不会拆分父 `/24` | `FG-NET-02`：`NET-OUT-14` |
| **`PATH-NET-08`** | `set_ban("192.0.2.1", "insert")` → 10 秒后 `SIGKILL` 强杀重启 vs 优雅 `SIGTERM` 重启 → `clear_banned_addresses()` → 优雅重启 | **持久化分叉**：优雅停机经 `Drop` 原子写盘 `ban_list.db`（Ban 与 Clear 均持久）；`SIGKILL` 跳过 `Drop`（且未满 1h tick）导致内存增量丢失 | `dump_peer_store.rs:11, 49-62`；`peer_store_db.rs:233-252` | `FG-NET-03`：`NET-ST-01`, `NET-ST-02` |

---

## 4. 92 原子点 100% 双射合并：域 4 多节点黄金共享夹具架构（`FG-NET-01` ~ `FG-NET-06`）

### 4.1 压缩原理与存量耗时对比基线

- **存量性能痛点**：
  1. `test_cases/issue/test_4702.py:46` 仅验双节点重启后 `get_banned_addresses() == []`，却预挖 **5,500 块**（单文件耗时 > 3 分钟）；
  2. `test_cases/ws/test_ws_port.py`、`test_cases/config/test_listen_address.py`、`test_cases/replace_rpc/test_4309.py` 均硬编码固定端口（`8114/8115/8225`）并夹杂 `time.sleep(3..5)` 盲等，且调用外部 `ckb-cli` 子进程；
  3. 关键接口 `clear_banned_addresses` 为 **0 覆盖**，`set_network_active` 无专项断言，`[network]` 配额/白名单/心跳/发现矩阵近乎空白。
- **域 4 无损合并策略**：所有新套件统一基于 `framework/light_fixture.py` 的动态空闲端口与 deadline 条件轮询（**零裸 `time.sleep`**、**零 `ckb-cli` 强依赖**），将 **92 个原子测试点** 按配置兼容度与拓扑复杂度聚合为 **6 个黄金共享夹具组（`FG-NET-01` ~ `FG-NET-06`）**，常规测试 0–20 块预挖（冷启 1–2s），L0 Smoke 仅需 **1 次双节点轻量启停（~15–22s）**！

### 4.2 6 大黄金共享夹具组总表（92 / 92 唯一主归属精确双射）

> **映射规则**：每个原子点有且仅有 **1 个唯一主归属组**（加总严格等于 **92**，零遗漏、零重复计数）。

| 夹具组 ID | 黄金夹具名称与节点拓扑 | 核心执行编排与一鱼多吃策略 | 主归属原子点精确集合 | 分类分布 (`IN/OUT/SC/ST/CFG`) | 合计 |
| --- | --- | --- | --- | :---: | :-: |
| **`FG-NET-01`**<br>纯参数化协议、入参 7 类边界与 Batch 快跑组 | **`GoldenNetSingleNodeFixture`**<br>1 节点，0 块零预挖，动态空闲端口（`L0` 毫秒级批跑） | 全量 `@pytest.mark.parametrize` 批跑：10 接口协议帧（畸形 JSON/非 UTF-8/标量 `params`/HTTP GET 405）、6 零参边界、4 有参缺参/`Params::Map`/多余参不对称契约、`set_ban` IPv4/IPv6/CIDR/非法地址/非法 command（`FIND-NET-02`）/`ban_time` 溢出与 `Uint64` 编码/`absolute`/`reason`/优先级 `P`、`set_network_active` 布尔边界、`add_node` 内嵌 `/p2p/` 忽略 `params[0]`（`FIND-NET-06`）/尾斜杠/非法 `peer_id`/自连重复不可达/优先级 `P`、`remove_node` 幂等与非法 `peer_id`、10KB/64KB 抗 DoS、混合 Batch | `NET-IN-01` ~ `NET-IN-16`、`NET-IN-18` ~ `NET-IN-25`、`NET-ST-12` | `24 / 0 / 0 / 1 / 0` | **25** |
| **`FG-NET-02`**<br>双节点标准互联、Ban/Clear、激活开关与 `sync_state` 主状态机对账组 | **`GoldenNetPairFixture`**<br>2 节点（支持 TCP+WS 监听），从 `tip=0` 冷启观测 IBD 后线性推进至 20 块，全程挂载 `NetAsserter` | **一条线性双节点状态机 + `NetAsserter` 自动验 `INV-NET-01..04, 06` & `INV-CHAIN-01`**：<br>① 冷启 `tip=0`：`local_node_info` 6 键/11 协议/`score="0x1"`、`get_peers == []`、`get_banned_addresses == []`、`sync_state` 16 键冷启 IBD 精确 Oracle；<br>② 孤立挖 5 块验 `ibd` 翻转与 `best_known == "0x0"`（`FIND-NET-12`），`truncate(genesis)` 验 IBD 单向锁存，重启验 `best_known` 刷新；<br>③ TCP/WS `add_node` 建连（`NET-IN-17`/`OUT-25`）→ 双向 `is_outbound` 对称、`PeerSyncState` 7 键、`ping_peers` 刷新 `last_ping_duration` RTT 与高频缓冲；<br>④ `set_ban` 五参数公式（`FIND-NET-01`）、覆盖更新、Ban 断连（host + CIDR）与重连阻断、`delete` 精确匹配与 CIDR 不拆分、过期项可见但放行、**`clear_banned_addresses` 清空+重连恢复（补齐 0 覆盖！）**；<br>⑤ `set_network_active(false/true)` 不断连+停同步+Ping/Ban 独立+停网期 `add_node` 产生 `sync_state=null` 陷阱（`FIND-NET-05`）+ 反复切换；<br>⑥ `remove_node` 双向清理不写 banlist + 5 轮快速循环重连 + 跨域 `Net×Stats×Chain` 四态对账 | `NET-IN-17`、`NET-OUT-01` ~ `NET-OUT-21`、`NET-OUT-23` ~ `NET-OUT-28`、`NET-ST-05`、`NET-ST-06`、`NET-ST-08`、`NET-ST-10`、`NET-ST-14` | `1 / 27 / 0 / 5 / 0` | **33** |
| **`FG-NET-03`**<br>持久化、Reorg 收敛、3 节点中继、异链自动 Ban 与并发竞态组 | **`GoldenNetTopologyFixture`**<br>2–3 轻节点（0–15 块，含 1 次优雅重启、1 次 `SIGKILL`、1 个异链节点与 1 次受控分叉） | ① `BanList` 优雅重启持久化（含 `clear_banned_addresses` 重启不复活）vs `SIGKILL` 未落盘对比；<br>② `secret_key`（`0o400`）与 `node_id` 跨重启及删除再生；<br>③ 双节点断网（`active=false` + `remove_node`）→ 分叉（12 vs 15 块）→ 恢复重组收敛（`E2E-03`）；<br>④ 3 节点链式拓扑 A↔B↔C 块与交易中继；<br>⑤ 异链 Identify 自动 Ban（5 分钟正常无双加 Bug）与非零 `min_chain_work`/`assume_valid_target` 对照；<br>⑥ 4 线程并发读写 + 拓扑变更竞态 | `NET-OUT-22`、`NET-OUT-29`、`NET-ST-01` ~ `NET-ST-04`、`NET-ST-07`、`NET-ST-11` | `0 / 2 / 0 / 6 / 0` | **8** |
| **`FG-NET-04`**<br>尺度极值、1024 清理、50 地址截断、512 块采样与满块同步组 | **`GoldenNetScaleFixture`**<br>1–2 轻节点（L1）+ 7 节点短命集群 & 520 块同步（L2） | ① 1 条过期 + 1023 条有效精确触发第 **1024 次 `clear_expires()`** 自动清理 + `clear_banned_addresses()`；<br>② 60 条 `public_addresses` + 2 监听验 `MAX_ADDRS = 50` 截断与本地地址优先保留；<br>③ 64KB `reason` 落盘与 `> 2 MiB` Batch HTTP `413` / TCP 断连；<br>④ `~597 KB` 满块经 `submit_block` 跨节点 P2P 同步对齐 `sync_state`；<br>⑤ L2：1 中心 + 6 邻居 CIDR 一次性全断连；520 块同步跨 `TIME_TRACE_SIZE = 512` 验 `fast/normal/low_time` EMA 更新 | `NET-SC-01` ~ `NET-SC-06` | `0 / 0 / 6 / 0 / 0` | **6** |
| **`FG-NET-05`**<br>`[network]` 配额、白名单、`BlockRelayOnly`、发现、心跳与引导模式组 | **`IsolatedNetTopologyConfigFixture`**<br>2–4 轻节点按配置聚类（0 块冷启，极速启停） | 按配置聚类为 **4 组极速 0 块多节点切换**：<br>• **Topo-A（配额 & `BlockRelayOnly`）**：`max_peers=2/max_outbound=1` 与 `1/1` 验入站上限；`max_outbound=1` 对比 `disable_block_relay_only_connection = false`（3 出站含 2 个 `is_outbound=false`）vs `true`（严格 1 出站）；<br>• **Topo-B（白名单 & 冲突）**：`whitelist_only=true` + `whitelist_peers`、`max_peers=0` 突破配额、以及 `set_ban` 断开白名单却允许重连（`FIND-NET-04`）；<br>• **Topo-C（自动发现 & 心跳，L2）**：`bootnodes` 冷启直连、`connect_outbound_interval_secs = 0` vs `2`、`ping_interval_secs = 2` 自动填 RTT、`discovery_local_address = true` vs `false`；<br>• **Topo-D（引导模式，L2）**：`bootnode_mode = true` 高水位入站随机驱逐 | `NET-OUT-30`、`NET-ST-09`、`NET-CFG-03` ~ `NET-CFG-05`、`NET-CFG-08` ~ `NET-CFG-10`、`NET-CFG-12` | `0 / 1 / 0 / 1 / 7` | **9** |
| **`FG-NET-06`**<br>RPC 模块开关、WS/TCP 多传输、监听/公告、协议裁剪与运维配置组 | **`IsolatedNetRpcAndNodeConfigFixture`**<br>1–2 轻节点按配置聚类（0 块冷启 + 负向启动进程校验） | 按配置聚类为 **4 组轻量配置切换**：<br>• **Cfg-R1（多传输 & 限流 & 监听）**：启用 WS/TCP RPC + `rpc_batch_limit=5` + 双 TCP `reuse_tcp_with_ws=true`（vs `false` / 单 WS）→ 10 接口 HTTP/WS/TCP 一致、Batch 限流、监听派生与端口冲突拒启；<br>• **Cfg-R2（`Net` 模块禁用 & 协议裁剪）**：移除 `rpc.modules` 中 `"Net"` → 10 接口畸形/合法均返 `-4` 且后台 P2P 仍同步；`support_protocols = []` / 无 `Ping` / 含 `"Alert"` / 无 `Relay` 四态验证；<br>• **Cfg-R3（L2 地址 & 路径 & 运维项）**：`public_addresses` 公网/私网过滤与异 ID `exit(1)`；自定义 `network.path`；`header_map`；`max_send_buffer`/`channel_size`/`deny_unknown_fields`；<br>• **Cfg-R4（L2 代理 & Onion 容错）**：非法 `proxy_url` 拒启、端口 0 拒启、无 Tor 优雅降级 | `NET-IN-26`、`NET-ST-13`、`NET-CFG-01`、`NET-CFG-02`、`NET-CFG-06`、`NET-CFG-07`、`NET-CFG-11`、`NET-CFG-13` ~ `NET-CFG-16` | `1 / 0 / 0 / 1 / 9` | **11** |
| **总计** | **6 类轻量黄金夹具组** | **全量 0–20 块动态端口 + 零裸 `sleep`** | **覆盖全部 `NET-*` 原子点（0 遗漏、0 重复）** | **`26 / 30 / 6 / 14 / 16`** | **92** |

### 4.3 硬性数学校验（100% 双射）

- **按夹具组加总**：`25 (FG-NET-01) + 33 (FG-NET-02) + 8 (FG-NET-03) + 6 (FG-NET-04) + 9 (FG-NET-05) + 11 (FG-NET-06) = 92`。
- **按类别横向加总**：
  - `IN`：`24 + 1 + 0 + 0 + 0 + 1 = 26`；
  - `OUT`：`0 + 27 + 2 + 0 + 1 + 0 = 30`；
  - `SC`：`0 + 0 + 0 + 6 + 0 + 0 = 6`；
  - `ST`：`1 + 5 + 6 + 0 + 1 + 1 = 14`；
  - `CFG`：`0 + 0 + 0 + 0 + 7 + 9 = 16`；
  - 合计：`26 + 30 + 6 + 14 + 16 = 92`。
- **双向集合校验**：`⋃(FG-NET-01..06) == ALL_92_NET_IDS` 且两两交集 `FG-NET-i ∩ FG-NET-j == ∅`。

---

### 4.4 L0 / L1 / L2 三级回归分布与耗时目标

| 回归级别 | 触发时机 | 纳入夹具组与原子点子集 | 增量点数 | 累计覆盖数（占比） | 启停拓扑成本 | 预估总耗时 | 对比存量提速收益 |
| --- | --- | --- | :-: | :---: | --- | :-: | --- |
| **L0 Smoke**（PR 门禁） | 每次 PR 提交 / 合并前 | `FG-NET-01` 全量（25）+ `FG-NET-02` 快路径（24：`NET-IN-17`, `NET-OUT-01..18, 23, 25..28`） | **+49** | **49 / 92**（**53.3%**） | 1 对轻节点（0–5 块） | **~15–22s** | 覆盖全部 10 接口（含补齐 `clear_banned_addresses` 与 `set_network_active`），耗时不到原 `test_ws_port.py` 单文件一半 |
| **L1 Core**（发版必跑） | Release / RC / 主干合并 | L0 全部（49）+ `FG-NET-02` 余项（9）+ `FG-NET-03` 全量（8）+ `FG-NET-04` 核心（4：`NET-SC-01,02,05,06`）+ `FG-NET-05` 核心（5：`NET-OUT-30`, `NET-ST-09`, `NET-CFG-03..05`）+ `FG-NET-06` 核心（6：`NET-IN-26`, `NET-ST-13`, `NET-CFG-01,02,06,11`） | **+32** | **81 / 92**（**88.0%**） | ~10 次 0–20 块轻量多实例 | **~55–80s** | 远低于单个存量 `test_4702.py`（5,500 块 >180s），却覆盖域 4 近 90% 全部契约、持久化、Reorg 与核心配置 |
| **L2 Full**（全量/夜间） | Nightly / 全量矩阵 | L1 全部（81）+ `FG-NET-04` 重压（2：`NET-SC-03,04`）+ `FG-NET-05` 扩展（4：`NET-CFG-08..10,12`）+ `FG-NET-06` 扩展（5：`NET-CFG-07,13..16`） | **+11** | **92 / 92**（**100.0%**） | +6 次启停（含 7 节点与 520 块同步） | **~95–135s** | 100% 原子点全闭合，零盲等、零固定端口冲突 |

---

## 5. `4.B` 实现阶段父子 Issue 拆分蓝图（1 夹具组 = 1 叶子 Issue = 1 零冲突小 PR）

所有执行叶子 Issue 均挂载于域 4 父 Issue **`#18`**（或新建 `4.B` 实现汇总子 Issue）下，严格遵守 [`docs/test-design/leaf-issue-template.md`](../leaf-issue-template.md) 模板 B 与「**并行叶子零文件冲突**」纪律。

### 5.1 执行依赖 DAG

```mermaid
flowchart LR
    A58["#58 [4.A] Net RPC 六维分析与域总图"] --> B0["4.B.0 域4底座: net_asserter + 多节点轻夹具 + ckb.toml.j2 补齐"]
    B0 --> B1["4.B.1 FG-NET-01: 参数协议与Batch 25点 (L0)"]
    B0 --> B2["4.B.2 FG-NET-02: 双节点主状态机与同步对账 33点 (L0+L1)"]
    B0 --> B3["4.B.3 FG-NET-03: 持久化/Reorg/3节点/并发 8点 (L1)"]
    B0 --> B4["4.B.4 FG-NET-04: 尺度极值/1024/512块/满块 6点 (L1+L2)"]
    B0 --> B5["4.B.5 FG-NET-05: 配额/白名单/发现/心跳配置 9点 (L1+L2)"]
    B0 --> B6["4.B.6 FG-NET-06: Net禁用/WS-TCP/监听/协议/运维配置 11点 (L1+L2)"]
    B1 --> B7["4.B.7 域4收口验收: 92/92矩阵严格检查与存量回归整理"]
    B2 --> B7
    B3 --> B7
    B4 --> B7
    B5 --> B7
    B6 --> B7
```

> **并行度优势**：`4.B.0` 合入后，**`4.B.1` ~ `4.B.6` 全部 6 个叶子 Issue 可 100% 无冲突并行推进**（各独占 `test_cases/net_v2/` 下独立测试文件，零共享文件写入冲突），最后由 `4.B.7` 统一执行 `check_test_design_matrix.py --strict`（92/92 覆盖校验）与真节点 L0/L1/L2 全量验收。

### 5.2 `4.B` 叶子 Issue 精确拆分表

| 叶子编号 | 建议 GitHub Issue 标题 | 前置依赖 (`Blocked by`) | 精确允许修改/新增文件白名单（零冲突隔离） | 覆盖原子点 ID 与数量 | L0/L1/L2 标记 | 真节点耗时预算 | 同步修复 / 清理要点 |
| :-: | --- | --- | --- | --- | :-: | :-: | --- |
| **`4.B.0`** | `[4.B.0][Impl] 建设域 4 对账器 net_asserter、轻量多节点夹具底座与 ckb.toml.j2 网络配置变量补齐` | `#58`（本文） | • `framework/net_asserter.py`<br>• `test_cases/net_v2/__init__.py`<br>• `test_cases/net_v2/conftest.py`<br>• `source/template/ckb/v200/ckb.toml.j2`（补齐 `connect_outbound_interval_secs`、`support_protocols`、`disable_block_relay_only_connection`、`discovery_announce_check_interval_secs`、`network.path`、`max_send_buffer`、`channel_size`、`[network.sync.header_map]` 等条件变量，保持默认渲染 100% 向后兼容） | 底座支撑全量 **92** 点与 `INV-NET-01..07` | `L0` 底座 | 单测 < 2s；双节点夹具冒烟 ≤ 8s | 消除 `test_node.get_peer_address()` 盲取 `addresses[0]` 隐患；提供零盲等 deadline 轮询 helper |
| **`4.B.1`** | `[4.B.1][Impl] 落地 FG-NET-01 Net RPC 10 接口全量参数化协议、边界与 Batch 套件（25 点）` | `4.B.0` | • `test_cases/net_v2/test_net_params_and_protocol.py` | **25 点**：`NET-IN-01..16`, `18..25`、`NET-ST-12` | **L0 (25)** | ≤ 8s（单节点 0 块零预挖） | 锁定 `FIND-NET-02`（`got {address}`）、`FIND-NET-03`、`FIND-NET-06`（内嵌 `/p2p/` 忽略 `params[0]`） |
| **`4.B.2`** | `[4.B.2][Impl] 落地 FG-NET-02 双节点标准互联、Ban/Clear、激活开关与 sync_state 主状态机套件（33 点）` | `4.B.0` | • `test_cases/net_v2/test_net_lifecycle_and_sync.py` | **33 点**：`NET-IN-17`、`NET-OUT-01..21`, `23..28`、`NET-ST-05, 06, 08, 10, 14` | **L0 (24) + L1 (9)** | L0 ≤ 14s；L1 全量 ≤ 28s | 补齐 `clear_banned_addresses` 0 覆盖与 `set_network_active` 专项断言；锁定 `FIND-NET-01`（`@pytest.mark.known_ckb_bug`）、`FIND-NET-05`、`FIND-NET-12` |
| **`4.B.3`** | `[4.B.3][Impl] 落地 FG-NET-03 BanList 持久化、Reorg 收敛、3 节点中继、异链自动 Ban 与并发套件（8 点）` | `4.B.0` | • `test_cases/net_v2/test_net_persistence_reorg_and_concurrency.py` | **8 点**：`NET-OUT-22, 29`、`NET-ST-01..04, 07, 11` | **L1 (8)** | ≤ 25s（0–15 块轻拓扑） | 覆盖优雅重启 vs `SIGKILL` 对比及 `E2E-03` 双节点分叉收敛对账 |
| **`4.B.4`** | `[4.B.4][Impl] 落地 FG-NET-04 1024 Ban 自动清理、50 地址截断、512 块采样与满块同步尺度套件（6 点）` | `4.B.0` | • `test_cases/net_v2/test_net_scale_and_limits.py` | **6 点**：`NET-SC-01..06` | **L1 (4) + L2 (2)** | L1 ≤ 20s；L2 含 520 块同步 ≤ 45s | 严格纯黑盒 RPC + 多节点实现，绝不构造底层 Tentacle 原始帧 |
| **`4.B.5`** | `[4.B.5][Impl] 落地 FG-NET-05 [network] 配额、白名单、BlockRelayOnly、发现、心跳与引导模式套件（9 点）` | `4.B.0` | • `test_cases/net_v2/test_net_topology_configs.py` | **9 点**：`NET-OUT-30`、`NET-ST-09`、`NET-CFG-03..05, 08..10, 12` | **L1 (5) + L2 (4)** | L1 ≤ 18s；L2 ≤ 35s（0 块冷启） | 锁定 `FIND-NET-04`（白名单 Ban 断连可重连）与 `FIND-NET-08`（`BlockRelayOnly` `is_outbound=false`） |
| **`4.B.6`** | `[4.B.6][Impl] 落地 FG-NET-06 Net 禁用、WS/TCP 多传输、监听/公告、协议裁剪与运维配置套件（11 点）` | `4.B.0` | • `test_cases/net_v2/test_net_rpc_and_node_configs.py` | **11 点**：`NET-IN-26`、`NET-ST-13`、`NET-CFG-01, 02, 06, 07, 11, 13..16` | **L1 (6) + L2 (5)** | L1 ≤ 18s；L2 ≤ 32s（0 块冷启） | 锁定 `Net` 禁用 `-4` 最高优先级与 `Sync`/`Identify` 强制加载 |
| **`4.B.7`** | `[4.B.7][Impl] 域 4 全量 92/92 矩阵严格验收、存量重型 Net 用例整理与 L0/L1/L2 实测基线回填` | `4.B.1` ~ `4.B.6` 全部合入 | • `docs/test-design/domains/net.md`（回填实测第 6 节）<br>• 存量冗余慢用例标注与整理 | 全量 **92 / 92** 原子点闭环验收 | `L0` + `L1` + `L2` | L0 ≤ 22s；L1 ≤ 80s；L2 ≤ 135s | 保留历史专项回归（`test_5168`/`test_5277`/`test_5309`/`test_security_boundary_regressions`/`test_alert_removal`），为新 CI 门禁建立 `domain_net` 标记 |

### 5.3 域 4 实现阶段 DoD 统一门禁

每个 `4.B.*` 小 PR 合并前除满足 [`leaf-issue-template.md`](../leaf-issue-template.md) 模板 B 的 DoD 外，必须满足以下 5 条域级硬门禁：
1. **原子点反标 100% 可机检**：每条 pytest 用例必须使用 `@pytest.mark.atomic_ids("NET-...", ...)` 显式反标所覆盖的原子点 ID，经 `python3 scripts/check_test_design_matrix.py --strict` 校验 `0 errors, 0 warnings`。
2. **严守跨仓边界**：严禁在 `test_cases/net_v2/` 中引入底层 Tentacle / Molecule P2P 原始帧构造逻辑；所有测试均通过标准 JSON-RPC、TOML 配置与真实 `ckb` 多进程驱动。
3. **代码规范与零盲等**：全部新增代码通过 `.pylintrc`（`max-args=5`、`max-line-length=100`），全部端口动态分配，严禁裸 `time.sleep()` 盲等。
4. **已知 CKB 缺陷显式标定**：涉及 `FIND-NET-01`（`set_ban` 双加 `now_ms`）与 `FIND-NET-02`（`got {address}`）的现状锁定用例必须标注 `@pytest.mark.known_ckb_bug("FIND-NET-XX")` 并在 docstring 注明上游修复后应翻转的目标断言。
5. **真节点实跑证据（`prove-it-works`）**：PR 正文必须贴出真实本地 `pytest -m "domain_net and ..."` 命令、退出码、通过数、耗时与 `ckb --version` 输出（经 `CKB_BIN_PATH` 注入，严禁泄露本机绝对路径）。

---

## 6. Domain 4 实测验收与 `explain-the-number` 耗时基线对比

> **验收归属**：`gpBlockchain/ckb-py-integration-test#96`（`[4.B.7][Impl]`，合入 `rewrite/blackbox-v2`）
> **实测 CKB 节点版本**：`ckb 0.210.0 (2488774-dirty 2026-11-05)`（经 `CKB_BIN_PATH` 环境变量注入，零本机路径硬编码）

### 6.1 `92 / 92 (100.0%)` 原子点闭环与夹具双射核验

执行 `python3 scripts/check_test_design_matrix.py --strict`（`exit 0`），结果如下：

- `decisions.tsv` 结构校验通过（6 列 TAB 分隔、无空时间戳）；
- 域 4 `NET-*` 原子点定义与覆盖精确闭合：**`92 / 92 (100.0%)`**，**`0 errors`**、**`0 warnings`**，零缺失、零重复；
- 6 个可执行文件与第 4.2 节蓝图保持 100% 唯一主归属双射（两两交集为空）：
  - `test_net_params_and_protocol.py`（`FG-NET-01`）：**25** 点（102 项 pytest 用例，全 L0）
  - `test_net_lifecycle_and_sync.py`（`FG-NET-02`）：**33** 点（33 项 pytest 用例：24 L0 + 9 L1）
  - `test_net_persistence_reorg_and_concurrency.py`（`FG-NET-03`）：**8** 点（8 项 pytest 用例，全 L1）
  - `test_net_scale_and_limits.py`（`FG-NET-04`）：**6** 点（6 项 pytest 用例：4 L1 + 2 L2）
  - `test_net_topology_configs.py`（`FG-NET-05`）：**9** 点（9 项 pytest 用例：5 L1 + 4 L2）
  - `test_net_rpc_and_node_configs.py`（`FG-NET-06`）：**11** 点（9 项 pytest 用例：4 L1 覆盖 6 点 + 5 L2 覆盖 5 点）
  - 三级分层精确对齐第 4.4 节：L0 **49 / 92**（53.3%）、L0+L1 **81 / 92**（88.0%）、全量 L0+L1+L2 **92 / 92**（100.0%）；
- 代码规范全绿：`black --check` 全部 `test_cases/net_v2/`、`framework/net_asserter.py` 及改动 Python 文件 100% 通过；`pylint --rcfile=.pylintrc --disable=bad-plugin-value` 评分 **`10.00/10`**。

### 6.2 分级真节点实跑与全仓回归验收基线

| 验收套件 / 门禁 | 实跑 pytest 命令（均经 `CKB_BIN_PATH` 注入） | 用例通过数 | 覆盖原子点（占比） | 实测耗时 | 第 4.4 节初估 | 结论 |
| --- | --- | :---: | :---: | :---: | :---: | :-: |
| **L0 Smoke 门禁** | `pytest -m "domain_net and l0_smoke" -v --durations=15 test_cases/net_v2/` | **126 passed**（41 deselected，0 skipped） | **49 / 92**（53.3%） | **45.87s**（加固前 22.96s；含 `NET-OUT-23` 15s `GetHeaders` 物理冷却） | 15–22s | 见 §6.3（剔除 15s 物理冷却后 ~29s，接近估算） |
| **L0 + L1 Core 门禁** | `pytest -m "domain_net and (l0_smoke or l1_core)" -v --durations=15 test_cases/net_v2/` | **156 passed**（11 deselected，0 skipped） | **81 / 92**（88.0%） | **163.47s**（2m43s，基线；加固后 5 受影响文件 153 passed 186.19s） | 55–80s | 见 §6.3 透明分解 |
| **全量 L0 + L1 + L2** | `pytest -v --durations=15 test_cases/net_v2/` | **167 passed**（0 skipped，0 xfailed） | **92 / 92**（100.0%） | **341.08s**（5m41s） | 95–135s | 100% 全绿，见 §6.3 |
| **域 4 底座 Foundation** | `pytest -v --durations=10 test_cases/framework/test_net_foundation.py` | **17 passed**（0 skipped） | 底座 & 对账器 | **18.87s** | ≤ 25s | 达标 |
| **轻量化后的 2 个存量 Net 文件** | `pytest -v --durations=10 test_cases/config/test_listen_address.py test_cases/replace_rpc/test_4309.py` | **2 passed**（0 skipped） | 存量多监听 & GET 405 | **4.54s** | ≤ 10s | 达标 |
| **历史专项回归与归档存量收集** | `pytest --collect-only -q test_cases/v208/test_5277_upgrade_tentacle.py test_cases/v209/test_5168_5271_onion_liveness.py test_cases/v209/test_security_boundary_regressions.py test_cases/v210/test_5309_5314_5324_regressions.py test_cases/feature/test_alert_removal.py test_cases/ws/test_ws_port.py test_cases/issue/test_4702.py` | **41 collected**（0 errors） | 历史回归零破坏 | **0.18s** | — | 零破坏 |

> **联跑捕获并当场修顺的 2 项真实多节点竞态 Flake**：
> 1. **`NET-ST-07`（`test_net_persistence_reorg_and_concurrency.py::test_net_st_07_three_node_linear_relay_blocks_and_tx`）**：原固定调用 `mine_blocks(node_a, 3)` 在高负载下与 `block_assembler` 异步模板刷新竞态，偶发停留在 `proposed` 而未达 `committed`；已改用确定性 `mine_tx_to_state(node_a.client, tx_hash, "committed")` 再同步 B/C 至实际提交高度，彻底根治。
> 2. **`NET-IN-23`（`test_net_params_and_protocol.py::fixture_aux_peer_node`）**：原 `aux_peer_node` 设 `premine_blocks=0` 处于 IBD，当同处 IBD 的 `net_zero_block_node` 拨号建连后，CKB `in_ibd_process`（`getheader with ibd peer`）在握手后约 10ms 主动断连出站会话，偶发早于 `connect_pair` 首次轮询；将 `aux_peer_node` 调整为 `premine_blocks=1` 使其退出 IBD 后完全消除竞态。

### 6.3 `explain-the-number`：L0/L1/L2 实测耗时 Top 瓶颈与 `0.210.0` 实证细节

#### （1）全量 167 项用例实测 **341.08s** 耗时构成透明分解（基于全量 `--durations=15`，零裸 `time.sleep`）

| 耗时分段 | 代表用例（全量 `--durations=15` 实测） | 实测耗时 | 占全量比重 | 根因说明（`explain-the-number`） |
| --- | --- | :---: | :---: | --- |
| **1. L2 重型多节点集群与 520 块同步（5 项 Top 用例）** | `test_net_sc_03_hub_and_six_neighbors_cidr_batch_disconnect`（**38.45s**）、`test_net_cfg_10_discovery_local_address_and_announce_interval`（**23.36s**）、`test_net_sc_04_sync_state_512_block_time_analyzer_quantiles`（**19.23s**）、`test_proxy_onion_and_trusted_proxies_fault_tolerance`（**15.33s**）、`test_net_cfg_08_bootnodes_and_outbound_reconnect_interval`（**14.85s**） | **111.22s** | **32.6%** | 真实 **7 节点**同启 + 6 边建连/CIDR 批量断连重连、3 节点 Tentacle Discovery 真实广播周期、**520 块**真实 P2P 同步跨越 `TIME_TRACE_SIZE=512`、4 实例 Onion/Proxy 容错与 `bootnodes` 自动回连周期 |
| **2. L1 隔离配置矩阵与协议裁剪（4 项多实例用例）** | `test_support_protocols_mandatory_ping_alert_and_relay`（**12.19s**）、`test_listen_addresses_reuse_tcp_with_ws_and_port_conflict`（**12.15s**）、`test_net_cfg_03_inbound_quota_limits` 夹具 setup（**11.53s**）、`test_ops_tuning_and_deny_unknown_fields`（**8.10s**）+ `test_sync_header_map_limits_and_invalid_memory_limit`（**8.06s**） | **52.03s** | **15.3%** | 每项用例需独立启停 2–4 个不同 `[network]` 配置的 CKB 进程（含负向启动失败退出校验与端口冲突检测），含 `lsof` PID 归属核验与优雅 `SIGTERM` 落盘 |
| **3. L1 持久化、分叉重组、3 节点中继与满块同步** | `test_net_st_07_three_node_linear_relay_blocks_and_tx`（**9.36s**）、`test_net_st_14_sync_state_cross_domain_four_checkpoints`（**7.82s**）、`test_net_sc_06_full_597kb_block_p2p_sync_reconciliation`（**7.25s**）、`test_net_st_01` / `test_net_st_04` / `test_net_out_22`（离线 mainnet 节点冷启）等 | **~55s** | **~16.1%** | 真实优雅停机 `ban_list.db` 落盘重启、`SIGKILL` 强杀对比、双节点 12 vs 15 块分叉 Reorg、~597 KB 满块跨节点同步与离线 mainnet `min_chain_work` 实测 |
| **4. L0 Smoke 全部 126 项 + 其余 L1/L2 轻用例** | `FG-NET-01` 102 项参数协议边界 + `FG-NET-02` 24 项 L0 双节点主状态机（加固后 L0 单独实跑 **45.87s**，其中 `test_net_out_23` 占 16.89s 遵循 CKB 15s 每 peer `GetHeaders` 冷却；加固前基线 22.96s）+ 其余约 25 项配置/拓扑用例 | **~122.8s** | **~36.0%** | L0 仅启 1 对双节点 + 1 个 0 块节点（+1 块辅助对端）即覆盖全部 10 个 Net RPC 的 49/92 点；L1/L2 较 §4.4 初估偏高系因多实例隔离启停次数（全量共启停 45+ 个独立 CKB 进程）与真实 P2P 握手/优雅退出耗时叠加所致，全程零裸 `time.sleep` |

#### （2）真实 CKB `0.210.0` 实证行为补充（已全部固化进 `test_cases/net_v2/`）

1. **RFC 5737 文档网段被 `is_reachable()` 过滤（`NET-SC-02`, `NET-CFG-07`）**：在 CKB `0.210.0` 实测中，`public_addresses` 的 `is_reachable()` 不仅静默过滤回环（`127.0.0.0/8`）与 RFC 1918 私网（`192.168.0.0/16`），也过滤 **RFC 5737 文档保留网段**（`192.0.2.0/24`、`198.51.100.0/24`、`203.0.113.0/24`）；有效公网宣告用例须使用全局可路由单播 IPv4（如 `93.184.216.x`）。另当公网 `public_addresses` 内嵌异节点 `peer_id` 时，`std::process::exit(1)` 在 `chain genesis hash` 输出后立即终止（退出码 `1`，区别于 TOML 解析失败退出码 `65`），早于异步日志落盘。
2. **`network.path` 受 `CKBAppConfig::derive_options` 锚定于 `<data_dir>/network`（`NET-CFG-13`）**：在 CKB `0.210.0` 中，单独配置 `[network].path = "custom_net"` 可正常通过 TOML 解析，但 `CKBAppConfig::derive_options` 无条件将网络持久化目录锚定在 `<data_dir>/network`（不创建 `<ckb_dir>/custom_net`）；只有同时调整顶层 `data_dir`（如 `data_dir = "custom_data"`）才会将 `secret_key` 与 `peer_store/{addr_manager,ban_list,anchors}.db` 迁移至 `<ckb_dir>/custom_data/network/` 并跨重启持久保留 `node_id` 与 `ban_list.db`。
3. **双 IBD 节点互连触发 `in_ibd_process` 自动断连**：两个均处 IBD（`tip=0`）的节点主动拨号后，被动方回复 `InIBD`，主动方 `ckb_sync::synchronizer::in_ibd_process` 会在约 10ms 内断开出站会话；需稳定建连的多节点夹具须保证被拨号方至少预挖 1 块退出 IBD。
4. **Onion 端口 `0` 优雅降级（`NET-CFG-16`）**：配置 `onion.listen_on_onion = true` 且 `onion.p2p_listen_address = "127.0.0.1:0"` 时，CKB `0.210.0` 记录 `p2p_listen_address's port shouldn't be 0` 日志并保持主节点 P2P/RPC 正常运行，不崩溃退出。
5. **`set_network_active(true)` 恢复后的静止链 vs 新广播追平与同 tip 15s `GetHeaders` 去重避让（`NET-OUT-23`, `NET-ST-05`）**：在 CKB `0.210.0` 实测中，停网（`active=false`）期间对端发出的 `CompactBlock` 广播已被丢弃，故稳定态连接恢复 `active=true` 后在无新块产出的静止链上不会主动拉取积压块（A 维持停网高度）；一旦对端挖出并广播新块（如第 9 块），A 命中 `UnknownParent` 触发 `send_getheaders_to_peer` 无需重连即通过既有会话一次性追平全部积压与新块。对相同 tip / 相同 `GetHeaders` 请求存在 15s 去重拦截（`Last get_headers request to peer ... is less than 15s; Ignore it.`；当 tip 已推进、请求哈希变化时可更早追平，用例仍保守保留 15s 避让窗以保障跨轮稳定性，并显式拆段断言、不用隐式 `if` 掩盖）。

### 6.4 `subtract-before-you-add`：存量 Net 用例整理与留存清单

> **域 4 显式 pytest 选择器说明**：`pytest -m "domain_net"`（及分级 `l0_smoke` / `l0_smoke or l1_core`）作为域 4 的显式 pytest 选择器用于按需门禁回归，不强行替换仓库默认 `Makefile` 入口。

| 存量文件 | 处置策略 | 整理前痛点 | 整理后状态与验证结果 |
| --- | :---: | --- | --- |
| `test_cases/config/test_listen_address.py` | **轻量化迁移至 `light_dev_node`** | 硬编码端口 `8118/8119/8115/8116`、重复调用 `prepare()` 两次、失败无清理且不认 `CKB_BIN_PATH` | 一次性分配 3 个互异空闲端口 + 0 块 `light_dev_node` + 严格比对去除 `/p2p/` 后的 `{2 TCP + 2 WS}` 去重集合；保持 `TestListenAddress::test_listen_address` 兼容名；实测 **`1 passed`（1.65s）**，`pylint 10.00/10` |
| `test_cases/replace_rpc/test_4309.py` | **轻量化迁移至 `light_dev_node`** | 硬编码端口 `8114/8115`、外部 `curl` 子进程且不认 `CKB_BIN_PATH` | 动态空闲端口 + 0 块 `light_dev_node` + 纯 Python `requests.get` 断言 405；实测 **`1 passed`（2.83s）**，`pylint 10.00/10` |
| `test_cases/ws/test_ws_port.py` | **标注归档留存（显式 `-m domain_net` 接管）** | 硬编码端口 `8114-8116`/`8225-8299`、`time.sleep(3..5)` 盲等与外部 `ckb-cli` 强依赖 | 顶部补充归档说明指向 `test_cases/net_v2/`（`pytest -m "domain_net"`；L0 含 `NET-IN-17`/`OUT-02,05,25..27`，L1 含 `NET-ST-07`/`CFG-06`），原类与用例零破坏留存（`6 collected`） |
| `test_cases/issue/test_4702.py` | **标注归档留存（显式 `-m domain_net` 接管）** | 预挖 **5,500 块**（单文件 > 3 分钟）、固定端口与 `exec_with_exec` 合约依赖 | 顶部补充归档说明（通用 Ban/重启持久化已由 `FG-NET-02`/`FG-NET-03` 覆盖），保留 `#4702` VM Ctrl-C 专项参考（`1 collected`） |
| `test_cases/v208/test_5277_upgrade_tentacle.py`<br>`test_cases/v209/test_5168_5271_onion_liveness.py`<br>`test_cases/v209/test_security_boundary_regressions.py`<br>`test_cases/v210/test_5309_5314_5324_regressions.py`<br>`test_cases/feature/test_alert_removal.py` | **原样 100% 保留（零改动）** | 历史 PR 专项回归（Tentacle 升级 / 真实 Tor Onion 存活 / PR #5219 安全边界 / v210 回归 / Alert 移除双版本测试） | 全部零改动保留，`pytest --collect-only` **34 collected（0 errors）**，非域 4 套件 100% 零破坏 |
