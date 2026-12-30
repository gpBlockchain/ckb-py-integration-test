# pylint: disable=too-many-lines
"""Domain 4 (FG-NET-04) Scale, 1024 Ban cleanup, 50-addr cap, 512-block & 597KB sync suite.

Covers the exact 6 atomic test points assigned to `FG-NET-04` (`4.B.4`) in
`docs/test-design/domains/net.md` and `docs/test-design/rpc/net_and_sync_control.md`:
- L1 Core (4): `NET-SC-01`, `NET-SC-02`, `NET-SC-05`, `NET-SC-06`
- L2 Full (2): `NET-SC-03`, `NET-SC-04`

Drives all scenarios strictly through black-box JSON-RPC, TOML configuration,
and real multi-node CKB processes (zero raw Tentacle frames, zero bare
`time.sleep()`, and zero hardcoded local paths).
"""

import json
from pathlib import Path
import socket
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.tx_pool_builder import (
    BlockBuildOptions,
    InputCell,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_block_from_template,
    build_sized_tx,
    build_transfer_tx,
    calc_tx_hash,
    ckb_blake2b_hex,
    discover_dev_context,
    make_output_cell_input,
    mine_block,
    mine_empty_blocks,
    mine_tx_to_state,
    occupied_capacity,
    proposal_short_id,
    serialized_size_in_block,
    wait_tx_pool_synced,
)
from framework.light_fixture import assert_jsonrpc_result, find_free_port
from framework.net_asserter import (
    CLEAR_INTERVAL_COUNTER,
    DEFAULT_TIME_QUANTILES,
    MAX_LOCAL_ADDRS,
    PEER_SYNC_KEYS,
    SyncOracleSpec,
    assert_banned_addr_schema,
    assert_banned_entry,
    assert_local_node_info,
    assert_not_banned,
    assert_peers_consistent_with_local_info,
    assert_remote_node_schema,
)
from framework.rpc import RPCClient
from framework.tx_pool_asserter import MAX_BLOCK_BYTES
from framework.util import get_project_root
from test_cases.net_v2.conftest import (
    ManagedNetNode,
    NetNodeFactory,
    NetNodeSpec,
    connect_pair,
    disconnect_pair,
    wait_peer_count,
    wait_peer_ping_rtt,
    wait_peer_present,
    wait_sync_tip,
    wait_until,
)

pytestmark = [pytest.mark.domain_net]

TWO_MIB_LIMIT = 2 * 1024 * 1024
BAN_REASON_64K_BYTES = 64 * 1024
TIME_TRACE_PHASE_A_HIST_BLOCKS = 20
TIME_TRACE_PHASE_B_HIST_BLOCKS = 520
HISTORICAL_AGE_MS = 48 * 3600 * 1000
SINGLE_LARGE_TX_TARGET = 590_000
MULTI_TX_COUNT = 20
MULTI_TX_UNIT_TARGET = 29_700
ALWAYS_SUCCESS_PATH = (
    Path(get_project_root()) / "source" / "contract" / "always_success"
)

_ISOLATED_NET_OVERRIDES: Dict[str, Any] = {
    "ckb_network_connect_outbound_interval_secs": 0,
    "ckb_network_discovery_local_address": False,
}


def _spawn_isolated_node(
    factory: NetNodeFactory,
    name: str,
    *,
    premine_blocks: int = 0,
    extra_overrides: Optional[Dict[str, Any]] = None,
    p2p_port: Optional[int] = None,
) -> ManagedNetNode:
    """Launch an isolated Domain 4 node with auto-dialing & local discovery disabled."""
    overrides = {**_ISOLATED_NET_OVERRIDES, **(extra_overrides or {})}
    return factory.create(
        NetNodeSpec(
            name=name,
            premine_blocks=premine_blocks,
            p2p_port=p2p_port,
            ckb_config_overrides=overrides,
        )
    )


def _send_http_batch(
    client: RPCClient, requests_list: Sequence[Dict[str, Any]], timeout: float = 30.0
) -> List[Dict[str, Any]]:
    """Send a JSON-RPC batch over HTTP and assert HTTP 200 with ordered responses."""
    resp = client.call_raw(list(requests_list), timeout=timeout)
    assert resp.status_code == 200, (
        f"Expected HTTP 200 for batch of {len(requests_list)}, "
        f"got {resp.status_code}: {resp.text[:200]}"
    )
    items = resp.json()
    assert isinstance(items, list) and len(items) == len(requests_list), (
        "Unexpected batch response length: "
        f"{len(items) if isinstance(items, list) else items!r}"
    )
    return items


def _batch_insert_bans(
    client: RPCClient, addresses: Sequence[str], reason_prefix: str
) -> None:
    """Insert `addresses` into `ban_list` in chunked JSON-RPC batches."""
    chunk_size = 100
    for start in range(0, len(addresses), chunk_size):
        chunk = addresses[start : start + chunk_size]
        batch = [
            {
                "id": start + idx + 1,
                "jsonrpc": "2.0",
                "method": "set_ban",
                "params": [
                    addr,
                    "insert",
                    "0x36ee80",
                    False,
                    f"{reason_prefix}-{start + idx}",
                ],
            }
            for idx, addr in enumerate(chunk)
        ]
        results = _send_http_batch(client, batch)
        for item in results:
            assert assert_jsonrpc_result(item) is None


def _tcp_rpc_send_raw(
    port: int, payload: bytes, timeout: float = 15.0
) -> Optional[str]:
    """Send a newline-delimited JSON-RPC frame over TCP; return None on peer close."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(payload + b"\n")
            chunks: List[bytes] = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
            raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
            return raw or None
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        return None


def _tcp_rpc_json(port: int, obj: Any, timeout: float = 15.0) -> Any:
    """Send a JSON-RPC object over TCP and decode the response JSON."""
    raw = _tcp_rpc_send_raw(
        port, json.dumps(obj, separators=(",", ":")).encode("utf-8"), timeout=timeout
    )
    assert raw is not None, "Expected TCP JSON-RPC response, got EOF/disconnect"
    return json.loads(raw)


def _wait_tcp_rpc_ready(port: int, timeout: float = 10.0) -> None:
    """Wait until the node's TCP JSON-RPC listener accepts connections and replies."""

    def _probe() -> bool:
        try:
            resp = _tcp_rpc_json(
                port,
                {"id": 1, "jsonrpc": "2.0", "method": "local_node_info", "params": []},
                timeout=1.0,
            )
            return isinstance(resp, dict) and "result" in resp
        except (OSError, AssertionError, json.JSONDecodeError):
            return False

    wait_until(_probe, timeout=timeout, interval=0.05, desc=f"TCP RPC ready :{port}")


def _wait_node_signal_handler_ready(
    node: ManagedNetNode, timeout: float = 10.0
) -> None:
    """Wait until CKB logs `CKB service started` (signal handler registered for graceful drop)."""
    log_path = node.ckb_dir / "node.log"
    wait_until(
        lambda: log_path.is_file()
        and "CKB service started"
        in log_path.read_text(encoding="utf-8", errors="ignore"),
        timeout=timeout,
        interval=0.05,
        desc="CKB service started log marker",
    )


def _build_utf8_reason(exact_byte_len: int) -> str:
    """Build a deterministic multi-byte UTF-8 reason string of exact byte length."""
    seed = "封禁尺度测试-ban-scale-"
    seed_bytes = seed.encode("utf-8")
    repeats, rem = divmod(exact_byte_len, len(seed_bytes))
    reason = seed * repeats + ("x" * rem)
    assert len(reason.encode("utf-8")) == exact_byte_len
    return reason


def _mine_historical_blocks(client: RPCClient, count: int, start_ts_ms: int) -> int:
    """Mine `count` empty blocks with historical timestamps (>24h ago) deterministically."""
    expected_tip = int(
        assert_jsonrpc_result(client.call_full("get_tip_block_number", [])), 16
    )
    for idx in range(count):
        target_height = expected_tip + 1
        tpl = wait_until(
            lambda h=target_height: _fetch_template_at_height(client, h),
            timeout=10.0,
            interval=0.01,
            desc=f"template for height #{target_height}",
        )
        assert isinstance(tpl, dict)
        blk = build_block_from_template(
            tpl,
            BlockBuildOptions(
                include_transactions=False,
                include_proposals=False,
                timestamp_ms=start_ts_ms + idx * 1000,
            ),
        )
        assert_jsonrpc_result(client.call_full("submit_block", [tpl["work_id"], blk]))
        expected_tip = target_height
    wait_until(
        lambda: int(
            assert_jsonrpc_result(client.call_full("get_tip_block_number", [])), 16
        )
        >= expected_tip,
        timeout=15.0,
        interval=0.02,
        desc=f"historical tip #{expected_tip}",
    )
    return expected_tip


def _fetch_template_at_height(
    client: RPCClient, target_height: int
) -> Optional[Dict[str, Any]]:
    tpl = assert_jsonrpc_result(client.call_full("get_block_template", []))
    if isinstance(tpl, dict) and int(tpl["number"], 16) == target_height:
        return tpl
    return None


def _calc_block_bytes(block: Dict[str, Any]) -> int:
    """Compute exact Molecule serialized byte length of a `submit_block` payload."""
    tx_sizes = [serialized_size_in_block(tx) - 4 for tx in block["transactions"]]
    tx_table_size = 4 + 4 * len(tx_sizes) + sum(tx_sizes)
    proposals_size = 4 + 10 * len(block["proposals"])
    ext_hex = block.get("extension")
    if ext_hex is None:
        return 4 + 4 * 4 + 208 + 4 + tx_table_size + proposals_size
    ext_len = len(bytes.fromhex(ext_hex[2:]))
    return 4 + 4 * 5 + 208 + 4 + tx_table_size + proposals_size + (4 + ext_len)


def _deploy_always_success_and_split(
    client: RPCClient, cell_count: int, per_cell_ckb: int
) -> Tuple[Dict[str, Any], Dict[str, str], List[InputCell]]:
    """Deploy `always_success` on dev chain and mint `cell_count` funded UTXOs."""
    dev_ctx = discover_dev_context(client)
    as_bytes = ALWAYS_SUCCESS_PATH.read_bytes()
    secp_lock = dev_ctx.account1_cell.lock
    as_cap = (
        occupied_capacity({"lock": secp_lock, "type": None}, as_bytes)
        + 10 * SHANNON_PER_CKB
    )
    per_cell_cap = per_cell_ckb * SHANNON_PER_CKB
    as_lock = {
        "code_hash": ckb_blake2b_hex(as_bytes),
        "hash_type": "data2",
        "args": "0x",
    }
    rem_cap = (
        dev_ctx.account1_cell.capacity - as_cap - cell_count * per_cell_cap - 500_000
    )
    assert rem_cap >= 100 * SHANNON_PER_CKB, "Insufficient genesis balance for split"

    outputs = [
        OutputSpec(as_cap, secp_lock, data="0x" + as_bytes.hex()),
        *[OutputSpec(per_cell_cap, as_lock) for _ in range(cell_count)],
        OutputSpec(rem_cap, secp_lock),
    ]
    deploy_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            outputs=outputs,
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
            sign=True,
        )
    )
    deploy_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [deploy_tx, "passthrough"])
    )
    mine_tx_to_state(client, deploy_hash, "committed")
    as_dep = {
        "out_point": {"tx_hash": deploy_hash, "index": "0x0"},
        "dep_type": "code",
    }
    funded_cells = [
        make_output_cell_input(deploy_tx, idx) for idx in range(1, cell_count + 1)
    ]
    return as_dep, as_lock, funded_cells


def _submit_txs_bypassing_pool(
    client: RPCClient, txs: Sequence[Dict[str, Any]]
) -> Tuple[str, Dict[str, Any]]:
    """Propose `txs`, mine 1 gap block, and commit via `submit_block`."""
    short_ids = [proposal_short_id(calc_tx_hash(tx_item)) for tx_item in txs]
    mine_block(
        client,
        options=BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=short_ids,
        ),
    )
    mine_empty_blocks(client, 1)
    opts = BlockBuildOptions(
        include_transactions=False,
        include_proposals=False,
        extra_transactions=list(txs),
    )
    template = client.get_block_template()
    mod_tpl = {
        **template,
        "transactions": [
            {
                "data": tx_item,
                "hash": calc_tx_hash(tx_item),
                "cycles": "0x0",
                "depends": None,
                "required": False,
            }
            for tx_item in txs
        ],
    }
    mod_tpl["dao"] = assert_jsonrpc_result(
        client.call_full("calculate_dao_field", [mod_tpl])
    )
    block = build_block_from_template(mod_tpl, opts)
    block_hash = assert_jsonrpc_result(
        client.call_full("submit_block", [template["work_id"], block])
    )
    target_num = int(template["number"], 16)
    wait_until(
        lambda: client.get_tip_block_number() >= target_num
        and wait_tx_pool_synced(client, timeout=20.0) >= target_num,
        timeout=25.0,
        interval=0.05,
        desc=f"bypass full block #{target_num} commit",
    )
    return block_hash, block


def _wait_peer_sync_converged(
    node: ManagedNetNode,
    peer_id: str,
    expected_height: int,
    expected_hash: str,
    timeout: float = 25.0,
) -> Dict[str, Any]:
    """Wait until `get_peers()` sync_state for `peer_id` converges on `expected_hash`."""
    expected_hex = hex(expected_height)

    def _ready() -> Optional[Dict[str, Any]]:
        for peer in node.client.get_peers():
            if peer["node_id"] != peer_id:
                continue
            p_sync = peer["sync_state"]
            if p_sync is None:
                continue
            aligned_headers = (
                p_sync["best_known_header_hash"] == expected_hash
                and p_sync["best_known_header_number"] == expected_hex
                and p_sync["last_common_header_hash"] == expected_hash
                and p_sync["last_common_header_number"] == expected_hex
            )
            if aligned_headers and int(p_sync["inflight_count"], 16) == 0:
                return p_sync
        return None

    matched = wait_until(
        _ready,
        timeout=timeout,
        interval=0.05,
        desc=f"peer {peer_id} sync_state converged at #{expected_height}",
    )
    assert isinstance(matched, dict)
    return matched


# ---------------------------------------------------------------------------
# NET-SC-01 (L1): BanList 1024 auto-expiration cleanup threshold
# ---------------------------------------------------------------------------


# TEST-MAP: NET-SC-01
@pytest.mark.l1_core
@pytest.mark.atomic_ids("NET-SC-01")
def test_net_sc_01_ban_list_1024_auto_expire_cleanup(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """1 expired + 1023 valid bans trigger `clear_expires()` at the exact 1024th insert."""
    node = _spawn_isolated_node(net_custom_node_factory, "net_sc_01_ban1024")
    client = node.client
    assert assert_jsonrpc_result(client.call_full("clear_banned_addresses", [])) is None
    assert client.get_banned_addresses() == []

    expired_ip = "192.0.2.1"
    assert (
        assert_jsonrpc_result(
            client.call_full(
                "set_ban", [expired_ip, "insert", "0x0", True, "expired-1"]
            )
        )
        is None
    )
    initial_banned = client.get_banned_addresses()
    assert len(initial_banned) == 1
    expired_entry = assert_banned_entry(
        initial_banned, expired_ip, expected_reason="expired-1"
    )
    assert expired_entry["ban_until"] == expired_entry["created_at"]

    # Insert 1022 distinct non-expired entries -> insert_count reaches 1023 (< 1024).
    pre_trigger_count = CLEAR_INTERVAL_COUNTER - 2
    valid_ips_1022 = [
        f"10.0.{idx // 256}.{idx % 256}" for idx in range(pre_trigger_count)
    ]
    _batch_insert_bans(client, valid_ips_1022, "valid")

    banned_at_1023 = client.get_banned_addresses()
    assert len(banned_at_1023) == CLEAR_INTERVAL_COUNTER - 1
    assert_banned_entry(banned_at_1023, expired_ip, expected_reason="expired-1")

    # Ensure wall clock strictly exceeds expired_entry.ban_until before 1024th ban().
    expired_until_ms = int(expired_entry["ban_until"], 16)
    wait_until(
        lambda: int(time.time() * 1000) > expired_until_ms,
        timeout=2.0,
        interval=0.01,
        desc="wall clock past expired ban_until",
    )

    # The 1024th ban() call hits `insert_count % 1024 == 0` -> `clear_expires()`.
    trigger_ip = f"10.0.{pre_trigger_count // 256}.{pre_trigger_count % 256}"
    assert (
        assert_jsonrpc_result(
            client.call_full(
                "set_ban", [trigger_ip, "insert", "0x36ee80", False, "trigger-1024"]
            )
        )
        is None
    )

    banned_at_1024 = client.get_banned_addresses()
    assert len(banned_at_1024) == CLEAR_INTERVAL_COUNTER - 1
    assert_not_banned(banned_at_1024, expired_ip)
    assert_banned_entry(banned_at_1024, trigger_ip, expected_reason="trigger-1024")
    expected_cidrs = {f"{ip}/32" for ip in valid_ips_1022} | {f"{trigger_ip}/32"}
    actual_cidrs = {entry["address"] for entry in banned_at_1024}
    assert actual_cidrs == expected_cidrs

    # clear_banned_addresses() empties the table and resets insert_count to 0.
    assert assert_jsonrpc_result(client.call_full("clear_banned_addresses", [])) is None
    assert client.get_banned_addresses() == []

    # Post-clear expired entry remains visible (insert_count == 1, not 1024).
    post_clear_ip = "192.0.2.2"
    assert (
        assert_jsonrpc_result(
            client.call_full(
                "set_ban", [post_clear_ip, "insert", "0x0", True, "post-reset"]
            )
        )
        is None
    )
    assert_banned_entry(
        client.get_banned_addresses(), post_clear_ip, expected_reason="post-reset"
    )
    assert assert_jsonrpc_result(client.call_full("clear_banned_addresses", [])) is None
    assert client.get_banned_addresses() == []


# ---------------------------------------------------------------------------
# NET-SC-02 (L1): local_node_info.addresses MAX_ADDRS = 50 truncation limit
# ---------------------------------------------------------------------------


# TEST-MAP: NET-SC-02
@pytest.mark.l1_core
@pytest.mark.atomic_ids("NET-SC-02")
def test_net_sc_02_local_node_info_addresses_max_50_truncation(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """2 listened + 60 routable public_addresses truncate to 50 while keeping listened addrs."""
    listen_port_1 = find_free_port("127.0.0.1")
    listen_port_2 = find_free_port("127.0.0.1")
    while listen_port_2 == listen_port_1:
        listen_port_2 = find_free_port("127.0.0.1")

    listen_addrs = [
        f"/ip4/127.0.0.1/tcp/{listen_port_1}",
        f"/ip4/127.0.0.1/tcp/{listen_port_2}",
    ]
    # Use globally routable unicast IPv4 (RFC 5737 doc ranges are filtered by is_reachable()).
    public_addrs = [f"/ip4/93.184.216.{idx}/tcp/8115" for idx in range(1, 61)]

    node = _spawn_isolated_node(
        net_custom_node_factory,
        "net_sc_02_max50",
        p2p_port=listen_port_1,
        extra_overrides={
            "ckb_network_listen_addresses": listen_addrs,
            "ckb_network_public_addresses": public_addrs,
            "ckb_network_reuse_tcp_with_ws": False,
        },
    )
    info = node.client.local_node_info()
    assert_local_node_info(
        info, expected_active=True, expected_connections=0, check_score_one=True
    )

    node_id = info["node_id"]
    returned_addrs = [entry["address"] for entry in info["addresses"]]
    assert len(returned_addrs) == MAX_LOCAL_ADDRS, (
        f"Expected exact truncation to MAX_LOCAL_ADDRS ({MAX_LOCAL_ADDRS}), "
        f"got {len(returned_addrs)}"
    )
    assert len(set(returned_addrs)) == MAX_LOCAL_ADDRS

    returned_bases = {addr.split("/p2p/", 1)[0] for addr in returned_addrs}
    expected_listened_bases = set(listen_addrs)
    assert expected_listened_bases.issubset(returned_bases), (
        "Local listened addresses must all be preserved: "
        f"missing={expected_listened_bases - returned_bases}"
    )

    expected_public_full = {f"{addr}/p2p/{node_id}" for addr in public_addrs}
    public_returned = [
        addr
        for addr in returned_addrs
        if addr.split("/p2p/", 1)[0] not in expected_listened_bases
    ]
    assert len(public_returned) == MAX_LOCAL_ADDRS - len(listen_addrs)
    assert set(public_returned).issubset(expected_public_full)


# ---------------------------------------------------------------------------
# NET-SC-03 (L2): 1 hub + 6 neighbors mixed topology & CIDR batch disconnect
# ---------------------------------------------------------------------------


def _connect_hub_and_neighbors(
    hub: ManagedNetNode, neighbors: Sequence[ManagedNetNode]
) -> None:
    """Connect 3 outbound edges (hub -> n[0..2]) and 3 inbound edges (n[3..5] -> hub)."""
    for neighbor in neighbors[:3]:
        connect_pair(hub, neighbor, timeout=20.0)
    for neighbor in neighbors[3:]:
        connect_pair(neighbor, hub, timeout=20.0)


def _wait_hub_neighbors_identified(
    hub: ManagedNetNode, neighbors: Sequence[ManagedNetNode], timeout: float = 15.0
) -> List[Dict[str, Any]]:
    """Wait until Identify finishes on both sides of every hub-neighbor edge.

    `connect_pair` / `wait_peer_count` return once peers appear in `get_peers()`,
    which can be before Identify finishes; until then the peer version is
    "unknown", and the steady-state checks reject that.
    """
    hub_id = hub.client.local_node_info()["node_id"]
    neighbor_ids = [
        neighbor.client.local_node_info()["node_id"] for neighbor in neighbors
    ]

    def _sees_identified(node: ManagedNetNode, peer_id: str) -> bool:
        return any(
            peer.get("node_id") == peer_id and peer.get("version") != "unknown"
            for peer in node.client.get_peers()
        )

    def _all_identified() -> Optional[List[Dict[str, Any]]]:
        hub_peers = hub.client.get_peers()
        identified = {
            peer.get("node_id")
            for peer in hub_peers
            if peer.get("version") != "unknown"
        }
        if len(hub_peers) != len(neighbor_ids) or not set(neighbor_ids).issubset(
            identified
        ):
            return None
        if not all(_sees_identified(neighbor, hub_id) for neighbor in neighbors):
            return None
        return hub_peers

    matched = wait_until(
        _all_identified,
        timeout=timeout,
        desc="hub and neighbors identified (version != unknown) on both sides",
    )
    assert isinstance(matched, list)
    return matched


# TEST-MAP: NET-SC-03
@pytest.mark.l2_full
@pytest.mark.atomic_ids("NET-SC-03")
def test_net_sc_03_hub_and_six_neighbors_cidr_batch_disconnect(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """1 hub + 6 mixed-direction neighbors: ping all 6, CIDR ban drops all 6, clear recovers."""
    # Premine 1 block on hub & neighbors so all nodes exit IBD and never prune
    # outbound connections with `outbound in ibd` during mixed-direction peering.
    hub = _spawn_isolated_node(
        net_custom_node_factory,
        "net_sc_03_hub",
        premine_blocks=1,
        extra_overrides={
            "ckb_network_max_peers": 32,
            "ckb_network_max_outbound_peers": 8,
        },
    )
    neighbors = net_custom_node_factory.create_cluster(
        [
            NetNodeSpec(
                name=f"net_sc_03_nb_{idx}",
                premine_blocks=1,
                ckb_config_overrides=_ISOLATED_NET_OVERRIDES,
            )
            for idx in range(6)
        ]
    )

    _connect_hub_and_neighbors(hub, neighbors)
    wait_peer_count(hub, 6, timeout=20.0)
    hub_peers = _wait_hub_neighbors_identified(hub, neighbors)
    hub_snap = hub.asserter.capture(include_stats=False)
    assert hub_snap.local_info["connections"] == "0x6"
    assert_peers_consistent_with_local_info(hub_snap.local_info, hub_peers)

    outbound_cnt = sum(1 for peer in hub_peers if peer["is_outbound"])
    inbound_cnt = sum(1 for peer in hub_peers if not peer["is_outbound"])
    assert outbound_cnt == 3 and inbound_cnt == 3

    neighbor_ids = [
        neighbor.client.local_node_info()["node_id"] for neighbor in neighbors
    ]
    for idx, neighbor in enumerate(neighbors):
        nb_snap = neighbor.asserter.capture(include_stats=False)
        if idx < 3:
            hub.asserter.assert_inv_net_01_pair(hub_snap, nb_snap)
        else:
            neighbor.asserter.assert_inv_net_01_pair(nb_snap, hub_snap)

    # Single ping_peers() refreshes last_ping_duration for all 6 neighbors.
    assert assert_jsonrpc_result(hub.client.call_full("ping_peers", [])) is None
    for peer_id in neighbor_ids:
        rtt_ms = wait_peer_ping_rtt(hub, peer_id, timeout=15.0)
        assert 0 <= rtt_ms < 5_000, f"Unexpected loopback RTT {rtt_ms}ms for {peer_id}"

    # Single CIDR ban disconnects all 6 neighbors simultaneously.
    assert (
        assert_jsonrpc_result(
            hub.client.call_full(
                "set_ban",
                ["127.0.0.0/24", "insert", "0x36ee80", False, "cidr-drop-6"],
            )
        )
        is None
    )
    assert wait_peer_count(hub, 0, timeout=15.0) == []
    assert hub.client.local_node_info()["connections"] == "0x0"
    for neighbor in neighbors:
        assert wait_peer_count(neighbor, 0, timeout=15.0) == []
    assert_banned_entry(
        hub.client.get_banned_addresses(),
        "127.0.0.0/24",
        expected_reason="cidr-drop-6",
    )

    # Clear ban list and verify full 6-neighbor recovery.
    assert (
        assert_jsonrpc_result(hub.client.call_full("clear_banned_addresses", []))
        is None
    )
    assert hub.client.get_banned_addresses() == []

    _connect_hub_and_neighbors(hub, neighbors)
    wait_peer_count(hub, 6, timeout=20.0)
    recovered_peers = _wait_hub_neighbors_identified(hub, neighbors)
    assert_peers_consistent_with_local_info(
        hub.client.local_node_info(), recovered_peers
    )
    assert {peer["node_id"] for peer in recovered_peers} == set(neighbor_ids)


# ---------------------------------------------------------------------------
# NET-SC-04 (L2): sync_state TIME_TRACE_SIZE = 512 TimeAnalyzer EMA update
# ---------------------------------------------------------------------------


# TEST-MAP: NET-SC-04
@pytest.mark.l2_full
@pytest.mark.atomic_ids("NET-SC-04")
def test_net_sc_04_sync_state_512_block_time_analyzer_quantiles(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """`<512` IBD blocks keep default `1000/1250/1500`; `>=513` IBD blocks trigger EMA update."""
    # TimeAnalyzer runs while `InflightBlocks.adjustment == true` (IBD download).
    # Mining historical blocks (>24h old) + 1 current-time tip block lets Source serve
    # blocks cleanly (non-IBD) while Follower stays in IBD through all historical blocks.
    base_ts_ms = int(time.time() * 1000) - HISTORICAL_AGE_MS

    # Phase A (< 512 IBD blocks): 20 historical + 1 current block -> defaults preserved.
    src_small = _spawn_isolated_node(net_custom_node_factory, "net_sc_04_src_a")
    flw_small = _spawn_isolated_node(net_custom_node_factory, "net_sc_04_flw_a")
    _mine_historical_blocks(
        src_small.client, TIME_TRACE_PHASE_A_HIST_BLOCKS, base_ts_ms
    )
    hash_a = assert_jsonrpc_result(src_small.client.call_full("generate_block", []))
    height_a = TIME_TRACE_PHASE_A_HIST_BLOCKS + 1

    connect_pair(flw_small, src_small, timeout=15.0)
    wait_sync_tip(flw_small, height_a, expected_hash=hash_a, timeout=20.0)
    snap_a = flw_small.asserter.capture(include_stats=True)
    flw_small.asserter.assert_inv_net_04_sync(
        snap_a,
        SyncOracleSpec(
            expect_ibd=False,
            expect_p2p_synced=True,
            expect_default_quantiles=True,
            expected_tip_number=height_a,
            expected_tip_hash=hash_a,
        ),
    )

    # Phase B (>= 513 IBD blocks): 520 historical + 1 current block -> EMA quantiles drop.
    src_large = _spawn_isolated_node(net_custom_node_factory, "net_sc_04_src_b")
    flw_large = _spawn_isolated_node(net_custom_node_factory, "net_sc_04_flw_b")
    _mine_historical_blocks(
        src_large.client, TIME_TRACE_PHASE_B_HIST_BLOCKS, base_ts_ms
    )
    hash_b = assert_jsonrpc_result(src_large.client.call_full("generate_block", []))
    height_b = TIME_TRACE_PHASE_B_HIST_BLOCKS + 1

    connect_pair(flw_large, src_large, timeout=15.0)
    wait_sync_tip(flw_large, height_b, expected_hash=hash_b, timeout=60.0)
    src_large_id = src_large.client.local_node_info()["node_id"]
    _wait_peer_sync_converged(flw_large, src_large_id, height_b, hash_b, timeout=30.0)

    snap_b = flw_large.asserter.capture(include_stats=True)
    flw_large.asserter.assert_inv_net_04_sync(
        snap_b,
        SyncOracleSpec(
            expect_ibd=False,
            expect_p2p_synced=True,
            expect_default_quantiles=False,
            expected_tip_number=height_b,
            expected_tip_hash=hash_b,
        ),
    )
    quantiles_b = (
        int(snap_b.sync_state["fast_time"], 16),
        int(snap_b.sync_state["normal_time"], 16),
        int(snap_b.sync_state["low_time"], 16),
    )
    assert quantiles_b != DEFAULT_TIME_QUANTILES, (
        f"Expected TimeAnalyzer EMA update after syncing {height_b} blocks, "
        f"still got defaults {quantiles_b}"
    )
    assert quantiles_b[0] <= quantiles_b[1] <= quantiles_b[2]
    assert quantiles_b[0] < DEFAULT_TIME_QUANTILES[0]
    assert quantiles_b[1] < DEFAULT_TIME_QUANTILES[1]
    assert quantiles_b[2] < DEFAULT_TIME_QUANTILES[2]


# ---------------------------------------------------------------------------
# NET-SC-05 (L1): 64KB UTF-8 ban reason persistence & 2 MiB HTTP/TCP limits
# ---------------------------------------------------------------------------


def _assert_oversized_batch_rejected_http_and_tcp(
    client: RPCClient, tcp_port: int
) -> None:
    """Send a >2 MiB `set_ban` batch via HTTP and TCP; verify 413, close, and health."""
    big_reason = "b" * 64_000
    oversize_batch = [
        {
            "id": idx + 1,
            "jsonrpc": "2.0",
            "method": "set_ban",
            "params": [
                f"198.51.100.{idx + 1}",
                "insert",
                "0x36ee80",
                False,
                big_reason,
            ],
        }
        for idx in range(36)
    ]
    oversize_payload = json.dumps(oversize_batch, separators=(",", ":")).encode("utf-8")
    assert len(oversize_payload) > TWO_MIB_LIMIT

    http_resp = client.call_raw(oversize_payload, timeout=15)
    assert http_resp.status_code == 413, (
        f"Expected HTTP 413 Payload Too Large for {len(oversize_payload)}B batch, "
        f"got {http_resp.status_code}: {http_resp.text[:200]}"
    )

    tcp_resp = _tcp_rpc_send_raw(tcp_port, oversize_payload, timeout=15)
    assert tcp_resp is None, (
        f"Expected TCP LinesCodec disconnect for {len(oversize_payload)}B batch, "
        f"got {tcp_resp!r}"
    )

    # Node remains completely healthy on both HTTP and TCP with zero partial writes.
    assert client.get_banned_addresses() == []
    http_info = client.local_node_info()
    assert_local_node_info(http_info, expected_active=True, expected_connections=0)
    tcp_probe = _tcp_rpc_json(
        tcp_port,
        {"id": 99, "jsonrpc": "2.0", "method": "local_node_info", "params": []},
    )
    assert assert_jsonrpc_result(tcp_probe) == http_info


# TEST-MAP: NET-SC-05
@pytest.mark.l1_core
@pytest.mark.atomic_ids("NET-SC-05")
def test_net_sc_05_large_64kb_ban_reason_and_2mib_rpc_limits(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """64KB UTF-8 `set_ban` reason persists across restart; >2 MiB batch hits HTTP 413/TCP close."""
    tcp_port = find_free_port("127.0.0.1")
    node = _spawn_isolated_node(
        net_custom_node_factory,
        "net_sc_05_payload",
        extra_overrides={"ckb_tcp_listen_address": f"127.0.0.1:{tcp_port}"},
    )
    client = node.client
    _wait_tcp_rpc_ready(tcp_port)
    _wait_node_signal_handler_ready(node)

    # Part (a): 64 KiB UTF-8 reason write, readback, and graceful restart persistence.
    reason_64k = _build_utf8_reason(BAN_REASON_64K_BYTES)
    target_ip = "198.51.100.55"
    assert (
        assert_jsonrpc_result(
            client.call_full(
                "set_ban", [target_ip, "insert", "0x36ee80", False, reason_64k]
            )
        )
        is None
    )
    entry_before = assert_banned_entry(
        client.get_banned_addresses(), target_ip, expected_reason=reason_64k
    )
    assert len(entry_before["ban_reason"].encode("utf-8")) == BAN_REASON_64K_BYTES

    node.graceful_restart()
    _wait_tcp_rpc_ready(tcp_port)

    ban_db_path = node.ckb_dir / "data" / "network" / "peer_store" / "ban_list.db"
    assert ban_db_path.is_file(), f"Expected persisted ban_list.db at {ban_db_path}"

    entry_after = assert_banned_entry(
        client.get_banned_addresses(), target_ip, expected_reason=reason_64k
    )
    assert_banned_addr_schema(entry_after)
    assert entry_after == entry_before

    assert assert_jsonrpc_result(client.call_full("clear_banned_addresses", [])) is None
    assert client.get_banned_addresses() == []

    # Part (b): Single Batch > 2 MiB hits HTTP 413 & TCP LinesCodec disconnect cleanly.
    _assert_oversized_batch_rejected_http_and_tcp(client, tcp_port)


# ---------------------------------------------------------------------------
# NET-SC-06 (L1): Full ~597KB block cross-node P2P sync reconciliation
# ---------------------------------------------------------------------------


def _assert_full_block_p2p_reconciled(
    source: ManagedNetNode,
    follower: ManagedNetNode,
    block_hash: str,
    expected_tx_count: int,
) -> int:
    """Wait for follower P2P convergence on a full block and reconcile both sides."""
    target_height = int(source.client.get_header(block_hash)["number"], 16)
    wait_sync_tip(follower, target_height, expected_hash=block_hash, timeout=30.0)

    source_id = source.client.local_node_info()["node_id"]
    follower_id = follower.client.local_node_info()["node_id"]
    _wait_peer_sync_converged(follower, source_id, target_height, block_hash)

    src_peer = wait_peer_present(source, follower_id, timeout=15.0)
    assert_remote_node_schema(src_peer)
    assert src_peer["sync_state"] is not None
    assert set(src_peer["sync_state"].keys()) == PEER_SYNC_KEYS
    assert int(src_peer["sync_state"]["inflight_count"], 16) == 0

    flw_snap = follower.asserter.capture(include_stats=True)
    follower.asserter.assert_inv_net_04_sync(
        flw_snap,
        SyncOracleSpec(
            expect_ibd=False,
            expect_p2p_synced=True,
            expected_tip_number=target_height,
            expected_tip_hash=block_hash,
        ),
    )
    src_snap = source.asserter.capture(include_stats=True)
    source.asserter.assert_inv_net_04_sync(
        src_snap,
        SyncOracleSpec(
            expect_ibd=False,
            expect_p2p_synced=False,
            expected_tip_number=target_height,
            expected_tip_hash=block_hash,
        ),
    )

    src_raw_hex = source.client.get_block(block_hash, "0x0")
    flw_raw_hex = follower.client.get_block(block_hash, "0x0")
    assert isinstance(src_raw_hex, str) and src_raw_hex == flw_raw_hex
    flw_block = follower.client.get_block(block_hash, "0x2")
    assert len(flw_block["transactions"]) == expected_tx_count
    return len(bytes.fromhex(src_raw_hex[2:]))


# TEST-MAP: NET-SC-06
@pytest.mark.l1_core
@pytest.mark.atomic_ids("NET-SC-06")
def test_net_sc_06_full_597kb_block_p2p_sync_reconciliation(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """Single-tx (~590KB) & multi-tx (~595KB) full blocks sync cleanly over P2P."""
    source = _spawn_isolated_node(net_custom_node_factory, "net_sc_06_src")
    follower = _spawn_isolated_node(net_custom_node_factory, "net_sc_06_flw")
    as_dep, _, cells = _deploy_always_success_and_split(
        source.client, cell_count=MULTI_TX_COUNT + 1, per_cell_ckb=1_000_000
    )

    # Full Block 1: single ~590KB tx via live P2P relay while connected.
    connect_pair(follower, source, timeout=15.0)
    big_tx = build_sized_tx(
        TxBuildParams(
            inputs=[cells[0]],
            fee=700_000,
            cell_deps=[as_dep],
            sign=False,
        ),
        SINGLE_LARGE_TX_TARGET,
        pad_via="outputs_data",
    )
    assert serialized_size_in_block(big_tx) == SINGLE_LARGE_TX_TARGET

    single_blk_hash, single_built = _submit_txs_bypassing_pool(source.client, [big_tx])
    single_est_bytes = _calc_block_bytes(single_built)
    assert SINGLE_LARGE_TX_TARGET < single_est_bytes <= MAX_BLOCK_BYTES
    single_mol_bytes = _assert_full_block_p2p_reconciled(
        source, follower, single_blk_hash, expected_tx_count=2
    )
    assert 550_000 < single_mol_bytes <= MAX_BLOCK_BYTES

    # Full Block 2: 20-tx ~595KB full block synced via P2P catch-up after reconnect.
    disconnect_pair(follower, source, timeout=15.0)
    multi_txs = [
        build_sized_tx(
            TxBuildParams(
                inputs=[cells[idx + 1]],
                fee=50_000,
                cell_deps=[as_dep],
                sign=False,
            ),
            MULTI_TX_UNIT_TARGET,
            pad_via="outputs_data",
        )
        for idx in range(MULTI_TX_COUNT)
    ]
    multi_blk_hash, multi_built = _submit_txs_bypassing_pool(source.client, multi_txs)
    multi_est_bytes = _calc_block_bytes(multi_built)
    assert 590_000 < multi_est_bytes <= MAX_BLOCK_BYTES

    connect_pair(follower, source, timeout=15.0)
    multi_mol_bytes = _assert_full_block_p2p_reconciled(
        source, follower, multi_blk_hash, expected_tx_count=MULTI_TX_COUNT + 1
    )
    assert 590_000 < multi_mol_bytes <= MAX_BLOCK_BYTES
