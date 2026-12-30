# pylint: disable=too-many-lines
"""Domain 4 (FG-NET-05) `[network]` quota, whitelist, BlockRelayOnly, discovery,
heartbeat, and bootnode mode suite.

Covers the exact 9 atomic test points assigned to `FG-NET-05` (`4.B.5`) in
`docs/test-design/domains/net.md` and `docs/test-design/rpc/net_and_sync_control.md`:
- L1 Core (5): `NET-OUT-30`, `NET-ST-09`, `NET-CFG-03`, `NET-CFG-04`, `NET-CFG-05`
- L2 Full (4): `NET-CFG-08`, `NET-CFG-09`, `NET-CFG-10`, `NET-CFG-12`

Locks known CKB upstream behaviors (`FIND-NET-04`, `FIND-NET-08`), verifies
cross-RPC invariants `INV-NET-01`, `INV-NET-02`, `INV-NET-04`, and `INV-NET-05`
via `framework.net_asserter`, uses dynamic free ports, zero bare `time.sleep()`,
and leak-free multi-node cleanup.
"""

from contextlib import ExitStack
import json
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest

from framework.light_fixture import assert_jsonrpc_result
from framework.net_asserter import (
    DISCOVERY_PROTOCOL_ID,
    IDENTIFY_PROTOCOL_ID,
    MAX_OUTBOUND_BLOCK_RELAY,
    RELAY3_PROTOCOL_ID,
    SYNC_PROTOCOL_ID,
    QuotaSpec,
    SyncOracleSpec,
    assert_banned_entry,
    assert_hex_uint,
    assert_local_node_info,
    assert_peers_consistent_with_local_info,
    assert_remote_node_schema,
    select_dialable_p2p_address,
)
from test_cases.net_v2.conftest import (
    ManagedNetNode,
    NetNodeFactory,
    NetNodeSpec,
    connect_pair,
    disconnect_pair,
    wait_peer_absent,
    wait_peer_count,
    wait_peer_ping_rtt,
    wait_peer_present,
    wait_sync_tip,
    wait_until,
)

pytestmark = [pytest.mark.domain_net]

_EXIT_SIGNAL_READY_MARKER = "Waiting exit signal..."


def _isolated_net_overrides(**extra: Any) -> Dict[str, Any]:
    """Build deterministic `[network]` overrides with background auto-dial off."""
    overrides: Dict[str, Any] = {
        "ckb_network_connect_outbound_interval_secs": 0,
        "ckb_network_discovery_local_address": False,
        "ckb_logger_filter": "info,ckb_network=debug",
    }
    overrides.update(extra)
    return overrides


def _spawn_isolated(
    factory: NetNodeFactory,
    name: str,
    *,
    premine_blocks: int = 0,
    **extra: Any,
) -> ManagedNetNode:
    """Spawn a node with deterministic isolated `[network]` defaults plus overrides."""
    return factory.create(
        NetNodeSpec(
            name=name,
            premine_blocks=premine_blocks,
            ckb_config_overrides=_isolated_net_overrides(**extra),
        )
    )


def _log_size(node: ManagedNetNode) -> int:
    log_path = node.ckb_dir / "node.log"
    return log_path.stat().st_size if log_path.is_file() else 0


def _read_log_since(node: ManagedNetNode, offset: int) -> str:
    log_path = node.ckb_dir / "node.log"
    if not log_path.is_file():
        return ""
    with open(log_path, "rb") as handle:
        handle.seek(offset)
        return handle.read().decode("utf-8", errors="replace")


def _wait_log_contains(
    node: ManagedNetNode,
    offset: int,
    needle: str,
    *,
    timeout: float = 15.0,
) -> str:
    """Wait until `node.log` after `offset` contains `needle` (case-insensitive)."""
    needle_lower = needle.lower()

    def _matched() -> Optional[str]:
        chunk = _read_log_since(node, offset)
        return chunk if needle_lower in chunk.lower() else None

    found = wait_until(
        _matched,
        timeout=timeout,
        desc=f"log marker {needle!r} on {node.ckb_dir.name}",
    )
    assert isinstance(found, str)
    return found


def _wait_exit_signal_ready(
    node: ManagedNetNode, log_offset: int = 0, timeout: float = 15.0
) -> None:
    """Wait until CKB registers its graceful-shutdown signal handler."""
    _wait_log_contains(node, log_offset, _EXIT_SIGNAL_READY_MARKER, timeout=timeout)


def _assert_stays_true(
    predicate: Callable[[], bool],
    *,
    duration: float = 0.6,
    interval: float = 0.05,
    desc: str = "invariant",
) -> None:
    """Assert `predicate()` remains True over `duration` without bare `time.sleep`."""
    deadline = time.monotonic() + duration
    waiter = threading.Event()
    while True:
        assert predicate(), f"Condition failed during observation window: {desc}"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        waiter.wait(min(interval, remaining))


def _peer_protocol_ids(peer: Dict[str, Any]) -> set:
    return {int(proto["id"], 16) for proto in peer["protocols"]}


def _wait_peer_identified(
    node: ManagedNetNode,
    peer_id: str,
    *,
    expect_discovery: Optional[bool] = None,
    expect_relay3: bool = False,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Wait until `peer_id` completes Identify + Sync (+ optional Relay3/Discovery)."""

    def _ready() -> Optional[Dict[str, Any]]:
        for peer in node.client.get_peers():
            if peer.get("node_id") != peer_id:
                continue
            if peer.get("version") == "unknown":
                continue
            pids = _peer_protocol_ids(peer)
            if IDENTIFY_PROTOCOL_ID not in pids or SYNC_PROTOCOL_ID not in pids:
                continue
            if expect_relay3 and RELAY3_PROTOCOL_ID not in pids:
                continue
            if expect_discovery is True and DISCOVERY_PROTOCOL_ID not in pids:
                continue
            return peer
        return None

    matched = wait_until(
        _ready,
        timeout=timeout,
        desc=(
            f"identified peer {peer_id} "
            f"(expect_discovery={expect_discovery}, expect_relay3={expect_relay3})"
        ),
    )
    assert isinstance(matched, dict)
    return matched


def _attempt_dial_expect_rejected(
    dialer: ManagedNetNode,
    target: ManagedNetNode,
    log_owner: ManagedNetNode,
    expected_log_marker: str,
) -> None:
    """Dial `target` from `dialer`, wait for `expected_log_marker`, verify no edge."""
    target_info = target.client.local_node_info()
    dialer_info = dialer.client.local_node_info()
    target_id = target_info["node_id"]
    dialer_id = dialer_info["node_id"]
    dial_addr = select_dialable_p2p_address(target_info, fallback_port=target.p2p_port)
    offset = _log_size(log_owner)
    resp = dialer.client.call_full("add_node", [target_id, dial_addr])
    assert assert_jsonrpc_result(resp) is None
    _wait_log_contains(log_owner, offset, expected_log_marker, timeout=15.0)
    wait_peer_absent(target, dialer_id, timeout=10.0)
    wait_peer_absent(dialer, target_id, timeout=10.0)


def _load_addr_manager_addrs(node: ManagedNetNode) -> List[str]:
    """Read persisted multiaddr strings from `data/network/peer_store/addr_manager.db`."""
    addr_db = node.ckb_dir / "data" / "network" / "peer_store" / "addr_manager.db"
    if not addr_db.is_file():
        return []
    raw_text = addr_db.read_text(encoding="utf-8").strip()
    if not raw_text:
        return []
    records = json.loads(raw_text)
    assert isinstance(records, list), f"Unexpected addr_manager.db format: {records!r}"
    return [str(entry.get("addr", "")) for entry in records if isinstance(entry, dict)]


def _verify_block_relay_three_outbound(
    node_a: ManagedNetNode,
    satellites: Sequence[ManagedNetNode],
    max_peers: int,
) -> Tuple[str, str, str]:
    """Dial 4 satellites with `max_outbound_peers=1` & `disable_block_relay_only=False`.

    Asserts:
    - peer_1 takes the single normal outbound slot (`is_outbound=True`, with Discovery);
    - peer_2 and peer_3 take the `MAX_OUTBOUND_BLOCK_RELAY = 2` slots (`is_outbound=False`,
      without Discovery) on both sides (`FIND-NET-08`);
    - peer_4 is rejected with `ReachMaxOutboundLimit` and A remains at 3 peers (`INV-NET-05`).
    """
    sat_ids = [sat.client.local_node_info()["node_id"] for sat in satellites[:4]]

    connect_pair(node_a, satellites[0])
    std_peer = _wait_peer_identified(node_a, sat_ids[0], expect_discovery=True)
    assert std_peer["is_outbound"] is True
    assert DISCOVERY_PROTOCOL_ID in _peer_protocol_ids(std_peer)
    node_a.asserter.assert_inv_net_01_pair(
        node_a.asserter.capture(),
        satellites[0].asserter.capture(),
        is_block_relay_only=False,
    )

    for br_peer, br_id in ((satellites[1], sat_ids[1]), (satellites[2], sat_ids[2])):
        connect_pair(node_a, br_peer)
        br_view = _wait_peer_identified(
            node_a, br_id, expect_discovery=False, expect_relay3=True
        )
        assert_remote_node_schema(br_view)
        assert (
            br_view["is_outbound"] is False
        ), "FIND-NET-08: BlockRelayOnly outbound peer must report is_outbound=False"
        br_protos = _peer_protocol_ids(br_view)
        assert DISCOVERY_PROTOCOL_ID not in br_protos
        assert SYNC_PROTOCOL_ID in br_protos and RELAY3_PROTOCOL_ID in br_protos
        node_a.asserter.assert_inv_net_01_pair(
            node_a.asserter.capture(),
            br_peer.asserter.capture(),
            is_block_relay_only=True,
        )

    _attempt_dial_expect_rejected(
        node_a, satellites[3], node_a, "ReachMaxOutboundLimit"
    )

    snap_a = node_a.asserter.capture()
    assert_local_node_info(
        snap_a.local_info, expected_connections=1 + MAX_OUTBOUND_BLOCK_RELAY
    )
    assert {peer["node_id"] for peer in snap_a.peers} == set(sat_ids[:3])
    node_a.asserter.assert_inv_net_05_quota(
        snap_a,
        QuotaSpec(
            max_peers=max_peers,
            max_outbound_peers=1,
            disable_block_relay_only=False,
            block_relay_node_ids=(sat_ids[1], sat_ids[2]),
        ),
    )
    return sat_ids[0], sat_ids[1], sat_ids[2]


def _run_discovery_star(
    factory: NetNodeFactory,
    label: str,
    allow_local: bool,
) -> Tuple[ManagedNetNode, ManagedNetNode, str, str]:
    """Spawn a 3-node star (`A -> Hub <- C`) with given `discovery_local_address`."""
    overrides = {
        "ckb_network_discovery_local_address": allow_local,
        "ckb_network_discovery_announce_check_interval_secs": 2,
        "ckb_network_connect_outbound_interval_secs": 2,
        "ckb_logger_filter": "info,ckb_network::protocols::discovery=trace",
    }
    hub = factory.create(
        NetNodeSpec(
            name=f"{label}_hub", premine_blocks=1, ckb_config_overrides=overrides
        )
    )
    node_a = factory.create(
        NetNodeSpec(name=f"{label}_a", premine_blocks=0, ckb_config_overrides=overrides)
    )
    node_c = factory.create(
        NetNodeSpec(name=f"{label}_c", premine_blocks=0, ckb_config_overrides=overrides)
    )
    connect_pair(node_a, hub)
    connect_pair(node_c, hub)
    wait_sync_tip(node_a, 1, timeout=15.0)
    wait_sync_tip(node_c, 1, timeout=15.0)
    id_a = node_a.client.local_node_info()["node_id"]
    id_c = node_c.client.local_node_info()["node_id"]
    return node_a, node_c, id_a, id_c


@pytest.fixture(scope="module", name="synced_satellite_peers")
def fixture_synced_satellite_peers(
    request: pytest.FixtureRequest,
) -> Iterator[List[ManagedNetNode]]:
    """Module-scoped pool of 4 stateless, non-IBD peers sharing tip height 1.

    Mining a single shared block exits IBD on all 4 peers so CKB's SyncProtocol
    never drops outbound edges with `outbound in ibd`. Background auto-dial and
    local discovery are disabled so satellites stay passive between tests.
    """
    base_overrides = {
        "ckb_network_connect_outbound_interval_secs": 0,
        "ckb_network_discovery_local_address": False,
        "ckb_network_max_peers": 32,
        "ckb_network_max_outbound_peers": 8,
    }
    with ExitStack() as stack:
        factory = NetNodeFactory(stack=stack, request=request)
        anchor = factory.create(
            NetNodeSpec(
                name="net_cfg_sat0",
                premine_blocks=1,
                ckb_config_overrides=base_overrides,
            )
        )
        anchor_hash = anchor.client.get_tip_header()["hash"]
        peers = [anchor]
        for idx in range(1, 4):
            sat = factory.create(
                NetNodeSpec(
                    name=f"net_cfg_sat{idx}",
                    premine_blocks=0,
                    ckb_config_overrides=base_overrides,
                )
            )
            connect_pair(sat, anchor)
            wait_sync_tip(sat, 1, expected_hash=anchor_hash)
            disconnect_pair(sat, anchor)
            peers.append(sat)
        yield peers


@pytest.fixture(name="satellites")
def fixture_satellites(
    synced_satellite_peers: List[ManagedNetNode],
) -> Iterator[List[ManagedNetNode]]:
    """Ensure shared satellite peers start and end every test with 0 peers & clean bans."""
    for sat in synced_satellite_peers:
        wait_peer_count(sat, 0, timeout=10.0)
        assert sat.client.get_banned_addresses() == []
    yield synced_satellite_peers
    for sat in synced_satellite_peers:
        for peer in list(sat.client.get_peers()):
            sat.client.call_full("remove_node", [peer["node_id"]])
        wait_peer_count(sat, 0, timeout=10.0)


# ===========================================================================
# L1 Core (5): NET-CFG-03, NET-OUT-30, NET-CFG-04, NET-CFG-05, NET-ST-09
# ===========================================================================


# TEST-MAP: NET-CFG-03
@pytest.mark.l1_core
@pytest.mark.atomic_ids("NET-CFG-03")
def test_net_cfg_03_inbound_quota_limits(
    net_custom_node_factory: NetNodeFactory,
    satellites: List[ManagedNetNode],
) -> None:
    """`NET-CFG-03`: Verify `max_inbound = max_peers.saturating_sub(max_outbound_peers)`.

    Covers:
    (a) `max_peers=2, max_outbound_peers=1` (`max_inbound=1`): 1st inbound succeeds;
        when a 2nd inbound arrives at the 1-slot limit, `peer_registry` evicts the
        earlier inbound peer (`Disconnect inbound peer`) so active inbound count
        remains strictly capped at `connections == "0x1"` (`FIND-NET-09`, `INV-NET-05`);
    (b) `max_peers=1, max_outbound_peers=1` (`max_inbound=0`): with zero inbound
        slots to evict, any non-whitelist inbound dial fails with
        `ReachMaxInboundLimit`, while the 1 outbound slot still works.
    """
    peer_1, peer_2 = satellites[0], satellites[1]
    peer_1_id = peer_1.client.local_node_info()["node_id"]
    peer_2_id = peer_2.client.local_node_info()["node_id"]

    # (a) max_inbound = 2 - 1 = 1
    node_a = _spawn_isolated(
        net_custom_node_factory,
        "cfg03_in1",
        premine_blocks=1,
        ckb_network_max_peers=2,
        ckb_network_max_outbound_peers=1,
        ckb_network_disable_block_relay_only_connection=True,
    )
    a_info = node_a.client.local_node_info()
    a_id = a_info["node_id"]
    a_addr = select_dialable_p2p_address(a_info, fallback_port=node_a.p2p_port)

    connect_pair(peer_1, node_a)
    _wait_peer_identified(node_a, peer_1_id)
    node_a.asserter.assert_inv_net_01_pair(
        peer_1.asserter.capture(), node_a.asserter.capture()
    )

    evict_offset = _log_size(node_a)
    assert (
        assert_jsonrpc_result(peer_2.client.call_full("add_node", [a_id, a_addr]))
        is None
    )
    _wait_log_contains(node_a, evict_offset, "Disconnect inbound peer", timeout=15.0)
    wait_peer_absent(node_a, peer_1_id, timeout=15.0)
    wait_peer_absent(peer_1, a_id, timeout=15.0)
    wait_peer_present(node_a, peer_2_id, timeout=15.0)
    _wait_peer_identified(node_a, peer_2_id)

    snap_a = node_a.asserter.capture()
    assert_local_node_info(snap_a.local_info, expected_connections=1)
    assert [peer["node_id"] for peer in snap_a.peers] == [peer_2_id]
    assert snap_a.peers[0]["is_outbound"] is False
    node_a.asserter.assert_inv_net_05_quota(
        snap_a,
        QuotaSpec(max_peers=2, max_outbound_peers=1, disable_block_relay_only=True),
    )
    disconnect_pair(peer_2, node_a)

    # (b) max_inbound = 1.saturating_sub(1) = 0
    node_zero_in = _spawn_isolated(
        net_custom_node_factory,
        "cfg03_in0",
        premine_blocks=1,
        ckb_network_max_peers=1,
        ckb_network_max_outbound_peers=1,
        ckb_network_disable_block_relay_only_connection=True,
    )
    _attempt_dial_expect_rejected(
        peer_1, node_zero_in, node_zero_in, "ReachMaxInboundLimit"
    )
    snap_zero = node_zero_in.asserter.capture()
    assert_local_node_info(snap_zero.local_info, expected_connections=0)
    node_zero_in.asserter.assert_inv_net_05_quota(
        snap_zero,
        QuotaSpec(max_peers=1, max_outbound_peers=1, disable_block_relay_only=True),
    )

    # Outbound slot (1) remains usable even when max_inbound == 0.
    connect_pair(node_zero_in, peer_1)
    _wait_peer_identified(node_zero_in, peer_1_id)
    snap_out = node_zero_in.asserter.capture()
    assert_local_node_info(snap_out.local_info, expected_connections=1)
    assert snap_out.peers[0]["is_outbound"] is True
    node_zero_in.asserter.assert_inv_net_05_quota(
        snap_out,
        QuotaSpec(max_peers=1, max_outbound_peers=1, disable_block_relay_only=True),
    )


# TEST-MAP: NET-OUT-30
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-NET-08")
@pytest.mark.atomic_ids("NET-OUT-30")
def test_net_out_30_block_relay_only_reports_is_outbound_false(
    net_custom_node_factory: NetNodeFactory,
    satellites: List[ManagedNetNode],
) -> None:
    """`NET-OUT-30`: Lock `FIND-NET-08` — `BlockRelayOnly` peers report `is_outbound=false`.

    With `max_outbound_peers=1` and default `disable_block_relay_only_connection=false`:
    - B1 takes the normal outbound slot (`is_outbound=true`, Discovery `0x1` present);
    - B2 and B3 take the 2 `BlockRelayOnly` slots and report `is_outbound=false` on both
      dialer and listener without negotiating Discovery `0x1`;
    - B4 is rejected with `ReachMaxOutboundLimit` leaving `connections == "0x3"`.

    Upstream flip target: if CKB updates `Peer::is_outbound()` (`network/src/peer.rs`)
    to return `true` for `SessionType::BlockRelayOnly`, B2/B3 on dialer A should flip
    to `is_outbound=True` while remaining Discovery-free.
    """
    node_a = _spawn_isolated(
        net_custom_node_factory,
        "out30_br",
        ckb_network_max_peers=10,
        ckb_network_max_outbound_peers=1,
        ckb_network_disable_block_relay_only_connection=False,
    )
    _verify_block_relay_three_outbound(node_a, satellites, max_peers=10)


# TEST-MAP: NET-CFG-04
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-NET-08")
@pytest.mark.atomic_ids("NET-CFG-04")
def test_net_cfg_04_disable_block_relay_only_connection_contrast(
    net_custom_node_factory: NetNodeFactory,
    satellites: List[ManagedNetNode],
) -> None:
    """`NET-CFG-04`: Contrast `disable_block_relay_only_connection` (`true` vs `false`).

    At `max_outbound_peers=1`:
    - `disable_block_relay_only_connection=true` strictly caps non-whitelist outbound at 1
      and rejects the 2nd dial with `ReachMaxOutboundLimit`;
    - `disable_block_relay_only_connection=false` admits 1 normal outbound + 2
      `BlockRelayOnly` peers (3 total, locking `FIND-NET-08`) and rejects the 4th dial.
    """
    peer_1, peer_2 = satellites[0], satellites[1]
    peer_1_id = peer_1.client.local_node_info()["node_id"]

    # Mode 1: disable_block_relay_only_connection = True -> strict cap of 1
    strict_node = _spawn_isolated(
        net_custom_node_factory,
        "cfg04_strict",
        ckb_network_max_peers=10,
        ckb_network_max_outbound_peers=1,
        ckb_network_disable_block_relay_only_connection=True,
    )
    connect_pair(strict_node, peer_1)
    peer_view = _wait_peer_identified(strict_node, peer_1_id, expect_discovery=True)
    assert peer_view["is_outbound"] is True

    _attempt_dial_expect_rejected(
        strict_node, peer_2, strict_node, "ReachMaxOutboundLimit"
    )

    snap_strict = strict_node.asserter.capture()
    assert_local_node_info(snap_strict.local_info, expected_connections=1)
    assert [peer["node_id"] for peer in snap_strict.peers] == [peer_1_id]
    strict_node.asserter.assert_inv_net_05_quota(
        snap_strict,
        QuotaSpec(max_peers=10, max_outbound_peers=1, disable_block_relay_only=True),
    )
    disconnect_pair(strict_node, peer_1)

    # Mode 2: disable_block_relay_only_connection = False -> 1 outbound + 2 BlockRelayOnly
    br_node = _spawn_isolated(
        net_custom_node_factory,
        "cfg04_allow_br",
        ckb_network_max_peers=10,
        ckb_network_max_outbound_peers=1,
        ckb_network_disable_block_relay_only_connection=False,
    )
    _verify_block_relay_three_outbound(br_node, satellites, max_peers=10)


# TEST-MAP: NET-CFG-05
@pytest.mark.l1_core
@pytest.mark.atomic_ids("NET-CFG-05")
def test_net_cfg_05_whitelist_only_and_quota_exemption(
    net_custom_node_factory: NetNodeFactory,
    satellites: List[ManagedNetNode],
) -> None:
    """`NET-CFG-05`: Verify `whitelist_only`, startup whitelist dial, and 0-quota bypass.

    Covers:
    (a) `whitelist_only=true, whitelist_peers=[B1]`: cold-start automatically connects B1
        without `add_node`; inbound non-whitelist B2 is still rejected with `NonReserved`;
        outbound `add_node(B2)` is rejected early in `can_dial` with `ignore dialing addr`
        on 0.211.0+ (no SessionOpen / no `NonReserved` on that path);
    (b) `max_peers=0, max_outbound_peers=0, whitelist_peers=[B1]`: whitelisted B1 still
        connects breaking the 0-peer quota (`FIND-NET-09`), while non-whitelist B2 is
        rejected (`INV-NET-05`).
    """
    peer_1, peer_2 = satellites[0], satellites[1]
    peer_1_id = peer_1.client.local_node_info()["node_id"]
    peer_1_addr = peer_1.p2p_address()

    # (a) whitelist_only = true
    wl_only_node = _spawn_isolated(
        net_custom_node_factory,
        "cfg05_wl_only",
        premine_blocks=1,
        ckb_network_whitelist_only=True,
        ckb_network_whitelist_peers=[peer_1_addr],
    )
    wl_only_id = wl_only_node.client.local_node_info()["node_id"]
    wait_peer_present(wl_only_node, peer_1_id, timeout=15.0)
    wait_peer_present(peer_1, wl_only_id, timeout=15.0)
    _wait_peer_identified(wl_only_node, peer_1_id)
    wl_only_node.asserter.assert_inv_net_01_pair(
        wl_only_node.asserter.capture(), peer_1.asserter.capture()
    )

    # Inbound non-whitelist still PeerError::NonReserved after SessionOpen.
    # Outbound from whitelist_only node is rejected before dial in can_dial (0.211.0+).
    _attempt_dial_expect_rejected(peer_2, wl_only_node, wl_only_node, "NonReserved")
    _attempt_dial_expect_rejected(
        wl_only_node, peer_2, wl_only_node, "ignore dialing addr"
    )

    snap_wl = wl_only_node.asserter.capture()
    assert_local_node_info(snap_wl.local_info, expected_connections=1)
    assert [peer["node_id"] for peer in snap_wl.peers] == [peer_1_id]
    disconnect_pair(wl_only_node, peer_1)

    # (b) max_peers = 0, max_outbound_peers = 0 -> whitelist breaks 0 quota
    zero_quota_node = _spawn_isolated(
        net_custom_node_factory,
        "cfg05_zero_quota",
        premine_blocks=1,
        ckb_network_max_peers=0,
        ckb_network_max_outbound_peers=0,
        ckb_network_disable_block_relay_only_connection=True,
        ckb_network_whitelist_only=False,
        ckb_network_whitelist_peers=[peer_1_addr],
    )
    zq_id = zero_quota_node.client.local_node_info()["node_id"]
    wait_peer_present(zero_quota_node, peer_1_id, timeout=15.0)
    wait_peer_present(peer_1, zq_id, timeout=15.0)
    _wait_peer_identified(zero_quota_node, peer_1_id)

    _attempt_dial_expect_rejected(
        peer_2, zero_quota_node, zero_quota_node, "ReachMaxInboundLimit"
    )
    _attempt_dial_expect_rejected(
        zero_quota_node, peer_2, zero_quota_node, "ReachMaxOutboundLimit"
    )

    snap_zq = zero_quota_node.asserter.capture()
    assert_local_node_info(snap_zq.local_info, expected_connections=1)
    assert [peer["node_id"] for peer in snap_zq.peers] == [peer_1_id]
    zero_quota_node.asserter.assert_inv_net_05_quota(
        snap_zq,
        QuotaSpec(
            max_peers=0,
            max_outbound_peers=0,
            disable_block_relay_only=True,
            whitelist_node_ids=(peer_1_id,),
        ),
    )


# TEST-MAP: NET-ST-09
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-NET-04")
@pytest.mark.atomic_ids("NET-ST-09")
def test_net_st_09_set_ban_disconnects_whitelist_but_allows_reconnect(
    net_custom_node_factory: NetNodeFactory,
    satellites: List[ManagedNetNode],
) -> None:
    """`NET-ST-09`: Lock `FIND-NET-04` — `set_ban` disconnects whitelist peer yet allows reconnect.

    Source asymmetry (`network/src/network.rs:1459-1473` vs `peer_registry.rs:105-111`):
    1. `disconnect_peers_in_ip_range` does not exempt `peer.is_whitelist`, so `set_ban`
       immediately disconnects whitelisted peer B1;
    2. While `"127.0.0.1/32"` stays active in `get_banned_addresses()` (and blocks
       non-whitelist control peer B2 with `Banned`), `accept_peer` skips `is_addr_banned`
       for whitelisted peers, allowing B1 to reconnect immediately in both directions.

    Upstream flip target: if CKB updates `disconnect_peers_in_ip_range` to preserve
    whitelisted peers (matching `ban_session`), step 1 would keep B1 connected instead
    of disconnecting it.
    """
    peer_1, peer_2 = satellites[0], satellites[1]
    peer_1_id = peer_1.client.local_node_info()["node_id"]
    peer_1_addr = peer_1.p2p_address()

    node_a = _spawn_isolated(
        net_custom_node_factory,
        "st09_wl_ban",
        premine_blocks=1,
        ckb_network_whitelist_only=False,
        ckb_network_whitelist_peers=[peer_1_addr],
    )
    a_id = node_a.client.local_node_info()["node_id"]
    wait_peer_present(node_a, peer_1_id, timeout=15.0)
    wait_peer_present(peer_1, a_id, timeout=15.0)
    _wait_peer_identified(node_a, peer_1_id)

    # Step 1: set_ban disconnects whitelisted peer_1 immediately.
    ban_resp = node_a.client.call_full(
        "set_ban", ["127.0.0.1", "insert", "0x36ee80", False, "ban-wl"]
    )
    assert assert_jsonrpc_result(ban_resp) is None
    wait_peer_absent(node_a, peer_1_id, timeout=15.0)
    wait_peer_absent(peer_1, a_id, timeout=15.0)
    assert_local_node_info(node_a.client.local_node_info(), expected_connections=0)
    assert_banned_entry(
        node_a.client.get_banned_addresses(), "127.0.0.1", expected_reason="ban-wl"
    )

    # Control: active ban genuinely blocks non-whitelist peer_2.
    _attempt_dial_expect_rejected(peer_2, node_a, node_a, "Banned")

    # Step 2 (FIND-NET-04): whitelisted peer_1 reconnects inbound while IP stays banned.
    connect_pair(peer_1, node_a)
    _wait_peer_identified(node_a, peer_1_id)
    assert_banned_entry(
        node_a.client.get_banned_addresses(), "127.0.0.1", expected_reason="ban-wl"
    )
    node_a.asserter.assert_inv_net_01_pair(
        peer_1.asserter.capture(), node_a.asserter.capture()
    )

    # Outbound reconnect A -> peer_1 also succeeds while IP remains banned.
    disconnect_pair(node_a, peer_1)
    connect_pair(node_a, peer_1)
    _wait_peer_identified(node_a, peer_1_id)
    assert_banned_entry(
        node_a.client.get_banned_addresses(), "127.0.0.1", expected_reason="ban-wl"
    )
    node_a.asserter.assert_inv_net_01_pair(
        node_a.asserter.capture(), peer_1.asserter.capture()
    )


# ===========================================================================
# L2 Full (4): NET-CFG-08, NET-CFG-09, NET-CFG-10, NET-CFG-12
# ===========================================================================


# TEST-MAP: NET-CFG-08
@pytest.mark.l2_full
@pytest.mark.atomic_ids("NET-CFG-08")
def test_net_cfg_08_bootnodes_and_outbound_reconnect_interval(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """`NET-CFG-08`: Verify `bootnodes` auto-dial & `connect_outbound_interval_secs` (2 vs 0).

    Covers:
    (a) Cold-start node with `bootnodes=[A]` and `connect_outbound_interval_secs=2`
        connects automatically without `add_node` and syncs A's 3 blocks (`INV-NET-01/04`);
    (b) After `remove_node` of a whitelisted peer, `connect_outbound_interval_secs=2`
        automatically reconnects across multiple cycles while `=0` stays disconnected.
    """
    # (a) bootnodes cold-start auto-connect + sync
    bootnode = _spawn_isolated(net_custom_node_factory, "cfg08_boot", premine_blocks=3)
    boot_id = bootnode.client.local_node_info()["node_id"]
    boot_addr = bootnode.p2p_address()
    boot_tip_hash = bootnode.client.get_tip_header()["hash"]

    joiner = _spawn_isolated(
        net_custom_node_factory,
        "cfg08_joiner",
        ckb_network_bootnodes=[boot_addr],
        ckb_network_connect_outbound_interval_secs=2,
    )
    joiner_id = joiner.client.local_node_info()["node_id"]
    wait_peer_present(joiner, boot_id, timeout=15.0)
    wait_peer_present(bootnode, joiner_id, timeout=15.0)
    _wait_peer_identified(joiner, boot_id)
    wait_sync_tip(joiner, 3, expected_hash=boot_tip_hash, timeout=20.0)

    joiner.asserter.assert_inv_net_01_pair(
        joiner.asserter.capture(), bootnode.asserter.capture()
    )
    joiner.asserter.assert_inv_net_04_sync(
        joiner.asserter.capture(),
        SyncOracleSpec(
            expect_ibd=False,
            expect_p2p_synced=True,
            expected_tip_number=3,
            expected_tip_hash=boot_tip_hash,
        ),
    )

    # (b) connect_outbound_interval_secs = 2 vs 0 after remove_node
    target_w = _spawn_isolated(
        net_custom_node_factory, "cfg08_wl_target", premine_blocks=1
    )
    w_id = target_w.client.local_node_info()["node_id"]
    w_addr = target_w.p2p_address()

    auto_dialer = _spawn_isolated(
        net_custom_node_factory,
        "cfg08_interval_2",
        premine_blocks=1,
        ckb_network_whitelist_peers=[w_addr],
        ckb_network_connect_outbound_interval_secs=2,
    )
    no_dialer = _spawn_isolated(
        net_custom_node_factory,
        "cfg08_interval_0",
        premine_blocks=1,
        ckb_network_whitelist_peers=[w_addr],
        ckb_network_connect_outbound_interval_secs=0,
    )
    auto_id = auto_dialer.client.local_node_info()["node_id"]
    no_id = no_dialer.client.local_node_info()["node_id"]
    wait_peer_present(auto_dialer, w_id, timeout=15.0)
    wait_peer_present(no_dialer, w_id, timeout=15.0)

    disconnect_pair(no_dialer, target_w)
    disconnect_pair(auto_dialer, target_w)

    # Cycle 1: interval=2 auto-reconnects; disconnect again and wait for cycle 2
    # to serve as an event-driven multi-interval clock for interval=0.
    wait_peer_present(auto_dialer, w_id, timeout=15.0)
    wait_peer_present(target_w, auto_id, timeout=15.0)

    disconnect_pair(auto_dialer, target_w)
    wait_peer_present(auto_dialer, w_id, timeout=15.0)
    wait_peer_present(target_w, auto_id, timeout=15.0)

    assert_local_node_info(no_dialer.client.local_node_info(), expected_connections=0)
    assert no_dialer.client.get_peers() == []
    assert all(p["node_id"] != no_id for p in target_w.client.get_peers())


# TEST-MAP: NET-CFG-09
@pytest.mark.l2_full
@pytest.mark.atomic_ids("NET-CFG-09")
def test_net_cfg_09_ping_interval_and_timeout_auto_rtt(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """`NET-CFG-09`: Verify `ping_interval_secs=2` populates `last_ping_duration` automatically.

    Connects A (`ping_interval_secs=2, ping_timeout_secs=20`) and B (`120 / 1200`)
    without calling `ping_peers()`, verifies A auto-populates a valid strict `Uint64`
    loopback RTT (`< 1000 ms`) within the short interval while B remains `None`.
    """
    node_a = _spawn_isolated(
        net_custom_node_factory,
        "cfg09_fast_ping",
        premine_blocks=1,
        ckb_network_ping_interval_secs=2,
        ckb_network_ping_timeout_secs=20,
    )
    node_b = _spawn_isolated(
        net_custom_node_factory,
        "cfg09_slow_ping",
        ckb_network_ping_interval_secs=120,
        ckb_network_ping_timeout_secs=1200,
    )
    a_id = node_a.client.local_node_info()["node_id"]
    b_id = node_b.client.local_node_info()["node_id"]

    t_connect = time.monotonic()
    connect_pair(node_b, node_a)
    wait_sync_tip(node_b, 1, timeout=15.0)

    # Never call ping_peers(): A's 2s timer must populate RTT automatically.
    rtt_ms = wait_peer_ping_rtt(node_a, b_id, timeout=8.0)
    elapsed = time.monotonic() - t_connect
    assert elapsed <= 8.0, f"Auto ping took unexpectedly long: {elapsed:.2f}s"
    assert 0 <= rtt_ms < 1_000, f"Unexpected loopback RTT: {rtt_ms}ms"

    a_peers = node_a.client.get_peers()
    assert len(a_peers) == 1
    assert_remote_node_schema(a_peers[0])
    assert (
        assert_hex_uint(a_peers[0]["last_ping_duration"], "last_ping_duration")
        == rtt_ms
    )

    # Control: B's ping_interval_secs=120 has not fired yet.
    b_peers = node_b.client.get_peers()
    assert len(b_peers) == 1
    assert b_peers[0]["node_id"] == a_id
    assert b_peers[0]["last_ping_duration"] is None


# TEST-MAP: NET-CFG-10
@pytest.mark.l2_full
@pytest.mark.atomic_ids("NET-CFG-10")
def test_net_cfg_10_discovery_local_address_and_announce_interval(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """`NET-CFG-10`: Contrast `discovery_local_address` (`true` vs `false`).

    Uses 3-node star topologies (`A <-> Hub <-> C`) with
    `discovery_announce_check_interval_secs=2, connect_outbound_interval_secs=2`:
    - `true`: loopback `127.0.0.1` addresses pass `is_valid_addr`, propagate through
      Discovery between A and C, and persist to `addr_manager.db` on graceful stop;
    - `false`: loopback addresses are filtered out and absent from `addr_manager.db`.
    """
    # Part (a): discovery_local_address = True
    node_at, node_ct, at_id, ct_id = _run_discovery_star(
        net_custom_node_factory, "cfg10_true", allow_local=True
    )
    at_addr = f"/ip4/127.0.0.1/tcp/{node_at.p2p_port}/p2p/{at_id}"
    ct_addr = f"/ip4/127.0.0.1/tcp/{node_ct.p2p_port}/p2p/{ct_id}"

    _wait_log_contains(node_at, 0, f'Add discovered address:"{ct_addr}"', timeout=15.0)
    _wait_log_contains(node_ct, 0, f'Add discovered address:"{at_addr}"', timeout=15.0)
    _wait_exit_signal_ready(node_at)
    _wait_exit_signal_ready(node_ct)
    node_at.graceful_stop()
    node_ct.graceful_stop()

    at_persisted = _load_addr_manager_addrs(node_at)
    ct_persisted = _load_addr_manager_addrs(node_ct)
    assert (
        ct_addr in at_persisted
    ), f"Expected discovered loopback {ct_addr} in A addr_manager.db: {at_persisted}"
    assert (
        at_addr in ct_persisted
    ), f"Expected discovered loopback {at_addr} in C addr_manager.db: {ct_persisted}"

    # Part (b): discovery_local_address = False
    node_af, node_cf, af_id, cf_id = _run_discovery_star(
        net_custom_node_factory, "cfg10_false", allow_local=False
    )
    _assert_stays_true(
        lambda: (
            cf_id not in _read_log_since(node_af, 0)
            and af_id not in _read_log_since(node_cf, 0)
        ),
        duration=5.0,
        interval=0.2,
        desc="discovery_local_address=false blocks loopback discovery",
    )
    _wait_exit_signal_ready(node_af)
    _wait_exit_signal_ready(node_cf)
    node_af.graceful_stop()
    node_cf.graceful_stop()

    assert all(cf_id not in addr for addr in _load_addr_manager_addrs(node_af))
    assert all(af_id not in addr for addr in _load_addr_manager_addrs(node_cf))


# TEST-MAP: NET-CFG-12
@pytest.mark.l2_full
@pytest.mark.atomic_ids("NET-CFG-12")
def test_net_cfg_12_bootnode_mode_inbound_eviction(
    net_custom_node_factory: NetNodeFactory,
    satellites: List[ManagedNetNode],
) -> None:
    """`NET-CFG-12`: Verify `bootnode_mode=true` evicts inbound peers at high watermark.

    With `max_peers=12, max_outbound_peers=1` (`max_inbound=11`):
    - `bootnode_mode=true` hits `max_inbound <= non_whitelist_inbound + 10` as soon as
      inbound peers accumulate, actively evicting earlier inbound connections while
      continuing to accept new inbound peers;
    - Control `bootnode_mode=false` retains all 4 inbound peers simultaneously.
    """
    sat_ids = [sat.client.local_node_info()["node_id"] for sat in satellites]

    # (a) bootnode_mode = True
    boot_node = _spawn_isolated(
        net_custom_node_factory,
        "cfg12_bootmode_on",
        premine_blocks=1,
        ckb_network_bootnode_mode=True,
        ckb_network_max_peers=12,
        ckb_network_max_outbound_peers=1,
    )
    bn_info = boot_node.client.local_node_info()
    bn_id = bn_info["node_id"]
    bn_addr = select_dialable_p2p_address(bn_info, fallback_port=boot_node.p2p_port)

    evicted_seen = False
    for idx, sat in enumerate(satellites):
        assert (
            assert_jsonrpc_result(sat.client.call_full("add_node", [bn_id, bn_addr]))
            is None
        )
        wait_peer_present(boot_node, sat_ids[idx], timeout=15.0)
        wait_peer_present(sat, bn_id, timeout=15.0)
        if idx >= 2:
            # Wait until bootnode_mode evicts at least one earlier inbound peer.
            wait_until(
                lambda expected=idx + 1: len(boot_node.client.get_peers()) < expected,
                timeout=10.0,
                desc=f"bootnode_mode eviction after inbound #{idx + 1}",
            )
            evicted_seen = True

    assert evicted_seen, "Expected bootnode_mode=true to evict earlier inbound peers"

    # Satellites appear in get_peers() before Identify finishes; until then the
    # peer version is "unknown", and assert_peers_consistent_with_local_info
    # rejects that in steady state. Wait until every retained inbound peer is
    # identified. The assertion itself is unchanged.
    def _retained_peers_identified() -> bool:
        peers = boot_node.client.get_peers()
        return bool(peers) and all(peer.get("version") != "unknown" for peer in peers)

    wait_until(
        _retained_peers_identified,
        timeout=15.0,
        desc="retained bootnode inbound peers identified (version != unknown)",
    )
    bn_snap = boot_node.asserter.capture()
    assert_peers_consistent_with_local_info(bn_snap.local_info, bn_snap.peers)
    final_ids = {peer["node_id"] for peer in bn_snap.peers}
    assert (
        sat_ids[-1] in final_ids
    ), "Newest inbound peer must still be accepted under bootnode_mode=true"
    assert len(final_ids) < len(satellites), (
        f"Expected bootnode_mode=true to cap retained inbound peers below "
        f"{len(satellites)}, got {len(final_ids)}"
    )
    for sat in satellites:
        if any(p["node_id"] == bn_id for p in sat.client.get_peers()):
            disconnect_pair(sat, boot_node)

    # (b) Control: bootnode_mode = False keeps all 4 inbound peers without eviction.
    normal_node = _spawn_isolated(
        net_custom_node_factory,
        "cfg12_bootmode_off",
        premine_blocks=1,
        ckb_network_bootnode_mode=False,
        ckb_network_max_peers=12,
        ckb_network_max_outbound_peers=1,
    )
    for sat in satellites:
        connect_pair(sat, normal_node)
    wait_peer_count(normal_node, len(satellites), timeout=15.0)
    _assert_stays_true(
        lambda: len(normal_node.client.get_peers()) == len(satellites),
        duration=1.0,
        desc="bootnode_mode=false retains all 4 inbound peers",
    )
    normal_snap = normal_node.asserter.capture()
    assert_local_node_info(normal_snap.local_info, expected_connections=len(satellites))
    assert {peer["node_id"] for peer in normal_snap.peers} == set(sat_ids)
