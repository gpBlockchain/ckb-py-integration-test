# 域 5：实时订阅域（`SUB` — WS / TCP × 6 Topic 含 `log`）跨接口对账、状态机检验与黄金共享夹具总图

> **所属 Issue**：`gpBlockchain/ckb-py-integration-test#60`（`[5.A][Analysis]`；Parent: `#19`）  
> **文档定位**：域 5（实时订阅域 `SUB`）的**顶层域级总图与 `5.B` 实现阶段唯一架构蓝图**，对标 [`docs/test-design/methodology.md`](../methodology.md) 与 [`docs/test-design/inventory-and-domain-map.md`](../inventory-and-domain-map.md)，无损收口域 5 单卡分析文档（共 **78 个** 原子测试点）。  
> **冻结基线**：
> - **CKB 源码基线**：`nervosnetwork/ckb@develop`（`81a97850650efb68620ae9796b52d5b3c56fd60a`）与发版对照 `v0.211.0`；Pub/Sub 运行时锁定 `jsonrpc-utils 0.6.0` & `jsonrpc-utils-macros 0.3.0`
> - **测试仓目标分支**：`gpBlockchain/ckb-py-integration-test:rewrite/blackbox-v2`（存量起点基线 `64c34a248d2e5559f2cd06260df44e1ee9725efb`，当前落仓基线 `70bf536`）
> - **汇总分析卡来源**：
>   1. [`docs/test-design/rpc/subscription_ws_tcp.md`](../rpc/subscription_ws_tcp.md)（`#60`，`SUB-*` 78 点，覆盖 `Subscription` 模块全部 2 个 RPC × 6 个 Topic × HTTP/WS/TCP 3 种传输通道）
> **更新日期**：2026-12-23

---

## 1. 实时订阅域全景汇总与源码级高危发现台账

### 1.1 78 原子测试点精确汇总表（脚本实查校验）

依据 [`docs/test-design/inventory-and-domain-map.md`](../inventory-and-domain-map.md) 第 2.2 节，域 5 归属 `Subscription` 模块全部 **2 个** JSON-RPC 方法（`subscribe` / `unsubscribe`，由单个 `#[rpc(pub_sub(...))]` 属性展开）× **6 个** Topic（`new_tip_header`、`new_tip_block`、`new_transaction`、`proposed_transaction`、`rejected_transaction`、**`log`**）× **3 种**传输边界（HTTP POST、WebSocket、行分隔 TCP），全文共 **78 个** 原子测试点：

| 序号 | 分析卡文档（Issue） | 覆盖主 RPC 接口与 Topic 范围 | ID 前缀 | `IN` | `OUT` | `SC` | `ST` | `CFG` | 存量已覆盖 | 存量部分覆盖 | 存量未覆盖 | **原子点小计** |
| :-: | --- | --- | :---: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |
| 1 | [`subscription_ws_tcp.md`](../rpc/subscription_ws_tcp.md)（`#60`） | `subscribe`、`unsubscribe`（`Subscription`；WS/TCP/HTTP × 6 Topic 含 `log`） | `SUB-*` | 24 | 22 | 7 | 13 | 12 | 0 | 15 | 63 | **78** |
| **合计** | **1 份终版分析卡** | **2 个注册方法 × 6 Topic × 3 传输层** | **`SUB-*`** | **24** | **22** | **7** | **13** | **12** | **0 (0.0%)** | **15 (19.2%)** | **63 (80.8%)** | **78** |

> **算术精确核对（`explain-the-number`）**：
> - 按六维类别加总：`24 (IN) + 22 (OUT) + 7 (SC) + 13 (ST) + 12 (CFG) = 78`；
> - 按各前缀区间校验：
>   - `IN`：共 **24 个** 原子测试点（`SUB-IN-01` ~ `SUB-IN-24`）；
>   - `OUT`：共 **22 个** 原子测试点（`SUB-OUT-01` ~ `SUB-OUT-22`）；
>   - `SC`：共 **7 个** 原子测试点（`SUB-SC-01` ~ `SUB-SC-07`）；
>   - `ST`：共 **13 个** 原子测试点（`SUB-ST-01` ~ `SUB-ST-13`）；
>   - `CFG`：共 **12 个** 原子测试点（`SUB-CFG-01` ~ `SUB-CFG-12`）；
> - 按存量 Gap 状态加总：`0 (已覆盖) + 15 (部分覆盖) + 63 (未覆盖) = 78`；
> - **跨域边界说明**：`test_cases/ws/test_ws_port.py` 测试的是 P2P `[network].listen_addresses` 的 `/ws` 传输（属域 4 `NET`），不归属域 5；域 1 `chain_miner_and_mutators` 分析卡与域 2 [`tx-pool.md`](./tx-pool.md) 中通过 `INV-SUB-01` 交叉验证了区块写操作与交易池事件对订阅的联动。

---

### 1.2 源码级高危发现、文档严重偏差与存量测试缺陷台账

下表集中归档 `nervosnetwork/ckb@81a97850650efb68620ae9796b52d5b3c56fd60a`、`jsonrpc-utils 0.6.0` 与存量仓库逐行核实的 **10 项高价值发现（`FIND-SUB-01` ~ `FIND-SUB-10`）**，并裁定每项在 `5.B` 自动化测试中的标准处置策略：

| 台账 ID | 类型 | 严重度 | 源码 / 仓库精确依据 | 问题描述与影响 | 涉及原子点 | `5.B` 自动化处置策略 |
| :-: | --- | :-: | --- | --- | --- | --- |
| **`FIND-SUB-01`** | 隐蔽契约不一致（疑似设计遗漏） | **P0** | `rpc/src/service_builder.rs:253-263`；`resource/ckb.toml:187` | `ServiceBuilder::enable_subscription` 缺少 `else { update_disabled_methods("Subscription", meta_io); }`，导致 `rpc.modules` 移除 `"Subscription"`（含 `integration` 默认模板）时返回 **`-32601 Method not found`** 而非其他 9 个模块的 **`-4 RPCModuleIsDisabled`** | `SUB-CFG-01`, `SUB-IN-16`, `SUB-IN-24` | **锁定现状哨兵 + `@pytest.mark.known_ckb_bug("FIND-SUB-01")`**：明确断言禁用后三通道均返 `-32601`（绝非 `-4`），待上游对齐后一键翻转 |
| **`FIND-SUB-02`** | 隐蔽 HTTP 校验非对称 | **P0** | `rpc/src/server.rs:258,287`；`jsonrpc-utils 0.6.0/src/pub_sub.rs:156,201-206` | HTTP POST 传入 `session=None`：`subscribe` 在 L156 **先判 `session`** 直接短路返 **`-32601`**（早于 `params.parse`）；`unsubscribe` 在 L201 **先 `params.parse::<(String,)>()`**（错返 `-32602`）再在 L205 判 `session=None` 返 **`{"result": false}`**（不报错） | `SUB-IN-04`, `SUB-IN-05`, `SUB-IN-16`, `SUB-IN-24` | **固化进 Oracle（`INV-SUB-04`）**：精确断言 `subscribe` 全输入短路 `-32601`，`unsubscribe` 合法串返 `false`、非法型返 `-32602` |
| **`FIND-SUB-03`** | 真实 CKB 出站 >2 MiB 溢出风险（TCP 2 MiB × 双重转义） | **P0** | `rpc/src/server.rs:165,182-188`；`rpc/src/module/subscription.rs:206-207` | TCP `FramedRead`/`FramedWrite` 均构造 `LinesCodec::new_with_max_length(2 * 1024 * 1024)`；叠加 `PublishMsg::result(&json_string)` 双重 JSON `\"` 转义膨胀，真节点实测 `285-tx`、`586,316 B` 满块的 `new_tip_block` 双重 JSON 行达 **`2,172,126 B`（> 2 MiB = `2,097,152 B`）**。实证发现 `tokio_util::codec::LinesCodec::encode` 忽略 `max_length`、仅 `Decoder::decode` 拦截入站 >2 MiB（`SUB-SC-05`），故服务端仍完整写出 >2 MiB 行，对所有遵循 2 MiB 行上限的下游 TCP 客户端解码器构成溢出断连风险 | `SUB-SC-03`, `SUB-SC-04`, `SUB-SC-05` | **锁定现状哨兵 + `@pytest.mark.known_ckb_bug("FIND-SUB-03")`**：同块对比断言双重 JSON 行 `> 2 MiB` 且 WS/TCP 均与 `get_block` 100% 完整对账，同时在 `SUB-SC-05` 锁定入站 >2 MiB TCP 断连与 HTTP 413 |
| **`FIND-SUB-04`** | 真实 CKB 端口绑定静默吞错 | **P1** | `rpc/src/server.rs:70-88,133-150` | `listen_address` 绑定失败 `.unwrap()` 立即退出；但 `ws_listen_address` 与 `tcp_listen_address` 经 `local_addr.ok()` 静默吸收绑定失败（WS 在 spawned task 内 panic 后 `rx_addr` 报错被 `.ok()` 吞掉），节点继续启动但 WS/TCP 端口无监听 | `SUB-CFG-05` | **锁定现状哨兵**：用临时占用端口验证节点仍可响应 HTTP `ping`，但冲突 WS/TCP 端口不可用 |
| **`FIND-SUB-05`** | 隐蔽 Reorg 推送跳块语义 | **P1** | `chain/src/verify.rs:332-409` | 多块分叉重组中，总难度尚未反超旧主链的中间新分叉块走 `else` 侧链分支不调 `notify_new_block`；仅最终反超的新 tip 块调用 1 次 `notify_new_block(block)`，订阅端直接看到高度跳变且不收被回滚块或中间新块 | `SUB-ST-08`, `SUB-ST-09` | **固化进 Oracle（`INV-SUB-02`）**：双节点分叉 `11,12` vs `11',12',13'` 严格断言仅推送 `13'` 单块并跳过 `11'`、`12'` |
| **`FIND-SUB-06`** | 官方文档 4 处直接错误 | **P1** | `rpc/src/module/subscription.rs:27-35,63,77-80,206-207`；`rpc/README.md:5178-5265`；`pub_sub.rs:25-31` | ① 枚举名错写 `logs`（实为 `"log"`）；② `sub_id` 错写 `"0x0"` / 数字 `0`（实为 34 字节随机 `"0x<32hex>"`）；③ `params.result` 错写 JSON Object（实为双重编码 JSON String）；④ 未说明同步拒收与 `remove`/`clear` 不推 `rejected_transaction` | `SUB-IN-11`, `SUB-IN-21`, `SUB-OUT-01`, `SUB-OUT-02`, `SUB-OUT-18` | **以源码定真值（`INV-SUB-02`）**：逐项锁定真实编码与边界，汇总纠偏清单回馈上游文档 |
| **`FIND-SUB-07`** | WS/TCP 绕过 `rpc_batch_limit` 与 WS 60s Keepalive 隐式断连 | **P1** | `rpc/src/server.rs:103-108,166-171,275-282`；`jsonrpc-utils 0.6.0/src/stream.rs:31-36,151-195`；`axum_utils.rs:65-72` | ① `JSONRPC_BATCH_LIMIT` 仅拦截 HTTP POST（含 WS 端口 POST），WS 帧与 TCP 行帧完全绕过；② WS 默认 `keep_alive=true`（19s 发 Ping，60s 无入站 Text/Pong 断开且忽略 Binary 帧），TCP 默认 `keep_alive=false` | `SUB-IN-01`, `SUB-ST-11`, `SUB-ST-12`, `SUB-CFG-07` | **固化进 Oracle（`INV-SUB-04`）**：L1 锁定 Batch 绕过，L2 锁定 WS 19s Ping / 60s Idle Close vs TCP 长空闲 |
| **`FIND-SUB-08`** | `mine_mode=false` 静默 `proposed_transaction` & 预提案直入跳过 `new_transaction` | **P2** | `tx-pool/src/process.rs:1037-1043,1069-1115` | ① 预提案交易直入 `Proposed` 仅调 `call_proposed` 不调 `call_pending`；② 无 `[block_assembler]` 时 `_update_tx_pool_for_reorg` 跳过 `if mine_mode`，普通池交易永不推 `proposed_transaction` | `SUB-OUT-13`, `SUB-OUT-14`, `SUB-CFG-12` | **固化进 Oracle（`INV-SUB-01`）**：双路径与无矿工模式均设独立断言 |
| **`FIND-SUB-09`** | `log` Topic 滞后自激与 `try_send` 无阻塞丢弃 | **P2** | `rpc/src/module/subscription.rs:230-232`；`notify/src/lib.rs:381-388,494-498` | `RecvError::Lagged(cnt)` 打印 `error!("subscription lagged error: {:?}", cnt)`，在主 filter 含 `error` 时该日志自身会回流 `log` Topic；且 `notify_log` 全程 `try_send` 满队静默丢弃 | `SUB-SC-06`, `SUB-OUT-19` | **固化进 Oracle（`INV-SUB-06`）**：`SUB-SC-06` 用有界事件计数 + deadline 验证 Lag 后不断连且恢复接收最新事件 |
| **`FIND-SUB-10`** | 存量测试与框架多重缺陷 | **P1** | `test_cases/replace_rpc/test_{sub_telnet_with_websocket,telnet,websocket,rpc}.py`；`framework/test_node.py:240-242,414-466` | ① 存量含多处 0 断言用例、仅比 `len()` 弱断言、Python 3.13 已删除的 `telnetlib`、`read_very_eager()` 竞态、300s 硬 `sleep` 与 10,000 连接爆 fd；② `test_node.py` 存在单开 WS `KeyError`、报错文案错写与丢弃 `sub_id` Bug | 全部 78 点（`5.B.0` + `5.B.5`） | **在 `5.B.0` 建清洁双工客户端与对账器，在 `5.B.5` 修复 `test_node.py` 并归档/瘦身 `replace_rpc/`** |

---

## 2. 域级跨接口不变量清单（`INV-SUB-01` ~ `INV-SUB-06`）与复用客户端/对账器设计

### 2.1 域 5 跨接口不变量唯一权威定义表

| 不变量 ID | 名称 | 参与对账的接口集合 | 必须成立的精确数学与状态不变量（基于冻结源码真值） | 跨域挂钩 |
| --- | --- | --- | --- | --- |
| **`INV-SUB-01`** | **业务 Topic 与 HTTP RPC 逐字段强一致守恒** | `subscribe(new_tip_header / new_tip_block / new_transaction / proposed_transaction / rejected_transaction)` ↔ `get_header`、`get_header_by_number`、`get_block`、`get_raw_tx_pool(true)`、`get_transaction`、`get_pool_tx_detail_info` | 1. `decode(new_tip_header) == get_header(h.hash) == get_header_by_number(h.number)`（12 键逐字段相等）；<br>2. `decode(new_tip_block) == get_block(b.header.hash, "0x2", false)`（含 `extension` 存在性一致）；<br>3. `decode(new_transaction)` / `decode(proposed_transaction)` 的 `transaction`/`cycles`/`size`/`fee`/`timestamp` 与 `get_raw_tx_pool(true)`、`get_transaction(h, "0x2", false)`、`get_pool_tx_detail_info(h)` 逐 Shannon/Cycle/Byte/ms 相等；<br>4. `decode(rejected_transaction) == [entry, reject]` 中 `reject == json.loads(get_transaction(h).tx_status.reason)`；<br>5. 同步拒收、`remove_transaction`、`clear_tx_pool`、Reorg 冲突静默丢弃均绝不推 `rejected_transaction` | `INV-CHAIN-01`<br>`INV-CHAIN-02`<br>`INV-POOL-02`<br>`INV-POOL-03`<br>`INV-POOL-05` |
| **`INV-SUB-02`** | **帧格式、双重 JSON 编码与主链因果守恒** | `subscribe` 响应帧 & 全部 6 Topic 推送帧 | 1. `sub_id` 必匹配 `^0x[0-9a-f]{32}$`（固定 34 字节随机小写 hex）；<br>2. 推送帧顶层精确 3 键 `{"jsonrpc":"2.0","method":"subscribe","params":{"subscription":sub_id,"result":<str>}}`（无 `id`），`params.result` 恒为合法 JSON 字符串；<br>3. 主链每推进 1 块，同块 `new_tip_header` 与 `new_tip_block` 1:1 严格成对且 `header == block.header`；侧链/叔块、重复块、`truncate` 严格零推送；多块 Reorg 仅推送最终反超的 `new_best_block` | `INV-CHAIN-01` |
| **`INV-SUB-03`** | **会话级 `(session_id, sub_id)` 隔离与生命周期守恒** | 同/跨连接 `subscribe`、`unsubscribe`、连接关闭（WS Close / TCP FIN / RST） | 1. 单连接多 Topic 与同 Topic 重复订阅各获互异 `sub_id`、路由独立互不串话；<br>2. `unsubscribe(id)` 仅命中本连接活跃 `(session_id, id)` 时返 `true` 并终止该 ID 推送；重复退订、不存在 ID、跨连接 ID、大小写/空白变体、HTTP POST 退订恒返 `false` 且不影响任何活跃订阅；<br>3. 连接断开后服务端自动中止转发任务并清理订阅表，零泄漏、零跨连接影响 | — |
| **`INV-SUB-04`** | **WS / TCP 行为等价与三传输层精确分界守恒** | HTTP POST（`listen_address` / `ws_listen_address`）、WS Upgrade、TCP `LinesCodec` | 1. 正常载荷（行长 < 2 MiB）下，WS 与 TCP 对全 6 Topic 的事件序列、解码字段、错误码与退订真值 100% 等价；<br>2. 精确锁定传输边界：HTTP POST `subscribe` 恒短路 `-32601`，`unsubscribe` 合法串返 `false` / 非法型返 `-32602`；TCP 入站读行长硬上限 2 MiB（`Decoder::decode` 断连，而出站 `LinesCodec::encode` 忽略 `max_length` 构成下游 2 MiB 客户端解码器溢出风险）且 `keep_alive=false`；WS `keep_alive=true`（19s Ping / 60s Idle Close）且免受 2 MiB 行长限制；WS/TCP 均绕过 `rpc_batch_limit` | — |
| **`INV-SUB-05`** | **`log` Topic 主过滤耦合、纯文本与隔离守恒** | `subscribe("log")`、`Debug::update_main_logger`、`Debug::set_extra_logger`、`[logger]`、`CKB_LOG` | 1. `decode(log)` 固定 4 键 `{"message","level","target","date"}`：`level ∈ {"error","warn","info","debug","trace"}`、`date` 匹配 `^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} \+00:00$`、`message` 绝不含 ANSI 码 `\x1b[`；<br>2. 严格仅受主 logger `filter` 控制（`CKB_LOG` > `[logger].filter`，`update_main_logger` 热生效）；<br>3. 与 `log_to_stdout`/`log_to_file`/`color` 解耦，与 `extra_logger`（静态配置与 `set_extra_logger`）严格隔离 | — |
| **`INV-SUB-06`** | **慢消费者背压隔离与 Lag 自恢复守恒** | 慢消费订阅连接、并行健康订阅连接、链/池/日志事件源 | 单连接消费停滞超过 `NOTIFY_CHANNEL_SIZE (128)` + `Session.raw_tx (4/8)` 仅触发该连接自身 `RecvError::Lagged` 丢旧续新，不断开该连接，不阻塞同节点其他健康订阅者，亦不阻塞出块/入池/日志主线程 | — |

---

### 2.2 复用客户端 `framework/subscription_client.py` 与对账器 `framework/subscription_asserter.py` 架构设计

严格遵循 `.pylintrc`（**`max-args=5`**（含 `self`，即实例方法除 `self` 外最多 **4** 个参数）、`max-line-length=100`），彻底取代 `telnetlib` 与易竞态的 `read_very_eager()`，内置**推送/响应双工分流器（Demultiplexer）**，解决活跃高频订阅（尤其是 `"log"` Topic）下调用 `unsubscribe` / `subscribe` / 常规 RPC 时推送帧先于响应帧到达导致的串帧问题：

```python
"""Domain 5 (SUB) duplex WS/TCP subscription client & multi-view reconciler.

Adheres strictly to .pylintrc (max-args=5, max-line-length=100).
"""
from collections import deque
from dataclasses import dataclass
import json
import re
import socket
import struct
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple
from websocket import WebSocketTimeoutException, create_connection

SUB_ID_RE = re.compile(r"^0x[0-9a-f]{32}$")
LOG_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} \+00:00$")
LOG_LEVELS = frozenset({"error", "warn", "info", "debug", "trace"})
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")
ALL_TOPICS = (
    "new_tip_header",
    "new_tip_block",
    "new_transaction",
    "proposed_transaction",
    "rejected_transaction",
    "log",
)


@dataclass(frozen=True)
class PushEvent:
    """Validated and decoded subscription push notification."""

    sub_id: str
    raw_result_str: str
    payload: Any
    raw_frame: Dict[str, Any]


class BaseDuplexRpcClient:
    """Base JSON-RPC 2.0 duplex client with response/notification demultiplexer."""

    def __init__(self, timeout: float = 10.0) -> None:
        self._timeout = timeout
        self._next_id = 1
        self._push_buffer: Deque[Dict[str, Any]] = deque()

    def _send_text(self, text: str) -> None:
        raise NotImplementedError

    def _recv_raw_frame(self, timeout: float) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def call_full(
        self,
        method: str,
        params: Any = None,
        req_id: Optional[Any] = None,
        omit_params: bool = False,
    ) -> Dict[str, Any]:
        """Send JSON-RPC request and buffer interleaved push frames until matching `id`."""
        call_id = self._next_id if req_id is None else req_id
        if req_id is None:
            self._next_id += 1
        payload: Dict[str, Any] = {"id": call_id, "jsonrpc": "2.0", "method": method}
        if not omit_params:
            payload["params"] = params
        self._send_text(json.dumps(payload))
        deadline = time.monotonic() + self._timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Timed out waiting RPC response id={call_id!r}")
            frame = self._recv_raw_frame(remaining)
            assert frame is not None, f"Connection closed waiting response for {method}"
            if frame.get("method") == "subscribe" and "id" not in frame:
                self._push_buffer.append(frame)
                continue
            return frame

    def subscribe(self, topic: str) -> str:
        """Subscribe to `topic`, verify wire `sub_id` format, and return `sub_id`."""
        resp = self.call_full("subscribe", [topic])
        assert "result" in resp and "error" not in resp, f"subscribe failed: {resp!r}"
        sub_id = resp["result"]
        assert_sub_id_format(sub_id)
        return sub_id

    def unsubscribe(self, sub_id: str) -> bool:
        """Unsubscribe `sub_id` and return boolean result."""
        resp = self.call_full("unsubscribe", [sub_id])
        assert "result" in resp and "error" not in resp, f"unsubscribe failed: {resp!r}"
        assert isinstance(resp["result"], bool), f"expected bool, got {resp!r}"
        return resp["result"]

    def recv_push(
        self, timeout: float = 5.0, sub_id: Optional[str] = None
    ) -> Optional[PushEvent]:
        """Pop buffered or receive next push notification matching optional `sub_id`."""
        ...

    def wait_push(
        self,
        predicate: Callable[[PushEvent], bool],
        timeout: float = 10.0,
        sub_id: Optional[str] = None,
    ) -> PushEvent:
        """Wait until a decoded push satisfies `predicate` within deadline (zero sleep)."""
        ...


class TcpSubscriptionClient(BaseDuplexRpcClient):
    """Line-delimited TCP client over stdlib `socket` (supports raw bytes & RST close)."""

    def __init__(self, host: str, port: int, timeout: float = 10.0) -> None:
        super().__init__(timeout=timeout)
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._reader = self._sock.makefile("rb")

    def send_raw_bytes(self, data: bytes) -> None:
        """Send arbitrary raw bytes (for non-UTF-8 / >2 MiB line limit tests)."""
        self._sock.sendall(data)

    def close_abrupt(self) -> None:
        """Force TCP RST via SO_LINGER(1, 0) to verify abrupt disconnect cleanup."""
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        self._sock.close()


class WsSubscriptionClient(BaseDuplexRpcClient):
    """WebSocket JSON-RPC client over `websocket-client` (supports Binary/Ping frames)."""

    def __init__(self, host: str, port: int, timeout: float = 10.0) -> None:
        super().__init__(timeout=timeout)
        self._ws = create_connection(f"ws://{host}:{port}", timeout=timeout)


def assert_sub_id_format(sub_id: Any) -> str:
    """Assert `sub_id` matches `^0x[0-9a-f]{32}$` (INV-SUB-02)."""
    assert isinstance(sub_id, str) and SUB_ID_RE.match(sub_id), f"bad sub_id: {sub_id!r}"
    return sub_id


def decode_push_frame(frame: Dict[str, Any], expected_sub_id: Optional[str] = None) -> PushEvent:
    """Validate outer notification envelope & double-JSON `params.result` (INV-SUB-02)."""
    assert set(frame.keys()) == {"jsonrpc", "method", "params"}, f"bad keys: {frame!r}"
    assert frame["jsonrpc"] == "2.0" and frame["method"] == "subscribe"
    params = frame["params"]
    assert set(params.keys()) == {"subscription", "result"}
    sub_id = assert_sub_id_format(params["subscription"])
    if expected_sub_id is not None:
        assert sub_id == expected_sub_id
    raw_result = params["result"]
    assert isinstance(raw_result, str), f"expected double-encoded JSON str, got {type(raw_result)}"
    return PushEvent(sub_id=sub_id, raw_result_str=raw_result, payload=json.loads(raw_result), raw_frame=frame)


class SubscriptionAsserter:
    """Domain 5 multi-view reconciler verifying INV-SUB-01..06 against HTTP RPC."""

    def __init__(self, http_rpc: Any) -> None:
        self.rpc = http_rpc

    def reconcile_header(self, event: PushEvent) -> Dict[str, Any]:
        """Verify 12-key HeaderView schema & exact parity with get_header (INV-SUB-01)."""
        ...

    def reconcile_block(self, event: PushEvent) -> Dict[str, Any]:
        """Verify BlockView schema & exact parity with get_block(h, '0x2', False)."""
        ...

    def reconcile_pool_tx(self, event: PushEvent, bucket: str) -> Dict[str, Any]:
        """Verify PoolTransactionEntry against get_raw_tx_pool(True) & get_transaction."""
        ...

    def reconcile_rejected_tx(
        self, event: PushEvent, expected_type: Optional[str] = None
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Verify [PoolTransactionEntry, PoolTransactionReject] vs get_transaction.reason."""
        ...

    def assert_log_entry(self, event: PushEvent) -> Dict[str, Any]:
        """Verify 4-key LogEntry, UTC ms date, valid level & zero ANSI codes (INV-SUB-05)."""
        ...
```

---

## 3. 核心状态机形式化建模与违例路径筛查

### 3.1 `Session + SubscriptionMap + Broadcast(128) + NotifyService + Logger + Reorg` 联合状态图

```mermaid
stateDiagram-v2
    [*] --> Disconnected : 客户端未建连

    Disconnected --> ConnectedNoSub : WS Upgrade(keep_alive=true 19s/60s) 或 TCP Connect(2MiB LinesCodec)
    Disconnected --> HttpStateless : HTTP POST(Session=None)

    HttpStateless --> HttpStateless : subscribe -> 短路-32601; unsubscribe(合法串) -> false; unsubscribe(非法参) -> -32602

    ConnectedNoSub --> Subscribed : subscribe(6合法Topic) -> 生成34B随机sub_id, 注册(session_id,sub_id), rx=broadcast(128).subscribe()
    ConnectedNoSub --> ConnectedNoSub : subscribe(非法Topic/logs/多参) -> -32602; unsubscribe(任意串) -> false
    ConnectedNoSub --> Closed : 客户端Close/RST / WS 60s无入站帧 / TCP>2MiB行 / 节点SIGTERM

    Subscribed --> Subscribed : 正常事件到达 -> 双重JSON编码写session.raw_tx(WS=8/TCP=4) -> 推送frame
    Subscribed --> Subscribed : 同连接再subscribe(同或异Topic) -> 追加独立sub_id
    Subscribed --> Subscribed : 跨连接或HTTP调unsubscribe(sub_id) -> false(保持活跃)
    Subscribed --> Lagged : 消费停滞超128+raw_tx -> RecvError::Lagged(cnt) -> 记error日志跳过旧帧
    Lagged --> Subscribed : 客户端恢复读取 -> 续推最新事件(不断连)

    Subscribed --> Unsubscribed : 同连接unsubscribe(sub_id) -> handle.abort() 返true, 从Map移除
    Unsubscribed --> Unsubscribed : 再次unsubscribe(sub_id) -> 返false(不报错)
    Unsubscribed --> Subscribed : 重新subscribe -> 分配新sub_id恢复推送

    Subscribed --> Closed : 客户端Close/RST -> raw_tx.closed()触发自动移除Map / TCP入站>2MiB断连 / WS 60s超时 / 节点SIGTERM
    Lagged --> Closed : 客户端Close/RST / 节点SIGTERM
    Unsubscribed --> Closed : 客户端Close/RST / 节点SIGTERM
    Closed --> [*] : 连接销毁且订阅不跨重启持久化
```

### 3.2 形式化违例路径筛查表（8 条高危交错路径 `PATH-SUB-01` ~ `PATH-SUB-08`）

| 路径 ID | 高危交错序列 | 违背的直觉不变量 / 隐藏陷阱 | 源码根因定位 | 承接夹具组与原子点 |
| :-: | --- | --- | --- | --- |
| **`PATH-SUB-01`** | `rpc.modules` 移除 `"Subscription"` → WS 调 `subscribe(["new_tip_header"])` | **违例**：直觉以为禁用模块同 `Chain`/`Pool` 返 `-4`，实际返 `-32601` | `rpc/src/service_builder.rs:253-263` 缺 `else update_disabled_methods` | `FG-SUB-04`：`SUB-CFG-01` |
| **`PATH-SUB-02`** | HTTP POST 分别发 `subscribe([123])` 与 `unsubscribe([123])` 及 `unsubscribe([live_ws_id])` | **违例**：同为 Pub/Sub 方法，HTTP 下前者短路 `-32601`，后者先验参 `-32602` 且合法串返成功 `false` | `jsonrpc-utils 0.6.0/src/pub_sub.rs:156,201-206` 校验顺序相反 | `FG-SUB-01`：`SUB-IN-04`, `SUB-IN-05`, `SUB-IN-16`, `SUB-IN-24` |
| **`PATH-SUB-03`** | 构造 `285-tx`、`586,316 B` 满块 → `submit_block` → WS & TCP 同屏订阅 `new_tip_block` | **违例**：双重 JSON 转义把 `586,316 B` 满块膨胀至 **`2,172,126 B > 2 MiB`**；实证 `LinesCodec::encode` 忽略 `max_length` 仅 `Decoder::decode` 拦截入站 >2 MiB，服务端仍发出超长行，对 2 MiB 客户端解码器构成溢出风险 | `rpc/src/server.rs:165` + `subscription.rs:206-207` + `tokio_util::codec::LinesCodec` | `FG-SUB-03`：`SUB-SC-04` |
| **`PATH-SUB-04`** | 双节点分叉（A: 11,12；B: 11',12',13'）→ 重连触发 Reorg → 观测 A 的 `new_tip_header`/`new_tip_block` | **违例**：订阅端以为会收到 11'、12'、13' 三块，实际 11'、12' 走侧链静默，**仅推送 13' 一块** | `chain/src/verify.rs:332-409` 仅 `new_best_block==true` 调 `notify_new_block` | `FG-SUB-03`：`SUB-ST-08`, `SUB-ST-09` |
| **`PATH-SUB-05`** | 主 `filter="off"` + `set_extra_logger("p", {"filter":"info"})` + `log_to_stdout=false, log_to_file=false` → 订阅 `"log"` | **违例**：`extra_logger` 不流入 `log` Topic；反之关掉 stdout/file 后只要主 filter 命中仍持续推送无 ANSI 文本 | `util/logger-service/src/lib.rs:220-249` `notify_log` 仅挂于 `if is_match` 内 | `FG-SUB-02`：`SUB-OUT-22`；`FG-SUB-04`：`SUB-CFG-11` |
| **`PATH-SUB-06`** | `send_transaction` 同步低费率拒收 / `remove_transaction` / `clear_tx_pool` / Reorg 冲突旧块 tx → 监听 `rejected_transaction` | **违例**：4 类“被拒/移除”动作均不经 `callbacks.call_reject`，**严格零推送**，仅入池后由池回调移出才推送 | `tx-pool/src/process.rs:406-460,885-938` | `FG-SUB-02`：`SUB-OUT-18`；`FG-SUB-03`：`SUB-ST-09` |
| **`PATH-SUB-07`** | 活跃 `"log"`（`debug` 级高频推送）连接上发起 `unsubscribe(sub_id)` | **客户端串帧陷阱**：若客户端未区分通知帧与响应帧，读到的首帧可能是先入 `sink` 的 `log` 通知而非 `unsubscribe` 响应 | `stream.rs:162-189` 异步交错输出；要求 `BaseDuplexRpcClient` 内置 Demux | `FG-SUB-01`：`SUB-ST-06`；`FG-SUB-02`：`SUB-OUT-21` |
| **`PATH-SUB-08`** | 慢消费者停止读取导致 `broadcast(128)` Lag → `subscription.rs:231` 打 `error!` 日志 → 主 filter 含 `error` | **自激回环**：Lag 日志本身作为 `error` 级日志回流 `log` 广播通道；同时验证慢消费者不断连且不拖垮并行健康连接 | `subscription.rs:230-232` + `notify/src/lib.rs:381-388` `try_send` | `FG-SUB-03`：`SUB-SC-06` |

---

## 4. 78 原子点无损合并：Domain 5 黄金共享夹具架构（`FG-SUB-01` ~ `FG-SUB-04`）

### 4.1 压缩原理与存量耗时对比基线

- **存量性能痛点**：`test_cases/replace_rpc/` 4 文件重复预挖 **400 块** + 硬编码 **333+ 秒 `time.sleep`**（`test_websocket.py:82` 300s、`test_telnet.py:82` 30s、`test_sub_telnet_with_websocket.py:211` 3s）+ 10,000 WS 连接爆 fd，全量耗时 **8–10 分钟**却覆盖不足 20% 且 `log` 为 0。
- **无损合并策略**：按「相同 `ckb.toml` 配置 + 共享 15 块单节点轻夹具 + 零盲等条件等待」将全量 **78 个原子测试点** 100% 双射压入 **4 个域级黄金共享夹具组（`FG-SUB-01` ~ `FG-SUB-04`）**，全部 **L0 Smoke（52 点，66.7%）仅需 1 次单节点启停，耗时 ~15–22 秒（提速 > 20×）**！

### 4.2 4 大黄金共享夹具组总表（78 / 78 唯一主归属精确双射）

| 夹具组 ID | 黄金夹具名称与拓扑 | 核心执行编排与一鱼多吃策略 | 主归属原子点精确集合（唯一主归属） | 分布 (`IN/OUT/SC/ST/CFG`) | 合计 |
| --- | --- | --- | --- | :---: | :-: |
| **`FG-SUB-01`**<br>协议帧、入参边界与会话生命周期快跑组 | **`GoldenSubSingleNodeFixture`**<br>1 节点，默认配置 + WS + TCP + Debug + IntegrationTest，预挖 15 块（`sub_golden_node` 为 `module` 作用域，各套件文件独立 15 块热节点隔离状态） | `@pytest.mark.parametrize` 毫秒级批跑：畸形 JSON/非 UTF-8/WS Binary、三端口错协议与 `/ping`、HTTP POST `subscribe(-32601)` vs `unsubscribe(false/-32602)` 非对称、`subscribe`/`unsubscribe` 7 类入参边界（含 `"logs"` 拼写错与数字 `0` 回归）、跨层优先级 `P` 哨兵、34 字节随机 `sub_id` 与双重 JSON 契约、退订真值、单连 6 Topic / 同 Topic 重复订阅、跨连接隔离、正常/RST 断连清理、`pipeline_size=4` 帧交错 | • **IN (24)**：`SUB-IN-01`~`24`<br>• **OUT (3)**：`SUB-OUT-01`~`03`<br>• **ST (5)**：`SUB-ST-01`~`04`, `06` | `24 / 3 / 0 / 5 / 0` | **32** |
| **`FG-SUB-02`**<br>单节点 6 Topic 真值、`log` 热过滤、RBF 与 HTTP 强一致对账组 | **`GoldenSubSingleNodeFixture`**<br>独立 `module` 作用域 15 块热节点（L1 末尾追加轻量短过期/小池子夹具验证全 5 类拒绝 + 停机重启 + 并发竞态） | **一条线性业务流 + `SubscriptionAsserter` 同时验 WS/TCP 双通道与 HTTP RPC 全对账**：<br>① 空块/含 tx/提案/32B `extension` 块驱动 `new_tip_header` + `new_tip_block` 1:1 对账及侧链/重复块/`truncate`/`process_block_without_verify` 边界；<br>② 常规/预提案/孤儿唤醒交易驱动 `new_transaction` + `proposed_transaction` 双路径、窗口过期回退及全静默反例；<br>③ `A->B` 父子链 RBF 替换验证 `rejected_transaction`（精确 2 条）与 `new_transaction`（精确 1 条）及全视图对账 + 同步拒收/`remove`/`clear` 静默；<br>④ **`log` Topic 专项**：4 键 Schema / UTC 毫秒正则 / 无 ANSI 码 / 块日志对账 / `update_main_logger` 热切换 / `extra_logger` 隔离与 `stdout=false,file=false` 独立；<br>⑤ L1 末尾追加全 5 类拒绝原因、优雅关闭重启非持久性与高并发读写竞态 | • **OUT (19)**：`SUB-OUT-04`~`22`<br>• **ST (4)**：`SUB-ST-05`, `07`, `10`, `13` | `0 / 19 / 0 / 4 / 0` | **23** |
| **`FG-SUB-03`**<br>双节点 Reorg、极限尺度（>2 MiB 溢出风险）与背压 Lag 专项组 | **`GoldenSubScaleAndReorgFixture`**<br>1–2 节点，预挖 15 块，复用纯 Python 大交易/大块构造器（挂钩 `E2E-03`、`E2E-04`） | ① 双节点分叉重组一次锁定「跳过中间新分叉块仅推新 tip（`FIND-SUB-05`）」+ 4 类池事件矩阵（回池重推 / 冲突静默 / `header_dep` 拒绝 / 池双花拒绝）；<br>② `512_000 B`（多撑大源）与 `512_001 B` 静默、`550 KB` 单大 tx 满块、**`285-tx 586,316 B` 满块双重 JSON 行达 `2,172,126 B > 2 MiB`（实证 `LinesCodec::encode` 忽略 `max_length` 仅入站 `Decoder::decode` 拦截，构成下游客户端 2 MiB 溢出风险，`FIND-SUB-03`）**、入站 >2 MiB 对抗；<br>③ 慢消费超 128 条 `Lagged` 恢复与并行健康连接零干扰（`INV-SUB-06`）；L2 追加 60 连接多 Topic 扇出压测 | • **SC (7)**：`SUB-SC-01`~`07`<br>• **ST (2)**：`SUB-ST-08`, `09` | `0 / 0 / 7 / 2 / 0` | **9** |
| **`FG-SUB-04`**<br>模块开关、端口配置、Notify/Logger 矩阵与 WS 60s Keepalive 组 | **`IsolatedSubConfigFixture`**<br>1 节点 0–10 块极速启停，按配置兼容度聚合成 4 组轻量切换 | ① **Config-S1**：移除 `"Subscription"` 验证三通道均返 `-32601`（`FIND-SUB-01`）+ 单开 WS / 单开 TCP + 冲突端口静默降级（`FIND-SUB-04`）；<br>② **Config-S2**：`rpc_batch_limit=2` + `enable_deprecated_rpc=true` 验证 HTTP 限流 vs WS/TCP 绕过（`FIND-SUB-07`）；<br>③ **Config-S3**：`[notify]` `notify_tx_timeout`/`script_timeout` 99 拒收 & 100 合法 + `new_block_notify_script` 协同与慢脚本不阻塞订阅；<br>④ **Config-S4**：`[logger]` `CKB_LOG` 覆盖、`stdout=false,file=false` + 静态 `extra` 隔离；L2 追加无 `[block_assembler]` 静默 `proposed_transaction` 与 WS 19s Ping / 60s Idle Close vs TCP 长空闲 | • **ST (2)**：`SUB-ST-11`, `12`<br>• **CFG (12)**：`SUB-CFG-01`~`12` | `0 / 0 / 0 / 2 / 12` | **14** |
| **合计** | **3 类共享夹具 / 4 个场景组** | **覆盖全部 `SUB-*` 原子点（0 遗漏、0 重复）** | **78 / 78 严格双射** | **`24 / 22 / 7 / 13 / 12`** | **78** |

### 4.3 硬性数学校验（100% 双射）

- **按夹具组加总**：`32 (FG-SUB-01) + 23 (FG-SUB-02) + 9 (FG-SUB-03) + 14 (FG-SUB-04) = 78`；
- **按类别横向加总**：`IN (24) + OUT (3+19=22) + SC (7) + ST (5+4+2+2=13) + CFG (12) = 78`；
- **双向集合校验**：`⋃(FG-SUB-01..04) == ALL_78_SUB_IDS` 且两两交集 `FG-SUB-i ∩ FG-SUB-j == ∅`。

---

### 4.4 L0 / L1 / L2 三级回归分布与量化提速目标

| 回归级别 | 触发时机 | 纳入夹具组与原子点子集 | 增量点数 | 累计覆盖数（占比） | 节点启停数 | 预估总耗时 | 对比存量 `replace_rpc/` 收益 |
| --- | --- | --- | :-: | :---: | :-: | :-: | --- |
| **L0 Smoke**（PR 门禁） | 每次 PR 提交 / 合并前必跑 | `FG-SUB-01` 全量（32）+ `FG-SUB-02` 核心快路径（20：`SUB-OUT-04..16,18..22`、`SUB-ST-05,07`） | **+52** | **52 / 78 (66.7%)** | **2 次**（每测试模块独立 `module`-scope 15 块热节点） | **~15–22s** | 相比原 `replace_rpc/`（400 块 + 333s 盲等），**耗时压缩 > 95%，全 6 Topic（含 `log`）与 HTTP 强一致对账一次跑通** |
| **L1 Core**（发版必跑） | Release / RC / 主干回归 | L0 全部（52）+ `FG-SUB-02` L1（3：`SUB-OUT-17`、`SUB-ST-10,13`）+ `FG-SUB-03` 核心（8：`SUB-SC-01..06`、`SUB-ST-08,09`）+ `FG-SUB-04` 配置核心（11：`SUB-CFG-01..10`、`SUB-ST-12`） | **+22** | **74 / 78 (94.9%)** | **~7 次轻量启停** | **~60–90s** | 覆盖 95% 全域契约（含 Reorg、>2 MiB 行溢出风险、Lag 恢复、模块/Notify/Logger 配置），耗时仍不足存量单个 `test_websocket.py` 的 1/4 |
| **L2 Full**（全量 / 夜间） | Nightly 全量配置矩阵 | L1 全部（74）+ `FG-SUB-03` L2（1：`SUB-SC-07` 60 连接扇出）+ `FG-SUB-04` L2（3：`SUB-CFG-11,12`、`SUB-ST-11` 60s WS Keepalive） | **+4** | **78 / 78 (100.0%)** | **+2 次启停** | **~145–180s** | 100% 原子点全覆盖（含不可压缩的 60s WS Keepalive 物理窗口），较存量仍提速 > 70% 且零 fd 爆仓风险 |

---

## 5. `5.B` 实现阶段父子 Issue 拆分蓝图（零冲突并行隔离）

所有实现叶子 Issue 挂载于父 Issue **`#19`（`[Domain 5] 实时订阅域（WS / TCP Subscription）测试体系重写`）** 下（或拆设汇总子父单 `[5.B][Implementation]`），严格套用 [`docs/test-design/leaf-issue-template.md`](../leaf-issue-template.md) 模板 B 与「**并行叶子零文件冲突**」纪律。

### 5.1 执行依赖 DAG

```mermaid
flowchart LR
    A60["#60 (5.A): Subscription六维分析与域5总图"] --> B0["5.B.0 域5底座: subscription_client + subscription_asserter + conftest"]
    B0 --> B1["5.B.1 FG-SUB-01: 协议帧/入参/会话生命周期 32点 (L0)"]
    B0 --> B2["5.B.2 FG-SUB-02: 6 Topic真值/log热过滤/RBF/HTTP对账 23点 (L0+L1)"]
    B0 --> B3["5.B.3 FG-SUB-03: 双节点Reorg/2MiB尺度/Lag背压 9点 (L1+L2)"]
    B0 --> B4["5.B.4 FG-SUB-04: 模块/端口/Notify/Logger配置与Keepalive 14点 (L1+L2)"]
    B1 --> B5["5.B.5 域5收口: 修test_node缺陷、归档replace_rpc慢用例与78/78验收"]
    B2 --> B5
    B3 --> B5
    B4 --> B5
```

> **并行度优势**：`5.B.0` 合入后，**`5.B.1` ~ `5.B.4` 全部 4 个核心实现叶子可 100% 无冲突并行交付**（各独占独立测试文件，零共享文件写入冲突），最后由 `5.B.5` 统一收口框架缺陷修复、旧用例清理与 `check_test_design_matrix.py --strict` 78/78 闭环验收。

### 5.2 `5.B` 叶子 Issue 精确拆分表

| 叶子编号 | 建议 GitHub Issue 标题 | 前置依赖 (`Blocked by`) | 精确允许新增/修改文件白名单（零冲突隔离） | 覆盖原子点 ID 与数量 | 回归分级 | 耗时预算 | 同步修复 / 清理要点 |
| :-: | --- | --- | --- | --- | :-: | :-: | --- |
| **`5.B.0`** | `[5.B.0][Impl] 建设域 5 双工订阅客户端 subscription_client、多视图对账器 subscription_asserter 与轻量夹具底座` | `#60`（本文） | • `framework/subscription_client.py`<br>• `framework/subscription_asserter.py`<br>• `test_cases/subscription_v2/__init__.py`<br>• `test_cases/subscription_v2/conftest.py` | 底座支撑全量 **78** 点与 `INV-SUB-01..06` | `L0` 底座 | 纯单测 < 2s；夹具冒烟 ≤ 6s | 内置响应/推送 Demultiplexer，彻底淘汰 `telnetlib` 与 `read_very_eager()` |
| **`5.B.1`** | `[5.B.1][Impl] 落地 FG-SUB-01 Subscription 协议帧、HTTP 非对称、入参边界与会话生命周期套件（32 点）` | `5.B.0` | • `test_cases/subscription_v2/test_sub_protocol_and_session.py` | **32 点**：`SUB-IN-01`~`24`、`SUB-OUT-01`~`03`、`SUB-ST-01`~`04`, `06` | **L0 (32)** | ≤ 12s（复用单节点毫秒级参数化） | 锁定 `FIND-SUB-02`（HTTP 非对称）与 `FIND-SUB-06`（`"logs"` / 数字 `0` / 34B `sub_id` / 双重 JSON） |
| **`5.B.2`** | `[5.B.2][Impl] 落地 FG-SUB-02 6 Topic 全生命周期真值、log 热过滤、RBF 与 HTTP 强一致对账套件（23 点）` | `5.B.0` | • `test_cases/subscription_v2/test_sub_topics_and_reconcile.py` | **23 点**：`SUB-OUT-04`~`22`、`SUB-ST-05`, `07`, `10`, `13` | **L0 (20) + L1 (3)** | L0 ≤ 12s；L1 ≤ 30s | **首次补齐 `log` Topic 0→100% 覆盖**，实现全 6 Topic × WS/TCP × HTTP RPC 逐字段强一致对账 |
| **`5.B.3`** | `[5.B.3][Impl] 落地 FG-SUB-03 双节点 Reorg、512KB/597KB 尺度（>2 MiB 行溢出风险）与 Lag 背压套件（9 点）` | `5.B.0` | • `test_cases/subscription_v2/test_sub_reorg_scale_and_backpressure.py` | **9 点**：`SUB-SC-01`~`07`、`SUB-ST-08`, `09` | **L1 (8) + L2 (1)** | L1 ≤ 30s；L2 ≤ 42s | 锁定 `FIND-SUB-03`（`285-tx 586,316 B` 满块出站行 `2,172,126 B > 2 MiB` 溢出风险）、`FIND-SUB-05`（Reorg 跳块）与 `FIND-SUB-09`（Lag 恢复） |
| **`5.B.4`** | `[5.B.4][Impl] 落地 FG-SUB-04 模块开关、端口配置、Notify/Logger 联动与 WS 60s Keepalive 套件（14 点）` | `5.B.0` | • `test_cases/subscription_v2/test_sub_config_and_keepalive.py` | **14 点**：`SUB-CFG-01`~`12`、`SUB-ST-11`, `12` | **L1 (11) + L2 (3)** | L1 ≤ 25s；L2 ≤ 100s | 锁定 `FIND-SUB-01`（禁用 `-32601`）、`FIND-SUB-04`（端口冲突降级）、`FIND-SUB-07`（Batch 绕过与 Keepalive）与 `FIND-SUB-08` |
| **`5.B.5`** | `[5.B.5][Impl] 域 5 框架缺陷修复、replace_rpc 冗余慢用例清理与 78/78 L0/L1/L2 全量实跑验收` | `5.B.1`~`5.B.4` 全部合入 | • `framework/test_node.py`（修单开 WS `KeyError` 与报错文案）<br>• `framework/rpc.py`（补 `unsubscribe`）<br>• `test_cases/replace_rpc/`（归档/瘦身替代项）<br>• `docs/test-design/domains/subscription.md`（补第 6 节实测基线） | 全量 **78 / 78** 原子点机检闭合 + 真节点 L0/L1/L2 实测报告 | `L0` + `L1` + `L2` | L0 ≤ 22s；L1 ≤ 90s；L2 ≤ 180s | 遵循 `subtract-before-you-add`：淘汰 `telnetlib`、300s 盲等与 10,000 连接爆 fd 用例，确保非域 5 套件零破坏 |

### 5.3 域 5 实现阶段 DoD 统一门禁

每个 `5.B.*` 小 PR 合并前必须满足以下 4 条域级硬门禁：
1. **原子点反标 100% 可机检**：每条 pytest 用例通过 `@pytest.mark.atomic_ids("SUB-...")` 显式反标覆盖的原子点 ID，`python3 scripts/check_test_design_matrix.py --strict` 返回 `exit 0`（0 errors, 0 warnings），`5.B.5` 验收时 `SUB-*` 覆盖率精确达 **78 / 78 (100.0%)**。
2. **代码规范零违规与零盲等**：所有新增 `framework/` 与 `test_cases/subscription_v2/` 通过 `.pylintrc`（`max-args=5`, `max-line-length=100`）；严禁裸 `time.sleep()` 盲等（除 `SUB-ST-11` 物理等待 60s Keepalive 窗口以 deadline 读帧实现外，其余一律使用事件驱动 `wait_push` 条件等待）；严禁使用 `telnetlib` 或硬编码固定端口。
3. **已知缺陷隔离标定**：针对 `FIND-SUB-01`、`FIND-SUB-03`、`FIND-SUB-04` 等已知源码行为/疑似缺陷的锁定用例，统一标注 `@pytest.mark.known_ckb_bug("FIND-SUB-XX")` 并在 docstring 注明对应源码文件行号与预期上游修复后的翻转断言。
4. **真节点实跑证据（`prove-it-works`）**：PR 正文必须贴出真实 `pytest -m "domain_subscription and l0_smoke"` / `l1_core` / 全量命令、退出码、通过用例数、实测耗时与 `ckb --version` 输出。

---

## 6. Domain 5 实测验收与 `explain-the-number` 耗时基线对比

> **验收归属**：`gpBlockchain/ckb-py-integration-test#78`（`[5.B.5][Impl]`，合入 `rewrite/blackbox-v2`）
> **实测 CKB 节点版本**：`ckb 0.210.0 (2488774-dirty 2026-11-05)`（经 `CKB_BIN_PATH` 环境变量注入，零本机路径硬编码）

### 6.1 `78 / 78 (100.0%)` 原子点闭环与夹具双射核验

执行 `python3 scripts/check_test_design_matrix.py --strict`（`exit 0`），结果如下：

- `decisions.tsv` 结构校验通过（6 列 TAB 分隔、无空时间戳）；
- 域 5 原子点定义与测试反标精确闭合：**`78 / 78 (100.0%)`**，**`0 errors`**、**`0 warnings`**；
- 4 个可执行测试文件与第 4.2 节蓝图保持 100% 唯一主归属双射：`test_sub_protocol_and_session.py`（32）+ `test_sub_topics_and_reconcile.py`（23）+ `test_sub_reorg_scale_and_backpressure.py`（9）+ `test_sub_config_and_keepalive.py`（14）= **78**，三级分层与第 4.4 节完全一致（L0 52 点、L1 增量 22 点、L2 增量 4 点）；
- 静态门禁全绿：`black --check` 全部改动 Python 文件及 `test_cases/subscription_v2/`、`framework/subscription_client.py`、`framework/subscription_asserter.py` 100% 通过；`pylint --rcfile=.pylintrc --disable=bad-plugin-value` 评分 `test_cases/subscription_v2/`、`framework/subscription_*.py`、`test_cases/replace_rpc/test_rpc.py` 均为 **`10.00/10`**，`framework/rpc.py` 与 `framework/test_node.py` 为 **`0 errors`**。

### 6.2 分级真节点实跑与全仓回归验收基线

| 验收套件 / 门禁 | 实跑 pytest 命令（均注入 `CKB_BIN_PATH`） | 用例通过数 | 覆盖原子点（占比） | 实测耗时 | 正确性结果 | 第 4.4 节耗时预算与容差说明 |
| --- | --- | :---: | :---: | :---: | :-: | --- |
| **L0 Smoke 门禁** | `pytest -m "domain_subscription and l0_smoke" -v --durations=15 test_cases/subscription_v2/` | **110 passed**（27 deselected） | **52 / 78**（66.7%） | **26.34s** | **全绿** | 预算 ~15–22s；因 2 个 `module`-scope 独立冷启（5.6s）及全帧路由校验，较基线 +4.3s（可接受容差内） |
| **L0 + L1 Core 门禁** | `pytest -m "domain_subscription and (l0_smoke or l1_core)" -v --durations=15 test_cases/subscription_v2/` | **133 passed**（4 deselected） | **74 / 78**（94.9%） | **98.12s**（1m38s） | **全绿** | 预算 60–90s；因新增无 `Pool` 回归、5000ms 全交易周期及慢脚本非阻塞双档实测，较基线 +8.1s（可接受容差内） |
| **全量 L0 + L1 + L2 + `replace_rpc/test_rpc.py`** | `pytest -v --durations=15 test_cases/subscription_v2/ test_cases/replace_rpc/test_rpc.py` | **140 passed**（137 + 3；0 skipped / 0 xfail） | **78 / 78**（100.0%） | **174.25s**（2m54s） | **全绿** | 预算 145–180s（达标，含 67.05s `>=65s` WS Keepalive 物理窗口） |
| **底座 Foundation 套件** | `pytest -v --durations=10 test_cases/framework/test_subscription_foundation.py test_cases/rpc/test_framework_foundation.py` | **85 passed** | 底座 & 矩阵校验 | **21.14s** | **全绿** | 预算 ≤ 40s（达标） |
| **非域 5 `replace_rpc/` 留存收集** | `pytest --collect-only -q test_cases/replace_rpc/test_4309.py test_cases/replace_rpc/test_14_cycling_attack.py` | **2 collected**（0 errors） | 非域 5 零破坏 | **0.14s** | **零破坏** | — |

> **跨模型 Codex `interrogate` 对抗审查（8 Major + 5 Minor）全收口与实证闭环**：
> 1. **消除 `generate_block()` 毫秒级旧模板竞态与无 `Pool` 模块兼容**：在 `test_cases/subscription_v2/conftest.py` 新增共享 `generate_distinct_blocks()` 与 `_SubRpcClient.generate_block()`（挖块前后等待 `tx_pool_info()["tip_hash"]` 追平，且当 `Pool` 模块禁用返回 `-4` 时自动回退直接挖块并附独立回归用例）；
> 2. **全帧防串话、精准基数与 Reorg/慢脚本/65s Keepalive 硬断言加固**：完成 `SUB-ST-01`/`SUB-ST-05` 全窗每帧 `sub_id -> topic` schema 核验与 WS/TCP 精确计数/序列一致、`SUB-OUT-14/15` 阶段隔离与 `SUB-ST-07` RBF 精确 2+1 计数及跨 Topic 交错对齐、`SUB-OUT-22` 全级别防泄漏与 `set_extra_logger(name, None)` 真实删除校验、`SUB-SC-04` 597,001B 双 Topic 静默、`SUB-ST-08` 共同祖先与旧主链双块回滚校验、`SUB-SC-07` 60 连接末 3 块全验、`SUB-CFG-08/09` 5000ms 全交易周期与慢脚本非阻塞 `<0.8s` 延迟断言，以及 `SUB-ST-11` 严格 `>=65s` 空闲窗口；
> 3. **`FIND-SUB-03` 真节点实证修正**：`SUB-SC-04` 在真 `ckb 0.210.0` 构造 `285-tx`、`586,316 B` 满块，双重 JSON 转义后 `new_tip_block` 行长达 **`2,172,126 B`（> 2 MiB）**；实证 `tokio_util::codec::LinesCodec::encode` 忽略 `max_length`、仅 `Decoder::decode` 拦截入站 >2 MiB（`SUB-SC-05`），服务端照常发出 >2 MiB 行，构成下游 2 MiB 客户端解码器溢出风险（已同步修正 `subscription.md` 与 `subscription_ws_tcp.md` 全部对应章节）。

### 6.3 `explain-the-number`：全量套件耗时 Top 瓶颈分解（基于全量 `--durations=15`）

全量 140 项用例（`subscription_v2/` 137 项覆盖 78 / 78 原子点 + 瘦身后 `replace_rpc/test_rpc.py` 3 项，零裸 `time.sleep` 盲等）实测 **174.25s**，耗时构成完全可解释：

| 耗时分段 | 代表用例（`--durations=15` 实测） | 实测耗时 | 占全量比重 | 根因说明（`explain-the-number`） |
| --- | --- | :---: | :---: | --- |
| **1. WS 65s Keepalive 物理窗口（L2 单点）** | `test_sub_st_11_ws_keepalive_ping_idle_close_vs_tcp_long_idle` | **67.05s** | **38.5%** | `jsonrpc-utils` WS `keep_alive=true` 19s 发 Ping、60s 无入站帧断连及 `>=65s` 保活窗口属被测系统物理等待下界；剔除此单点后其余 139 项用例实测仅 **107.20s** |
| **2. 隔离配置启停与 Notify/Logger 矩阵（`FG-SUB-04` 其余 13 项）** | `test_sub_cfg_02` 四端口矩阵 setup（7.94s）、`test_sub_cfg_08` 双档全交易（7.90s）、`test_sub_cfg_09` 快/慢脚本非阻塞（7.40s）、`test_sub_cfg_10` Logger/`CKB_LOG`（6.82s）、`test_sub_cfg_12` 无矿工模式（6.54s）、`test_sub_cfg_05` 端口冲突（4.08s）、`test_sub_cfg_06`（3.14s）、`test_sub_cfg_11`（3.14s）、`test_sub_cfg_01`（2.76s）、无 `Pool` 回归（2.21s） | **~54.0s** | **~31.0%** | 每组配置差异均启停独立动态端口 CKB 进程并等待 HTTP/WS/TCP 监听就绪与零残留回收 |
| **3. 6 Topic 状态机、Reorg、512KB/597KB 与 Lag 背压（`FG-SUB-02` + `FG-SUB-03`）** | `test_rejected_transaction_all_five_callback_reasons`（5.88s）、`test_new_transaction_triggers_silent_boundaries_and_orphan_wakeup`（5.86s）、双节点 Reorg setup（4.55s）、`test_new_and_proposed_transaction_oracle_dual_paths_and_window_expiry`（4.42s）、`test_graceful_sigterm_shutdown_and_restart_non_persistence`（2.80s）、高并发竞态、`test_sub_sc_06` 150 块 Lag 恢复与 `test_sub_sc_07` 60 连接末 3 块扇出 | **~37.0s** | **~21.2%** | 含 5 类拒绝短过期/小池配置、双节点分叉与回滚校验、512 KB/586 KB 大交易与大块构造、150 块顺序背压与 60 并发连接全块收放 |
| **4. 协议帧参数化快跑与瘦身后 `test_rpc.py`（`FG-SUB-01` 99 项 + 3 项）** | `test_sub_protocol_and_session.py` 15 块热节点 setup + 99 项 WS/TCP/HTTP 参数化协议与会话用例 + `replace_rpc/test_rpc.py`（3 项 ~2.2s） | **~16.2s** | **~9.3%** | `module` 作用域 15 块热节点毫秒级往返 + 双工 Demultiplexer 全帧 schema 校验 |

### 6.4 `subtract-before-you-add`：框架缺陷修复与 `test_cases/replace_rpc/` 瘦身对比

#### （1）框架缺陷修复清单（100% 向后兼容）

- **`framework/test_node.py`**：
  1. 提取 `_docker_extra_port_flags()`，修复 `start()` 与 `startWithRichIndexer()` 仅配置 `ckb_ws_listen_address`（未设 `ckb_tcp_listen_address`）时抛 `KeyError` 的缺陷，同时补齐仅配 TCP 时的端口映射；
  2. 修复 `subscribe_telnet()` 缺失 `ckb_tcp_listen_address` 时误报 `"not set ckb_ws_listen_address"` 的文案错误，并对齐 `other_url` 免检逻辑；
  3. 移除模块顶层 `import telnetlib`，改为 `subscribe_telnet()` 内按需懒加载（Python 3.13+ 给出指向 `TcpSubscriptionClient` 的明确报错），**彻底消除全仓 pytest 启动时的 `DeprecationWarning: 'telnetlib'` 告警**。
- **`framework/rpc.py`**：补齐 `RPCClient.unsubscribe(sub_id)` 兼容方法，保持既有方法零变更。

#### （2）存量 `test_cases/replace_rpc/` 瘦身前后量化对比与留存清单

| 存量文件 | 清理前问题与成本 | `5.B.5` 处置策略 | 替代归属与量化收益 |
| --- | --- | --- | --- |
| `test_cases/replace_rpc/test_sub_telnet_with_websocket.py` | 预挖 100 块 + `telnetlib` + `read_very_eager()` + `ckb-cli` + `time.sleep(3)`；2 项 0 断言、2 项仅比 `len()`、`log` 覆盖为 0 | **删除**（功能由 `subscription_v2` 完整替代） | 由 `test_cases/subscription_v2/test_sub_topics_and_reconcile.py` 全 6 Topic + HTTP 逐字段强一致对账替代 |
| `test_cases/replace_rpc/test_telnet.py` | 预挖 100 块 + `telnetlib` + `read_very_eager()` + 30s 盲等 0 断言 + `lsof` 硬编码端口 | **删除**（功能由 `subscription_v2` 替代，压测规模收敛可控） | 由 `test_cases/subscription_v2/`（`SUB-IN-03`, `SUB-OUT-03`, `SUB-SC-07` 30 WS + 30 TCP 扇出, `SUB-ST-10`, `SUB-ST-11` 65s 保活）替代 |
| `test_cases/replace_rpc/test_websocket.py` | 预挖 100 块 + **10,000 WS 连接爆 `ulimit -n` fd** + **300s 硬 `time.sleep`**（单用例 >5 分钟）+ 0 断言 `test_rpc` | **删除**（刻意以可控 60 连接与 65s Keepalive 取代爆 fd 与 300s 盲等） | 由 `test_cases/subscription_v2/`（`SUB-IN-03`, `SUB-SC-07` 30 WS + 30 TCP 6 Topic 扇出, `SUB-ST-10`, `SUB-ST-11` 65s WS Keepalive）替代 |
| `test_cases/replace_rpc/test_rpc.py` | 预挖 100 块 + 硬编码 `8114/8115/18114/18124` + `telnetlib`/`subscribe_websocket` 冗余用例 + `test_01_with_error_2` 恒真 `"" in msg` Bug | **瘦身迁移**至 `light_dev_node(premine_blocks=0)`，移除已由 `SUB-IN-03` 替代的 `test_websocket`/`test_telnet`，修复 `test_01_with_error_2` 断言 | 预挖 100 块 → **0 块**，实测 **3 passed / 2.25s**，保留非域 5 HTTP RPC 回归零破坏 |
| `test_cases/replace_rpc/test_4309.py` & `test_14_cycling_attack.py` | 分属域 4（HTTP GET `sync_state`）与域 2（RBF Cycling Attack），非域 5 订阅用例 | **原样保留** | `2 collected`（0 errors），确保非域 5 存量套件零破坏 |

- **综合收益对比**：存量 4 个订阅相关 `replace_rpc` 文件累计预挖 **400 块** + 硬编码 **333+ 秒 `time.sleep`** + **10,000 连接爆 fd** + 全量耗时 **8–10 分钟**却仅覆盖不足 20% 且 `log` 为 0；清理并切换至 `test_cases/subscription_v2/` 后，**L0 Smoke 仅需 26.34s 即覆盖 52/78（66.7%）全 6 Topic（含 `log` 与全帧防串话）**，**L0+L1 Core 98.12s 覆盖 74/78（94.9%）**，**全量 L0+L1+L2 + `replace_rpc/test_rpc.py` 共 140 项用例 174.25s（含 67.05s 物理 >=65s WS Keepalive 窗口）实现 78/78（100.0%）全覆盖、0 `telnetlib`、0 盲等、0 残留进程**。
