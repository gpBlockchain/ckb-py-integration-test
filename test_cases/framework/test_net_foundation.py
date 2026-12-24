# pylint: disable=too-many-lines
"""Foundation unit tests, template checks & real CKB dual-node smoke for Domain 4 (4.B.0).

Covers:
1. Offline unit & adversarial mutation tests for `framework/net_asserter.py`
   (`INV-NET-01` .. `INV-NET-07`, strict `\\A...\\Z` wire validators, `AssertionError`
   enforcement, and `select_dialable_p2p_address`).
2. Backward-compatibility & optional variable rendering tests for both
   `source/template/ckb/v200/ckb.toml.j2` and `source/template/ckb/v210/ckb.toml.j2`.
3. Real CKB dual-node & custom-factory smoke tests verifying connection symmetry,
   P2P sync, `ping_peers`, `set_network_active`, `set_ban`/`clear_banned_addresses`,
   custom `[network]` config, graceful restart, and cross-chain auto-ban.

Note: Deliberately does NOT carry any `NET-*` business atomic IDs (reserved for 4.B.1..4.B.6).
"""

from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
import threading
import time
from typing import Any, Dict, List
from unittest.mock import Mock

from jinja2 import Environment, FileSystemLoader, select_autoescape
import pytest
import requests
import toml

from framework.light_fixture import ChildProcessExitedError, find_free_port
from framework.net_asserter import (
    ACTIVE_PROTOCOLS,
    DEFAULT_TIME_QUANTILES,
    DISCOVERY_PROTOCOL_ID,
    FEELER_PROTOCOL_ID,
    IDENTIFY_PROTOCOL_ID,
    MAX_LOCAL_ADDRS,
    NULL_H256,
    SYNC_PROTOCOL_ID,
    U64_MAX,
    NetAsserter,
    NetSnapshot,
    QuotaSpec,
    SyncOracleSpec,
    assert_ban_double_add_formula,
    assert_banned_entry,
    assert_cidr_or_ip,
    assert_cross_transport_equal,
    assert_hex_h256,
    assert_hex_uint,
    assert_local_node_info,
    assert_multiaddr,
    assert_net_disabled_error,
    assert_network_active_state,
    assert_not_banned,
    assert_peer_id,
    assert_peers_consistent_with_local_info,
    assert_quota_and_protocols,
    assert_remote_node_schema,
    assert_sync_state_consistent,
    assert_sync_state_schema,
    select_dialable_p2p_address,
)
from framework.rpc import RPCClient
from framework.util import get_ckb_configs, get_project_root, to_json, to_remove_str
from test_cases.net_v2.conftest import (
    ManagedNetNode,
    NetDualNodes,
    NetNodeFactory,
    NetNodeSpec,
    connect_pair,
    disconnect_pair,
    mine_blocks,
    wait_banned_count,
    wait_peer_count,
    wait_peer_ping_rtt,
    wait_sync_tip,
    wait_until,
)

pytestmark = [pytest.mark.foundation, pytest.mark.domain_net]

_PEER_A = "QmUsZHPbjjzU627UZFt4k8j6ycEcNvXRnVGxCPKqwbAfQS"
_PEER_B = "QmYyQSo1c1Ym7orWxLYvCrM2EmxFTANf8wXmmE7DWjhx5N"
_PEER_C = "QmQCU2EcMqAqQPR2i9bChDtGNJchTbq5TbXJJ16u19uLTa"
_PEER_D = "QmQNXwNLoaKqx9z5fQ3tkCVtDAwR3dCCaF2mZG75nTLoN9"
_TIP_HASH = "0x" + "ab" * 32
_GENESIS_HASH = "0x" + "11" * 32


def _make_local_info(
    node_id: str = _PEER_A,
    port: int = 18115,
    connections: int = 0,
    active: bool = True,
) -> Dict[str, Any]:
    return {
        "version": "0.210.0 (2488774 2026-11-05)",
        "node_id": node_id,
        "active": active,
        "addresses": [
            {"address": f"/ip4/127.0.0.1/tcp/{port}/p2p/{node_id}", "score": "0x1"}
        ],
        "protocols": [
            {"id": hex(pid), "name": name, "support_versions": ["3"]}
            for pid, name in ACTIVE_PROTOCOLS.items()
        ],
        "connections": hex(connections),
    }


def _make_remote_peer(
    node_id: str = _PEER_B,
    is_outbound: bool = True,
    port: int = 18116,
    with_discovery: bool = True,
) -> Dict[str, Any]:
    protos = [
        {"id": hex(IDENTIFY_PROTOCOL_ID), "version": "3"},
        {"id": hex(SYNC_PROTOCOL_ID), "version": "3"},
    ]
    if with_discovery:
        protos.append({"id": hex(DISCOVERY_PROTOCOL_ID), "version": "3"})
    return {
        "version": "0.210.0 (2488774 2026-11-05)",
        "node_id": node_id,
        "addresses": [
            {"address": f"/ip4/127.0.0.1/tcp/{port}/p2p/{node_id}", "score": "0x1"}
        ],
        "is_outbound": is_outbound,
        "connected_duration": "0x3e8",
        "last_ping_duration": "0x5",
        "sync_state": {
            "best_known_header_hash": _TIP_HASH,
            "best_known_header_number": "0x5",
            "last_common_header_hash": _TIP_HASH,
            "last_common_header_number": "0x5",
            "unknown_header_list_size": "0x0",
            "inflight_count": "0x0",
            "can_fetch_count": "0x20",
        },
        "protocols": protos,
    }


def _make_sync_state(
    tip_num: int = 5,
    tip_hash: str = _TIP_HASH,
    best_num: int = 5,
    ibd: bool = False,
) -> Dict[str, Any]:
    return {
        "ibd": ibd,
        "assume_valid_target_reached": True,
        "assume_valid_target": NULL_H256,
        "min_chain_work_reached": True,
        "min_chain_work": "0x0",
        "best_known_block_number": hex(best_num),
        "best_known_block_timestamp": "0x18e00000000",
        "orphan_blocks_count": "0x0",
        "inflight_blocks_count": "0x0",
        "unverified_tip_number": hex(tip_num),
        "unverified_tip_hash": tip_hash,
        "tip_number": hex(tip_num),
        "tip_hash": tip_hash,
        "fast_time": hex(DEFAULT_TIME_QUANTILES[0]),
        "normal_time": hex(DEFAULT_TIME_QUANTILES[1]),
        "low_time": hex(DEFAULT_TIME_QUANTILES[2]),
    }


def _make_mock_rpc(
    tip_num: int = 5,
    tip_hash: str = _TIP_HASH,
    tip_ts: str = "0x18e00000000",
    ibd: bool = False,
) -> Mock:
    rpc = Mock()
    rpc.get_tip_header.return_value = {
        "number": hex(tip_num),
        "hash": tip_hash,
        "timestamp": tip_ts,
    }
    rpc.get_tip_block_number.return_value = tip_num
    rpc.get_blockchain_info.return_value = {"is_initial_block_download": ibd}
    return rpc


def _render_template(rel_path: str, extra: Dict[str, Any]) -> str:
    env = Environment(
        loader=FileSystemLoader(get_project_root()),
        autoescape=select_autoescape(["html", "xml"]),
    )
    env.filters["to_json"] = to_json
    env.filters["to_remove_str"] = to_remove_str
    base_cfg, _, _ = get_ckb_configs(8115, 8114)
    merged = {**base_cfg, **extra}
    return env.get_template(rel_path).render(**merged)


# ---------------------------------------------------------------------------
# 1. Offline wire validators & negative mutation tests (no CKB binary needed)
# ---------------------------------------------------------------------------


def test_wire_validators_strict_fullmatch_and_errors():
    assert assert_hex_uint("0x0", "zero") == 0
    assert assert_hex_uint("0xdeadbeef", "u64") == 0xDEADBEEF
    assert assert_hex_uint(hex(U64_MAX), "u64_max") == U64_MAX
    assert assert_hex_uint("0x" + "f" * 32, "u128_max", max_bits=128) == (1 << 128) - 1
    assert assert_hex_h256(_TIP_HASH) == _TIP_HASH
    assert assert_peer_id(_PEER_A) == _PEER_A
    assert assert_multiaddr(
        f"/ip4/127.0.0.1/tcp/8115/ws/p2p/{_PEER_A}", require_p2p=True
    )
    assert assert_multiaddr("/ip6/::1/tcp/8115") == "/ip6/::1/tcp/8115"
    assert assert_cidr_or_ip("192.0.2.1") == "192.0.2.1/32"
    assert assert_cidr_or_ip("192.0.2.5/24", require_prefix=True) == "192.0.2.5/24"
    assert (
        assert_cidr_or_ip(
            "2001:0db8:0000:0000:0000:0000:0000:0001/128", require_prefix=True
        )
        == "2001:db8::1/128"
    )

    for bad_uint in (
        "0x00",
        "0x01",
        "0X1",
        "0x1\n",
        "0xA",
        "1",
        "0x",
        "0x10000000000000000",
        0,
        True,
        None,
        [],
        {},
    ):
        with pytest.raises(AssertionError):
            assert_hex_uint(bad_uint, "bad_uint")

    for bad_h256 in ("0x" + "a" * 63, "0x" + "A" * 64, _TIP_HASH + "\n", 123, None, []):
        with pytest.raises(AssertionError):
            assert_hex_h256(bad_h256)

    for bad_peer in (
        "",
        "Qm123",
        _PEER_A[:-1],
        "1" * 46,
        "0" * 46,
        _PEER_A + "\n",
        f" {_PEER_A}",
        123,
        None,
        {},
    ):
        with pytest.raises(AssertionError):
            assert_peer_id(bad_peer)

    # Identity multihash (0x00, len=4, b"test" -> "1W9gxgj") is rejected by CKB/Tentacle
    with pytest.raises(AssertionError):
        assert_peer_id("1W9gxgj")

    for bad_ma in (
        "",
        "127.0.0.1:8115",
        "/ip4/127.0.0.1/tcp/8115/",
        "/ip4/127.0.0.1/tcp/0",
        "/ip4/127.0.0.1/tcp/70000",
        "/ip4/127.0.0.1/tcp/" + "9" * 5000,
        "/ip4/999.0.0.1/tcp/8115",
        "/ip6/fe80::1%eth0/tcp/8115",
        "/onion3/" + "a" * 56 + ":99999",
        f"/ip4/127.0.0.1/tcp/8115/p2p/{_PEER_A[:-1]}",
        f"/ip4/127.0.0.1/tcp/8115/p2p/{_PEER_A}\n",
        "/unknown/123",
        "/ip4/127.0.0.1/tcp",
        123,
        None,
    ):
        with pytest.raises(AssertionError):
            assert_multiaddr(bad_ma)

    assert assert_multiaddr("/onion3/" + "a" * 56 + ":8115")

    with pytest.raises(AssertionError):
        assert_multiaddr("/ip4/127.0.0.1/tcp/8115", require_p2p=True)

    for bad_cidr in (
        "",
        "192.0.2.1\n",
        " 192.0.2.1 ",
        "192.0.2.1/33",
        "2001:db8::1/129",
        "fe80::1%eth0",
        "fe80::1%eth0/128",
        "192.0.2.1/+24",
        "localhost",
        123,
        None,
    ):
        with pytest.raises(AssertionError):
            assert_cidr_or_ip(bad_cidr)

    with pytest.raises(AssertionError):
        assert_cidr_or_ip("192.0.2.1", require_prefix=True)


def test_assert_local_node_info_positive_and_mutations():
    valid = _make_local_info()
    assert (
        assert_local_node_info(valid, expected_active=True, expected_connections=0)
        is valid
    )

    mutations: List[Any] = [None, [], "bad"]
    for drop_key in (
        "version",
        "node_id",
        "active",
        "addresses",
        "protocols",
        "connections",
    ):
        copy = deepcopy(valid)
        copy.pop(drop_key)
        mutations.append(copy)

    extra_key = deepcopy(valid)
    extra_key["unexpected"] = 1
    mutations.append(extra_key)

    wrong_active = deepcopy(valid)
    wrong_active["active"] = "true"
    mutations.append(wrong_active)

    bad_score = deepcopy(valid)
    bad_score["addresses"][0]["score"] = "0xff"
    mutations.append(bad_score)

    wrong_peer_in_addr = deepcopy(valid)
    wrong_peer_in_addr["addresses"][0][
        "address"
    ] = f"/ip4/127.0.0.1/tcp/8115/p2p/{_PEER_B}"
    mutations.append(wrong_peer_in_addr)

    too_many_addrs = deepcopy(valid)
    too_many_addrs["addresses"] = [
        {"address": f"/ip4/198.51.100.{i}/tcp/8115/p2p/{_PEER_A}", "score": "0x1"}
        for i in range(1, MAX_LOCAL_ADDRS + 2)
    ]
    mutations.append(too_many_addrs)

    missing_sync = deepcopy(valid)
    missing_sync["protocols"] = [
        p for p in missing_sync["protocols"] if int(p["id"], 16) != SYNC_PROTOCOL_ID
    ]
    mutations.append(missing_sync)

    wrong_proto_name = deepcopy(valid)
    for proto in wrong_proto_name["protocols"]:
        if int(proto["id"], 16) == SYNC_PROTOCOL_ID:
            proto["name"] = "/ckb/not_syn"
    mutations.append(wrong_proto_name)

    empty_addrs = deepcopy(valid)
    empty_addrs["addresses"] = []
    mutations.append(empty_addrs)

    non_str_extra_key = deepcopy(valid)
    non_str_extra_key[123] = "non-str-key"
    mutations.append(non_str_extra_key)

    for mutated in mutations:
        with pytest.raises(AssertionError):
            assert_local_node_info(mutated)

    assert (
        assert_local_node_info(empty_addrs, allow_empty_addresses=True) is empty_addrs
    )

    with pytest.raises(AssertionError):
        assert_local_node_info(valid, expected_active=False)


def test_assert_peers_consistent_symmetry_and_mutations():
    info_a = _make_local_info(node_id=_PEER_A, port=18115, connections=1)
    info_b = _make_local_info(node_id=_PEER_B, port=18116, connections=1)
    peers_a = [_make_remote_peer(node_id=_PEER_B, is_outbound=True, port=18116)]
    peers_b = [_make_remote_peer(node_id=_PEER_A, is_outbound=False, port=18115)]

    assert_peers_consistent_with_local_info(
        info_a, peers_a, peer_local_info=info_b, peer_peers=peers_b
    )

    # BlockRelayOnly reports is_outbound=False on both sides and omits Discovery (0x1)
    br_peers_a = [
        _make_remote_peer(
            node_id=_PEER_B, is_outbound=False, port=18116, with_discovery=False
        )
    ]
    assert_peers_consistent_with_local_info(
        info_a,
        br_peers_a,
        peer_local_info=info_b,
        peer_peers=peers_b,
        is_block_relay_only=True,
    )

    # BlockRelayOnly with Discovery negotiated must fail
    br_with_disc = [
        _make_remote_peer(
            node_id=_PEER_B, is_outbound=False, port=18116, with_discovery=True
        )
    ]
    with pytest.raises(AssertionError):
        assert_peers_consistent_with_local_info(
            info_a,
            br_with_disc,
            peer_local_info=info_b,
            peer_peers=peers_b,
            is_block_relay_only=True,
        )

    # Asymmetric direction on normal edge (both True) must fail
    bad_peers_b = deepcopy(peers_b)
    bad_peers_b[0]["is_outbound"] = True
    with pytest.raises(AssertionError):
        assert_peers_consistent_with_local_info(
            info_a, peers_a, peer_local_info=info_b, peer_peers=bad_peers_b
        )

    # Connection count mismatch must fail
    wrong_count_a = _make_local_info(node_id=_PEER_A, port=18115, connections=2)
    with pytest.raises(AssertionError):
        assert_peers_consistent_with_local_info(wrong_count_a, peers_a)

    # Self-connection must fail
    self_peers = [_make_remote_peer(node_id=_PEER_A, is_outbound=True, port=18115)]
    with pytest.raises(AssertionError):
        assert_peers_consistent_with_local_info(info_a, self_peers)

    # Feeler protocol leaked into peer.protocols must fail
    feeler_peer = deepcopy(peers_a[0])
    feeler_peer["protocols"].append({"id": hex(FEELER_PROTOCOL_ID), "version": "3"})
    with pytest.raises(AssertionError):
        assert_remote_node_schema(feeler_peer)

    # Half-null PeerSyncState header pair must fail
    half_null_peer = deepcopy(peers_a[0])
    half_null_peer["sync_state"]["best_known_header_hash"] = None
    with pytest.raises(AssertionError):
        assert_remote_node_schema(half_null_peer)


def test_pair_snapshot_null_empty_addr_and_handshake_version_modes():
    """Verify M3 double-None snapshot, M7 empty remote addresses, and N2 handshake version."""
    info_a = _make_local_info(node_id=_PEER_A, port=18115, connections=1)
    info_b = _make_local_info(node_id=_PEER_B, port=18116, connections=1)
    peers_a = [_make_remote_peer(node_id=_PEER_B, is_outbound=True, port=18116)]
    peers_b = [_make_remote_peer(node_id=_PEER_A, is_outbound=False, port=18115)]

    # Empty remote addresses rejected by default, allowed with explicit opt-in (M7)
    empty_remote_addrs = deepcopy(peers_a[0])
    empty_remote_addrs["addresses"] = []
    with pytest.raises(AssertionError):
        assert_remote_node_schema(empty_remote_addrs)
    assert assert_remote_node_schema(empty_remote_addrs, allow_empty_addresses=True)

    # Steady state rejects "unknown" version; handshake opt-in allows it (N2)
    unknown_ver_peer = deepcopy(peers_a[0])
    unknown_ver_peer["version"] = "unknown"
    with pytest.raises(AssertionError):
        assert_remote_node_schema(unknown_ver_peer)
    assert assert_remote_node_schema(unknown_ver_peer, allow_unknown_version=True)

    # Explicit None pair args & double-None snapshot must fail with AssertionError (M3)
    with pytest.raises(AssertionError):
        assert_peers_consistent_with_local_info(
            info_a, peers_a, peer_local_info=None, peer_peers=None
        )
    asserter = NetAsserter(Mock())
    tip_hdr = {"number": "0x5", "hash": _TIP_HASH, "timestamp": "0x18e00000000"}
    valid_snap_a = NetSnapshot(
        local_info=info_a,
        peers=peers_a,
        banned=[],
        sync_state=_make_sync_state(),
        tip_header=tip_hdr,
        tip_number=5,
        blockchain_info={"is_initial_block_download": False},
    )
    none_snap_b: Any = NetSnapshot(
        local_info=None,  # type: ignore[arg-type]
        peers=None,  # type: ignore[arg-type]
        banned=[],
        sync_state=_make_sync_state(),
        tip_header={},
        tip_number=0,
        blockchain_info=None,
    )
    with pytest.raises(AssertionError):
        asserter.assert_inv_net_01_pair(valid_snap_a, none_snap_b)

    unknown_snap_a = NetSnapshot(
        local_info=info_a,
        peers=[unknown_ver_peer],
        banned=[],
        sync_state=_make_sync_state(),
        tip_header=tip_hdr,
        tip_number=5,
        blockchain_info={"is_initial_block_download": False},
    )
    valid_snap_b = NetSnapshot(
        local_info=info_b,
        peers=peers_b,
        banned=[],
        sync_state=_make_sync_state(),
        tip_header=tip_hdr,
        tip_number=5,
        blockchain_info={"is_initial_block_download": False},
    )
    with pytest.raises(AssertionError):
        asserter.assert_inv_net_01_pair(unknown_snap_a, valid_snap_b)
    asserter.assert_inv_net_01_pair(
        unknown_snap_a, valid_snap_b, allow_unknown_version=True
    )


def test_banned_assertions_and_double_add_formula():
    created_ms = 1_700_000_000_000
    arg_ms = created_ms + 60_000
    banned = [
        {
            "address": "192.0.2.1/32",
            "ban_until": hex(created_ms + arg_ms),
            "ban_reason": "test-ban",
            "created_at": hex(created_ms),
        },
        {
            "address": "2001:db8::1/128",
            "ban_until": hex(U64_MAX),
            "ban_reason": "",
            "created_at": hex(created_ms),
        },
    ]

    entry = assert_banned_entry(
        banned, "192.0.2.1", expected_reason="test-ban", min_ban_until=created_ms
    )
    assert entry["address"] == "192.0.2.1/32"
    assert_ban_double_add_formula(entry, arg_ms)
    assert_banned_entry(banned, "2001:0db8:0000:0000:0000:0000:0000:0001")
    assert_ban_double_add_formula(banned[1], U64_MAX)
    assert_not_banned(banned, "198.51.100.1")

    with pytest.raises(AssertionError):
        assert_banned_entry(banned, "192.0.2.1", expected_reason="wrong")
    with pytest.raises(AssertionError):
        assert_banned_entry(banned, "192.0.2.1", min_ban_until=U64_MAX)
    with pytest.raises(AssertionError):
        assert_banned_entry(banned, "192.0.2.1", min_ban_until=True)
    with pytest.raises(AssertionError):
        assert_not_banned(banned, "192.0.2.1")
    with pytest.raises(AssertionError):
        assert_ban_double_add_formula(entry, 60_000)

    # Malformed entry without /prefix must fail with AssertionError
    malformed = [
        {
            "address": "192.0.2.1",
            "ban_until": "0x1",
            "ban_reason": "",
            "created_at": "0x1",
        }
    ]
    with pytest.raises(AssertionError):
        assert_banned_entry(malformed, "192.0.2.1")


def test_sync_state_consistent_and_mutations():
    rpc = _make_mock_rpc(tip_num=5, tip_hash=_TIP_HASH, ibd=False)
    sync_st = _make_sync_state(tip_num=5, tip_hash=_TIP_HASH, best_num=5, ibd=False)
    peers = [_make_remote_peer(node_id=_PEER_B, is_outbound=True)]

    assert_sync_state_consistent(
        rpc,
        sync_st,
        peers=peers,
        spec=SyncOracleSpec(
            expect_ibd=False,
            expect_p2p_synced=True,
            expect_default_quantiles=True,
            expected_tip_number=5,
        ),
    )

    # Deprecated orphan_blocks_size must fail
    with_deprecated = {**sync_st, "orphan_blocks_size": "0x0"}
    with pytest.raises(AssertionError):
        assert_sync_state_schema(with_deprecated)

    # IBD mismatch vs blockchain_info must fail
    bad_ibd_rpc = _make_mock_rpc(tip_num=5, tip_hash=_TIP_HASH, ibd=True)
    with pytest.raises(AssertionError):
        assert_sync_state_consistent(bad_ibd_rpc, sync_st)

    # unverified_tip_number < tip_number must fail
    bad_unv = {**sync_st, "unverified_tip_number": "0x4"}
    with pytest.raises(AssertionError):
        assert_sync_state_consistent(rpc, bad_unv)

    # Quantile inversion (fast > normal) must fail
    bad_quantiles = {**sync_st, "fast_time": "0x5dc", "normal_time": "0x3e8"}
    with pytest.raises(AssertionError):
        assert_sync_state_consistent(rpc, bad_quantiles)

    # Isolated local mining (FIND-NET-12): best_known stays 0 while tip is 5
    isolated_st = _make_sync_state(tip_num=5, tip_hash=_TIP_HASH, best_num=0, ibd=False)
    assert_sync_state_consistent(
        rpc, isolated_st, spec=SyncOracleSpec(expected_best_known_number=0)
    )
    with pytest.raises(AssertionError):
        assert_sync_state_consistent(
            rpc, isolated_st, spec=SyncOracleSpec(expect_p2p_synced=True)
        )

    # Missing required blockchain_info evidence must fail with AssertionError (M5)
    none_bc_rpc = _make_mock_rpc(tip_num=5, tip_hash=_TIP_HASH, ibd=False)
    none_bc_rpc.get_blockchain_info.return_value = None
    with pytest.raises(AssertionError, match="blockchain_info"):
        assert_sync_state_consistent(none_bc_rpc, sync_st)
    assert_sync_state_consistent(
        none_bc_rpc, sync_st, spec=SyncOracleSpec(check_blockchain_info=False)
    )
    snap_missing_bc = NetSnapshot(
        local_info=_make_local_info(),
        peers=[],
        banned=[],
        sync_state=sync_st,
        tip_header={"number": "0x5", "hash": _TIP_HASH, "timestamp": "0x18e00000000"},
        tip_number=5,
        blockchain_info=None,
    )
    asserter = NetAsserter(Mock())
    with pytest.raises(AssertionError, match="blockchain_info"):
        asserter.assert_inv_net_04_sync(snap_missing_bc)
    asserter.assert_inv_net_04_sync(
        snap_missing_bc, SyncOracleSpec(check_blockchain_info=False)
    )


def test_inv_net_03_05_07_helpers_and_select_dialable_p2p_address():
    # INV-NET-03: active state & preserved peers (M5 missing peers & N1 unhashable IDs)
    info_paused = _make_local_info(node_id=_PEER_A, connections=1, active=False)
    peers = [_make_remote_peer(node_id=_PEER_B, is_outbound=True)]
    assert_network_active_state(
        info_paused, False, expected_peer_ids=[_PEER_B], peers=peers
    )
    with pytest.raises(AssertionError):
        assert_network_active_state(
            info_paused, False, expected_peer_ids=[_PEER_C], peers=peers
        )
    with pytest.raises(AssertionError, match="peers"):
        assert_network_active_state(info_paused, False, expected_peer_ids=[_PEER_B])
    with pytest.raises(AssertionError):
        assert_network_active_state(
            info_paused,
            False,
            expected_peer_ids=[["unhashable"]],  # type: ignore[list-item]
            peers=peers,
        )

    # INV-NET-05: quota enforcement & strict BlockRelayOnly separation (M4)
    assert_quota_and_protocols(
        info_paused,
        peers,
        QuotaSpec(max_peers=2, max_outbound_peers=1, disable_block_relay_only=True),
    )
    with pytest.raises(AssertionError):
        assert_quota_and_protocols(
            info_paused,
            peers,
            QuotaSpec(max_peers=1, max_outbound_peers=0, disable_block_relay_only=True),
        )
    info_two_in = _make_local_info(node_id=_PEER_A, connections=2)
    two_normal_inbound = [
        _make_remote_peer(node_id=_PEER_B, is_outbound=False, with_discovery=True),
        _make_remote_peer(node_id=_PEER_C, is_outbound=False, with_discovery=True),
    ]
    with pytest.raises(AssertionError, match="normal non-whitelist inbound"):
        assert_quota_and_protocols(
            info_two_in,
            two_normal_inbound,
            QuotaSpec(
                max_peers=2, max_outbound_peers=1, disable_block_relay_only=False
            ),
        )
    one_in_one_br = [
        _make_remote_peer(node_id=_PEER_B, is_outbound=False, with_discovery=True),
        _make_remote_peer(node_id=_PEER_C, is_outbound=False, with_discovery=False),
    ]
    assert_quota_and_protocols(
        info_two_in,
        one_in_one_br,
        QuotaSpec(
            max_peers=2,
            max_outbound_peers=1,
            disable_block_relay_only=False,
            block_relay_node_ids=(_PEER_C,),
        ),
    )

    # Positional 5-arg QuotaSpec compatibility (max_peers, max_outbound, disable_br, wl, req_proto)
    compat_spec = QuotaSpec(2, 1, False, (), True)
    assert compat_spec.require_mandatory_protocols is True
    assert compat_spec.block_relay_node_ids == ()

    # Undeclared non-Discovery inbound peer must count as normal_inbound, not BlockRelayOnly
    with pytest.raises(AssertionError, match="normal non-whitelist inbound"):
        assert_quota_and_protocols(
            info_two_in,
            one_in_one_br,
            QuotaSpec(
                max_peers=2, max_outbound_peers=1, disable_block_relay_only=False
            ),
        )

    # 3 explicit BlockRelayOnly peers exceed MAX_OUTBOUND_BLOCK_RELAY (2) even if max_inbound >= 3
    info_three_br = _make_local_info(node_id=_PEER_A, connections=3)
    three_br_peers = [
        _make_remote_peer(node_id=_PEER_B, is_outbound=False, with_discovery=False),
        _make_remote_peer(node_id=_PEER_C, is_outbound=False, with_discovery=False),
        _make_remote_peer(node_id=_PEER_D, is_outbound=False, with_discovery=False),
    ]
    with pytest.raises(AssertionError, match="BlockRelayOnly peers"):
        assert_quota_and_protocols(
            info_three_br,
            three_br_peers,
            QuotaSpec(
                max_peers=10,
                max_outbound_peers=1,
                disable_block_relay_only=False,
                block_relay_node_ids=(_PEER_B, _PEER_C, _PEER_D),
            ),
        )

    # INV-NET-07: disabled Net error & strict JSON cross-transport parity (M6)
    disabled_resp = {
        "jsonrpc": "2.0",
        "id": 1,
        "error": {
            "code": -4,
            "message": "RPCModuleIsDisabled: This RPC method is in the module `Net`.",
        },
    }
    assert assert_net_disabled_error(disabled_resp)["code"] == -4
    assert_cross_transport_equal(disabled_resp, deepcopy(disabled_resp))
    for bad_disabled in (
        {"jsonrpc": "2.0", "id": 1, "error": {"code": -32602, "message": "x"}},
        {"jsonrpc": "2.0", "id": 1, "error": {"code": -4.0, "message": "module `Net`"}},
        {"jsonrpc": "2.0", "id": 1, "error": {"code": True, "message": "module `Net`"}},
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": None,
            "error": {"code": -4, "message": "module `Net`"},
        },
    ):
        with pytest.raises(AssertionError):
            assert_net_disabled_error(bad_disabled)
    for bad_pair in (
        ({"result": "0x1"}, {"result": "0x2"}),
        ({"result": {"active": True}}, {"result": {"active": 1}}),
        ({"error": {}}, {"error": {}}),
        (
            {"error": {"code": -4.0, "message": "m"}},
            {"error": {"code": -4.0, "message": "m"}},
        ),
        (
            {"result": None, "error": {"code": -1, "message": "m"}},
            {"result": None, "error": {"code": -1, "message": "m"}},
        ),
    ):
        with pytest.raises(AssertionError):
            assert_cross_transport_equal(bad_pair[0], bad_pair[1])

    # select_dialable_p2p_address skips non-loopback addresses[0] and handles WS / fallback
    mixed_info = {
        "node_id": _PEER_A,
        "addresses": [
            {"address": f"/ip4/198.51.100.7/tcp/8115/p2p/{_PEER_A}", "score": "0x1"},
            {"address": f"/ip4/0.0.0.0/tcp/19115/ws/p2p/{_PEER_A}", "score": "0x1"},
            {"address": f"/ip4/0.0.0.0/tcp/19115/p2p/{_PEER_A}", "score": "0x1"},
        ],
    }
    assert (
        select_dialable_p2p_address(mixed_info)
        == f"/ip4/127.0.0.1/tcp/19115/p2p/{_PEER_A}"
    )
    assert (
        select_dialable_p2p_address(mixed_info, prefer_ws=True)
        == f"/ip4/127.0.0.1/tcp/19115/ws/p2p/{_PEER_A}"
    )

    # Listened address omitting /p2p/<node_id> (as emitted by real CKB) appends /p2p/<node_id>
    no_p2p_info = {
        "node_id": _PEER_A,
        "addresses": [{"address": "/ip4/0.0.0.0/tcp/19222", "score": "0x1"}],
    }
    assert (
        select_dialable_p2p_address(no_p2p_info)
        == f"/ip4/127.0.0.1/tcp/19222/p2p/{_PEER_A}"
    )

    public_only = {
        "node_id": _PEER_A,
        "addresses": [
            {"address": f"/ip4/198.51.100.7/tcp/8115/p2p/{_PEER_A}", "score": "0x1"}
        ],
    }
    assert (
        select_dialable_p2p_address(public_only, fallback_port=28115)
        == f"/ip4/127.0.0.1/tcp/28115/p2p/{_PEER_A}"
    )
    with pytest.raises(AssertionError):
        select_dialable_p2p_address(public_only)
    with pytest.raises(AssertionError):
        select_dialable_p2p_address(public_only, fallback_port=True)


# ---------------------------------------------------------------------------
# 2. Conftest deadline & startup-cleanup regression tests (B2, M1)
# ---------------------------------------------------------------------------


def test_wait_until_and_polling_enforce_strict_monotonic_deadline():
    # Late truthy predicate after deadline must still raise TimeoutError (M1)
    waiter = threading.Event()

    def _late_true() -> bool:
        waiter.wait(0.08)
        return True

    with pytest.raises(TimeoutError, match="after deadline"):
        wait_until(_late_true, timeout=0.03, interval=0.01, desc="late predicate")

    # Unreachable RPCClient must fail within timeout without 2s retry sleep (M1)
    unused_port = find_free_port()
    dead_client = RPCClient(f"http://127.0.0.1:{unused_port}")
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        wait_peer_count(dead_client, 1, timeout=0.12)
    elapsed = time.monotonic() - started
    assert elapsed < 0.8, f"wait_peer_count overshot 0.12s deadline: {elapsed:.3f}s"


@pytest.mark.parametrize(
    "exc_cls",
    [KeyboardInterrupt, RuntimeError],
)
def test_factory_cleans_up_on_interrupt_after_start(
    monkeypatch: pytest.MonkeyPatch, exc_cls: type
):
    """Verify zero leak window between `managed.start()` and `ExitStack` registration (B2)."""
    stopped_calls: List[bool] = []
    fake_node = Mock()
    fake_node.getClient.return_value = Mock()

    class _FakeLightDevNode:
        def __init__(self, options: Any = None) -> None:
            self.options = options
            self.started = False

        def start(self, keep_logs_on_error: bool = False) -> Any:
            del keep_logs_on_error
            self.started = True
            return fake_node

        def stop(self, save_logs: bool = False, clean: bool = True) -> None:
            del save_logs
            stopped_calls.append(clean)

    def _boom_init(self: Any, managed: Any, node: Any) -> None:
        del self, managed, node
        raise exc_cls("injected failure right after managed.start()")

    monkeypatch.setattr("test_cases.net_v2.conftest.LightDevNode", _FakeLightDevNode)
    monkeypatch.setattr(ManagedNetNode, "__init__", _boom_init)

    with pytest.raises(exc_cls, match="injected failure"):
        with ExitStack() as stack:
            factory = NetNodeFactory(stack=stack)
            factory.create(NetNodeSpec(name="leak_window_unit"))

    assert stopped_calls == [
        True
    ], f"Expected clean stop after post-start failure: {stopped_calls}"


def test_expect_startup_failure_cleans_up_on_unexpected_start_and_sigint(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify `expect_startup_failure` always cleans up on SIGINT, clean start, or exit."""
    stop_calls: List[bool] = []
    mode = {"behavior": "exit"}

    class _FakeLightDevNode:
        def __init__(self, options: Any = None) -> None:
            self.options = options

        def start(self, keep_logs_on_error: bool = False) -> Any:
            del keep_logs_on_error
            if mode["behavior"] == "exit":
                raise ChildProcessExitedError(1, "config parse error")
            if mode["behavior"] == "sigint":
                raise KeyboardInterrupt("sigint during startup")
            return Mock()

        def stop(self, save_logs: bool = False, clean: bool = True) -> None:
            del save_logs
            stop_calls.append(clean)

    monkeypatch.setattr("test_cases.net_v2.conftest.LightDevNode", _FakeLightDevNode)

    with ExitStack() as stack:
        factory = NetNodeFactory(stack=stack)
        # 1. Normal expected startup failure returns (returncode, log_tail) & cleans up
        exit_code, log = factory.expect_startup_failure(NetNodeSpec(name="neg_exit"))
        assert exit_code == 1 and "config parse error" in log

        # 2. Unexpected clean startup raises AssertionError & cleans up
        mode["behavior"] = "clean"
        with pytest.raises(AssertionError, match="started cleanly"):
            factory.expect_startup_failure(NetNodeSpec(name="neg_clean"))

        # 3. KeyboardInterrupt during/after start still cleans up via finally
        mode["behavior"] = "sigint"
        with pytest.raises(KeyboardInterrupt, match="sigint during startup"):
            factory.expect_startup_failure(NetNodeSpec(name="neg_sigint"))

    assert stop_calls == [True, True, True]


# ---------------------------------------------------------------------------
# 3. Template backward-compatibility & optional variable tests (v200 & v210)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "template_path,expected_protocols",
    [
        (
            "source/template/ckb/v200/ckb.toml.j2",
            [
                "Ping",
                "Discovery",
                "Identify",
                "Feeler",
                "DisconnectMessage",
                "Sync",
                "Relay",
                "Time",
                "Alert",
                "LightClient",
                "Filter",
            ],
        ),
        (
            "source/template/ckb/v210/ckb.toml.j2",
            [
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
            ],
        ),
    ],
)
def test_ckb_toml_templates_default_backward_compatibility(
    template_path: str, expected_protocols: List[str]
):
    rendered = _render_template(template_path, {})
    parsed = toml.loads(rendered)
    net_cfg = parsed["network"]

    assert net_cfg["connect_outbound_interval_secs"] == 15
    assert net_cfg["support_protocols"] == expected_protocols
    assert net_cfg["reuse_tcp_with_ws"] is False
    for opt_key in (
        "path",
        "disable_block_relay_only_connection",
        "discovery_announce_check_interval_secs",
        "max_send_buffer",
        "channel_size",
        "dns_seeds",
        "trusted_proxies",
        "sync",
        "proxy",
        "onion",
    ):
        assert (
            opt_key not in net_cfg
        ), f"Default render of {template_path} leaked {opt_key}"

    # Verify zero stray blank lines around optional conditional blocks
    expected_block = (
        "reuse_tcp_with_ws = false\n"
        "# [network.sync.header_map]\n"
        '# memory_limit = "600MB"\n'
        "\n"
        "[rpc]\n"
    )
    assert expected_block in rendered, f"Stray whitespace detected in {template_path}"


@pytest.mark.parametrize(
    "template_path",
    [
        "source/template/ckb/v200/ckb.toml.j2",
        "source/template/ckb/v210/ckb.toml.j2",
    ],
)
def test_ckb_toml_templates_render_optional_network_variables(template_path: str):
    rendered = _render_template(
        template_path,
        {
            "ckb_network_connect_outbound_interval_secs": 0,
            "ckb_network_support_protocols": ["Sync", "Identify"],
            "ckb_network_path": "custom_net",
            "ckb_network_disable_block_relay_only_connection": True,
            "ckb_network_discovery_announce_check_interval_secs": 2,
            "ckb_network_max_send_buffer": 8388608,
            "ckb_network_channel_size": 512,
            "ckb_network_dns_seeds": [],
            "ckb_network_trusted_proxies": ["127.0.0.1"],
            "ckb_network_sync_header_map_memory_limit": "64MB",
            "ckb_network_sync_header_map_primary_limit": 100,
            "ckb_network_sync_header_map_backend_close_threshold": 50,
            "ckb_network_proxy_url": "socks5://127.0.0.1:9050",
            "ckb_network_proxy_random_proxy_ports": False,
            "ckb_network_onion_listen_on_onion": True,
            "ckb_network_onion_p2p_listen_address": "127.0.0.1:18119",
        },
    )
    parsed = toml.loads(rendered)
    net_cfg = parsed["network"]

    assert net_cfg["connect_outbound_interval_secs"] == 0
    assert net_cfg["support_protocols"] == ["Sync", "Identify"]
    assert net_cfg["path"] == "custom_net"
    assert net_cfg["disable_block_relay_only_connection"] is True
    assert net_cfg["discovery_announce_check_interval_secs"] == 2
    assert net_cfg["max_send_buffer"] == 8388608
    assert net_cfg["channel_size"] == 512
    assert net_cfg["dns_seeds"] == []
    assert net_cfg["trusted_proxies"] == ["127.0.0.1"]
    assert net_cfg["sync"]["header_map"] == {
        "memory_limit": "64MB",
        "primary_limit": 100,
        "backend_close_threshold": 50,
    }
    assert net_cfg["proxy"] == {
        "proxy_url": "socks5://127.0.0.1:9050",
        "random_proxy_ports": False,
    }
    assert net_cfg["onion"] == {
        "listen_on_onion": True,
        "p2p_listen_address": "127.0.0.1:18119",
    }


# ---------------------------------------------------------------------------
# 3. Real CKB dual-node & custom-factory smoke tests
# ---------------------------------------------------------------------------


def _verify_dual_node_ban_active_and_disconnect(
    pair: NetDualNodes, peer_b_id: str
) -> None:
    client_a = pair.node_a.getClient()
    asserter_a = pair.asserter_a

    # set_network_active(false) preserves existing peer connection (INV-NET-03)
    assert client_a.set_network_active(False) is None
    snap_paused = asserter_a.capture()
    assert_network_active_state(
        snap_paused.local_info,
        False,
        expected_peer_ids=[peer_b_id],
        peers=snap_paused.peers,
    )
    assert client_a.set_network_active(True) is None
    asserter_a.assert_inv_net_03_active(asserter_a.capture(), True)

    # set_ban disconnects pair & clear_banned_addresses restores connectivity (INV-NET-02)
    assert client_a.set_ban("127.0.0.1", "insert", "0xea60", False, "smoke-ban") is None
    wait_peer_count(pair.node_a, 0)
    wait_peer_count(pair.node_b, 0)
    banned_after = wait_banned_count(pair.node_a, 1)
    entry = assert_banned_entry(banned_after, "127.0.0.1", expected_reason="smoke-ban")
    created_at = int(entry["created_at"], 16)
    assert_ban_double_add_formula(entry, created_at + 60_000)

    assert client_a.clear_banned_addresses() is None
    assert_not_banned(wait_banned_count(pair.node_a, 0), "127.0.0.1")

    # Reconnect & clean disconnect via remove_node
    pair.connect_pair()
    pair.disconnect_pair()
    wait_peer_count(pair.node_a, 0)
    wait_peer_count(pair.node_b, 0)


def test_real_ckb_dual_node_reconciliation_smoke(request: pytest.FixtureRequest):
    """End-to-end smoke of NetDualNodes + NetAsserter on real CKB binary."""
    with ExitStack() as stack:
        factory = NetNodeFactory(stack=stack, request=request)
        no_auto = {"ckb_network_connect_outbound_interval_secs": 0}
        pair = NetDualNodes(
            managed_a=factory.create(
                NetNodeSpec(name="net_found_a", ckb_config_overrides=no_auto)
            ),
            managed_b=factory.create(
                NetNodeSpec(name="net_found_b", ckb_config_overrides=no_auto)
            ),
        )
        node_a, node_b = pair
        client_a, client_b = node_a.getClient(), node_b.getClient()

        # 1. Cold-start 0-block IBD & schema checks
        snap_a0 = pair.asserter_a.capture()
        pair.asserter_a.assert_schemas(snap_a0)
        pair.asserter_b.assert_schemas(pair.asserter_b.capture())
        pair.asserter_a.assert_inv_net_01_local(snap_a0)
        pair.asserter_a.assert_inv_net_04_sync(
            snap_a0,
            SyncOracleSpec(
                expect_ibd=True,
                expect_default_quantiles=True,
                expected_tip_number=0,
            ),
        )

        # 2. Mine 3 blocks on B (source), have IBD node A dial B, verify symmetry & sync
        assert mine_blocks(node_b, 3) == 3
        tip_hash_b = client_b.get_tip_header()["hash"]
        assert "/ip4/127.0.0.1/tcp/" in pair.connect_pair()
        wait_sync_tip(node_a, 3, expected_hash=tip_hash_b)

        snap_a1 = pair.asserter_a.capture()
        snap_b1 = pair.asserter_b.capture()
        pair.asserter_a.assert_inv_net_01_pair(snap_a1, snap_b1)
        assert_sync_state_consistent(
            client_a,
            snap_a1.sync_state,
            peers=snap_a1.peers,
            spec=SyncOracleSpec(
                expect_ibd=False,
                expect_p2p_synced=True,
                expect_default_quantiles=True,
                expected_tip_number=3,
                expected_tip_hash=tip_hash_b,
            ),
        )

        # 3. Ping peers refreshes RTT
        assert client_a.ping_peers() is None
        peer_b_id = snap_b1.local_info["node_id"]
        assert 0 <= wait_peer_ping_rtt(node_a, peer_b_id) < 5_000

        # 4. Active toggle, ban/clear, reconnect & remove_node
        _verify_dual_node_ban_active_and_disconnect(pair, peer_b_id)


def _wait_cross_chain_ban(
    base_node: ManagedNetNode, alt_node: ManagedNetNode, timeout: float = 15.0
) -> Dict[str, Any]:
    """Wait until either peer records the loopback cross-chain Identify auto-ban."""
    deadline = time.monotonic() + timeout

    def _find_ban():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        http_timeout = max(0.2, min(1.0, remaining))
        for node in (base_node, alt_node):
            try:
                entries = node.client.call(
                    "get_banned_addresses",
                    [],
                    try_count=1,
                    timeout=http_timeout,
                    verbose=False,
                )
            except requests.RequestException:
                continue
            for entry in entries:
                if entry.get("address") == "127.0.0.1/32":
                    return entry
        return None

    return wait_until(
        _find_ban,
        timeout=timeout,
        desc="cross-chain Identify auto-ban for 127.0.0.1/32",
    )


def test_real_ckb_custom_factory_network_config_restart_and_alt_chain(
    request: pytest.FixtureRequest,
):
    """Verify custom `[network]` vars, graceful restart, and alt-chain genesis isolation."""
    with ExitStack() as stack:
        factory = NetNodeFactory(stack=stack, request=request)
        custom = factory.create(
            NetNodeSpec(
                name="net_found_custom",
                ckb_config_overrides={
                    "ckb_network_connect_outbound_interval_secs": 0,
                    "ckb_network_disable_block_relay_only_connection": True,
                    "ckb_network_support_protocols": [],
                    "ckb_network_path": "custom_net_dir",
                    "ckb_network_sync_header_map_memory_limit": "64MB",
                },
            )
        )
        info_before = assert_local_node_info(custom.client.local_node_info())
        proto_ids = {int(p["id"], 16) for p in info_before["protocols"]}
        assert {IDENTIFY_PROTOCOL_ID, SYNC_PROTOCOL_ID}.issubset(proto_ids)
        rendered_toml = toml.loads(
            (custom.ckb_dir / "ckb.toml").read_text(encoding="utf-8")
        )
        assert rendered_toml["network"]["path"] == "custom_net_dir"
        assert rendered_toml["network"]["connect_outbound_interval_secs"] == 0
        assert rendered_toml["network"]["disable_block_relay_only_connection"] is True
        assert rendered_toml["network"]["sync"]["header_map"]["memory_limit"] == "64MB"
        assert (custom.ckb_dir / "data" / "network" / "secret_key").is_file()

        # Graceful restart preserves node_id
        custom.graceful_restart()
        info_after = assert_local_node_info(custom.client.local_node_info())
        assert info_after["node_id"] == info_before["node_id"]

        # Alternate chain spec produces different genesis hash and triggers auto-ban on connect
        base_node = factory.create(
            NetNodeSpec(
                name="net_found_chain_a",
                ckb_config_overrides={"ckb_network_connect_outbound_interval_secs": 0},
            )
        )
        alt_node = factory.create(
            NetNodeSpec(
                name="net_found_chain_b",
                genesis_message="alt-chain-foundation-smoke",
                ckb_config_overrides={"ckb_network_connect_outbound_interval_secs": 0},
            )
        )
        assert base_node.client.get_block_hash("0x0") != alt_node.client.get_block_hash(
            "0x0"
        )
        alt_info = alt_node.client.local_node_info()
        base_node.client.add_node(
            alt_info["node_id"],
            select_dialable_p2p_address(alt_info, fallback_port=alt_node.p2p_port),
        )

        # On loopback, Identify runs concurrently on both peers: whichever side
        # processes the mismatched network ID first bans 127.0.0.1/32 and closes
        # the session, which can race ahead of the other side's ban_peer lookup.
        ban_entry = _wait_cross_chain_ban(base_node, alt_node, timeout=15.0)
        assert "not on the same network" in ban_entry["ban_reason"]

        # Verify connect_pair/disconnect_pair helpers work with ManagedNetNode (B1):
        # pre-mine peer_c out of IBD so base_node syncs stably instead of hitting
        # CKB's `outbound in ibd` auto-disconnect between two 0-block nodes.
        peer_c = factory.create(
            NetNodeSpec(
                name="net_found_chain_c",
                premine_blocks=3,
                ckb_config_overrides={"ckb_network_connect_outbound_interval_secs": 0},
            )
        )
        peer_c_tip_hash = peer_c.client.get_tip_header()["hash"]
        assert base_node.client.clear_banned_addresses() is None
        connect_pair(base_node, peer_c)
        wait_sync_tip(base_node, 3, expected_hash=peer_c_tip_hash)
        base_node.asserter.assert_inv_net_01_pair(
            base_node.asserter.capture(), peer_c.asserter.capture()
        )
        disconnect_pair(base_node, peer_c)
        wait_peer_count(base_node, 0)
        wait_peer_count(peer_c, 0)

    # Confirm temp directories are completely cleaned on ExitStack exit
    assert not Path(custom.ckb_dir).exists()
    assert not Path(base_node.ckb_dir).exists()
    assert not Path(alt_node.ckb_dir).exists()
