# pylint: disable=too-many-lines
"""Domain 4 (FG-NET-02) Dual-node lifecycle, Ban/Clear, network active & sync_state suite.

Covers the exact 33 atomic test points assigned to `FG-NET-02` (`4.B.2`) in
`docs/test-design/domains/net.md` and `docs/test-design/rpc/net_and_sync_control.md`:
- L0 Smoke (24): `NET-IN-17`, `NET-OUT-01`..`18`, `NET-OUT-23`, `NET-OUT-25`..`28`
- L1 Core  (9):  `NET-OUT-19` .. `NET-OUT-21`, `NET-OUT-24`, `NET-ST-05`, `NET-ST-06`,
                 `NET-ST-08`, `NET-ST-10`, `NET-ST-14`

Locks known CKB upstream behaviors (`FIND-NET-01`, `FIND-NET-05`, `FIND-NET-12`),
achieves 100% coverage of `clear_banned_addresses` and `set_network_active`, verifies
cross-RPC invariants `INV-NET-01`..`04`, `INV-NET-06` and `INV-CHAIN-01` via
`framework.net_asserter`, and uses zero bare `time.sleep()` calls.
"""

from contextlib import ExitStack
import socket
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

import pytest

from framework.config import ACCOUNT_PRIVATE_1, ACCOUNT_PRIVATE_2
from framework.helper.tx_pool_builder import (
    TxBuildParams,
    build_transfer_tx,
    discover_dev_context,
    mine_empty_blocks,
)
from framework.light_fixture import assert_jsonrpc_result, find_free_port
from framework.net_asserter import (
    ACTIVE_PROTOCOLS,
    DEFAULT_BAN_DURATION_MS,
    DEFAULT_TIME_QUANTILES,
    FEELER_PROTOCOL_ID,
    IDENTIFY_PROTOCOL_ID,
    INIT_BLOCKS_IN_TRANSIT_PER_PEER,
    NULL_H256,
    PEER_SYNC_KEYS,
    PING_PROTOCOL_ID,
    RELAY3_PROTOCOL_ID,
    SYNC_PROTOCOL_ID,
    U64_MAX,
    SyncOracleSpec,
    assert_ban_double_add_formula,
    assert_banned_addr_schema,
    assert_banned_entry,
    assert_hex_uint,
    assert_local_node_info,
    assert_network_active_state,
    assert_not_banned,
    assert_remote_node_schema,
    assert_sync_state_schema,
)
from framework.rpc import RPCClient
from test_cases.net_v2.conftest import (
    ManagedNetNode,
    NetDualNodes,
    NetNodeFactory,
    NetNodeSpec,
    connect_pair,
    disconnect_pair,
    mine_blocks,
    wait_banned_count,
    wait_peer_absent,
    wait_peer_count,
    wait_peer_ping_rtt,
    wait_peer_present,
    wait_sync_tip,
    wait_until,
)

pytestmark = [pytest.mark.domain_net]

ALL_11_SUPPORT_PROTOCOLS: List[str] = [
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

_FIFTY_YEARS_MS = 50 * 365 * 24 * 60 * 60 * 1000


def _find_dual_stack_port() -> int:
    """Allocate a TCP port free on both IPv4 `127.0.0.1` and IPv6 `::1`."""
    while True:
        port = find_free_port("127.0.0.1")
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
                sock.bind(("::1", port))
            return port
        except OSError:
            continue


def _assert_stays_true(
    predicate: Callable[[], bool],
    *,
    duration: float = 0.8,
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


def _strip_p2p_segment(multiaddr: str) -> str:
    """Strip `/p2p/<peer_id>` suffix from a multiaddr string."""
    marker = "/p2p/"
    return multiaddr.split(marker, 1)[0] if marker in multiaddr else multiaddr


def _raw_tx_pool_hashes(client: RPCClient) -> set:
    """Return the set of all pending and proposed tx hashes in `get_raw_tx_pool()`."""
    pool = client.get_raw_tx_pool()
    return set(pool.get("pending", [])) | set(pool.get("proposed", []))


def _send_dev_transfer_tx(
    client: RPCClient, *, account_index: int = 1, fee: int = 5_000
) -> str:
    """Build, sign, and submit a valid dev-chain transfer tx without `ckb-cli`."""
    ctx = discover_dev_context(client)
    if account_index == 1:
        inp, privkey = ctx.account1_cell, ACCOUNT_PRIVATE_1
    else:
        inp, privkey = ctx.account2_cell, ACCOUNT_PRIVATE_2
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[inp],
            fee=fee,
            cell_deps=[ctx.secp256k1_dep_group],
            private_key=privkey,
            sign=True,
        )
    )
    tx_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [tx_dict, "passthrough"])
    )
    assert isinstance(tx_hash, str) and tx_hash.startswith("0x")
    return tx_hash


def _wait_tx_in_pool(client: RPCClient, tx_hash: str, timeout: float = 15.0) -> None:
    """Wait until `tx_hash` appears in `client.get_raw_tx_pool()`."""
    wait_until(
        lambda: tx_hash in _raw_tx_pool_hashes(client),
        timeout=timeout,
        desc=f"tx {tx_hash} in pool",
    )


def _wait_peer_sync_converged(
    node: ManagedNetNode,
    peer_id: str,
    expected_height: int,
    expected_hash: str,
    *,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Wait until `get_peers()[peer_id].sync_state` converges to `(height, hash)`."""
    expected_hex = hex(expected_height)

    def _ready() -> Optional[Dict[str, Any]]:
        for peer in node.client.get_peers():
            if peer.get("node_id") != peer_id:
                continue
            p_sync = peer.get("sync_state")
            if p_sync is None:
                continue
            expected_fields = {
                "best_known_header_number": expected_hex,
                "best_known_header_hash": expected_hash,
                "last_common_header_number": expected_hex,
                "last_common_header_hash": expected_hash,
                "inflight_count": "0x0",
                "unknown_header_list_size": "0x0",
            }
            if all(p_sync.get(key) == val for key, val in expected_fields.items()):
                return p_sync
        return None

    matched = wait_until(
        _ready,
        timeout=timeout,
        desc=f"peer {peer_id} sync_state converged at {expected_hex}",
    )
    assert isinstance(matched, dict)
    return matched


def _wait_peer_identified(
    node: ManagedNetNode, peer_id: str, timeout: float = 15.0
) -> Dict[str, Any]:
    """Wait until `peer_id` completes Identify (`version != 'unknown'`) in `get_peers()`."""

    def _ready() -> Optional[Dict[str, Any]]:
        for peer in node.client.get_peers():
            if peer.get("node_id") == peer_id and peer.get("version") != "unknown":
                return peer
        return None

    matched = wait_until(
        _ready, timeout=timeout, desc=f"peer {peer_id} identified (version != unknown)"
    )
    assert isinstance(matched, dict)
    return matched


def _wait_connected_duration_at_least(
    client: RPCClient, peer_id: str, min_ms: int, timeout: float = 25.0
) -> int:
    """Wait until `peer_id` reports `connected_duration >= min_ms` (no bare sleep)."""

    def _reached() -> Optional[int]:
        for peer in client.get_peers():
            if peer.get("node_id") == peer_id:
                cur_ms = assert_hex_uint(
                    peer["connected_duration"], "connected_duration"
                )
                if cur_ms >= min_ms:
                    return cur_ms
        return None

    reached = wait_until(
        _reached,
        timeout=timeout,
        interval=0.1,
        desc=f"connected_duration >= {min_ms}ms for {peer_id}",
    )
    assert isinstance(reached, int)
    return reached


def _resume_and_sync_backlog(
    node_a: ManagedNetNode,
    node_b: ManagedNetNode,
    paused_height: int,
    expected_backlog_height: int,
    *,
    min_broadcast_at: Optional[float] = None,
) -> Tuple[int, float]:
    """Re-enable `active=True` on A, lock idle-chain stasis, then sync on new broadcast.

    Empirical CKB 0.210.0 behavior (`FIND-NET-05`): once a session's initial
    post-connect `Start sync` (~1s) completes, `CompactBlock` broadcasts sent
    while `active=False` are dropped. Restoring `active=True` on an idle chain
    leaves A at `paused_height` until peer B broadcasts a new block
    (`expected_backlog_height + 1`), triggering `UnknownParent -> send_getheaders_to_peer`
    to pull the full backlog over the existing connection without redialing.
    We conservatively wait past CKB's 15s identical-tip `GetHeaders` dedup window
    (`Last get_headers request to peer ... is less than 15s; Ignore it.`) to avoid
    suppression when the tip hash has not yet advanced (if tip has already advanced
    to a different hash, catch-up can occur earlier, and keeping this conservative
    guard guarantees deterministic stability across cycles).
    """
    b_id = node_b.client.local_node_info()["node_id"]
    assert node_a.client.get_tip_block_number() == paused_height
    assert node_b.client.get_tip_block_number() == expected_backlog_height
    assert (
        assert_jsonrpc_result(node_a.client.call_full("set_network_active", [True]))
        is None
    )
    assert node_a.client.local_node_info()["active"] is True
    assert len(node_a.client.get_peers()) == 1

    # 1. Idle chain after active=True: A stays at paused_height (explicit stasis lock).
    _assert_stays_true(
        lambda: node_a.client.get_tip_block_number() == paused_height
        and node_b.client.get_tip_block_number() == expected_backlog_height
        and len(node_a.client.get_peers()) == 1,
        duration=1.2,
        desc=(
            f"idle chain after active=True keeps A at {paused_height} "
            f"while B sits at {expected_backlog_height}"
        ),
    )

    # 2. Conservatively wait past CKB's 15s identical-tip `GetHeaders` dedup window
    #    (`Last get_headers request ... is less than 15s; Ignore it.`) before B
    #    broadcasts the catch-up block (when tip has already advanced to a new hash,
    #    requests may succeed earlier; keeping this conservative wait prevents flakes).
    if min_broadcast_at is None:
        _wait_connected_duration_at_least(node_a.client, b_id, 16_500, timeout=25.0)
    else:
        wait_until(
            lambda: time.monotonic() >= min_broadcast_at,
            timeout=25.0,
            interval=0.1,
            desc="conservative 15s identical-tip get_headers avoidance window",
        )
    # Confirm idle chain STILL stayed at paused_height right up to the new broadcast.
    assert node_a.client.get_tip_block_number() == paused_height

    # 3. Explicit new block broadcast on B triggers immediate full backlog catch-up.
    broadcast_at = time.monotonic()
    mine_empty_blocks(node_b.client, 1)
    b_tip = node_b.client.get_tip_header()
    b_height = int(b_tip["number"], 16)
    assert b_height == expected_backlog_height + 1
    wait_sync_tip(node_a, b_height, expected_hash=b_tip["hash"])
    return b_height, broadcast_at


def _wait_connected_duration_increase(
    client: RPCClient, peer_id: str, min_delta_ms: int = 150, timeout: float = 10.0
) -> Tuple[int, int]:
    """Wait until `connected_duration` for `peer_id` increases by at least `min_delta_ms`."""
    initial_peer = wait_peer_present(client, peer_id, timeout=timeout)
    first_ms = assert_hex_uint(initial_peer["connected_duration"], "connected_duration")

    def _advanced() -> Optional[int]:
        for peer in client.get_peers():
            if peer.get("node_id") == peer_id:
                cur_ms = assert_hex_uint(
                    peer["connected_duration"], "connected_duration"
                )
                if cur_ms >= first_ms + min_delta_ms:
                    return cur_ms
        return None

    second_ms = wait_until(
        _advanced,
        timeout=timeout,
        desc=f"connected_duration advance by {min_delta_ms}ms for {peer_id}",
    )
    assert isinstance(second_ms, int)
    return first_ms, second_ms


def _reset_pair_state(pair: NetDualNodes) -> None:
    """Restore clean disconnected/active/unbanned/empty-pool state on both nodes."""
    for managed in (pair.managed_a, pair.managed_b):
        managed.client.set_network_active(True)
        managed.client.clear_banned_addresses()
        managed.client.clear_tx_pool()
    for peer in pair.managed_a.client.get_peers():
        pair.managed_a.client.remove_node(peer["node_id"])
    for peer in pair.managed_b.client.get_peers():
        pair.managed_b.client.remove_node(peer["node_id"])
    wait_peer_count(pair.managed_a, 0)
    wait_peer_count(pair.managed_b, 0)
    wait_banned_count(pair.managed_a, 0)
    wait_banned_count(pair.managed_b, 0)


def _sync_pair_via_tcp(pair: NetDualNodes) -> Tuple[int, str]:
    """Connect A -> B over TCP, ensure Identify completed and both synced at height >= 5."""
    connect_pair(pair.managed_a, pair.managed_b, prefer_ws=False)
    a_id = pair.managed_a.client.local_node_info()["node_id"]
    b_id = pair.managed_b.client.local_node_info()["node_id"]
    _wait_peer_identified(pair.managed_a, b_id)
    _wait_peer_identified(pair.managed_b, a_id)
    target_height = max(
        pair.managed_a.client.get_tip_block_number(),
        pair.managed_b.client.get_tip_block_number(),
    )
    if target_height < 5:
        mine_empty_blocks(pair.managed_b.client, 5 - target_height)
        target_height = 5
    b_tip = pair.managed_b.client.get_tip_header()
    b_height = int(b_tip["number"], 16)
    b_hash = b_tip["hash"]
    if b_height < target_height:
        a_tip = pair.managed_a.client.get_tip_header()
        target_height, target_hash = int(a_tip["number"], 16), a_tip["hash"]
    else:
        target_height, target_hash = b_height, b_hash
    wait_sync_tip(pair.managed_a, target_height, expected_hash=target_hash)
    wait_sync_tip(pair.managed_b, target_height, expected_hash=target_hash)
    return target_height, target_hash


# ===========================================================================
# Shared Module-Scoped Golden Fixtures (FG-NET-02)
# ===========================================================================


@pytest.fixture(scope="module", name="cold_zero_node")
def fixture_cold_zero_node(
    request: pytest.FixtureRequest,
) -> Iterator[ManagedNetNode]:
    """Pristine 0-block cold-start node (tip=0, ibd=True, 0 peers, 11 protocols)."""
    with ExitStack() as stack:
        factory = NetNodeFactory(stack=stack, request=request)
        managed = factory.create(
            NetNodeSpec(
                name="net_fg02_cold_zero",
                premine_blocks=0,
                wait_indexer=False,
                ckb_config_overrides={
                    "ckb_network_connect_outbound_interval_secs": 0,
                    "ckb_network_discovery_local_address": False,
                    "ckb_network_reuse_tcp_with_ws": False,
                    "ckb_network_support_protocols": ALL_11_SUPPORT_PROTOCOLS,
                },
            )
        )
        yield managed


@pytest.fixture(name="clean_cold_node")
def fixture_clean_cold_node(
    cold_zero_node: ManagedNetNode,
) -> Iterator[ManagedNetNode]:
    """Provide `cold_zero_node` with ban-list and active-flag hygiene before/after."""
    cold_zero_node.client.clear_banned_addresses()
    cold_zero_node.client.set_network_active(True)
    wait_banned_count(cold_zero_node, 0)
    try:
        yield cold_zero_node
    finally:
        cold_zero_node.client.clear_banned_addresses()
        cold_zero_node.client.set_network_active(True)


@pytest.fixture(scope="module", name="shared_pair")
def fixture_shared_pair(request: pytest.FixtureRequest) -> Iterator[NetDualNodes]:
    """Module-scoped dual nodes: B premined 5 blocks (out of IBD) with TCP+WS."""
    with ExitStack() as stack:
        factory = NetNodeFactory(stack=stack, request=request)
        common_overrides = {
            "ckb_network_connect_outbound_interval_secs": 0,
            "ckb_network_discovery_local_address": False,
            "ckb_network_ping_interval_secs": 120,
            "ckb_network_support_protocols": ALL_11_SUPPORT_PROTOCOLS,
        }
        managed_a = factory.create(
            NetNodeSpec(
                name="net_fg02_pair_a",
                premine_blocks=0,
                wait_indexer=False,
                ckb_config_overrides={
                    **common_overrides,
                    "ckb_network_reuse_tcp_with_ws": False,
                },
            )
        )
        managed_b = factory.create(
            NetNodeSpec(
                name="net_fg02_pair_b",
                premine_blocks=5,
                wait_indexer=False,
                ckb_config_overrides={
                    **common_overrides,
                    "ckb_network_reuse_tcp_with_ws": True,
                },
            )
        )
        yield NetDualNodes(managed_a=managed_a, managed_b=managed_b)


@pytest.fixture(name="clean_pair")
def fixture_clean_pair(shared_pair: NetDualNodes) -> Iterator[NetDualNodes]:
    """Function-scoped hygiene wrapper ensuring `shared_pair` starts/ends clean."""
    _reset_pair_state(shared_pair)
    try:
        yield shared_pair
    finally:
        _reset_pair_state(shared_pair)


def _allocate_distinct_ports() -> Tuple[int, int, int]:
    """Allocate 3 distinct ports: (rpc, dual_stack_tcp, ipv4_ws)."""
    tcp_port = _find_dual_stack_port()
    rpc_port = find_free_port("127.0.0.1")
    while rpc_port == tcp_port:
        rpc_port = find_free_port("127.0.0.1")
    ws_port = find_free_port("127.0.0.1")
    while ws_port in (tcp_port, rpc_port):
        ws_port = find_free_port("127.0.0.1")
    return rpc_port, tcp_port, ws_port


def _matches_local_multiaddr(actual: str, base_addr: str, node_id: str) -> bool:
    """Match listened multiaddr with or without trailing `/p2p/<node_id>` (0.210/0.211+)."""
    return actual in (base_addr, f"{base_addr}/p2p/{node_id}")


@pytest.fixture(scope="module", name="multi_transport_target")
def fixture_multi_transport_target(
    request: pytest.FixtureRequest,
) -> Iterator[Tuple[ManagedNetNode, Dict[str, int]]]:
    """Target node listening explicitly on IPv4 TCP, IPv4 WS, and IPv6 TCP (premined 5)."""
    rpc_port, tcp_port, ws_port = _allocate_distinct_ports()
    with ExitStack() as stack:
        factory = NetNodeFactory(stack=stack, request=request)
        managed = factory.create(
            NetNodeSpec(
                name="net_fg02_multi_transport",
                premine_blocks=5,
                rpc_port=rpc_port,
                p2p_port=tcp_port,
                wait_indexer=False,
                ckb_config_overrides={
                    "ckb_network_listen_addresses": [
                        f"/ip4/127.0.0.1/tcp/{tcp_port}",
                        f"/ip4/127.0.0.1/tcp/{ws_port}/ws",
                        f"/ip6/::1/tcp/{tcp_port}",
                    ],
                    "ckb_network_reuse_tcp_with_ws": False,
                    "ckb_network_connect_outbound_interval_secs": 0,
                    "ckb_network_discovery_local_address": False,
                    "ckb_network_support_protocols": ALL_11_SUPPORT_PROTOCOLS,
                },
            )
        )
        yield managed, {"tcp": tcp_port, "ws": ws_port, "v6": tcp_port}


@pytest.fixture(scope="module", name="source_20_node")
def fixture_source_20_node(
    request: pytest.FixtureRequest,
) -> Iterator[ManagedNetNode]:
    """Read-only L1 source node premined to height 20 (out of IBD)."""
    with ExitStack() as stack:
        factory = NetNodeFactory(stack=stack, request=request)
        managed = factory.create(
            NetNodeSpec(
                name="net_fg02_source_20",
                premine_blocks=20,
                wait_indexer=False,
                ckb_config_overrides={
                    "ckb_network_connect_outbound_interval_secs": 0,
                    "ckb_network_discovery_local_address": False,
                    "ckb_network_support_protocols": ALL_11_SUPPORT_PROTOCOLS,
                },
            )
        )
        yield managed


# ===========================================================================
# L0 SMOKE (24 Atomic Points)
# ===========================================================================


# TEST-MAP: NET-OUT-01
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-01")
def test_net_out_01_local_node_info_schema_and_wire(
    clean_cold_node: ManagedNetNode,
) -> None:
    """NET-OUT-01: local_node_info exact 6-key schema, strict wire encoding, active=True."""
    info = assert_jsonrpc_result(
        clean_cold_node.client.call_full("local_node_info", [])
    )
    assert_local_node_info(
        info,
        expected_active=True,
        expected_connections=0,
        check_score_one=True,
    )
    assert "." in info["version"], f"Unexpected CKB version string: {info['version']!r}"
    snap = clean_cold_node.asserter.capture()
    clean_cold_node.asserter.assert_schemas(snap)
    clean_cold_node.asserter.assert_inv_net_01_local(snap)


# TEST-MAP: NET-OUT-02
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-02")
def test_net_out_02_local_addresses_derivation_and_score_one(
    clean_cold_node: ManagedNetNode,
    clean_pair: NetDualNodes,
    multi_transport_target: Tuple[ManagedNetNode, Dict[str, int]],
) -> None:
    """NET-OUT-02: Listen derivation (reuse_tcp_with_ws false/true, explicit TCP+WS), score=0x1."""
    # 1. Single TCP with reuse_tcp_with_ws=False -> 1 TCP addr, no /ws, score == "0x1"
    cold_info = assert_local_node_info(
        clean_cold_node.client.local_node_info(), check_score_one=True
    )
    cold_addrs = [entry["address"] for entry in cold_info["addresses"]]
    assert len(cold_addrs) == 1, f"Expected 1 TCP addr, got {cold_addrs!r}"
    assert "/ws" not in cold_addrs[0]
    assert f"/tcp/{clean_cold_node.p2p_port}" in cold_addrs[0]

    # 2. Single TCP with reuse_tcp_with_ws=True -> auto-derived TCP + /ws, both score == "0x1"
    reuse_info = assert_local_node_info(
        clean_pair.managed_b.client.local_node_info(), check_score_one=True
    )
    reuse_addrs = [entry["address"] for entry in reuse_info["addresses"]]
    tcp_only = [a for a in reuse_addrs if "/ws" not in a]
    ws_addrs = [a for a in reuse_addrs if "/ws" in a]
    assert (
        len(tcp_only) == 1 and len(ws_addrs) == 1
    ), f"Expected 1 TCP + 1 derived /ws with reuse_tcp_with_ws=True, got {reuse_addrs!r}"
    assert f"/tcp/{clean_pair.managed_b.p2p_port}/ws" in ws_addrs[0]

    # 3. Explicit TCP + WS (+ IPv6) listen addresses -> all present with score == "0x1"
    target_node, ports = multi_transport_target
    explicit_info = assert_local_node_info(
        target_node.client.local_node_info(), check_score_one=True
    )
    explicit_addrs = [entry["address"] for entry in explicit_info["addresses"]]
    for expected_base in (
        f"/ip4/127.0.0.1/tcp/{ports['tcp']}",
        f"/ip4/127.0.0.1/tcp/{ports['ws']}/ws",
        f"/ip6/::1/tcp/{ports['v6']}",
    ):
        assert any(
            _matches_local_multiaddr(addr, expected_base, explicit_info["node_id"])
            for addr in explicit_addrs
        ), f"Expected {expected_base} in {explicit_addrs!r}"
    assert all(entry["score"] == "0x1" for entry in explicit_info["addresses"])


# TEST-MAP: NET-OUT-03
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-03")
def test_net_out_03_local_protocols_11_active(
    clean_cold_node: ManagedNetNode,
) -> None:
    """NET-OUT-03: local_node_info.protocols exposes exact 11 active v3 protocols, no Alert."""
    info = assert_local_node_info(clean_cold_node.client.local_node_info())
    by_id = {int(proto["id"], 16): proto for proto in info["protocols"]}
    assert set(by_id.keys()) == set(ACTIVE_PROTOCOLS.keys()), (
        f"Active protocol ID set mismatch: got {sorted(map(hex, by_id))}, "
        f"expected {sorted(map(hex, ACTIVE_PROTOCOLS))}"
    )
    for proto_id, expected_name in ACTIVE_PROTOCOLS.items():
        proto = by_id[proto_id]
        assert proto["name"] == expected_name
        assert proto["support_versions"] == [
            "3"
        ], f"Protocol {expected_name} expected support_versions=['3'], got {proto!r}"
        assert "alert" not in proto["name"].lower()
    assert 0x6E not in by_id, "Removed Alert protocol (0x6e) must not be present"


# TEST-MAP: NET-OUT-04
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-04")
def test_net_out_04_connections_dynamic_conservation(
    clean_pair: NetDualNodes,
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-OUT-04: connections strictly tracks 0 -> 1 -> 2 -> 1 -> 0 == len(get_peers())."""
    peer_c = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_fg02_conn_c",
            premine_blocks=0,
            wait_indexer=False,
            ckb_config_overrides={
                "ckb_network_connect_outbound_interval_secs": 0,
                "ckb_network_discovery_local_address": False,
            },
        )
    )
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b

    # Step 0: 0 connections
    snap0 = node_a.asserter.capture()
    assert snap0.local_info["connections"] == "0x0"
    node_a.asserter.assert_inv_net_01_local(snap0)

    # Step 1: A connects to B (B is out of IBD -> A syncs and exits IBD too)
    _sync_pair_via_tcp(clean_pair)
    wait_peer_count(node_a, 1)
    snap1 = node_a.asserter.capture()
    assert snap1.local_info["connections"] == "0x1"
    node_a.asserter.assert_inv_net_01_local(snap1)

    # Step 2: A connects to C -> 2 connections
    connect_pair(node_a, peer_c)
    wait_peer_count(node_a, 2)
    snap2 = node_a.asserter.capture()
    assert snap2.local_info["connections"] == "0x2"
    node_a.asserter.assert_inv_net_01_local(snap2)

    # Step 3: Remove B -> 1 connection
    disconnect_pair(node_a, node_b)
    wait_peer_count(node_a, 1)
    snap3 = node_a.asserter.capture()
    assert snap3.local_info["connections"] == "0x1"
    node_a.asserter.assert_inv_net_01_local(snap3)

    # Step 4: Remove C -> 0 connections
    disconnect_pair(node_a, peer_c)
    wait_peer_count(node_a, 0)
    snap4 = node_a.asserter.capture()
    assert snap4.local_info["connections"] == "0x0"
    node_a.asserter.assert_inv_net_01_local(snap4)


# TEST-MAP: NET-OUT-05
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-05")
def test_net_out_05_get_peers_empty_and_schema(
    clean_cold_node: ManagedNetNode,
    clean_pair: NetDualNodes,
) -> None:
    """NET-OUT-05: get_peers returns [] when isolated and strict 8-key RemoteNode when connected."""
    empty_peers = assert_jsonrpc_result(
        clean_cold_node.client.call_full("get_peers", [])
    )
    assert empty_peers == []

    _sync_pair_via_tcp(clean_pair)
    peers_a = assert_jsonrpc_result(
        clean_pair.managed_a.client.call_full("get_peers", [])
    )
    peers_b = assert_jsonrpc_result(
        clean_pair.managed_b.client.call_full("get_peers", [])
    )
    assert len(peers_a) == 1 and len(peers_b) == 1
    assert_remote_node_schema(peers_a[0])
    assert_remote_node_schema(peers_b[0])


# TEST-MAP: NET-OUT-06
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-06")
def test_net_out_06_get_peers_bidirectional_symmetry(
    clean_pair: NetDualNodes,
) -> None:
    """NET-OUT-06: Dialer sees is_outbound=True, listener sees is_outbound=False & matching IDs."""
    _sync_pair_via_tcp(clean_pair)
    snap_a = clean_pair.managed_a.asserter.capture()
    snap_b = clean_pair.managed_b.asserter.capture()
    clean_pair.managed_a.asserter.assert_inv_net_01_pair(snap_a, snap_b)


# TEST-MAP: NET-OUT-07
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-07")
def test_net_out_07_get_peers_addresses_duration_protocols(
    clean_pair: NetDualNodes,
) -> None:
    """NET-OUT-07: peer addresses deduped, connected_duration monotonic, protocols v3 no Feeler."""
    _sync_pair_via_tcp(clean_pair)
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b
    b_id = node_b.client.local_node_info()["node_id"]

    first_ms, second_ms = _wait_connected_duration_increase(
        node_a.client, b_id, min_delta_ms=200
    )
    assert second_ms > first_ms

    peer = wait_peer_present(node_a, b_id)
    assert_remote_node_schema(peer)

    addrs = [entry["address"] for entry in peer["addresses"]]
    assert len(addrs) == len(set(addrs)), f"Duplicate peer addresses: {addrs!r}"
    for entry in peer["addresses"]:
        assert f"/p2p/{b_id}" in entry["address"]
        assert assert_hex_uint(entry["score"], "peer.address.score") >= 0

    proto_by_id = {int(p["id"], 16): p["version"] for p in peer["protocols"]}
    assert IDENTIFY_PROTOCOL_ID in proto_by_id
    assert SYNC_PROTOCOL_ID in proto_by_id
    assert RELAY3_PROTOCOL_ID in proto_by_id
    assert FEELER_PROTOCOL_ID not in proto_by_id
    for pid, ver in proto_by_id.items():
        assert ver == "3", f"Peer protocol {hex(pid)} expected version '3', got {ver!r}"


# TEST-MAP: NET-OUT-08
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-08")
def test_net_out_08_get_peers_last_ping_duration_rtt_lifecycle(
    clean_pair: NetDualNodes,
) -> None:
    """NET-OUT-08: last_ping_duration is null before first Pong, then ms RTT after ping_peers."""
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b
    b_id = node_b.client.local_node_info()["node_id"]
    connect_pair(node_a, node_b)

    # A peer shows up in get_peers() at SessionOpen, before Identify finishes and
    # before /ckb/ping opens. ping_peers only pings sessions whose ping protocol is
    # already open and does not replay the request later, so wait for /ckb/ping first.
    def _ping_protocol_open() -> Optional[Dict[str, Any]]:
        for peer in node_a.client.get_peers():
            if peer.get("node_id") == b_id and PING_PROTOCOL_ID in {
                int(proto["id"], 16) for proto in peer["protocols"]
            }:
                return peer
        return None

    fresh_peer = wait_until(
        _ping_protocol_open, timeout=15.0, desc=f"peer {b_id} /ckb/ping open"
    )
    assert isinstance(fresh_peer, dict)
    assert fresh_peer["last_ping_duration"] is None, (
        "Expected last_ping_duration=None before first Pong with ping_interval_secs=120, "
        f"got {fresh_peer['last_ping_duration']!r}"
    )

    ping_res = assert_jsonrpc_result(node_a.client.call_full("ping_peers", []))
    assert ping_res is None

    rtt_ms = wait_peer_ping_rtt(node_a, b_id)
    assert 0 <= rtt_ms < 1_000, f"Loopback ping RTT unexpectedly high: {rtt_ms}ms"
    updated_peer = wait_peer_present(node_a, b_id)
    assert_remote_node_schema(updated_peer)
    assert_hex_uint(updated_peer["last_ping_duration"], "last_ping_duration")


def _assert_peer_sync_oracle(
    label: str, p_sync: Dict[str, Any], expected_height: int, expected_hash: str
) -> None:
    """Assert exact 7-key PeerSyncState values at a converged tip."""
    assert set(p_sync.keys()) == PEER_SYNC_KEYS, f"{label} keys mismatch: {p_sync!r}"
    assert p_sync["best_known_header_hash"] == expected_hash
    assert p_sync["best_known_header_number"] == hex(expected_height)
    assert p_sync["last_common_header_hash"] == expected_hash
    assert p_sync["last_common_header_number"] == hex(expected_height)
    assert p_sync["inflight_count"] == "0x0"
    assert p_sync["unknown_header_list_size"] == "0x0"
    can_fetch = assert_hex_uint(p_sync["can_fetch_count"], f"{label}.can_fetch_count")
    assert (
        can_fetch >= INIT_BLOCKS_IN_TRANSIT_PER_PEER
    ), f"{label}: can_fetch_count ({can_fetch}) < {INIT_BLOCKS_IN_TRANSIT_PER_PEER}"


# TEST-MAP: NET-OUT-09
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-09")
def test_net_out_09_get_peers_sync_state_seven_keys(
    clean_pair: NetDualNodes,
) -> None:
    """NET-OUT-09: PeerSyncState 7-key exact Oracle on both Source and Follower after sync."""
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b
    a_id = node_a.client.local_node_info()["node_id"]
    b_id = node_b.client.local_node_info()["node_id"]

    # Sync both to >= 5 blocks, then reconnect as non-IBD peers so header sync runs cleanly.
    _sync_pair_via_tcp(clean_pair)
    disconnect_pair(node_a, node_b)
    connect_pair(node_a, node_b)

    # Source B mines 1 block -> Follower A pulls it and updates best_known & last_common.
    mine_empty_blocks(node_b.client, 1)
    tip_b = node_b.client.get_tip_header()
    height_b = int(tip_b["number"], 16)
    assert height_b >= 5
    wait_sync_tip(node_a, height_b, expected_hash=tip_b["hash"])
    sync_on_a = _wait_peer_sync_converged(node_a, b_id, height_b, tip_b["hash"])
    _assert_peer_sync_oracle("follower->source", sync_on_a, height_b, tip_b["hash"])

    # Verify Source B's PeerSyncState schema, then mine 1 block on A so B also pulls a header.
    peer_a_on_b = wait_peer_present(node_b, a_id)
    assert peer_a_on_b["sync_state"] is not None
    assert set(peer_a_on_b["sync_state"].keys()) == PEER_SYNC_KEYS
    mine_empty_blocks(node_a.client, 1)
    tip_a = node_a.client.get_tip_header()
    height_a = int(tip_a["number"], 16)
    wait_sync_tip(node_b, height_a, expected_hash=tip_a["hash"])
    sync_on_b = _wait_peer_sync_converged(node_b, a_id, height_a, tip_a["hash"])
    _assert_peer_sync_oracle("source->follower", sync_on_b, height_a, tip_a["hash"])


# TEST-MAP: NET-OUT-10
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-10")
def test_net_out_10_get_banned_addresses_empty_and_schema(
    clean_cold_node: ManagedNetNode,
) -> None:
    """NET-OUT-10: get_banned_addresses empty [] and 4-key CIDR BannedAddr schema (IPv4/IPv6)."""
    client = clean_cold_node.client
    assert assert_jsonrpc_result(client.call_full("get_banned_addresses", [])) == []

    entries = [
        ("192.0.2.1", "192.0.2.1/32", "ipv4-host"),
        ("192.0.2.0/24", "192.0.2.0/24", "ipv4-cidr"),
        ("2001:db8::1", "2001:db8::1/128", "封禁测试🚫"),
    ]
    for raw_addr, _, reason in entries:
        res = assert_jsonrpc_result(
            client.call_full("set_ban", [raw_addr, "insert", "0xea60", False, reason])
        )
        assert res is None

    banned = assert_jsonrpc_result(client.call_full("get_banned_addresses", []))
    assert len(banned) == len(entries)
    for item in banned:
        assert_banned_addr_schema(item)
    for _, canonical, reason in entries:
        assert_banned_entry(banned, canonical, expected_reason=reason)


# TEST-MAP: NET-OUT-11
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-NET-01")
@pytest.mark.atomic_ids("NET-OUT-11")
def test_net_out_11_set_ban_insert_double_add_formula(
    clean_cold_node: ManagedNetNode,
) -> None:
    """NET-OUT-11 [FIND-NET-01]: Lock set_ban double-add now_ms (~57yr) formula across 5 combos.

    Upstream fix flip target: once `peer_store_impl.rs:298` stops adding `now_ms`
    a second time, flip assertions to `ban_until == created_at + relative_ms` for
    `absolute=false` and `ban_until == absolute_ms` for `absolute=true` (dropping
    the `> created_at + 50yr` double-add check).
    """
    client = clean_cold_node.client
    past_ts = int(time.time() * 1000) - 60_000
    cases = (
        ("192.0.2.11", "0xea60", False, "rel-60s", "rel", 60_000),
        ("192.0.2.12", None, False, "rel-default", "rel", DEFAULT_BAN_DURATION_MS),
        ("192.0.2.13", "0x0", False, "rel-zero", "rel", 0),
        ("192.0.2.14", hex(past_ts), True, "abs-past", "abs", past_ts),
        ("192.0.2.15", hex(U64_MAX), True, "abs-max", "abs", U64_MAX),
    )
    for case in cases:
        assert (
            assert_jsonrpc_result(
                client.call_full(
                    "set_ban", [case[0], "insert", case[1], case[2], case[3]]
                )
            )
            is None
        )

    banned = client.get_banned_addresses()
    assert len(banned) == len(cases)
    for case in cases:
        entry = assert_banned_entry(banned, case[0], expected_reason=case[3])
        created_at = int(entry["created_at"], 16)
        ban_until = int(entry["ban_until"], 16)
        arg_ms = created_at + case[5] if case[4] == "rel" else case[5]
        assert_ban_double_add_formula(entry, arg_ms, tolerance_ms=2_000)
        if case[5] != U64_MAX:
            assert ban_until > created_at + _FIFTY_YEARS_MS, (
                f"FIND-NET-01 sentinel expected ~57yr double-add ban_until for {case[3]}, "
                f"got delta={ban_until - created_at}ms"
            )
        else:
            assert ban_until == U64_MAX


# TEST-MAP: NET-OUT-12
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-12")
def test_net_out_12_set_ban_overwrite_and_prefix_coexistence(
    clean_cold_node: ManagedNetNode,
) -> None:
    """NET-OUT-12: Same-key insert overwrites metadata; /32 and /24 coexist independently."""
    client = clean_cold_node.client

    assert_jsonrpc_result(
        client.call_full("set_ban", ["192.0.2.10", "insert", "0xea60", False, "r1"])
    )
    entry1 = assert_banned_entry(
        client.get_banned_addresses(), "192.0.2.10/32", expected_reason="r1"
    )
    created1 = int(entry1["created_at"], 16)

    # Wait until millisecond wall-clock advances so updated created_at is strictly observable.
    wait_until(
        lambda: int(time.time() * 1000) > created1,
        timeout=2.0,
        interval=0.005,
        desc="wall clock ms tick",
    )

    assert_jsonrpc_result(
        client.call_full("set_ban", ["192.0.2.10", "insert", "0x1d4c0", False, "r2"])
    )
    banned_after_overwrite = client.get_banned_addresses()
    assert len(banned_after_overwrite) == 1
    entry2 = assert_banned_entry(
        banned_after_overwrite, "192.0.2.10/32", expected_reason="r2"
    )
    assert int(entry2["created_at"], 16) >= created1
    assert int(entry2["ban_until"], 16) > int(entry1["ban_until"], 16)

    assert_jsonrpc_result(
        client.call_full(
            "set_ban", ["192.0.2.0/24", "insert", "0xea60", False, "subnet"]
        )
    )
    banned_coexist = client.get_banned_addresses()
    assert len(banned_coexist) == 2
    assert_banned_entry(banned_coexist, "192.0.2.10/32", expected_reason="r2")
    assert_banned_entry(banned_coexist, "192.0.2.0/24", expected_reason="subnet")


# TEST-MAP: NET-OUT-13
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-13")
def test_net_out_13_set_ban_disconnects_and_blocks_reconnect(
    clean_pair: NetDualNodes,
) -> None:
    """NET-OUT-13: set_ban(host and CIDR) immediately disconnects connected peer & blocks redial."""
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b
    a_id = node_a.client.local_node_info()["node_id"]
    b_id = node_b.client.local_node_info()["node_id"]
    a_addr = node_a.p2p_address()
    b_addr = node_b.p2p_address()

    for target_net, canonical, reason in (
        ("127.0.0.1", "127.0.0.1/32", "ban-host"),
        ("127.0.0.0/24", "127.0.0.0/24", "ban-cidr"),
    ):
        _sync_pair_via_tcp(clean_pair)
        res = assert_jsonrpc_result(
            node_a.client.call_full(
                "set_ban", [target_net, "insert", "0x36ee80", False, reason]
            )
        )
        assert res is None

        wait_peer_count(node_a, 0)
        wait_peer_count(node_b, 0)
        snap_a = node_a.asserter.capture()
        node_a.asserter.assert_inv_net_01_local(snap_a)
        node_a.asserter.assert_inv_net_02_banned(
            snap_a, canonical, expected_reason=reason
        )

        # Attempt reconnect from both directions while banned -> must remain disconnected.
        # `node_a` enforces the ban and never admits `node_b` into its peer registry;
        # unbanned `node_b` may transiently open a TCP/Secio dial before `node_a` drops it,
        # so verify `node_a` stays at 0 peers across the window and both sides settle at 0.
        assert_jsonrpc_result(node_a.client.call_full("add_node", [b_id, b_addr]))
        assert_jsonrpc_result(node_b.client.call_full("add_node", [a_id, a_addr]))
        _assert_stays_true(
            lambda: len(node_a.client.get_peers()) == 0,
            duration=0.8,
            desc=f"banning node stays disconnected while {canonical} is banned",
        )
        wait_peer_count(node_a, 0, timeout=5.0)
        wait_peer_count(node_b, 0, timeout=5.0)
        assert node_a.client.get_peers() == []
        assert node_b.client.get_peers() == []

        # Clean ban before next iteration (host -> CIDR)
        node_a.client.clear_banned_addresses()
        wait_banned_count(node_a, 0)


# TEST-MAP: NET-OUT-14
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-14")
def test_net_out_14_set_ban_delete_exact_key_no_cidr_split(
    clean_pair: NetDualNodes,
) -> None:
    """NET-OUT-14: set_ban(delete) unbans the canonical key, is idempotent, never splits CIDRs."""
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b

    # (a) Ban 127.0.0.1 -> disconnect -> delete 127.0.0.1 -> reconnect immediately succeeds
    _sync_pair_via_tcp(clean_pair)
    node_a.client.set_ban("127.0.0.1", "insert", "0x36ee80", False, "temp-ban")
    wait_peer_count(node_a, 0)
    wait_peer_count(node_b, 0)
    assert_banned_entry(node_a.client.get_banned_addresses(), "127.0.0.1/32")

    del_res = assert_jsonrpc_result(
        node_a.client.call_full("set_ban", ["127.0.0.1", "delete", None, None, None])
    )
    assert del_res is None
    assert_not_banned(node_a.client.get_banned_addresses(), "127.0.0.1/32")
    connect_pair(node_a, node_b)
    wait_peer_count(node_a, 1)

    # (b) Deleting a non-banned IP is idempotent and returns null
    idem_res = assert_jsonrpc_result(
        node_a.client.call_full("set_ban", ["198.51.100.1", "delete", None, None, None])
    )
    assert idem_res is None

    # (c) Ban 192.0.2.0/24 then delete 192.0.2.1 -> /24 remains intact (no subnet split)
    node_a.client.set_ban("192.0.2.0/24", "insert", "0x36ee80", False, "cidr-24")
    assert_jsonrpc_result(
        node_a.client.call_full("set_ban", ["192.0.2.1", "delete", None, None, None])
    )
    assert_banned_entry(
        node_a.client.get_banned_addresses(), "192.0.2.0/24", expected_reason="cidr-24"
    )

    # (d) Ban 192.0.2.5/24 -> stored as 192.0.2.0/24 on 0.211.0
    #     delete 192.0.2.0/24 removes that canonical entry
    node_a.client.set_ban("192.0.2.5/24", "insert", "0x36ee80", False, "hostbit-cidr")
    assert_banned_entry(
        node_a.client.get_banned_addresses(),
        "192.0.2.0/24",
        expected_reason="hostbit-cidr",
    )
    assert_jsonrpc_result(
        node_a.client.call_full("set_ban", ["192.0.2.0/24", "delete", None, None, None])
    )
    banned_mid = node_a.client.get_banned_addresses()
    assert_not_banned(banned_mid, "192.0.2.0/24")
    assert_not_banned(banned_mid, "192.0.2.5/24")

    # delete of the original host-bit form is canonicalized too, and is idempotent once gone
    assert_jsonrpc_result(
        node_a.client.call_full("set_ban", ["192.0.2.5/24", "delete", None, None, None])
    )
    assert node_a.client.get_banned_addresses() == []


# TEST-MAP: NET-OUT-15
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-15")
def test_net_out_15_set_ban_expired_visible_but_allows_connect(
    clean_pair: NetDualNodes,
) -> None:
    """NET-OUT-15 [INV-NET-06]: Expired ban stays visible in list yet allows peer connection."""
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b

    # absolute=True, ban_time="0x0" -> ban_until == created_at (immediately expired)
    res = assert_jsonrpc_result(
        node_a.client.call_full(
            "set_ban", ["127.0.0.1", "insert", "0x0", True, "expired-now"]
        )
    )
    assert res is None

    entry = assert_banned_entry(
        node_a.client.get_banned_addresses(),
        "127.0.0.1/32",
        expected_reason="expired-now",
    )
    assert (
        entry["ban_until"] == entry["created_at"]
    ), f"Expected ban_until == created_at for (absolute=True, ban_time=0x0), got {entry!r}"

    # Ensure wall clock is >= ban_until so ban_until > now_ms is strictly False.
    created_ms = int(entry["created_at"], 16)
    wait_until(
        lambda: int(time.time() * 1000) > created_ms,
        timeout=2.0,
        interval=0.005,
        desc="wall clock past expired ban_until",
    )

    # Connection on 127.0.0.1 MUST succeed even though entry remains in get_banned_addresses().
    connect_pair(node_a, node_b)
    wait_peer_count(node_a, 1)
    assert_banned_entry(
        node_a.client.get_banned_addresses(),
        "127.0.0.1/32",
        expected_reason="expired-now",
    )


# TEST-MAP: NET-OUT-16
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-16")
def test_net_out_16_clear_banned_addresses_full_lifecycle(
    clean_pair: NetDualNodes,
) -> None:
    """NET-OUT-16: clear_banned_addresses idempotent empty clear, bulk clear, reconnect & sync."""
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b

    # (a) Empty table clear is idempotent and returns null
    assert (
        assert_jsonrpc_result(node_a.client.call_full("clear_banned_addresses", []))
        is None
    )
    assert node_a.client.get_banned_addresses() == []

    # (b) Connect & sync, then insert 4 diverse bans (including 127.0.0.1 disconnecting B)
    start_height, _ = _sync_pair_via_tcp(clean_pair)
    node_a.client.set_ban("127.0.0.1", "insert", "0x36ee80", False, "ban-loopback")
    node_a.client.set_ban("192.0.2.0/24", "insert", "0x36ee80", False, "ban-cidr")
    node_a.client.set_ban("2001:db8::1", "insert", "0x36ee80", False, "ban-v6")
    node_a.client.set_ban("198.51.100.1", "insert", "0x0", True, "ban-expired")

    wait_peer_count(node_a, 0)
    wait_peer_count(node_b, 0)
    assert len(node_a.client.get_banned_addresses()) == 4

    # Clear all 4 entries -> returns null, list empty, reconnect + sync immediately recover
    clear_res = assert_jsonrpc_result(
        node_a.client.call_full("clear_banned_addresses", [])
    )
    assert clear_res is None
    assert node_a.client.get_banned_addresses() == []

    connect_pair(node_a, node_b)
    wait_peer_count(node_a, 1)
    assert node_a.client.local_node_info()["connections"] == "0x1"

    mine_empty_blocks(node_b.client, 2)
    new_tip = node_b.client.get_tip_header()
    new_height = int(new_tip["number"], 16)
    assert new_height == start_height + 2
    wait_sync_tip(node_a, new_height, expected_hash=new_tip["hash"])


# TEST-MAP: NET-OUT-17
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-17")
def test_net_out_17_sync_state_schema_and_no_deprecated_field(
    clean_cold_node: ManagedNetNode,
) -> None:
    """NET-OUT-17: sync_state exact 16-key schema, strict hex encoding, no orphan_blocks_size."""
    state = assert_jsonrpc_result(clean_cold_node.client.call_full("sync_state", []))
    assert_sync_state_schema(state)
    assert "orphan_blocks_size" not in state


# TEST-MAP: NET-OUT-18
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-18")
def test_net_out_18_sync_state_cold_start_ibd_oracle(
    clean_cold_node: ManagedNetNode,
) -> None:
    """NET-OUT-18: dev cold-start (tip=0) sync_state exact full-field Oracle."""
    genesis_header = clean_cold_node.client.get_block_by_number("0x0")["header"]
    genesis_hash = genesis_header["hash"]
    genesis_ts = int(genesis_header["timestamp"], 16)

    snap = clean_cold_node.asserter.capture(include_stats=True)
    state = snap.sync_state
    assert state["ibd"] is True
    assert state["assume_valid_target"] == NULL_H256
    assert state["assume_valid_target_reached"] is True
    assert state["min_chain_work"] == "0x0"
    assert state["min_chain_work_reached"] is True
    assert state["tip_number"] == "0x0"
    assert state["unverified_tip_number"] == "0x0"
    assert state["best_known_block_number"] == "0x0"
    assert state["tip_hash"] == genesis_hash
    assert state["unverified_tip_hash"] == genesis_hash
    assert state["best_known_block_timestamp"] == genesis_header["timestamp"]
    assert state["orphan_blocks_count"] == "0x0"
    assert state["inflight_blocks_count"] == "0x0"
    assert (
        int(state["fast_time"], 16),
        int(state["normal_time"], 16),
        int(state["low_time"], 16),
    ) == DEFAULT_TIME_QUANTILES

    clean_cold_node.asserter.assert_inv_net_04_sync(
        snap,
        SyncOracleSpec(
            expect_ibd=True,
            expect_default_quantiles=True,
            expected_tip_number=0,
            expected_tip_hash=genesis_hash,
            expected_best_known_number=0,
            expected_best_known_timestamp=genesis_ts,
            expect_min_chain_work_reached=True,
            expect_assume_valid_reached=True,
        ),
    )


# TEST-MAP: NET-OUT-23
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-NET-05")
@pytest.mark.atomic_ids("NET-OUT-23")
def test_net_out_23_set_network_active_pause_and_resume(
    clean_pair: NetDualNodes,
) -> None:
    """NET-OUT-23 [FIND-NET-05]: active=False keeps peers, pauses sync, allows ping, resumes."""
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b
    b_id = node_b.client.local_node_info()["node_id"]
    start_height, _ = _sync_pair_via_tcp(clean_pair)
    # Wait past CKB's 1s post-connect `Start sync` tick so the session is steady-state.
    _wait_connected_duration_at_least(node_a.client, b_id, 1_500, timeout=10.0)

    # Pause network on A
    res_false = assert_jsonrpc_result(
        node_a.client.call_full("set_network_active", [False])
    )
    assert res_false is None

    # 1 & 2: active=False, existing peer NOT disconnected
    assert_network_active_state(
        node_a.client.local_node_info(),
        expected_active=False,
        expected_peer_ids=[b_id],
        peers=node_a.client.get_peers(),
    )

    # 3: B mines 3 blocks and submits a valid tx; A stays frozen & receives neither blocks nor tx
    mine_empty_blocks(node_b.client, 3)
    target_tip = node_b.client.get_tip_header()
    target_height = int(target_tip["number"], 16)
    assert target_height == start_height + 3
    tx_hash = _send_dev_transfer_tx(node_b.client, account_index=1)
    _wait_tx_in_pool(node_b.client, tx_hash)

    # Ping still works while active=False (PingHandler does not check is_active)
    assert assert_jsonrpc_result(node_a.client.call_full("ping_peers", [])) is None
    rtt_ms = wait_peer_ping_rtt(node_a, b_id)
    assert 0 <= rtt_ms < 1_000

    # Confirm over observation window: peer stays connected, tip & tx_pool stay frozen on A
    _assert_stays_true(
        lambda: node_a.client.get_tip_block_number() == start_height
        and tx_hash not in _raw_tx_pool_hashes(node_a.client)
        and len(node_a.client.get_peers()) == 1,
        duration=1.0,
        desc="A frozen at start_height without tx while active=False and peer preserved",
    )

    # 4: Resume active=True -> idle chain stays at start_height; new broadcast catches up!
    final_height, _ = _resume_and_sync_backlog(
        node_a, node_b, start_height, target_height
    )
    assert final_height == target_height + 1
    assert (
        node_a.client.get_tip_header()["hash"] == node_b.client.get_tip_header()["hash"]
    )
    snap_a = node_a.asserter.capture()
    node_a.asserter.assert_inv_net_03_active(snap_a, expected_active=True)
    assert len(snap_a.peers) == 1 and snap_a.peers[0]["node_id"] == b_id


# TEST-MAP: NET-IN-17
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-IN-17")
def test_net_in_17_add_node_multi_transport_separated_params(
    multi_transport_target: Tuple[ManagedNetNode, Dict[str, int]],
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-IN-17: add_node(peer_id, addr) succeeds across IPv4 TCP, WS, IPv6, and DNS4."""
    target_node, ports = multi_transport_target
    target_id = target_node.client.local_node_info()["node_id"]

    dialer = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_fg02_in17_dialer",
            premine_blocks=0,
            wait_indexer=False,
            ckb_config_overrides={
                "ckb_network_connect_outbound_interval_secs": 0,
                "ckb_network_discovery_local_address": False,
            },
        )
    )

    transports = [
        ("ipv4_tcp", f"/ip4/127.0.0.1/tcp/{ports['tcp']}"),
        ("ipv4_ws", f"/ip4/127.0.0.1/tcp/{ports['ws']}/ws"),
        ("ipv6_tcp", f"/ip6/::1/tcp/{ports['v6']}"),
        ("dns4_tcp", f"/dns4/localhost/tcp/{ports['tcp']}"),
    ]
    try:
        for label, addr in transports:
            res = assert_jsonrpc_result(
                dialer.client.call_full("add_node", [target_id, addr])
            )
            assert res is None, f"{label}: add_node expected null, got {res!r}"
            peer = _wait_peer_identified(dialer, target_id)
            assert_remote_node_schema(peer)
            if label == "ipv4_ws":
                assert any(
                    "/ws" in a["address"] for a in peer["addresses"]
                ), f"WS transport expected /ws in peer addresses: {peer['addresses']!r}"
            disconnect_pair(dialer, target_node)
    finally:
        for peer in target_node.client.get_peers():
            target_node.client.remove_node(peer["node_id"])
        wait_peer_count(target_node, 0)


def _assert_bidirectional_block_and_tx_sync(
    node_a: ManagedNetNode,
    node_b: ManagedNetNode,
    fee_b_to_a: int,
    fee_a_to_b: int,
) -> None:
    """Verify both B->A and A->B block and signed tx propagation on an active session."""
    # Direction 1 (B -> A): mine 1 empty block on B and relay signed tx1 from B to A.
    mine_empty_blocks(node_b.client, 1)
    b_tip = node_b.client.get_tip_header()
    b_height = int(b_tip["number"], 16)
    wait_sync_tip(node_a, b_height, expected_hash=b_tip["hash"])
    tx_b_to_a = _send_dev_transfer_tx(node_b.client, account_index=1, fee=fee_b_to_a)
    _wait_tx_in_pool(node_a.client, tx_b_to_a)
    assert node_a.client.get_transaction(tx_b_to_a)["tx_status"]["status"] in (
        "pending",
        "proposed",
    )

    # Direction 2 (A -> B): mine 1 empty block on A and relay independent tx2 A -> B.
    mine_empty_blocks(node_a.client, 1)
    a_tip = node_a.client.get_tip_header()
    a_height = int(a_tip["number"], 16)
    assert a_height == b_height + 1
    wait_sync_tip(node_b, a_height, expected_hash=a_tip["hash"])
    tx_a_to_b = _send_dev_transfer_tx(node_a.client, account_index=2, fee=fee_a_to_b)
    assert tx_a_to_b != tx_b_to_a
    _wait_tx_in_pool(node_b.client, tx_a_to_b)
    assert node_b.client.get_transaction(tx_a_to_b)["tx_status"]["status"] in (
        "pending",
        "proposed",
    )


# TEST-MAP: NET-OUT-25
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-25")
def test_net_out_25_add_node_tcp_and_ws_sync_closure(
    clean_pair: NetDualNodes,
) -> None:
    """NET-OUT-25: add_node over TCP and WS both connect, update connections, and sync block+tx."""
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b
    b_id = node_b.client.local_node_info()["node_id"]

    for prefer_ws, fee_b_to_a, fee_a_to_b in (
        (False, 6_000, 7_000),
        (True, 8_000, 9_000),
    ):
        raw_addr = node_b.p2p_address(prefer_ws=prefer_ws)
        res = assert_jsonrpc_result(
            node_a.client.call_full("add_node", [b_id, _strip_p2p_segment(raw_addr)])
        )
        assert res is None

        peer_on_a = wait_peer_present(node_a, b_id)
        wait_peer_count(node_a, 1)
        wait_peer_count(node_b, 1)
        assert node_a.client.local_node_info()["connections"] == "0x1"
        assert node_b.client.local_node_info()["connections"] == "0x1"
        if prefer_ws:
            assert any(
                "/ws" in entry["address"] for entry in peer_on_a["addresses"]
            ), f"WS peer addresses missing /ws: {peer_on_a['addresses']!r}"

        _assert_bidirectional_block_and_tx_sync(node_a, node_b, fee_b_to_a, fee_a_to_b)

        node_a.client.clear_tx_pool()
        node_b.client.clear_tx_pool()
        disconnect_pair(node_a, node_b)


# TEST-MAP: NET-OUT-26
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-26")
def test_net_out_26_remove_node_bidirectional_disconnect(
    clean_pair: NetDualNodes,
) -> None:
    """NET-OUT-26: remove_node disconnects both sides and halts subsequent block propagation."""
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b
    b_id = node_b.client.local_node_info()["node_id"]
    start_height, _ = _sync_pair_via_tcp(clean_pair)

    res = assert_jsonrpc_result(node_a.client.call_full("remove_node", [b_id]))
    assert res is None
    wait_peer_count(node_a, 0)
    wait_peer_count(node_b, 0)
    assert node_a.client.get_peers() == []
    assert node_b.client.get_peers() == []
    assert node_a.client.local_node_info()["connections"] == "0x0"
    assert node_b.client.local_node_info()["connections"] == "0x0"

    mine_empty_blocks(node_b.client, 2)
    assert node_b.client.get_tip_block_number() == start_height + 2
    _assert_stays_true(
        lambda: node_a.client.get_tip_block_number() == start_height
        and len(node_a.client.get_peers()) == 0,
        duration=0.8,
        desc="A stays disconnected and does not receive B blocks after remove_node",
    )


# TEST-MAP: NET-OUT-27
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-27")
def test_net_out_27_remove_node_no_ban_immediate_reconnect(
    clean_pair: NetDualNodes,
) -> None:
    """NET-OUT-27: remove_node does not populate ban_list and allows immediate reconnect+sync."""
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b
    start_height, _ = _sync_pair_via_tcp(clean_pair)

    disconnect_pair(node_a, node_b)
    assert node_a.client.get_banned_addresses() == []
    assert node_b.client.get_banned_addresses() == []

    mine_empty_blocks(node_b.client, 1)
    new_tip = node_b.client.get_tip_header()
    assert int(new_tip["number"], 16) == start_height + 1

    connect_pair(node_a, node_b)
    wait_peer_count(node_a, 1)
    wait_sync_tip(node_a, start_height + 1, expected_hash=new_tip["hash"])


# TEST-MAP: NET-OUT-28
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("NET-OUT-28")
def test_net_out_28_ping_peers_zero_conn_and_burst_nonblocking(
    clean_cold_node: ManagedNetNode,
    clean_pair: NetDualNodes,
) -> None:
    """NET-OUT-28: ping_peers returns null with 0 peers and stays non-blocking on 10x burst."""
    # (a) 0-connection node
    assert (
        assert_jsonrpc_result(clean_cold_node.client.call_full("ping_peers", []))
        is None
    )

    # (b) Connected pair: 10 rapid calls exceed CONTROL_CHANNEL_BUFFER_SIZE=2 without error
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b
    b_id = node_b.client.local_node_info()["node_id"]
    connect_pair(node_a, node_b)

    # connect_pair returns once the peer shows up in get_peers(), which can be
    # before /ckb/ping opens. ping_peers only pings sessions whose ping protocol is
    # already open and does not replay the request later, so wait for /ckb/ping first.
    def _ping_protocol_open() -> bool:
        for peer in node_a.client.get_peers():
            if peer.get("node_id") == b_id and PING_PROTOCOL_ID in {
                int(proto["id"], 16) for proto in peer["protocols"]
            }:
                return True
        return False

    wait_until(_ping_protocol_open, timeout=15.0, desc=f"peer {b_id} /ckb/ping open")

    for _ in range(10):
        assert assert_jsonrpc_result(node_a.client.call_full("ping_peers", [])) is None

    rtt_ms = wait_peer_ping_rtt(node_a, b_id)
    assert 0 <= rtt_ms < 1_000
    assert_local_node_info(node_a.client.local_node_info(), expected_connections=1)


# ===========================================================================
# L1 CORE (9 Atomic Points)
# ===========================================================================


# TEST-MAP: NET-OUT-19
@pytest.mark.l1_core
@pytest.mark.atomic_ids("NET-OUT-19")
def test_net_out_19_sync_state_ibd_one_way_latch(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-OUT-19: sync_state.ibd latches True -> False irreversibly across truncate(genesis)."""
    node = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_fg02_ibd_latch",
            premine_blocks=0,
            wait_indexer=False,
            ckb_config_overrides={
                "ckb_network_connect_outbound_interval_secs": 0,
                "ckb_network_discovery_local_address": False,
            },
        )
    )
    genesis_hash = node.client.get_block_hash("0x0")

    # Cold start: ibd == True
    snap0 = node.asserter.capture(include_stats=True)
    node.asserter.assert_inv_net_04_sync(
        snap0, SyncOracleSpec(expect_ibd=True, expected_tip_number=0)
    )

    # Mine 1 block: ibd flips to False
    mine_blocks(node, 1)
    snap1 = node.asserter.capture(include_stats=True)
    node.asserter.assert_inv_net_04_sync(
        snap1, SyncOracleSpec(expect_ibd=False, expected_tip_number=1)
    )

    # Truncate back to genesis (timestamp > 24h old): tip returns to 0, ibd MUST remain False!
    # Note: truncate leaves unverified_tip_number >= tip_number (e.g. 0x1), so check tip directly.
    node.client.truncate(genesis_hash)
    wait_until(
        lambda: node.client.sync_state()["tip_number"] == "0x0"
        and node.client.sync_state()["tip_hash"] == genesis_hash,
        timeout=15.0,
        desc="sync_state tip truncated to genesis",
    )
    snap2 = node.asserter.capture(include_stats=True)
    assert snap2.sync_state["ibd"] is False
    assert snap2.blockchain_info is not None
    assert snap2.blockchain_info["is_initial_block_download"] is False
    node.asserter.assert_inv_net_04_sync(
        snap2,
        SyncOracleSpec(
            expect_ibd=False,
            expected_tip_number=0,
            expected_tip_hash=genesis_hash,
        ),
    )


# TEST-MAP: NET-OUT-20
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-NET-12")
@pytest.mark.atomic_ids("NET-OUT-20")
def test_net_out_20_sync_state_local_mining_vs_p2p_best_known(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-OUT-20 [FIND-NET-12]: Local mining leaves best_known=0 until restart; P2P updates it."""
    overrides = {
        "ckb_network_connect_outbound_interval_secs": 0,
        "ckb_network_discovery_local_address": False,
    }
    isolated = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_fg02_best_known_src",
            premine_blocks=0,
            wait_indexer=False,
            ckb_config_overrides=overrides,
        )
    )
    genesis_ts = int(
        isolated.client.get_block_by_number("0x0")["header"]["timestamp"], 16
    )

    # (a) Local mining 5 blocks: tip=unverified=5, yet best_known stays 0!
    mine_blocks(isolated, 5)
    tip5 = isolated.client.get_tip_header()
    tip5_hash, tip5_ts = tip5["hash"], int(tip5["timestamp"], 16)

    snap_mined = isolated.asserter.capture(include_stats=True)
    isolated.asserter.assert_inv_net_04_sync(
        snap_mined,
        SyncOracleSpec(
            expect_ibd=False,
            expect_default_quantiles=True,
            expected_tip_number=5,
            expected_tip_hash=tip5_hash,
            expected_best_known_number=0,
            expected_best_known_timestamp=genesis_ts,
        ),
    )

    # Graceful restart re-initializes shared_best_header to tip 5
    isolated.graceful_restart()
    snap_restarted = isolated.asserter.capture(include_stats=True)
    isolated.asserter.assert_inv_net_04_sync(
        snap_restarted,
        SyncOracleSpec(
            expect_ibd=False,
            expect_default_quantiles=True,
            expected_tip_number=5,
            expected_tip_hash=tip5_hash,
            expected_best_known_number=5,
            expected_best_known_timestamp=tip5_ts,
        ),
    )

    # (b) Fresh Follower P2P sync updates best_known_block_number/timestamp to block 5
    follower = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_fg02_best_known_flw",
            premine_blocks=0,
            wait_indexer=False,
            ckb_config_overrides=overrides,
        )
    )
    connect_pair(follower, isolated)
    wait_sync_tip(follower, 5, expected_hash=tip5_hash)
    snap_flw = follower.asserter.capture(include_stats=True)
    follower.asserter.assert_inv_net_04_sync(
        snap_flw,
        SyncOracleSpec(
            expect_ibd=False,
            expect_p2p_synced=True,
            expect_default_quantiles=True,
            expected_tip_number=5,
            expected_tip_hash=tip5_hash,
            expected_best_known_number=5,
            expected_best_known_timestamp=tip5_ts,
        ),
    )


# TEST-MAP: NET-OUT-21
@pytest.mark.l1_core
@pytest.mark.atomic_ids("NET-OUT-21")
def test_net_out_21_sync_state_inflight_unverified_reconciliation(
    source_20_node: ManagedNetNode,
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-OUT-21: Poll sync_state during 20-block catch-up and reconcile steady-state metrics."""
    src_tip = source_20_node.client.get_tip_header()
    src_height, src_hash = int(src_tip["number"], 16), src_tip["hash"]
    assert src_height == 20

    follower = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_fg02_sync20_flw",
            premine_blocks=0,
            wait_indexer=False,
            ckb_config_overrides={
                "ckb_network_connect_outbound_interval_secs": 0,
                "ckb_network_discovery_local_address": False,
            },
        )
    )
    try:
        connect_pair(follower, source_20_node)

        def _poll_and_assert_monotonic() -> bool:
            state = follower.client.sync_state()
            assert_sync_state_schema(state)
            tip_num = int(state["tip_number"], 16)
            unv_num = int(state["unverified_tip_number"], 16)
            assert unv_num >= tip_num, f"unverified ({unv_num}) < tip ({tip_num})"
            q_fast = int(state["fast_time"], 16)
            q_norm = int(state["normal_time"], 16)
            q_low = int(state["low_time"], 16)
            assert q_fast <= q_norm <= q_low
            return (
                tip_num == src_height
                and unv_num == src_height
                and state["tip_hash"] == src_hash
                and state["inflight_blocks_count"] == "0x0"
            )

        wait_until(
            _poll_and_assert_monotonic,
            timeout=20.0,
            interval=0.02,
            desc="follower catch up to height 20",
        )

        snap = follower.asserter.capture(include_stats=True)
        follower.asserter.assert_inv_net_04_sync(
            snap,
            SyncOracleSpec(
                expect_ibd=False,
                expect_p2p_synced=True,
                expect_default_quantiles=True,
                expected_tip_number=src_height,
                expected_tip_hash=src_hash,
            ),
        )
    finally:
        for peer in source_20_node.client.get_peers():
            source_20_node.client.remove_node(peer["node_id"])
        wait_peer_count(source_20_node, 0)


# TEST-MAP: NET-OUT-24
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-NET-05")
@pytest.mark.atomic_ids("NET-OUT-24")
def test_net_out_24_set_network_active_false_add_node_sync_state_null(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-OUT-24 [FIND-NET-05]: add_node while active=False leaves peer.sync_state=None."""
    overrides = {
        "ckb_network_connect_outbound_interval_secs": 0,
        "ckb_network_discovery_local_address": False,
        "ckb_network_ping_interval_secs": 120,
    }
    node_a = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_fg02_out24_a",
            premine_blocks=0,
            wait_indexer=False,
            ckb_config_overrides=overrides,
        )
    )
    node_c = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_fg02_out24_c",
            premine_blocks=5,
            wait_indexer=False,
            ckb_config_overrides=overrides,
        )
    )
    c_id = node_c.client.local_node_info()["node_id"]
    c_tip = node_c.client.get_tip_header()
    assert int(c_tip["number"], 16) == 5

    # 1. Put A (tip=0, 0 connections) into active=False, then dial C via add_node
    assert_jsonrpc_result(node_a.client.call_full("set_network_active", [False]))
    assert node_a.client.local_node_info()["active"] is False

    connect_pair(node_a, node_c)
    peer_c = _wait_peer_identified(node_a, c_id)
    assert_remote_node_schema(peer_c)
    assert peer_c["sync_state"] is None, (
        "FIND-NET-05: peer added while active=False must have sync_state=None, "
        f"got {peer_c['sync_state']!r}"
    )
    _assert_stays_true(
        lambda: node_a.client.get_tip_block_number() == 0
        and wait_peer_present(node_a, c_id)["sync_state"] is None,
        duration=0.8,
        desc="A stays at height 0 with peer.sync_state=None while active=False",
    )

    # 2. Re-enable active=True without reconnecting -> peer.sync_state STILL remains None!
    assert_jsonrpc_result(node_a.client.call_full("set_network_active", [True]))
    assert node_a.client.local_node_info()["active"] is True
    assert_jsonrpc_result(node_a.client.call_full("ping_peers", []))
    wait_peer_ping_rtt(node_a, c_id)
    _assert_stays_true(
        lambda: wait_peer_present(node_a, c_id)["sync_state"] is None
        and node_a.client.get_tip_block_number() == 0,
        duration=0.8,
        desc="FIND-NET-05: peer added while inactive stays sync_state=None after active=True",
    )

    # 3. Disconnect and reconnect while active=True -> sync_state initializes & A catches up!
    disconnect_pair(node_a, node_c)
    connect_pair(node_a, node_c)
    wait_sync_tip(node_a, 5, expected_hash=c_tip["hash"])
    recovered_peer = wait_peer_present(node_a, c_id)
    assert recovered_peer["sync_state"] is not None
    assert set(recovered_peer["sync_state"].keys()) == PEER_SYNC_KEYS


# TEST-MAP: NET-ST-05
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-NET-05")
@pytest.mark.atomic_ids("NET-ST-05")
def test_net_st_05_set_network_active_repeated_toggle_idempotent(
    clean_pair: NetDualNodes,
) -> None:
    """NET-ST-05: Repeated False->False->True->True->False->True toggles idempotently."""
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b
    b_id = node_b.client.local_node_info()["node_id"]
    cur_height, _ = _sync_pair_via_tcp(clean_pair)
    # Wait past CKB's 1s post-connect `Start sync` tick so the session is steady-state.
    _wait_connected_duration_at_least(node_a.client, b_id, 1_500, timeout=10.0)

    # False -> False (idempotent, stays connected, pauses sync across 2 blocks)
    for step in range(2):
        assert (
            assert_jsonrpc_result(
                node_a.client.call_full("set_network_active", [False])
            )
            is None
        )
        assert_network_active_state(
            node_a.client.local_node_info(),
            expected_active=False,
            expected_peer_ids=[b_id],
            peers=node_a.client.get_peers(),
        )
        mine_empty_blocks(node_b.client, 1)
        _assert_stays_true(
            lambda: node_a.client.get_tip_block_number() == cur_height,
            duration=0.5,
            desc=f"A stays paused at step {step} of False->False",
        )

    # True -> idle chain holds cur_height, new broadcast catches up 2 queued + 1 new block;
    # second True -> idempotent & immediate sync
    cur_height, cycle1_broadcast_at = _resume_and_sync_backlog(
        node_a, node_b, cur_height, cur_height + 2
    )

    assert (
        assert_jsonrpc_result(node_a.client.call_full("set_network_active", [True]))
        is None
    )
    assert_network_active_state(
        node_a.client.local_node_info(),
        expected_active=True,
        expected_peer_ids=[b_id],
        peers=node_a.client.get_peers(),
    )
    mine_empty_blocks(node_b.client, 1)
    cur_height += 1
    wait_sync_tip(
        node_a, cur_height, expected_hash=node_b.client.get_tip_header()["hash"]
    )

    # False -> True final cycle
    assert (
        assert_jsonrpc_result(node_a.client.call_full("set_network_active", [False]))
        is None
    )
    assert_network_active_state(
        node_a.client.local_node_info(),
        expected_active=False,
        expected_peer_ids=[b_id],
        peers=node_a.client.get_peers(),
    )
    mine_empty_blocks(node_b.client, 1)
    _assert_stays_true(
        lambda: node_a.client.get_tip_block_number() == cur_height
        and len(node_a.client.get_peers()) == 1,
        duration=0.5,
        desc="A paused again on third False",
    )

    # Conservative 15s guard against same-tip GetHeaders dedup (retained for stability
    # even though advancing tip hash after cycle 1 can allow earlier catch-up).
    cur_height, _ = _resume_and_sync_backlog(
        node_a,
        node_b,
        cur_height,
        cur_height + 1,
        min_broadcast_at=cycle1_broadcast_at + 15.5,
    )
    assert node_a.client.get_tip_block_number() == cur_height
    assert (
        node_a.client.get_tip_header()["hash"] == node_b.client.get_tip_header()["hash"]
    )
    assert len(node_a.client.get_peers()) == 1


# TEST-MAP: NET-ST-06
@pytest.mark.l1_core
@pytest.mark.atomic_ids("NET-ST-06")
def test_net_st_06_add_remove_node_rapid_cyclic_reconnect(
    clean_pair: NetDualNodes,
) -> None:
    """NET-ST-06: 5 consecutive add_node -> verify -> remove_node -> verify cycles without leak."""
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b
    a_id = node_a.client.local_node_info()["node_id"]
    b_id = node_b.client.local_node_info()["node_id"]
    for cycle in range(5):
        connect_pair(node_a, node_b)
        _wait_peer_identified(node_a, b_id)
        _wait_peer_identified(node_b, a_id)
        snap_a = node_a.asserter.capture()
        snap_b = node_b.asserter.capture()
        node_a.asserter.assert_inv_net_01_pair(snap_a, snap_b)
        assert (
            snap_a.local_info["connections"] == "0x1"
        ), f"cycle {cycle} connect failed"

        disconnect_pair(node_a, node_b)
        assert node_a.client.get_peers() == [], f"cycle {cycle} A did not disconnect"
        assert node_b.client.get_peers() == [], f"cycle {cycle} B did not disconnect"
        assert node_a.client.local_node_info()["connections"] == "0x0"


# TEST-MAP: NET-ST-08
@pytest.mark.l1_core
@pytest.mark.atomic_ids("NET-ST-08")
def test_net_st_08_cold_follower_ibd_catchup_transition(
    source_20_node: ManagedNetNode,
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-ST-08: Cold-start Follower transitions ibd True->False & best_known 0x0->0x14."""
    src_id = source_20_node.client.local_node_info()["node_id"]
    src_tip = source_20_node.client.get_tip_header()
    src_height, src_hash = int(src_tip["number"], 16), src_tip["hash"]
    assert src_height == 20

    follower = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_fg02_ibd_catchup",
            premine_blocks=0,
            wait_indexer=False,
            ckb_config_overrides={
                "ckb_network_connect_outbound_interval_secs": 0,
                "ckb_network_discovery_local_address": False,
            },
        )
    )
    try:
        before = follower.asserter.capture(include_stats=True)
        follower.asserter.assert_inv_net_04_sync(
            before,
            SyncOracleSpec(
                expect_ibd=True,
                expected_tip_number=0,
                expected_best_known_number=0,
            ),
        )

        connect_pair(follower, source_20_node)
        wait_sync_tip(follower, src_height, expected_hash=src_hash)
        peer_sync = _wait_peer_sync_converged(follower, src_id, src_height, src_hash)

        after = follower.asserter.capture(include_stats=True)
        assert after.sync_state["ibd"] is False
        assert after.sync_state["best_known_block_number"] == "0x14"
        assert after.sync_state["tip_number"] == "0x14"
        assert after.sync_state["unverified_tip_number"] == "0x14"
        follower.asserter.assert_inv_net_04_sync(
            after,
            SyncOracleSpec(
                expect_ibd=False,
                expect_p2p_synced=True,
                expected_tip_number=20,
                expected_tip_hash=src_hash,
                expected_best_known_number=20,
            ),
        )
        assert peer_sync["best_known_header_number"] == "0x14"
        assert peer_sync["best_known_header_hash"] == src_hash
    finally:
        for peer in source_20_node.client.get_peers():
            source_20_node.client.remove_node(peer["node_id"])
        wait_peer_count(source_20_node, 0)


# TEST-MAP: NET-ST-10
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-NET-05")
@pytest.mark.atomic_ids("NET-ST-10")
def test_net_st_10_network_inactive_ban_clear_independence(
    clean_pair: NetDualNodes,
) -> None:
    """NET-ST-10: set_ban and clear_banned_addresses remain fully operative while active=False."""
    node_a, node_b = clean_pair.managed_a, clean_pair.managed_b
    b_id = node_b.client.local_node_info()["node_id"]
    _sync_pair_via_tcp(clean_pair)

    # Set active=False -> B stays connected
    assert_jsonrpc_result(node_a.client.call_full("set_network_active", [False]))
    assert_network_active_state(
        node_a.client.local_node_info(),
        expected_active=False,
        expected_peer_ids=[b_id],
        peers=node_a.client.get_peers(),
    )

    # While active=False, set_ban immediately disconnects B and records ban entry
    assert_jsonrpc_result(
        node_a.client.call_full(
            "set_ban", ["127.0.0.1", "insert", "0x36ee80", False, "ban-while-inactive"]
        )
    )
    wait_peer_absent(node_a, b_id)
    wait_peer_count(node_b, 0)
    assert_banned_entry(
        node_a.client.get_banned_addresses(),
        "127.0.0.1/32",
        expected_reason="ban-while-inactive",
    )
    assert node_a.client.local_node_info()["active"] is False

    # While still active=False, clear_banned_addresses immediately empties ban list
    assert (
        assert_jsonrpc_result(node_a.client.call_full("clear_banned_addresses", []))
        is None
    )
    assert node_a.client.get_banned_addresses() == []
    assert node_a.client.local_node_info()["active"] is False

    # Re-enable active=True -> verify active flips True and reconnect succeeds cleanly
    assert_jsonrpc_result(node_a.client.call_full("set_network_active", [True]))
    assert node_a.client.local_node_info()["active"] is True
    connect_pair(node_a, node_b)
    wait_peer_count(node_a, 1)


# TEST-MAP: NET-ST-14
@pytest.mark.l1_core
@pytest.mark.atomic_ids("NET-ST-14")
def test_net_st_14_sync_state_cross_domain_four_checkpoints(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-ST-14: Reconcile Net x Stats x Chain across cold IBD, mine, P2P sync, and reorg."""
    overrides = {
        "ckb_network_connect_outbound_interval_secs": 0,
        "ckb_network_discovery_local_address": False,
    }
    node_a = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_fg02_st14_a",
            premine_blocks=0,
            wait_indexer=False,
            ckb_config_overrides=overrides,
        )
    )
    node_b = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_fg02_st14_b",
            premine_blocks=0,
            wait_indexer=False,
            ckb_config_overrides=overrides,
        )
    )

    # Checkpoint (a): Cold-start tip == 0 IBD
    snap_cold = node_a.asserter.capture(include_stats=True)
    node_a.asserter.assert_inv_net_04_sync(
        snap_cold, SyncOracleSpec(expect_ibd=True, expected_tip_number=0)
    )

    # Checkpoint (b): Local mining exits IBD (height 5)
    mine_blocks(node_a, 5)
    tip_a5 = node_a.client.get_tip_header()
    snap_mined = node_a.asserter.capture(include_stats=True)
    node_a.asserter.assert_inv_net_04_sync(
        snap_mined,
        SyncOracleSpec(
            expect_ibd=False,
            expected_tip_number=5,
            expected_tip_hash=tip_a5["hash"],
        ),
    )

    # Checkpoint (c): Cold Follower B syncs from A to height 5
    connect_pair(node_b, node_a)
    wait_sync_tip(node_b, 5, expected_hash=tip_a5["hash"])
    snap_b5 = node_b.asserter.capture(include_stats=True)
    node_b.asserter.assert_inv_net_04_sync(
        snap_b5,
        SyncOracleSpec(
            expect_ibd=False,
            expect_p2p_synced=True,
            expected_tip_number=5,
            expected_tip_hash=tip_a5["hash"],
        ),
    )

    # Checkpoint (d): Controlled fork (A mines +2 to 7, B mines +5 to 10) -> reorg convergence
    disconnect_pair(node_b, node_a)
    mine_blocks(node_a, 2)
    mine_blocks(node_b, 5)
    assert node_a.client.get_tip_block_number() == 7
    assert node_b.client.get_tip_block_number() == 10
    a_h7 = node_a.client.get_block_hash("0x7")
    b_h7 = node_b.client.get_block_hash("0x7")
    assert (
        a_h7 and b_h7 and a_h7 != b_h7
    ), f"Expected genuine fork at common height 7, got a_h7={a_h7!r}, b_h7={b_h7!r}"
    long_tip = node_b.client.get_tip_header()
    assert node_a.client.get_tip_header()["hash"] != long_tip["hash"]

    connect_pair(node_a, node_b)
    wait_sync_tip(node_a, 10, expected_hash=long_tip["hash"])
    a_h7_after = node_a.client.get_block_hash("0x7")
    assert (
        a_h7_after == b_h7 and a_h7_after != a_h7
    ), f"Expected height 7 block to reorg from {a_h7!r} to {b_h7!r}, got {a_h7_after!r}"
    snap_a_reorg = node_a.asserter.capture(include_stats=True)
    snap_b_reorg = node_b.asserter.capture(include_stats=True)
    node_a.asserter.assert_inv_net_04_sync(
        snap_a_reorg,
        SyncOracleSpec(
            expect_ibd=False,
            expect_p2p_synced=True,
            expected_tip_number=10,
            expected_tip_hash=long_tip["hash"],
        ),
    )
    node_b.asserter.assert_inv_net_04_sync(
        snap_b_reorg,
        SyncOracleSpec(
            expect_ibd=False,
            expected_tip_number=10,
            expected_tip_hash=long_tip["hash"],
        ),
    )
    assert snap_a_reorg.sync_state["tip_hash"] == snap_b_reorg.sync_state["tip_hash"]
