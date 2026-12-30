# CKB Net RPC 10 接口与 `[network]` 配置源码级黑盒测试分析文档

> **用例定位**：原子点末列列出实际 pytest 节点、参数及关键断言；同一行的各个分支共同验证该点。[读取与校验](../verify-ckb-py.md#case-links)。存量审计和 FG 规划不是当前用例清单。

> **文档性质**：终版域内组合接口黑盒测试分析卡（`docs/test-design/rpc/net_and_sync_control.md`），对应 `gpBlockchain/ckb-py-integration-test` Issue #58（`[4.A][Analysis]`；Parent: `#18`），严格对齐 [`docs/test-design/methodology.md`](../methodology.md) 与域 2 样板卡 [`docs/test-design/rpc/tx_pool_ops_and_estimation.md`](./tx_pool_ops_and_estimation.md)。  
> **覆盖范围（10 个 Net RPC 方法 + `[network]` 核心配置项 + 真实多节点黑盒管控）**：
> - **只读视图（4 方法）**：`local_node_info`、`get_peers`、`get_banned_addresses`、`sync_state`
> - **网络与拓扑管控（6 方法）**：`clear_banned_addresses`、`set_ban`、`set_network_active`、`add_node`、`remove_node`、`ping_peers`
> - **跨仓边界声明（Out of Scope）**：本文仅覆盖 Layer 2 Net RPC 契约、Layer 1 `[network]`/`[rpc]` 配置生效及真实多节点进程互联管控；**Layer 3 底层 Tentacle P2P 协议消息/状态机/畸形帧构造测试归属 Rust `ckb-acceptance-tests`，本文严禁设计任何底层 P2P 原始帧测试点**。  
> **分析日期**：2026-12-23  
> **所属状态域**：**域 4（Net RPC 与多节点同步管控域 `NET`）**（关联域总图 [`docs/test-design/domains/net.md`](../domains/net.md)）  
> **挂钩跨接口不变量**：`INV-NET-01`、`INV-NET-02`、`INV-NET-03`、`INV-NET-04`、`INV-NET-05`、`INV-NET-06`、`INV-NET-07`、`INV-CHAIN-01`  
> **挂钩黄金闭环**：`E2E-03`、`E2E-05`  
> **严格溯源**：本文全部入参反序列化规则、出参 Schema、错误码、时间公式、Ban/Whitelist 交互、网络激活开关、`sync_state` 计算与 `[network]` 配置行为均直接核验自冻结源码基线 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 与目标测试仓源码。

---

## 1. 接口契约与源码基线

### 1.1 源码与测试仓库基线

| 仓库 / 来源 | 分支 / 标签 | Commit SHA | 用途与差异说明 |
| --- | --- | --- | --- |
| `nervosnetwork/ckb`（公开基线） | `develop`（`v0.211.0`） | `81a97850650efb68620ae9796b52d5b3c56fd60a` | 主源码核验基线（全文所有 Rust 路径与行号均核验自该精确提交；`ipnetwork 0.20.0`、`tentacle 0.7.6`、`tentacle-multiaddr 0.3.7`） |
| `nervosnetwork/ckb-py-integration-test`（存量覆盖基线） | `0.211.0`（`rewrite/blackbox-v2` 起点） | `64c34a248d2e5559f2cd06260df44e1ee9725efb` | 全仓存量 `test_cases/` Gap 审计、`framework/rpc.py` 与 `ckb.toml.j2` 封装瓶颈审计基线 |
| `gpBlockchain/ckb-py-integration-test`（目标落仓基线） | `rewrite/blackbox-v2` | `origin/rewrite/blackbox-v2` | 统一方法论、域图谱与 `check_test_design_matrix.py --strict` 门禁基线 |

> **注**：下文未特别标注仓库的源码路径均指 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a`；核心核验文件包括 `rpc/src/module/net.rs`、`rpc/src/service_builder.rs`、`rpc/src/error.rs`、`rpc/src/server.rs`、`util/jsonrpc-types/src/net.rs`、`network/src/network.rs`、`network/src/peer.rs`、`network/src/peer_registry.rs`、`network/src/peer_store/{mod.rs,peer_store_impl.rs,ban_list.rs,peer_store_db.rs,types.rs}`、`network/src/protocols/{mod.rs,support_protocols.rs,ping.rs,identify/mod.rs,discovery/mod.rs}`、`network/src/services/{outbound_peer.rs,dump_peer_store.rs,protocol_type_checker.rs}`、`sync/src/{lib.rs,types/mod.rs}`、`shared/src/shared.rs`、`util/constant/src/sync.rs`、`util/app-config/src/configs/{network.rs,rpc.rs}`、`util/launcher/src/lib.rs`。

---

### 1.2 RPC 模块归属、开关、传输层与协议边界

全部 10 个接口统一注册在 `NetRpc` trait（`rpc/src/module/net.rs:23-545`），挂载于 `rpc.modules` 的 **`"Net"`** 模块（`rpc/src/service_builder.rs:100-112`）：

| RPC 方法名 | 读写属性 | 源码定义与实现位置 | 参数特征（宏层不对称） | 默认 `ckb.toml` 启用 | 废弃状态 |
| --- | :---: | --- | --- | :---: | :---: |
| **`local_node_info`** | `View` | `rpc/src/module/net.rs:81-82, 556-582` | 0 参（多余参数报 `-32602`） | 是 | 非废弃 |
| **`get_peers`** | `View` | `rpc/src/module/net.rs:225-226, 584-670` | 0 参（多余参数报 `-32602`） | 是 | 非废弃 |
| **`get_banned_addresses`** | `View` | `rpc/src/module/net.rs:259-260, 672-684` | 0 参（多余参数报 `-32602`） | 是 | 非废弃 |
| **`clear_banned_addresses`** | `Mutator` | `rpc/src/module/net.rs:286-287, 686-689` | 0 参（多余参数报 `-32602`） | 是 | 非废弃 |
| **`set_ban`** | `Mutator` | `rpc/src/module/net.rs:335-343, 691-731` | 2 必填 + 3 尾部 `Option`（**静默忽略第 6+ 多余位置参数**） | 是 | 非废弃 |
| **`sync_state`** | `View` | `rpc/src/module/net.rs:386-387, 733-774` | 0 参（多余参数报 `-32602`） | 是 | 非废弃 |
| **`set_network_active`** | `Mutator` | `rpc/src/module/net.rs:419-420, 776-779` | 1 必填 `bool`（多余参数报 `-32602`） | 是 | 非废弃 |
| **`add_node`** | `Mutator` | `rpc/src/module/net.rs:479-480, 781-803` | 2 必填 `String`（多余参数报 `-32602`） | 是 | 非废弃 |
| **`remove_node`** | `Mutator` | `rpc/src/module/net.rs:516-517, 805-811` | 1 必填 `String`（多余参数报 `-32602`） | 是 | 非废弃 |
| **`ping_peers`** | `Mutator` | `rpc/src/module/net.rs:543-544, 813-816` | 0 参（多余参数报 `-32602`） | 是 | 非废弃 |

- **模块禁用统一契约（`-4`）**：若 `rpc.modules` 不包含 `"Net"`，`ServiceBuilder::enable_net` 经 `update_disabled_methods("Net", ...)`（`rpc/src/service_builder.rs:111, 289-303`）注册同步拦截器，**在所有参数反序列化之前**返回 `-4`（`RPCError::RPCModuleIsDisabled`），消息精确为：
  `"RPCModuleIsDisabled: This RPC method is in the module \`Net\`. Please modify \`rpc.modules\` in ckb.toml and restart the ckb node to enable it."`
  **注意**：禁用 `"Net"` RPC 模块仅关闭这 10 个 RPC 接口，**不会关闭 P2P 网络服务本身**（`launcher/src/lib.rs:490-530`）。
- **传输层与体长上限**：支持 HTTP `POST`（`GET` 返 `405 Method Not Allowed`；`axum 0.8.9` 默认 `DefaultBodyLimit = 2 MiB` 返 `413 Payload Too Large`，`rpc.max_request_body_size` 未挂载）、WebSocket（`rpc.ws_listen_address`）、行分隔 TCP（`rpc.tcp_listen_address`，`LinesCodec` 硬编码 `2 MiB`）与 Batch 请求（受 `rpc.rpc_batch_limit` 限制，超限返 `-32602`）。

---

### 1.3 底层完整调用链

```text
HTTP/WS/TCP -> rpc/src/server.rs (2 MiB 上限 / -32700 帧解析 / rpc_batch_limit -32602)
  -> ServiceBuilder 模块开关 (-4 RPCModuleIsDisabled 早于所有反序列化)
  -> #[rpc(openrpc)] 参数反序列化 (-32602):
       • set_ban (含尾部 3 个 Option): 仅接受 Array/None，静默忽略第 6+ 多余位置参数
       • 其余 9 方法 (0 参或无 Option): 严格校验参数个数，多余参数返 -32602

[1] local_node_info()  (rpc/src/module/net.rs:556-582)
  ├─ version: network_controller.version()
  ├─ node_id: network_state.local_peer_id.to_base58() (来自 data/network/secret_key)
  ├─ active: network_state.active.load(Acquire)
  ├─ addresses: network_state.public_urls(MAX_ADDRS=50) (network.rs:363-377)
  │    • 合并 (public_addrs - listened_addrs) ∪ listened_addrs，上限 50 条
  │    • ⚠️ 每条 score 均硬编码为 1 ("0x1")，非文档示例的 "0xff"!
  ├─ protocols: network_state.protocols (11 现役协议，support_versions 均为 ["3"])
  └─ connections: network_controller.connected_peers().len()

[2] get_peers()  (rpc/src/module/net.rs:584-670)
  └─ 遍历 network_state.peer_registry.peers():
       ├─ addresses: HashSet({peer.connected_addr} ∪ peer.listened_addrs)
       │    • score 查 peer_store.addr_manager().get(addr)，缺失默认 1，负分钳制为 0
       ├─ is_outbound: peer.is_outbound() (⚠️ BlockRelayOnly 返回 false!)
       ├─ version: identify_info.client_version 或 "unknown"
       ├─ node_id: extract_peer_id(&peer.connected_addr).to_base58()
       ├─ connected_duration: Instant::now() - peer.connected_time (ms)
       ├─ last_ping_duration: peer.ping_rtt (ms, Option<Uint64> — ⚠️ 实为 RTT 非距上次 pong 耗时!)
       ├─ sync_state: sync_shared.state().peers().state.get(peer_index) -> Option<PeerSyncState>
       │    • inflight_count / can_fetch_count (默认 INIT_BLOCKS_IN_TRANSIT_PER_PEER = 32 = "0x20")
       └─ protocols: peer.protocols (已协商开启的子协议集合，不含 Feeler)

[3] get_banned_addresses()  (rpc/src/module/net.rs:672-684 -> ban_list.rs:75-77)
  └─ peer_store.ban_list().get_banned_addrs()
       • ⚠️ 直接返回 inner.values()，不过滤已过期条目! 过期清理仅每 1024 次 ban() 触发

[4] clear_banned_addresses()  (rpc/src/module/net.rs:686-689 -> peer_store_impl.rs:321-323)
  └─ std::mem::take(&mut self.ban_list)  (清空 inner 并重置 insert_count = 0，不立即写盘)

[5] set_ban(address, command, ban_time, absolute, reason)  (rpc/src/module/net.rs:691-731)
  ├─ address.parse::<IpNetwork>() -> 失败返 -32602 ("Expected `params[0]` ...")
  └─ match command:
       ├─ "insert":
       │    • absolute == true  -> ban_until = ban_time.unwrap_or(0)  (⚠️ 省略/null 得 0 而非 24h!)
       │    • absolute == false/None -> duration = ban_time.unwrap_or(86_400_000)
       │        ban_until = unix_time_as_millis().checked_add(duration) (溢出返 -32602)
       │    • network_controller.ban(ip_network, ban_until, reason.unwrap_or_default()):
       │        1) disconnect_peers_in_ip_range(address, reason) (⚠️ 不检查 !peer.is_whitelist!)
       │        2) peer_store.ban_network(address, ban_until, reason) (peer_store_impl.rs:294-303):
       │             ⚠️ 严重 BUG: ban_network 将第 2 参当作相对 timeout_ms 再次加 now_ms:
       │             stored.ban_until = now_ms.saturating_add(ban_until) !!
       ├─ "delete": peer_store.mut_ban_list().unban_network(&ip_network) (CKB 0.211.0 先归一化键再 HashMap::remove，幂等)
       └─ other: Err(-32602, "... got {address}") (⚠️ BUG: 错误打印 address 而非 command!)

[6] sync_state()  (rpc/src/module/net.rs:733-774)
  ├─ ibd: shared.is_initial_block_download() (shared.rs:382-394，单向锁存: now - tip.ts <= 24h -> 永久 false)
  ├─ assume_valid_target_reached: shared.assume_valid_targets().is_none()
  ├─ assume_valid_target: shared.assume_valid_target_specified().unwrap_or_default()
  ├─ min_chain_work: U256::to_le_bytes()[..16] -> Uint128; reached: shared_best_header >= min_chain_work
  ├─ best_known_block_number/timestamp: state.shared_best_header()
  │    (⚠️ 仅在启动初始化与 P2P insert_valid_header 更新，本地挖块不更新!)
  ├─ orphan_blocks_count: chain_controller.orphan_blocks_len() (孤块数，非交易池 orphan!)
  ├─ inflight_blocks_count: inflight_blocks.total_inflight_count()
  ├─ unverified_tip_number/hash: shared.get_unverified_tip() (下界钳制 >= verified tip)
  ├─ tip_number/hash: active_chain.tip_number() / tip_hash()
  └─ fast_time/normal_time/low_time: TimeAnalyzer (默认 1000/1250/1500 ms，每 512 块 EMA 更新)

[7] set_network_active(state)  (rpc/src/module/net.rs:776-779 -> network.rs:1592-1594)
  └─ network_state.active.store(state, Ordering::Release)
       • ⚠️ 不断开既有连接! 仅在 CKBHandler::{connected,disconnected,received,notify} (protocols/mod.rs:327-390)
         短路跳过 Sync/RelayV3/Time/LightClient/Filter；Ping/Identify/Discovery/add_node/ban 不受拦截!

[8] add_node(peer_id, address)  (rpc/src/module/net.rs:781-803 -> network.rs:379-495)
  ├─ address.parse::<Multiaddr>() -> 失败返 -32602
  ├─ if extract_peer_id(&multiaddr).is_some() -> 直接使用 multiaddr (⚠️ 忽略且不校验 params[0] peer_id!)
  │  else -> format!("{address}/p2p/{peer_id}").parse::<Multiaddr>() -> 失败返 -32602
  └─ network_controller.add_node(addr) -> dial_identify (异步 fire-and-forget，吞 Error::Dial 返 Ok(()))
       • can_dial() 过滤: 无 peer_id / 自连 local_peer_id / 自连 public_addrs / 已在 registry 或 feeler / 正在 dialing

[9] remove_node(peer_id)  (rpc/src/module/net.rs:805-811 -> network.rs:1383-1398)
  ├─ peer_id.parse::<PeerId>() -> 失败返 -32602
  └─ peer_registry.get_key_by_peer_id(&id):
       • 命中 -> disconnect_with_message(session_id, "disconnect manually") -> 触发 SessionClose 清理
       • 未命中 -> 仅记 error 日志，同步返 Ok(())

[10] ping_peers()  (rpc/src/module/net.rs:813-816 -> network.rs:1602-1606 -> protocols/ping.rs:81-114)
  └─ if let Some(mut tx) = ping_controller: let _ = tx.try_send(()) (buffer=2，满或 Ping 禁用均静默返 Ok(()))
       -> PingHandler::poll() -> 对 processing==false 的连接发 PingMessage -> 收 Pong 更新 peer.ping_rtt
```

---

### 1.4 10 接口完整入参契约总表

| 方法名 | 位置 | 参数名 | Rust / JSON 类型 | 必填 | 默认值（省略 / `null`） | 序列化与业务校验要点（源码依据） |
| --- | :-: | --- | --- | :-: | --- | --- |
| `local_node_info` / `get_peers` / `get_banned_addresses` / `clear_banned_addresses` / `sync_state` / `ping_peers` | — | 无参数 | `[]` 或省略 `params` | — | — | 6 个零参方法；传入 `[null]` / `[0]` / `["extra"]` / `{}` 均报 `-32602` |
| `set_ban` | 0 | `address` | `String` | **必填** | 无 | `address.parse::<IpNetwork>()`（`ipnetwork 0.20.0`）；支持 IPv4/IPv6 单 IP（默认 `/32` 或 `/128`）与 CIDR；非法报 `-32602`（`net.rs:699-703`） |
| | 1 | `command` | `String` | **必填** | 无 | 仅允许精确小写 `"insert"` 或 `"delete"`；其他值报 `-32602`（含 Bug：打印 `{address}`，`net.rs:727-729`） |
| | 2 | `ban_time` | `Option<Timestamp>`（`Uint64` hex string \| `null`） | 可选 | `absolute=false/None` 时为 `86_400_000` ms（24h）；`absolute=true` 时为 **`0`** | `0x` 前缀 hex 无符号 64 位整数，禁冗余前导零；相对模式下 `now + ban_time` 溢出 `u64::MAX` 报 `-32602` |
| | 3 | `absolute` | `Option<bool>`（boolean \| `null`） | 可选 | `false`（`net.rs:707`） | 决定 `net.rs` 层是否将 `ban_time` 视为绝对毫秒时间戳（注：下游 `ban_network` 仍存在双加 `now_ms` Bug） |
| | 4 | `reason` | `Option<String>`（string \| `null`） | 可选 | `""`（`net.rs:720`） | 任意合法 UTF-8 字符串，无长度上限截断 |
| `set_network_active` | 0 | `state` | `bool`（boolean） | **必填** | 无 | 严格 JSON 布尔 `true`/`false`，无多余参容忍 |
| `add_node` | 0 | `peer_id` | `String` | **必填** | 无 | 当 `address` 不含 `/p2p/` 时拼接 `{address}/p2p/{peer_id}` 并解析为 `Multiaddr`；若 `address` 已含 `/p2p/` 则**完全忽略不校验**（`net.rs:787-789`） |
| | 1 | `address` | `String` | **必填** | 无 | 先执行 `address.parse::<Multiaddr>()`（`net.rs:782`），支持 `/ip4/.../tcp/...`、`/ws`、`/ip6/...`、`/dns4/...` 等有效 Multiaddr |
| `remove_node` | 0 | `peer_id` | `String` | **必填** | 无 | `peer_id.parse::<PeerId>()`（Base58 multihash），非法报 `-32602`（`net.rs:806-808`）；不存在的合法 `peer_id` 静默返回 `null` |

---

### 1.5 10 接口完整出参 Schema 总表

核验 `util/jsonrpc-types/src/net.rs:46-308`，全部结构体均**未标注** `#[serde(skip_serializing_if)]`，键集合恒定，缺省 `Option` 字段显式输出 JSON `null`。

| 方法名 | Rust 返回类型 | JSON 返回类型 | 字段路径与精确约束（源码依据） |
| --- | --- | --- | --- |
| `local_node_info` | `LocalNode`（`net.rs:47-68`） | `object`（精确 6 键） | `version: String`、`node_id: String`（Base58）、`active: bool`、`addresses: Vec<{address: String, score: Uint64}>`（上限 50，`score` 恒 `"0x1"`）、`protocols: Vec<{id: Uint64, name: String, support_versions: Vec<String>}>`、`connections: Uint64` |
| `get_peers` | `Vec<RemoteNode>`（`net.rs:154-219`） | `array`（元素精确 8 键） | `version: String`（未 Identify 前 `"unknown"`）、`node_id: String`、`addresses: Vec<NodeAddress>`、`is_outbound: bool`（`BlockRelayOnly` 为 `false`）、`connected_duration: Uint64`（ms）、`last_ping_duration: Option<Uint64>`（RTT ms，首 Pong 前 `null`）、`sync_state: Option<PeerSyncState>`（精确 7 键：`best_known_header_hash/number: Option`、`last_common_header_hash/number: Option`、`unknown_header_list_size: Uint64`、`inflight_count: Uint64`、`can_fetch_count: Uint64`）、`protocols: Vec<{id: Uint64, version: String}>` |
| `get_banned_addresses` | `Vec<BannedAddr>`（`net.rs:238-249`） | `array`（元素精确 4 键） | `address: String`（`IpNetwork` CIDR 串，如 `"192.0.2.1/32"`）、`ban_until: Timestamp (Uint64)`、`ban_reason: String`、`created_at: Timestamp (Uint64)` |
| `sync_state` | `SyncState`（`net.rs:253-308`） | `object`（精确 16 键） | `ibd: bool`、`assume_valid_target_reached: bool`、`assume_valid_target: Byte32`、`min_chain_work_reached: bool`、`min_chain_work: Uint128`、`best_known_block_number: BlockNumber (Uint64)`、`best_known_block_timestamp: Timestamp (Uint64)`、`orphan_blocks_count: Uint64`、`inflight_blocks_count: Uint64`、`unverified_tip_number: BlockNumber`、`unverified_tip_hash: H256`、`tip_number: BlockNumber`、`tip_hash: H256`、`fast_time: Uint64`、`normal_time: Uint64`、`low_time: Uint64` |
| `clear_banned_addresses` / `set_ban` / `set_network_active` / `add_node` / `remove_node` / `ping_peers` | `()`（`rpc/src/module/net.rs`） | `null` | 成功恒返回 JSON `null` |

---

## 2. 入参逐字段边界分析表

> 共 **26 个** 原子测试点（`NET-IN-01` ~ `NET-IN-26`）。所有负向用例均严格遵守「单错隔离原则」，除 `NET-IN-15` / `NET-IN-22` / `NET-IN-26` 优先级哨兵外，每条负向点仅注入单个异常维度。

| 测试点 ID | 适用接口 / 目标字段 | 输入构造（JSON-RPC `params` 或 HTTP body） | 等价类 / 边界类型 | 预期行为与精确错误码 / 错误信息特征（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `NET-IN-01` | 全部 10 接口（协议帧层） | 畸形 JSON body、非法 UTF-8 字节流、`params` 为标量（`"abc"` / `123` / `true`）、以及 HTTP `GET /` 请求 | 传输与帧解析异常 | 畸形 JSON / 非 UTF-8 返回 HTTP 200 + code `-32700`（`Parse error`，`rpc/src/server.rs:231-255`）；标量 `params` 返回 `-32600`（`Invalid request`）；HTTP `GET` 返回 `405 Method Not Allowed`（`server.rs:211-216`） | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_01_protocol_framing_and_http_get` `[local_node_info]` `[get_peers]` `[get_banned_addresses]` `[clear_banned_addresses]` `[sync_state]` `[ping_peers]` `[set_ban]` `[set_network_active]` `[add_node]` `[remove_node]` → `http_resp.status_code == 200` + `assert_jsonrpc_error(expected_code)` + `get_resp.status_code == 405` |
| `NET-IN-02` | 6 个零参接口（`local_node_info` / `get_peers` / `get_banned_addresses` / `clear_banned_addresses` / `sync_state` / `ping_peers`） | (a) `params: []` 与完全省略 `params` 字段（`Params::None`）；<br>(b) `params: [null]`、`[0]`、`["extra"]`、`{}` | 零参合法等价类 vs 非法入参 | (a) 全部成功返回对应合法结果；<br>(b) 全部返回 `-32602`（`Invalid params`，`expect_no_params()` 拒绝任何元素与对象） | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_02_zero_param_methods_valid_and_invalid` `[local_node_info]` `[get_peers]` `[get_banned_addresses]` `[clear_banned_addresses]` `[sync_state]` `[ping_peers]` → `assert_jsonrpc_error(-32602)` |
| `NET-IN-03` | 4 个有参接口（`set_ban` / `set_network_active` / `add_node` / `remove_node`） | (a) 缺必填参：`params: []`、省略 `params`、`set_ban(["192.0.2.1"])`、`add_node([peer_id])`；<br>(b) `Params::Map`（如 `{"state": false}`、`{"peer_id": "..."}`） | 缺必填参 & 不支持的 `Params::Map` | 均返回 code `-32602`：`set_ban` 缺参报 `"Missing required parameter \`address\`/\`command\`"`、`Map` 报 `"Invalid params: invalid type map, expect an array or null"`；其余 3 接口经 `params.parse()` 报 `-32602` | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_03_missing_required_and_params_map` `[set_ban_empty]` `[set_ban_omit]` `[set_ban_missing_cmd]` `[set_ban_map]` `[active_empty]` `[active_omit]` `[active_map]` `[add_node_empty]` `[add_node_omit]` `[add_node_missing_addr]` `[add_node_map]` `[remove_node_empty]` `[remove_node_omit]` `[remove_node_map]` → `assert_jsonrpc_error(-32602)` |
| `NET-IN-04` | 4 个有参接口（多余位置参数不对称契约） | (a) `set_ban(["192.0.2.1", "delete", null, null, null, "extra_6th"])`（含尾部 `Option`）；<br>(b) `set_network_active([true, "extra"])`、`add_node([peer_id, addr, "extra"])`、`remove_node([peer_id, "extra"])`（无 `Option`） | 宏层位置参数个数不对称边界 | (a) **成功返回 `null`**（`jsonrpc-utils-macros 0.3.0` 对含尾部 `Option` 签名仅消费前 5 参，静默忽略第 6+ 参）；<br>(b) **严格失败返回 `-32602`**（`params.parse()` 拒绝多余位置参数） | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_04_extra_positional_args_asymmetry` → `assert_jsonrpc_error(-32602)` |
| `NET-IN-05` | `set_ban.address`（IPv4 合法等价类与 CIDR 边界） | `"192.0.2.1"`（无掩码）、`"192.0.2.1/32"`、`"192.0.2.0/24"`、`"10.0.0.0/8"`、非零主机位 `"192.0.2.5/24"`、`"127.0.0.1"`、极宽掩码 `"0.0.0.0/1"`（测完立即 `delete`） | IPv4 单址与 CIDR 等价类 | 全部返回 `null` 并存入 `ban_list`：无掩码自动归一化为 `"/32"`；CKB 0.211.0 会清掉 CIDR 主机位，`"192.0.2.5/24"` 存成 `"192.0.2.0/24"`，`contains()` 覆盖整个 `192.0.2.0-255` 网段 | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_05_set_ban_valid_ipv4_and_cidr` `[ipv4_bare]` `[ipv4_slash32]` `[ipv4_slash24]` `[ipv4_slash8]` `[ipv4_nonzero_host_bits]` `[ipv4_loopback]` `[ipv4_wide_slash1]` → `entry['ban_reason'] == f'v4-{case_id}'` + `net_client.get_banned_addresses() == []` |
| `NET-IN-06` | `set_ban.address`（IPv6 合法等价类与 CIDR 边界） | `"2001:db8::1"`（压缩无掩码）、`"2001:0db8:0000:0000:0000:0000:0000:0001/128"`（全写）、`"2001:db8::/32"`、`"::1"`、IPv4-mapped `"::ffff:192.0.2.1"`、`"::/64"` | IPv6 压缩/全写/CIDR/映射等价类 | 全部返回 `null`；无掩码归一化为 `"/128"`，全写 IPv6 经 `IpNetwork::to_string()` 规范压缩为 `"2001:db8::1/128"`，CKB 0.211.0 会把 IPv4-mapped 地址收成对应的 IPv4 网段，`"::ffff:192.0.2.1"` 存成 `"192.0.2.1/32"` | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_06_set_ban_valid_ipv6_and_cidr` `[ipv6_compressed_bare]` `[ipv6_full_expanded]` `[ipv6_slash32]` `[ipv6_loopback]` `[ipv6_v4_mapped]` `[ipv6_unspec_slash64]` → `entry['ban_reason'] == f'v6-{case_id}'` + `net_client.get_banned_addresses() == []` |
| `NET-IN-07` | `set_ban.address`（非法地址格式与错误类型） | `""`、带端口 `"192.0.2.1:8115"`、Multiaddr `"/ip4/192.0.2.1/tcp/8115"`、域名 `"localhost"`/`"example.com"`、八位组越界 `"256.0.0.1"`、掩码越界 `"192.0.2.1/33"`/`"2001:db8::1/129"`/`"192.0.2.1/-1"`、前后空白 `" 192.0.2.1 "`、非 string（`null`/`0`/`true`/`{}`/`[]`） | `IpNetwork` 解析与类型异常 | 非 string 在 serde 层报 `-32602`；非法字符串在 `net.rs:699-703` 报 `-32602` 且 message 精确匹配 `"InvalidParams: Expected \`params[0]\` to be a valid IP address, got <addr>"`，`ban_list` 零变动 | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_07_set_ban_invalid_address` `[empty_str]` `[ipv4_with_port]` `[multiaddr]` `[hostname_localhost]` `[hostname_domain]` `[octet_overflow]` `[v4_mask_33]` `[v6_mask_129]` `[negative_mask]` `[whitespace_padded]` `[wrong_type_null]` `[wrong_type_int]` `[wrong_type_bool]` `[wrong_type_dict]` `[wrong_type_list]` → `assert_jsonrpc_error(-32602)` |
| `NET-IN-08` | `set_ban.command`（枚举与大小写边界 + `FIND-NET-02` 哨兵） | 合法：`"insert"`、`"delete"`；<br>非法：`"INSERT"`、`"Insert"`、`"DELETE"`、`"add"`、`"remove"`、`"ban"`、`""`、`" insert "`、非 string（`null`/`0`/`true`/`{}`/`[]`） | 命令枚举边界 & 报错文案 Bug 哨兵 | `"insert"`/`"delete"` 返回 `null`；非 string 在 serde 层报 `-32602`；非法字符串在 `net.rs:727-729` 报 `-32602` 且**锁定当前源码 Bug**：message 含 `"Expected \`params[1]\` to be in the list [insert, delete], got <address>"`（误打印 `address` 而非 `command`） | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_08_set_ban_command_enum_and_find_net_02` → `assert_jsonrpc_error(-32602)` |
| `NET-IN-09` | `set_ban.ban_time`（相对模式省略与 `null` 缺省等价） | `[addr, "insert"]`（2 参）、`[addr, "insert", null]`（3 参）、`[addr, "insert", null, false]`（4 参）、`[addr, "insert", null, null, null]`（5 参） | `Option<Timestamp>` 默认 24h 等价类 | 四种写法在 `net.rs:707-712` 完全等价，均取 `DEFAULT_BAN_DURATION = 86_400_000` ms（24h），写入同一 `ban_until` 公式且不报错 | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_09_set_ban_relative_default_24h_equivalence` `[two_args_omit_all-params0]` `[three_args_null_time-params1]` `[four_args_null_time_false-params2]` `[five_args_all_null-params3]` → `assert_jsonrpc_result(net_client.call_full('set_ban', params)) is None` |
| `NET-IN-10` | `set_ban.ban_time`（相对模式 `0` / 常规 / 临界 / `u64::MAX` 溢出） | 设 `absolute = false`（及省略对照）：<br>(a) `"0x0"`；(b) `"0xea60"`（60s）；(c) 临界不溢出值 `hex(u64::MAX - now - 60_000)`；(d) `"0xffffffffffffffff"`（`u64::MAX`） | 相对时长边界与 `checked_add` 溢出防护 | (a)(b)(c) 返回 `null`（其中 (a)/(b) 锁定 `FIND-NET-01` 实况，(c) 在 `ban_network` 经 `saturating_add` 饱和至 `u64::MAX`）；<br>(d) 在 `net.rs:713-717` 被 `checked_add` 拦截报 **`-32602`**（`"relative \`ban_time\` ... overflows"`），`get_banned_addresses()` 保持原状 | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_10_set_ban_relative_time_boundaries_and_overflow` → `assert_jsonrpc_error(-32602)` |
| `NET-IN-11` | `set_ban.ban_time` × `absolute = true`（绝对时间全边界） | 设 `absolute = true`：<br>(a) `ban_time = null`；(b) `"0x0"`；(c) 过去时间戳 `hex(now - 60_000)`；(d) 未来时间戳 `hex(now + 60_000)`；(e) `"0xffffffffffffffff"`（`u64::MAX`） | 绝对时间边界 & `FIND-NET-01/03` 哨兵 | 全部返回 `null`：(a)/(b) 在 `net.rs:708` 退化为 `0`（`ban_until == created_at`，非 24h！）；(c)/(d) 锁定 `FIND-NET-01` 实况 `ban_until == created_at + ban_time`；(e) 饱和为 `u64::MAX` | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_11_set_ban_absolute_time_boundaries` → `int(entry_null['ban_until'], 16) == int(entry_null['created_at'], 16)` |
| `NET-IN-12` | `set_ban.ban_time`（`Uint64` 线编码异常 + `"0x+1"` 正号哨兵） | 溢出 `"0x10000000000000000"`、冗余前导零 `"0x00"`/`"0x01"`、缺 `0x` `"60000"`、大写 `"0X60"`、仅 `"0x"`/`""`、负号 `"-0x1"`/`"0x-1"`、非 hex `"0xgg"`、裸数字 `60000`、布尔/对象/数组；另单测 `"0x+1"` | `Uint64` 反序列化边界 | 非法编码/类型全部在 serde 层报 `-32602`（`util/jsonrpc-types/src/uints.rs:60-78`）；`"0x+1"` 为已知 Rust `from_str_radix` 正号放行特性，等价于 `"0x1"` | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_12_set_ban_time_uint64_encoding_and_plus_sign` → `assert_jsonrpc_error(-32602)` |
| `NET-IN-13` | `set_ban.absolute`（`Option<bool>` 边界） | 合法：省略（3 参）、`null`、`false`（三者等价）vs `true`；<br>非法：`"true"`、`"false"`、`0`、`1`、`{}`、`[]` | 布尔可选参等价类与类型异常 | 合法值按预期切换分支；非法类型在 serde 层报 `-32602`（`"Invalid parameter for \`absolute\`"`） | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_13_set_ban_absolute_option_bool_boundaries` → `assert_jsonrpc_error(-32602)` |
| `NET-IN-14` | `set_ban.reason`（`Option<String>` 与 `delete` 忽略规则） | (a) `insert`：省略、`null`、`""`（均落库 `""`）、ASCII/引号/换行、Unicode（`"封禁测试🚫"`）；<br>(b) `insert` 非法类型：`0`/`true`/`{}`/`[]`；<br>(c) `delete` 附带合法 `ban_time`/`absolute`/`reason` vs 附带非法类型 `reason = 123` | 字符串内容等价类 & `delete` 参数解析序 | (a) 全部无损原样回读；<br>(b) serde 层报 `-32602`；<br>(c) `delete` 忽略合法尾部 3 参返回 `null`，但非法类型仍先于 `match command` 在 serde 层报 `-32602` | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_14_set_ban_reason_and_delete_trailing_rules` → `assert_jsonrpc_error(-32602)` |
| `NET-IN-15` | `set_ban`（跨层校验优先级 `P` 哨兵） | (a) 非法 `address = "bad"` + 非法类型 `ban_time = 123`；<br>(b) 非法 `address = "bad"` + 非法 `command = "bad_cmd"`；<br>(c) 合法 `address` + 非法 `command = "bad_cmd"` + 相对溢出 `ban_time = u64::MAX` | 流水线优先级 `P` 哨兵 | 精确锁定次序：`Serde (-32602) > address.parse (-32602 params[0]) > match command (-32602 params[1]) > checked_add overflow (-32602)` | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_15_set_ban_validation_priority_sentinel` → `assert_jsonrpc_error(-32602)` |
| `NET-IN-16` | `set_network_active.state`（布尔边界与幂等） | 合法：`false`、`true`、连续重复 `false`/`false` 与 `true`/`true`；<br>非法：`"false"`、`"true"`、`0`、`1`、`null`、`{}`、`[]` | 必填 `bool` 边界 | 合法值幂等返回 `null`；非法类型在 serde 层报 `-32602` | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_16_set_network_active_bool_and_idempotence` → `assert_jsonrpc_error(-32602)` |
| `NET-IN-17` | `add_node(peer_id, address)`（多传输协议合法分离传参） | 分别使用 TCP `"/ip4/127.0.0.1/tcp/<p>"`、WS `"/ip4/127.0.0.1/tcp/<p>/ws"`、IPv6 `"/ip6/::1/tcp/<p>"`、DNS `"/dns4/localhost/tcp/<p>"` 搭配对端 `peer_id` 调用 | 合法 Multiaddr 协议族等价类 | 全部返回 `null`；监听匹配传输协议的目标节点成功完成拨号并出现在 `get_peers()` | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_in_17_add_node_multi_transport_separated_params` → `assert_remote_node_schema` |
| `NET-IN-18` | `add_node(peer_id, address)`（`address` 已含 `/p2p/` 忽略 `params[0]` 边界） | 令 `full_addr = "/ip4/127.0.0.1/tcp/<p>/p2p/<real_id>"`，分别传入：<br>(a) `[real_id, full_addr]`；(b) `[other_valid_id, full_addr]`；(c) `["", full_addr]`；(d) `["!!!invalid_peer_id!!!", full_addr]` | `extract_peer_id` 短路忽略哨兵（`FIND-NET-06`） | **全部 4 组均返回 `null` 并成功连接 `real_id`**（`net.rs:787-789` 发现 `address` 已含 `PeerId` 即直接跳过 `params[0]` 校验与拼接） | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_18_add_node_embedded_p2p_ignores_param0` `[matching_real_id-real]` `[different_valid_id-other_valid]` `[empty_peer_id-empty]` `[invalid_garbage_peer_id-garbage]` → `peer['node_id'] == real_id` |
| `NET-IN-19` | `add_node.address`（非法 Multiaddr、尾随斜杠与 `quic-v1`） | (a) `""`、`"127.0.0.1:8115"`、`"/unknown/123"`、`"/ip4/127.0.0.1/tcp/99999"`、**尾随斜杠 `"/ip4/127.0.0.1/tcp/8115/"`**、非 string（`null`/`0`/`true`/`{}`/`[]`）；<br>(b) 不支持传输 `"/ip4/127.0.0.1/udp/<p>/quic-v1"` | Multiaddr 语法/类型异常与不支持传输容错 | (a) 全部报 `-32602`（尾随斜杠拼接出 `//p2p/` 在 `net.rs:791-798` 报错）；<br>(b) 不导致节点崩溃、不破坏既有 TCP 连接（依 tentacle-multiaddr 解析结果或同步 `-32602` 或异步忽略） | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_19_add_node_invalid_multiaddr_and_quic_v1` → `assert_jsonrpc_error(-32602)` |
| `NET-IN-20` | `add_node.peer_id`（`address` 不含 `/p2p/` 时的非法 `peer_id`） | 传合法 `address = "/ip4/127.0.0.1/tcp/8115"`，单错注入 `peer_id`：`""`、非法 Base58 字符（`"0OIl..."`）、截断短串 `"Qm123"`、含空格/斜杠、非 string（`null`/`0`/`true`/`{}`/`[]`） | `PeerId` 拼接解析与类型异常 | 非 string 在 serde 层报 `-32602`；非法字符串在 `net.rs:791-798` 报 `-32602`（`"Error adding peer ID to address"`） | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_20_add_node_invalid_peer_id_without_embedded_p2p` `[empty_str]` `[illegal_base58_chars]` `[truncated_short]` `[contains_space]` `[contains_slash]` `[wrong_type_null]` `[wrong_type_int]` `[wrong_type_bool]` `[wrong_type_dict]` `[wrong_type_list]` → `assert_jsonrpc_error(-32602)` |
| `NET-IN-21` | `add_node`（自连 / 重复添加 / 错误 `peer_id` / 不可达端口） | 格式均合法但语义无效：<br>(a) 自连本节点 `(self_id, self_addr)`；<br>(b) 对已连 peer 重复 `add_node`；<br>(c) 对端监听端口配**随机生成合法格式但错误 `peer_id`**；<br>(d) 指向未监听空闲本地端口 | 异步拨号静默拒绝边界（`network.rs:392-495`） | **全部同步返回 `null`**（`dial_identify` 吞 `Error::Dial` 并异步处理拨号失败）；`get_peers()` 均不增加异常连接，原有效连接不受影响，无 `dialing_addrs` 永久卡死 | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_21_add_node_self_duplicate_wrong_id_and_unreachable` → `assert_jsonrpc_result(net_client.call_full('add_node', [self_id, self_addr])) is None` |
| `NET-IN-22` | `add_node`（多参校验优先级 `P` 哨兵） | (a) `[123, "not_a_multiaddr"]`（位置 0 类型错 + 位置 1 业务错）；<br>(b) `["not_a_peer_id", "not_a_multiaddr"]`（两参均字符串但业务错） | 位置解析序与业务先后序 `P` | (a) serde 按位置 0 -> 1 解析，报 `params[0]` 类型错 `-32602`；<br>(b) 业务层先解析 `address`（`net.rs:782`），报 `"Error parsing address"` `-32602` | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_22_add_node_validation_priority_sentinel` → `'Error parsing address' not in err_serde['message']` |
| `NET-IN-23` | `remove_node.peer_id`（已连 / 不存在 / 自移 / 幂等二次移除） | (a) 已连 peer 的 `peer_id`；(b) 随机生成的合法格式但未连接 `peer_id`；(c) 本节点自身 `node_id`；(d) 刚移除后的同 `peer_id` 二次调用 | 合法 `PeerId` 全状态幂等边界 | 全部返回 `null`：(a) 断开目标会话；(b)(c)(d) 在 `network.rs:1395-1397` 仅记 error 日志静默成功，不影响其他已有连接 | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_23_remove_node_connected_nonexistent_self_and_idempotent` → `{peer['node_id'] for peer in net_client.get_peers()} == {aux_id}` |
| `NET-IN-24` | `remove_node.peer_id`（非法 `peer_id` 与类型异常） | `""`、完整 multiaddr `"/ip4/127.0.0.1/tcp/8115/p2p/<id>"`、含非法 Base58 字符、截断/超长非法 multihash、前后空白 `" <id> "`、非 string（`null`/`0`/`true`/`{}`/`[]`） | `PeerId::from_str` 边界 | 非 string 在 serde 层报 `-32602`；非法字符串在 `net.rs:806-808` 报 `-32602`（`"Error parsing peer_id"`） | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_24_remove_node_invalid_peer_id` `[empty_str]` `[full_multiaddr]` `[illegal_base58_chars]` `[truncated_multihash]` `[oversized_multihash]` `[whitespace_padded]` `[wrong_type_null]` `[wrong_type_int]` `[wrong_type_bool]` `[wrong_type_dict]` `[wrong_type_list]` → `assert_jsonrpc_error(-32602)` |
| `NET-IN-25` | `set_ban` / `add_node` / `remove_node`（超长输入抗 DoS 边界） | 10KB 非法 `address` 传给 `set_ban` 与 `add_node`；10KB 非法 `peer_id` 传给 `add_node` 与 `remove_node`；64KB 合法 `reason` 传给 `set_ban` | 超长字符串抗 DoS 边界 | 非法 10KB 字符串 O(1) 快速报 `-32602` 无 OOM/CPU 放大；64KB `reason` 正常存入并完整回读，随后可正常 `clear_banned_addresses` | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_in_25_oversized_inputs_and_64kb_reason` → `assert_jsonrpc_error(-32602)` |
| `NET-IN-26` | 全部 10 接口（`Net` 模块禁用优先级 `P` 哨兵） | `rpc.modules` 移除 `"Net"` 后，对全部 10 接口同时发合法请求与畸形参数请求（如 `set_ban([123])`、`add_node([])`、`local_node_info(["extra"])`、`remove_node([null])`） | 模块拦截最高优先级 `P` + `M` | 全部请求均在反序列化之前返回 **`-4 RPCModuleIsDisabled`**（消息含 ``module `Net` ``），绝不返回 `-32602` | - [x] `test_cases/net_v2/test_net_rpc_and_node_configs.py::test_net_disabled_module_priority_and_p2p_sync` → `_assert_all_ten_net_disabled` |

---

## 3. 出参逐字段状态分析表与核心真值矩阵

### 3.1 `set_ban("insert")` 五参数联动真值矩阵（源码实证 vs 理想预期）

> **【高危源码实证 `FIND-NET-01` / `FIND-NET-03`】** 在 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 中，`rpc/src/module/net.rs:707-720` 先将 `ban_until` 算成绝对时间戳，而下游 `PeerStore::ban_network`（`network/src/peer_store/peer_store_impl.rs:294-303`）误将其当作相对 `timeout_ms` 再次执行 `now_ms.saturating_add(timeout_ms)`！下表如实列出每一组合的 **源码当前真值** 与 **文档/直觉差异**。

| `absolute` | `ban_time` | `net.rs:707-718` 传给 `ban()` 的 `arg` | `ban_network` 落库 `ban_until` 源码真值（`created_at = now_ms`） | `is_ip_banned`（`ban_until > now`） | `get_banned_addresses()` 可见性 | 差异与测试处置 |
| :-: | --- | --- | --- | :-: | :-: | --- |
| `false` / 省略 / `null` | 省略 / `null` | `now + 86_400_000` | **`created_at + (now + 86_400_000) ≈ 2*now + 24h`**（~57 年后！） | `true`（阻断建连） | 可见 | **⚠️ `FIND-NET-01`**：双加 `now_ms`，`@pytest.mark.known_ckb_bug` 锁定公式 |
| `false` / 省略 / `null` | `"0xea60"`（60s） | `now + 60_000` | **`≈ 2*now + 60_000`**（~57 年后！） | `true`（60s 后仍不解禁！） | 可见 | **⚠️ `FIND-NET-01`**：存量 `TP-NET-BAN-003` 弱断言 `>` 未检出此 Bug |
| `false` / 省略 / `null` | `"0x0"` | `now + 0 = now` | **`≈ 2*now`**（~57 年后！） | `true`（**仍长期封禁**！） | 可见 | **⚠️ `FIND-NET-01`**：0ms 相对封禁反变 57 年封禁 |
| `false` / 省略 / `null` | `u64::MAX` | `checked_add` 溢出报错 **`-32602`** | 不入表 | 不变 | 不变 | PR #5219 已修复，保持正常断言 |
| `true` | 省略 / `null` | **`0`**（`unwrap_or_default()`） | **`created_at + 0 == created_at`** | **`false`（立即失效！）** | **仍可见**（至 1024 次清理） | **⚠️ `FIND-NET-03`**：与 `net.rs:297` 文档声称 `null -> 24h` 矛盾 |
| `true` | `"0x0"` | `0` | **`created_at`** | **`false`（立即失效！）** | **仍可见** | 边界锁定：`ban_until > now_ms` 严格大于不命中 |
| `true` | 过去时间戳 `now - 60_000` | `now - 60_000` | **`≈ 2*now - 60_000`**（~57 年后！） | **`true`（反被长期封禁！）** | 可见 | **⚠️ `FIND-NET-01`**：过去绝对时间戳本应过期，实则封禁 57 年 |
| `true` | 未来时间戳 `now + 60_000` | `now + 60_000` | **`≈ 2*now + 60_000`** | `true` | 可见 | **⚠️ `FIND-NET-01`**：多加 1 个 `now_ms` |
| `true` | `u64::MAX` | `u64::MAX` | `created_at.saturating_add(u64::MAX) == u64::MAX` | `true` | 可见 | `saturating_add` 掩盖了双加 Bug，结果恰好等于 `u64::MAX` |

---

### 3.2 `set_network_active(false/true)` 控制面 vs 数据面真值矩阵

> **【高危纠偏 `FIND-NET-05`】** 核验 `network/src/network.rs:1592-1594` 与 `network/src/protocols/mod.rs:327-390`：`set_network_active(false)` 仅置 `active = false` 并在 `CKBHandler`（`Sync`/`RelayV3`/`Time`/`LightClient`/`Filter`）拦截回调，**绝不断开既有 TCP 会话，也不拦截 `Ping`/`Identify`/`Discovery`/`add_node`/`set_ban`**。

| 操作 / 观测维度 | `active == true`（默认） | `active == false`（对既有已连 peer） | `active == false`（期间新 `add_node` peer） | 恢复 `active == true` 后 |
| --- | --- | --- | --- | --- |
| `local_node_info().active` | `true` | `false` | `false` | `true` |
| `get_peers()` / `connections` | 含已连 peers | **保持原样不断连！** | **新 peer 建连成功并加入 `get_peers()`！** | 保持 |
| `peer.sync_state` | 非 `null`（正常追踪） | 保留旧快照但冻结不更新 | **`null`（`CKBHandler::connected` 短路，未注册 `PeerState`！）** | 既有 peer 恢复更新；停网期间新连 peer **仍为 `null`**，须 `remove_node` + 重连 |
| 区块与交易同步（`Sync`/`RelayV3`） | 正常实时同步 | **完全暂停**（收包丢弃、定时 notify 跳过） | **完全不启动** | 既有 peer 恢复后静止链维持停网高度，待对端广播新块后无需重连即触发追平；停网新连 peer 须重连后同步 |
| `ping_peers()` & `last_ping_duration` | 正常刷新 RTT | **仍正常工作并刷新 RTT**（`PingHandler` 不检 `is_active`） | **仍正常工作** | 正常 |
| `set_ban` / `clear_banned_addresses` / `remove_node` | 正常生效 | **全部正常生效**（含立即断连同 IP peer） | **全部正常生效** | 正常 |

---

### 3.3 `sync_state()` 生命周期真值矩阵（冷启动 IBD × 本地挖块 × P2P 同步 × 重启）

| 节点场景 | `ibd` | `tip_number` vs `unverified_tip_number` | `best_known_block_number` | `best_known_block_timestamp` | `orphan/inflight_blocks_count` | `fast/normal/low_time` |
| --- | :-: | --- | --- | --- | :-: | --- |
| dev 链冷启（`tip == 0`） | **`true`** | `0 == 0` | **`0`** | genesis timestamp | `0 / 0` | `1000 / 1250 / 1500` |
| 孤立节点本地挖 `H` 块（`H >= 1`） | **`false`**（永久锁存） | `H == H` | **`0`（⚠️ 不更新！`FIND-NET-12`）** | genesis timestamp | `0 / 0` | `1000 / 1250 / 1500` |
| 孤立节点挖 `H` 块后 `truncate(genesis)` | **`false`**（单向不回跳） | `0 == 0` | `0` | genesis timestamp | `0 / 0` | `1000 / 1250 / 1500` |
| 孤立节点挖 `H` 块后**优雅重启** | `false`（若 tip 距今 ≤ 24h） | `H == H` | **`H`（重启重新初始化）** | block `H` timestamp | `0 / 0` | `1000 / 1250 / 1500` |
| Follower 经 P2P 追平 Source `H` 块（`H < 512`） | `true -> false` | 途中 `unverified >= tip`，追平 `H == H` | **`H`（`insert_valid_header` 更新）** | block `H` timestamp | 追平后 `0 / 0` | `1000 / 1250 / 1500` |
| Follower 经 P2P 同步 **`>= 513` 块** | `false` | `H == H` | `H` | block `H` timestamp | 追平后 `0 / 0` | **EMA 动态更新**（`< 1000/1250/1500` 且 `fast <= normal <= low`） |

---

### 3.4 跨接口一致性 Oracle 清单（挂钩 `INV-NET-*` 与 `INV-CHAIN-01`）

| 挂钩不变量 ID | 校验维度 | 交叉比对 RPC 接口 | 必须满足的精确不变量 |
| --- | --- | --- | --- |
| **`INV-NET-01`** | 拓扑与连接对称守恒 | `local_node_info` / `get_peers` / `add_node` / `remove_node` | 1. `int(local_node_info().connections, 16) == len(get_peers())`；<br>2. A 主动连 B（非 `BlockRelayOnly`）时，A 见 B `is_outbound==true` ⇔ B 见 A `is_outbound==false`，且双方 `node_id`/`version` 与对端 `local_node_info` 精确一致；<br>3. `remove_node(B)` 后双方 `get_peers()` 均清除对端 |
| **`INV-NET-02`** | BanList 断连、拦截与清空恢复 | `set_ban` / `get_banned_addresses` / `clear_banned_addresses` / `get_peers` / `add_node` | 1. 对已连非白名单 peer IP/CIDR `set_ban("insert")` 后，对端立即从 `get_peers()` 消失、出现在 `get_banned_addresses()` 且重连被拒；<br>2. `set_ban("delete")` 或 `clear_banned_addresses()` 后条目消失且 `add_node` 立即恢复连接与同步；<br>3. 优雅重启后 `ban_list.db` 状态完整持久化 |
| **`INV-NET-03`** | 网络激活控制面与数据面解耦 | `set_network_active` / `local_node_info` / `get_peers` / `sync_state` / `ping_peers` | `set_network_active(false)` 立即翻转 `local_node_info().active == false`、保持既有 `get_peers()` 不强断、暂停块/交易同步、不阻塞 `ping_peers`/`set_ban`；恢复 `true` 后既有连接自动恢复同步 |
| **`INV-NET-04`** | 同步状态全视图与 IBD 守恒 | `sync_state` / `get_tip_header` / `get_tip_block_number` / `get_blockchain_info` / `get_peers` | 1. `sync_state.tip_number == get_tip_block_number()`、`tip_hash == get_tip_header().hash`、`unverified_tip_number >= tip_number`；<br>2. `sync_state.ibd == get_blockchain_info().is_initial_block_download` 且从 `true -> false` 单向不可逆；<br>3. P2P 追平后 `best_known_block_number == tip_number`、`best_known_block_timestamp == tip.timestamp`、`fast_time <= normal_time <= low_time` |
| **`INV-NET-05`** | 配额、白名单与协议裁剪守恒 | `local_node_info` / `get_peers` / `[network]` | `max_inbound = max_peers.saturating_sub(max_outbound_peers)`；`disable_block_relay_only_connection=true` 严格截断出站；`whitelist_peers` 豁免配额与 `whitelist_only` 阻断；`Identify`/`Sync` 永不缺失 |
| **`INV-NET-06`** | 过期判定与列表可见性分离 | `set_ban` / `get_banned_addresses` / `add_node` | 拦截判定严格要求 `ban_until > now_ms`；已过期项在 `get_banned_addresses()` 保持可见直至第 `1024` 次 `ban()` 触发 `clear_expires()` 或显式删除/清空 |
| **`INV-NET-07`** | 跨传输与模块开关一致 | 全部 10 Net RPC（HTTP / WS / TCP） | HTTP/WS/TCP 响应完全一致；`rpc.modules` 移除 `"Net"` 时 10 接口优先报 `-4`，不影响 P2P 后台同步 |
| **`INV-CHAIN-01`** | 规范链主视图对齐 | `sync_state` / `get_tip_header` / `get_block_by_number` | 多节点同步收敛后全部节点的 `sync_state.tip_hash` 与 `get_tip_header().hash` 完全一致 |

---

### 3.5 出参逐字段与副作用原子测试点表（`NET-OUT-*`）

> 共 **30 个** 原子测试点（`NET-OUT-01` ~ `NET-OUT-30`）。

| 测试点 ID | 目标接口 / 字段 | 场景描述 | 预期结果与独立 Oracle | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `NET-OUT-01` | `local_node_info`（Schema & 线编码） | 刚启动节点调用 `local_node_info()` | 顶层精确 6 键：`version`, `node_id`, `active`, `addresses`, `protocols`, `connections`（无漏键/多余键）；`active == true`、`node_id` 为合法 Base58 PeerId、`version` 匹配二进制版本、`connections` 与所有 `score`/`id` 满足严格 `Uint64` 小写无前导零 hex | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_01_local_node_info_schema_and_wire` → `assert_local_node_info` |
| `NET-OUT-02` | `local_node_info.addresses`（监听派生与 `score` 纠偏） | 对照默认单 TCP（`reuse_tcp_with_ws=false` vs `true`）及显式 TCP+WS 监听配置查询 `addresses` | 每项精确 2 键 `address` / `score`；每个 `address` 必含 `/p2p/<local_node_id>`；`reuse_tcp_with_ws=true` 时每个 TCP 监听自动派生对应 `/ws` 条目；**所有条目 `score == "0x1"`**（纠偏文档 `"0xff"`，`network.rs:369, 374`） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_02_local_addresses_derivation_and_score_one` → `all((entry['score'] == '0x1' for entry in explicit_info['addresses']))` |
| `NET-OUT-03` | `local_node_info.protocols`（11 现役协议精确真值） | 默认全协议节点调用 `local_node_info()` | 精确包含 11 个现役协议（`0x0` `/ckb/ping`、`0x1` `/ckb/discovery`、`0x2` `/ckb/identify`、`0x3` `/ckb/flr`、`0x4` `/ckb/disconnectmsg`、`0x64` `/ckb/syn`、`0x65` `/ckb/relay3`、`0x66` `/ckb/tim`、`0x78` `/ckb/lightclient`、`0x79` `/ckb/filter`、`0x82` `/ckb/holepunching`）；全部 `support_versions == ["3"]`；不含已移除的 Alert 协议 | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_03_local_protocols_11_active` → `proto['support_versions'] == ['3']` |
| `NET-OUT-04` | `local_node_info.connections`（动态增删守恒） | 0 连接 → 接入 Peer B → 接入 Peer C → 移除 Peer B → 移除 Peer C | `connections` 精确依次变化 `"0x0" -> "0x1" -> "0x2" -> "0x1" -> "0x0"`，每步严格满足 `int(connections, 16) == len(get_peers())`（`INV-NET-01`） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_04_connections_dynamic_conservation` → `snap0.local_info['connections'] == '0x0'` |
| `NET-OUT-05` | `get_peers`（空集与 8 键 `RemoteNode` Schema） | 0 连接时调用，以及双节点建连后调用 | 0 连接返回 `[]`；有连接时每元素精确 8 键（`version`, `node_id`, `addresses`, `is_outbound`, `connected_duration`, `last_ping_duration`, `sync_state`, `protocols`），所有数值字段符合严格 `Uint64` 线编码 | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_05_get_peers_empty_and_schema` → `assert_remote_node_schema` |
| `NET-OUT-06` | `get_peers`（双节点方向对称性 Oracle） | 节点 A 调用 `add_node` 主动拨号节点 B，稳定后同时查 A、B 的 `get_peers()` 与 `local_node_info()` | A 侧见 B：`is_outbound == true`、`node_id == B.node_id`、`version == B.version`；B 侧见 A：`is_outbound == false`、`node_id == A.node_id`、`version == A.version`（`INV-NET-01`） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_06_get_peers_bidirectional_symmetry` → `clean_pair.managed_a.asserter.assert_inv_net_01_pair` |
| `NET-OUT-07` | `get_peers`（`addresses` / `connected_duration` / `protocols`） | 双节点持续建连间隔 200ms 两次查询 `get_peers()` | `addresses` 无重复字符串、均含对端 `/p2p/<id>`、`score` 非负（缺失默认 `"0x1"`）；第二次 `connected_duration > 第一次`；`protocols` 每项精确 2 键 `{id, version}`，版本均为 `"3"`，含 `Identify(0x2)`/`Sync(0x64)`/`RelayV3(0x65)` 且不含 `Feeler(0x3)` | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_07_get_peers_addresses_duration_protocols` → `assert_remote_node_schema` |
| `NET-OUT-08` | `get_peers`（`last_ping_duration` 生命周期与 RTT 语义） | 双节点设默认长 `ping_interval_secs = 120` 建连 → 等对端 `protocols` 含 `/ckb/ping`（`0x0`）后再查 `get_peers()` → 调 `ping_peers()` → 再查 `get_peers()`。对端在 `SessionOpen` 时就会出现在 `get_peers()` 里，可能早于 `/ckb/ping` 打开（此时 `version` 为 `unknown`、`protocols` 为空）；`ping_peers()` 只给 ping 协议已打开的会话发 Ping，提前调用不会发出也不会补发，因此必须等协议打开后再调用 | 对端 `/ckb/ping` 已打开、尚未收到 Pong 前 `last_ping_duration is None`（JSON `null`）；`ping_peers()` 后变为非空严格 `Uint64` hex（实为毫秒 RTT，本地回环典型 `< 1000ms`，纠偏 `jsonrpc-types/src/net.rs:167` 文档误述） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_08_get_peers_last_ping_duration_rtt_lifecycle` → `fresh_peer['last_ping_duration'] is None` |
| `NET-OUT-09` | `get_peers`（`PeerSyncState` 7 键精确 Oracle） | Source 预挖 5 块，Follower 连上 Source 并在同步完成后查双方 `get_peers()[0]["sync_state"]` | 非 `null` 且精确 7 键；`best_known_header_hash/number` 与 `last_common_header_hash/number` 精准等于同步后的共同 tip（block 5 的 hash 与 `"0x5"`）；`inflight_count == "0x0"`、`unknown_header_list_size == "0x0"`、`can_fetch_count >= "0x20"`（初始 `INIT_BLOCKS_IN_TRANSIT_PER_PEER = 32`） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_09_get_peers_sync_state_seven_keys` → `set(peer_a_on_b['sync_state'].keys()) == PEER_SYNC_KEYS` |
| `NET-OUT-10` | `get_banned_addresses`（空表与 4 键 `BannedAddr` Schema） | 冷启空表查询；插入 IPv4、IPv4 CIDR、IPv6、Unicode reason 后查询 | 空表返回 `[]`；有记录时每项精确 4 键：`address`（CIDR 格式如 `"192.0.2.1/32"`/`"2001:db8::1/128"`，纠偏 `jsonrpc-types` 文档 multiaddr 误例）、`ban_until`、`ban_reason`、`created_at`（时间戳均为严格 `Uint64` hex） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_10_get_banned_addresses_empty_and_schema` → `assert_jsonrpc_result(client.call_full('get_banned_addresses', [])) == []` |
| `NET-OUT-11` | `set_ban("insert")`（`ban_until` 精确数学 Oracle 与 `FIND-NET-01` 锁定） | 分别插入 5 组参数：(a) `(false, 60_000)`；(b) `(false, None)`；(c) `(false, 0)`；(d) `(true, now - 60_000)`；(e) `(true, u64::MAX)` | 对照 `created_at` 精确验证 `net.rs:707-718` + `peer_store_impl.rs:298` 当前源码实况：`ban_until` 精确落在 `created_at.saturating_add(arg)`（允许两次 `unix_time_as_millis()` 间 `< 2000ms` 时钟差），并显式打标 `@pytest.mark.known_ckb_bug("FIND-NET-01")` 待上游修复双加 `now_ms` 后切换为理想公式 | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_11_set_ban_insert_double_add_formula` → `assert_jsonrpc_result(client.call_full('set_ban', [case[0], 'insert', case[1], case[2], case[3]])) is None` |
| `NET-OUT-12` | `set_ban("insert")`（同键覆盖更新与不同前缀共存） | (a) 对 `"192.0.2.10"` 先以 `reason="r1"` 插入，再以 `reason="r2"` + 不同 `ban_time` 再次插入；<br>(b) 再插入 `"192.0.2.0/24"` | (a) `get_banned_addresses()` 中 `"192.0.2.10/32"` 仅保留 1 条且 `ban_reason == "r2"`、`created_at` 更新；<br>(b) `"192.0.2.10/32"` 与 `"192.0.2.0/24"` 共存为 2 条独立条目 | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_12_set_ban_overwrite_and_prefix_coexistence` → `assert_banned_entry` |
| `NET-OUT-13` | `set_ban("insert")`（Ban 已连 Peer 立即断连 + 阻断重连，含单 IP 与 CIDR） | 节点 A/B 已建立 P2P 连接：<br>(a) A 执行 `set_ban("127.0.0.1", "insert", "0x36ee80", false, "ban-host")`；<br>(b) 清除重连后改执行 `set_ban("127.0.0.0/24", "insert", "0x36ee80", false, "ban-cidr")` | 两种方式均立即触发 `disconnect_peers_in_ip_range`：A 与 B 的 `get_peers()` 均清空、`connections == "0x0"`；A 的 `get_banned_addresses()` 出现对应记录；Ban 期间 A→B 与 B→A 调用 `add_node` 均无法建立有效会话（`INV-NET-02`） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_13_set_ban_disconnects_and_blocks_reconnect` → `node_a.client.get_peers() == []` |
| `NET-OUT-14` | `set_ban("delete")`（按规范键删除 & CIDR 不拆分语义） | 依次验证：<br>(a) 删除已 ban 的 `"127.0.0.1"` 后立即恢复连接；<br>(b) 删除未 ban 的 `"198.51.100.1"`；<br>(c) ban `"192.0.2.0/24"` 后调用 `set_ban("192.0.2.1", "delete", ...)`；<br>(d) ban `"192.0.2.5/24"` 后分别尝试 `delete("192.0.2.0/24")` 与 `delete("192.0.2.5/24")` | (a) 条目移除且重连恢复；(b) 幂等返 `null`；(c) `/24` 记录**原样留存**（`HashMap::remove` 不做子网拆分！）；(d) CKB 0.211.0 会把 `"192.0.2.5/24"` 存成 `"192.0.2.0/24"`，随后 `delete("192.0.2.0/24")` 删除这条规范键；再用 `"192.0.2.5/24"` 删除时列表仍为空 | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_14_set_ban_delete_exact_key_no_cidr_split` → `assert_banned_entry` |
| `NET-OUT-15` | `set_ban`（已过期条目的列表可见性 vs 连接放行分离） | 节点 A 对 `"127.0.0.1"` 调用 `set_ban("127.0.0.1", "insert", "0x0", true, "expired-now")`（产生 `ban_until == created_at`），随后 A 调用 `add_node` 连接 B（同在 `127.0.0.1`） | 1. A 的 `get_banned_addresses()` **仍返回**该 `"127.0.0.1/32"` 记录（`ban_until == created_at`）；<br>2. 因 `ban_list.rs:51` 判断 `ban_until > now_ms` 为 `false`，A 与 B **成功建立连接**且出现在 `get_peers()`（`INV-NET-06`） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_15_set_ban_expired_visible_but_allows_connect` → `entry['ban_until'] == entry['created_at']` |
| `NET-OUT-16` | `clear_banned_addresses`（**存量 0 覆盖补齐**：空表/多条全清/重连恢复） | (a) 空表调用 `clear_banned_addresses()`；<br>(b) 同时写入 IPv4 单 IP（含 `"127.0.0.1"` 断开 B）、IPv4 CIDR、IPv6、已过期项共 4 条记录后调用 `clear_banned_addresses()`，随即 `add_node` 重连 B 并由 B 挖块 | (a) 幂等返回 `null`；<br>(b) 返回 `null` 后 `get_banned_addresses() == []`；A 立即通过 `add_node` 重新连上 B（`connections == "0x1"`）并成功同步 B 新挖区块（`INV-NET-02`） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_16_clear_banned_addresses_full_lifecycle` → `assert_jsonrpc_result(node_a.client.call_full('clear_banned_addresses', [])) is None` |
| `NET-OUT-17` | `sync_state`（16 键完整 Schema 与废弃字段清除） | 节点正常启动后直调 `sync_state()` | 顶层精确 16 键（无漏键、无多余键）；确认已移除历史废弃字段 `orphan_blocks_size`；所有 `BlockNumber`/`Timestamp`/`Uint64`/`Uint128` 均为严格小写无前导零 `0x` hex，所有 `Byte32`/`H256` 为 `0x` + 64 位小写 hex | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_17_sync_state_schema_and_no_deprecated_field` → `'orphan_blocks_size' not in state` |
| `NET-OUT-18` | `sync_state`（dev 链冷启动 `tip == 0` 全字段精确 Oracle） | 全新 dev 节点未挖块（`tip == 0`）立即调用 `sync_state()` 与 `get_block_header(0)` | `ibd == true`、`assume_valid_target == "0x" + "0"*64`、`assume_valid_target_reached == true`、`min_chain_work == "0x0"`、`min_chain_work_reached == true`、`tip_number == unverified_tip_number == best_known_block_number == "0x0"`、`tip_hash == unverified_tip_hash == genesis_hash`、`best_known_block_timestamp == genesis.timestamp`、`orphan_blocks_count == "0x0"`、`inflight_blocks_count == "0x0"`、`fast_time == "0x3e8"`、`normal_time == "0x4e2"`、`low_time == "0x5dc"` | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_18_sync_state_cold_start_ibd_oracle` → `(int(state['fast_time'], 16), int(state['normal_time'], 16), int(state['low_time'], 16)) == DEFAULT_TIME_QUANTILES` |
| `NET-OUT-19` | `sync_state`（IBD 单向锁存律 `true -> false` 不可逆） | dev 节点 `tip == 0` 确认 `ibd == true` → 挖 1 块确认 `ibd == false` → 调 `truncate(genesis_hash)` 退回 `tip == 0` 再查 `sync_state()` | `tip == 1` 后 `ibd` 翻为 `false`；`truncate` 回退至时间戳 >24h 之前的 genesis 块后，**`ibd` 仍单调锁存为 `false`**（与 `get_blockchain_info().is_initial_block_download == false` 一致，`shared.rs:384-393`） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_19_sync_state_ibd_one_way_latch` → `snap2.blockchain_info['is_initial_block_download'] is False` |
| `NET-OUT-20` | `sync_state`（孤立本地挖块 vs P2P 同步的 `best_known_block_*` 分化 Oracle） | (a) 孤立单节点从 `tip == 0` 本地挖 5 块后查 `sync_state()`，再优雅重启查 `sync_state()`；<br>(b) Follower 从 Source（高度 5）经 P2P 同步追平后查 `sync_state()` | (a) 本地挖 5 块后 `tip_number == unverified_tip_number == "0x5"`，但 **`best_known_block_number == "0x0"`**（`shared_best_header` 未经 `insert_valid_header` 不更新，`FIND-NET-12`），优雅重启后变为 `"0x5"`；<br>(b) Follower 追平后 `best_known_block_number == unverified_tip_number == tip_number == "0x5"` 且 `best_known_block_timestamp == block_5.timestamp`（`INV-NET-04`） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_20_sync_state_local_mining_vs_p2p_best_known` → `isolated.asserter.assert_inv_net_04_sync` + `follower.asserter.assert_inv_net_04_sync` |
| `NET-OUT-21` | `sync_state`（同步期与稳定期 `unverified_tip`/`inflight`/`orphan` 对账） | Source 预挖 20 块，Follower 接入同步期间轮询并观测稳定态 `sync_state()` | 全程满足 `unverified_tip_number >= tip_number`、`tip_number == get_tip_block_number()`、`tip_hash == get_tip_header().hash`；稳定追平后 `unverified_tip_hash == tip_hash`、`inflight_blocks_count == "0x0"`、`orphan_blocks_count == "0x0"` | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_21_sync_state_inflight_unverified_reconciliation` → `unv_num >= tip_num` + `q_fast <= q_norm <= q_low` |
| `NET-OUT-22` | `sync_state`（`min_chain_work` 非零 `Uint128` 与 `assume_valid_target` 验证） | 启动带自定义/非零 `min_chain_work`（或 testnet/mainnet 离线配置节点 `tip == 0`）查询 `sync_state()` | 验证 `min_chain_work` 以严格 `Uint128` hex 输出且与 spec/config 低 128 位一致；创世 `total_difficulty < min_chain_work` 时 `min_chain_work_reached == false`；非空 `assume_valid_target` 时输出精确 32 字节 hash 且未到达前 `assume_valid_target_reached == false` | - [x] `test_cases/net_v2/test_net_persistence_reorg_and_concurrency.py::test_net_out_22_sync_state_nonzero_min_chain_work_and_assume_valid_target` → `snap_main.sync_state['min_chain_work_reached'] is False` |
| `NET-OUT-23` | `set_network_active(false/true)`（真实源码语义：不断连 + 暂停同步 + 静止态与新广播恢复） | A/B 已互联同步至高度 5 → A 调 `set_network_active(false)` → B 挖至高度 8 并发送新交易 → A 调用 `ping_peers()` → A 调 `set_network_active(true)` 观察静止窗 → B 再挖第 9 块广播 | 1. 停网后 A 的 `local_node_info().active == false`；<br>2. **A/B 连接不断开**（`get_peers()` 仍含对端、`connections == "0x1"`）；<br>3. A 高度冻结在 `5` 且不收 B 的新交易，但 `ping_peers()` 仍成功刷新 `last_ping_duration`；<br>4. 恢复 `true` 后 `active == true`；`0.210.0` 实测因停网期 `CompactBlock` 广播已丢弃，静止链短观测窗内 A 保持高度 `5`，随后 B 广播第 `9` 块时 A 无需重连即通过既有会话一次性追平至高度 `9` 与同一哈希（`INV-NET-03`，锁定 `FIND-NET-05`） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_23_set_network_active_pause_and_resume` → `assert_jsonrpc_result(node_a.client.call_full('ping_peers', [])) is None` |
| `NET-OUT-24` | `set_network_active(false)` 期间 `add_node` 建连与 `sync_state: null` 陷阱 | A 处于 `active == false`（0 连接），C 在高度 5 → A 调 `add_node(C)` → 观测 `get_peers()` 与高度 → A 调 `set_network_active(true)` 观测 → A 调 `remove_node(C)` + `add_node(C)` | 1. `active == false` 期间 `add_node(C)` **建连成功**，C 出现在 A 的 `get_peers()` 中，但因 `CKBHandler::connected` 短路返回，**`C.sync_state is None`** 且 A 不向 C 同步；<br>2. 仅调 `set_network_active(true)` 后 C 的 `sync_state` 仍不自动激活；<br>3. 执行 `remove_node(C)` + `add_node(C)` 重建会话后 `C.sync_state` 变非空且 A 立即追平高度 5（`FIND-NET-05`） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_24_set_network_active_false_add_node_sync_state_null` → `peer_c['sync_state'] is None` |
| `NET-OUT-25` | `add_node`（TCP 与 WS 建连副作用与同步闭环） | 对同时开放 TCP 与 WS 监听的目标节点分别通过 TCP 地址与 WS 地址调用 `add_node` | 返回 `null`；双方 `get_peers()` 互现（WS 连接在 `addresses` 含 `/ws`）、`connections` 加 1、区块与交易正常双向同步 | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_25_add_node_tcp_and_ws_sync_closure` → `node_a.client.local_node_info()['connections'] == '0x1'` |
| `NET-OUT-26` | `remove_node`（断连与双端状态清理闭环） | A/B 已互联（确保 `connect_outbound_interval_secs` 不会瞬时回连或先验证断连瞬间），A 调 `remove_node(B.node_id)` | 返回 `null`；A 与 B 双方 `get_peers()` 均变为 `[]`、`connections == "0x0"`；此后 B 挖新块不会同步至 A（`INV-NET-01`） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_26_remove_node_bidirectional_disconnect` → `node_a.client.get_peers() == []` |
| `NET-OUT-27` | `remove_node`（不写入 `ban_list` 且立即允许重连） | A 对 B 执行 `remove_node(B.node_id)` 断连后，查 `get_banned_addresses()` 并立即 `add_node(B)` | `get_banned_addresses() == []`；再次 `add_node(B)` 立即恢复连接与区块同步 | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_27_remove_node_no_ban_immediate_reconnect` → `node_a.client.get_banned_addresses() == []` |
| `NET-OUT-28` | `ping_peers`（0 连接 / 正常刷新 / 高频连发缓冲不阻塞） | (a) 0 连接节点调 `ping_peers()`；<br>(b) 双节点建连后，等节点 A 看到的对端 `protocols` 含 `/ckb/ping`（`0x0`），再连续 10 次高频调用 `ping_peers()`（远超 `CONTROL_CHANNEL_BUFFER_SIZE = 2`）。`connect_pair` 在对端出现在 `get_peers()` 时就返回，可能早于 `/ckb/ping` 打开；`ping_peers()` 只给 ping 协议已打开的会话发 Ping，提前调用不会发出也不会补发，因此必须等协议打开后再连发 | 全部返回 `null` 无错误；(b) 触发 Ping/Pong 后 `get_peers()[0].last_ping_duration` 非空且合法，节点不卡死不报错 | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_out_28_ping_peers_zero_conn_and_burst_nonblocking` → `assert_jsonrpc_result(clean_cold_node.client.call_full('ping_peers', [])) is None` |
| `NET-OUT-29` | 异链节点互联自动 Ban 副作用（`get_banned_addresses` × `get_peers`） | 节点 A（dev chain 1）`add_node` 连接节点 X（修改 genesis/network id 的 dev chain 2） | Identify 校验 `name` 不匹配（`identify/mod.rs:395-404`），自动断开 X 且 `get_banned_addresses()` 自动写入 X 的 IP，`ban_reason == "The nodes are not on the same network"`、`ban_until - created_at == 300_000`（5 分钟，正常传 `Duration` 无双加 Bug！） | - [x] `test_cases/net_v2/test_net_persistence_reorg_and_concurrency.py::test_net_out_29_cross_chain_identify_auto_ban` → `ban_until - created_at == _CROSS_CHAIN_BAN_DURATION_MS` |
| `NET-OUT-30` | `get_peers().is_outbound` 对 `BlockRelayOnly` 报告 `false` 实证（`FIND-NET-08`） | 节点 A 配 `max_outbound_peers = 1` + 默认 `disable_block_relay_only_connection = false`，依次 `add_node` 拨号 B1、B2、B3、B4（均非白名单） | B1 占普通出站（`is_outbound == true`，含 Discovery `0x1`）；B2 与 B3 落入 `MAX_OUTBOUND_BLOCK_RELAY = 2` 槽位，**在 A 的 `get_peers()` 中报告 `is_outbound == false` 且无 Discovery `0x1`**；B4 被 `ReachMaxOutboundLimit` 拒连（`connections == "0x3"`） | - [x] `test_cases/net_v2/test_net_topology_configs.py::test_net_out_30_block_relay_only_reports_is_outbound_false` → `_verify_block_relay_three_outbound` |

---

## 4. 参数联动、尺度边界、状态流转与 `ckb.toml` 配置联动矩阵

### 4.0 参数联动邻接矩阵（`Ø / S / M / P`）与双边界碰撞表

#### 4.0.1 源码级 6 因子邻接矩阵

考察贯穿域 4 的 6 类核心因子：`RPC 模块开关 (Net)`、`set_ban 5 参数`、`add/remove_node 参数`、`网络激活开关 (active)`、`Peer/BanList 运行态`、`[network] 配置（配额/白名单/监听/协议）`。

| 因子 | `RPC 模块开关 (Net)` | `set_ban 5 参数` | `add/remove_node 参数` | `网络激活开关 (active)` | `Peer / BanList 运行态` | `[network] 配置` |
| --- | --- | --- | --- | --- | --- | --- |
| **`RPC 模块开关 (Net)`** | — | **`P` / `M`**（禁用直返 `-4`，短路反序列化） | **`P` / `M`**（同左） | **`P` / `M`**（同左） | **`M`**（不访问 `NetworkState`；但不停 P2P） | **`Ø`**（P2P 仍按 `[network]` 正常运行） |
| **`set_ban 5 参数`** | **`P` / `M`** | — | **`Ø`**（不同 RPC 接口） | **`Ø`**（`set_ban` 不受 `active=false` 阻断） | **`S`**（`command`×已连 peer 断连、`ban_time`×`absolute` 决定封禁时长与过期） | **`S`**（**白名单冲突**：`ban` 断开白名单但 `accept_peer` 允许重连！） |
| **`add/remove_node 参数`** | **`P` / `M`** | **`Ø`** | — | **`S`**（`active=false` 期间 `add_node` 建连但 `sync_state=null`） | **`S`**（自连/重复/已 ban 拦截/存在性决定断连） | **`S`**（`max_peers`/`max_outbound`/`whitelist_only`/`reuse_tcp_with_ws` 决定建连成败） |
| **`网络激活开关 (active)`** | **`P` / `M`** | **`Ø`** | **`S`** | — | **`M`**（`false` 短路 `CKBHandler` 全部协议事件与同步，但不影响 Ping/Ban） | **`Ø`**（不改静态配置） |
| **`Peer / BanList 运行态`** | **`M`** | **`S`** | **`S`** | **`M`** | — | **`S`**（配额满驱逐、`bootnode_mode`、`support_protocols` 协商） |
| **`[network] 配置`** | **`Ø`** | **`S`** | **`S`** | **`Ø`** | **`S`** | — |

#### 4.0.2 剪枝策略与 `S / M / P` 双边界碰撞表

- **剪枝结论**：`RPC 模块开关 × [network] 配置`、`set_ban × active`、`active × [network] 配置` 为 `Ø`，安全剪枝不做笛卡尔积；所有 `S / M / P` 强耦合对通过下表 7 条双边界碰撞点定向锁定：

| 碰撞编号 | 关系类型 | 双边界碰撞组合 | 源码依据与预期真值 | 落地关联测试点 |
| --- | :-: | --- | --- | --- |
| `NET-COL-01` | `P` + `M` | `rpc.modules` 移除 `"Net"` × 10 接口畸形入参 | `service_builder.rs:289-303` 在反序列化前返回 `-4`，绝不报 `-32602` | `NET-IN-26`、`NET-CFG-01` |
| `NET-COL-02` | `S` | `set_ban`: `absolute = true` × `ban_time = null` / `"0x0"` / 过去时间戳 vs `absolute = false` × `"0x0"` / `u64::MAX` | 精确锁定 `net.rs:707-718` + `peer_store_impl.rs:298` 双加 `now_ms`（`FIND-NET-01`）与 `absolute=true, null->0`（`FIND-NET-03`） | `NET-IN-10`、`NET-IN-11`、`NET-OUT-11`、`NET-OUT-15` |
| `NET-COL-03` | `S` | `whitelist_peers` 包含 B × `set_ban("127.0.0.1", "insert")` | `disconnect_peers_in_ip_range` 未跳过白名单（立即断开 B），但 `accept_peer` 对白名单跳过 `is_addr_banned`（允许 B 立即重连，`FIND-NET-04`） | `NET-ST-09`、`NET-CFG-05` |
| `NET-COL-04` | `S` + `M` | `set_network_active(false)` × `add_node(new_peer)` × `set_network_active(true)` | 停网期间 `add_node` 建连成功但 `CKBHandler::connected` 短路导致 `sync_state == null`，恢复 `true` 后仍不自动同步，须 `remove_node` + 重连（`FIND-NET-05`） | `NET-OUT-23`、`NET-OUT-24` |
| `NET-COL-05` | `M` | `add_node(invalid_peer_id, "/ip4/.../tcp/<p>/p2p/<real_id>")` | `net.rs:787-789` 见 `address` 含 `/p2p/` 直接短路忽略 `params[0]`，不校验且成功连接 `real_id`（`FIND-NET-06`） | `NET-IN-18` |
| `NET-COL-06` | `S` | `max_outbound_peers = 1` × `disable_block_relay_only_connection` (`false` vs `true`) × 连续 `add_node` 4 个非白名单节点 | `false` 时接受 `1 Outbound + 2 BlockRelayOnly`（后 2 者 `get_peers().is_outbound == false`！）拒第 4 个；`true` 时严格上限 1 个（`FIND-NET-08`） | `NET-OUT-30`、`NET-CFG-04` |
| `NET-COL-07` | `S` | `support_protocols` 移除 `Ping` × 调用 `ping_peers()` | `network.rs:880-894, 1602-1606` 中 `ping_controller == None`，`ping_peers()` 静默返 `null` 且 `last_ping_duration` 永为 `null` | `NET-OUT-28`、`NET-CFG-11` |

---

### 4.1 容量、批量与同步尺度边界专项（`NET-SC-*`）

> 共 **6 个** 原子测试点（`NET-SC-01` ~ `NET-SC-06`）。所有尺度用例均严格遵守跨仓边界（**不构造底层 P2P 原始帧**），全部通过标准 RPC + 真实多节点进程 + `ckb.toml` 驱动。

| 测试点 ID | 尺度维度 | Producer（样本生产入口） | 精确构造规格 | 预期行为与源码核验依据 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- |
| `NET-SC-01` | **`BanList` 1024 自动过期清理阈值** | `set_ban` / `get_banned_addresses` / `clear_banned_addresses` | 先插入 1 条已过期记录（`192.0.2.1`, `absolute=true, ban_time="0x0"`），验证前 1023 次累计 `ban()` 期间该过期项持续可见；再补齐至第 **1024 次** `set_ban("insert")`（不同 `10.0.x.y` IP） | 精确在第 1024 次 `ban()` 命中 `insert_count % 1024 == 0` 触发 `clear_expires()`（`ban_list.rs:10, 36-40, 79-83`）：已过期项被自动清除，其余 1023 条未过期项完整保留；随后 `clear_banned_addresses()` 一次性归空（并重置 `insert_count`） | - [x] `test_cases/net_v2/test_net_scale_and_limits.py::test_net_sc_01_ban_list_1024_auto_expire_cleanup` → `assert_jsonrpc_result(client.call_full('set_ban', [expired_ip, 'insert', '0x0', True, 'expired-1'])) is None` |
| `NET-SC-02` | **`local_node_info.addresses` `MAX_ADDRS = 50` 截断上限** | `[network]` `listen_addresses` + `public_addresses` | 配置 2 条 `listen_addresses` + 60 条公网可达 `public_addresses`（如 `/ip4/198.51.100.<1..60>/tcp/8115`），启动后查询 `local_node_info()` | `len(local_node_info().addresses) <= 50`（`rpc/src/module/net.rs:17, 563`、`network.rs:363-377`）；所有本地 `listened_addrs` 必完整保留，且所有条目 `score == "0x1"` | - [x] `test_cases/net_v2/test_net_scale_and_limits.py::test_net_sc_02_local_node_info_addresses_max_50_truncation` → `assert_local_node_info` |
| `NET-SC-03` | **多节点全连接拓扑与 CIDR 批量断连尺度** | 多节点轻集群（1 中心 + 6 邻居） | 中心节点同时连接 6 个邻居节点（覆盖入站 + 出站混合）：验证 `connections == "0x6"`、`ping_peers()` 一次性刷新全部 6 邻居 `last_ping_duration`；随后对 `"127.0.0.0/24"` 单次 `set_ban` | 全部 6 个邻居一次性被 `disconnect_peers_in_ip_range` 断开，`get_peers() == []`、`connections == "0x0"`；`clear_banned_addresses()` 后可全量恢复连接。首次连上 6 个邻居、以及解禁后恢复连接时，都先等中心看到的 6 个邻居、以及每个邻居看到的中心，`version` 都不再是 `unknown`，再做稳态检查；`connect_pair` 和 `wait_peer_count` 在对端出现在 `get_peers()` 时就返回，可能早于 Identify 完成，这时 `version` 仍是 `unknown` | - [x] `test_cases/net_v2/test_net_scale_and_limits.py::test_net_sc_03_hub_and_six_neighbors_cidr_batch_disconnect` → `hub_snap.local_info['connections'] == '0x6'` |
| `NET-SC-04` | **`sync_state` `TIME_TRACE_SIZE = 512` 块时间分析器动态更新门槛** | Source `generate_block` + Follower P2P 同步 | Source 预挖 520 块；Follower 分别在同步 `< 512` 块（如 20 块阶段）与追平 **`>= 513` 块** 后查询 `sync_state()` | `< 512` 块时 `fast_time/normal_time/low_time` 严格保持默认 `1000 / 1250 / 1500` ms（`sync/src/types/mod.rs:450-452`）；跨过 `TIME_TRACE_SIZE = 512`（`sync/src/lib.rs:27-33`）后按 EMA `(old + trace[idx]) >> 1` 动态更新（本地低延迟下显著下降且满足 `fast_time <= normal_time <= low_time`） | - [x] `test_cases/net_v2/test_net_scale_and_limits.py::test_net_sc_04_sync_state_512_block_time_analyzer_quantiles` → `flw_small.asserter.assert_inv_net_04_sync` |
| `NET-SC-05` | **`set_ban` 大载荷 `reason` 与 RPC 2 MiB 传输上限** | `set_ban` / Batch HTTP & TCP | (a) 单条 `set_ban` 附带 64KB UTF-8 `reason`，验证写入、回读与优雅重启落盘 `ban_list.db` 无截断；<br>(b) 单次 Batch 封装多条大 `reason` 请求使总 JSON 体 `> 2 MiB` 分别发往 HTTP 与 TCP RPC | (a) 64KB `reason` 100% 字节无损持久化；<br>(b) HTTP 命中 Axum 默认 `2 MiB` 上限返 **`413 Payload Too Large`**，TCP 命中 `LinesCodec` `2 MiB` 上限断连（节点继续健康服务） | - [x] `test_cases/net_v2/test_net_scale_and_limits.py::test_net_sc_05_large_64kb_ban_reason_and_2mib_rpc_limits` → `assert_jsonrpc_result(client.call_full('set_ban', [target_ip, 'insert', '0x36ee80', False, reason_64k])) is None` |
| `NET-SC-06` | **逼近 `597_000 B` 满块跨节点 P2P 同步对账** | Source `submit_block`（单大交易 ~550KB 满块 + 多笔交易满块）+ Follower 同步 | Source 经 `submit_block` 产出逼近 `MAX_BLOCK_BYTES = 597_000 B` 满块，Follower 经正常 P2P 同步追平 | Follower `sync_state()` 准确收敛至满块高度与哈希（`tip_hash == unverified_tip_hash == Source tip`、`best_known_block_number == tip_number`、`inflight_blocks_count == "0x0"`、`orphan_blocks_count == "0x0"`），双方 `get_peers().sync_state` 对齐 | - [x] `test_cases/net_v2/test_net_scale_and_limits.py::test_net_sc_06_full_597kb_block_p2p_sync_reconciliation` → `_assert_full_block_p2p_reconciled` |

---

### 4.2 跨状态转换、重启持久性、Reorg、并发与多传输层测试点（`NET-ST-*`）

> 共 **14 个** 原子测试点（`NET-ST-01` ~ `NET-ST-14`）。

| 测试点 ID | 场景类别 | 前置与触发动作 | 预期结果（源码依据） | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- |
| `NET-ST-01` | `BanList` 优雅重启持久性 | (a) `set_ban("insert")` 写入 IPv4（含 `"127.0.0.1"`）、IPv4 CIDR、IPv6 与 Unicode reason → 优雅停机重启（触发 `DumpPeerStoreService::drop` 写入 `ban_list.db`）→ 查 `get_banned_addresses()` 并试连被 ban 节点；<br>(b) 调用 `clear_banned_addresses()` → 再次优雅停机重启 | (a) 重启后全部条目（`address`/`ban_until`/`ban_reason`/`created_at`）逐字段完整恢复且继续拦截非白名单连接；<br>(b) 清空后再重启仍为 `[]`，旧 ban 不复活且连接恢复（`dump_peer_store.rs:49-62`, `peer_store_db.rs:134-149, 247-248`） | - [x] `test_cases/net_v2/test_net_persistence_reorg_and_concurrency.py::test_net_st_01_ban_list_graceful_restart_persistence` → `assert_jsonrpc_result(node_a.client.call_full('clear_banned_addresses', [])) is None` |
| `NET-ST-02` | `BanList` `SIGKILL` 强杀非即时落盘边界 | 节点启动后（未满 1h `DEFAULT_DUMP_INTERVAL`）执行 `set_ban("insert")` 写入新条目，立即以 `SIGKILL` 强杀节点进程并重启 | 重启成功不报 `ban_list.db` 损坏错误；由于 `set_ban` 不即时落盘且 `SIGKILL` 跳过 `Drop`，本次未落盘内存增量 ban 不再存在（对照 `NET-ST-01` 锁定运维落盘契约） | - [x] `test_cases/net_v2/test_net_persistence_reorg_and_concurrency.py::test_net_st_02_ban_list_sigkill_loses_unflushed_delta` → `assert_jsonrpc_result(node.client.call_full('set_ban', ['198.51.100.10', 'insert', '0x36ee80', False, 'flushed-baseline'])) is None` |
| `NET-ST-03` | `node_id` 跨重启恒定性与 `secret_key` 再生 | 记录初始 `local_node_info().node_id` → 优雅重启验证不变 → 停机删除 `data/network/secret_key` 后重启 | 正常重启 `node_id` 严格恒定；删除 `secret_key` 后自动生成新 `secret_key`（Unix 权限 `0o400`，`configs/network.rs:276`）与不同的新 `node_id` | - [x] `test_cases/net_v2/test_net_persistence_reorg_and_concurrency.py::test_net_st_03_node_id_persistence_and_secret_key_regeneration` → `info_restarted['node_id'] == initial_id` |
| `NET-ST-04` | 断网 → 分叉 → 恢复 → 重组同步闭环（`E2E-03`） | A/B 同步至高度 10 → 双方 `set_network_active(false)` + `remove_node` 隔离 → A 挖 2 块（短链 12）、B 挖 5 块（长链 15）→ 恢复 `set_network_active(true)` + `add_node` | A 触发主链重组切换至 B 的高度 15；双方 `sync_state()` 的 `tip_number/hash`、`unverified_tip_number/hash`、`best_known_block_number/timestamp`（A 侧）、`orphan_blocks_count == 0` 及 `get_peers().sync_state.last_common_header` 全部收敛至同一块 15（`INV-NET-03`/`04`/`INV-CHAIN-01`） | - [x] `test_cases/net_v2/test_net_persistence_reorg_and_concurrency.py::test_net_st_04_disconnect_fork_recover_reorg_convergence` → `int(snap_b_final.sync_state['orphan_blocks_count'], 16) == 0` |
| `NET-ST-05` | `set_network_active` 反复切换与幂等状态机 | 双节点互联下依次执行 `false -> false -> true -> true -> false -> true`，每步检查 `local_node_info().active` 与出块同步是否暂停/静止维持/经新块广播追平 | 重复置同值幂等返 `null`；每次 `false` 均精确暂停同步且不断连；每次恢复 `true` 后在静止链短窗内锁定原停网高度，由对端新块广播触发无需重连的全量积压追平 | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_st_05_set_network_active_repeated_toggle_idempotent` → `assert_jsonrpc_result(node_a.client.call_full('set_network_active', [True])) is None` |
| `NET-ST-06` | `add_node` ↔ `remove_node` 快速循环重连 | 设 `connect_outbound_interval_secs = 0` 排除后台干扰，对同一目标连续执行 5 轮 `add_node -> 验建连 -> remove_node -> 验断连` | 每一轮均确定性建连与断连，无 `PeerIdExists` 或 `dialing_addrs` 泄漏导致后续建连失败 | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_st_06_add_remove_node_rapid_cyclic_reconnect` → `node_a.asserter.assert_inv_net_01_pair` |
| `NET-ST-07` | 3 节点链式拓扑中继传播（A ↔ B ↔ C） | 启动 3 节点：A 连 B、B 连 C（A 与 C 不直连，`discovery_local_address = false` 防自动直连），A 挖块并发交易 | 三节点 `connections` 分别为 `"0x1" / "0x2" / "0x1"`；A 的块与交易经 B 中继至 C，三节点 `sync_state().tip_hash` 与交易池一致 | - [x] `test_cases/net_v2/test_net_persistence_reorg_and_concurrency.py::test_net_st_07_three_node_linear_relay_blocks_and_tx` → `_assert_linear_topology` |
| `NET-ST-08` | 全新 Follower 冷启 IBD 追赶状态流转 | Source 先预挖 20 块退出 IBD；全新 Follower（`tip == 0`, `ibd == true`）连入 Source | 观测 Follower `sync_state()`：`ibd` 从 `true -> false`、`best_known_block_number` 从 `"0x0" -> "0x14"`、`tip_number` 与 `unverified_tip_number` 追平至 `"0x14"`，`get_peers()[0].sync_state` 同步更新 | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_st_08_cold_follower_ibd_catchup_transition` → `after.sync_state['best_known_block_number'] == '0x14'` |
| `NET-ST-09` | `set_ban` × `whitelist_peers` 冲突状态机（**`FIND-NET-04` 哨兵**） | 节点 A 将 B 配入 `whitelist_peers` 并成功互联 → A 执行 `set_ban("127.0.0.1", "insert", "0x36ee80", false, "ban-wl")` → 观测断连，随后立即重连 | 1. 因 `disconnect_peers_in_ip_range` 未检查 `!peer.is_whitelist`，B **立即被断开**（`get_peers()` 清空）；<br>2. 因 `PeerRegistry::accept_peer` 对白名单跳过 `is_addr_banned`（`peer_registry.rs:105-111`），尽管 `"127.0.0.1/32"` 仍在 `get_banned_addresses()` 中，B **仍成功重新连接**！ | - [x] `test_cases/net_v2/test_net_topology_configs.py::test_net_st_09_set_ban_disconnects_whitelist_but_allows_reconnect` → `assert_local_node_info` |
| `NET-ST-10` | `set_network_active(false)` × `set_ban` / `clear_banned_addresses` 控制面独立性 | A/B 已互联 → A 置 `set_network_active(false)` → A 调 `set_ban("127.0.0.1", "insert", ...)` → 再调 `clear_banned_addresses()` | 即使 `active == false`，`set_ban` 仍立即断开 B 并写入 `ban_list`，`clear_banned_addresses()` 仍立即清空表（证明 Ban 控制面独立于 `active` 数据面开关） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_st_10_network_inactive_ban_clear_independence` → `node_a.client.local_node_info()['active'] is False` |
| `NET-ST-11` | 多线程并发读写与拓扑变更竞态 | 4 线程并发高频调用 `local_node_info` / `get_peers` / `sync_state` / `get_banned_addresses`，同时后台交错执行 `ping_peers` / `set_ban` / `clear_banned_addresses` / `set_network_active` / `add_node` / `remove_node` | 所有响应均为合法 JSON-RPC 结果，**零 `-1 CKBInternalError`**、无死锁、无 schema 缺键撕裂。并发读阶段允许对端 `version` 为 `unknown`，因为变更过程中可能扫到刚连上的连接。风暴结束后断开再重连，先等双方看到的对端 `version` 都不再是 `unknown`，再做稳态 schema 和 `INV-NET-01` 检查；`connect_pair` 在双方出现在 `get_peers()` 时就返回，可能早于 Identify 完成 | - [x] `test_cases/net_v2/test_net_persistence_reorg_and_concurrency.py::test_net_st_11_concurrent_net_rpc_reads_and_topology_mutations` → `_verify_post_storm_consistency` |
| `NET-ST-12` | JSON-RPC Batch 混合请求 | 单次 Batch 混编 `local_node_info`、`get_peers`、`get_banned_addresses`、`sync_state`、`ping_peers`、合法 `set_ban`、非法 `set_ban(["bad", "insert"])`、非法 `remove_node(["bad"])` | 返回等长 JSON 数组，按 `id` 精确对应；合法项返回正确结果，非法项独立返回 `-32602` 互不干扰 | - [x] `test_cases/net_v2/test_net_params_and_protocol.py::test_net_st_12_mixed_valid_and_invalid_jsonrpc_batch` → `assert_jsonrpc_error(-32602)` |
| `NET-ST-13` | 跨传输层一致性（HTTP vs WebSocket vs TCP） | 启用 `ws_listen_address` 与 `tcp_listen_address`，对全部 10 个 Net RPC 的典型成功请求与 `-32602` 错误请求分别经 HTTP、WS、TCP 执行 | 三通道返回的 `result` 结构与 `error`（`code`、`message`）100% 一致（`INV-NET-07`） | - [x] `test_cases/net_v2/test_net_rpc_and_node_configs.py::test_cross_transport_parity_and_rpc_batch_limit` → `_verify_cross_transport_views_and_ban` + `_verify_cross_transport_controls` + `_verify_cross_transport_error_cases` |
| `NET-ST-14` | `sync_state` 跨域同点多视图对账（`Net` × `Stats` × `Chain`） | 在 (a) 冷启 `tip == 0` IBD、(b) 本地挖块退出 IBD、(c) Follower 追平同步、(d) 双节点 Reorg 后 4 个状态点同时抓取 `sync_state`、`get_blockchain_info`、`get_tip_header`、`get_tip_block_number` | 全程严格满足 `sync_state.ibd == get_blockchain_info.is_initial_block_download`、`sync_state.tip_number == get_tip_header.number == get_tip_block_number`、`sync_state.tip_hash == get_tip_header.hash`（`INV-NET-04` / `INV-CHAIN-01`） | - [x] `test_cases/net_v2/test_net_lifecycle_and_sync.py::test_net_st_14_sync_state_cross_domain_four_checkpoints` → `node_a.client.get_tip_header()['hash'] != long_tip['hash']` |

---

### 4.3 `ckb.toml` 配置项联动矩阵（`NET-CFG-*`）

> 共 **16 个** 原子测试点（`NET-CFG-01` ~ `NET-CFG-16`），覆盖 `[network]` 与 `[rpc]` 关键配置项并标明 Layer 1 挂钩点。

| 测试点 ID | `ckb.toml` 配置项 | 默认值（源码依据） | 影响机制（源码行号） | 测试构造与预期行为 | Layer 1 配置层挂钩点 | pytest 用例与参数 → 断言锚点 |
| --- | --- | --- | --- | --- | --- | --- |
| `NET-CFG-01` | `rpc.modules`（移除 `"Net"`） | 含 `"Net"`（`resource/ckb.toml:185`） | `ServiceBuilder::enable_net` -> `update_disabled_methods("Net", ...)`（`service_builder.rs:100-112, 289-303`） | 移除 `"Net"`（保留 `"Chain"`/`"Pool"`）：全部 10 个 Net RPC 均返 **`-4`**（消息含 ``module `Net` ``）；同节点 `get_tip_block_number` 正常且通过 `bootnodes` 与另一节点仍能正常后台 P2P 同步 | 挂钩 Layer 1 `rpc.modules` 矩阵 | - [x] `test_cases/net_v2/test_net_rpc_and_node_configs.py::test_net_disabled_module_priority_and_p2p_sync` → `_assert_all_ten_net_disabled` + `disabled.client.get_tip_header()['hash'] == expected_tip_hash` |
| `NET-CFG-02` | `rpc.rpc_batch_limit` | `None`（`configs/rpc.rs:45`） | `rpc/src/server.rs:275-282` | 设 `rpc_batch_limit = 5`：5 条 Net RPC Batch 成功；6 条返回 `-32602`（`batch size is too large, expect it less than: 5`） | 挂钩 `test_cases/config/test_rpc_batch_limit.py` | - [x] `test_cases/net_v2/test_net_rpc_and_node_configs.py::test_cross_transport_parity_and_rpc_batch_limit` → `_verify_http_batch_limit` |
| `NET-CFG-03` | `network.max_peers` & `network.max_outbound_peers`（入站上限） | 模板 `125` / `8`（`configs/network.rs:29, 33, 355-357`） | `max_inbound = max_peers.saturating_sub(max_outbound_peers)`；`peer_registry.rs:115-122`（`< EVICTION_PROTECT_PEERS=8` 时不驱逐直报 `ReachMaxInboundLimit`） | (a) A 设 `max_peers = 2, max_outbound_peers = 1`（`max_inbound = 1`）：B1 入站成功，B2 入站被拒，A 稳定 `connections == "0x1"`；<br>(b) A 设 `max_peers = 1, max_outbound_peers = 1`（`max_inbound = 0`）：任何非白名单入站均被拒 | 挂钩 Layer 1 `[network]` 配额 | - [x] `test_cases/net_v2/test_net_topology_configs.py::test_net_cfg_03_inbound_quota_limits` → `[peer['node_id'] for peer in snap_a.peers] == [peer_2_id]` |
| `NET-CFG-04` | `network.max_outbound_peers` & `network.disable_block_relay_only_connection` | `8` / `false`（`configs/network.rs:33, 94`） | `peer_registry.rs:123-133`：`false` 允许额外 `MAX_OUTBOUND_BLOCK_RELAY = 2` 个出站（类型 `BlockRelayOnly`）；`true` 严格截断 | A 设 `max_outbound_peers = 1`：对比 `disable_block_relay_only_connection = false`（最多连 3 个非白名单出站，后 2 个 `is_outbound == false`）vs `true`（严格上限 1 个，第 2 个 `add_node` 立即断连，`INV-NET-05`） | 挂钩 Layer 1 `[network]` 出站配额 | - [x] `test_cases/net_v2/test_net_topology_configs.py::test_net_cfg_04_disable_block_relay_only_connection_contrast` → `[peer['node_id'] for peer in snap_strict.peers] == [peer_1_id]` |
| `NET-CFG-05` | `network.whitelist_only` & `network.whitelist_peers` | `false` / `[]`（`configs/network.rs:25, 71`） | `peer_registry.rs:101-111`；`network.rs:1173-1176`（启动即拨白名单） | (a) A 设 `whitelist_only = true, whitelist_peers = [B]`：冷启自动连 B；非白名单 C 入站仍因 `PeerError::NonReserved` 被拒；A 调 `add_node(C)` 出站则在 `can_dial` 提前拒绝（日志 `ignore dialing addr`，0.211.0+ / PENDING-HIGH-0446，不再走 SessionOpen/`NonReserved`）；<br>(b) A 设 `max_peers = 0, max_outbound_peers = 0, whitelist_peers = [B]`：B 仍突破 0 配额成功互联（`INV-NET-05`） | 挂钩 Layer 1 `[network]` 白名单 | - [x] `test_cases/net_v2/test_net_topology_configs.py::test_net_cfg_05_whitelist_only_and_quota_exemption` → `[peer['node_id'] for peer in snap_wl.peers] == [peer_1_id]` + `[peer['node_id'] for peer in snap_zq.peers] == [peer_1_id]` + `zero_quota_node.asserter.assert_inv_net_05_quota` |
| `NET-CFG-06` | `network.listen_addresses` & `network.reuse_tcp_with_ws` | 模板 `["/ip4/0.0.0.0/tcp/8115"]` / 代码默认 `true`（`configs/network.rs:57, 91, 444-446`） | `network.rs:1237-1291`；`launcher/src/lib.rs:205-207` | (a) 双 TCP 监听 + `reuse_tcp_with_ws = true` → `addresses` 精确 4 条（2 TCP + 2 WS），对端可经 TCP 或 WS 连入。TCP 连入后，先等双方看到的对端 `version` 都不再是 `unknown`，再做 `INV-NET-01` 对称检查；`connect_pair` 在双方出现在 `get_peers()` 时就返回，可能早于 Identify 完成，这时 `version` 仍是 `unknown`；<br>(b) 单 TCP + `reuse_tcp_with_ws = false` → 精确 1 条，对端 `/ws` 拨号失败；<br>(c) 仅配 `/ws` + `reuse_tcp_with_ws = true` → 精确 1 条；<br>(d) P2P 监听端口冲突时节点启动失败退出 | 挂钩 `test_listen_address.py` / `test_ws_port.py` | - [x] `test_cases/net_v2/test_net_rpc_and_node_configs.py::test_listen_addresses_reuse_tcp_with_ws_and_port_conflict` → `_strip_p2p_suffix(tcp_info['addresses'][0]['address']) == f'/ip4/127.0.0.1/tcp/{port_c}'` |
| `NET-CFG-07` | `network.public_addresses` | `[]`（`configs/network.rs:62`） | `network.rs:102-121`：`is_reachable` 过滤非公网 IP，自动补 `/p2p/<local_id>`，若含他人 `peer_id` 直接 `std::process::exit(1)` | (a) 配公网 IPv4 `/ip4/198.51.100.1/tcp/8115` → 出现在 `local_node_info().addresses` 且末尾自动补 `/p2p/<local_id>`；<br>(b) 配内网/回环 `/ip4/127.0.0.1/tcp/9999` → 被过滤不出现；<br>(c) 配含他人 `peer_id` 的地址 → 节点启动非零退出（exit 1）并打错误日志 | 挂钩 Layer 1 `[network]` 地址公告 | - [x] `test_cases/net_v2/test_net_rpc_and_node_configs.py::test_public_addresses_filtering_and_foreign_peer_id_exit` → `assert_local_node_info` |
| `NET-CFG-08` | `network.bootnodes` & `network.connect_outbound_interval_secs` | `[]` / `15`（`configs/network.rs:55, 66, 427-429`） | `network.rs:1138-1146, 1182-1208`；`outbound_peer.rs:230-258` | (a) B 将 A 写入 `bootnodes` 且设 `connect_outbound_interval_secs = 2`，不调 `add_node` 冷启即自动连上 A 并同步区块；<br>(b) 对比 `connect_outbound_interval_secs = 0`（禁用 `OutboundPeerService`）vs `= 2`：`remove_node` 断开白名单节点后，`0` 不再自动重连而 `2` 在数秒内自动恢复连接 | 挂钩 Layer 1 `[network]` 自动发现 | - [x] `test_cases/net_v2/test_net_topology_configs.py::test_net_cfg_08_bootnodes_and_outbound_reconnect_interval` → `joiner.asserter.assert_inv_net_01_pair` |
| `NET-CFG-09` | `network.ping_interval_secs` & `network.ping_timeout_secs` | 模板 `120` / `1200`（`configs/network.rs:49, 53`） | `network.rs:880-894`；`protocols/ping.rs:148-162, 251-271` | 设 `ping_interval_secs = 2, ping_timeout_secs = 20`：双节点建连后**不手动调 `ping_peers()`**，等待 ≤ 5s 自动触发定时 Ping/Pong 使 `get_peers()[0].last_ping_duration` 从 `null` 自动变为非空 RTT | 挂钩 Layer 1 `[network]` 心跳 | - [x] `test_cases/net_v2/test_net_topology_configs.py::test_net_cfg_09_ping_interval_and_timeout_auto_rtt` → `assert_hex_uint(a_peers[0]['last_ping_duration'], 'last_ping_duration') == rtt_ms` |
| `NET-CFG-10` | `network.discovery_local_address` & `network.discovery_announce_check_interval_secs` | `false`（dev 模板 `true`）/ `None`（60s，`configs/network.rs:42, 45`） | `network.rs:897-914`；`discovery/mod.rs:59-64, 348-379` | 3 节点（A↔B, C↔B），设 `discovery_announce_check_interval_secs = 2, connect_outbound_interval_secs = 2`：对比 `discovery_local_address = true`（`127.0.0.1` 通过 `is_valid_addr` 经 Discovery 传播并落盘 `addr_manager.db`）vs `false`（过滤本地地址不传播） | 挂钩 Layer 1 `[network]` 发现机制 | - [x] `test_cases/net_v2/test_net_topology_configs.py::test_net_cfg_10_discovery_local_address_and_announce_interval` → `all((cf_id not in addr for addr in _load_addr_manager_addrs(node_af)))` |
| `NET-CFG-11` | `network.support_protocols` | 默认全部 11 现役协议（`configs/network.rs:83, 220-251`） | `launcher/src/lib.rs:430-488`；`network.rs:867-954`；`identify/mod.rs:440-456` | (a) 设 `support_protocols = []` → `local_node_info().protocols` 仍强制含 `Sync (0x64)` 与 `Identify (0x2)`；<br>(b) 移除 `"Ping"` → 协议表无 `0x0`，`ping_peers()` 静默返 `null` 且 `last_ping_duration` 永为 `null`；<br>(c) 含废弃 `"Alert"` → 兼容启动且不暴露 Alert；<br>(d) 移除 `"Relay"` → 默认节点主动连入时因缺 `Flags::RELAY` 在 Identify 阶段断连 | 挂钩 `test_alert_removal.py` | - [x] `test_cases/net_v2/test_net_rpc_and_node_configs.py::test_support_protocols_mandatory_ping_alert_and_relay` → `all(('alert' not in p['name'].lower() for p in alert_info['protocols']))` |
| `NET-CFG-12` | `network.bootnode_mode` | `false`（`configs/network.rs:80`） | `network.rs:580-604, 734-744`：当 `max_inbound <= non_whitelist_inbound + 10` 时触发入站奇数索引驱逐 | A 设 `bootnode_mode = true, max_peers = 12, max_outbound_peers = 1`（`max_inbound = 11`），连续接入 3 个非白名单入站节点 → 命中 `11 <= non_whitelist_inbound + 10` 触发 `bootnode random eviction` 主动清理旧入站连接，保持可继续接受新连接。驱逐发生后，先等引导节点当前留下的入站对端 `version` 都不再是 `unknown`，再做稳态一致性检查；对端出现在 `get_peers()` 时 Identify 可能还没完成，这时 `version` 仍是 `unknown` | 挂钩 Layer 1 `[network]` 引导模式 | - [x] `test_cases/net_v2/test_net_topology_configs.py::test_net_cfg_12_bootnode_mode_inbound_eviction` → `{peer['node_id'] for peer in normal_snap.peers} == set(sat_ids)` |
| `NET-CFG-13` | `network.path` | `""` -> `data_dir/network`（`configs/network.rs:36, 325-343`） | `NetworkState::from_config` 读写 `secret_key` 与 `peer_store` 目录 | 配置自定义 `network.path = "custom_net"`，启动执行 `set_ban` 并优雅重启 → 校验 `custom_net/secret_key` 与 `custom_net/peer_store/{addr_manager.db,ban_list.db,anchors.db}` 存在且持久化生效 | 挂钩 Layer 1 `[network]` 存储路径 | - [x] `test_cases/net_v2/test_net_rpc_and_node_configs.py::test_network_path_config_and_custom_storage_persistence` → `(default_dir_node.ckb_dir / 'data' / 'network' / 'secret_key').is_file()` |
| `NET-CFG-14` | `network.sync.header_map`（`memory_limit` / `primary_limit` / `backend_close_threshold`） | `256MB` / `None` / `None`（`configs/network.rs:194-216`） | `launcher/src/lib.rs:222` 传入 `SharedBuilder::sync_config` | (a) 配 `memory_limit = "64MB"`, `primary_limit = 100`, `backend_close_threshold = 50` → 启动成功且双节点多块同步后 `sync_state()` 完全正常；<br>(b) 配非法 `memory_limit = "invalid"` → 启动配置报错退出 | 挂钩 Layer 1 `[network.sync.header_map]` | - [x] `test_cases/net_v2/test_net_rpc_and_node_configs.py::test_sync_header_map_limits_and_invalid_memory_limit` → `'header_map.memory_limit 64MB' in _read_node_log(follower)` |
| `NET-CFG-15` | `network.max_send_buffer` / `channel_size` / `dns_seeds` / `upnp` & `deny_unknown_fields` | `24 MiB` / `1024` / `[]` / `false`（`configs/network.rs:14, 17, 21, 39, 74, 85, 96`） | `network.rs:977-985`；`#[serde(deny_unknown_fields)]` | (a) 配自定义 `max_send_buffer = 8_388_608`, `channel_size = 512`, `dns_seeds = []`, `upnp = false` → 正常启动并完成双节点同步；<br>(b) 在 `[network]` 添加未知键 `foo_bar = 1` → 启动配置解析报错退出 | 挂钩 Layer 1 `[network]` 运维参数 | - [x] `test_cases/net_v2/test_net_rpc_and_node_configs.py::test_ops_tuning_and_deny_unknown_fields` → `tuned.asserter.assert_inv_net_01_pair` |
| `NET-CFG-16` | `network.proxy` / `network.onion` / `network.trusted_proxies`（本地容错边界） | `None` / `false` / `[127.0.0.1, ::1]`（`configs/network.rs:99, 118-172`） | `network.rs:129-131`；`launcher/src/lib.rs:286-374` | (a) 非法 `proxy.proxy_url = "http://invalid"` → 启动返回 `Error::Config` 报错退出；<br>(b) `onion.listen_on_onion = true` 且 `tor_controller` 未监听（或未配 `onion_server`/`proxy_url`）→ 节点记录日志优雅降级正常启动不崩溃；<br>(c) `onion.p2p_listen_address = "127.0.0.1:0"` → 启动日志报错拒绝端口 0 | 挂钩 `test_5168_5271_onion_liveness.py` | - [x] `test_cases/net_v2/test_net_rpc_and_node_configs.py::test_proxy_onion_and_trusted_proxies_fault_tolerance` → `_expect_startup_fail` |

---

## 5. `ckb-py-integration-test` 存量覆盖审计（Gap Analysis）

### 5.1 存量文件全量盘点（区分「实质性语义断言」vs「辅助工具调用」）

对 `nervosnetwork/ckb-py-integration-test@0.211.0`（`64c34a248d2e5559f2cd06260df44e1ee9725efb`）全仓 `test_cases/` 逐一检索全部 10 个 Net RPC 方法，结果如下：

| RPC 接口 | 实质性语义断言文件 | 仅作辅助/工具调用文件 | 存量测试缺陷与盲区摘要 |
| --- | --- | --- | --- |
| **`local_node_info`** | **5 文件**：`test_cases/config/test_listen_address.py`、`test_cases/ws/test_ws_port.py`、`test_cases/feature/test_alert_removal.py`、`test_cases/v208/test_5277_upgrade_tentacle.py`、`test_cases/v209/test_5168_5271_onion_liveness.py` | 3+ 文件（`test_v204_v209_v210_current_compatible.py`、`test_5309_5314_5324_regressions.py`、`test_security_boundary_regressions.py` 及 `framework/test_node.py`） | 缺 6 键全 Schema、严格线编码、`score == "0x1"` 纠偏、`MAX_ADDRS = 50` 截断、`active` 翻转、`connections == len(get_peers())` 守恒及 `secret_key` 跨重启验证 |
| **`get_peers`** | **3 文件**：`test_cases/ws/test_ws_port.py`、`test_cases/feature/test_alert_removal.py`、`test_cases/node_compatible/test_v204_v209_v210_current_compatible.py` | 2+ 文件（`test_rich_indexer_rollback.py`、`test_16_relayer_retry_after_full_verify_queue.py`） | 缺 8 键全 Schema、双向 `is_outbound` 对称性、`last_ping_duration` RTT 生命周期、`PeerSyncState` 7 键 Oracle、`BlockRelayOnly` `is_outbound == false` 实证 |
| **`get_banned_addresses`** | **2 文件**：`test_cases/v209/test_security_boundary_regressions.py`、`test_cases/issue/test_4702.py` | 0 | `test_4702.py` 竟预挖 **5,500 块**仅验空列表；缺 IPv6/CIDR Schema、过期条目滞留可见性、`1024` 清理与优雅重启持久性 |
| **`clear_banned_addresses`** | **0 文件（存量 0 覆盖！）** | **0 文件** | **全仓 `test_cases/` 零引用**，契约、空表幂等、清空恢复重连与重启持久性 100% 空白 |
| **`set_ban`** | **1 文件**：`test_cases/v209/test_security_boundary_regressions.py`（仅 3 条 PR #5219 安全边界回归） | 0 | **弱断言漏检大 Bug**：`TP-NET-BAN-003` L117 仅断言 `ban_until > created_at`，漏检 `FIND-NET-01` 双加 `now_ms` 57 年 Bug！且缺 CIDR/IPv6/非法地址/非法 command/Ban 断连实测/白名单冲突/重启持久性 |
| **`sync_state`** | **4 文件**：`test_cases/ckb_cli/test_sync_state_by_ckbcli.py`（绕道 `ckb-cli`）、`test_cases/replace_rpc/test_4309.py`（仅测 HTTP GET 405）、`test_cases/v208/test_5277_upgrade_tentacle.py`、`test_cases/v210/test_5309_5314_5324_regressions.py` | 1 文件（`test_18_unbounded_memory_growth.py` 验 IBD） | 缺 16 键完整 Schema、IBD 单向锁存、孤立挖块不更新 `best_known_block_number` 分化、512 块 `TimeAnalyzer` 动态更新、跨域三视图对账 |
| **`set_network_active`** | **0 文件（无专项断言用例！）** | **4 文件**：`test_rich_indexer_rollback.py`（L385 注释指出不断连）、`test_rich_indexer_state_regressions.py`、`test_08_many_tx.py`、`test_diff_overflow.py` | 全仓无专项测试校验 `local_node_info().active` 翻转、不断连既有 peer、停网期 `add_node` 产生 `sync_state=null` 陷阱、停网期 `ping_peers`/`set_ban` 独立性 |
| **`add_node`** | **3 文件**：`test_ws_port.py`、`test_5277_upgrade_tentacle.py`、`test_5309_5314_5324_regressions.py` | 2+ 文件（`test_5280`、`test_alert_removal.py` 及 `framework/test_node.py`） | 缺非法 multiaddr/尾随斜杠/非法 `peer_id` `-32602` 断言、内嵌 `/p2p/` 忽略 `params[0]` 实证、自连/重复/错误 `peer_id` 静默边界 |
| **`remove_node`** | **1 文件**：`test_ws_port.py:174-196`（含 `time.sleep(8)` 硬编码盲等） | 1 文件（`test_rich_indexer_rollback.py:387`） | 缺非法 `peer_id` `-32602`、不存在/自移/二次移除幂等、不写 `ban_list` 验证与快速循环重连 |
| **`ping_peers`** | **3 文件**：`test_cases/replace_rpc/test_rpc.py`（仅 Batch 冒烟）、`test_5277_upgrade_tentacle.py`、`test_5309_5314_5324_regressions.py` | 0 | 从未断言 `ping_peers()` 实际刷新 `get_peers().last_ping_duration` RTT！缺 0 连接、高频限流缓冲与移除 `Ping` 协议静默契约 |

---

### 5.2 逐项 Gap Analysis 映射表（92 / 92 全覆盖盘点）

| 分类 | 测试点 ID | 覆盖状态 | 存量位置（文件与用例） | 差距说明 |
| --- | --- | --- | --- | --- |
| **入参**（26） | `NET-IN-01` | **部分覆盖** | `test_cases/replace_rpc/test_4309.py` | 仅测 HTTP `GET` 对 `sync_state` 返 405，缺畸形 JSON/非 UTF-8/标量 `params` 及其他 9 接口 |
| | `NET-IN-02` ~ `NET-IN-09` | **未覆盖** | 无 | 缺失零参边界、缺参/`Params::Map`、多余参数不对称契约、`set_ban` IPv4/IPv6/CIDR/非法地址/非法 command（含 `FIND-NET-02`）/缺省 24h |
| | `NET-IN-10` | **部分覆盖** | `test_security_boundary_regressions.py` (`TP-NET-BAN-001/003`) | 仅测相对 `u64::MAX` 溢出与普通 60s，缺 `0`、临界不溢出及精确 `-32602` 错误码断言 |
| | `NET-IN-11` | **部分覆盖** | `test_security_boundary_regressions.py` (`TP-NET-BAN-002`) | 仅测 `absolute=True, ban_time=u64::MAX`，缺 `None`/`0`/过去/未来时间戳边界 |
| | `NET-IN-12` ~ `NET-IN-16` | **未覆盖** | 无 | 缺失 `ban_time` `Uint64` 非法编码与 `"0x+1"`、`absolute` 类型、`reason` 边界、`set_ban` 优先级 `P` 哨兵、`set_network_active` 非布尔校验 |
| | `NET-IN-17` | **部分覆盖** | `test_ws_port.py`、`test_5277`、`test_5309` | 仅测常规 TCP/WS 建连，缺 IPv6/DNS 与分离传参对比 |
| | `NET-IN-18` | **未覆盖** | 无 | 缺失 `address` 内嵌 `/p2p/` 时忽略 `params[0]` 的实证哨兵（`FIND-NET-06`） |
| | `NET-IN-19` | **部分覆盖** | `test_5277`、`test_5309` | 仅宽泛 `try/except` 测 `quic-v1` 不崩溃，缺空串/尾随斜杠 `/`/越界端口/类型错 `-32602` |
| | `NET-IN-20` ~ `NET-IN-26` | **未覆盖** | 无 | 缺失 `add_node`/`remove_node` 非法 `peer_id`、自连/重复/错误 `peer_id`/不存在移除、超长输入抗 DoS 及 `Net` 模块禁用优先级 `-4` |
| **出参**（30） | `NET-OUT-01` ~ `NET-OUT-02` | **部分覆盖** | `test_listen_address.py`、`test_ws_port.py`、`test_alert_removal.py`、`test_5168` | 零散验 `node_id`/地址数/子串，缺 6 键全 Schema、严格线编码与 `score == "0x1"` 纠偏 |
| | `NET-OUT-03` | **已覆盖** | `test_alert_removal.py:483`、`test_v204_v209_v210_current_compatible.py:158` | 已覆盖现役协议清单与 Alert 移除（新套间合并校验精确 11 协议 ID 与版本 `"3"`） |
| | `NET-OUT-04` ~ `NET-OUT-05` | **部分覆盖** | `test_ws_port.py`、`test_5277`、`test_5309`、`test_alert_removal.py` | 缺 `connections == len(get_peers())` 动态守恒与 8 键完整 Schema |
| | `NET-OUT-06` ~ `NET-OUT-09` | **未覆盖** | 无 | 缺失双向 `is_outbound` 对称性、`connected_duration` 单调递增、`last_ping_duration` RTT 生命周期、`PeerSyncState` 7 键精确 Oracle |
| | `NET-OUT-10` ~ `NET-OUT-11` | **部分覆盖** | `test_security_boundary_regressions.py`、`test_4702.py` | 缺 4 键完整 Schema 与 IPv6 CIDR；`TP-NET-BAN-003` 弱断言漏检 `FIND-NET-01` 双加 `now_ms` Bug |
| | `NET-OUT-12` ~ `NET-OUT-16` | **未覆盖** | 无（`clear_banned_addresses` **存量 0 覆盖**） | 缺失覆盖更新、Ban 断连+阻断重连实测、`delete` CIDR 不拆分、过期项可见但放行、以及 `clear_banned_addresses` 全链路 |
| | `NET-OUT-17` ~ `NET-OUT-18` | **部分覆盖** | `test_sync_state_by_ckbcli.py`、`test_5277`、`test_5309` | 仅经 `ckb-cli` 验 4 键与去 `orphan_blocks_size`，缺直调 RPC 16 键 Schema、冷启动 IBD 与 `1000/1250/1500` 默认值 |
| | `NET-OUT-19` ~ `NET-OUT-22` | **未覆盖** | 无 | 缺失 IBD 单向锁存、孤立挖块 vs P2P 同步 `best_known` 分化、同步期 `unverified_tip >= tip` 及非零 `min_chain_work` 对照 |
| | `NET-OUT-23` | **部分覆盖** | `test_rich_indexer_rollback.py:383-392` 等仅作工具调用 | 无专项用例断言 `active` 翻转、不断连既有 peer、停网暂停同步与自动恢复 |
| | `NET-OUT-24` | **未覆盖** | 无 | 缺失停网期 `add_node` 建连成功但 `sync_state == null` 陷阱实证 |
| | `NET-OUT-25` ~ `NET-OUT-26` | **部分覆盖** | `test_ws_port.py`、`test_5277`、`test_5309` | 缺 `null` 返回值精确断言、双端对账与去盲等轮询 |
| | `NET-OUT-27` ~ `NET-OUT-30` | **未覆盖** | 无 | 缺失 `remove_node` 不写 banlist、`ping_peers` 刷新 RTT 与缓冲限流、异链自动 Ban、`BlockRelayOnly` `is_outbound == false` |
| **尺度极值**（6） | `NET-SC-01` ~ `NET-SC-06` | **未覆盖** | 无 | 1024 Ban 自动过期清理、50 地址截断、6 邻居 CIDR 批量断连、512 块 `TimeAnalyzer`、2 MiB 载荷与 597KB 满块同步全部未覆盖 |
| **状态/联动**（14） | `NET-ST-01` ~ `NET-ST-03` | **未覆盖** | 无 | 缺失 `BanList` 优雅重启持久化、`SIGKILL` 非即时落盘对比与 `secret_key`/`node_id` 跨重启 |
| | `NET-ST-04` | **部分覆盖** | `test_rich_indexer_rollback.py` | 间接构造双节点分叉，缺域 4 `sync_state` 与 `get_peers().sync_state` 收敛对账 |
| | `NET-ST-05` ~ `NET-ST-11` | **未覆盖** | 无 | 缺失反复停启、循环重连、3 节点链式传播、IBD 追赶流转、白名单×Ban 冲突（`FIND-NET-04`）、停网×Ban 及多线程并发竞态 |
| | `NET-ST-12` | **部分覆盖** | `test_cases/replace_rpc/test_rpc.py:48,142,154` | 仅测纯 `ping_peers` Batch，缺 10 接口混合合法+非法 Batch 校验 |
| | `NET-ST-13` ~ `NET-ST-14` | **未覆盖** | 无 | 缺失 10 接口 HTTP/WS/TCP 跨传输一致性及 `Net × Stats × Chain` 跨域四态同点对账 |
| **配置**（16） | `NET-CFG-01` ~ `NET-CFG-05` | **未覆盖** | 无 | 缺失 `Net` 禁用 `-4`、`rpc_batch_limit`、`max_peers`/`max_outbound_peers`/`disable_block_relay_only_connection`、`whitelist_only`/`whitelist_peers` |
| | `NET-CFG-06` | **部分覆盖** | `test_listen_address.py`、`test_ws_port.py` | 缺 `reuse_tcp_with_ws=false` 负向对比与端口占用退出校验 |
| | `NET-CFG-07` ~ `NET-CFG-10` | **未覆盖** | 无 | 缺失 `public_addresses`（过滤与 exit 1）、`bootnodes`/`connect_outbound_interval_secs`、`ping_interval_secs`、`discovery_local_address` |
| | `NET-CFG-11` | **部分覆盖** | `test_alert_removal.py` | 仅覆盖 `"Alert"` 兼容，缺空列表必选 `Sync`/`Identify`、移除 `Ping`/`Relay` 行为 |
| | `NET-CFG-12` ~ `NET-CFG-15` | **未覆盖** | 无 | 缺失 `bootnode_mode`、`network.path`、`sync.header_map`、`max_send_buffer`/`channel_size`/`deny_unknown_fields` |
| | `NET-CFG-16` | **部分覆盖** | `test_5168_5271_onion_liveness.py` | 缺非法 `proxy_url` 拒启、端口 0 拒启与无 Tor 优雅降级 |

**覆盖率统计汇总（共 92 个原子测试点）**：
- **已覆盖**：**1**（1.1%，IN: 0；OUT: 1 [`NET-OUT-03`]；SC: 0；ST: 0；CFG: 0）
- **部分覆盖**：**21**（22.8%，IN: 5 [`NET-IN-01, 10, 11, 17, 19`]；OUT: 11 [`NET-OUT-01, 02, 04, 05, 10, 11, 17, 18, 23, 25, 26`]；SC: 0；ST: 2 [`NET-ST-04, 12`]；CFG: 3 [`NET-CFG-06, 11, 16`]）
- **未覆盖**：**70**（76.1%，IN: 21；OUT: 18；SC: 6；ST: 12；CFG: 13）
- **精确算术核对**：
  - 按状态加总：`1 + 21 + 70 = 92`（`1.1% + 22.8% + 76.1% = 100.0%`）
  - 按类别加总：IN `26`（`0+5+21`）+ OUT `30`（`1+11+18`）+ SC `6`（`0+0+6`）+ ST `14`（`0+2+12`）+ CFG `16`（`0+3+13`）= **`92`**。

---

### 5.3 `framework/rpc.py`、`framework/test_node.py` 与 `ckb.toml.j2` 现有封装瓶颈（仅分析，不改代码）

1. **`framework/rpc.py:26-27` `set_ban` 强制 5 参**：签名 `set_ban(self, address, command, ban_time, absolute, reason)` 无法发送 2/3/4 参短数组，测试省略参数必须走 `call_full` / `call_raw`。
2. **`framework/test_node.py:175-177` `get_peer_address()` 盲取 `addresses[0]`**：当 `reuse_tcp_with_ws = true` 或配置了 `public_addresses` 时，`addresses[0]` 可能是 `/ws` 或不可路由公网地址，导致 `connected()` 拨号非预期地址；需在域 4 底座提供按传输协议（TCP/WS）筛选本地地址的 helper。
3. **`source/template/ckb/v200/ckb.toml.j2` 存在 4 处 `[network]` 模板硬编码盲区**：
   - L67 `connect_outbound_interval_secs = 15` 硬编码不可配置（无法测 `0` 禁用与 `2` 秒级重连）；
   - L77 `support_protocols` 硬编码且仍残留废弃 `"Alert"`、缺失 `"HolePunching"`，无法通过 `other_ckb_config` 裁剪协议；
   - L79 `reuse_tcp_with_ws` 模板默认 `"false"`，与 CKB 源码默认 `true`（`configs/network.rs:445`）相反；
   - 缺失 `disable_block_relay_only_connection`、`discovery_announce_check_interval_secs`、`network.path`、`max_send_buffer`、`channel_size`、`[network.sync.header_map]`、`[network.proxy]` 等可选项占位。
4. **存量测试硬编码端口与盲等**：`test_ws_port.py`、`test_listen_address.py`、`test_4309.py` 均使用固定端口 `8114/8115/8225` 与 `time.sleep(3..5)`，易与其他并行套件冲突且拖慢耗时；`test_4702.py` 预挖 5,500 块。域 4 新套件必须全面基于 `framework/light_fixture.py` 的动态空闲端口与 deadline 条件轮询。

---

## 6. 去重合并、夹具复用与分级回归方案

### 6.1 黄金共享夹具映射与合并原则

按「相同 `ckb.toml` 配置 + 共享轻量多节点状态机 + 域级对账器 `NetAsserter`」，将全部 **92 个** 原子测试点无损合并为 **6 个高内聚场景组（`FG-NET-01` ~ `FG-NET-06`）**，并与域总图 [`docs/test-design/domains/net.md`](../domains/net.md) 保持 100% 一致：

| 场景组 ID | 建议落地文件 | 节点拓扑与共享夹具 | 覆盖原子点精确列表 | 数量 | 回归分级 |
| --- | --- | --- | --- | :-: | :-: |
| **`FG-NET-01`**<br>纯参数化协议、入参 7 类边界与 Batch 快跑组 | `test_cases/net_v2/test_net_params_and_protocol.py` | **1 节点**（0 块零预挖，`GoldenNetSingleNodeFixture`，动态空闲端口） | `NET-IN-01` ~ `NET-IN-16`、`NET-IN-18` ~ `NET-IN-25`、`NET-ST-12` | **25** | **L0 (25)** |
| **`FG-NET-02`**<br>双节点标准互联、Ban/Clear、激活开关与 `sync_state` 主状态机组 | `test_cases/net_v2/test_net_lifecycle_and_sync.py` | **2 节点**（`GoldenNetPairFixture`，从 `tip=0` 观测 IBD 后推进至 20 块，零硬编码 `sleep`） | `NET-IN-17`、`NET-OUT-01` ~ `NET-OUT-21`、`NET-OUT-23` ~ `NET-OUT-28`、`NET-ST-05`、`NET-ST-06`、`NET-ST-08`、`NET-ST-10`、`NET-ST-14` | **33** | **L0 (24) + L1 (9)** |
| **`FG-NET-03`**<br>持久化、Reorg 收敛、3 节点中继、异链自动 Ban 与并发竞态组 | `test_cases/net_v2/test_net_persistence_reorg_and_concurrency.py` | **2–3 轻节点**（`GoldenNetTopologyFixture`，0–15 块，含 1 次优雅重启 + 1 次 `SIGKILL` + 1 次受控分叉） | `NET-OUT-22`、`NET-OUT-29`、`NET-ST-01` ~ `NET-ST-04`、`NET-ST-07`、`NET-ST-11` | **8** | **L1 (8)** |
| **`FG-NET-04`**<br>尺度极值、1024 清理、50 地址截断、512 块采样与满块同步组 | `test_cases/net_v2/test_net_scale_and_limits.py` | **1–2 轻节点**（L1）+ **7 节点短命集群 & 520 块快速同步**（L2） | `NET-SC-01` ~ `NET-SC-06` | **6** | **L1 (4) + L2 (2)** |
| **`FG-NET-05`**<br>`[network]` 配额、白名单、`BlockRelayOnly`、发现、心跳与引导模式配置组 | `test_cases/net_v2/test_net_topology_configs.py` | **2–4 轻节点按配置聚类**（0 块冷启极速验证连接与配额，无需预挖） | `NET-OUT-30`、`NET-ST-09`、`NET-CFG-03` ~ `NET-CFG-05`、`NET-CFG-08` ~ `NET-CFG-10`、`NET-CFG-12` | **9** | **L1 (5) + L2 (4)** |
| **`FG-NET-06`**<br>RPC 模块开关、WS/TCP 多传输、监听/公告地址、协议裁剪与运维配置组 | `test_cases/net_v2/test_net_rpc_and_node_configs.py` | **1–2 轻节点按配置聚类**（0 块冷启，含 3 个一次性负向拒启进程检查） | `NET-IN-26`、`NET-ST-13`、`NET-CFG-01`、`NET-CFG-02`、`NET-CFG-06`、`NET-CFG-07`、`NET-CFG-11`、`NET-CFG-13` ~ `NET-CFG-16` | **11** | **L1 (6) + L2 (5)** |

**零覆盖丢失数学校验**：
- **按 FG 加总**：`25 (FG-NET-01) + 33 (FG-NET-02) + 8 (FG-NET-03) + 6 (FG-NET-04) + 9 (FG-NET-05) + 11 (FG-NET-06) = 92` 个原子测试点。
- **按类别双向校验**：
  - 入参（26）：`FG-NET-01` (24) + `FG-NET-02` (1: `NET-IN-17`) + `FG-NET-06` (1: `NET-IN-26`) = 26；
  - 出参（30）：`FG-NET-02` (27: `01..21, 23..28`) + `FG-NET-03` (2: `22, 29`) + `FG-NET-05` (1: `30`) = 30；
  - 尺度（6）：`FG-NET-04` (6: `01..06`) = 6；
  - 状态（14）：`FG-NET-01` (1: `12`) + `FG-NET-02` (5: `05,06,08,10,14`) + `FG-NET-03` (6: `01..04,07,11`) + `FG-NET-05` (1: `09`) + `FG-NET-06` (1: `13`) = 14；
  - 配置（16）：`FG-NET-05` (7: `03..05,08..10,12`) + `FG-NET-06` (9: `01,02,06,07,11,13..16`) = 16；
  - 合计：`26 + 30 + 6 + 14 + 16 = 92`，**100% 双射无重复、无遗漏**。

### 6.2 L0 / L1 / L2 分级回归方案与耗时预算

| 回归分级 | 触发时机 | 纳入场景组 / 原子点子集 | 增量点数 | 累计覆盖（占比） | 预估耗时 |
| --- | --- | --- | :-: | :---: | :-: |
| **L0 Smoke**（PR 门禁） | 每次 PR 提交 | `FG-NET-01` 全量（25）+ `FG-NET-02` 快路径（24：`NET-IN-17`, `NET-OUT-01..18, 23, 25..28`） | **+49** | **49 / 92**（53.3%） | **~15–22s**（仅 1 次双节点轻启，0–5 块） |
| **L1 Core**（发版必跑） | Release / RC 门禁 | L0 全部（49）+ `FG-NET-02` 余项（9）+ `FG-NET-03` 全量（8）+ `FG-NET-04` 核心（4：`NET-SC-01,02,05,06`）+ `FG-NET-05` 核心（5：`NET-OUT-30`, `NET-ST-09`, `NET-CFG-03..05`）+ `FG-NET-06` 核心（6：`NET-IN-26`, `NET-ST-13`, `NET-CFG-01,02,06,11`） | **+32** | **81 / 92**（88.0%） | **~55–80s**（均为 0–20 块轻量多实例） |
| **L2 Full**（夜间全量） | Nightly / 全量矩阵 | L1 全部（81）+ `FG-NET-04` 重压（2：`NET-SC-03,04` 7 节点与 512 块采样）+ `FG-NET-05` 扩展（4：`NET-CFG-08..10,12`）+ `FG-NET-06` 扩展（5：`NET-CFG-07,13..16`） | **+11** | **92 / 92**（100.0%） | **~95–135s** |

---

## 7. 源码与文档差异 / 规格模糊点 / 风险提示

以下 **14 项关键发现（`FIND-NET-01` ~ `FIND-NET-14`）** 均直接核验自 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a` 精确源码行号，详细处置台账汇总于 [`docs/test-design/domains/net.md`](../domains/net.md) 第 1.2 节：

1. **`FIND-NET-01`（P0 真实 CKB Bug：`set_ban` 双加 `now_ms` 导致封禁 57 年）**：`rpc/src/module/net.rs:707-720` 先把 `ban_until` 算作绝对时间戳传入 `NetworkController::ban`，而 `PeerStore::ban_network`（`network/src/peer_store/peer_store_impl.rs:294-303`）误把该参数当相对 `timeout_ms` 再次执行 `now_ms.saturating_add(timeout_ms)`！导致所有相对 `ban_time`（含 `0`）与非零过去/未来绝对时间戳均被额外加上当前 Unix 毫秒时间戳（约 57 年）；存量 `TP-NET-BAN-003` 仅弱断言 `ban_until > created_at` 未发现此缺陷。
2. **`FIND-NET-02`（P1 真实 CKB Bug：`set_ban` 非法 `command` 误打印 `{address}`）**：`rpc/src/module/net.rs:727-729` 返回 `"Expected \`params[1]\` to be in the list [insert, delete], got {address}"`，将 `command` 写错为 `address`。
3. **`FIND-NET-03`（P1 源码与文档冲突：`set_ban(absolute=true, ban_time=null)` 退化为 `0` 非 24h）**：`net.rs:297` 文档声称 `null` 使用默认 24h，实则 `net.rs:707-708` 在 `absolute == true` 时调用 `ban_time.unwrap_or_default()` 得到 `0`，落库 `ban_until == created_at` 立即失效。
4. **`FIND-NET-04`（P1 隐蔽契约冲突：`set_ban` 断开白名单 peer 却不阻止其重连）**：`NetworkController::disconnect_peers_in_ip_range`（`network.rs:1459-1473`）未像 `ban_session`（L250）那样过滤 `!peer.is_whitelist`，因此会断开已连白名单节点；但 `PeerRegistry::accept_peer`（`peer_registry.rs:105-111`）对白名单跳过 `is_addr_banned`，导致被断开的白名单节点可立刻重连。
5. **`FIND-NET-05`（P0 文档严重误导：`set_network_active(false)` 不断连既有 peer 且停网新连 peer 永驻 `sync_state: null`）**：`network.rs:1592-1594` 仅写 `AtomicBool`，仅 `CKBHandler`（`protocols/mod.rs:327-390`）检查 `is_active()`。因此既不断开现有会话，也不拦截 `add_node`/`Ping`/`Identify`/`Discovery`/`set_ban`；且停网期间 `add_node` 建连的新 peer 因跳过 `CKBHandler::connected` 导致 `sync_state == null`，恢复 `active=true` 后仍不自动同步，必须 `remove_node` 后重连。
6. **`FIND-NET-06`（P1 隐蔽短路：`add_node` 当 `address` 已含 `/p2p/` 时完全忽略 `params[0]`）**：`net.rs:787-789` 对含 `/p2p/` 的 `address` 直接返回 `multiaddr`，即使 `peer_id` 传空串或非法乱码也成功返回 `null` 并拨号内嵌 peer；且 `add_node` 为异步 fire-and-forget，自连/重复/错误 `peer_id`/端口不可达均同步返 `null`。
7. **`FIND-NET-07`（P2 静默语义：`remove_node` 不存在或自移均返 `null` 且不阻断自动重连）**：`network.rs:1383-1398` 未命中仅打 `error!` 日志，且不清 `peer_store`/`whitelist_peers`，在 `connect_outbound_interval_secs > 0` 下可能被 `OutboundPeerService` 自动回连。
8. **`FIND-NET-08`（P1 隐蔽出参：`BlockRelayOnly` 出站连接在 `get_peers()` 报告 `is_outbound: false`）**：`network/src/peer.rs:46-48` 仅对 `SessionType::Outbound` 返回 `true`，超出 `max_outbound_peers` 落入 `MAX_OUTBOUND_BLOCK_RELAY = 2` 的出站连接会呈现 `is_outbound: false` 且无 `Discovery` 协议。
9. **`FIND-NET-09`（P2 配额公式：`max_inbound = max_peers.saturating_sub(max_outbound_peers)` 与白名单豁免）**：当 `max_peers <= max_outbound_peers` 时 `max_inbound == 0` 拒绝全部非白名单入站；白名单连接豁免全部配额上限，可使 `connections > max_peers`。
10. **`FIND-NET-10`（P2 文档过时：`local_node_info.addresses.score` 恒 `"0x1"` 且 `public_addresses` 过滤私网 IP / 异 ID 直接 `exit(1)`）**：`network.rs:107-115, 363-377` 实证与 `net.rs:52` `"0xff"` 文档示例不符。
11. **`FIND-NET-11`（P2 文档误述：`get_peers().last_ping_duration` 实为 Ping-Pong RTT 而非距上次 Pong 耗时；`ping_peers` 静默吞满队列与协议禁用）**：核验自 `protocols/ping.rs:75`、`rpc/src/module/net.rs:626-628` 与 `network.rs:1602-1606`。
12. **`FIND-NET-12`（P1 高危 Oracle 陷阱：孤立节点本地挖块绝不更新 `sync_state().best_known_block_number`）**：`shared_best_header` 仅在启动初始化（`sync/src/types/mod.rs:1011`）与 P2P `insert_valid_header`（L1141）更新；本地 `generate_block`/`submit_block` 后 `best_known_block_number` 仍停留在 `"0x0"` 直至重启或 P2P 同步；另 `ibd` 为单向锁存（`shared.rs:384`），`min_chain_work` 截低 128 位（`net.rs:739-744`）。
13. **`FIND-NET-13`（P2 过期滞留与 CIDR 键语义：`get_banned_addresses` 不过滤已过期项，且 `delete` 不拆分 CIDR）**：`ban_list.rs:38-40, 44-46, 75-77` 仅每 1024 次 `ban` 清理过期项；`BannedAddr.address` 返回 CIDR 串而非 `jsonrpc-types/src/net.rs:241` 文档误写的 multiaddr。
14. **`FIND-NET-14`（P2 协议配置与跨仓边界：`Sync`/`Identify` 强制不可禁用，全协议版本 `"3"`，Layer 3 底层 P2P 帧归属 Rust 仓）**：核验自 `support_protocols.rs:9, 94-113`、`launcher/src/lib.rs:430-488` 与 `network.rs:867-877`；底层 Tentacle 协议畸形帧/乱序/重放测试严格留给 Rust `ckb-acceptance-tests`。
