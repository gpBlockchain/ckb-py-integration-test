# pylint: disable=too-many-lines
"""Domain 4 (FG-NET-06) Net RPC module toggle, WS/TCP transport parity,
listen/public addresses, protocol trimming, and operational config suite.

Covers the exact 11 atomic test points assigned to `FG-NET-06` (`4.B.6`) in
`docs/test-design/domains/net.md` and `docs/test-design/rpc/net_and_sync_control.md`:
- L1 Core (6): `NET-IN-26`, `NET-ST-13`, `NET-CFG-01`, `NET-CFG-02`,
               `NET-CFG-06`, `NET-CFG-11`
- L2 Full (5): `NET-CFG-07`, `NET-CFG-13`, `NET-CFG-14`, `NET-CFG-15`,
               `NET-CFG-16`

All tests run strictly black-box over JSON-RPC (HTTP/WS/TCP), TOML config,
and real CKB processes with dynamic free ports, zero bare `time.sleep()` calls,
zero raw Tentacle frames, and zero hardcoded local paths.
"""

from contextlib import ExitStack
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import pytest
from websocket import WebSocketException

from framework.light_fixture import (
    assert_jsonrpc_error,
    assert_jsonrpc_result,
    find_free_port,
)
from framework.net_asserter import (
    ACTIVE_PROTOCOLS,
    IDENTIFY_PROTOCOL_ID,
    MANDATORY_PROTOCOL_IDS,
    PING_PROTOCOL_ID,
    RELAY3_PROTOCOL_ID,
    SYNC_PROTOCOL_ID,
    SyncOracleSpec,
    assert_banned_entry,
    assert_cross_transport_equal,
    assert_local_node_info,
    assert_net_disabled_error,
    assert_remote_node_schema,
)
from framework.subscription_client import (
    TcpSubscriptionClient,
    WsSubscriptionClient,
)
from test_cases.net_v2.conftest import (
    ManagedNetNode,
    NetNodeFactory,
    NetNodeSpec,
    connect_pair,
    disconnect_pair,
    mine_blocks,
    wait_peer_count,
    wait_peer_present,
    wait_sync_tip,
    wait_until,
)

pytestmark = [pytest.mark.domain_net]

_EXIT_SIGNAL_READY_MARKER = "Waiting exit signal..."
_NON_NET_RPC_MODULES: List[str] = [
    "Pool",
    "Miner",
    "Chain",
    "Stats",
    "Subscription",
    "Experiment",
    "Debug",
    "IntegrationTest",
]
_ALL_11_SUPPORT_PROTOCOLS: List[str] = [
    "Ping",
    "Discovery",
    "Identify",
    "Feeler",
    "DisconnectMessage",
    "Sync",
    "Relay",
    "Time",
    "LightClient",
    "Filter",
    "HolePunching",
]
_ISOLATED_NET_OVERRIDES: Dict[str, Any] = {
    "ckb_network_connect_outbound_interval_secs": 0,
    "ckb_network_discovery_local_address": False,
}
_ALERT_PROTOCOL_ID = 0x6E


def _spawn_isolated(
    factory: NetNodeFactory,
    name: str,
    *,
    premine_blocks: int = 0,
    p2p_port: Optional[int] = None,
    overrides: Optional[Dict[str, Any]] = None,
) -> ManagedNetNode:
    """Launch an isolated node with deterministic auto-dial-off `[network]` defaults."""
    merged = dict(_ISOLATED_NET_OVERRIDES)
    if overrides:
        merged.update(overrides)
    return factory.create(
        NetNodeSpec(
            name=name,
            premine_blocks=premine_blocks,
            p2p_port=p2p_port,
            ckb_config_overrides=merged,
        )
    )


def _allocate_distinct_ports(count: int) -> List[int]:
    """Allocate `count` distinct free loopback TCP ports."""
    ports: List[int] = []
    while len(ports) < count:
        candidate = find_free_port("127.0.0.1")
        if candidate not in ports:
            ports.append(candidate)
    return ports


def _read_node_log(node: ManagedNetNode, offset: int = 0) -> str:
    log_path = node.ckb_dir / "node.log"
    if not log_path.is_file():
        return ""
    with open(log_path, "rb") as handle:
        handle.seek(offset)
        return handle.read().decode("utf-8", errors="replace")


def _node_log_size(node: ManagedNetNode) -> int:
    log_path = node.ckb_dir / "node.log"
    return log_path.stat().st_size if log_path.is_file() else 0


def _wait_exit_signal_ready(
    node: ManagedNetNode, log_offset: int = 0, timeout: float = 15.0
) -> None:
    """Wait until CKB registers its graceful-shutdown signal handler."""
    wait_until(
        lambda: _EXIT_SIGNAL_READY_MARKER in _read_node_log(node, log_offset),
        timeout=timeout,
        desc="CKB exit signal handler registration",
    )


def _assert_stays_true(
    predicate: Callable[[], bool],
    *,
    duration: float = 1.0,
    interval: float = 0.05,
    desc: str = "invariant",
) -> None:
    """Assert `predicate()` stays True continuously over `duration` without `time.sleep`."""
    deadline = time.monotonic() + duration
    waiter = threading.Event()
    while True:
        assert predicate(), f"Condition failed during observation window: {desc}"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        waiter.wait(min(interval, remaining))


def _open_rpc_transport(client_cls: Any, port: int, timeout: float = 10.0) -> Any:
    """Connect a TCP or WebSocket JSON-RPC client once CKB's listener is ready."""

    def _try_connect() -> Any:
        try:
            return client_cls("127.0.0.1", port, timeout=timeout)
        except (OSError, WebSocketException):
            return None

    return wait_until(
        _try_connect,
        timeout=timeout,
        interval=0.05,
        desc=f"{client_cls.__name__} :{port}",
    )


def _strip_p2p_suffix(addr: str) -> str:
    return addr.split("/p2p/")[0]


def _protocol_id_map(local_info: Dict[str, Any]) -> Dict[int, Dict[str, Any]]:
    return {int(proto["id"], 16): proto for proto in local_info["protocols"]}


def _assert_all_ten_net_disabled(
    node: ManagedNetNode, sample_peer_id: str, sample_p2p_addr: str
) -> None:
    """Verify every Net RPC (valid and malformed params) returns `-4` before serde."""
    cases: List[Tuple[str, Any, Any]] = [
        ("local_node_info", [], ["extra"]),
        ("get_peers", [], [None]),
        ("get_banned_addresses", [], [0]),
        ("clear_banned_addresses", [], {"unexpected": True}),
        ("set_ban", ["192.0.2.1", "insert"], [123]),
        ("sync_state", [], ["extra"]),
        ("set_network_active", [True], ["not-a-bool"]),
        ("add_node", [sample_peer_id, sample_p2p_addr], []),
        ("remove_node", [sample_peer_id], [None]),
        ("ping_peers", [], ["extra"]),
    ]
    assert len(cases) == 10

    for method, valid_params, malformed_params in cases:
        for label, params in (("valid", valid_params), ("malformed", malformed_params)):
            err = assert_net_disabled_error(node.client.call_full(method, params))
            assert (
                "RPCModuleIsDisabled" in err["message"]
            ), f"{method} ({label}): {err!r}"
            assert "ckb.toml" in err["message"], f"{method} ({label}): {err!r}"


def _assert_parity_for_call(
    node: ManagedNetNode,
    ws_client: WsSubscriptionClient,
    tcp_client: TcpSubscriptionClient,
    method: str,
    params: Any,
) -> Dict[str, Any]:
    """Invoke `(method, params)` across HTTP, WS, and TCP and assert strict parity."""
    http_resp = node.client.call_full(method, params)
    ws_resp = ws_client.call_full(method, params)
    tcp_resp = tcp_client.call_full(method, params)
    assert_cross_transport_equal(http_resp, ws_resp, label=f"{method}:http_vs_ws")
    assert_cross_transport_equal(http_resp, tcp_resp, label=f"{method}:http_vs_tcp")
    return http_resp


def _verify_cross_transport_clear_ban(
    node: ManagedNetNode,
    ws_client: WsSubscriptionClient,
    tcp_client: TcpSubscriptionClient,
) -> None:
    """Verify `clear_banned_addresses` from each channel independently via cross-reads."""
    clear_resps: Dict[str, Dict[str, Any]] = {}
    channels = (
        ("http", node.client, "192.0.2.74"),
        ("ws", ws_client, "192.0.2.75"),
        ("tcp", tcp_client, "192.0.2.76"),
    )
    for label, writer, seed_ip in channels:
        if label != "http":
            assert (
                assert_jsonrpc_result(
                    node.client.call_full(
                        "set_ban",
                        [seed_ip, "insert", "0x36ee80", False, f"seed-{label}"],
                    )
                )
                is None
            )
            seeded = assert_jsonrpc_result(
                _assert_parity_for_call(
                    node, ws_client, tcp_client, "get_banned_addresses", []
                )
            )
            assert len(seeded) == 1
            assert_banned_entry(seeded, seed_ip, expected_reason=f"seed-{label}")
        resp = writer.call_full("clear_banned_addresses", [])
        assert assert_jsonrpc_result(resp) is None
        clear_resps[label] = resp
        for reader_label, reader, _ in channels:
            if reader_label != label:
                assert (
                    assert_jsonrpc_result(reader.call_full("get_banned_addresses", []))
                    == []
                )
        empty = assert_jsonrpc_result(
            _assert_parity_for_call(
                node, ws_client, tcp_client, "get_banned_addresses", []
            )
        )
        assert empty == []
    assert_cross_transport_equal(
        clear_resps["http"], clear_resps["ws"], label="clear_banned:http_vs_ws"
    )
    assert_cross_transport_equal(
        clear_resps["http"], clear_resps["tcp"], label="clear_banned:http_vs_tcp"
    )


def _verify_cross_transport_active_toggle(
    node: ManagedNetNode,
    ws_client: WsSubscriptionClient,
    tcp_client: TcpSubscriptionClient,
) -> None:
    """Verify each transport toggles `set_network_active` and is observed by the other two."""
    readers = (("http", node.client), ("ws", ws_client), ("tcp", tcp_client))
    toggle_resps: Dict[str, Dict[str, Any]] = {}
    transitions = (
        ("http", node.client, False),
        ("ws", ws_client, True),
        ("tcp", tcp_client, False),
        ("http_restore", node.client, True),
    )
    for label, writer, target_active in transitions:
        resp = writer.call_full("set_network_active", [target_active])
        assert assert_jsonrpc_result(resp) is None
        toggle_resps[label] = resp
        for reader_label, reader in readers:
            if reader_label != label:
                info = assert_jsonrpc_result(reader.call_full("local_node_info", []))
                assert info["active"] is target_active
        synced_info = assert_jsonrpc_result(
            _assert_parity_for_call(node, ws_client, tcp_client, "local_node_info", [])
        )
        assert synced_info["active"] is target_active

    assert_cross_transport_equal(
        toggle_resps["http"], toggle_resps["ws"], label="set_network_active:http_vs_ws"
    )
    assert_cross_transport_equal(
        toggle_resps["http"],
        toggle_resps["tcp"],
        label="set_network_active:http_vs_tcp",
    )


def _verify_cross_transport_views_and_ban(
    node: ManagedNetNode,
    ws_client: WsSubscriptionClient,
    tcp_client: TcpSubscriptionClient,
) -> str:
    """Verify view + ban/clear Net RPCs match identically across HTTP, WS, and TCP."""
    local_info = assert_jsonrpc_result(
        _assert_parity_for_call(node, ws_client, tcp_client, "local_node_info", [])
    )
    assert_local_node_info(local_info, expected_active=True, expected_connections=0)

    peers = assert_jsonrpc_result(
        _assert_parity_for_call(node, ws_client, tcp_client, "get_peers", [])
    )
    assert peers == []

    sync_info = assert_jsonrpc_result(
        _assert_parity_for_call(node, ws_client, tcp_client, "sync_state", [])
    )
    assert sync_info["tip_number"] == "0x0"

    ban_http = node.client.call_full(
        "set_ban", ["192.0.2.71", "insert", "0x36ee80", False, "via-http"]
    )
    ban_ws = ws_client.call_full(
        "set_ban", ["192.0.2.72", "insert", "0x36ee80", False, "via-ws"]
    )
    ban_tcp = tcp_client.call_full(
        "set_ban", ["192.0.2.73", "insert", "0x36ee80", False, "via-tcp"]
    )
    assert_cross_transport_equal(ban_http, ban_ws, label="set_ban:http_vs_ws")
    assert_cross_transport_equal(ban_http, ban_tcp, label="set_ban:http_vs_tcp")
    assert assert_jsonrpc_result(ban_http) is None

    banned = assert_jsonrpc_result(
        _assert_parity_for_call(node, ws_client, tcp_client, "get_banned_addresses", [])
    )
    assert len(banned) == 3
    for ip_addr, reason in (
        ("192.0.2.71", "via-http"),
        ("192.0.2.72", "via-ws"),
        ("192.0.2.73", "via-tcp"),
    ):
        assert_banned_entry(banned, ip_addr, expected_reason=reason)

    _verify_cross_transport_clear_ban(node, ws_client, tcp_client)
    return str(local_info["node_id"])


def _verify_cross_transport_controls(
    node: ManagedNetNode,
    ws_client: WsSubscriptionClient,
    tcp_client: TcpSubscriptionClient,
    self_id: str,
) -> None:
    """Verify active toggle, add/remove_node, and ping_peers match across HTTP/WS/TCP."""
    _verify_cross_transport_active_toggle(node, ws_client, tcp_client)

    self_addr = node.p2p_address()
    assert (
        assert_jsonrpc_result(
            _assert_parity_for_call(
                node, ws_client, tcp_client, "add_node", [self_id, self_addr]
            )
        )
        is None
    )
    assert (
        assert_jsonrpc_result(
            _assert_parity_for_call(
                node, ws_client, tcp_client, "remove_node", [self_id]
            )
        )
        is None
    )
    assert (
        assert_jsonrpc_result(
            _assert_parity_for_call(node, ws_client, tcp_client, "ping_peers", [])
        )
        is None
    )


def _verify_cross_transport_error_cases(
    node: ManagedNetNode,
    ws_client: WsSubscriptionClient,
    tcp_client: TcpSubscriptionClient,
) -> None:
    """Verify all 10 Net RPC methods return identical `-32602` across HTTP/WS/TCP."""
    invalid_cases: List[Tuple[str, Any]] = [
        ("local_node_info", ["extra"]),
        ("get_peers", ["extra"]),
        ("get_banned_addresses", ["extra"]),
        ("clear_banned_addresses", ["extra"]),
        ("set_ban", ["not-an-ip", "insert"]),
        ("sync_state", ["extra"]),
        ("set_network_active", ["not-a-bool"]),
        ("add_node", ["bad-peer", "not-a-multiaddr"]),
        ("remove_node", ["not-a-peer-id"]),
        ("ping_peers", ["extra"]),
    ]
    assert len(invalid_cases) == 10
    for method, bad_params in invalid_cases:
        http_resp = _assert_parity_for_call(
            node, ws_client, tcp_client, method, bad_params
        )
        assert_jsonrpc_error(http_resp, -32602)


def _verify_http_batch_limit(node: ManagedNetNode, limit: int) -> None:
    """Verify `rpc.rpc_batch_limit` allows `limit` Net calls and rejects `limit + 1`."""
    methods: Sequence[str] = (
        "local_node_info",
        "get_peers",
        "get_banned_addresses",
        "sync_state",
        "ping_peers",
    )
    ok_batch = [
        {
            "id": idx + 1,
            "jsonrpc": "2.0",
            "method": methods[idx % len(methods)],
            "params": [],
        }
        for idx in range(limit)
    ]
    ok_raw = node.client.call_raw(ok_batch)
    assert ok_raw.status_code == 200
    ok_items = ok_raw.json()
    assert isinstance(ok_items, list) and len(ok_items) == limit
    for idx, item in enumerate(ok_items):
        assert item["id"] == idx + 1
        assert_jsonrpc_result(item)

    too_large_batch = ok_batch + [
        {"id": limit + 1, "jsonrpc": "2.0", "method": "local_node_info", "params": []}
    ]
    err_raw = node.client.call_raw(too_large_batch)
    assert err_raw.status_code == 200
    assert_jsonrpc_error(
        err_raw.json(),
        -32602,
        msg_contains=f"batch size is too large, expect it less than: {limit}",
    )


def _expect_startup_fail(
    factory: NetNodeFactory,
    name: str,
    overrides: Dict[str, Any],
    *,
    p2p_port: Optional[int] = None,
) -> Tuple[int, str]:
    """Assert a node with `overrides` fails at startup and return `(exit_code, log)`."""
    merged = dict(_ISOLATED_NET_OVERRIDES)
    merged.update(overrides)
    return factory.expect_startup_failure(
        NetNodeSpec(name=name, p2p_port=p2p_port, ckb_config_overrides=merged),
        timeout=10.0,
    )


def _assert_listen_port_conflict_exits(net_custom_node_factory: NetNodeFactory) -> None:
    """Verify CKB exits non-zero when a configured P2P listen port is already bound."""
    free_port = find_free_port("127.0.0.1")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied_sock:
        occupied_sock.bind(("127.0.0.1", 0))
        occupied_sock.listen(1)
        occupied_port = int(occupied_sock.getsockname()[1])
        while free_port == occupied_port:
            free_port = find_free_port("127.0.0.1")

        exit_code, log_tail = _expect_startup_fail(
            net_custom_node_factory,
            "cfg06_port_conflict",
            {
                "ckb_network_listen_addresses": [
                    f"/ip4/127.0.0.1/tcp/{free_port}",
                    f"/ip4/127.0.0.1/tcp/{occupied_port}",
                ],
                "ckb_network_reuse_tcp_with_ws": False,
            },
            p2p_port=free_port,
        )
    assert exit_code != 0, "Expected non-zero exit code on P2P listen port conflict"
    assert log_tail, "Expected diagnostic startup log on P2P listen port conflict"


def _verify_no_ping_protocol(
    factory: NetNodeFactory, default_peer: ManagedNetNode
) -> None:
    """Verify removing `Ping` omits 0x0, makes `ping_peers` silent, and leaves RTT null."""
    no_ping_protos = [p for p in _ALL_11_SUPPORT_PROTOCOLS if p != "Ping"]
    no_ping = _spawn_isolated(
        factory,
        "cfg11_no_ping",
        overrides={"ckb_network_support_protocols": no_ping_protos},
    )
    info = no_ping.client.local_node_info()
    assert_local_node_info(info, expected_active=True)
    assert PING_PROTOCOL_ID not in _protocol_id_map(info)

    connect_pair(no_ping, default_peer)
    for _ in range(3):
        assert assert_jsonrpc_result(no_ping.client.call_full("ping_peers", [])) is None
    # Drive a real P2P block sync round-trip so the network event loop processes traffic
    mine_blocks(default_peer, 1)
    wait_sync_tip(no_ping, 1, timeout=15.0)
    peers = no_ping.client.get_peers()
    assert len(peers) == 1
    assert_remote_node_schema(peers[0])
    assert peers[0]["last_ping_duration"] is None
    assert PING_PROTOCOL_ID not in {int(p["id"], 16) for p in peers[0]["protocols"]}
    disconnect_pair(no_ping, default_peer)


def _verify_no_relay_disconnect(
    factory: NetNodeFactory, default_peer: ManagedNetNode
) -> None:
    """Verify removing `Relay` causes a default peer to disconnect during Identify."""
    no_relay_protos = [p for p in _ALL_11_SUPPORT_PROTOCOLS if p != "Relay"]
    no_relay = _spawn_isolated(
        factory,
        "cfg11_no_relay",
        overrides={"ckb_network_support_protocols": no_relay_protos},
    )
    info = no_relay.client.local_node_info()
    assert_local_node_info(info, expected_active=True)
    assert RELAY3_PROTOCOL_ID not in _protocol_id_map(info)

    log_offset = _node_log_size(default_peer)
    assert (
        assert_jsonrpc_result(
            default_peer.client.call_full(
                "add_node", [info["node_id"], no_relay.p2p_address()]
            )
        )
        is None
    )
    wait_until(
        lambda: "SyncProtocol.disconnected" in _read_node_log(default_peer, log_offset),
        timeout=10.0,
        desc="default peer disconnects no-Relay node after Identify",
    )
    wait_peer_count(default_peer, 0, timeout=10.0)
    wait_peer_count(no_relay, 0, timeout=10.0)


# ---------------------------------------------------------------------------
# L1 Core Tests (6 atomic IDs: NET-IN-26, NET-CFG-01, NET-ST-13, NET-CFG-02,
#                NET-CFG-06, NET-CFG-11)
# ---------------------------------------------------------------------------


# TEST-MAP: NET-IN-26
# TEST-MAP: NET-CFG-01
@pytest.mark.l1_core
@pytest.mark.atomic_ids("NET-IN-26", "NET-CFG-01")
def test_net_disabled_module_priority_and_p2p_sync(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """Removing `Net` from `rpc.modules` returns `-4` before serde yet keeps P2P sync live."""
    # Pre-mine 1 block on source so it exits IBD before the 0-block Net-disabled node dials.
    source = _spawn_isolated(net_custom_node_factory, "cfg01_source", premine_blocks=1)
    source_id = source.client.local_node_info()["node_id"]
    source_addr = source.p2p_address()

    disabled = net_custom_node_factory.create(
        NetNodeSpec(
            name="cfg01_net_disabled",
            ckb_config_overrides={
                "ckb_rpc_modules": list(_NON_NET_RPC_MODULES),
                "ckb_network_bootnodes": [source_addr],
                "ckb_network_connect_outbound_interval_secs": 2,
                "ckb_network_discovery_local_address": True,
            },
        )
    )

    # NET-IN-26: all 10 Net RPCs return -4 even for malformed params (before serde)
    _assert_all_ten_net_disabled(disabled, source_id, source_addr)

    # NET-CFG-01: non-Net RPCs stay healthy and background P2P sync via bootnodes works
    bc_info = disabled.client.get_blockchain_info()
    assert isinstance(bc_info, dict) and bc_info["chain"] == "ckb_dev"

    wait_peer_count(source, 1, timeout=15.0)
    # Wait for Identify handshake so steady-state `version != 'unknown'` is observable.
    source_peers = wait_until(
        lambda: (
            peers
            if (
                len(peers := source.client.get_peers()) == 1
                and peers[0].get("version") != "unknown"
            )
            else None
        ),
        timeout=15.0,
        desc="source observes identified peer (version != unknown)",
    )
    assert_remote_node_schema(source_peers[0])

    mine_blocks(source, 3)
    expected_tip_hash = source.client.get_tip_header()["hash"]
    wait_until(
        lambda: disabled.client.get_tip_block_number() == 4
        and disabled.client.get_tip_header()["hash"] == expected_tip_hash,
        timeout=15.0,
        desc="net-disabled node catches up to height 4 over P2P",
    )
    assert disabled.client.get_tip_header()["hash"] == expected_tip_hash


# TEST-MAP: NET-ST-13
# TEST-MAP: NET-CFG-02
@pytest.mark.l1_core
@pytest.mark.atomic_ids("NET-ST-13", "NET-CFG-02")
def test_cross_transport_parity_and_rpc_batch_limit(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """All 10 Net RPCs match identically across HTTP/WS/TCP and obey `rpc_batch_limit`."""
    ports = _allocate_distinct_ports(2)
    tcp_port, ws_port = ports[0], ports[1]
    node = _spawn_isolated(
        net_custom_node_factory,
        "cfg02_st13_multi_transport",
        overrides={
            "ckb_tcp_listen_address": f"127.0.0.1:{tcp_port}",
            "ckb_ws_listen_address": f"127.0.0.1:{ws_port}",
            "ckb_rpc_batch_limit": 5,
        },
    )

    with ExitStack() as stack:
        tcp_client = stack.enter_context(
            _open_rpc_transport(TcpSubscriptionClient, tcp_port)
        )
        ws_client = stack.enter_context(
            _open_rpc_transport(WsSubscriptionClient, ws_port)
        )
        self_id = _verify_cross_transport_views_and_ban(node, ws_client, tcp_client)
        _verify_cross_transport_controls(node, ws_client, tcp_client, self_id)
        _verify_cross_transport_error_cases(node, ws_client, tcp_client)

    _verify_http_batch_limit(node, limit=5)


def _wait_pair_identified(node_a: ManagedNetNode, node_b: ManagedNetNode) -> None:
    id_a = node_a.client.local_node_info()["node_id"]
    id_b = node_b.client.local_node_info()["node_id"]

    def _identified(node: ManagedNetNode, peer_id: str) -> bool:
        return any(
            peer.get("node_id") == peer_id and peer.get("version") != "unknown"
            for peer in node.client.get_peers()
        )

    wait_until(
        lambda: _identified(node_a, id_b) and _identified(node_b, id_a),
        timeout=15.0,
        desc="both peers identified (version != unknown) on both sides",
    )


# TEST-MAP: NET-CFG-06
@pytest.mark.l1_core
@pytest.mark.atomic_ids("NET-CFG-06")
def test_listen_addresses_reuse_tcp_with_ws_and_port_conflict(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """Verify dual TCP+WS derivation, `reuse_tcp_with_ws=false`, WS-only, and port conflict."""
    ports = _allocate_distinct_ports(4)
    port_a, port_b, port_c, port_d = ports[0], ports[1], ports[2], ports[3]

    # (a) Dual TCP + reuse_tcp_with_ws=true -> 4 addresses (2 TCP + 2 derived WS)
    # Pre-mine 1 block on each listener so none replies `InIBD` to `dialer`.
    dual_node = _spawn_isolated(
        net_custom_node_factory,
        "cfg06_dual_tcp_ws",
        p2p_port=port_a,
        premine_blocks=1,
        overrides={
            "ckb_network_listen_addresses": [
                f"/ip4/127.0.0.1/tcp/{port_a}",
                f"/ip4/127.0.0.1/tcp/{port_b}",
            ],
            "ckb_network_reuse_tcp_with_ws": True,
        },
    )
    dual_info = dual_node.client.local_node_info()
    assert_local_node_info(dual_info, expected_active=True, check_score_one=True)
    dual_addrs = {_strip_p2p_suffix(e["address"]) for e in dual_info["addresses"]}
    assert len(dual_info["addresses"]) == 4
    assert dual_addrs == {
        f"/ip4/127.0.0.1/tcp/{port_a}",
        f"/ip4/127.0.0.1/tcp/{port_b}",
        f"/ip4/127.0.0.1/tcp/{port_a}/ws",
        f"/ip4/127.0.0.1/tcp/{port_b}/ws",
    }

    # Pre-mine 1 block on dialer as well (matching the 1-block listeners above/below)
    # so both sides exit IBD before dialing and never trigger `in_ibd_process` disconnects.
    dialer = _spawn_isolated(net_custom_node_factory, "cfg06_dialer", premine_blocks=1)
    connect_pair(dialer, dual_node, prefer_ws=False)

    # connect_pair returns once both peers appear in get_peers(), which can be
    # before Identify finishes; until then the peer version is "unknown", and
    # assert_inv_net_01_pair rejects that in steady state. Wait for both sides.
    _wait_pair_identified(dialer, dual_node)
    dialer.asserter.assert_inv_net_01_pair(
        dialer.asserter.capture(), dual_node.asserter.capture()
    )
    disconnect_pair(dialer, dual_node)

    assert (
        assert_jsonrpc_result(
            dialer.client.call_full(
                "add_node", [dual_info["node_id"], f"/ip4/127.0.0.1/tcp/{port_b}/ws"]
            )
        )
        is None
    )
    ws_peer = wait_peer_present(dialer, dual_info["node_id"], timeout=15.0)
    wait_peer_present(
        dual_node, dialer.client.local_node_info()["node_id"], timeout=15.0
    )
    assert any("/ws" in e["address"] for e in ws_peer["addresses"])
    disconnect_pair(dialer, dual_node)

    # (b) Single TCP + reuse_tcp_with_ws=false -> 1 TCP address; /ws dial rejected, TCP works
    tcp_only = _spawn_isolated(
        net_custom_node_factory,
        "cfg06_tcp_only",
        p2p_port=port_c,
        premine_blocks=1,
        overrides={
            "ckb_network_listen_addresses": [f"/ip4/127.0.0.1/tcp/{port_c}"],
            "ckb_network_reuse_tcp_with_ws": False,
        },
    )
    tcp_info = tcp_only.client.local_node_info()
    assert_local_node_info(tcp_info, expected_active=True, check_score_one=True)
    assert len(tcp_info["addresses"]) == 1
    assert _strip_p2p_suffix(tcp_info["addresses"][0]["address"]) == (
        f"/ip4/127.0.0.1/tcp/{port_c}"
    )

    connect_pair(dialer, tcp_only, prefer_ws=False)
    disconnect_pair(dialer, tcp_only)
    assert (
        assert_jsonrpc_result(
            dialer.client.call_full(
                "add_node", [tcp_info["node_id"], f"/ip4/127.0.0.1/tcp/{port_c}/ws"]
            )
        )
        is None
    )
    _assert_stays_true(
        lambda: not dialer.client.get_peers() and not tcp_only.client.get_peers(),
        duration=1.0,
        desc="WS dial rejected when reuse_tcp_with_ws=false",
    )

    # (c) Explicit single /ws + reuse_tcp_with_ws=true -> exact 1 WS address, WS dial works
    ws_only = _spawn_isolated(
        net_custom_node_factory,
        "cfg06_ws_only",
        p2p_port=port_d,
        premine_blocks=1,
        overrides={
            "ckb_network_listen_addresses": [f"/ip4/127.0.0.1/tcp/{port_d}/ws"],
            "ckb_network_reuse_tcp_with_ws": True,
        },
    )
    ws_info = ws_only.client.local_node_info()
    assert_local_node_info(ws_info, expected_active=True, check_score_one=True)
    assert len(ws_info["addresses"]) == 1
    assert _strip_p2p_suffix(ws_info["addresses"][0]["address"]) == (
        f"/ip4/127.0.0.1/tcp/{port_d}/ws"
    )
    connect_pair(dialer, ws_only, prefer_ws=True)
    disconnect_pair(dialer, ws_only)

    # (d) Conflicting P2P listen port -> non-zero startup failure
    _assert_listen_port_conflict_exits(net_custom_node_factory)


# TEST-MAP: NET-CFG-11
@pytest.mark.l1_core
@pytest.mark.atomic_ids("NET-CFG-11")
def test_support_protocols_mandatory_ping_alert_and_relay(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """Verify mandatory Sync/Identify, Ping removal, Alert compat, and Relay disconnect."""
    # (a) support_protocols = [] -> Sync (0x64) & Identify (0x2) remain mandatory
    empty_proto = _spawn_isolated(
        net_custom_node_factory,
        "cfg11_empty_protos",
        overrides={"ckb_network_support_protocols": []},
    )
    empty_info = empty_proto.client.local_node_info()
    assert_local_node_info(empty_info, expected_active=True)
    empty_by_id = _protocol_id_map(empty_info)
    assert set(empty_by_id.keys()) == set(MANDATORY_PROTOCOL_IDS)
    assert empty_by_id[IDENTIFY_PROTOCOL_ID]["support_versions"] == ["3"]
    assert empty_by_id[SYNC_PROTOCOL_ID]["support_versions"] == ["3"]

    # (b) Remove Ping -> 0x0 absent, ping_peers() silently returns null, RTT stays null
    default_peer = _spawn_isolated(net_custom_node_factory, "cfg11_default_peer")
    _verify_no_ping_protocol(net_custom_node_factory, default_peer)

    # (c) Deprecated "Alert" accepted for config compat, never exposed in active protocols
    alert_compat = _spawn_isolated(
        net_custom_node_factory,
        "cfg11_alert_compat",
        overrides={
            "ckb_network_support_protocols": _ALL_11_SUPPORT_PROTOCOLS + ["Alert"]
        },
    )
    alert_info = alert_compat.client.local_node_info()
    assert_local_node_info(alert_info, expected_active=True)
    alert_by_id = _protocol_id_map(alert_info)
    assert set(alert_by_id.keys()) == set(ACTIVE_PROTOCOLS.keys())
    assert _ALERT_PROTOCOL_ID not in alert_by_id
    assert all("alert" not in p["name"].lower() for p in alert_info["protocols"])

    # (d) Remove Relay -> default peer disconnects during Identify due to missing RELAY flag
    _verify_no_relay_disconnect(net_custom_node_factory, default_peer)


# ---------------------------------------------------------------------------
# L2 Full Tests (5 atomic IDs: NET-CFG-07, NET-CFG-13, NET-CFG-14, NET-CFG-15,
#                NET-CFG-16)
# ---------------------------------------------------------------------------


# TEST-MAP: NET-CFG-07
@pytest.mark.l2_full
@pytest.mark.atomic_ids("NET-CFG-07")
def test_public_addresses_filtering_and_foreign_peer_id_exit(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """Verify routable `public_addresses` gain `/p2p/<id>`, private/doc IPs drop, foreign exits."""
    routable_addr = "/ip4/93.184.216.34/tcp/8115"
    private_addrs = [
        "/ip4/127.0.0.1/tcp/9999",
        "/ip4/192.168.1.10/tcp/9998",
        "/ip4/198.51.100.1/tcp/8115",
    ]
    node = _spawn_isolated(
        net_custom_node_factory,
        "cfg07_public_addrs",
        overrides={
            "ckb_network_public_addresses": [routable_addr] + private_addrs,
            "ckb_network_reuse_tcp_with_ws": False,
        },
    )
    info = node.client.local_node_info()
    assert_local_node_info(info, expected_active=True, check_score_one=True)
    node_id = info["node_id"]
    exposed_addrs = [entry["address"] for entry in info["addresses"]]

    assert f"{routable_addr}/p2p/{node_id}" in exposed_addrs
    for filtered in private_addrs:
        assert all(not addr.startswith(filtered) for addr in exposed_addrs)

    # (c) Routable public_address embedding a foreign peer_id causes std::process::exit(1)
    # Note: `std::process::exit(1)` terminates before async logger flush, so check exit code 1
    # after chain init (distinct from TOML parse exit code 65).
    exit_code, log_tail = _expect_startup_fail(
        net_custom_node_factory,
        "cfg07_foreign_peer_id",
        {
            "ckb_network_public_addresses": [
                f"/ip4/93.184.216.35/tcp/8115/p2p/{node_id}"
            ]
        },
    )
    assert exit_code == 1
    assert "chain genesis hash" in log_tail


# TEST-MAP: NET-CFG-13
@pytest.mark.l2_full
@pytest.mark.atomic_ids("NET-CFG-13")
def test_network_path_config_and_custom_storage_persistence(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """Verify `network.path` schema acceptance, `data_dir/network` derivation, and persistence."""
    # (a) `network.path` parses cleanly while `CKBAppConfig::derive_options`
    # unconditionally anchors network storage at `<data_dir>/network`.
    default_dir_node = _spawn_isolated(
        net_custom_node_factory,
        "cfg13_default_data_dir",
        overrides={"ckb_network_path": "custom_net"},
    )
    assert (default_dir_node.ckb_dir / "data" / "network" / "secret_key").is_file()
    assert not (default_dir_node.ckb_dir / "custom_net").exists()

    # (b) Custom `data_dir` + `network.path` stores `secret_key` and `peer_store/*.db`
    # under `custom_data/network/` and persists `node_id` + `ban_list.db` across restart.
    node = _spawn_isolated(
        net_custom_node_factory,
        "cfg13_custom_storage",
        overrides={"ckb_data_dir": "custom_data", "ckb_network_path": "custom_net"},
    )
    _wait_exit_signal_ready(node)
    initial_info = node.client.local_node_info()
    assert_local_node_info(initial_info, expected_active=True)
    initial_node_id = initial_info["node_id"]

    assert (
        assert_jsonrpc_result(
            node.client.call_full(
                "set_ban",
                ["198.51.100.13", "insert", "0x36ee80", False, "custom-net-path"],
            )
        )
        is None
    )

    net_dir = node.ckb_dir / "custom_data" / "network"
    assert (net_dir / "secret_key").is_file()
    assert not (node.ckb_dir / "data" / "network").exists()

    node.graceful_stop()
    peer_store_dir = net_dir / "peer_store"
    for db_name in ("addr_manager.db", "ban_list.db", "anchors.db"):
        assert (peer_store_dir / db_name).is_file()

    node.start_again()
    restarted_info = node.client.local_node_info()
    assert_local_node_info(restarted_info, expected_active=True)
    assert restarted_info["node_id"] == initial_node_id
    assert_banned_entry(
        node.client.get_banned_addresses(),
        "198.51.100.13",
        expected_reason="custom-net-path",
    )


# TEST-MAP: NET-CFG-14
@pytest.mark.l2_full
@pytest.mark.atomic_ids("NET-CFG-14")
def test_sync_header_map_limits_and_invalid_memory_limit(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """Verify valid `[network.sync.header_map]` syncs blocks and invalid `memory_limit` exits."""
    source = _spawn_isolated(net_custom_node_factory, "cfg14_source", premine_blocks=10)
    follower = _spawn_isolated(
        net_custom_node_factory,
        "cfg14_follower",
        overrides={
            "ckb_network_sync_header_map_memory_limit": "64MB",
            "ckb_network_sync_header_map_primary_limit": 100,
            "ckb_network_sync_header_map_backend_close_threshold": 50,
        },
    )
    assert "header_map.memory_limit 64MB" in _read_node_log(follower)
    connect_pair(follower, source)
    source_tip = source.client.get_tip_header()
    wait_sync_tip(follower, 10, expected_hash=source_tip["hash"], timeout=20.0)
    follower.asserter.assert_inv_net_04_sync(
        follower.asserter.capture(),
        SyncOracleSpec(
            expect_ibd=False,
            expect_p2p_synced=True,
            expected_tip_number=10,
            expected_tip_hash=source_tip["hash"],
        ),
    )

    exit_code, log_tail = _expect_startup_fail(
        net_custom_node_factory,
        "cfg14_invalid_header_map",
        {"ckb_network_sync_header_map_memory_limit": "invalid"},
    )
    assert exit_code != 0
    assert "memory_limit" in log_tail


# TEST-MAP: NET-CFG-15
@pytest.mark.l2_full
@pytest.mark.atomic_ids("NET-CFG-15")
def test_ops_tuning_and_deny_unknown_fields(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """Verify `max_send_buffer`/`channel_size`/`dns_seeds`/`upnp` sync and reject unknown keys."""
    source = _spawn_isolated(net_custom_node_factory, "cfg15_source", premine_blocks=5)
    tuned = _spawn_isolated(
        net_custom_node_factory,
        "cfg15_tuned",
        overrides={
            "ckb_network_max_send_buffer": 8_388_608,
            "ckb_network_channel_size": 512,
            "ckb_network_dns_seeds": [],
            "ckb_network_upnp": False,
        },
    )
    connect_pair(tuned, source)
    source_tip = source.client.get_tip_header()
    wait_sync_tip(tuned, 5, expected_hash=source_tip["hash"], timeout=20.0)
    tuned.asserter.assert_inv_net_01_pair(
        tuned.asserter.capture(), source.asserter.capture()
    )
    tuned.asserter.assert_inv_net_04_sync(
        tuned.asserter.capture(),
        SyncOracleSpec(
            expect_ibd=False,
            expect_p2p_synced=True,
            expected_tip_number=5,
            expected_tip_hash=source_tip["hash"],
        ),
    )

    exit_code, log_tail = _expect_startup_fail(
        net_custom_node_factory,
        "cfg15_unknown_field",
        {"ckb_network_extra_toml": "foo_bar = 1"},
    )
    assert exit_code != 0
    assert "unknown field `foo_bar`" in log_tail


# TEST-MAP: NET-CFG-16
@pytest.mark.l2_full
@pytest.mark.atomic_ids("NET-CFG-16")
def test_proxy_onion_and_trusted_proxies_fault_tolerance(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """Verify invalid `proxy_url` exits, missing Tor degrades gracefully, and port 0 is rejected."""
    # (a) Invalid proxy_url -> non-zero startup failure
    exit_code, log_tail = _expect_startup_fail(
        net_custom_node_factory,
        "cfg16_bad_proxy",
        {"ckb_network_proxy_url": "http://invalid"},
    )
    assert exit_code != 0 and log_tail

    unused_tor_port = find_free_port("127.0.0.1")
    tor_addr = f"127.0.0.1:{unused_tor_port}"

    # (b1) no onion_server/proxy_url, (b2) unreachable tor_controller, (c) port 0 rejection
    onion_cases: List[Tuple[str, Dict[str, Any], str]] = [
        (
            "cfg16_onion_no_server",
            {
                "ckb_network_onion_listen_on_onion": True,
                "ckb_network_onion_tor_controller": tor_addr,
                "ckb_network_trusted_proxies": ["127.0.0.1", "::1"],
            },
            "won't listen on the onion hidden network",
        ),
        (
            "cfg16_onion_no_tor",
            {
                "ckb_network_onion_listen_on_onion": True,
                "ckb_network_onion_onion_server": tor_addr,
                "ckb_network_onion_tor_controller": tor_addr,
                "ckb_network_trusted_proxies": ["127.0.0.1", "::1"],
            },
            "tor_controller is not listening",
        ),
        (
            "cfg16_onion_port0",
            {
                "ckb_network_onion_listen_on_onion": True,
                "ckb_network_onion_onion_server": tor_addr,
                "ckb_network_onion_tor_controller": tor_addr,
                "ckb_network_onion_p2p_listen_address": "127.0.0.1:0",
            },
            "p2p_listen_address's port shouldn't be 0",
        ),
    ]
    for node_name, extra_cfg, expected_log in onion_cases:
        onion_node = _spawn_isolated(
            net_custom_node_factory, node_name, overrides=extra_cfg
        )
        assert_local_node_info(
            onion_node.client.local_node_info(), expected_active=True
        )
        wait_until(
            lambda n=onion_node, marker=expected_log: marker in _read_node_log(n),
            timeout=10.0,
            desc=f"onion log marker for {node_name}",
        )
