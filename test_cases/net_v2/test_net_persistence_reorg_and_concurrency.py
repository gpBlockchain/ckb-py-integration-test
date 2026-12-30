# pylint: disable=too-many-lines
"""Domain 4 (FG-NET-03) BanList persistence, Reorg convergence, 3-node relay,
cross-chain auto-Ban, and concurrent Net RPC suite.

Covers the exact 8 L1 Core atomic test points assigned to `FG-NET-03` (`4.B.3`)
in `docs/test-design/domains/net.md` and
`docs/test-design/rpc/net_and_sync_control.md`:
- `NET-OUT-22`, `NET-OUT-29` (2)
- `NET-ST-01`, `NET-ST-02`, `NET-ST-03`, `NET-ST-04`, `NET-ST-07`, `NET-ST-11` (6)

All tests use dynamic free ports, zero bare `time.sleep()` calls, pure-Python
transaction signing (no `ckb-cli`), and leak-free process cleanup.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import stat
import subprocess
import threading
from typing import Any, Dict, List, Set, Tuple

import pytest

from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.tx_pool_builder import (
    TxBuildParams,
    build_transfer_tx,
    discover_dev_context,
    mine_tx_to_state,
)
from framework.light_fixture import assert_jsonrpc_result, wait_rpc_ready
from framework.net_asserter import (
    NULL_H256,
    RELAY3_PROTOCOL_ID,
    SyncOracleSpec,
    assert_banned_addr_schema,
    assert_banned_entry,
    assert_hex_h256,
    assert_hex_uint,
    assert_local_node_info,
    assert_not_banned,
    assert_remote_node_schema,
    assert_sync_state_schema,
    select_dialable_p2p_address,
)
from framework.rpc import RPCClient
from test_cases.net_v2.conftest import (
    ManagedNetNode,
    NetNodeFactory,
    NetNodeSpec,
    connect_pair,
    disconnect_pair,
    mine_blocks,
    wait_banned_contains,
    wait_peer_count,
    wait_sync_tip,
    wait_until,
)

pytestmark = [pytest.mark.l1_core, pytest.mark.domain_net]

_EXIT_SIGNAL_READY_MARKER = "Waiting exit signal..."
_CROSS_CHAIN_BAN_REASON = "The nodes are not on the same network"
_CROSS_CHAIN_BAN_DURATION_MS = 300_000
_CUSTOM_ASSUME_VALID_TARGET = "0x" + "ab" * 32
_NON_INTEGRATION_RPC_MODULES = [
    "Net",
    "Pool",
    "Miner",
    "Chain",
    "Stats",
    "Subscription",
    "Experiment",
    "Debug",
    "Indexer",
]
_ST01_BAN_INPUTS: Tuple[Tuple[str, str, bool, str], ...] = (
    ("127.0.0.1", "0x36ee80", False, "persist-loopback"),
    ("192.0.2.0/24", "0x36ee80", False, "persist-cidr"),
    ("2001:db8::1", "0x36ee80", False, "persist-ipv6"),
    ("198.51.100.7", "0x36ee80", False, "持久化封禁-net-st-01-🚫"),
)


def _isolated_net_overrides(**extra: Any) -> Dict[str, Any]:
    """Build deterministic `[network]` overrides with background auto-dial off."""
    overrides: Dict[str, Any] = {
        "ckb_network_connect_outbound_interval_secs": 0,
        "ckb_network_discovery_local_address": False,
    }
    overrides.update(extra)
    return overrides


def _read_log_since(node: ManagedNetNode, offset: int) -> str:
    log_path = node.ckb_dir / "node.log"
    if not log_path.is_file():
        return ""
    with open(log_path, "rb") as handle:
        handle.seek(offset)
        return handle.read().decode("utf-8", errors="replace")


def _log_size(node: ManagedNetNode) -> int:
    log_path = node.ckb_dir / "node.log"
    return log_path.stat().st_size if log_path.is_file() else 0


def _wait_exit_signal_ready(
    node: ManagedNetNode, log_offset: int = 0, timeout: float = 15.0
) -> None:
    """Wait until CKB registers its graceful-shutdown signal handler.

    CKB opens HTTP RPC ~150ms before registering its SIGTERM/SIGINT handler.
    Waiting for `Waiting exit signal...` guarantees `SIGTERM` triggers
    `DumpPeerStoreService::drop` cleanly instead of default OS termination.
    """
    wait_until(
        lambda: _EXIT_SIGNAL_READY_MARKER in _read_log_since(node, log_offset),
        timeout=timeout,
        desc="CKB exit signal handler registration",
    )


def _index_banned_by_address(banned: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    indexed: Dict[str, Dict[str, Any]] = {}
    for entry in banned:
        assert_banned_addr_schema(entry)
        addr = entry["address"]
        assert addr not in indexed, f"Duplicate banned address {addr!r}"
        indexed[addr] = entry
    return indexed


def _start_node_with_assume_valid_target(
    managed: ManagedNetNode, assume_valid_target: str, timeout: float = 20.0
) -> None:
    """Re-launch a stopped `ManagedNetNode` with explicit `--assume-valid-target`."""
    # pylint: disable=protected-access,consider-using-with
    light = managed._managed
    assert light._process is None, "Node process must be stopped before relaunch"
    log_path = managed.ckb_dir / "node.log"
    log_handle = open(log_path, "ab")
    proc = subprocess.Popen(
        [
            "./ckb",
            "run",
            "--indexer",
            "--skip-spec-check",
            "--assume-valid-target",
            assume_valid_target,
        ],
        cwd=str(managed.ckb_dir),
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )
    light._log_file = log_handle
    light._process = proc
    managed.node.ckb_pid = proc.pid
    wait_rpc_ready(
        managed.node,
        timeout=timeout,
        process=proc,
        expected_p2p_port=managed.p2p_port,
    )


def _wait_peer_common_header(
    node: ManagedNetNode,
    peer_id: str,
    expected_hash: str,
    expected_number: int,
    timeout: float = 20.0,
) -> Dict[str, Any]:
    expected_num_hex = hex(expected_number)

    def _matched() -> Any:
        for peer in node.client.get_peers():
            if peer.get("node_id") != peer_id:
                continue
            p_sync = peer.get("sync_state")
            if (
                isinstance(p_sync, dict)
                and p_sync.get("last_common_header_hash") == expected_hash
                and p_sync.get("last_common_header_number") == expected_num_hex
                and p_sync.get("inflight_count") == "0x0"
            ):
                return p_sync
        return None

    result = wait_until(
        _matched,
        timeout=timeout,
        desc=(
            f"peer {peer_id} last_common_header == "
            f"{expected_num_hex}/{expected_hash[:10]}"
        ),
    )
    assert isinstance(result, dict)
    return result


def _tx_pool_hashes(client: RPCClient) -> Set[str]:
    pool = client.get_raw_tx_pool()
    return set(pool.get("pending", [])) | set(pool.get("proposed", []))


def _insert_persistence_bans(node: ManagedNetNode) -> Dict[str, Dict[str, Any]]:
    for addr, duration, absolute, reason in _ST01_BAN_INPUTS:
        resp = node.client.call_full(
            "set_ban", [addr, "insert", duration, absolute, reason]
        )
        assert assert_jsonrpc_result(resp) is None
    indexed = _index_banned_by_address(node.client.get_banned_addresses())
    assert set(indexed.keys()) == {
        "127.0.0.1/32",
        "192.0.2.0/24",
        "2001:db8::1/128",
        "198.51.100.7/32",
    }
    return indexed


def _assert_banned_dial_rejected(
    banned_node: ManagedNetNode, dialer_node: ManagedNetNode
) -> None:
    target_info = banned_node.client.local_node_info()
    dial_addr = select_dialable_p2p_address(
        target_info, fallback_port=banned_node.p2p_port
    )
    dial_offset = _log_size(banned_node)
    assert (
        assert_jsonrpc_result(
            dialer_node.client.call_full(
                "add_node", [target_info["node_id"], dial_addr]
            )
        )
        is None
    )
    wait_until(
        lambda: "banned" in _read_log_since(banned_node, dial_offset).lower(),
        timeout=15.0,
        desc="banned_node logging PeerError::Banned rejection after restart",
    )
    wait_peer_count(banned_node, 0)
    wait_peer_count(dialer_node, 0)


# ===========================================================================
# NET-ST-01 & NET-ST-02: BanList Graceful Restart Persistence vs SIGKILL
# ===========================================================================


# TEST-MAP: NET-ST-01
@pytest.mark.atomic_ids("NET-ST-01")
def test_net_st_01_ban_list_graceful_restart_persistence(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-ST-01: BanList persists across graceful restart and clear does not resurrect."""
    node_a = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_st01_a",
            premine_blocks=0,
            ckb_config_overrides=_isolated_net_overrides(
                ckb_logger_filter="info,ckb_network=debug"
            ),
        )
    )
    node_b = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_st01_b",
            premine_blocks=2,
            ckb_config_overrides=_isolated_net_overrides(),
        )
    )
    _wait_exit_signal_ready(node_a)

    # IBD node_a dials pre-mined node_b first so inserting 127.0.0.1 verifies live disconnect.
    connect_pair(node_a, node_b)
    wait_sync_tip(node_a, 2, expected_hash=node_b.client.get_tip_header()["hash"])

    banned_before = _insert_persistence_bans(node_a)
    wait_peer_count(node_a, 0)
    wait_peer_count(node_b, 0)

    # (a) Graceful stop dumps ban_list.db via DumpPeerStoreService::drop.
    node_a.graceful_stop()
    ban_db_path = node_a.ckb_dir / "data" / "network" / "peer_store" / "ban_list.db"
    assert ban_db_path.is_file() and ban_db_path.stat().st_size > 0

    restart_offset = _log_size(node_a)
    node_a.start_again()
    _wait_exit_signal_ready(node_a, restart_offset)

    snap_after = node_a.asserter.capture()
    node_a.asserter.assert_schemas(snap_after)
    banned_after = _index_banned_by_address(snap_after.banned)
    assert banned_after == banned_before, (
        f"INV-NET-02 mismatch across graceful restart: "
        f"before={banned_before!r}, after={banned_after!r}"
    )

    # Persisted 127.0.0.1/32 ban must still reject incoming dial from node_b.
    _assert_banned_dial_rejected(node_a, node_b)

    # (b) clear_banned_addresses + second graceful restart: old bans must not resurrect.
    assert (
        assert_jsonrpc_result(node_a.client.call_full("clear_banned_addresses", []))
        is None
    )
    assert node_a.client.get_banned_addresses() == []

    clear_offset = _log_size(node_a)
    node_a.graceful_restart()
    _wait_exit_signal_ready(node_a, clear_offset)

    snap_cleared = node_a.asserter.capture()
    node_a.asserter.assert_schemas(snap_cleared)
    assert snap_cleared.banned == []

    # Reconnection and sync immediately succeed after cleared ban survives restart.
    connect_pair(node_a, node_b)
    assert mine_blocks(node_b, 1) == 3
    wait_sync_tip(node_a, 3, expected_hash=node_b.client.get_tip_header()["hash"])
    node_a.asserter.assert_inv_net_01_pair(
        node_a.asserter.capture(), node_b.asserter.capture()
    )


# TEST-MAP: NET-ST-02
@pytest.mark.atomic_ids("NET-ST-02")
def test_net_st_02_ban_list_sigkill_loses_unflushed_delta(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-ST-02: SIGKILL skips Drop flush, losing in-memory delta without DB corruption."""
    node = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_st02",
            premine_blocks=0,
            ckb_config_overrides=_isolated_net_overrides(),
        )
    )
    _wait_exit_signal_ready(node)

    # Flush one baseline entry via graceful restart so ban_list.db exists on disk.
    assert (
        assert_jsonrpc_result(
            node.client.call_full(
                "set_ban",
                ["198.51.100.10", "insert", "0x36ee80", False, "flushed-baseline"],
            )
        )
        is None
    )
    graceful_offset = _log_size(node)
    node.graceful_restart()
    _wait_exit_signal_ready(node, graceful_offset)
    assert_banned_entry(
        node.client.get_banned_addresses(),
        "198.51.100.10/32",
        expected_reason="flushed-baseline",
    )

    # Add an in-memory delta (well before 1h DEFAULT_DUMP_INTERVAL) and immediately SIGKILL.
    assert (
        assert_jsonrpc_result(
            node.client.call_full(
                "set_ban",
                ["198.51.100.20", "insert", "0x36ee80", False, "unflushed-delta"],
            )
        )
        is None
    )
    assert_banned_entry(
        node.client.get_banned_addresses(),
        "198.51.100.20/32",
        expected_reason="unflushed-delta",
    )

    kill_offset = _log_size(node)
    node.kill_and_restart()
    _wait_exit_signal_ready(node, kill_offset)

    snap_after = node.asserter.capture()
    node.asserter.assert_schemas(snap_after)
    assert_banned_entry(
        snap_after.banned,
        "198.51.100.10/32",
        expected_reason="flushed-baseline",
    )
    assert_not_banned(snap_after.banned, "198.51.100.20/32")
    restart_log = _read_log_since(node, kill_offset).lower()
    assert "corrupt" not in restart_log and "failed to load ban list" not in restart_log


# ===========================================================================
# NET-ST-03: node_id Stability & secret_key (0o400) Regeneration
# ===========================================================================


# TEST-MAP: NET-ST-03
@pytest.mark.atomic_ids("NET-ST-03")
def test_net_st_03_node_id_persistence_and_secret_key_regeneration(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-ST-03: node_id stays constant across restart and regenerates if secret_key is deleted."""
    node = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_st03",
            premine_blocks=0,
            ckb_config_overrides=_isolated_net_overrides(),
        )
    )
    _wait_exit_signal_ready(node)

    info_initial = assert_local_node_info(node.client.local_node_info())
    initial_id = info_initial["node_id"]
    secret_key_path = node.ckb_dir / "data" / "network" / "secret_key"
    assert secret_key_path.is_file()
    assert stat.S_IMODE(secret_key_path.stat().st_mode) == 0o400
    initial_key_bytes = secret_key_path.read_bytes()
    assert initial_key_bytes

    # Normal graceful restart keeps secret_key and node_id strictly identical.
    restart_offset = _log_size(node)
    node.graceful_restart()
    _wait_exit_signal_ready(node, restart_offset)

    info_restarted = assert_local_node_info(node.client.local_node_info())
    assert info_restarted["node_id"] == initial_id
    assert secret_key_path.read_bytes() == initial_key_bytes

    # Deleting secret_key while stopped regenerates a 0o400 key and distinct node_id.
    node.graceful_stop()
    secret_key_path.unlink()
    assert not secret_key_path.exists()

    regen_offset = _log_size(node)
    node.start_again()
    _wait_exit_signal_ready(node, regen_offset)

    assert secret_key_path.is_file()
    assert stat.S_IMODE(secret_key_path.stat().st_mode) == 0o400
    assert secret_key_path.read_bytes() != initial_key_bytes

    info_regen = assert_local_node_info(node.client.local_node_info())
    regen_id = info_regen["node_id"]
    assert regen_id != initial_id
    dialable = select_dialable_p2p_address(info_regen, fallback_port=node.p2p_port)
    assert dialable.endswith(f"/p2p/{regen_id}")


# ===========================================================================
# NET-ST-04: Disconnect -> Fork (12 vs 15) -> Recover -> Reorg Convergence
# ===========================================================================


# TEST-MAP: NET-ST-04
@pytest.mark.atomic_ids("NET-ST-04")
def test_net_st_04_disconnect_fork_recover_reorg_convergence(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-ST-04 (E2E-03): Dual-node isolation, 12 vs 15 fork, reconnect, and reorg convergence."""
    node_a = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_st04_a",
            premine_blocks=10,
            ckb_config_overrides=_isolated_net_overrides(
                ckb_block_assembler_message="0x01"
            ),
        )
    )
    node_b = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_st04_b",
            premine_blocks=0,
            ckb_config_overrides=_isolated_net_overrides(
                ckb_block_assembler_message="0x02"
            ),
        )
    )

    # IBD follower node_b dials source node_a (outbound) to sync height 10.
    connect_pair(node_b, node_a)
    hash_10 = node_a.client.get_tip_header()["hash"]
    wait_sync_tip(node_b, 10, expected_hash=hash_10)
    node_b.asserter.assert_inv_net_04_sync(
        node_b.asserter.capture(),
        SyncOracleSpec(
            expect_ibd=False,
            expect_p2p_synced=True,
            expect_default_quantiles=True,
            expected_tip_number=10,
            expected_tip_hash=hash_10,
        ),
    )

    # Disable network active on both (connections remain intact until remove_node).
    assert (
        assert_jsonrpc_result(node_a.client.call_full("set_network_active", [False]))
        is None
    )
    assert (
        assert_jsonrpc_result(node_b.client.call_full("set_network_active", [False]))
        is None
    )
    snap_a_paused = node_a.asserter.capture()
    snap_b_paused = node_b.asserter.capture()
    node_a.asserter.assert_inv_net_03_active(snap_a_paused, False)
    node_b.asserter.assert_inv_net_03_active(snap_b_paused, False)
    assert len(snap_a_paused.peers) == 1 and len(snap_b_paused.peers) == 1

    disconnect_pair(node_a, node_b)
    wait_peer_count(node_a, 0)
    wait_peer_count(node_b, 0)

    # Create controlled fork: A mines short chain (12), B mines longer chain (15).
    assert mine_blocks(node_a, 2) == 12
    assert mine_blocks(node_b, 5) == 15
    hash_a11 = node_a.client.get_block_hash("0xb")
    hash_b11 = node_b.client.get_block_hash("0xb")
    hash_a12 = node_a.client.get_tip_header()["hash"]
    hash_b15 = node_b.client.get_tip_header()["hash"]
    assert hash_a11 != hash_b11, "Expected divergent block 11 hashes on fork"
    assert hash_a12 != node_b.client.get_block_hash("0xc")

    # Re-enable network active and reconnect; A must reorg onto B's height-15 chain.
    assert (
        assert_jsonrpc_result(node_a.client.call_full("set_network_active", [True]))
        is None
    )
    assert (
        assert_jsonrpc_result(node_b.client.call_full("set_network_active", [True]))
        is None
    )
    connect_pair(node_a, node_b)
    wait_sync_tip(node_a, 15, expected_hash=hash_b15, timeout=30.0)

    id_b = node_b.client.local_node_info()["node_id"]
    _wait_peer_common_header(node_a, id_b, hash_b15, 15)

    snap_a_final = node_a.asserter.capture()
    snap_b_final = node_b.asserter.capture()
    node_a.asserter.assert_schemas(snap_a_final)
    node_b.asserter.assert_schemas(snap_b_final)
    node_a.asserter.assert_inv_net_01_pair(snap_a_final, snap_b_final)
    node_a.asserter.assert_inv_net_03_active(snap_a_final, True)
    node_b.asserter.assert_inv_net_03_active(snap_b_final, True)
    node_a.asserter.assert_inv_net_04_sync(
        snap_a_final,
        SyncOracleSpec(
            expect_ibd=False,
            expect_p2p_synced=True,
            expect_default_quantiles=True,
            expected_tip_number=15,
            expected_tip_hash=hash_b15,
        ),
    )
    node_b.asserter.assert_inv_net_04_sync(
        snap_b_final,
        SyncOracleSpec(
            expect_ibd=False,
            expect_default_quantiles=True,
            expected_tip_number=15,
            expected_tip_hash=hash_b15,
        ),
    )
    assert snap_b_final.sync_state["unverified_tip_hash"] == hash_b15
    assert int(snap_b_final.sync_state["orphan_blocks_count"], 16) == 0
    assert int(snap_b_final.sync_state["inflight_blocks_count"], 16) == 0
    assert node_a.client.get_block_hash("0xb") == hash_b11
    assert node_a.client.get_block_hash("0xc") == node_b.client.get_block_hash("0xc")
    assert node_a.client.get_block_hash("0xc") != hash_a12


# ===========================================================================
# NET-ST-07: 3-Node Linear Topology (A <-> B <-> C) Block & Tx Relay
# ===========================================================================


def _assert_linear_topology(
    node_a: ManagedNetNode,
    node_b: ManagedNetNode,
    node_c: ManagedNetNode,
    *,
    check_pair_symmetry: bool = False,
) -> None:
    snap_a = node_a.asserter.capture()
    snap_b = node_b.asserter.capture()
    snap_c = node_c.asserter.capture()
    assert int(snap_a.local_info["connections"], 16) == 1
    assert int(snap_b.local_info["connections"], 16) == 2
    assert int(snap_c.local_info["connections"], 16) == 1
    id_a = snap_a.local_info["node_id"]
    id_c = snap_c.local_info["node_id"]
    assert all(p["node_id"] != id_c for p in snap_a.peers)
    assert all(p["node_id"] != id_a for p in snap_c.peers)
    if check_pair_symmetry:
        node_b.asserter.assert_inv_net_01_pair(snap_b, snap_a)
        node_c.asserter.assert_inv_net_01_pair(snap_c, snap_b)


def _assert_three_node_committed(
    nodes: Tuple[ManagedNetNode, ManagedNetNode, ManagedNetNode],
    tx_hash: str,
) -> None:
    """Reconcile source A & followers B/C sync_state, drained pools, and committed tx."""
    node_a, node_b, node_c = nodes
    committed_tip = node_a.client.get_tip_header()
    committed_height = int(committed_tip["number"], 16)
    committed_hash = committed_tip["hash"]
    wait_sync_tip(node_b, committed_height, expected_hash=committed_hash)
    wait_sync_tip(node_c, committed_height, expected_hash=committed_hash)

    snap_a = node_a.asserter.capture()
    node_a.asserter.assert_inv_net_04_sync(
        snap_a,
        SyncOracleSpec(
            expect_ibd=False,
            expect_default_quantiles=True,
            expected_tip_number=committed_height,
            expected_tip_hash=committed_hash,
        ),
    )
    assert snap_a.sync_state["tip_hash"] == committed_hash
    assert snap_a.sync_state["unverified_tip_hash"] == committed_hash
    assert int(snap_a.sync_state["tip_number"], 16) == committed_height
    for follower in (node_b, node_c):
        follower.asserter.assert_inv_net_04_sync(
            follower.asserter.capture(),
            SyncOracleSpec(
                expect_ibd=False,
                expect_p2p_synced=True,
                expect_default_quantiles=True,
                expected_tip_number=committed_height,
                expected_tip_hash=committed_hash,
            ),
        )

    committed_block_hashes: Set[str] = set()
    for node in nodes:
        wait_until(
            lambda n=node: not _tx_pool_hashes(n.client),
            timeout=10.0,
            desc="tx pool drained after commit",
        )
        committed = node.client.get_transaction(tx_hash)
        assert committed["tx_status"]["status"] == "committed"
        committed_block_hashes.add(committed["tx_status"]["block_hash"])
    assert len(committed_block_hashes) == 1


def _peer_has_protocol(node: ManagedNetNode, peer_id: str, proto_id: int) -> bool:
    return any(
        peer.get("node_id") == peer_id
        and any(int(p["id"], 16) == proto_id for p in peer.get("protocols", []))
        for peer in node.client.get_peers()
    )


def _wait_linear_relay_ready(
    node_a: ManagedNetNode,
    node_b: ManagedNetNode,
    node_c: ManagedNetNode,
) -> None:
    """Wait until followers exit IBD and `/ckb/relay3` is open on both A<->B and B<->C."""
    id_a = node_a.client.local_node_info()["node_id"]
    id_b = node_b.client.local_node_info()["node_id"]
    id_c = node_c.client.local_node_info()["node_id"]
    links = (
        (node_a, id_b),
        (node_b, id_a),
        (node_b, id_c),
        (node_c, id_b),
    )

    def _ready() -> bool:
        if node_b.client.sync_state()["ibd"] or node_c.client.sync_state()["ibd"]:
            return False
        return all(
            _peer_has_protocol(local, remote_id, RELAY3_PROTOCOL_ID)
            for local, remote_id in links
        )

    wait_until(
        _ready,
        timeout=20.0,
        desc="linear A<->B<->C followers exit IBD and open /ckb/relay3",
    )


# TEST-MAP: NET-ST-07
@pytest.mark.atomic_ids("NET-ST-07")
def test_net_st_07_three_node_linear_relay_blocks_and_tx(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-ST-07: Blocks and txs propagate A -> B -> C without direct A <-> C link."""
    node_a, node_b, node_c = net_custom_node_factory.create_cluster(
        [
            NetNodeSpec(
                name="net_st07_a",
                premine_blocks=2,
                ckb_config_overrides=_isolated_net_overrides(),
            ),
            NetNodeSpec(
                name="net_st07_b",
                premine_blocks=0,
                ckb_config_overrides=_isolated_net_overrides(),
            ),
            NetNodeSpec(
                name="net_st07_c",
                premine_blocks=0,
                ckb_config_overrides=_isolated_net_overrides(),
            ),
        ]
    )

    # Followers dial upstream (B -> A, then C -> B) so IBD nodes hold outbound sync peers.
    connect_pair(node_b, node_a)
    hash_2 = node_a.client.get_tip_header()["hash"]
    wait_sync_tip(node_b, 2, expected_hash=hash_2)
    connect_pair(node_c, node_b)
    wait_sync_tip(node_c, 2, expected_hash=hash_2)
    _assert_linear_topology(node_a, node_b, node_c, check_pair_symmetry=True)
    _wait_linear_relay_ready(node_a, node_b, node_c)

    # 1. Block relay A -> B -> C (mine block-by-block so each hop traverses live
    # CompactBlock relay instead of a sub-30ms burst forcing middle node B onto
    # non-relaying SyncProtocol::BlockProcess)
    for expected_height in (3, 4, 5):
        assert mine_blocks(node_a, 1) == expected_height
        expected_hash = node_a.client.get_tip_header()["hash"]
        wait_sync_tip(node_b, expected_height, expected_hash=expected_hash)
        wait_sync_tip(node_c, expected_height, expected_hash=expected_hash)
    hash_5 = node_a.client.get_tip_header()["hash"]
    for follower in (node_b, node_c):
        follower.asserter.assert_inv_net_04_sync(
            follower.asserter.capture(),
            SyncOracleSpec(
                expect_ibd=False,
                expect_p2p_synced=True,
                expect_default_quantiles=True,
                expected_tip_number=5,
                expected_tip_hash=hash_5,
            ),
        )

    # 2. Transaction relay A -> B -> C (pure-Python signed transfer tx)
    dev_ctx = discover_dev_context(node_a.client)
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            fee=10_000,
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx_hash = node_a.client.send_transaction(tx_dict)
    assert_hex_h256(tx_hash, "relayed_tx_hash")

    wait_until(
        lambda: tx_hash in _tx_pool_hashes(node_a.client),
        timeout=15.0,
        desc="tx present in source node A pool",
    )
    wait_until(
        lambda: tx_hash in _tx_pool_hashes(node_b.client),
        timeout=15.0,
        desc="tx relayed to middle node B",
    )
    wait_until(
        lambda: tx_hash in _tx_pool_hashes(node_c.client),
        timeout=15.0,
        desc="tx relayed through B to leaf node C",
    )
    for node in (node_a, node_b, node_c):
        assert tx_hash in _tx_pool_hashes(node.client)
    tx_on_c = node_c.client.get_transaction(tx_hash)
    assert tx_on_c is not None
    assert tx_on_c["tx_status"]["status"] in ("pending", "proposed")

    # 3. Commit relayed tx on A deterministically and verify full 3-node convergence.
    mine_tx_to_state(node_a.client, tx_hash, "committed")
    _assert_three_node_committed((node_a, node_b, node_c), tx_hash)

    _assert_linear_topology(node_a, node_b, node_c, check_pair_symmetry=True)


# ===========================================================================
# NET-OUT-22: sync_state Non-Zero min_chain_work & assume_valid_target
# ===========================================================================


# TEST-MAP: NET-OUT-22
@pytest.mark.atomic_ids("NET-OUT-22")
def test_net_out_22_sync_state_nonzero_min_chain_work_and_assume_valid_target(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-OUT-22: Verify non-zero Uint128 min_chain_work and assume_valid_target flags."""
    # (a) Offline bundled mainnet node at tip=0 exposes real non-zero min_chain_work
    #     and non-zero assume_valid_target with both *_reached flags False.
    #     Note: IntegrationTest RPC module requires Dummy PoW, so omit it for mainnet.
    mainnet_node = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_out22_mainnet",
            premine_blocks=0,
            ckb_config_overrides=_isolated_net_overrides(
                ckb_chain_spec='{ bundled = "specs/mainnet.toml" }',
                ckb_rpc_modules=_NON_INTEGRATION_RPC_MODULES,
                ckb_network_bootnodes=[],
                ckb_network_dns_seeds=[],
            ),
        )
    )
    snap_main = mainnet_node.asserter.capture()
    mainnet_node.asserter.assert_schemas(snap_main)
    main_min_work = assert_hex_uint(
        snap_main.sync_state["min_chain_work"],
        "mainnet.sync_state.min_chain_work",
        max_bits=128,
    )
    assert main_min_work > 0, f"Expected non-zero mainnet min_chain_work: {snap_main}"
    assert snap_main.sync_state["min_chain_work_reached"] is False
    main_assume_target = assert_hex_h256(
        snap_main.sync_state["assume_valid_target"],
        "mainnet.sync_state.assume_valid_target",
    )
    assert main_assume_target != NULL_H256
    assert snap_main.sync_state["assume_valid_target_reached"] is False
    mainnet_node.asserter.assert_inv_net_04_sync(
        snap_main,
        SyncOracleSpec(
            expect_ibd=True,
            expect_default_quantiles=True,
            expected_tip_number=0,
            expect_min_chain_work_reached=False,
            expect_assume_valid_reached=False,
        ),
    )

    # (b) Dev node baseline (0x0 / NULL_H256 / True / True) vs explicit CLI target.
    dev_node = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_out22_dev",
            premine_blocks=0,
            ckb_config_overrides=_isolated_net_overrides(),
        )
    )
    _wait_exit_signal_ready(dev_node)
    snap_dev_default = dev_node.asserter.capture()
    assert snap_dev_default.sync_state["min_chain_work"] == "0x0"
    assert snap_dev_default.sync_state["min_chain_work_reached"] is True
    assert snap_dev_default.sync_state["assume_valid_target"] == NULL_H256
    assert snap_dev_default.sync_state["assume_valid_target_reached"] is True

    dev_node.graceful_stop()
    _start_node_with_assume_valid_target(dev_node, _CUSTOM_ASSUME_VALID_TARGET)
    snap_dev_custom = dev_node.asserter.capture()
    dev_node.asserter.assert_schemas(snap_dev_custom)
    assert snap_dev_custom.sync_state["assume_valid_target"] == (
        _CUSTOM_ASSUME_VALID_TARGET
    )
    assert snap_dev_custom.sync_state["assume_valid_target_reached"] is False
    assert snap_dev_custom.sync_state["min_chain_work"] == "0x0"
    assert snap_dev_custom.sync_state["min_chain_work_reached"] is True
    dev_node.asserter.assert_inv_net_04_sync(
        snap_dev_custom,
        SyncOracleSpec(
            expect_ibd=True,
            expect_default_quantiles=True,
            expected_tip_number=0,
            expect_min_chain_work_reached=True,
            expect_assume_valid_reached=False,
        ),
    )


# ===========================================================================
# NET-OUT-29: Cross-Chain Identify Auto-Ban (5-Minute Exact Duration)
# ===========================================================================


# TEST-MAP: NET-OUT-29
@pytest.mark.atomic_ids("NET-OUT-29")
def test_net_out_29_cross_chain_identify_auto_ban(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-OUT-29: Dialing a different-genesis node triggers Identify disconnect & 5m auto-ban."""
    node_a = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_out29_chain_a",
            premine_blocks=0,
            ckb_config_overrides=_isolated_net_overrides(),
        )
    )
    node_x = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_out29_chain_x",
            premine_blocks=0,
            genesis_message="alt-chain-net-out-29-genesis",
            ckb_config_overrides=_isolated_net_overrides(),
        )
    )

    assert node_a.client.get_block_hash("0x0") != node_x.client.get_block_hash("0x0")
    assert node_a.client.get_banned_addresses() == []

    x_info = node_x.client.local_node_info()
    x_addr = select_dialable_p2p_address(x_info, fallback_port=node_x.p2p_port)
    assert (
        assert_jsonrpc_result(
            node_a.client.call_full("add_node", [x_info["node_id"], x_addr])
        )
        is None
    )

    ban_entry = wait_banned_contains(node_a, "127.0.0.1", timeout=15.0)
    assert_banned_addr_schema(ban_entry)
    assert ban_entry["address"] == "127.0.0.1/32"
    assert ban_entry["ban_reason"] == _CROSS_CHAIN_BAN_REASON
    created_at = assert_hex_uint(ban_entry["created_at"], "ban_entry.created_at")
    ban_until = assert_hex_uint(ban_entry["ban_until"], "ban_entry.ban_until")
    assert ban_until - created_at == _CROSS_CHAIN_BAN_DURATION_MS, (
        f"Expected exact 5m ({_CROSS_CHAIN_BAN_DURATION_MS}ms) Identify auto-ban "
        f"(no FIND-NET-01 double-add), got {ban_until - created_at}ms"
    )

    wait_peer_count(node_a, 0)
    wait_peer_count(node_x, 0)
    snap_a = node_a.asserter.capture()
    node_a.asserter.assert_schemas(snap_a)
    node_a.asserter.assert_inv_net_01_local(snap_a)
    node_a.asserter.assert_inv_net_02_banned(
        snap_a, "127.0.0.1/32", expected_reason=_CROSS_CHAIN_BAN_REASON
    )


# ===========================================================================
# NET-ST-11: Multi-Threaded Concurrent Net RPC Reads & Topology Mutations
# ===========================================================================


@dataclass(frozen=True)
class _ConcurrencyTarget:
    rpc_url: str
    peer_id: str
    peer_addr: str
    stop_event: threading.Event


def _validate_net_read_sweep(client: RPCClient) -> int:
    info = assert_jsonrpc_result(client.call_full("local_node_info", []))
    assert_local_node_info(info)

    peers = assert_jsonrpc_result(client.call_full("get_peers", []))
    assert isinstance(peers, list), f"get_peers must return list: {peers!r}"
    for peer in peers:
        assert_remote_node_schema(
            peer, allow_empty_addresses=True, allow_unknown_version=True
        )

    state = assert_jsonrpc_result(client.call_full("sync_state", []))
    assert_sync_state_schema(state)

    banned = assert_jsonrpc_result(client.call_full("get_banned_addresses", []))
    assert isinstance(
        banned, list
    ), f"get_banned_addresses must return list: {banned!r}"
    for entry in banned:
        assert_banned_addr_schema(entry)

    return 4


def _reader_worker(rpc_url: str, stop_event: threading.Event, min_sweeps: int) -> int:
    client = RPCClient(rpc_url)
    calls = 0
    sweeps = 0
    while sweeps < min_sweeps or not stop_event.is_set():
        calls += _validate_net_read_sweep(client)
        sweeps += 1
    return calls


def _mutator_worker(target: _ConcurrencyTarget, rounds: int) -> int:
    client = RPCClient(target.rpc_url)
    ops: Tuple[Tuple[str, List[Any]], ...] = (
        ("ping_peers", []),
        (
            "set_ban",
            ["192.0.2.55", "insert", "0x36ee80", False, "concurrent-race"],
        ),
        ("clear_banned_addresses", []),
        ("set_network_active", [False]),
        ("set_network_active", [True]),
        ("remove_node", [target.peer_id]),
        ("add_node", [target.peer_id, target.peer_addr]),
    )
    calls = 0
    try:
        for _ in range(rounds):
            for method, params in ops:
                assert assert_jsonrpc_result(client.call_full(method, params)) is None
                calls += 1
    finally:
        target.stop_event.set()
    return calls


def _verify_post_storm_consistency(
    node_a: ManagedNetNode, node_b: ManagedNetNode
) -> None:
    assert (
        assert_jsonrpc_result(node_a.client.call_full("set_network_active", [True]))
        is None
    )
    assert (
        assert_jsonrpc_result(node_a.client.call_full("clear_banned_addresses", []))
        is None
    )
    disconnect_pair(node_a, node_b)
    connect_pair(node_a, node_b)

    # connect_pair returns once both peers appear in get_peers(), which can be
    # before Identify finishes; until then the peer version is "unknown", and
    # assert_schemas rejects that in steady state. Wait for both sides.
    # The concurrent-read phase above still allows unknown version on purpose.
    a_id = node_a.client.local_node_info()["node_id"]
    b_id = node_b.client.local_node_info()["node_id"]

    def _identified(node: ManagedNetNode, peer_id: str) -> bool:
        return any(
            peer.get("node_id") == peer_id and peer.get("version") != "unknown"
            for peer in node.client.get_peers()
        )

    wait_until(
        lambda: _identified(node_a, b_id) and _identified(node_b, a_id),
        timeout=15.0,
        desc="both peers identified (version != unknown) on both sides",
    )
    snap_a = node_a.asserter.capture()
    snap_b = node_b.asserter.capture()
    node_a.asserter.assert_schemas(snap_a)
    node_a.asserter.assert_inv_net_01_pair(snap_a, snap_b)
    node_a.asserter.assert_inv_net_03_active(snap_a, True)
    node_a.asserter.assert_inv_net_04_sync(
        snap_a,
        SyncOracleSpec(
            expect_ibd=False,
            expect_default_quantiles=True,
            expected_tip_number=2,
        ),
    )


# TEST-MAP: NET-ST-11
@pytest.mark.atomic_ids("NET-ST-11")
def test_net_st_11_concurrent_net_rpc_reads_and_topology_mutations(
    net_custom_node_factory: NetNodeFactory,
) -> None:
    """NET-ST-11: 4 concurrent reader threads + interleaved mutations yield zero errors/tears."""
    node_a = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_st11_a",
            premine_blocks=2,
            ckb_config_overrides=_isolated_net_overrides(),
        )
    )
    node_b = net_custom_node_factory.create(
        NetNodeSpec(
            name="net_st11_b",
            premine_blocks=2,
            ckb_config_overrides=_isolated_net_overrides(),
        )
    )
    b_addr = connect_pair(node_a, node_b)
    target = _ConcurrencyTarget(
        rpc_url=node_a.rpc_url,
        peer_id=node_b.client.local_node_info()["node_id"],
        peer_addr=b_addr,
        stop_event=threading.Event(),
    )
    with ThreadPoolExecutor(max_workers=5) as pool:
        reader_futures = [
            pool.submit(_reader_worker, node_a.rpc_url, target.stop_event, 20)
            for _ in range(4)
        ]
        mutator_future = pool.submit(_mutator_worker, target, 4)

        mutator_calls = mutator_future.result(timeout=30.0)
        reader_calls = sum(fut.result(timeout=30.0) for fut in reader_futures)

    assert mutator_calls == 28
    assert reader_calls >= 320
    _verify_post_storm_consistency(node_a, node_b)
