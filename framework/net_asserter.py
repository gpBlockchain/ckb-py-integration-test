# pylint: disable=too-many-lines
"""Domain 4 (NET) multi-node reconciler & independent black-box oracles.

Implements cross-RPC verification for `INV-NET-01` .. `INV-NET-07` and
`INV-CHAIN-01` with strict wire-format validation (`\\A...\\Z` + `fullmatch`),
consistent `AssertionError` reporting on malformed responses, and adherence
to `.pylintrc` (`max-args=5`, `max-line-length=100`).
"""

from dataclasses import dataclass
import ipaddress
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_BAN_DURATION_MS = 24 * 60 * 60 * 1000
CLEAR_INTERVAL_COUNTER = 1024
MAX_LOCAL_ADDRS = 50
INIT_BLOCKS_IN_TRANSIT_PER_PEER = 32
DEFAULT_TIME_QUANTILES = (1000, 1250, 1500)
U64_MAX = (1 << 64) - 1
U128_MAX = (1 << 128) - 1
NULL_H256 = "0x" + "0" * 64

PING_PROTOCOL_ID = 0x0
DISCOVERY_PROTOCOL_ID = 0x1
IDENTIFY_PROTOCOL_ID = 0x2
FEELER_PROTOCOL_ID = 0x3
DISCONNECT_MSG_PROTOCOL_ID = 0x4
SYNC_PROTOCOL_ID = 0x64
RELAY3_PROTOCOL_ID = 0x65
TIME_PROTOCOL_ID = 0x66
LIGHT_CLIENT_PROTOCOL_ID = 0x78
FILTER_PROTOCOL_ID = 0x79
HOLE_PUNCHING_PROTOCOL_ID = 0x82
MAX_OUTBOUND_BLOCK_RELAY = 2

ACTIVE_PROTOCOLS: Dict[int, str] = {
    PING_PROTOCOL_ID: "/ckb/ping",
    DISCOVERY_PROTOCOL_ID: "/ckb/discovery",
    IDENTIFY_PROTOCOL_ID: "/ckb/identify",
    FEELER_PROTOCOL_ID: "/ckb/flr",
    DISCONNECT_MSG_PROTOCOL_ID: "/ckb/disconnectmsg",
    SYNC_PROTOCOL_ID: "/ckb/syn",
    RELAY3_PROTOCOL_ID: "/ckb/relay3",
    TIME_PROTOCOL_ID: "/ckb/tim",
    LIGHT_CLIENT_PROTOCOL_ID: "/ckb/lightclient",
    FILTER_PROTOCOL_ID: "/ckb/filter",
    HOLE_PUNCHING_PROTOCOL_ID: "/ckb/holepunching",
}
MANDATORY_PROTOCOL_IDS = frozenset({IDENTIFY_PROTOCOL_ID, SYNC_PROTOCOL_ID})

LOCAL_NODE_KEYS = frozenset(
    {"version", "node_id", "active", "addresses", "protocols", "connections"}
)
NODE_ADDRESS_KEYS = frozenset({"address", "score"})
LOCAL_PROTOCOL_KEYS = frozenset({"id", "name", "support_versions"})
REMOTE_NODE_KEYS = frozenset(
    {
        "version",
        "node_id",
        "addresses",
        "is_outbound",
        "connected_duration",
        "last_ping_duration",
        "sync_state",
        "protocols",
    }
)
REMOTE_PROTOCOL_KEYS = frozenset({"id", "version"})
PEER_SYNC_KEYS = frozenset(
    {
        "best_known_header_hash",
        "best_known_header_number",
        "last_common_header_hash",
        "last_common_header_number",
        "unknown_header_list_size",
        "inflight_count",
        "can_fetch_count",
    }
)
BANNED_ADDR_KEYS = frozenset({"address", "ban_until", "ban_reason", "created_at"})
SYNC_STATE_KEYS = frozenset(
    {
        "ibd",
        "assume_valid_target_reached",
        "assume_valid_target",
        "min_chain_work_reached",
        "min_chain_work",
        "best_known_block_number",
        "best_known_block_timestamp",
        "orphan_blocks_count",
        "inflight_blocks_count",
        "unverified_tip_number",
        "unverified_tip_hash",
        "tip_number",
        "tip_hash",
        "fast_time",
        "normal_time",
        "low_time",
    }
)

_HEX_UINT_RE = re.compile(r"\A0x(?:0|[1-9a-f][0-9a-f]*)\Z")
_HEX_H256_RE = re.compile(r"\A0x[0-9a-f]{64}\Z")
_PEER_ID_RE = re.compile(r"\A[1-9A-HJ-NP-Za-km-z]{24,68}\Z")
_NO_WHITESPACE_RE = re.compile(r"\A\S+\Z")
_DECIMAL_UINT_RE = re.compile(r"\A(?:0|[1-9][0-9]*)\Z")
_DNS_HOST_RE = re.compile(r"\A[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\Z")
_ONION3_RE = re.compile(r"\A[a-z2-7]{56}:[1-9][0-9]{0,4}\Z")

_VALUELESS_MULTIADDR_PROTOS = frozenset(
    {"ws", "wss", "tls", "quic", "quic-v1", "p2p-circuit"}
)
_IP_MULTIADDR_PROTOS = frozenset({"ip4", "ip6"})
_PORT_MULTIADDR_PROTOS = frozenset({"tcp", "udp"})
_DNS_MULTIADDR_PROTOS = frozenset({"dns", "dns4", "dns6", "dnsaddr", "sni"})
_PEER_MULTIADDR_PROTOS = frozenset({"p2p", "ipfs"})

__all__ = [
    "ACTIVE_PROTOCOLS",
    "BANNED_ADDR_KEYS",
    "CLEAR_INTERVAL_COUNTER",
    "DEFAULT_BAN_DURATION_MS",
    "DEFAULT_TIME_QUANTILES",
    "DISCOVERY_PROTOCOL_ID",
    "FEELER_PROTOCOL_ID",
    "IDENTIFY_PROTOCOL_ID",
    "INIT_BLOCKS_IN_TRANSIT_PER_PEER",
    "LOCAL_NODE_KEYS",
    "LOCAL_PROTOCOL_KEYS",
    "MANDATORY_PROTOCOL_IDS",
    "MAX_LOCAL_ADDRS",
    "MAX_OUTBOUND_BLOCK_RELAY",
    "NODE_ADDRESS_KEYS",
    "NULL_H256",
    "PEER_SYNC_KEYS",
    "PING_PROTOCOL_ID",
    "REMOTE_NODE_KEYS",
    "REMOTE_PROTOCOL_KEYS",
    "SYNC_PROTOCOL_ID",
    "SYNC_STATE_KEYS",
    "U64_MAX",
    "U128_MAX",
    "NetAsserter",
    "NetSnapshot",
    "QuotaSpec",
    "SyncOracleSpec",
    "assert_ban_double_add_formula",
    "assert_banned_addr_schema",
    "assert_banned_entry",
    "assert_cidr_or_ip",
    "assert_cross_transport_equal",
    "assert_hex_h256",
    "assert_hex_uint",
    "assert_local_node_info",
    "assert_multiaddr",
    "assert_net_disabled_error",
    "assert_network_active_state",
    "assert_not_banned",
    "assert_peer_id",
    "assert_peers_consistent_with_local_info",
    "assert_quota_and_protocols",
    "assert_remote_node_schema",
    "assert_sync_state_consistent",
    "assert_sync_state_schema",
    "extract_multiaddr_peer_id",
    "select_dialable_p2p_address",
    "select_local_p2p_addr",
]


@dataclass(frozen=True)
class NetSnapshot:
    """Point-in-time multi-RPC snapshot for a single CKB node."""

    local_info: Dict[str, Any]
    peers: List[Dict[str, Any]]
    banned: List[Dict[str, Any]]
    sync_state: Dict[str, Any]
    tip_header: Dict[str, Any]
    tip_number: int
    blockchain_info: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class SyncOracleSpec:  # pylint: disable=too-many-instance-attributes
    """Controls INV-NET-04 assertions without exceeding `.pylintrc` `max-args=5`."""

    expect_ibd: Optional[bool] = None
    expect_p2p_synced: bool = False
    expect_default_quantiles: bool = False
    expected_tip_number: Optional[int] = None
    expected_tip_hash: Optional[str] = None
    expected_best_known_number: Optional[int] = None
    expected_best_known_timestamp: Optional[int] = None
    expect_min_chain_work_reached: Optional[bool] = None
    expect_assume_valid_reached: Optional[bool] = None
    check_blockchain_info: bool = True


@dataclass(frozen=True)
class QuotaSpec:
    """Controls INV-NET-05 quota, whitelist, and protocol assertions."""

    max_peers: int
    max_outbound_peers: int
    disable_block_relay_only: bool = False
    whitelist_node_ids: Tuple[str, ...] = ()
    require_mandatory_protocols: bool = True


def _assert_bool(value: Any, field_name: str) -> bool:
    assert isinstance(
        value, bool
    ), f"{field_name}: expected bool, got {type(value).__name__}: {value!r}"
    return value


def _assert_non_empty_str(value: Any, field_name: str) -> str:
    assert (
        isinstance(value, str) and value
    ), f"{field_name}: expected non-empty str: {value!r}"
    return value


def _assert_exact_keys(obj: Any, expected: frozenset, label: str) -> Dict[str, Any]:
    assert isinstance(
        obj, dict
    ), f"{label}: expected dict, got {type(obj).__name__}: {obj!r}"
    keys = set(obj.keys())
    assert keys == expected, (
        f"{label}: key set mismatch; missing={sorted(expected - keys)}, "
        f"extra={sorted(keys - expected)}"
    )
    return obj


def assert_hex_uint(value: Any, field_name: str = "uint", max_bits: int = 64) -> int:
    """Validate strict CKB `Uint64`/`Uint128` lowercase 0x-hex without leading zeros."""
    assert isinstance(value, str) and _HEX_UINT_RE.fullmatch(
        value
    ), f"{field_name}: invalid strict lowercase hex uint: {value!r}"
    parsed = int(value, 16)
    max_val = (1 << max_bits) - 1
    assert parsed <= max_val, f"{field_name}: {value!r} exceeds u{max_bits}::MAX"
    return parsed


def assert_hex_h256(value: Any, field_name: str = "h256") -> str:
    """Validate strict CKB lowercase 32-byte `H256`/`Byte32` wire encoding."""
    assert isinstance(value, str) and _HEX_H256_RE.fullmatch(
        value
    ), f"{field_name}: invalid lowercase H256: {value!r}"
    return value


def assert_peer_id(value: Any, field_name: str = "node_id") -> str:
    """Validate strict Base58btc Tentacle `PeerId` string."""
    assert isinstance(value, str) and _PEER_ID_RE.fullmatch(
        value
    ), f"{field_name}: invalid Base58btc PeerId: {value!r}"
    return value


def _validate_multiaddr_value(proto: str, val: str, field_name: str) -> Optional[str]:
    if proto in _IP_MULTIADDR_PROTOS:
        try:
            if proto == "ip4":
                ipaddress.IPv4Address(val)
            else:
                ipaddress.IPv6Address(val)
        except ValueError as exc:
            raise AssertionError(
                f"{field_name}: invalid {proto} value {val!r}"
            ) from exc
        return None
    if proto in _PORT_MULTIADDR_PROTOS:
        assert _DECIMAL_UINT_RE.fullmatch(
            val
        ), f"{field_name}: invalid {proto} port {val!r}"
        port = int(val)
        assert 1 <= port <= 65535, f"{field_name}: {proto} port out of range: {port}"
        return None
    if proto in _DNS_MULTIADDR_PROTOS:
        assert _DNS_HOST_RE.fullmatch(
            val
        ), f"{field_name}: invalid {proto} host {val!r}"
        return None
    if proto in _PEER_MULTIADDR_PROTOS:
        return assert_peer_id(val, f"{field_name}./{proto}")
    if proto == "onion3":
        assert _ONION3_RE.fullmatch(val), f"{field_name}: invalid onion3 value {val!r}"
        return None
    raise AssertionError(f"{field_name}: unsupported multiaddr protocol /{proto}")


def _parse_multiaddr_tokens(
    value: Any, field_name: str
) -> Tuple[List[Tuple[str, Optional[str]]], Optional[str]]:
    assert isinstance(value, str) and _NO_WHITESPACE_RE.fullmatch(
        value
    ), f"{field_name}: multiaddr must be non-empty str without whitespace: {value!r}"
    assert value.startswith("/") and not value.endswith(
        "/"
    ), f"{field_name}: multiaddr must start with '/' and not end with '/': {value!r}"
    assert (
        "//" not in value
    ), f"{field_name}: multiaddr contains empty segment: {value!r}"

    parts = value.split("/")[1:]
    tokens: List[Tuple[str, Optional[str]]] = []
    peer_id: Optional[str] = None
    idx = 0
    while idx < len(parts):
        proto = parts[idx]
        idx += 1
        if proto in _VALUELESS_MULTIADDR_PROTOS:
            tokens.append((proto, None))
            continue
        assert idx < len(
            parts
        ), f"{field_name}: missing value for /{proto} in {value!r}"
        val = parts[idx]
        idx += 1
        found_peer = _validate_multiaddr_value(proto, val, field_name)
        if found_peer is not None:
            peer_id = found_peer
        tokens.append((proto, val))
    assert tokens, f"{field_name}: empty multiaddr: {value!r}"
    return tokens, peer_id


def assert_multiaddr(
    value: Any, field_name: str = "address", *, require_p2p: bool = False
) -> str:
    """Validate a CKB/Tentacle multiaddr string strictly (raises `AssertionError`)."""
    _, peer_id = _parse_multiaddr_tokens(value, field_name)
    if require_p2p:
        assert (
            peer_id is not None
        ), f"{field_name}: missing /p2p/<peer_id> segment in {value!r}"
    return value


def extract_multiaddr_peer_id(address: Any) -> Optional[str]:
    """Validate `address` as a multiaddr and return its `/p2p/<id>` if present."""
    _, peer_id = _parse_multiaddr_tokens(address, "address")
    return peer_id


def assert_cidr_or_ip(
    value: Any, field_name: str = "address", *, require_prefix: bool = False
) -> str:
    """Validate an IPv4/IPv6 IP or CIDR string and return canonical `ipnetwork` form."""
    assert isinstance(value, str) and _NO_WHITESPACE_RE.fullmatch(
        value
    ), f"{field_name}: IP/CIDR must be non-empty str without whitespace: {value!r}"
    if "/" in value:
        parts = value.split("/")
        assert len(parts) == 2, f"{field_name}: malformed CIDR {value!r}"
        assert _DECIMAL_UINT_RE.fullmatch(
            parts[1]
        ), f"{field_name}: bad CIDR prefix in {value!r}"
    elif require_prefix:
        raise AssertionError(
            f"{field_name}: expected CIDR with '/prefix', got {value!r}"
        )
    try:
        iface = ipaddress.ip_interface(value)
    except ValueError as exc:
        raise AssertionError(f"{field_name}: invalid IP/CIDR {value!r}") from exc
    return str(iface)


def _assert_node_address_entry(
    entry: Any,
    label: str,
    *,
    expected_peer_id: Optional[str] = None,
    check_score_one: bool = False,
) -> str:
    _assert_exact_keys(entry, NODE_ADDRESS_KEYS, label)
    _, peer_id = _parse_multiaddr_tokens(entry["address"], f"{label}.address")
    if expected_peer_id is not None and peer_id is not None:
        assert peer_id == expected_peer_id, (
            f"{label}.address peer_id mismatch: got {peer_id!r}, "
            f"expected {expected_peer_id!r} in {entry['address']!r}"
        )
    score = assert_hex_uint(entry["score"], f"{label}.score")
    if check_score_one:
        assert score == 1, f"{label}.score expected '0x1', got {entry['score']!r}"
    return entry["address"]


def _assert_local_protocols(protocols: Any) -> Dict[int, Dict[str, Any]]:
    assert isinstance(
        protocols, list
    ), f"local_node_info.protocols must be list, got {type(protocols).__name__}"
    by_id: Dict[int, Dict[str, Any]] = {}
    for idx, proto in enumerate(protocols):
        label = f"local_node_info.protocols[{idx}]"
        _assert_exact_keys(proto, LOCAL_PROTOCOL_KEYS, label)
        proto_id = assert_hex_uint(proto["id"], f"{label}.id")
        assert (
            proto_id not in by_id
        ), f"Duplicate protocol id {hex(proto_id)} in local_node_info"
        _assert_non_empty_str(proto["name"], f"{label}.name")
        versions = proto["support_versions"]
        assert (
            isinstance(versions, list) and versions
        ), f"{label}.support_versions non-empty list"
        for v_idx, ver in enumerate(versions):
            _assert_non_empty_str(ver, f"{label}.support_versions[{v_idx}]")
        by_id[proto_id] = proto
    for req_id in MANDATORY_PROTOCOL_IDS:
        assert req_id in by_id, (
            f"INV-NET-05 violation: mandatory protocol {hex(req_id)} "
            f"({ACTIVE_PROTOCOLS[req_id]}) missing from local_node_info.protocols"
        )
    return by_id


def assert_local_node_info(
    info: Any,
    *,
    expected_active: Optional[bool] = None,
    expected_connections: Optional[int] = None,
    check_score_one: bool = True,
) -> Dict[str, Any]:
    """Validate `local_node_info` exact 6-key schema, encoding, protocols, and caps."""
    _assert_exact_keys(info, LOCAL_NODE_KEYS, "local_node_info")
    _assert_non_empty_str(info["version"], "local_node_info.version")
    node_id = assert_peer_id(info["node_id"], "local_node_info.node_id")
    active = _assert_bool(info["active"], "local_node_info.active")
    if expected_active is not None:
        assert active is expected_active, (
            f"local_node_info.active mismatch: got {active!r}, "
            f"expected {expected_active!r}"
        )
    connections = assert_hex_uint(info["connections"], "local_node_info.connections")
    if expected_connections is not None:
        assert connections == expected_connections, (
            f"local_node_info.connections mismatch: got {connections}, "
            f"expected {expected_connections}"
        )

    addresses = info["addresses"]
    assert isinstance(
        addresses, list
    ), f"local_node_info.addresses must be list, got {type(addresses).__name__}"
    assert (
        len(addresses) <= MAX_LOCAL_ADDRS
    ), f"local_node_info.addresses exceeded MAX_LOCAL_ADDRS ({MAX_LOCAL_ADDRS}): {len(addresses)}"
    seen_addrs = set()
    for idx, entry in enumerate(addresses):
        addr = _assert_node_address_entry(
            entry,
            f"local_node_info.addresses[{idx}]",
            expected_peer_id=node_id,
            check_score_one=check_score_one,
        )
        assert addr not in seen_addrs, f"Duplicate address in local_node_info: {addr!r}"
        seen_addrs.add(addr)

    _assert_local_protocols(info["protocols"])
    return info


def _assert_peer_sync_state(sync_state: Any, label: str) -> None:
    if sync_state is None:
        return
    _assert_exact_keys(sync_state, PEER_SYNC_KEYS, label)
    for prefix in ("best_known_header", "last_common_header"):
        h_val = sync_state[f"{prefix}_hash"]
        n_val = sync_state[f"{prefix}_number"]
        assert (h_val is None) == (n_val is None), (
            f"{label}.{prefix} hash/number nullness mismatch: "
            f"hash={h_val!r}, number={n_val!r}"
        )
        if h_val is not None:
            assert_hex_h256(h_val, f"{label}.{prefix}_hash")
            assert_hex_uint(n_val, f"{label}.{prefix}_number")
    for count_key in ("unknown_header_list_size", "inflight_count", "can_fetch_count"):
        assert_hex_uint(sync_state[count_key], f"{label}.{count_key}")


def assert_remote_node_schema(peer: Any) -> Dict[str, Any]:
    """Validate a single `get_peers()` `RemoteNode` element (exact 8 keys)."""
    _assert_exact_keys(peer, REMOTE_NODE_KEYS, "remote_node")
    _assert_non_empty_str(peer["version"], "remote_node.version")
    node_id = assert_peer_id(peer["node_id"], "remote_node.node_id")
    _assert_bool(peer["is_outbound"], "remote_node.is_outbound")
    assert_hex_uint(peer["connected_duration"], "remote_node.connected_duration")
    if peer["last_ping_duration"] is not None:
        assert_hex_uint(peer["last_ping_duration"], "remote_node.last_ping_duration")

    addresses = peer["addresses"]
    assert isinstance(addresses, list), "remote_node.addresses must be list"
    seen_addrs = set()
    for idx, entry in enumerate(addresses):
        addr = _assert_node_address_entry(
            entry,
            f"remote_node[{node_id}].addresses[{idx}]",
            expected_peer_id=node_id,
            check_score_one=False,
        )
        assert (
            addr not in seen_addrs
        ), f"Duplicate address in remote_node[{node_id}]: {addr!r}"
        seen_addrs.add(addr)

    protocols = peer["protocols"]
    assert isinstance(protocols, list), "remote_node.protocols must be list"
    seen_pids = set()
    for idx, proto in enumerate(protocols):
        label = f"remote_node[{node_id}].protocols[{idx}]"
        _assert_exact_keys(proto, REMOTE_PROTOCOL_KEYS, label)
        pid = assert_hex_uint(proto["id"], f"{label}.id")
        assert (
            pid not in seen_pids
        ), f"Duplicate protocol {hex(pid)} on remote_node[{node_id}]"
        assert (
            pid != FEELER_PROTOCOL_ID
        ), f"Feeler protocol must not appear on peer {node_id}"
        _assert_non_empty_str(proto["version"], f"{label}.version")
        seen_pids.add(pid)

    _assert_peer_sync_state(peer["sync_state"], f"remote_node[{node_id}].sync_state")
    return peer


def _index_peers_by_node_id(
    local_info: Dict[str, Any], peers: Any
) -> Dict[str, Dict[str, Any]]:
    assert_local_node_info(local_info)
    assert isinstance(
        peers, list
    ), f"get_peers() must be list, got {type(peers).__name__}"
    local_id = local_info["node_id"]
    by_id: Dict[str, Dict[str, Any]] = {}
    for peer in peers:
        assert_remote_node_schema(peer)
        pid = peer["node_id"]
        assert pid != local_id, f"Self-connection detected in get_peers(): {pid}"
        assert pid not in by_id, f"Duplicate peer node_id in get_peers(): {pid}"
        by_id[pid] = peer
    declared_conns = int(local_info["connections"], 16)
    assert declared_conns == len(peers), (
        f"INV-NET-01 mismatch: local_node_info.connections ({declared_conns}) "
        f"!= len(get_peers()) ({len(peers)})"
    )
    return by_id


def assert_peers_consistent_with_local_info(
    local_info: Any,
    peers: Any,
    *,
    peer_local_info: Any = None,
    peer_peers: Any = None,
    is_block_relay_only: bool = False,
) -> None:
    """Verify `INV-NET-01`: `connections == len(peers)` and optional pair symmetry."""
    by_id_a = _index_peers_by_node_id(local_info, peers)
    if peer_local_info is None and peer_peers is None:
        return
    assert (
        peer_local_info is not None and peer_peers is not None
    ), "Both peer_local_info and peer_peers must be provided for symmetry checks"
    by_id_b = _index_peers_by_node_id(peer_local_info, peer_peers)

    id_a = local_info["node_id"]
    id_b = peer_local_info["node_id"]
    assert (
        id_b in by_id_a
    ), f"INV-NET-01: node A ({id_a}) does not see node B ({id_b}) in peers"
    assert (
        id_a in by_id_b
    ), f"INV-NET-01: node B ({id_b}) does not see node A ({id_a}) in peers"
    peer_ab = by_id_a[id_b]
    peer_ba = by_id_b[id_a]

    if peer_ab["version"] != "unknown":
        assert peer_ab["version"] == peer_local_info["version"], (
            f"INV-NET-01 version mismatch on A->B: "
            f"{peer_ab['version']!r} != {peer_local_info['version']!r}"
        )
    if peer_ba["version"] != "unknown":
        assert peer_ba["version"] == local_info["version"], (
            f"INV-NET-01 version mismatch on B->A: "
            f"{peer_ba['version']!r} != {local_info['version']!r}"
        )

    if is_block_relay_only:
        assert peer_ab["is_outbound"] is False and peer_ba["is_outbound"] is False, (
            "FIND-NET-08/INV-NET-05: BlockRelayOnly edge must report is_outbound=False "
            f"on both sides, got A->B={peer_ab['is_outbound']!r}, B->A={peer_ba['is_outbound']!r}"
        )
        ab_proto_ids = {int(p["id"], 16) for p in peer_ab["protocols"]}
        assert (
            DISCOVERY_PROTOCOL_ID not in ab_proto_ids
        ), "BlockRelayOnly edge must not negotiate Discovery (0x1)"
    else:
        assert peer_ab["is_outbound"] != peer_ba["is_outbound"], (
            "INV-NET-01 direction symmetry broken: expected opposite is_outbound flags, "
            f"got A->B={peer_ab['is_outbound']!r}, B->A={peer_ba['is_outbound']!r}"
        )


def assert_banned_addr_schema(entry: Any) -> Dict[str, Any]:
    """Validate a single `get_banned_addresses()` `BannedAddr` object (exact 4 keys)."""
    _assert_exact_keys(entry, BANNED_ADDR_KEYS, "banned_addr")
    assert_cidr_or_ip(entry["address"], "banned_addr.address", require_prefix=True)
    assert_hex_uint(entry["ban_until"], "banned_addr.ban_until")
    assert_hex_uint(entry["created_at"], "banned_addr.created_at")
    assert isinstance(
        entry["ban_reason"], str
    ), f"banned_addr.ban_reason must be str, got {type(entry['ban_reason']).__name__}"
    return entry


def _validate_banned_list(banned_list: Any) -> Dict[str, Dict[str, Any]]:
    assert isinstance(
        banned_list, list
    ), f"get_banned_addresses() must be list, got {type(banned_list).__name__}"
    by_addr: Dict[str, Dict[str, Any]] = {}
    for entry in banned_list:
        assert_banned_addr_schema(entry)
        canonical = assert_cidr_or_ip(
            entry["address"], "banned_addr.address", require_prefix=True
        )
        assert (
            canonical not in by_addr
        ), f"Duplicate banned address entry: {canonical!r}"
        by_addr[canonical] = entry
    return by_addr


def assert_banned_entry(
    banned_list: Any,
    subnet_or_ip: Any,
    *,
    expected_reason: Optional[str] = None,
    min_ban_until: Optional[int] = None,
) -> Dict[str, Any]:
    """Verify `subnet_or_ip` is present in `banned_list` with valid schema & metadata."""
    by_addr = _validate_banned_list(banned_list)
    canonical = assert_cidr_or_ip(subnet_or_ip, "subnet_or_ip", require_prefix=False)
    assert canonical in by_addr, (
        f"Expected banned entry {canonical!r} not found in "
        f"banned_list={sorted(by_addr)}"
    )
    entry = by_addr[canonical]
    if expected_reason is not None:
        assert entry["ban_reason"] == expected_reason, (
            f"Banned entry {canonical!r} reason mismatch: "
            f"{entry['ban_reason']!r} != {expected_reason!r}"
        )
    if min_ban_until is not None:
        assert isinstance(min_ban_until, int) and not isinstance(
            min_ban_until, bool
        ), f"min_ban_until must be int, got {min_ban_until!r}"
        actual_until = int(entry["ban_until"], 16)
        assert actual_until >= min_ban_until, (
            f"Banned entry {canonical!r} ban_until {actual_until} < "
            f"min_ban_until {min_ban_until}"
        )
    return entry


def assert_not_banned(banned_list: Any, subnet_or_ip: Any) -> None:
    """Verify `subnet_or_ip` is absent from `banned_list` (validating all entries)."""
    by_addr = _validate_banned_list(banned_list)
    canonical = assert_cidr_or_ip(subnet_or_ip, "subnet_or_ip", require_prefix=False)
    assert (
        canonical not in by_addr
    ), f"Unexpected banned entry {canonical!r} found in banned_list"


def assert_ban_double_add_formula(
    entry: Any, arg_ms: int, *, tolerance_ms: int = 5_000
) -> None:
    """Verify current `FIND-NET-01` formula: `ban_until == saturating_add(created_at, arg_ms)`."""
    assert_banned_addr_schema(entry)
    assert isinstance(arg_ms, int) and not isinstance(
        arg_ms, bool
    ), f"arg_ms must be int: {arg_ms!r}"
    created_at = int(entry["created_at"], 16)
    ban_until = int(entry["ban_until"], 16)
    expected = min(U64_MAX, created_at + arg_ms)
    if expected == U64_MAX:
        assert ban_until == U64_MAX, f"Expected saturated u64::MAX, got {ban_until}"
        return
    assert abs(ban_until - expected) <= tolerance_ms, (
        f"FIND-NET-01 formula mismatch: ban_until={ban_until}, "
        f"expected={expected} (created_at={created_at}, arg_ms={arg_ms}, tol={tolerance_ms})"
    )


def assert_sync_state_schema(sync_state: Any) -> Dict[str, Any]:
    """Validate `sync_state()` exact 16-key schema and strict wire encoding."""
    _assert_exact_keys(sync_state, SYNC_STATE_KEYS, "sync_state")
    assert (
        "orphan_blocks_size" not in sync_state
    ), "Deprecated orphan_blocks_size must be absent"
    for bool_key in ("ibd", "assume_valid_target_reached", "min_chain_work_reached"):
        _assert_bool(sync_state[bool_key], f"sync_state.{bool_key}")
    for h256_key in ("assume_valid_target", "unverified_tip_hash", "tip_hash"):
        assert_hex_h256(sync_state[h256_key], f"sync_state.{h256_key}")
    assert_hex_uint(
        sync_state["min_chain_work"], "sync_state.min_chain_work", max_bits=128
    )
    for u64_key in (
        "best_known_block_number",
        "best_known_block_timestamp",
        "orphan_blocks_count",
        "inflight_blocks_count",
        "unverified_tip_number",
        "tip_number",
        "fast_time",
        "normal_time",
        "low_time",
    ):
        assert_hex_uint(sync_state[u64_key], f"sync_state.{u64_key}", max_bits=64)
    return sync_state


def _parse_tip_number_from_rpc(raw_tip: Any) -> int:
    if isinstance(raw_tip, int) and not isinstance(raw_tip, bool):
        assert raw_tip >= 0, f"get_tip_block_number returned negative int: {raw_tip}"
        return raw_tip
    return assert_hex_uint(raw_tip, "get_tip_block_number")


def _parse_tip_header(tip_header: Any) -> Tuple[int, str, int]:
    assert isinstance(
        tip_header, dict
    ), f"get_tip_header() must be dict, got {type(tip_header).__name__}"
    for key in ("number", "hash", "timestamp"):
        assert key in tip_header, f"get_tip_header() missing key {key!r}"
    number = assert_hex_uint(tip_header["number"], "tip_header.number")
    block_hash = assert_hex_h256(tip_header["hash"], "tip_header.hash")
    timestamp = assert_hex_uint(tip_header["timestamp"], "tip_header.timestamp")
    return number, block_hash, timestamp


def _reconcile_sync_state_values(
    sync_state: Dict[str, Any],
    tip_info: Tuple[int, str, int],
    bc_info: Optional[Dict[str, Any]],
    spec: SyncOracleSpec,
) -> None:
    hdr_num, hdr_hash, hdr_ts = tip_info
    tip_num = int(sync_state["tip_number"], 16)
    unv_num = int(sync_state["unverified_tip_number"], 16)
    best_num = int(sync_state["best_known_block_number"], 16)
    best_ts = int(sync_state["best_known_block_timestamp"], 16)
    orphan_cnt = int(sync_state["orphan_blocks_count"], 16)
    inflight_cnt = int(sync_state["inflight_blocks_count"], 16)
    quantiles = (
        int(sync_state["fast_time"], 16),
        int(sync_state["normal_time"], 16),
        int(sync_state["low_time"], 16),
    )

    assert (
        tip_num == hdr_num
    ), f"INV-NET-04: sync_state.tip_number ({tip_num}) != header ({hdr_num})"
    assert (
        sync_state["tip_hash"] == hdr_hash
    ), f"INV-NET-04: sync_state.tip_hash ({sync_state['tip_hash']}) != header ({hdr_hash})"
    assert (
        unv_num >= tip_num
    ), f"INV-NET-04: unverified_tip_number ({unv_num}) < tip_number ({tip_num})"
    if unv_num == tip_num:
        assert (
            sync_state["unverified_tip_hash"] == sync_state["tip_hash"]
        ), "INV-NET-04: unverified_tip_hash != tip_hash when heights are equal"
    assert (
        quantiles[0] <= quantiles[1] <= quantiles[2]
    ), f"INV-NET-04: quantile order violated: {quantiles}"

    if bc_info is not None:
        assert (
            isinstance(bc_info, dict) and "is_initial_block_download" in bc_info
        ), f"get_blockchain_info() malformed: {bc_info!r}"
        bc_ibd = _assert_bool(
            bc_info["is_initial_block_download"],
            "blockchain_info.is_initial_block_download",
        )
        assert sync_state["ibd"] is bc_ibd, (
            f"INV-NET-04: sync_state.ibd ({sync_state['ibd']}) != "
            f"blockchain_info.is_initial_block_download ({bc_ibd})"
        )

    _check_sync_spec_expectations(
        sync_state,
        (
            tip_num,
            unv_num,
            best_num,
            best_ts,
            orphan_cnt,
            inflight_cnt,
            quantiles,
            hdr_ts,
        ),
        spec,
    )


def _check_sync_spec_expectations(
    sync_state: Dict[str, Any],
    metrics: Tuple[int, int, int, int, int, int, Tuple[int, int, int], int],
    spec: SyncOracleSpec,
) -> None:
    tip_num, unv_num, best_num, best_ts, orphan_cnt, inflight_cnt, quantiles, hdr_ts = (
        metrics
    )
    if spec.expect_ibd is not None:
        assert (
            sync_state["ibd"] is spec.expect_ibd
        ), f"INV-NET-04: sync_state.ibd={sync_state['ibd']!r}, expected {spec.expect_ibd!r}"
    if spec.expected_tip_number is not None:
        assert (
            tip_num == spec.expected_tip_number
        ), f"INV-NET-04: tip_number={tip_num}, expected {spec.expected_tip_number}"
    if spec.expected_tip_hash is not None:
        assert (
            sync_state["tip_hash"] == spec.expected_tip_hash
        ), f"INV-NET-04: tip_hash={sync_state['tip_hash']}, expected {spec.expected_tip_hash}"
    if spec.expected_best_known_number is not None:
        assert best_num == spec.expected_best_known_number, (
            f"INV-NET-04: best_known_block_number={best_num}, "
            f"expected {spec.expected_best_known_number}"
        )
    if spec.expected_best_known_timestamp is not None:
        assert best_ts == spec.expected_best_known_timestamp, (
            f"INV-NET-04: best_known_block_timestamp={best_ts}, "
            f"expected {spec.expected_best_known_timestamp}"
        )
    if spec.expect_default_quantiles:
        assert (
            quantiles == DEFAULT_TIME_QUANTILES
        ), f"INV-NET-04: quantiles={quantiles}, expected {DEFAULT_TIME_QUANTILES}"
    if spec.expect_min_chain_work_reached is not None:
        assert (
            sync_state["min_chain_work_reached"] is spec.expect_min_chain_work_reached
        ), "min_chain_work_reached mismatch"
    if spec.expect_assume_valid_reached is not None:
        assert (
            sync_state["assume_valid_target_reached"]
            is spec.expect_assume_valid_reached
        ), "assume_valid_target_reached mismatch"
    if spec.expect_p2p_synced:
        assert (
            unv_num == tip_num
        ), f"P2P synced: unverified_tip ({unv_num}) != tip ({tip_num})"
        assert sync_state["unverified_tip_hash"] == sync_state["tip_hash"]
        assert (
            best_num == tip_num
        ), f"P2P synced: best_known ({best_num}) != tip ({tip_num})"
        assert (
            best_ts == hdr_ts
        ), f"P2P synced: best_known_ts ({best_ts}) != tip_ts ({hdr_ts})"
        assert orphan_cnt == 0, f"P2P synced: orphan_blocks_count={orphan_cnt} != 0"
        assert (
            inflight_cnt == 0
        ), f"P2P synced: inflight_blocks_count={inflight_cnt} != 0"


def _reconcile_peers_with_sync_state(
    peers: Any, sync_state: Dict[str, Any], spec: SyncOracleSpec
) -> None:
    assert isinstance(peers, list), f"peers must be list, got {type(peers).__name__}"
    tip_num = int(sync_state["tip_number"], 16)
    for peer in peers:
        assert_remote_node_schema(peer)
        p_sync = peer["sync_state"]
        if p_sync is None or not spec.expect_p2p_synced:
            continue
        assert (
            int(p_sync["inflight_count"], 16) == 0
        ), f"P2P synced peer {peer['node_id']} still has inflight_count={p_sync['inflight_count']}"
        if p_sync["last_common_header_number"] is not None:
            common_num = int(p_sync["last_common_header_number"], 16)
            assert (
                common_num <= tip_num
            ), f"Peer {peer['node_id']} last_common_header_number ({common_num}) > tip ({tip_num})"


def assert_sync_state_consistent(
    rpc: Any,
    sync_state: Any,
    *,
    peers: Optional[Sequence[Dict[str, Any]]] = None,
    spec: Optional[SyncOracleSpec] = None,
) -> Dict[str, Any]:
    """Reconcile `sync_state` against `get_tip_header`, `get_tip_block_number`, & `blockchain`."""
    assert_sync_state_schema(sync_state)
    effective_spec = spec or SyncOracleSpec()
    tip_info = _parse_tip_header(rpc.get_tip_header())
    if hasattr(rpc, "get_tip_block_number"):
        rpc_tip_num = _parse_tip_number_from_rpc(rpc.get_tip_block_number())
        assert rpc_tip_num == tip_info[0], (
            f"INV-NET-04: get_tip_block_number ({rpc_tip_num}) != "
            f"get_tip_header.number ({tip_info[0]})"
        )
    bc_info = (
        rpc.get_blockchain_info() if effective_spec.check_blockchain_info else None
    )
    _reconcile_sync_state_values(sync_state, tip_info, bc_info, effective_spec)
    if peers is not None:
        _reconcile_peers_with_sync_state(peers, sync_state, effective_spec)
    return sync_state


def assert_network_active_state(
    local_info: Any,
    expected_active: bool,
    *,
    expected_peer_ids: Optional[Iterable[str]] = None,
    peers: Optional[Sequence[Dict[str, Any]]] = None,
) -> None:
    """Verify `INV-NET-03` active flag and optionally preserved peer connections."""
    assert_local_node_info(local_info, expected_active=expected_active)
    if peers is not None:
        by_id = _index_peers_by_node_id(local_info, peers)
        if expected_peer_ids is not None:
            expected_set = set(expected_peer_ids)
            assert expected_set.issubset(by_id.keys()), (
                f"INV-NET-03: expected preserved peers {sorted(expected_set)}, "
                f"got {sorted(by_id.keys())}"
            )


def assert_quota_and_protocols(
    local_info: Any, peers: Any, quota_spec: QuotaSpec
) -> None:
    """Verify `INV-NET-05`: non-whitelist inbound/outbound quotas & mandatory protocols."""
    assert_local_node_info(local_info)
    by_id = _index_peers_by_node_id(local_info, peers)
    wl_ids = set(quota_spec.whitelist_node_ids)
    non_wl_peers = [peer for pid, peer in by_id.items() if pid not in wl_ids]

    outbound_peers = [p for p in non_wl_peers if p["is_outbound"]]
    non_outbound_peers = [p for p in non_wl_peers if not p["is_outbound"]]
    max_inbound = max(0, quota_spec.max_peers - quota_spec.max_outbound_peers)
    extra_block_relay = (
        0 if quota_spec.disable_block_relay_only else MAX_OUTBOUND_BLOCK_RELAY
    )

    assert len(outbound_peers) <= quota_spec.max_outbound_peers, (
        f"INV-NET-05: non-whitelist outbound peers ({len(outbound_peers)}) > "
        f"max_outbound_peers ({quota_spec.max_outbound_peers})"
    )
    assert len(non_wl_peers) <= quota_spec.max_peers + extra_block_relay, (
        f"INV-NET-05: non-whitelist total peers ({len(non_wl_peers)}) > "
        f"max_peers ({quota_spec.max_peers}) + block_relay ({extra_block_relay})"
    )
    assert len(non_outbound_peers) <= max_inbound + extra_block_relay, (
        f"INV-NET-05: non-outbound non-whitelist peers ({len(non_outbound_peers)}) > "
        f"max_inbound ({max_inbound}) + block_relay ({extra_block_relay})"
    )


def assert_net_disabled_error(resp: Any) -> Dict[str, Any]:
    """Verify `INV-NET-07`: disabled `Net` RPC module fails with `-4 RPCModuleIsDisabled`."""
    assert isinstance(resp, dict), f"JSON-RPC response must be dict: {resp!r}"
    assert (
        "error" in resp and "result" not in resp
    ), f"Expected JSON-RPC error response: {resp!r}"
    err = resp["error"]
    assert isinstance(err, dict), f"JSON-RPC error must be dict: {err!r}"
    assert err.get("code") == -4, f"INV-NET-07: expected code -4, got {err!r}"
    msg = err.get("message")
    assert (
        isinstance(msg, str) and "module `Net`" in msg
    ), f"INV-NET-07: expected Net disabled message, got {err!r}"
    return err


def assert_cross_transport_equal(
    http_resp: Any, other_resp: Any, *, label: str = "transport"
) -> None:
    """Verify `INV-NET-07`: HTTP vs WS/TCP JSON-RPC result or error parity."""
    assert isinstance(http_resp, dict) and isinstance(
        other_resp, dict
    ), f"{label}: responses must be dicts"
    if "error" in http_resp:
        assert (
            "error" in other_resp and "result" not in other_resp
        ), f"{label}: expected error parity; http={http_resp!r}, other={other_resp!r}"
        err_a, err_b = http_resp["error"], other_resp["error"]
        assert isinstance(err_a, dict) and isinstance(err_b, dict)
        assert err_a.get("code") == err_b.get(
            "code"
        ), f"{label}: error code mismatch {err_a!r} vs {err_b!r}"
        assert err_a.get("message") == err_b.get(
            "message"
        ), f"{label}: error message mismatch {err_a!r} vs {err_b!r}"
        return
    assert (
        "result" in http_resp and "result" in other_resp and "error" not in other_resp
    ), f"{label}: expected result parity; http={http_resp!r}, other={other_resp!r}"
    assert (
        http_resp["result"] == other_resp["result"]
    ), f"{label}: result mismatch {http_resp['result']!r} vs {other_resp['result']!r}"


_LOOPBACK_CANDIDATE_RULES: Dict[
    Tuple[str, str], Tuple[int, Optional[Tuple[str, str]]]
] = {
    ("ip4", "127.0.0.1"): (0, None),
    ("ip4", "0.0.0.0"): (1, ("/ip4/0.0.0.0/", "/ip4/127.0.0.1/")),
    ("ip6", "::1"): (2, None),
    ("ip6", "::"): (3, ("/ip6/::/", "/ip6/::1/")),
}


def _rank_dialable_candidate(
    tokens: List[Tuple[str, Optional[str]]], addr: str, prefer_ws: bool
) -> Optional[Tuple[int, str]]:
    has_ws = any(proto in ("ws", "wss") for proto, _ in tokens)
    has_tcp = any(proto == "tcp" for proto, _ in tokens)
    if has_ws != prefer_ws or not has_tcp:
        return None
    first_proto, first_val = tokens[0]
    rule = _LOOPBACK_CANDIDATE_RULES.get((first_proto, first_val or ""))
    if rule is None:
        return None
    rank, rewrite = rule
    rewritten = addr if rewrite is None else addr.replace(rewrite[0], rewrite[1], 1)
    return (rank, rewritten)


def select_dialable_p2p_address(
    local_info: Any, fallback_port: Optional[int] = None, *, prefer_ws: bool = False
) -> str:
    """Pick a loopback-dialable multiaddr from `local_node_info` (never blind `addresses[0]`)."""
    assert isinstance(
        local_info, dict
    ), f"local_info must be dict, got {type(local_info).__name__}"
    node_id = assert_peer_id(local_info.get("node_id"), "local_info.node_id")
    addresses = local_info.get("addresses")
    assert isinstance(
        addresses, list
    ), f"local_info.addresses must be list: {addresses!r}"

    candidates: List[Tuple[int, str]] = []
    for idx, entry in enumerate(addresses):
        assert (
            isinstance(entry, dict) and "address" in entry
        ), f"local_info.addresses[{idx}] malformed: {entry!r}"
        tokens, peer_id = _parse_multiaddr_tokens(
            entry["address"], f"addresses[{idx}].address"
        )
        if peer_id is not None and peer_id != node_id:
            continue
        ranked = _rank_dialable_candidate(tokens, entry["address"], prefer_ws)
        if ranked is not None:
            rank, dial_addr = ranked
            if peer_id is None:
                dial_addr = f"{dial_addr}/p2p/{node_id}"
            candidates.append((rank, dial_addr))

    if candidates:
        candidates.sort(key=lambda item: item[0])
        return candidates[0][1]

    if fallback_port is not None:
        assert (
            isinstance(fallback_port, int)
            and not isinstance(fallback_port, bool)
            and 1 <= fallback_port <= 65535
        ), f"fallback_port must be 1..65535 int, got {fallback_port!r}"
        ws_suffix = "/ws" if prefer_ws else ""
        return f"/ip4/127.0.0.1/tcp/{fallback_port}{ws_suffix}/p2p/{node_id}"

    raise AssertionError(
        f"No dialable loopback P2P address (prefer_ws={prefer_ws}) found in "
        f"local_info.addresses={addresses!r}"
    )


def select_local_p2p_addr(local_info: Any, want_ws: bool = False) -> str:
    """Compatibility alias for `select_dialable_p2p_address(..., prefer_ws=want_ws)`."""
    return select_dialable_p2p_address(local_info, prefer_ws=want_ws)


class NetAsserter:
    """Domain 4 multi-node reconciler checking `INV-NET-01` .. `INV-NET-07` & `INV-CHAIN-01`."""

    def __init__(self, rpc_client: Any) -> None:
        self.rpc = rpc_client

    def capture(self, include_stats: bool = True) -> NetSnapshot:
        """Capture a point-in-time multi-RPC snapshot for one node."""
        local_info = self.rpc.local_node_info()
        peers = self.rpc.get_peers()
        banned = self.rpc.get_banned_addresses()
        sync_state = self.rpc.sync_state()
        tip_header = self.rpc.get_tip_header()
        tip_number = _parse_tip_number_from_rpc(self.rpc.get_tip_block_number())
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
        """Validate exact key sets & strict wire encoding of all 4 Net view RPCs."""
        assert isinstance(
            snap, NetSnapshot
        ), f"Expected NetSnapshot, got {type(snap).__name__}"
        assert_local_node_info(snap.local_info)
        assert_sync_state_schema(snap.sync_state)
        assert isinstance(snap.peers, list), "snap.peers must be list"
        for peer in snap.peers:
            assert_remote_node_schema(peer)
        _validate_banned_list(snap.banned)

    def assert_inv_net_01_local(self, snap: NetSnapshot) -> None:
        """Verify `INV-NET-01` locally: `connections == len(get_peers())` & caps."""
        assert_peers_consistent_with_local_info(snap.local_info, snap.peers)

    def assert_inv_net_01_pair(
        self,
        dialer_snap: NetSnapshot,
        listener_snap: NetSnapshot,
        is_block_relay_only: bool = False,
    ) -> None:
        """Verify `INV-NET-01` symmetric edge between dialer and listener snapshots."""
        assert_peers_consistent_with_local_info(
            dialer_snap.local_info,
            dialer_snap.peers,
            peer_local_info=listener_snap.local_info,
            peer_peers=listener_snap.peers,
            is_block_relay_only=is_block_relay_only,
        )
        if not is_block_relay_only:
            listener_id = listener_snap.local_info["node_id"]
            dialer_id = dialer_snap.local_info["node_id"]
            dialer_edge = next(
                p for p in dialer_snap.peers if p["node_id"] == listener_id
            )
            listener_edge = next(
                p for p in listener_snap.peers if p["node_id"] == dialer_id
            )
            assert dialer_edge["is_outbound"] is True, (
                f"INV-NET-01: dialer ({dialer_id}) must see listener ({listener_id}) "
                "with is_outbound=True"
            )
            assert listener_edge["is_outbound"] is False, (
                f"INV-NET-01: listener ({listener_id}) must see dialer ({dialer_id}) "
                "with is_outbound=False"
            )

    def assert_inv_net_02_banned(
        self,
        snap: NetSnapshot,
        subnet_or_ip: str,
        expected_reason: Optional[str] = None,
        min_ban_until: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Verify `INV-NET-02` banned entry presence and schema on a snapshot."""
        return assert_banned_entry(
            snap.banned,
            subnet_or_ip,
            expected_reason=expected_reason,
            min_ban_until=min_ban_until,
        )

    def assert_inv_net_03_active(
        self, snap: NetSnapshot, expected_active: bool
    ) -> None:
        """Verify `INV-NET-03` network active flag consistency on a snapshot."""
        assert_network_active_state(snap.local_info, expected_active, peers=snap.peers)

    def assert_inv_net_04_sync(
        self, snap: NetSnapshot, spec: Optional[SyncOracleSpec] = None
    ) -> None:
        """Verify `INV-NET-04` on a captured `NetSnapshot` (no extra RPC drift)."""
        assert_sync_state_schema(snap.sync_state)
        effective_spec = spec or SyncOracleSpec(
            check_blockchain_info=snap.blockchain_info is not None
        )
        tip_info = _parse_tip_header(snap.tip_header)
        assert (
            snap.tip_number == tip_info[0]
        ), f"INV-NET-04: snap.tip_number ({snap.tip_number}) != header ({tip_info[0]})"
        _reconcile_sync_state_values(
            snap.sync_state,
            tip_info,
            snap.blockchain_info if effective_spec.check_blockchain_info else None,
            effective_spec,
        )
        _reconcile_peers_with_sync_state(snap.peers, snap.sync_state, effective_spec)

    def assert_inv_net_05_quota(self, snap: NetSnapshot, quota_spec: QuotaSpec) -> None:
        """Verify `INV-NET-05` quota & mandatory protocol invariants on a snapshot."""
        assert_quota_and_protocols(snap.local_info, snap.peers, quota_spec)
