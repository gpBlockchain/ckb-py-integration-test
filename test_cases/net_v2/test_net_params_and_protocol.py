# pylint: disable=too-many-lines
"""Domain 4 (FG-NET-01) Net RPC full parameterized protocol, boundary & Batch suite.

Covers the exact 25 atomic test points assigned to `FG-NET-01` (`4.B.1`) in
`docs/test-design/domains/net.md` and `docs/test-design/rpc/net_and_sync_control.md`:
- `NET-IN-01` .. `NET-IN-16` (16)
- `NET-IN-18` .. `NET-IN-25` (8)
- `NET-ST-12` (1)

Reuses the module-scoped 0-block `net_zero_block_node` fixture (plus a single
lazy 1-block peer node with `premine_blocks=1` out of IBD for live
`add_node`/`remove_node` boundary checks), locks `FIND-NET-01`, `FIND-NET-02`,
`FIND-NET-03`, and `FIND-NET-06` against real CKB behavior, and uses zero bare
`time.sleep()` calls.
"""

from contextlib import ExitStack
import hashlib
import time
from typing import Any, Dict, Iterator, List, Tuple

import pytest

from framework.boundary_cases import (
    INVALID_BOOL_CASES,
    INVALID_ENUM_CASES,
    INVALID_UINT64_CASES,
    RUST_PLUS_SIGN_UINT_CASES,
    make_jsonrpc_frame_cases,
)
from framework.light_fixture import (
    assert_jsonrpc_error,
    assert_jsonrpc_result,
    find_free_port,
)
from framework.net_asserter import (
    DEFAULT_BAN_DURATION_MS,
    U64_MAX,
    assert_ban_double_add_formula,
    assert_banned_addr_schema,
    assert_local_node_info,
    assert_peer_id,
    assert_sync_state_schema,
)
from framework.rpc import RPCClient, UNSET
from framework.test_node import CkbNode
from test_cases.net_v2.conftest import (
    ManagedNetNode,
    NetNodeFactory,
    NetNodeSpec,
    connect_pair,
    disconnect_pair,
    wait_peer_absent,
    wait_peer_present,
)

pytestmark = [pytest.mark.l0_smoke, pytest.mark.domain_net]

_BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

ZERO_PARAM_NET_METHODS: Tuple[str, ...] = (
    "local_node_info",
    "get_peers",
    "get_banned_addresses",
    "clear_banned_addresses",
    "sync_state",
    "ping_peers",
)

PARAM_NET_METHODS: Tuple[str, ...] = (
    "set_ban",
    "set_network_active",
    "add_node",
    "remove_node",
)

ALL_NET_METHODS: Tuple[str, ...] = ZERO_PARAM_NET_METHODS + PARAM_NET_METHODS


def _b58encode(raw: bytes) -> str:
    num = int.from_bytes(raw, "big")
    chars: List[str] = []
    while num > 0:
        num, rem = divmod(num, 58)
        chars.append(_BASE58_ALPHABET[rem])
    leading_zeros = len(raw) - len(raw.lstrip(b"\x00"))
    return "1" * leading_zeros + "".join(reversed(chars))


def _make_valid_peer_id(seed: int) -> str:
    """Build a deterministic, valid CKB/Tentacle SHA2-256 multihash PeerId."""
    digest = hashlib.sha256(f"ckb-net-v2-peer-{seed}".encode("utf-8")).digest()
    peer_id = _b58encode(b"\x12\x20" + digest)
    return assert_peer_id(peer_id, f"synthetic_peer_id[{seed}]")


def _strip_p2p_segment(multiaddr: str) -> str:
    """Remove trailing `/p2p/<peer_id>` from a multiaddr string if present."""
    marker = "/p2p/"
    return multiaddr.split(marker, 1)[0] if marker in multiaddr else multiaddr


def _find_ban_entry(client: RPCClient, expected_address: str) -> Dict[str, Any]:
    """Fetch `get_banned_addresses()`, validate schemas, and find exact address."""
    banned = assert_jsonrpc_result(client.call_full("get_banned_addresses", []))
    assert isinstance(banned, list), f"Expected list, got {banned!r}"
    matched = []
    for entry in banned:
        assert_banned_addr_schema(entry)
        if entry["address"] == expected_address:
            matched.append(entry)
    assert len(matched) == 1, (
        f"Expected exactly 1 entry for {expected_address!r}, "
        f"got {matched!r} in {banned!r}"
    )
    return matched[0]


@pytest.fixture(name="net_client")
def fixture_net_client(net_zero_block_node: CkbNode) -> Iterator[RPCClient]:
    """Provide a clean RPC client on `net_zero_block_node` with ban/active hygiene."""
    client = net_zero_block_node.getClient()
    assert_jsonrpc_result(client.call_full("clear_banned_addresses", []))
    assert_jsonrpc_result(client.call_full("set_network_active", [True]))
    try:
        yield client
    finally:
        client.call_full("clear_banned_addresses", [])
        client.call_full("set_network_active", [True])


@pytest.fixture(scope="module", name="aux_peer_node")
def fixture_aux_peer_node(
    request: pytest.FixtureRequest,
) -> Iterator[ManagedNetNode]:
    """Lazy module-scoped 1-block peer (out of IBD) used for live add/remove_node checks.

    Pre-mining 1 block ensures `aux_peer_node` exits IBD so `in_ibd_process`
    does not auto-disconnect outbound sessions from `net_zero_block_node`.
    """
    with ExitStack() as stack:
        factory = NetNodeFactory(stack=stack, request=request)
        managed = factory.create(
            NetNodeSpec(
                name="net_params_aux_peer",
                premine_blocks=1,
                wait_indexer=False,
                ckb_config_overrides={
                    "ckb_network_connect_outbound_interval_secs": 0,
                    "ckb_network_discovery_local_address": False,
                },
            )
        )
        yield managed


# ===========================================================================
# NET-IN-01 .. NET-IN-04: Transport Framing, Arity & Map/Extra-Arg Contracts
# ===========================================================================


# TEST-MAP: NET-IN-01
@pytest.mark.atomic_ids("NET-IN-01")
@pytest.mark.parametrize("method", ALL_NET_METHODS)
def test_net_in_01_protocol_framing_and_http_get(
    net_client: RPCClient, method: str
) -> None:
    """NET-IN-01: Framing errors, scalar params, and HTTP GET 405 across all 10 RPCs."""
    for case_id, payload, expected_code in make_jsonrpc_frame_cases(method):
        if case_id == "params_map":
            continue
        http_resp = net_client.call_raw(payload)
        assert (
            http_resp.status_code == 200
        ), f"{method}/{case_id}: HTTP {http_resp.status_code}"
        assert_jsonrpc_error(http_resp.json(), expected_code)

    get_resp = net_client.call_raw(
        {"jsonrpc": "2.0", "id": 1, "method": method, "params": []},
        method="GET",
    )
    assert (
        get_resp.status_code == 405
    ), f"{method}: expected HTTP 405 for GET, got {get_resp.status_code}"


# TEST-MAP: NET-IN-02
@pytest.mark.atomic_ids("NET-IN-02")
@pytest.mark.parametrize("method", ZERO_PARAM_NET_METHODS)
def test_net_in_02_zero_param_methods_valid_and_invalid(
    net_client: RPCClient, method: str
) -> None:
    """NET-IN-02: 6 zero-param methods accept []/omitted and reject any args or map."""
    for params in ([], UNSET):
        result = assert_jsonrpc_result(net_client.call_full(method, params))
        if method == "local_node_info":
            assert_local_node_info(result)
        elif method == "sync_state":
            assert_sync_state_schema(result)
        elif method in ("get_peers", "get_banned_addresses"):
            assert isinstance(result, list)
        else:
            assert result is None

    for bad_params in ([None], [0], ["extra"], {}):
        resp = net_client.call_full(method, bad_params)
        assert_jsonrpc_error(resp, -32602, "No parameters were expected")


# TEST-MAP: NET-IN-03
@pytest.mark.atomic_ids("NET-IN-03")
@pytest.mark.parametrize(
    "case_id,method,bad_params,expected_msg",
    [
        ("set_ban_empty", "set_ban", [], "Missing required parameter `address`"),
        ("set_ban_omit", "set_ban", UNSET, "Missing required parameter `address`"),
        (
            "set_ban_missing_cmd",
            "set_ban",
            ["192.0.2.1"],
            "Missing required parameter `command`",
        ),
        (
            "set_ban_map",
            "set_ban",
            {"address": "192.0.2.1", "command": "delete"},
            "invalid type map, expect an array or null",
        ),
        ("active_empty", "set_network_active", [], "Invalid params"),
        ("active_omit", "set_network_active", UNSET, "Invalid params"),
        ("active_map", "set_network_active", {"state": True}, "Invalid params"),
        ("add_node_empty", "add_node", [], "Invalid params"),
        ("add_node_omit", "add_node", UNSET, "Invalid params"),
        (
            "add_node_missing_addr",
            "add_node",
            [_make_valid_peer_id(3)],
            "Invalid params",
        ),
        (
            "add_node_map",
            "add_node",
            {
                "peer_id": _make_valid_peer_id(3),
                "address": "/ip4/127.0.0.1/tcp/8115",
            },
            "Invalid params",
        ),
        ("remove_node_empty", "remove_node", [], "Invalid params"),
        ("remove_node_omit", "remove_node", UNSET, "Invalid params"),
        (
            "remove_node_map",
            "remove_node",
            {"peer_id": _make_valid_peer_id(3)},
            "Invalid params",
        ),
    ],
    ids=[
        "set_ban_empty",
        "set_ban_omit",
        "set_ban_missing_cmd",
        "set_ban_map",
        "active_empty",
        "active_omit",
        "active_map",
        "add_node_empty",
        "add_node_omit",
        "add_node_missing_addr",
        "add_node_map",
        "remove_node_empty",
        "remove_node_omit",
        "remove_node_map",
    ],
)
def test_net_in_03_missing_required_and_params_map(
    net_client: RPCClient,
    case_id: str,
    method: str,
    bad_params: Any,
    expected_msg: str,
) -> None:
    """NET-IN-03: Missing required params and Params::Map fail with -32602."""
    resp = net_client.call_full(method, bad_params)
    assert_jsonrpc_error(resp, -32602, expected_msg)
    assert case_id


# TEST-MAP: NET-IN-04
@pytest.mark.atomic_ids("NET-IN-04")
def test_net_in_04_extra_positional_args_asymmetry(net_client: RPCClient) -> None:
    """NET-IN-04: set_ban ignores 6th+ positional args; other 3 methods reject extras."""
    peer_id = _make_valid_peer_id(4)

    # set_ban has trailing Option<T> params -> macro silently drops 6th+ args.
    res_del = assert_jsonrpc_result(
        net_client.call_full(
            "set_ban", ["192.0.2.4", "delete", None, None, None, "extra_6th"]
        )
    )
    assert res_del is None
    res_ins = assert_jsonrpc_result(
        net_client.call_full(
            "set_ban",
            ["192.0.2.4", "insert", "0xea60", False, "extra-ok", "extra_6th", 7],
        )
    )
    assert res_ins is None
    entry = _find_ban_entry(net_client, "192.0.2.4/32")
    assert entry["ban_reason"] == "extra-ok"

    # Non-Option parameterized Net RPCs strictly reject extra positional arguments.
    assert_jsonrpc_error(
        net_client.call_full("set_network_active", [True, "extra"]),
        -32602,
    )
    assert_jsonrpc_error(
        net_client.call_full("add_node", [peer_id, "/ip4/127.0.0.1/tcp/8115", "extra"]),
        -32602,
    )
    assert_jsonrpc_error(
        net_client.call_full("remove_node", [peer_id, "extra"]),
        -32602,
    )


# ===========================================================================
# NET-IN-05 .. NET-IN-15: set_ban Full Field Boundaries & Priority Sentinels
# ===========================================================================


# TEST-MAP: NET-IN-05
@pytest.mark.atomic_ids("NET-IN-05")
@pytest.mark.parametrize(
    "case_id,address,expected_stored",
    [
        ("ipv4_bare", "192.0.2.1", "192.0.2.1/32"),
        ("ipv4_slash32", "192.0.2.2/32", "192.0.2.2/32"),
        ("ipv4_slash24", "192.0.2.0/24", "192.0.2.0/24"),
        ("ipv4_slash8", "10.0.0.0/8", "10.0.0.0/8"),
        ("ipv4_nonzero_host_bits", "192.0.2.5/24", "192.0.2.0/24"),
        ("ipv4_loopback", "127.0.0.1", "127.0.0.1/32"),
        ("ipv4_wide_slash1", "0.0.0.0/1", "0.0.0.0/1"),
    ],
    ids=[
        "ipv4_bare",
        "ipv4_slash32",
        "ipv4_slash24",
        "ipv4_slash8",
        "ipv4_nonzero_host_bits",
        "ipv4_loopback",
        "ipv4_wide_slash1",
    ],
)
def test_net_in_05_set_ban_valid_ipv4_and_cidr(
    net_client: RPCClient, case_id: str, address: str, expected_stored: str
) -> None:
    """NET-IN-05: Valid IPv4 hosts/CIDRs store with ipnetwork normalization and delete."""
    try:
        res = assert_jsonrpc_result(
            net_client.call_full(
                "set_ban", [address, "insert", "0xea60", False, f"v4-{case_id}"]
            )
        )
        assert res is None
        entry = _find_ban_entry(net_client, expected_stored)
        assert entry["ban_reason"] == f"v4-{case_id}"
    finally:
        del_res = assert_jsonrpc_result(
            net_client.call_full("set_ban", [address, "delete"])
        )
        assert del_res is None
    assert net_client.get_banned_addresses() == []


# TEST-MAP: NET-IN-06
@pytest.mark.atomic_ids("NET-IN-06")
@pytest.mark.parametrize(
    "case_id,address,expected_stored",
    [
        ("ipv6_compressed_bare", "2001:db8::1", "2001:db8::1/128"),
        (
            "ipv6_full_expanded",
            "2001:0db8:0000:0000:0000:0000:0000:0001/128",
            "2001:db8::1/128",
        ),
        ("ipv6_slash32", "2001:db8::/32", "2001:db8::/32"),
        ("ipv6_loopback", "::1", "::1/128"),
        ("ipv6_v4_mapped", "::ffff:192.0.2.1", "192.0.2.1/32"),
        ("ipv6_unspec_slash64", "::/64", "::/64"),
    ],
    ids=[
        "ipv6_compressed_bare",
        "ipv6_full_expanded",
        "ipv6_slash32",
        "ipv6_loopback",
        "ipv6_v4_mapped",
        "ipv6_unspec_slash64",
    ],
)
def test_net_in_06_set_ban_valid_ipv6_and_cidr(
    net_client: RPCClient, case_id: str, address: str, expected_stored: str
) -> None:
    """NET-IN-06: Valid IPv6 compressed/full/CIDR/mapped forms normalize cleanly."""
    try:
        res = assert_jsonrpc_result(
            net_client.call_full(
                "set_ban", [address, "insert", "0xea60", False, f"v6-{case_id}"]
            )
        )
        assert res is None
        entry = _find_ban_entry(net_client, expected_stored)
        assert entry["ban_reason"] == f"v6-{case_id}"
    finally:
        del_res = assert_jsonrpc_result(
            net_client.call_full("set_ban", [address, "delete"])
        )
        assert del_res is None
    assert net_client.get_banned_addresses() == []


# TEST-MAP: NET-IN-07
@pytest.mark.atomic_ids("NET-IN-07")
@pytest.mark.parametrize(
    "case_id,bad_address,is_str",
    [
        ("empty_str", "", True),
        ("ipv4_with_port", "192.0.2.1:8115", True),
        ("multiaddr", "/ip4/192.0.2.1/tcp/8115", True),
        ("hostname_localhost", "localhost", True),
        ("hostname_domain", "example.com", True),
        ("octet_overflow", "256.0.0.1", True),
        ("v4_mask_33", "192.0.2.1/33", True),
        ("v6_mask_129", "2001:db8::1/129", True),
        ("negative_mask", "192.0.2.1/-1", True),
        ("whitespace_padded", " 192.0.2.1 ", True),
        ("wrong_type_null", None, False),
        ("wrong_type_int", 0, False),
        ("wrong_type_bool", True, False),
        ("wrong_type_dict", {}, False),
        ("wrong_type_list", [], False),
    ],
    ids=[
        "empty_str",
        "ipv4_with_port",
        "multiaddr",
        "hostname_localhost",
        "hostname_domain",
        "octet_overflow",
        "v4_mask_33",
        "v6_mask_129",
        "negative_mask",
        "whitespace_padded",
        "wrong_type_null",
        "wrong_type_int",
        "wrong_type_bool",
        "wrong_type_dict",
        "wrong_type_list",
    ],
)
def test_net_in_07_set_ban_invalid_address(
    net_client: RPCClient, case_id: str, bad_address: Any, is_str: bool
) -> None:
    """NET-IN-07: Malformed or non-string address returns -32602 with zero side effects."""
    before = net_client.get_banned_addresses()
    resp = net_client.call_full("set_ban", [bad_address, "insert"])
    if is_str:
        expected = (
            "InvalidParams: Expected `params[0]` to be a valid IP address, "
            f"got {bad_address}"
        )
        err = assert_jsonrpc_error(resp, -32602, expected)
        assert expected in err["message"], f"{case_id}: unexpected message {err!r}"
    else:
        assert_jsonrpc_error(resp, -32602)
    assert net_client.get_banned_addresses() == before


# TEST-MAP: NET-IN-08
@pytest.mark.atomic_ids("NET-IN-08")
@pytest.mark.known_ckb_bug("FIND-NET-02")
def test_net_in_08_set_ban_command_enum_and_find_net_02(
    net_client: RPCClient,
) -> None:
    """NET-IN-08 (FIND-NET-02): Only insert/delete succeed; bad command logs `{address}`.

    Upstream fix flip target: once `rpc/src/module/net.rs:727-729` prints `{command}`
    instead of `{address}`, flip the error message assertion to expect `got {bad_cmd}`
    and assert `got {target_ip}` is absent.
    """
    target_ip = "192.0.2.88"
    assert (
        assert_jsonrpc_result(net_client.call_full("set_ban", [target_ip, "insert"]))
        is None
    )
    _find_ban_entry(net_client, f"{target_ip}/32")
    assert (
        assert_jsonrpc_result(net_client.call_full("set_ban", [target_ip, "delete"]))
        is None
    )
    assert net_client.get_banned_addresses() == []

    invalid_cases = list(INVALID_ENUM_CASES(("insert", "delete"), include_none=True))
    invalid_cases.extend(
        [
            ("alias_add", "add"),
            ("alias_remove", "remove"),
            ("alias_ban", "ban"),
            ("padded_insert", " insert "),
        ]
    )
    for case_id, bad_cmd in invalid_cases:
        resp = net_client.call_full("set_ban", [target_ip, bad_cmd])
        if isinstance(bad_cmd, str):
            # FIND-NET-02: rpc/src/module/net.rs:727-729 prints `{address}` instead of `{command}`.
            buggy_msg = (
                "Expected `params[1]` to be in the list [insert, delete], "
                f"got {target_ip}"
            )
            err = assert_jsonrpc_error(resp, -32602, buggy_msg)
            assert buggy_msg in err["message"], f"{case_id}: {err!r}"
            if bad_cmd and bad_cmd not in buggy_msg:
                assert bad_cmd not in err["message"], f"{case_id}: FIND-NET-02 fixed?"
        else:
            assert_jsonrpc_error(resp, -32602)
    assert net_client.get_banned_addresses() == []


# TEST-MAP: NET-IN-09
@pytest.mark.atomic_ids("NET-IN-09")
@pytest.mark.known_ckb_bug("FIND-NET-01")
@pytest.mark.parametrize(
    "case_id,params",
    [
        ("two_args_omit_all", ["192.0.2.91", "insert"]),
        ("three_args_null_time", ["192.0.2.92", "insert", None]),
        ("four_args_null_time_false", ["192.0.2.93", "insert", None, False]),
        ("five_args_all_null", ["192.0.2.94", "insert", None, None, None]),
    ],
)
def test_net_in_09_set_ban_relative_default_24h_equivalence(
    net_client: RPCClient, case_id: str, params: List[Any]
) -> None:
    """NET-IN-09 (FIND-NET-01): All 4 omitted/null relative ban_time forms apply default 24h.

    Upstream fix flip target: once `peer_store_impl.rs:298` stops adding `now_ms`
    a second time, flip `assert_ban_double_add_formula` to
    `ban_until == created_at + DEFAULT_BAN_DURATION_MS`.
    """
    addr = params[0]
    assert assert_jsonrpc_result(net_client.call_full("set_ban", params)) is None
    entry = _find_ban_entry(net_client, f"{addr}/32")
    assert entry["ban_reason"] == "", f"{case_id}: expected empty reason"
    created_at = int(entry["created_at"], 16)
    # FIND-NET-01: net.rs passes `now + 86_400_000`, peer_store adds `now` again.
    assert_ban_double_add_formula(entry, created_at + DEFAULT_BAN_DURATION_MS)


# TEST-MAP: NET-IN-10
@pytest.mark.atomic_ids("NET-IN-10")
@pytest.mark.known_ckb_bug("FIND-NET-01")
def test_net_in_10_set_ban_relative_time_boundaries_and_overflow(
    net_client: RPCClient,
) -> None:
    """NET-IN-10 (FIND-NET-01): Relative ban_time 0 / 60s / near-overflow saturate; u64::MAX errors.

    Upstream fix flip target: once `peer_store_impl.rs:298` stops adding `now_ms`
    twice, flip (a)/(b) to `ban_until == created_at + rel_ms` (0 / 60_000) and
    adjust (c) near-max saturation boundary accordingly.
    """
    # (a) Relative 0ms (both explicit false and omitted absolute) -> FIND-NET-01 ~2*now.
    for addr, params in (
        ("192.0.2.101", ["192.0.2.101", "insert", "0x0", False]),
        ("192.0.2.102", ["192.0.2.102", "insert", "0x0"]),
    ):
        assert assert_jsonrpc_result(net_client.call_full("set_ban", params)) is None
        entry = _find_ban_entry(net_client, f"{addr}/32")
        created_at = int(entry["created_at"], 16)
        assert_ban_double_add_formula(entry, created_at)

    # (b) Relative 60s ("0xea60") -> FIND-NET-01 ~2*now + 60_000.
    assert (
        assert_jsonrpc_result(
            net_client.call_full("set_ban", ["192.0.2.103", "insert", "0xea60", False])
        )
        is None
    )
    entry_60s = _find_ban_entry(net_client, "192.0.2.103/32")
    assert_ban_double_add_formula(entry_60s, int(entry_60s["created_at"], 16) + 60_000)

    # (c) Critical non-overflowing relative value: checked_add succeeds, ban_network saturates.
    now_ms = int(time.time() * 1000)
    near_max_rel = U64_MAX - now_ms - 60_000
    assert (
        assert_jsonrpc_result(
            net_client.call_full(
                "set_ban", ["192.0.2.104", "insert", hex(near_max_rel), False]
            )
        )
        is None
    )
    entry_sat = _find_ban_entry(net_client, "192.0.2.104/32")
    assert int(entry_sat["ban_until"], 16) == U64_MAX

    # (d) Relative u64::MAX overflows checked_add in net.rs -> -32602, ban list unchanged.
    before = net_client.get_banned_addresses()
    for params in (
        ["192.0.2.105", "insert", hex(U64_MAX), False],
        ["192.0.2.105", "insert", hex(U64_MAX)],
    ):
        resp = net_client.call_full("set_ban", params)
        assert_jsonrpc_error(resp, -32602, "overflow")
    assert net_client.get_banned_addresses() == before


# TEST-MAP: NET-IN-11
@pytest.mark.atomic_ids("NET-IN-11")
@pytest.mark.known_ckb_bug("FIND-NET-01", "FIND-NET-03")
def test_net_in_11_set_ban_absolute_time_boundaries(net_client: RPCClient) -> None:
    """NET-IN-11: absolute=true with null/0/past/future/u64::MAX locks FIND-NET-01/03.

    Upstream fix flip target (`FIND-NET-01`): once `peer_store_impl.rs:298` stops
    adding `now_ms` twice, flip (c)/(d) to `ban_until == past_ts` and
    `ban_until == future_ts` directly (with `past_ts` immediately expired).
    """
    # (a) absolute=true + ban_time=None -> FIND-NET-03: defaults to 0 (ban_until == created_at).
    assert (
        assert_jsonrpc_result(
            net_client.call_full("set_ban", ["192.0.2.111", "insert", None, True])
        )
        is None
    )
    entry_null = _find_ban_entry(net_client, "192.0.2.111/32")
    assert int(entry_null["ban_until"], 16) == int(entry_null["created_at"], 16)

    # (b) absolute=true + ban_time="0x0" -> ban_until == created_at.
    assert (
        assert_jsonrpc_result(
            net_client.call_full("set_ban", ["192.0.2.112", "insert", "0x0", True])
        )
        is None
    )
    entry_zero = _find_ban_entry(net_client, "192.0.2.112/32")
    assert int(entry_zero["ban_until"], 16) == int(entry_zero["created_at"], 16)

    # (c) absolute=true + past timestamp -> FIND-NET-01: ban_until == created_at + past_ts.
    now_ms = int(time.time() * 1000)
    past_ts = now_ms - 60_000
    assert (
        assert_jsonrpc_result(
            net_client.call_full(
                "set_ban", ["192.0.2.113", "insert", hex(past_ts), True]
            )
        )
        is None
    )
    entry_past = _find_ban_entry(net_client, "192.0.2.113/32")
    assert_ban_double_add_formula(entry_past, past_ts)

    # (d) absolute=true + future timestamp -> FIND-NET-01: ban_until == created_at + future_ts.
    future_ts = now_ms + 60_000
    assert (
        assert_jsonrpc_result(
            net_client.call_full(
                "set_ban", ["192.0.2.114", "insert", hex(future_ts), True]
            )
        )
        is None
    )
    entry_future = _find_ban_entry(net_client, "192.0.2.114/32")
    assert_ban_double_add_formula(entry_future, future_ts)

    # (e) absolute=true + u64::MAX -> saturates to u64::MAX.
    assert (
        assert_jsonrpc_result(
            net_client.call_full(
                "set_ban", ["192.0.2.115", "insert", hex(U64_MAX), True]
            )
        )
        is None
    )
    entry_max = _find_ban_entry(net_client, "192.0.2.115/32")
    assert int(entry_max["ban_until"], 16) == U64_MAX


# TEST-MAP: NET-IN-12
@pytest.mark.atomic_ids("NET-IN-12")
def test_net_in_12_set_ban_time_uint64_encoding_and_plus_sign(
    net_client: RPCClient,
) -> None:
    """NET-IN-12: Invalid Uint64 encodings fail -32602; Rust `0x+1` parses as `0x1`."""
    extra_invalid = [
        ("decimal_str_60000", "60000"),
        ("uppercase_0X60", "0X60"),
        ("non_hex_0xgg", "0xgg"),
        ("bare_int_60000", 60000),
    ]
    before = net_client.get_banned_addresses()
    for case_id, bad_time in [*INVALID_UINT64_CASES, *extra_invalid]:
        resp = net_client.call_full("set_ban", ["192.0.2.121", "insert", bad_time])
        assert_jsonrpc_error(resp, -32602)
        assert case_id
    assert net_client.get_banned_addresses() == before

    for plus_hex in RUST_PLUS_SIGN_UINT_CASES:
        assert (
            assert_jsonrpc_result(
                net_client.call_full(
                    "set_ban", ["192.0.2.122", "insert", plus_hex, True]
                )
            )
            is None
        )
        entry = _find_ban_entry(net_client, "192.0.2.122/32")
        assert int(entry["ban_until"], 16) == int(entry["created_at"], 16) + 1


# TEST-MAP: NET-IN-13
@pytest.mark.atomic_ids("NET-IN-13")
def test_net_in_13_set_ban_absolute_option_bool_boundaries(
    net_client: RPCClient,
) -> None:
    """NET-IN-13: absolute omitted/null/false vs true branches; non-bools return -32602."""
    for addr, params in (
        ("192.0.2.131", ["192.0.2.131", "insert", None]),
        ("192.0.2.132", ["192.0.2.132", "insert", None, None]),
        ("192.0.2.133", ["192.0.2.133", "insert", None, False]),
    ):
        assert assert_jsonrpc_result(net_client.call_full("set_ban", params)) is None
        entry = _find_ban_entry(net_client, f"{addr}/32")
        assert int(entry["ban_until"], 16) > int(entry["created_at"], 16)

    assert (
        assert_jsonrpc_result(
            net_client.call_full("set_ban", ["192.0.2.134", "insert", None, True])
        )
        is None
    )
    entry_true = _find_ban_entry(net_client, "192.0.2.134/32")
    assert int(entry_true["ban_until"], 16) == int(entry_true["created_at"], 16)

    for case_id, bad_bool in INVALID_BOOL_CASES:
        resp = net_client.call_full(
            "set_ban", ["192.0.2.135", "insert", None, bad_bool]
        )
        assert_jsonrpc_error(resp, -32602, "absolute")
        assert case_id


# TEST-MAP: NET-IN-14
@pytest.mark.atomic_ids("NET-IN-14")
def test_net_in_14_set_ban_reason_and_delete_trailing_rules(
    net_client: RPCClient,
) -> None:
    """NET-IN-14: reason empty/ASCII/Unicode roundtrip; delete ignores valid trailing args."""
    # (a) Valid reason variants on insert.
    reason_cases = [
        ("192.0.2.141", ["192.0.2.141", "insert", "0xea60", False], ""),
        ("192.0.2.142", ["192.0.2.142", "insert", "0xea60", False, None], ""),
        ("192.0.2.143", ["192.0.2.143", "insert", "0xea60", False, ""], ""),
        (
            "192.0.2.144",
            [
                "192.0.2.144",
                "insert",
                "0xea60",
                False,
                "ascii \"quotes\" 'single'\nline2\tend",
            ],
            "ascii \"quotes\" 'single'\nline2\tend",
        ),
        (
            "192.0.2.145",
            ["192.0.2.145", "insert", "0xea60", False, "封禁测试🚫"],
            "封禁测试🚫",
        ),
    ]
    for addr, params, expected_reason in reason_cases:
        assert assert_jsonrpc_result(net_client.call_full("set_ban", params)) is None
        entry = _find_ban_entry(net_client, f"{addr}/32")
        assert entry["ban_reason"] == expected_reason

    # (b) Invalid reason JSON types on insert -> -32602.
    for bad_reason in (0, True, {}, []):
        assert_jsonrpc_error(
            net_client.call_full(
                "set_ban", ["192.0.2.146", "insert", None, False, bad_reason]
            ),
            -32602,
        )

    # (c) delete ignores valid trailing args, but serde still rejects invalid trailing types first.
    assert_jsonrpc_error(
        net_client.call_full("set_ban", ["192.0.2.141", "delete", None, None, 123]),
        -32602,
    )
    _find_ban_entry(net_client, "192.0.2.141/32")
    assert (
        assert_jsonrpc_result(
            net_client.call_full(
                "set_ban", ["192.0.2.141", "delete", "0xea60", True, "ignored"]
            )
        )
        is None
    )
    remaining_addrs = {e["address"] for e in net_client.get_banned_addresses()}
    assert "192.0.2.141/32" not in remaining_addrs


# TEST-MAP: NET-IN-15
@pytest.mark.atomic_ids("NET-IN-15")
def test_net_in_15_set_ban_validation_priority_sentinel(
    net_client: RPCClient,
) -> None:
    """NET-IN-15: Priority order Serde > address.parse > match command > checked_add."""
    # (a) Serde error on ban_time beats invalid address.
    err_serde = assert_jsonrpc_error(
        net_client.call_full("set_ban", ["bad_ip", "insert", 123]),
        -32602,
    )
    assert "valid IP address" not in err_serde["message"]

    # (b) address.parse (params[0]) beats invalid command (params[1]).
    err_addr = assert_jsonrpc_error(
        net_client.call_full("set_ban", ["bad_ip", "bad_cmd"]),
        -32602,
        "params[0]",
    )
    assert "valid IP address" in err_addr["message"]
    assert "params[1]" not in err_addr["message"]

    # (c) match command (params[1]) beats relative ban_time checked_add overflow.
    err_cmd = assert_jsonrpc_error(
        net_client.call_full("set_ban", ["192.0.2.15", "bad_cmd", hex(U64_MAX), False]),
        -32602,
        "params[1]",
    )
    assert "overflow" not in err_cmd["message"].lower()

    # (d) Control: valid address + valid command hits checked_add overflow.
    assert_jsonrpc_error(
        net_client.call_full("set_ban", ["192.0.2.15", "insert", hex(U64_MAX), False]),
        -32602,
        "overflow",
    )


# ===========================================================================
# NET-IN-16: set_network_active Boolean Boundaries & Idempotence
# ===========================================================================


# TEST-MAP: NET-IN-16
@pytest.mark.atomic_ids("NET-IN-16")
def test_net_in_16_set_network_active_bool_and_idempotence(
    net_client: RPCClient,
) -> None:
    """NET-IN-16: set_network_active toggles idempotently and rejects non-bools."""
    for target_state in (False, False, True, True):
        assert (
            assert_jsonrpc_result(
                net_client.call_full("set_network_active", [target_state])
            )
            is None
        )
        assert net_client.local_node_info()["active"] is target_state

    for case_id, bad_state in [*INVALID_BOOL_CASES, ("wrong_type_null", None)]:
        resp = net_client.call_full("set_network_active", [bad_state])
        assert_jsonrpc_error(resp, -32602)
        assert case_id
    assert net_client.local_node_info()["active"] is True


# ===========================================================================
# NET-IN-18 .. NET-IN-24: add_node & remove_node Protocol & Live Peer Bounds
# ===========================================================================


# TEST-MAP: NET-IN-18
@pytest.mark.atomic_ids("NET-IN-18")
@pytest.mark.known_ckb_bug("FIND-NET-06")
@pytest.mark.parametrize(
    "case_id,param_mode",
    [
        ("matching_real_id", "real"),
        ("different_valid_id", "other_valid"),
        ("empty_peer_id", "empty"),
        ("invalid_garbage_peer_id", "garbage"),
    ],
)
def test_net_in_18_add_node_embedded_p2p_ignores_param0(
    net_zero_block_node: CkbNode,
    net_client: RPCClient,
    aux_peer_node: ManagedNetNode,
    case_id: str,
    param_mode: str,
) -> None:
    """NET-IN-18 (FIND-NET-06): Embedded /p2p/ in address bypasses params[0] validation."""
    real_id = aux_peer_node.client.local_node_info()["node_id"]
    full_addr = aux_peer_node.p2p_address()
    assert f"/p2p/{real_id}" in full_addr, f"Expected /p2p/{real_id} in {full_addr!r}"
    param0_map = {
        "real": real_id,
        "other_valid": _make_valid_peer_id(18),
        "empty": "",
        "garbage": "!!!invalid_peer_id!!!",
    }
    param0 = param0_map[param_mode]

    if param_mode == "garbage":
        # Contrast: without embedded /p2p/, the same garbage param0 is rejected (-32602).
        contrast_resp = net_client.call_full(
            "add_node", [param0, _strip_p2p_segment(full_addr)]
        )
        assert_jsonrpc_error(contrast_resp, -32602, "Error adding peer ID to address")

    # Ensure clean starting state before each variant.
    disconnect_pair(net_zero_block_node, aux_peer_node)
    try:
        res = assert_jsonrpc_result(
            net_client.call_full("add_node", [param0, full_addr])
        )
        assert res is None, f"{case_id}: expected null result"
        peer = wait_peer_present(net_zero_block_node, real_id, timeout=10.0)
        assert peer["node_id"] == real_id
        assert int(net_client.local_node_info()["connections"], 16) == 1
    finally:
        disconnect_pair(net_zero_block_node, aux_peer_node)


# TEST-MAP: NET-IN-19
@pytest.mark.atomic_ids("NET-IN-19")
def test_net_in_19_add_node_invalid_multiaddr_and_quic_v1(
    net_client: RPCClient,
) -> None:
    """NET-IN-19: Invalid multiaddrs/trailing slash return -32602; quic-v1 never crashes."""
    valid_id = _make_valid_peer_id(19)
    invalid_addrs: List[Tuple[str, Any]] = [
        ("empty_str", ""),
        ("host_port", "127.0.0.1:8115"),
        ("unknown_proto", "/unknown/123"),
        ("port_out_of_range", "/ip4/127.0.0.1/tcp/99999"),
        ("trailing_slash", "/ip4/127.0.0.1/tcp/8115/"),
        ("wrong_type_null", None),
        ("wrong_type_int", 0),
        ("wrong_type_bool", True),
        ("wrong_type_dict", {}),
        ("wrong_type_list", []),
    ]
    for case_id, bad_addr in invalid_addrs:
        resp = net_client.call_full("add_node", [valid_id, bad_addr])
        assert_jsonrpc_error(resp, -32602)
        assert case_id

    # Unsupported quic-v1 transport: either synchronous -32602 or async null without crash.
    free_udp_port = find_free_port()
    quic_resp = net_client.call_full(
        "add_node", [valid_id, f"/ip4/127.0.0.1/udp/{free_udp_port}/quic-v1"]
    )
    if "error" in quic_resp:
        assert_jsonrpc_error(quic_resp, -32602)
    else:
        assert assert_jsonrpc_result(quic_resp) is None
    assert_local_node_info(net_client.local_node_info())


# TEST-MAP: NET-IN-20
@pytest.mark.atomic_ids("NET-IN-20")
@pytest.mark.parametrize(
    "case_id,bad_peer_id,is_str",
    [
        ("empty_str", "", True),
        ("illegal_base58_chars", "0OIl" + "a" * 42, True),
        ("truncated_short", "Qm123", True),
        ("contains_space", "Qm " + "a" * 43, True),
        ("contains_slash", "Qm/abc", True),
        ("wrong_type_null", None, False),
        ("wrong_type_int", 0, False),
        ("wrong_type_bool", True, False),
        ("wrong_type_dict", {}, False),
        ("wrong_type_list", [], False),
    ],
    ids=[
        "empty_str",
        "illegal_base58_chars",
        "truncated_short",
        "contains_space",
        "contains_slash",
        "wrong_type_null",
        "wrong_type_int",
        "wrong_type_bool",
        "wrong_type_dict",
        "wrong_type_list",
    ],
)
def test_net_in_20_add_node_invalid_peer_id_without_embedded_p2p(
    net_client: RPCClient, case_id: str, bad_peer_id: Any, is_str: bool
) -> None:
    """NET-IN-20: Invalid peer_id with base multiaddr (no /p2p/) returns -32602."""
    resp = net_client.call_full("add_node", [bad_peer_id, "/ip4/127.0.0.1/tcp/8115"])
    if is_str:
        assert_jsonrpc_error(resp, -32602, "Error adding peer ID to address")
    else:
        assert_jsonrpc_error(resp, -32602)
    assert case_id


# TEST-MAP: NET-IN-21
@pytest.mark.atomic_ids("NET-IN-21")
@pytest.mark.known_ckb_bug("FIND-NET-06")
def test_net_in_21_add_node_self_duplicate_wrong_id_and_unreachable(
    net_zero_block_node: CkbNode,
    net_client: RPCClient,
    aux_peer_node: ManagedNetNode,
) -> None:
    """NET-IN-21: Self-dial, duplicate, wrong peer_id, and closed port all return null."""
    self_info = net_client.local_node_info()
    self_id = self_info["node_id"]
    self_addr = _strip_p2p_segment(
        self_info["addresses"][0]["address"].replace("/ip4/0.0.0.0/", "/ip4/127.0.0.1/")
    )
    aux_id = aux_peer_node.client.local_node_info()["node_id"]
    aux_full_addr = aux_peer_node.p2p_address()
    aux_base_addr = _strip_p2p_segment(aux_full_addr)

    disconnect_pair(net_zero_block_node, aux_peer_node)
    try:
        # (a) Self-dial returns null and does not self-connect.
        assert (
            assert_jsonrpc_result(
                net_client.call_full("add_node", [self_id, self_addr])
            )
            is None
        )
        assert net_client.get_peers() == []

        # (b) Duplicate add_node on an already-connected peer returns null, keeps 1 peer.
        connect_pair(net_zero_block_node, aux_peer_node)
        assert (
            assert_jsonrpc_result(
                net_client.call_full("add_node", [aux_id, aux_base_addr])
            )
            is None
        )
        peers_after_dup = net_client.get_peers()
        assert len(peers_after_dup) == 1 and peers_after_dup[0]["node_id"] == aux_id

        # (c) Live peer listening port with wrong valid peer_id -> sync null, no bogus peer.
        wrong_id = _make_valid_peer_id(210)
        assert (
            assert_jsonrpc_result(
                net_client.call_full("add_node", [wrong_id, aux_base_addr])
            )
            is None
        )

        # (d) Unbound local port with valid peer_id -> sync null, existing peer intact.
        closed_port = find_free_port()
        unreachable_id = _make_valid_peer_id(211)
        assert (
            assert_jsonrpc_result(
                net_client.call_full(
                    "add_node",
                    [unreachable_id, f"/ip4/127.0.0.1/tcp/{closed_port}"],
                )
            )
            is None
        )
        current_ids = {peer["node_id"] for peer in net_client.get_peers()}
        assert current_ids == {aux_id}

        # Verify no dialing_addrs lockup: disconnect & reconnect aux_peer cleanly.
        disconnect_pair(net_zero_block_node, aux_peer_node)
        connect_pair(net_zero_block_node, aux_peer_node)
        assert {peer["node_id"] for peer in net_client.get_peers()} == {aux_id}
    finally:
        disconnect_pair(net_zero_block_node, aux_peer_node)


# TEST-MAP: NET-IN-22
@pytest.mark.atomic_ids("NET-IN-22")
def test_net_in_22_add_node_validation_priority_sentinel(
    net_client: RPCClient,
) -> None:
    """NET-IN-22: Serde param0 type error beats address parse; address parse beats peer_id."""
    err_serde = assert_jsonrpc_error(
        net_client.call_full("add_node", [123, "not_a_multiaddr"]),
        -32602,
    )
    assert "Error parsing address" not in err_serde["message"]

    err_addr = assert_jsonrpc_error(
        net_client.call_full("add_node", ["not_a_peer_id", "not_a_multiaddr"]),
        -32602,
        "Error parsing address",
    )
    assert "Error adding peer ID" not in err_addr["message"]


# TEST-MAP: NET-IN-23
@pytest.mark.atomic_ids("NET-IN-23")
def test_net_in_23_remove_node_connected_nonexistent_self_and_idempotent(
    net_zero_block_node: CkbNode,
    net_client: RPCClient,
    aux_peer_node: ManagedNetNode,
) -> None:
    """NET-IN-23: remove_node disconnects connected peer; unknown/self/repeat are idempotent."""
    self_id = net_client.local_node_info()["node_id"]
    aux_id = aux_peer_node.client.local_node_info()["node_id"]
    unknown_id = _make_valid_peer_id(23)

    connect_pair(net_zero_block_node, aux_peer_node)
    try:
        # (b) Non-existent valid peer_id -> null, active connection unaffected.
        assert (
            assert_jsonrpc_result(net_client.call_full("remove_node", [unknown_id]))
            is None
        )
        # (c) Own node_id -> null, active connection unaffected.
        assert (
            assert_jsonrpc_result(net_client.call_full("remove_node", [self_id]))
            is None
        )
        assert {peer["node_id"] for peer in net_client.get_peers()} == {aux_id}

        # (a) Connected peer -> null and both sides drop session.
        assert (
            assert_jsonrpc_result(net_client.call_full("remove_node", [aux_id])) is None
        )
        wait_peer_absent(net_zero_block_node, aux_id, timeout=10.0)
        wait_peer_absent(aux_peer_node, self_id, timeout=10.0)

        # (d) Second remove_node on just-removed peer -> idempotent null.
        assert (
            assert_jsonrpc_result(net_client.call_full("remove_node", [aux_id])) is None
        )
    finally:
        disconnect_pair(net_zero_block_node, aux_peer_node)


# TEST-MAP: NET-IN-24
@pytest.mark.atomic_ids("NET-IN-24")
@pytest.mark.parametrize(
    "case_id,bad_peer_id,is_str",
    [
        ("empty_str", "", True),
        (
            "full_multiaddr",
            f"/ip4/127.0.0.1/tcp/8115/p2p/{_make_valid_peer_id(24)}",
            True,
        ),
        ("illegal_base58_chars", "0OIl" + "a" * 42, True),
        ("truncated_multihash", "Qm123", True),
        ("oversized_multihash", "Qm" + "1" * 120, True),
        ("whitespace_padded", f" {_make_valid_peer_id(24)} ", True),
        ("wrong_type_null", None, False),
        ("wrong_type_int", 0, False),
        ("wrong_type_bool", True, False),
        ("wrong_type_dict", {}, False),
        ("wrong_type_list", [], False),
    ],
    ids=[
        "empty_str",
        "full_multiaddr",
        "illegal_base58_chars",
        "truncated_multihash",
        "oversized_multihash",
        "whitespace_padded",
        "wrong_type_null",
        "wrong_type_int",
        "wrong_type_bool",
        "wrong_type_dict",
        "wrong_type_list",
    ],
)
def test_net_in_24_remove_node_invalid_peer_id(
    net_client: RPCClient, case_id: str, bad_peer_id: Any, is_str: bool
) -> None:
    """NET-IN-24: Invalid peer_id strings and non-strings fail with -32602."""
    resp = net_client.call_full("remove_node", [bad_peer_id])
    if is_str:
        assert_jsonrpc_error(resp, -32602, "Error parsing peer_id")
    else:
        assert_jsonrpc_error(resp, -32602)
    assert case_id


# ===========================================================================
# NET-IN-25 & NET-ST-12: Oversized Anti-DoS Bounds & Mixed JSON-RPC Batch
# ===========================================================================


# TEST-MAP: NET-IN-25
@pytest.mark.atomic_ids("NET-IN-25")
def test_net_in_25_oversized_inputs_and_64kb_reason(net_client: RPCClient) -> None:
    """NET-IN-25: 10KB invalid inputs fail fast (-32602); 64KB reason roundtrips losslessly."""
    valid_id = _make_valid_peer_id(25)
    oversized_10kb_addr = "a" * 10_240
    oversized_10kb_multiaddr = "/" + "a" * 10_240
    oversized_10kb_pid = "Q" * 10_240

    fast_reject_calls = (
        ("set_ban", [oversized_10kb_addr, "insert"]),
        ("add_node", [valid_id, oversized_10kb_multiaddr]),
        ("add_node", [oversized_10kb_pid, "/ip4/127.0.0.1/tcp/8115"]),
        ("remove_node", [oversized_10kb_pid]),
    )
    for method, params in fast_reject_calls:
        started = time.monotonic()
        resp = net_client.call_full(method, params)
        elapsed = time.monotonic() - started
        assert_jsonrpc_error(resp, -32602)
        assert elapsed < 2.0, f"{method} 10KB invalid input took {elapsed:.2f}s"

    # 64KB valid reason stores & reads back without truncation, then clears cleanly.
    reason_64kb = "R" * 65_536
    assert (
        assert_jsonrpc_result(
            net_client.call_full(
                "set_ban", ["192.0.2.25", "insert", "0xea60", False, reason_64kb]
            )
        )
        is None
    )
    entry = _find_ban_entry(net_client, "192.0.2.25/32")
    assert len(entry["ban_reason"]) == 65_536
    assert entry["ban_reason"] == reason_64kb
    assert (
        assert_jsonrpc_result(net_client.call_full("clear_banned_addresses", []))
        is None
    )
    assert net_client.get_banned_addresses() == []


# TEST-MAP: NET-ST-12
@pytest.mark.atomic_ids("NET-ST-12")
def test_net_st_12_mixed_valid_and_invalid_jsonrpc_batch(
    net_client: RPCClient,
) -> None:
    """NET-ST-12: Single Batch mixes valid Net RPCs & invalid -32602 calls cleanly."""
    batch_payload = [
        {"jsonrpc": "2.0", "id": 1, "method": "local_node_info", "params": []},
        {"jsonrpc": "2.0", "id": 2, "method": "get_peers", "params": []},
        {"jsonrpc": "2.0", "id": 3, "method": "get_banned_addresses", "params": []},
        {"jsonrpc": "2.0", "id": 4, "method": "sync_state", "params": []},
        {"jsonrpc": "2.0", "id": 5, "method": "ping_peers", "params": []},
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "set_ban",
            "params": ["192.0.2.120", "insert", "0xea60", False, "batch-valid"],
        },
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "set_ban",
            "params": ["bad", "insert"],
        },
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "remove_node",
            "params": ["bad"],
        },
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "set_network_active",
            "params": ["not_a_bool"],
        },
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "add_node",
            "params": ["bad_peer", "not_a_multiaddr"],
        },
    ]

    http_resp = net_client.call_raw(batch_payload)
    assert http_resp.status_code == 200
    items = http_resp.json()
    assert isinstance(items, list) and len(items) == len(batch_payload)

    by_id = {item["id"]: item for item in items}
    assert set(by_id.keys()) == set(range(1, 11))

    assert_local_node_info(assert_jsonrpc_result(by_id[1]))
    assert isinstance(assert_jsonrpc_result(by_id[2]), list)
    assert isinstance(assert_jsonrpc_result(by_id[3]), list)
    assert_sync_state_schema(assert_jsonrpc_result(by_id[4]))
    assert assert_jsonrpc_result(by_id[5]) is None
    assert assert_jsonrpc_result(by_id[6]) is None

    assert_jsonrpc_error(by_id[7], -32602, "params[0]")
    assert_jsonrpc_error(by_id[8], -32602, "Error parsing peer_id")
    assert_jsonrpc_error(by_id[9], -32602)
    assert_jsonrpc_error(by_id[10], -32602, "Error parsing address")

    # Confirm valid mutator side effect in batch persisted cleanly.
    entry = _find_ban_entry(net_client, "192.0.2.120/32")
    assert entry["ban_reason"] == "batch-valid"
