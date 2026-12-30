# pylint: disable=too-many-lines
"""Domain 2 (FG-POOL-01) full parameterized protocol & type-boundary suite.

Covers the exact 100 atomic test points assigned to `FG-POOL-01` in
`docs/test-design/domains/tx-pool.md`:
- `GT-*`  (28): `GT-IN-01`..`GT-IN-26`, `GT-ST-10`, `GT-CFG-02`
- `STX-*` (24): `STX-IN-01`..`STX-IN-09`, `STX-IN-12`, `STX-IN-14`, `STX-IN-15`,
                `STX-IN-19`, `STX-IN-20`, `STX-IN-22`, `STX-IN-23`,
                `STX-IN-26`..`STX-IN-30`, `STX-OUT-04`, `STX-OUT-15`, `STX-CFG-02`
- `TPQ-*` (24): `TPQ-IN-01`..`TPQ-IN-22`, `TPQ-ST-05`, `TPQ-CFG-02`
- `TPO-*` (24): `TPO-IN-01`..`TPO-IN-22`, `TPO-ST-09`, `TPO-CFG-04`

All 100 points share the single lightweight module-scoped `pool_single_node`
fixture (15 pre-mined blocks, zero extra node restarts) with real JSON-RPC
calls and exact error-code / schema / side-effect assertions.
"""

from copy import deepcopy
from dataclasses import dataclass
import struct
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pytest

from framework.boundary_cases import (
    INVALID_BOOL_CASES,
    INVALID_ENUM_CASES,
    INVALID_H256_CASES,
    INVALID_JSON_BYTES_CASES,
    INVALID_STRUCT_TYPE_CASES,
    INVALID_UINT32_CASES,
    INVALID_UINT64_CASES,
    RUST_PLUS_SIGN_UINT_CASES,
)
from framework.config import ACCOUNT_PRIVATE_1, ACCOUNT_PRIVATE_2
from framework.helper.tx_pool_builder import (
    BlockBuildOptions,
    DevGenesisContext,
    InputCell,
    OutputSpec,
    SECP256K1_CODE_HASH,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_sized_tx,
    build_transfer_tx,
    calc_script_hash,
    calc_tx_hash,
    make_output_cell_input,
    make_secp_lock,
    mine_block,
    mine_tx_to_state,
    private_key_to_lock_arg,
    proposal_short_id,
    serialized_size_in_block,
    sign_secp256k1_tx,
    wait_tx_pool_synced,
    wait_until,
)
from framework.light_fixture import assert_jsonrpc_error, assert_jsonrpc_result
from framework.rpc import RPCClient, UNSET
from framework.test_node import CkbNode
from framework.tx_pool_asserter import (
    TX_SIZE_LIMIT,
    assert_fee_rate_statistics_consistent,
    assert_pool_tx_detail_schema,
    assert_raw_tx_pool_schema,
    assert_tx_pool_info_schema,
    assert_tx_schema,
    assert_wire_h256,
    assert_wire_hex_uint,
)

pytestmark = [pytest.mark.l0_smoke, pytest.mark.domain_tx_pool]

ZERO_H256 = "0x" + "0" * 64
ALL_FF_LOWER = "0x" + "f" * 64
ALL_FF_UPPER = "0x" + "F" * 64
UNKNOWN_H256 = "0x" + "5a" * 32
CUSTOM_CODE_HASH = "0x" + "ab" * 32
TX_REQUIRED_FIELDS = (
    "version",
    "cell_deps",
    "header_deps",
    "inputs",
    "outputs",
    "outputs_data",
    "witnesses",
)
FEE_RATE_METHODS = ("get_fee_rate_statistics", "get_fee_rate_statics")
VALIDATOR_METHODS = ("test_tx_pool_accept", "send_test_transaction")
TX_ARG_TPO_METHODS = ("test_tx_pool_accept", "estimate_cycles", "send_test_transaction")


@dataclass
class ParamsEnv:  # pylint: disable=too-many-instance-attributes
    """Shared lightweight single-node context for all 100 FG-POOL-01 points."""

    client: RPCClient
    dev_ctx: DevGenesisContext
    genesis_cellbase_hash: str
    dao_code_hash: str
    dao_cell_dep: Dict[str, Any]
    multisig_code_hash: str
    secp_code_deps: Tuple[Dict[str, Any], Dict[str, Any]]
    committed_tx_hash: str
    high_fee_committed_hash: str
    canonical_block_hash: str
    pending_tx: Dict[str, Any]
    pending_tx_hash: str
    live_utxos: List[InputCell]

    def utxo(self, slot: int) -> InputCell:
        """Return a deterministic live UTXO slot from the pre-split outputs."""
        return self.live_utxos[slot]

    def build_valid_tx(
        self,
        slot: int = 1,
        fee: int = 5_000,
        outputs: Optional[Sequence[OutputSpec]] = None,
        extra_deps: Sequence[Dict[str, Any]] = (),
    ) -> Dict[str, Any]:
        """Construct a fresh, signed, valid secp256k1 transfer transaction."""
        return build_transfer_tx(
            TxBuildParams(
                inputs=[self.utxo(slot)],
                fee=fee,
                outputs=outputs,
                cell_deps=[self.dev_ctx.secp256k1_dep_group, *extra_deps],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )

    def ensure_pending_tx(self) -> str:
        """Ensure the shared baseline pending tx is present in tx_pool."""
        resp = self.client.get_transaction(self.pending_tx_hash, "0x1", False)
        if resp["tx_status"]["status"] != "pending":
            res = self.client.call_full(
                "send_transaction", [self.pending_tx, "passthrough"]
            )
            assert_jsonrpc_result(res)
        return self.pending_tx_hash

    def remove_if_present(self, tx_hash: str) -> None:
        """Best-effort cleanup of a temporary tx inserted into the pool."""
        self.client.call_full("remove_transaction", [tx_hash])

    def wait_and_remove(self, tx_hash: str) -> None:
        """Wait for an async send_test_transaction to settle, then remove it."""
        wait_until(
            lambda: self.client.get_transaction(tx_hash, "0x1", False)["tx_status"][
                "status"
            ]
            in ("pending", "rejected"),
            timeout=10.0,
            interval=0.05,
            desc=f"async tx {tx_hash} settlement",
        )
        self.remove_if_present(tx_hash)


def _assert_not_in_recent_reject(client: RPCClient, tx_hash: str) -> None:
    """Assert `get_transaction` reports `unknown` (not recorded in `recent_reject`)."""
    resp = client.get_transaction(tx_hash, "0x2", False)
    assert_tx_schema(resp)
    assert resp["tx_status"]["status"] == "unknown", f"Unexpected status: {resp}"
    assert resp["tx_status"]["reason"] is None


def _assert_in_recent_reject(
    client: RPCClient, tx_hash: str, expected_type: str
) -> None:
    """Assert `get_transaction` reports `rejected` with expected JSON reject type."""
    resp = client.get_transaction(tx_hash, "0x2", False)
    assert_tx_schema(resp)
    assert resp["tx_status"]["status"] == "rejected", f"Expected rejected: {resp}"
    assert expected_type in str(resp["tx_status"]["reason"])


def _assert_unknown_detail_all_zero(detail: Dict[str, Any]) -> None:
    """Assert `get_pool_tx_detail_info` returned the all-zero `unknown` payload."""
    assert_pool_tx_detail_schema(detail)
    assert detail["entry_status"] == "unknown"
    for key in (
        "timestamp",
        "rank_in_pending",
        "pending_count",
        "proposed_count",
        "descendants_count",
        "ancestors_count",
    ):
        assert detail[key] == "0x0", f"Expected {key}==0x0, got {detail[key]!r}"
    for key, val in detail["score_sortkey"].items():
        assert val == "0x0", f"Expected score_sortkey.{key}==0x0, got {val!r}"


def _encode_le_u64_hex(value: int) -> str:
    return struct.pack("<Q", value).hex()


def _make_multisig_args(since_u64: Optional[int] = None, byte_len: int = 20) -> str:
    base = "11" * byte_len
    if since_u64 is None:
        return "0x" + base
    return "0x" + base + _encode_le_u64_hex(since_u64)


def _mutate_nested_tx_unknown_field(
    base_tx: Dict[str, Any], path: str
) -> Dict[str, Any]:
    tx_dict = deepcopy(base_tx)
    if path == "tx_hash":
        tx_dict["hash"] = calc_tx_hash(tx_dict)
    elif path == "tx_extra":
        tx_dict["extra_field"] = "0x0"
    elif path == "cell_dep":
        tx_dict["cell_deps"][0]["extra_field"] = "0x0"
    elif path == "out_point":
        tx_dict["cell_deps"][0]["out_point"]["extra_field"] = "0x0"
    elif path == "cell_input":
        tx_dict["inputs"][0]["extra_field"] = "0x0"
    elif path == "cell_output":
        tx_dict["outputs"][0]["extra_field"] = "0x0"
    elif path == "script":
        tx_dict["outputs"][0]["lock"]["extra_field"] = "0x0"
    else:
        raise ValueError(f"Unknown mutation path: {path}")
    return tx_dict


def _discover_genesis_scripts(
    client: RPCClient,
) -> Tuple[str, str, Dict[str, Any], str, Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Read genesis block 0 system script hashes and code cell_deps."""
    cb_tx = client.get_block_by_number("0x0")["transactions"][0]
    cb_hash = cb_tx["hash"]
    dao_code_hash = calc_script_hash(cb_tx["outputs"][2]["type"])
    multisig_code_hash = calc_script_hash(cb_tx["outputs"][4]["type"])
    dao_cell_dep = {
        "out_point": {"tx_hash": cb_hash, "index": "0x2"},
        "dep_type": "code",
    }
    secp_code_deps = (
        {"out_point": {"tx_hash": cb_hash, "index": "0x1"}, "dep_type": "code"},
        {"out_point": {"tx_hash": cb_hash, "index": "0x3"}, "dep_type": "code"},
    )
    return cb_hash, dao_code_hash, dao_cell_dep, multisig_code_hash, secp_code_deps


def _fast_empty_blocks(client: RPCClient, count: int) -> None:
    """Generate `count` empty blocks quickly via `generate_block` and sync tx_pool once."""
    for _ in range(count):
        client.generate_block()
    wait_tx_pool_synced(client, timeout=15.0)


def _commit_fee_window_ladder(
    client: RPCClient,
    dev_ctx: DevGenesisContext,
    probe_cells: Sequence[InputCell],
) -> str:
    """Commit 5 distinct-fee txs at exact tip offsets H-101, H-100, H-20, H-2, and H."""
    fees = (5_000_000, 2_000_000, 500_000, 100_000, 10_000)
    txs = [
        build_transfer_tx(
            TxBuildParams(
                inputs=[cell],
                fee=fee,
                cell_deps=[dev_ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )
        for cell, fee in zip(probe_cells, fees)
    ]
    pids = [proposal_short_id(calc_tx_hash(tx)) for tx in txs]

    # H-103: propose tx_102 & tx_101; H-102: empty; H-101: commit tx_102; H-100: commit tx_101
    mine_block(
        client, BlockBuildOptions(False, False, extra_proposals=[pids[0], pids[1]])
    )
    _fast_empty_blocks(client, 1)
    mine_block(client, BlockBuildOptions(False, False, extra_transactions=[txs[0]]))
    mine_block(client, BlockBuildOptions(False, False, extra_transactions=[txs[1]]))

    # H-99..H-23 (77 empty); H-22: propose tx_21; H-21: empty; H-20: commit tx_21
    _fast_empty_blocks(client, 77)
    mine_block(client, BlockBuildOptions(False, False, extra_proposals=[pids[2]]))
    _fast_empty_blocks(client, 1)
    mine_block(client, BlockBuildOptions(False, False, extra_transactions=[txs[2]]))

    # H-19..H-5 (15 empty); H-4: propose tx_3; H-3: propose tx_1; H-2: tx_3; H-1: empty; H: tx_1
    _fast_empty_blocks(client, 15)
    mine_block(client, BlockBuildOptions(False, False, extra_proposals=[pids[3]]))
    mine_block(client, BlockBuildOptions(False, False, extra_proposals=[pids[4]]))
    mine_block(client, BlockBuildOptions(False, False, extra_transactions=[txs[3]]))
    _fast_empty_blocks(client, 1)
    mine_block(client, BlockBuildOptions(False, False, extra_transactions=[txs[4]]))
    return calc_tx_hash(txs[0])


def _seed_split_and_fee_blocks(
    client: RPCClient, dev_ctx: DevGenesisContext, slot_count: int = 20
) -> Tuple[str, str, List[InputCell]]:
    """Split account1 into `slot_count` live UTXOs plus 5 exact fee-window ladder blocks."""
    lock1 = make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_1))
    slot_cap = 1_000 * SHANNON_PER_CKB
    total_slots = slot_count + 5
    change_cap = dev_ctx.account1_cell.capacity - total_slots * slot_cap - 10_000
    split_outputs = [OutputSpec(slot_cap, lock1) for _ in range(total_slots)] + [
        OutputSpec(change_cap, lock1)
    ]
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            fee=10_000,
            outputs=split_outputs,
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    split_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [split_tx, "passthrough"])
    )
    mine_tx_to_state(client, split_hash, "committed")

    probe_cells = [
        make_output_cell_input(split_tx, idx) for idx in range(slot_count, total_slots)
    ]
    high_fee_hash = _commit_fee_window_ladder(client, dev_ctx, probe_cells)
    live_utxos = [make_output_cell_input(split_tx, idx) for idx in range(slot_count)]
    return split_hash, high_fee_hash, live_utxos


@pytest.fixture(scope="module", name="params_env")
def fixture_params_env(
    pool_single_node: CkbNode,
    pool_dev_context: DevGenesisContext,
) -> ParamsEnv:
    """Prepare split UTXOs, committed/pending txs, and fee-rate blocks once per module."""
    client = pool_single_node.getClient()
    cb_hash, dao_hash, dao_dep, msig_hash, secp_deps = _discover_genesis_scripts(client)
    split_hash, high_fee_hash, live_utxos = _seed_split_and_fee_blocks(
        client, pool_dev_context
    )
    pending_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[live_utxos[0]],
            fee=5_000,
            cell_deps=[pool_dev_context.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    pending_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [pending_tx, "passthrough"])
    )
    return ParamsEnv(
        client=client,
        dev_ctx=pool_dev_context,
        genesis_cellbase_hash=cb_hash,
        dao_code_hash=dao_hash,
        dao_cell_dep=dao_dep,
        multisig_code_hash=msig_hash,
        secp_code_deps=secp_deps,
        committed_tx_hash=split_hash,
        high_fee_committed_hash=high_fee_hash,
        canonical_block_hash=client.get_tip_header()["hash"],
        pending_tx=pending_tx,
        pending_tx_hash=pending_hash,
        live_utxos=live_utxos,
    )


# ===========================================================================
# Part 1: GT-* (28 atomic points: GT-IN-01..26, GT-ST-10, GT-CFG-02)
# ===========================================================================


# TEST-MAP: GT-IN-01
@pytest.mark.atomic_ids("GT-IN-01")
@pytest.mark.parametrize(
    "case_id,raw_body",
    [
        ("truncated_json", '{"jsonrpc":"2.0","id":1,"method":"get_transaction",'),
        ("empty_body", ""),
        ("invalid_utf8", b"\x80\x81\xfe\xff"),
    ],
    ids=["truncated_json", "empty_body", "invalid_utf8"],
)
def test_gt_in_01_malformed_json_and_utf8(
    params_env: ParamsEnv, case_id: str, raw_body: Any
) -> None:
    """GT-IN-01: Malformed JSON / empty body / non-UTF-8 bytes return -32700."""
    http_resp = params_env.client.call_raw(raw_body)
    assert http_resp.status_code == 200, f"{case_id}: status={http_resp.status_code}"
    assert_jsonrpc_error(http_resp.json(), -32700, "Parse error")


# TEST-MAP: GT-IN-02
@pytest.mark.atomic_ids("GT-IN-02")
@pytest.mark.parametrize(
    "case_id,bad_params",
    [("str_params", ZERO_H256), ("int_params", 123), ("bool_params", True)],
)
def test_gt_in_02_scalar_params_rejected(
    params_env: ParamsEnv, case_id: str, bad_params: Any
) -> None:
    """GT-IN-02: Non-array/non-object scalar `params` fails Request parse (-32600)."""
    resp = params_env.client.call_full("get_transaction", bad_params)
    # Real CKB 0.210.0 (`jsonrpc-core` Call::Invalid) returns -32600 Invalid request
    # (consistent with `framework/boundary_cases.py`) rather than -32700 Parse error.
    assert_jsonrpc_error(resp, -32600, "Invalid request")
    assert case_id


# TEST-MAP: GT-IN-03
@pytest.mark.atomic_ids("GT-IN-03")
@pytest.mark.parametrize("case_id,params", [("empty_list", []), ("omit_params", UNSET)])
def test_gt_in_03_missing_tx_hash(
    params_env: ParamsEnv, case_id: str, params: Any
) -> None:
    """GT-IN-03: Empty array or omitted `params` returns -32602 missing `tx_hash`."""
    resp = params_env.client.call_full("get_transaction", params)
    assert_jsonrpc_error(resp, -32602, "Missing required parameter `tx_hash`")
    assert case_id


# TEST-MAP: GT-IN-04
@pytest.mark.atomic_ids("GT-IN-04")
def test_gt_in_04_params_map_rejected(params_env: ParamsEnv) -> None:
    """GT-IN-04: JSON-RPC named object `Params::Map` returns -32602."""
    resp = params_env.client.call_full(
        "get_transaction", {"tx_hash": params_env.committed_tx_hash}
    )
    assert_jsonrpc_error(
        resp, -32602, "Invalid params: invalid type map, expect an array or null"
    )


# TEST-MAP: GT-IN-05
@pytest.mark.atomic_ids("GT-IN-05")
@pytest.mark.known_ckb_bug("FIND-12")
def test_gt_in_05_extra_4th_positional_arg_ignored(params_env: ParamsEnv) -> None:
    """GT-IN-05 (FIND-12): Extra 4th positional arg is silently ignored by macro."""
    resp = params_env.client.call_full(
        "get_transaction",
        [params_env.committed_tx_hash, "0x2", False, "extra_4th_arg"],
    )
    result = assert_jsonrpc_result(resp)
    assert_tx_schema(result)
    assert result["tx_status"]["status"] == "committed"
    assert result["transaction"]["hash"] == params_env.committed_tx_hash


# TEST-MAP: GT-IN-06
@pytest.mark.atomic_ids("GT-IN-06")
def test_gt_in_06_valid_lowercase_tx_hash(params_env: ParamsEnv) -> None:
    """GT-IN-06: Standard lowercase H256 returns matching transaction."""
    resp = params_env.client.call_full(
        "get_transaction", [params_env.committed_tx_hash]
    )
    result = assert_jsonrpc_result(resp)
    assert_tx_schema(result)
    assert result["tx_status"]["status"] == "committed"
    assert_wire_h256(result["transaction"]["hash"], "transaction.hash")
    assert result["transaction"]["hash"] == params_env.committed_tx_hash


# TEST-MAP: GT-IN-07
@pytest.mark.atomic_ids("GT-IN-07")
def test_gt_in_07_uppercase_and_mixed_case_tx_hash(params_env: ParamsEnv) -> None:
    """GT-IN-07: Uppercase and mixed-case H256 match same tx, normalized lowercase."""
    lower_hash = params_env.committed_tx_hash
    upper_hash = "0x" + lower_hash[2:].upper()
    mixed_hash = "0x" + "".join(
        ch.upper() if idx % 2 == 0 else ch.lower()
        for idx, ch in enumerate(lower_hash[2:])
    )
    for variant in (upper_hash, mixed_hash):
        result = assert_jsonrpc_result(
            params_env.client.call_full("get_transaction", [variant])
        )
        assert_tx_schema(result)
        assert result["tx_status"]["status"] == "committed"
        assert result["transaction"]["hash"] == lower_hash


# TEST-MAP: GT-IN-08
@pytest.mark.atomic_ids("GT-IN-08")
def test_gt_in_08_all_zero_hash_lower_bound(params_env: ParamsEnv) -> None:
    """GT-IN-08: All-zero H256 succeeds and returns unknown status with null fields."""
    result = assert_jsonrpc_result(
        params_env.client.call_full("get_transaction", [ZERO_H256])
    )
    assert_tx_schema(result)
    assert result["tx_status"]["status"] == "unknown"
    assert result["transaction"] is None


# TEST-MAP: GT-IN-09
@pytest.mark.atomic_ids("GT-IN-09")
@pytest.mark.parametrize(
    "case_id,bad_hash",
    [
        ("no_0x_prefix", "a" * 64),
        ("upper_0X_prefix", "0X" + "a" * 64),
        ("only_0x", "0x"),
        ("empty_str", ""),
    ],
    ids=["no_0x_prefix", "upper_0X_prefix", "only_0x", "empty_str"],
)
def test_gt_in_09_tx_hash_format_errors(
    params_env: ParamsEnv, case_id: str, bad_hash: str
) -> None:
    """GT-IN-09: Missing 0x / 0X / short prefix H256 returns -32602 invalid format."""
    resp = params_env.client.call_full("get_transaction", [bad_hash])
    assert_jsonrpc_error(resp, -32602, "invalid format")
    assert case_id


# TEST-MAP: GT-IN-10
@pytest.mark.atomic_ids("GT-IN-10")
@pytest.mark.parametrize(
    "case_id,bad_hash",
    [
        ("len_62", "0x" + "a" * 62),
        ("len_63", "0x" + "a" * 63),
        ("len_65", "0x" + "a" * 65),
        ("len_66", "0x" + "a" * 66),
    ],
    ids=["len_62", "len_63", "len_65", "len_66"],
)
def test_gt_in_10_tx_hash_length_boundaries(
    params_env: ParamsEnv, case_id: str, bad_hash: str
) -> None:
    """GT-IN-10: H256 lengths 64+-1 and 64+-2 return -32602 invalid length."""
    resp = params_env.client.call_full("get_transaction", [bad_hash])
    assert_jsonrpc_error(resp, -32602, "invalid length")
    assert case_id


# TEST-MAP: GT-IN-11
@pytest.mark.atomic_ids("GT-IN-11")
@pytest.mark.parametrize(
    "case_id,bad_hash",
    [
        ("trailing_g", "0x" + "a" * 63 + "g"),
        ("inner_space", "0x" + "a" * 31 + " " + "a" * 32),
        ("inner_minus", "0x" + "-" + "a" * 63),
        ("non_ascii", "0x" + "\u4e2d" + "a" * 63),
    ],
    ids=["trailing_g", "inner_space", "inner_minus", "non_ascii"],
)
def test_gt_in_11_tx_hash_invalid_chars(
    params_env: ParamsEnv, case_id: str, bad_hash: str
) -> None:
    """GT-IN-11: Non-hex characters inside 64-char H256 return -32602."""
    resp = params_env.client.call_full("get_transaction", [bad_hash])
    # Multi-byte UTF-8 triggers `invalid length`; ASCII non-hex triggers `InvalidCharacter`.
    assert_jsonrpc_error(resp, -32602, "tx_hash")
    assert case_id


# TEST-MAP: GT-IN-12
@pytest.mark.atomic_ids("GT-IN-12")
@pytest.mark.parametrize(
    "case_id,bad_val",
    [("null", None), ("int", 0), ("bool", True), ("dict", {}), ("list", [])],
)
def test_gt_in_12_tx_hash_wrong_json_types(
    params_env: ParamsEnv, case_id: str, bad_val: Any
) -> None:
    """GT-IN-12: Non-string JSON types for `tx_hash` return -32602 invalid type."""
    resp = params_env.client.call_full("get_transaction", [bad_val])
    assert_jsonrpc_error(resp, -32602, "invalid type")
    assert case_id


# TEST-MAP: GT-IN-13
@pytest.mark.atomic_ids("GT-IN-13")
def test_gt_in_13_verbosity_default_equivalence(params_env: ParamsEnv) -> None:
    """GT-IN-13: Omitted `verbosity` and explicit `null` equal `verbosity="0x2"`."""
    tx_hash = params_env.ensure_pending_tx()
    explicit = assert_jsonrpc_result(
        params_env.client.call_full("get_transaction", [tx_hash, "0x2", False])
    )
    for params in ([tx_hash], [tx_hash, None], [tx_hash, None, None]):
        res = assert_jsonrpc_result(
            params_env.client.call_full("get_transaction", params)
        )
        assert res == explicit


# TEST-MAP: GT-IN-14
@pytest.mark.atomic_ids("GT-IN-14")
def test_gt_in_14_verbosity_valid_enum_two_args(params_env: ParamsEnv) -> None:
    """GT-IN-14: Valid 2-arg `verbosity` 0x0/0x1/0x2 dispatch properly with default oc=False."""
    tx_hash = params_env.ensure_pending_tx()
    res_v0 = assert_jsonrpc_result(
        params_env.client.call_full("get_transaction", [tx_hash, "0x0"])
    )
    res_v1 = assert_jsonrpc_result(
        params_env.client.call_full("get_transaction", [tx_hash, "0x1"])
    )
    res_v2 = assert_jsonrpc_result(
        params_env.client.call_full("get_transaction", [tx_hash, "0x2"])
    )
    assert (
        isinstance(res_v0["transaction"], str)
        and res_v0["tx_status"]["status"] == "pending"
    )
    assert (
        res_v1["transaction"] is None
        and res_v1["fee"] is None
        and res_v1["cycles"] is not None
    )
    assert isinstance(res_v2["transaction"], dict) and res_v2["fee"] is not None


# TEST-MAP: GT-IN-15
@pytest.mark.atomic_ids("GT-IN-15")
@pytest.mark.parametrize("bad_ver", ["0x3", "0xa", "0xA", "0xffffffff"])
def test_gt_in_15_verbosity_out_of_range(params_env: ParamsEnv, bad_ver: str) -> None:
    """GT-IN-15: Valid Uint32 outside {0, 1, 2} returns -32602 invalid verbosity level."""
    resp = params_env.client.call_full(
        "get_transaction", [params_env.committed_tx_hash, bad_ver]
    )
    assert_jsonrpc_error(resp, -32602, "invalid verbosity level")


# TEST-MAP: GT-IN-16
@pytest.mark.atomic_ids("GT-IN-16")
@pytest.mark.parametrize("overflow_ver", ["0x100000000", "0xffffffffffffffff"])
def test_gt_in_16_verbosity_u32_overflow(
    params_env: ParamsEnv, overflow_ver: str
) -> None:
    """GT-IN-16: Values > u32::MAX fail Uint32 deserialization with -32602."""
    resp = params_env.client.call_full(
        "get_transaction", [params_env.committed_tx_hash, overflow_ver]
    )
    assert_jsonrpc_error(resp, -32602, "number too large to fit in target type")


# TEST-MAP: GT-IN-17
@pytest.mark.atomic_ids("GT-IN-17")
@pytest.mark.parametrize("leading_zero", ["0x00", "0x01", "0x02"])
def test_gt_in_17_verbosity_leading_zeros(
    params_env: ParamsEnv, leading_zero: str
) -> None:
    """GT-IN-17: Redundant leading zeros in Uint32 `verbosity` return -32602."""
    resp = params_env.client.call_full(
        "get_transaction", [params_env.committed_tx_hash, leading_zero]
    )
    assert_jsonrpc_error(resp, -32602, "with redundant leading zeros")


# TEST-MAP: GT-IN-18
@pytest.mark.atomic_ids("GT-IN-18")
@pytest.mark.parametrize("bad_prefix", ["0", "2", "0x", "", "0X2", "-0x1"])
def test_gt_in_18_verbosity_missing_prefix(
    params_env: ParamsEnv, bad_prefix: str
) -> None:
    """GT-IN-18: Missing `0x` prefix or length < 3 for `verbosity` returns -32602."""
    resp = params_env.client.call_full(
        "get_transaction", [params_env.committed_tx_hash, bad_prefix]
    )
    assert_jsonrpc_error(resp, -32602, "without `0x` prefix")


# TEST-MAP: GT-IN-19
@pytest.mark.atomic_ids("GT-IN-19")
@pytest.mark.parametrize("bad_digit", ["0x-1", "0xg", "0x 1"])
def test_gt_in_19_verbosity_invalid_digits(
    params_env: ParamsEnv, bad_digit: str
) -> None:
    """GT-IN-19: Invalid hex digits or negative sign after `0x` return -32602."""
    resp = params_env.client.call_full(
        "get_transaction", [params_env.committed_tx_hash, bad_digit]
    )
    assert_jsonrpc_error(resp, -32602, "invalid digit found in string")


# TEST-MAP: GT-IN-20
@pytest.mark.atomic_ids("GT-IN-20")
@pytest.mark.known_ckb_bug("FIND-12")
@pytest.mark.parametrize("plus_val", RUST_PLUS_SIGN_UINT_CASES)
def test_gt_in_20_verbosity_rust_plus_sign(
    params_env: ParamsEnv, plus_val: str
) -> None:
    """GT-IN-20 (FIND-12): Rust `from_str_radix("+1", 16)` parses as verbosity=1."""
    tx_hash = params_env.ensure_pending_tx()
    plus_resp = assert_jsonrpc_result(
        params_env.client.call_full("get_transaction", [tx_hash, plus_val])
    )
    v1_resp = assert_jsonrpc_result(
        params_env.client.call_full("get_transaction", [tx_hash, "0x1"])
    )
    assert plus_resp == v1_resp
    assert plus_resp["transaction"] is None


# TEST-MAP: GT-IN-21
@pytest.mark.atomic_ids("GT-IN-21")
@pytest.mark.parametrize("bad_type", [0, 2, -1, True, {}, []])
def test_gt_in_21_verbosity_wrong_json_types(
    params_env: ParamsEnv, bad_type: Any
) -> None:
    """GT-IN-21: Bare integers / bool / containers for `verbosity` return -32602."""
    resp = params_env.client.call_full(
        "get_transaction", [params_env.committed_tx_hash, bad_type]
    )
    assert_jsonrpc_error(resp, -32602, "invalid type")


# TEST-MAP: GT-IN-22
@pytest.mark.atomic_ids("GT-IN-22")
def test_gt_in_22_only_committed_valid_values(params_env: ParamsEnv) -> None:
    """GT-IN-22: `only_committed` omitted/null/False are equivalent; True filters pool."""
    pending_h = params_env.ensure_pending_tx()
    default_params_list = (
        [pending_h],
        [pending_h, "0x2"],
        [pending_h, "0x2", None],
        [pending_h, "0x2", False],
    )
    for params in default_params_list:
        res = assert_jsonrpc_result(
            params_env.client.call_full("get_transaction", params)
        )
        assert res["tx_status"]["status"] == "pending"

    oc_pending = assert_jsonrpc_result(
        params_env.client.call_full("get_transaction", [pending_h, "0x2", True])
    )
    assert oc_pending["tx_status"]["status"] == "unknown"
    assert oc_pending["transaction"] is None

    oc_committed = assert_jsonrpc_result(
        params_env.client.call_full(
            "get_transaction", [params_env.committed_tx_hash, "0x2", True]
        )
    )
    assert oc_committed["tx_status"]["status"] == "committed"


# TEST-MAP: GT-IN-23
@pytest.mark.atomic_ids("GT-IN-23")
@pytest.mark.parametrize("case_id,bad_bool", INVALID_BOOL_CASES)
def test_gt_in_23_only_committed_wrong_types(
    params_env: ParamsEnv, case_id: str, bad_bool: Any
) -> None:
    """GT-IN-23: Non-boolean JSON types for `only_committed` return -32602."""
    resp = params_env.client.call_full(
        "get_transaction", [params_env.committed_tx_hash, None, bad_bool]
    )
    assert_jsonrpc_error(resp, -32602, "expected a boolean")
    assert case_id


# TEST-MAP: GT-IN-24
@pytest.mark.atomic_ids("GT-IN-24")
def test_gt_in_24_multi_param_validation_order(params_env: ParamsEnv) -> None:
    """GT-IN-24: Positional left-to-right parsing & verbosity checked before only_committed."""
    resp_a = params_env.client.call_full(
        "get_transaction", ["bad_hash", "0x99", "bad_bool"]
    )
    assert_jsonrpc_error(resp_a, -32602, "tx_hash")

    resp_b = params_env.client.call_full("get_transaction", [UNKNOWN_H256, "0x3", True])
    assert_jsonrpc_error(resp_b, -32602, "invalid verbosity level")


# TEST-MAP: GT-IN-25
@pytest.mark.atomic_ids("GT-IN-25")
@pytest.mark.parametrize("ff_hash", [ALL_FF_LOWER, ALL_FF_UPPER])
def test_gt_in_25_all_ff_upper_bound_hash(params_env: ParamsEnv, ff_hash: str) -> None:
    """GT-IN-25: All-F upper bound H256 (lower/upper) succeeds as unknown."""
    result = assert_jsonrpc_result(
        params_env.client.call_full("get_transaction", [ff_hash])
    )
    assert_tx_schema(result)
    assert result["tx_status"]["status"] == "unknown"
    assert result["transaction"] is None


# TEST-MAP: GT-IN-26
@pytest.mark.atomic_ids("GT-IN-26")
@pytest.mark.parametrize(
    "case_id,bad_hash,expected_fragment",
    [
        ("leading_space", " 0x" + "a" * 64, "invalid format"),
        ("trailing_space", "0x" + "a" * 64 + " ", "invalid length 65"),
        ("trailing_newline", "0x" + "a" * 64 + "\n", "invalid length 65"),
        ("oversized_10kb", "0x" + "a" * 10240, "invalid length 10240"),
    ],
    ids=["leading_space", "trailing_space", "trailing_newline", "oversized_10kb"],
)
def test_gt_in_26_tx_hash_whitespace_and_10kb_dos(
    params_env: ParamsEnv, case_id: str, bad_hash: str, expected_fragment: str
) -> None:
    """GT-IN-26: Whitespace-padded and 10KB oversized H256 strings fail O(1) with -32602."""
    resp = params_env.client.call_full("get_transaction", [bad_hash])
    assert_jsonrpc_error(resp, -32602, expected_fragment)
    assert case_id


# TEST-MAP: GT-ST-10
@pytest.mark.atomic_ids("GT-ST-10")
def test_gt_st_10_batch_mixed_requests(params_env: ParamsEnv) -> None:
    """GT-ST-10: Mixed JSON-RPC Batch returns matching IDs with independent results/errors."""
    pending_h = params_env.ensure_pending_tx()
    batch = [
        {
            "jsonrpc": "2.0",
            "id": 101,
            "method": "get_transaction",
            "params": [params_env.committed_tx_hash, "0x2", False],
        },
        {
            "jsonrpc": "2.0",
            "id": 102,
            "method": "get_transaction",
            "params": [pending_h, "0x0", False],
        },
        {
            "jsonrpc": "2.0",
            "id": 103,
            "method": "get_transaction",
            "params": ["0xbad"],
        },
        {
            "jsonrpc": "2.0",
            "id": 104,
            "method": "get_transaction",
            "params": [params_env.committed_tx_hash, "0x3"],
        },
    ]
    http_resp = params_env.client.call_raw(batch)
    assert http_resp.status_code == 200
    items = http_resp.json()
    assert isinstance(items, list) and len(items) == 4
    by_id = {item["id"]: item for item in items}
    assert set(by_id.keys()) == {101, 102, 103, 104}
    assert assert_jsonrpc_result(by_id[101])["tx_status"]["status"] == "committed"
    r102 = assert_jsonrpc_result(by_id[102])
    assert r102["tx_status"]["status"] == "pending" and isinstance(
        r102["transaction"], str
    )
    assert_jsonrpc_error(by_id[103], -32602, "tx_hash")
    assert_jsonrpc_error(by_id[104], -32602, "invalid verbosity level")


# TEST-MAP: GT-CFG-02
@pytest.mark.atomic_ids("GT-CFG-02")
def test_gt_cfg_02_not_affected_by_deprecated_rpc_disabled(
    params_env: ParamsEnv,
) -> None:
    """GT-CFG-02: `get_transaction` succeeds when `enable_deprecated_rpc = false`."""
    result = assert_jsonrpc_result(
        params_env.client.call_full("get_transaction", [params_env.committed_tx_hash])
    )
    assert result["tx_status"]["status"] == "committed"


# ===========================================================================
# Part 2: STX-* (24 atomic points)
# ===========================================================================


# TEST-MAP: STX-IN-01
@pytest.mark.atomic_ids("STX-IN-01")
def test_stx_in_01_protocol_framing_and_http_get_405(params_env: ParamsEnv) -> None:
    """STX-IN-01: Malformed JSON/UTF-8 -> -32700; scalar params -> -32600; GET -> 405."""
    for raw_body in (
        '{"jsonrpc":"2.0","id":1,"method":"send_transaction",',
        b"\xff\xfe\x80",
    ):
        resp = params_env.client.call_raw(raw_body)
        assert resp.status_code == 200
        assert_jsonrpc_error(resp.json(), -32700, "Parse error")

    # Real CKB 0.210.0 (`jsonrpc-core` Call::Invalid) returns -32600 Invalid request.
    scalar_resp = params_env.client.call_full("send_transaction", 123)
    assert_jsonrpc_error(scalar_resp, -32600, "Invalid request")

    get_resp = params_env.client.call_raw(None, method="GET")
    assert get_resp.status_code == 405


# TEST-MAP: STX-IN-02
@pytest.mark.atomic_ids("STX-IN-02")
@pytest.mark.parametrize("params", [[], UNSET])
def test_stx_in_02_missing_required_tx(params_env: ParamsEnv, params: Any) -> None:
    """STX-IN-02: Missing required `tx` parameter returns -32602."""
    resp = params_env.client.call_full("send_transaction", params)
    assert_jsonrpc_error(resp, -32602, "Missing required parameter `tx`")


# TEST-MAP: STX-IN-03
@pytest.mark.atomic_ids("STX-IN-03")
def test_stx_in_03_params_map_rejected(params_env: ParamsEnv) -> None:
    """STX-IN-03: Named object `Params::Map` returns -32602."""
    tx_dict = params_env.build_valid_tx(slot=1)
    resp = params_env.client.call_full(
        "send_transaction", {"tx": tx_dict, "outputs_validator": "passthrough"}
    )
    assert_jsonrpc_error(
        resp, -32602, "Invalid params: invalid type map, expect an array or null"
    )


# TEST-MAP: STX-IN-04
@pytest.mark.atomic_ids("STX-IN-04")
@pytest.mark.known_ckb_bug("FIND-12")
def test_stx_in_04_extra_3rd_positional_arg_ignored(params_env: ParamsEnv) -> None:
    """STX-IN-04 (FIND-12): Extra 3rd positional arg is silently ignored by macro."""
    tx_dict = params_env.build_valid_tx(slot=1)
    expected_hash = calc_tx_hash(tx_dict)
    try:
        tx_hash = assert_jsonrpc_result(
            params_env.client.call_full(
                "send_transaction", [tx_dict, "passthrough", "extra_3rd_arg"]
            )
        )
        assert tx_hash == expected_hash
    finally:
        params_env.remove_if_present(expected_hash)


# TEST-MAP: STX-IN-05
@pytest.mark.atomic_ids("STX-IN-05")
def test_stx_in_05_tx_structure_missing_and_deny_unknown_fields(
    params_env: ParamsEnv,
) -> None:
    """STX-IN-05: Wrong tx types, missing required fields, and unknown fields -> -32602."""
    base_tx = params_env.build_valid_tx(slot=1)

    for _, bad_tx in INVALID_STRUCT_TYPE_CASES:
        resp = params_env.client.call_full("send_transaction", [bad_tx])
        expected_frag = (
            "invalid length 0" if isinstance(bad_tx, list) else "invalid type"
        )
        assert_jsonrpc_error(resp, -32602, expected_frag)

    for req_field in TX_REQUIRED_FIELDS:
        mutated = {k: v for k, v in base_tx.items() if k != req_field}
        resp = params_env.client.call_full("send_transaction", [mutated])
        assert_jsonrpc_error(resp, -32602, f"missing field `{req_field}`")

    for path in (
        "tx_hash",
        "tx_extra",
        "cell_dep",
        "out_point",
        "cell_input",
        "cell_output",
        "script",
    ):
        mutated = _mutate_nested_tx_unknown_field(base_tx, path)
        resp = params_env.client.call_full("send_transaction", [mutated])
        assert_jsonrpc_error(resp, -32602, "unknown field")


# TEST-MAP: STX-IN-06
@pytest.mark.atomic_ids("STX-IN-06")
@pytest.mark.parametrize("bad_version", ["0x1", "0xffffffff"])
def test_stx_in_06_nonzero_tx_version_not_recorded(
    params_env: ParamsEnv, bad_version: str
) -> None:
    """STX-IN-06: Non-zero `version` fails non-contextual verify (-302), not in recent_reject."""
    tx_dict = params_env.build_valid_tx(slot=1)
    tx_dict["version"] = bad_version
    tx_hash = calc_tx_hash(tx_dict)
    resp = params_env.client.call_full("send_transaction", [tx_dict, "passthrough"])
    assert_jsonrpc_error(resp, -302, "MismatchedVersion")
    _assert_not_in_recent_reject(params_env.client, tx_hash)


# TEST-MAP: STX-IN-07
@pytest.mark.atomic_ids("STX-IN-07")
@pytest.mark.known_ckb_bug("FIND-12")
def test_stx_in_07_tx_version_uint32_boundaries_and_plus_zero(
    params_env: ParamsEnv,
) -> None:
    """STX-IN-07: Invalid Uint32 `version` returns -32602; `"0x+0"` accepted as 0 (FIND-12)."""
    base_tx = params_env.build_valid_tx(slot=1)
    for _, bad_ver in INVALID_UINT32_CASES:
        mutated = {**base_tx, "version": bad_ver}
        resp = params_env.client.call_full("send_transaction", [mutated, "passthrough"])
        assert_jsonrpc_error(resp, -32602)

    plus_zero_tx = {**base_tx, "version": "0x+0"}
    expected_hash = calc_tx_hash(base_tx)
    try:
        tx_hash = assert_jsonrpc_result(
            params_env.client.call_full(
                "send_transaction", [plus_zero_tx, "passthrough"]
            )
        )
        assert tx_hash == expected_hash
    finally:
        params_env.remove_if_present(expected_hash)


# TEST-MAP: STX-IN-08
@pytest.mark.atomic_ids("STX-IN-08")
def test_stx_in_08_cell_deps_empty_code_dep_group_and_invalid_enum(
    params_env: ParamsEnv,
) -> None:
    """STX-IN-08: Empty cell_deps -> -302 recorded; code/dep_group valid; bad enum -> -32602."""
    # (a) Empty cell_deps on secp256k1 tx -> ScriptNotFound (-302) recorded in recent_reject
    tx_empty = params_env.build_valid_tx(slot=2)
    tx_empty["cell_deps"] = []
    empty_hash = calc_tx_hash(tx_empty)
    resp = params_env.client.call_full("send_transaction", [tx_empty, "passthrough"])
    assert_jsonrpc_error(resp, -302, "ScriptNotFound")
    _assert_in_recent_reject(params_env.client, empty_hash, "Verification")

    # (b) Explicit `code` deps succeed identically to `dep_group`
    tx_code = build_transfer_tx(
        TxBuildParams(
            inputs=[params_env.utxo(2)],
            fee=5_000,
            cell_deps=list(params_env.secp_code_deps),
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    code_hash = calc_tx_hash(tx_code)
    try:
        assert (
            assert_jsonrpc_result(
                params_env.client.call_full(
                    "send_transaction", [tx_code, "passthrough"]
                )
            )
            == code_hash
        )
    finally:
        params_env.remove_if_present(code_hash)

    # (c) Invalid dep_type enum values -> -32602
    base_tx = params_env.build_valid_tx(slot=2)
    bad_dep_types = [
        val for _, val in INVALID_ENUM_CASES(["code", "dep_group"], include_none=True)
    ] + ["dep-group"]
    for bad_dt in bad_dep_types:
        mutated = deepcopy(base_tx)
        mutated["cell_deps"][0]["dep_type"] = bad_dt
        resp = params_env.client.call_full("send_transaction", [mutated, "passthrough"])
        assert_jsonrpc_error(resp, -32602)


# TEST-MAP: STX-IN-09
@pytest.mark.atomic_ids("STX-IN-09")
def test_stx_in_09_cell_deps_duplicate_vs_distinct_dep_type(
    params_env: ParamsEnv,
) -> None:
    """STX-IN-09: Identical duplicate CellDep -> -302 unrecorded; mixed dep_type -> -301."""
    # (a) Exact duplicate CellDep -> DuplicateCellDeps (-302), not in recent_reject
    tx_dup = params_env.build_valid_tx(slot=3)
    tx_dup["cell_deps"] = [tx_dup["cell_deps"][0], deepcopy(tx_dup["cell_deps"][0])]
    dup_hash = calc_tx_hash(tx_dup)
    resp_a = params_env.client.call_full("send_transaction", [tx_dup, "passthrough"])
    assert_jsonrpc_error(resp_a, -302, "DuplicateCellDeps")
    _assert_not_in_recent_reject(params_env.client, dup_hash)

    # (b) Same OutPoint with `code` and `dep_group` on non-dep-group cell -> InvalidDepGroup (-301)
    non_group_op = {"tx_hash": params_env.genesis_cellbase_hash, "index": "0x3"}
    tx_mixed = params_env.build_valid_tx(
        slot=3,
        extra_deps=[
            {"out_point": non_group_op, "dep_type": "code"},
            {"out_point": non_group_op, "dep_type": "dep_group"},
        ],
    )
    mixed_hash = calc_tx_hash(tx_mixed)
    resp_b = params_env.client.call_full("send_transaction", [tx_mixed, "passthrough"])
    assert_jsonrpc_error(resp_b, -301, "InvalidDepGroup")
    _assert_in_recent_reject(params_env.client, mixed_hash, "Resolve")


# TEST-MAP: STX-IN-12
@pytest.mark.atomic_ids("STX-IN-12")
def test_stx_in_12_header_deps_valid_invalid_and_duplicate(
    params_env: ParamsEnv,
) -> None:
    """STX-IN-12: Canonical uppercase header_dep succeeds; bad H256 -> -32602; dup -> -302."""
    upper_blk = "0x" + params_env.canonical_block_hash[2:].upper()
    tx_ok = build_transfer_tx(
        TxBuildParams(
            inputs=[params_env.utxo(4)],
            fee=5_000,
            cell_deps=[params_env.dev_ctx.secp256k1_dep_group],
            header_deps=[upper_blk],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    ok_hash = calc_tx_hash(tx_ok)
    try:
        assert (
            assert_jsonrpc_result(
                params_env.client.call_full("send_transaction", [tx_ok, "passthrough"])
            )
            == ok_hash
        )
    finally:
        params_env.remove_if_present(ok_hash)

    base_tx = params_env.build_valid_tx(slot=4)
    for _, bad_h in INVALID_H256_CASES:
        mutated = {**base_tx, "header_deps": [bad_h]}
        resp = params_env.client.call_full("send_transaction", [mutated, "passthrough"])
        assert_jsonrpc_error(resp, -32602)

    tx_dup = {
        **base_tx,
        "header_deps": [
            params_env.canonical_block_hash,
            params_env.canonical_block_hash,
        ],
    }
    dup_hash = calc_tx_hash(tx_dup)
    resp_dup = params_env.client.call_full("send_transaction", [tx_dup, "passthrough"])
    assert_jsonrpc_error(resp_dup, -302, "DuplicateHeaderDeps")
    _assert_not_in_recent_reject(params_env.client, dup_hash)


# TEST-MAP: STX-IN-14
@pytest.mark.atomic_ids("STX-IN-14")
def test_stx_in_14_empty_inputs_rejected_unrecorded(params_env: ParamsEnv) -> None:
    """STX-IN-14: Empty `inputs: []` fails non-contextual verify (-302), not recorded."""
    tx_dict = params_env.build_valid_tx(slot=5)
    tx_dict["inputs"] = []
    tx_hash = calc_tx_hash(tx_dict)
    resp = params_env.client.call_full("send_transaction", [tx_dict, "passthrough"])
    assert_jsonrpc_error(resp, -302, "Empty(Inputs)")
    _assert_not_in_recent_reject(params_env.client, tx_hash)


# TEST-MAP: STX-IN-15
@pytest.mark.atomic_ids("STX-IN-15")
def test_stx_in_15_cellbase_like_null_outpoint_fork(params_env: ParamsEnv) -> None:
    """STX-IN-15: Null outpoint forks by `witnesses.len() == 1` (-1108 unrecorded vs -301/-302)."""
    null_input = {
        "previous_output": {"tx_hash": ZERO_H256, "index": "0xffffffff"},
        "since": "0x0",
    }
    base_tx = params_env.build_valid_tx(slot=5)

    # (a1) witnesses.len() == 1 + non-empty outputs -> is_cellbase() == True -> -1108 unrecorded
    tx_cb_nonempty = {**deepcopy(base_tx), "inputs": [null_input], "witnesses": ["0x"]}
    resp_a1 = params_env.client.call_full(
        "send_transaction", [tx_cb_nonempty, "passthrough"]
    )
    assert_jsonrpc_error(resp_a1, -1108, "cellbase like")
    _assert_not_in_recent_reject(params_env.client, calc_tx_hash(tx_cb_nonempty))

    # (a2) witnesses.len() == 1 + empty outputs -> skips Empty(Outputs), still -1108 unrecorded
    tx_cb_empty = {
        **deepcopy(base_tx),
        "inputs": [null_input],
        "outputs": [],
        "outputs_data": [],
        "witnesses": ["0x"],
    }
    resp_a2 = params_env.client.call_full(
        "send_transaction", [tx_cb_empty, "passthrough"]
    )
    assert_jsonrpc_error(resp_a2, -1108, "cellbase like")
    _assert_not_in_recent_reject(params_env.client, calc_tx_hash(tx_cb_empty))

    # (b1) witnesses.len() == 0 + empty outputs -> is_cellbase() == False -> -302 Empty(Outputs)
    tx_no_wit_empty = {**tx_cb_empty, "witnesses": []}
    resp_b1 = params_env.client.call_full(
        "send_transaction", [tx_no_wit_empty, "passthrough"]
    )
    assert_jsonrpc_error(resp_b1, -302, "Empty(Outputs)")
    _assert_not_in_recent_reject(params_env.client, calc_tx_hash(tx_no_wit_empty))

    # (b2) witnesses.len() == 0 + non-empty outputs -> -301 Unknown AND recorded in recent_reject
    tx_no_wit = {**deepcopy(base_tx), "inputs": [null_input], "witnesses": []}
    no_wit_hash = calc_tx_hash(tx_no_wit)
    resp_b2 = params_env.client.call_full(
        "send_transaction", [tx_no_wit, "passthrough"]
    )
    assert_jsonrpc_error(resp_b2, -301, "Unknown")
    _assert_in_recent_reject(params_env.client, no_wit_hash, "Resolve")


# TEST-MAP: STX-IN-19
@pytest.mark.atomic_ids("STX-IN-19")
def test_stx_in_19_inputs_nested_deserialization_boundaries(
    params_env: ParamsEnv,
) -> None:
    """STX-IN-19: Invalid `previous_output.index` (Uint32) and `since` (Uint64) -> -32602."""
    base_tx = params_env.build_valid_tx(slot=5)
    for _, bad_idx in INVALID_UINT32_CASES:
        mutated = deepcopy(base_tx)
        mutated["inputs"][0]["previous_output"]["index"] = bad_idx
        resp = params_env.client.call_full("send_transaction", [mutated, "passthrough"])
        assert_jsonrpc_error(resp, -32602)

    for _, bad_since in INVALID_UINT64_CASES:
        mutated = deepcopy(base_tx)
        mutated["inputs"][0]["since"] = bad_since
        resp = params_env.client.call_full("send_transaction", [mutated, "passthrough"])
        assert_jsonrpc_error(resp, -32602)


# TEST-MAP: STX-IN-20
@pytest.mark.atomic_ids("STX-IN-20")
def test_stx_in_20_outputs_and_outputs_data_mismatch(params_env: ParamsEnv) -> None:
    """STX-IN-20: Empty outputs or outputs/outputs_data length mismatch -> -302 unrecorded."""
    base_tx = params_env.build_valid_tx(slot=5)

    tx_empty = {**deepcopy(base_tx), "outputs": [], "outputs_data": []}
    resp_a = params_env.client.call_full("send_transaction", [tx_empty, "passthrough"])
    assert_jsonrpc_error(resp_a, -302, "Empty(Outputs)")
    _assert_not_in_recent_reject(params_env.client, calc_tx_hash(tx_empty))

    tx_more_out = deepcopy(base_tx)
    tx_more_out["outputs"].append(deepcopy(tx_more_out["outputs"][0]))
    resp_b = params_env.client.call_full(
        "send_transaction", [tx_more_out, "passthrough"]
    )
    assert_jsonrpc_error(resp_b, -302, "OutputsDataLengthMismatch")
    _assert_not_in_recent_reject(params_env.client, calc_tx_hash(tx_more_out))

    tx_more_data = deepcopy(base_tx)
    tx_more_data["outputs_data"].append("0x")
    resp_c = params_env.client.call_full(
        "send_transaction", [tx_more_data, "passthrough"]
    )
    assert_jsonrpc_error(resp_c, -302, "OutputsDataLengthMismatch")
    _assert_not_in_recent_reject(params_env.client, calc_tx_hash(tx_more_data))


def _assert_extended_hash_type_asymmetry(
    params_env: ParamsEnv, ext_ht: str, tag: int
) -> None:
    """Verify `data3`/`data127` fails unrecorded on lock vs recorded on type."""
    cap = params_env.utxo(6).capacity - 5_000
    lock_out = OutputSpec(
        capacity=cap,
        lock={"code_hash": CUSTOM_CODE_HASH, "hash_type": ext_ht, "args": f"0x1{tag}"},
    )
    tx_lock = params_env.build_valid_tx(slot=6, fee=5_000, outputs=[lock_out])
    resp_lock = params_env.client.call_full(
        "send_transaction", [tx_lock, "passthrough"]
    )
    assert_jsonrpc_error(resp_lock, -302, "not permitted")
    _assert_not_in_recent_reject(params_env.client, calc_tx_hash(tx_lock))

    type_out = OutputSpec(
        capacity=cap,
        lock=make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_1)),
        type_script={
            "code_hash": CUSTOM_CODE_HASH,
            "hash_type": ext_ht,
            "args": f"0x2{tag}",
        },
    )
    tx_type = params_env.build_valid_tx(slot=6, fee=5_000, outputs=[type_out])
    resp_type = params_env.client.call_full(
        "send_transaction", [tx_type, "passthrough"]
    )
    assert_jsonrpc_error(resp_type, -302)
    _assert_in_recent_reject(params_env.client, calc_tx_hash(tx_type), "Verification")


# TEST-MAP: STX-IN-22
@pytest.mark.atomic_ids("STX-IN-22")
@pytest.mark.known_ckb_bug("FIND-12")
def test_stx_in_22_script_hash_type_enabled_extended_and_invalid(
    params_env: ParamsEnv,
) -> None:
    """STX-IN-22 (FIND-12): Enabled hash_types pass; data3/data127 lock vs type asymmetry."""
    # (a) Enabled values on output.lock succeed
    for idx, hash_type in enumerate(("data", "type", "data1", "data2")):
        out = OutputSpec(
            capacity=params_env.utxo(6).capacity - 5_000,
            lock={
                "code_hash": SECP256K1_CODE_HASH,
                "hash_type": hash_type,
                "args": f"0x0{idx}",
            },
        )
        tx_dict = params_env.build_valid_tx(slot=6, fee=5_000, outputs=[out])
        tx_hash = calc_tx_hash(tx_dict)
        try:
            assert (
                assert_jsonrpc_result(
                    params_env.client.call_full(
                        "send_transaction", [tx_dict, "passthrough"]
                    )
                )
                == tx_hash
            )
        finally:
            params_env.remove_if_present(tx_hash)

    # (b) Extended serde-valid `data3` & `data127`: lock unrecorded vs type recorded
    for idx, ext_ht in enumerate(("data3", "data127")):
        _assert_extended_hash_type_asymmetry(params_env, ext_ht, idx)

    # (c) Invalid enum values rejected at serde layer (-32602)
    base_tx = params_env.build_valid_tx(slot=6)
    for bad_ht in ("Data", "TYPE", "data0", "data128", "unknown", 0):
        mutated = deepcopy(base_tx)
        mutated["outputs"][0]["lock"]["hash_type"] = bad_ht
        resp = params_env.client.call_full("send_transaction", [mutated, "passthrough"])
        assert_jsonrpc_error(resp, -32602)


# TEST-MAP: STX-IN-23
@pytest.mark.atomic_ids("STX-IN-23")
def test_stx_in_23_outputs_script_bytes_and_optional_type(
    params_env: ParamsEnv,
) -> None:
    """STX-IN-23: Output Script H256/JsonBytes boundaries and omitted `type` key equivalence."""
    base_tx = params_env.build_valid_tx(slot=7)

    # Malformed code_hash
    bad_code_tx = deepcopy(base_tx)
    bad_code_tx["outputs"][0]["lock"]["code_hash"] = "0x1234"
    assert_jsonrpc_error(
        params_env.client.call_full("send_transaction", [bad_code_tx, "passthrough"]),
        -32602,
    )

    # Invalid JsonBytes in args and outputs_data
    for _, bad_bytes in INVALID_JSON_BYTES_CASES:
        m_args = deepcopy(base_tx)
        m_args["outputs"][0]["lock"]["args"] = bad_bytes
        assert_jsonrpc_error(
            params_env.client.call_full("send_transaction", [m_args, "passthrough"]),
            -32602,
        )
        m_data = deepcopy(base_tx)
        m_data["outputs_data"][0] = bad_bytes
        assert_jsonrpc_error(
            params_env.client.call_full("send_transaction", [m_data, "passthrough"]),
            -32602,
        )

    # Valid uppercase JsonBytes in args & outputs_data + omitted `type` key equivalence
    out_upper = OutputSpec(
        capacity=params_env.utxo(7).capacity - 5_000,
        lock={"code_hash": CUSTOM_CODE_HASH, "hash_type": "data", "args": "0xABCD"},
        data="0x00FF",
    )
    tx_upper = params_env.build_valid_tx(slot=7, fee=5_000, outputs=[out_upper])
    tx_omit_type = deepcopy(tx_upper)
    del tx_omit_type["outputs"][0]["type"]
    expected_hash = calc_tx_hash(tx_upper)
    try:
        assert (
            assert_jsonrpc_result(
                params_env.client.call_full(
                    "send_transaction", [tx_omit_type, "passthrough"]
                )
            )
            == expected_hash
        )
    finally:
        params_env.remove_if_present(expected_hash)


# TEST-MAP: STX-IN-26
@pytest.mark.atomic_ids("STX-IN-26")
def test_stx_in_26_outputs_validator_default_and_passthrough(
    params_env: ParamsEnv,
) -> None:
    """STX-IN-26: Omitted, `null`, and `"passthrough"` all accept custom output lock."""
    custom_out = OutputSpec(
        capacity=params_env.utxo(8).capacity - 5_000,
        lock={"code_hash": CUSTOM_CODE_HASH, "hash_type": "data", "args": "0x"},
    )
    tx_dict = params_env.build_valid_tx(slot=8, fee=5_000, outputs=[custom_out])
    expected_hash = calc_tx_hash(tx_dict)
    for params in ([tx_dict], [tx_dict, None], [tx_dict, "passthrough"]):
        try:
            got = assert_jsonrpc_result(
                params_env.client.call_full("send_transaction", params)
            )
            assert got == expected_hash
        finally:
            params_env.remove_if_present(expected_hash)


def _build_well_known_valid_txs(
    params_env: ParamsEnv, slot: int
) -> List[Tuple[str, Dict[str, Any]]]:
    """Build all valid `well_known_scripts_only` transaction variants."""
    cap = params_env.utxo(slot).capacity - 5_000
    sighash_lock = make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_2))
    multisig_20_lock = {
        "code_hash": params_env.multisig_code_hash,
        "hash_type": "type",
        "args": _make_multisig_args(None, 20),
    }
    # Relative timestamp since = 0xc000_0000_0000_0001
    multisig_28_rel_ts = {
        "code_hash": params_env.multisig_code_hash,
        "hash_type": "type",
        "args": _make_multisig_args(0xC000_0000_0000_0001, 20),
    }
    # Absolute epoch since (number=10, index=0, length=1)
    multisig_28_abs_epoch = {
        "code_hash": params_env.multisig_code_hash,
        "hash_type": "type",
        "args": _make_multisig_args(0x2000_0100_0000_000A, 20),
    }
    dao_type = {
        "code_hash": params_env.dao_code_hash,
        "hash_type": "type",
        "args": "0x",
    }
    dao_data = "0x" + "00" * 8
    return [
        (
            "sighash_20b",
            params_env.build_valid_tx(
                slot=slot, outputs=[OutputSpec(cap, sighash_lock)]
            ),
        ),
        (
            "multisig_20b",
            params_env.build_valid_tx(
                slot=slot, outputs=[OutputSpec(cap, multisig_20_lock)]
            ),
        ),
        (
            "multisig_28b_rel_ts",
            params_env.build_valid_tx(
                slot=slot, outputs=[OutputSpec(cap, multisig_28_rel_ts)]
            ),
        ),
        (
            "dao_with_sighash_20b",
            params_env.build_valid_tx(
                slot=slot,
                outputs=[OutputSpec(cap, sighash_lock, dao_type, dao_data)],
                extra_deps=[params_env.dao_cell_dep],
            ),
        ),
        (
            "dao_with_multisig_28b_abs_epoch",
            params_env.build_valid_tx(
                slot=slot,
                outputs=[OutputSpec(cap, multisig_28_abs_epoch, dao_type, dao_data)],
                extra_deps=[params_env.dao_cell_dep],
            ),
        ),
    ]


def _build_well_known_invalid_txs(
    params_env: ParamsEnv, slot: int
) -> List[Tuple[str, Dict[str, Any], str]]:
    """Build all invalid `well_known_scripts_only` cases with expected error substring."""
    cap = params_env.utxo(slot).capacity - 5_000
    sighash_lock = make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_2))
    dao_type = {
        "code_hash": params_env.dao_code_hash,
        "hash_type": "type",
        "args": "0x",
    }
    dao_data = "0x" + "00" * 8
    custom_lock = {
        "code_hash": CUSTOM_CODE_HASH,
        "hash_type": "type",
        "args": "0x" + "11" * 20,
    }
    custom_type = {"code_hash": CUSTOM_CODE_HASH, "hash_type": "type", "args": "0x"}

    cases: List[Tuple[str, OutputSpec, Sequence[Dict[str, Any]], str]] = [
        ("custom_lock", OutputSpec(cap, custom_lock), (), "NotWellKnownLockScript"),
        (
            "sighash_wrong_hash_type",
            OutputSpec(cap, {**sighash_lock, "hash_type": "data"}),
            (),
            "NotWellKnownLockScript",
        ),
        (
            "sighash_args_19b",
            OutputSpec(cap, {**sighash_lock, "args": "0x" + "11" * 19}),
            (),
            "NotWellKnownLockScript",
        ),
        (
            "sighash_args_21b",
            OutputSpec(cap, {**sighash_lock, "args": "0x" + "11" * 21}),
            (),
            "NotWellKnownLockScript",
        ),
        (
            "multisig_args_19b",
            OutputSpec(
                cap,
                {
                    "code_hash": params_env.multisig_code_hash,
                    "hash_type": "type",
                    "args": "0x" + "11" * 19,
                },
            ),
            (),
            "NotWellKnownLockScript",
        ),
        (
            "multisig_args_27b",
            OutputSpec(
                cap,
                {
                    "code_hash": params_env.multisig_code_hash,
                    "hash_type": "type",
                    "args": "0x" + "11" * 27,
                },
            ),
            (),
            "NotWellKnownLockScript",
        ),
        (
            "multisig_args_29b",
            OutputSpec(
                cap,
                {
                    "code_hash": params_env.multisig_code_hash,
                    "hash_type": "type",
                    "args": "0x" + "11" * 29,
                },
            ),
            (),
            "NotWellKnownLockScript",
        ),
        (
            "multisig_28b_invalid_since_flags",
            OutputSpec(
                cap,
                {
                    "code_hash": params_env.multisig_code_hash,
                    "hash_type": "type",
                    "args": _make_multisig_args(0x6000_0000_0000_0001, 20),
                },
            ),
            (),
            "NotWellKnownLockScript",
        ),
        (
            "custom_type",
            OutputSpec(cap, sighash_lock, custom_type),
            (),
            "NotWellKnownTypeScript",
        ),
        (
            "dao_wrong_hash_type",
            OutputSpec(cap, sighash_lock, {**dao_type, "hash_type": "data"}, dao_data),
            (params_env.dao_cell_dep,),
            "NotWellKnownTypeScript",
        ),
        (
            "dao_with_multisig_28b_rel_ts",
            OutputSpec(
                cap,
                {
                    "code_hash": params_env.multisig_code_hash,
                    "hash_type": "type",
                    "args": _make_multisig_args(0xC000_0000_0000_0001, 20),
                },
                dao_type,
                dao_data,
            ),
            (params_env.dao_cell_dep,),
            "NotWellKnownTypeScript",
        ),
        (
            "both_bad_lock_and_type_prefers_lock",
            OutputSpec(cap, custom_lock, custom_type),
            (),
            "NotWellKnownLockScript",
        ),
    ]
    built: List[Tuple[str, Dict[str, Any], str]] = [
        (
            name,
            params_env.build_valid_tx(slot=slot, outputs=[out], extra_deps=deps),
            err_frag,
        )
        for name, out, deps, err_frag in cases
    ]
    # Multi-output: output[0] valid, output[1] invalid -> reports output index: 1
    half = cap // 2
    multi_tx = params_env.build_valid_tx(
        slot=slot,
        outputs=[OutputSpec(half, sighash_lock), OutputSpec(cap - half, custom_lock)],
    )
    built.append(("output_index_1_invalid", multi_tx, "output index: 1"))
    return built


# TEST-MAP: STX-IN-27
@pytest.mark.atomic_ids("STX-IN-27")
def test_stx_in_27_well_known_scripts_only_valid_paths(params_env: ParamsEnv) -> None:
    """STX-IN-27: All built-in well-known lock/type outputs pass `well_known_scripts_only`."""
    for label, tx_dict in _build_well_known_valid_txs(params_env, slot=9):
        tx_hash = calc_tx_hash(tx_dict)
        try:
            got = assert_jsonrpc_result(
                params_env.client.call_full(
                    "send_transaction", [tx_dict, "well_known_scripts_only"]
                )
            )
            assert got == tx_hash, f"{label} hash mismatch"
        finally:
            params_env.remove_if_present(tx_hash)


# TEST-MAP: STX-IN-28
@pytest.mark.atomic_ids("STX-IN-28")
def test_stx_in_28_well_known_scripts_only_rejection_paths(
    params_env: ParamsEnv,
) -> None:
    """STX-IN-28: All non-well-known lock/type outputs return -1102 and are unrecorded."""
    for label, tx_dict, expected_data in _build_well_known_invalid_txs(
        params_env, slot=9
    ):
        resp = params_env.client.call_full(
            "send_transaction", [tx_dict, "well_known_scripts_only"]
        )
        err = assert_jsonrpc_error(resp, -1102, expected_data)
        assert "well_known_scripts_only" in err["message"], f"{label}: {err}"
        _assert_not_in_recent_reject(params_env.client, calc_tx_hash(tx_dict))


# TEST-MAP: STX-IN-29
@pytest.mark.atomic_ids("STX-IN-29")
def test_stx_in_29_outputs_validator_invalid_enum_and_types(
    params_env: ParamsEnv,
) -> None:
    """STX-IN-29: Invalid `outputs_validator` enum variants and JSON types return -32602."""
    tx_dict = params_env.build_valid_tx(slot=9)
    bad_vals = [
        val
        for _, val in INVALID_ENUM_CASES(
            ["passthrough", "well_known_scripts_only"], include_none=False
        )
    ] + ["well-known-scripts-only", "default", "other"]
    for bad_val in bad_vals:
        resp = params_env.client.call_full("send_transaction", [tx_dict, bad_val])
        assert_jsonrpc_error(resp, -32602, "outputs_validator")


# TEST-MAP: STX-IN-30
@pytest.mark.atomic_ids("STX-IN-30")
def test_stx_in_30_cross_stage_validation_priority(params_env: ParamsEnv) -> None:
    """1. 给两个参数同时传错值，核对首先报告交易参数错误。
    2. 组合自定义锁和错误版本，核对输出校验优先。
    3. 分别叠加空输入和超限 cellbase，核对版本检查优先。
    4. 只破坏池中交易的签名，验证重复检查早于验签。
    """
    # 1. 给两个参数同时传错值，核对首先报告交易参数错误。
    resp_b = params_env.client.call_full(
        "send_transaction", ["bad_tx", "bad_validator"]
    )
    assert_jsonrpc_error(resp_b, -32602, "`tx`")

    # 2. 组合自定义锁和错误版本，核对输出校验优先。
    custom_out = OutputSpec(
        capacity=params_env.utxo(10).capacity - 5_000,
        lock={"code_hash": CUSTOM_CODE_HASH, "hash_type": "data", "args": "0x"},
    )
    tx_c = params_env.build_valid_tx(slot=10, outputs=[custom_out])
    tx_c["version"] = "0x1"
    resp_c = params_env.client.call_full(
        "send_transaction", [tx_c, "well_known_scripts_only"]
    )
    assert_jsonrpc_error(resp_c, -1102, "NotWellKnownLockScript")

    # 3. 分别叠加空输入和超限 cellbase，核对版本检查优先。
    tx_d = {**deepcopy(tx_c), "inputs": []}
    resp_d = params_env.client.call_full("send_transaction", [tx_d, "passthrough"])
    assert_jsonrpc_error(resp_d, -302, "MismatchedVersion")

    # A cellbase has one null input; it cannot simultaneously have inputs=[].
    cellbase = deepcopy(params_env.client.get_block_by_number("0x1")["transactions"][0])
    cellbase.pop("hash")
    cellbase["version"] = "0x1"
    cellbase["witnesses"] = ["0x"]
    padding = 512_001 - serialized_size_in_block(cellbase)
    cellbase["witnesses"] = ["0x" + "00" * padding]
    assert serialized_size_in_block(cellbase) == 512_001
    assert_jsonrpc_error(
        params_env.client.call_full("send_transaction", [cellbase, "passthrough"]),
        -302,
        "MismatchedVersion",
    )

    # 4. 只破坏池中交易的签名，验证重复检查早于验签。
    params_env.ensure_pending_tx()
    dup_bad_sig = deepcopy(params_env.pending_tx)
    dup_bad_sig["witnesses"] = ["0x00"]
    resp_e = params_env.client.call_full(
        "send_transaction", [dup_bad_sig, "passthrough"]
    )
    assert_jsonrpc_error(resp_e, -1107, "already exists")


# TEST-MAP: STX-IN-30
@pytest.mark.atomic_ids("STX-IN-30")
def test_stx_in_30_duplicate_precedes_low_fee(params_env: ParamsEnv) -> None:
    """1. 扩大尾部见证并重签，确认哈希不变、单独预检因费率不足失败。
    2. 原交易入池后再提交大见证版本，验证查重早于费率检查。
    """
    # 1. 不改变原始交易或绝对手续费；增大序列化体积降低单位费率。
    client = params_env.client
    original = params_env.build_valid_tx(slot=10, fee=5_000)
    padded = sign_secp256k1_tx(
        {**original, "witnesses": [*original["witnesses"], "0x" + "ab" * 6_000]},
        [params_env.utxo(10)],
        ACCOUNT_PRIVATE_1,
    )
    tx_hash = calc_tx_hash(original)
    assert calc_tx_hash(padded) == tx_hash
    assert_jsonrpc_error(
        client.call_full("test_tx_pool_accept", [padded, "passthrough"]),
        -1104,
        "LowFeeRate",
    )
    assert client.get_transaction(tx_hash)["tx_status"]["status"] == "unknown"

    # 2. 只改变池中是否已有该哈希，验证错误从低费率变为重复，原交易不被替换。
    assert client.send_transaction(original, "passthrough") == tx_hash
    try:
        assert_jsonrpc_error(
            client.call_full("send_transaction", [padded, "passthrough"]),
            -1107,
            "already exists",
        )
        assert (
            client.get_transaction(tx_hash)["transaction"]["witnesses"]
            == original["witnesses"]
        )
    finally:
        assert client.remove_transaction(tx_hash) is True
    assert_jsonrpc_error(
        client.call_full("send_transaction", [padded, "passthrough"]),
        -1104,
        "LowFeeRate",
    )


# TEST-MAP: STX-OUT-04
# TEST-MAP: STX-OUT-17
@pytest.mark.atomic_ids("STX-OUT-04", "STX-OUT-17")
def test_stx_out_04_outputs_validator_error_contract_and_no_side_effect(
    params_env: ParamsEnv,
) -> None:
    """1. 构造非标准锁并预检，确认输出校验失败且不写拒绝库。
    2. 实发同一交易，对比错误详情并检查池计数没有变化。
    """
    # 1. 构造非标准锁并预检，确认输出校验失败且不写拒绝库。
    before_info = params_env.client.tx_pool_info()
    custom_out = OutputSpec(
        capacity=params_env.utxo(10).capacity - 5_000,
        lock={"code_hash": CUSTOM_CODE_HASH, "hash_type": "data", "args": "0x01"},
    )
    tx_dict = params_env.build_valid_tx(slot=10, outputs=[custom_out])

    preflight = assert_jsonrpc_error(
        params_env.client.call_full(
            "test_tx_pool_accept", [tx_dict, "well_known_scripts_only"]
        ),
        -1102,
        "NotWellKnownLockScript",
    )
    _assert_not_in_recent_reject(params_env.client, calc_tx_hash(tx_dict))

    # 2. 实发同一交易，对比错误详情并检查池计数没有变化。
    resp = params_env.client.call_full(
        "send_transaction", [tx_dict, "well_known_scripts_only"]
    )
    err = assert_jsonrpc_error(resp, -1102, "PoolRejectedTransactionByOutputsValidator")
    assert preflight["data"] == err["data"]
    assert "well_known_scripts_only" in err["message"]
    assert "output index: 0" in str(err.get("data", ""))
    assert "NotWellKnownLockScript" in str(err.get("data", ""))
    _assert_not_in_recent_reject(params_env.client, calc_tx_hash(tx_dict))
    after_info = params_env.client.tx_pool_info()
    assert after_info["pending"] == before_info["pending"]
    assert after_info["total_tx_size"] == before_info["total_tx_size"]


# TEST-MAP: STX-OUT-15
@pytest.mark.atomic_ids("STX-OUT-15")
def test_stx_out_15_error_structure_and_no_stack_backtrace(
    params_env: ParamsEnv,
) -> None:
    """STX-OUT-15: Business error responses have int code, str message/data, no Stack backtrace."""
    # 1) Bad witness -> ValidationFailure (-302)
    tx_bad_sig = params_env.build_valid_tx(slot=11)
    tx_bad_sig["witnesses"] = ["0x00"]
    resp_sig = params_env.client.call_full(
        "send_transaction", [tx_bad_sig, "passthrough"]
    )
    err_sig = assert_jsonrpc_error(resp_sig, -302)

    # 2) Overflowing timestamp since 0x40ffffffffffffff -> InvalidSince (-302), no panic
    tx_bad_since = deepcopy(params_env.build_valid_tx(slot=11))
    tx_bad_since["inputs"][0]["since"] = "0x40ffffffffffffff"
    resp_since = params_env.client.call_full(
        "send_transaction", [tx_bad_since, "passthrough"]
    )
    err_since = assert_jsonrpc_error(resp_since, -302, "InvalidSince")

    # 3) Unknown input -> Resolve (-301)
    tx_unknown = deepcopy(params_env.build_valid_tx(slot=11))
    tx_unknown["inputs"][0]["previous_output"]["tx_hash"] = UNKNOWN_H256
    resp_res = params_env.client.call_full(
        "send_transaction", [tx_unknown, "passthrough"]
    )
    err_res = assert_jsonrpc_error(resp_res, -301, "Unknown")

    for err in (err_sig, err_since, err_res):
        assert isinstance(err["code"], int)
        assert isinstance(err["message"], str) and err["message"]
        assert isinstance(err.get("data"), str)
        assert "Stack backtrace:" not in err["message"]
        assert "Stack backtrace:" not in err["data"]


# TEST-MAP: STX-CFG-02
@pytest.mark.atomic_ids("STX-CFG-02")
def test_stx_cfg_02_not_affected_by_deprecated_rpc_disabled(
    params_env: ParamsEnv,
) -> None:
    """STX-CFG-02: `send_transaction` succeeds when `enable_deprecated_rpc = false`."""
    tx_dict = params_env.build_valid_tx(slot=11)
    tx_hash = calc_tx_hash(tx_dict)
    try:
        got = assert_jsonrpc_result(
            params_env.client.call_full("send_transaction", [tx_dict, "passthrough"])
        )
        assert got == tx_hash
    finally:
        params_env.remove_if_present(tx_hash)


# ===========================================================================
# Part 3: TPQ-* (24 atomic points: TPQ-IN-01..22, TPQ-ST-05, TPQ-CFG-02)
# ===========================================================================


# TEST-MAP: TPQ-IN-01
@pytest.mark.atomic_ids("TPQ-IN-01")
@pytest.mark.parametrize(
    "raw_body",
    [
        '{"jsonrpc":"2.0","id":1,"method":"tx_pool_info",',
        '{"jsonrpc":"2.0","id":1,"method":"get_raw_tx_pool",',
        '{"jsonrpc":"2.0","id":1,"method":"get_pool_tx_detail_info",',
        b"\x80\x81\xfe\xff",
    ],
    ids=["tx_pool_info", "get_raw_tx_pool", "get_pool_tx_detail_info", "non_utf8"],
)
def test_tpq_in_01_malformed_json_and_utf8(
    params_env: ParamsEnv, raw_body: Any
) -> None:
    """TPQ-IN-01: Malformed JSON & non-UTF-8 bytes across pool query methods -> -32700."""
    http_resp = params_env.client.call_raw(raw_body)
    assert http_resp.status_code == 200
    assert_jsonrpc_error(http_resp.json(), -32700, "Parse error")


# TEST-MAP: TPQ-IN-02
@pytest.mark.atomic_ids("TPQ-IN-02")
@pytest.mark.parametrize(
    "method", ["tx_pool_info", "get_raw_tx_pool", "get_pool_tx_detail_info"]
)
@pytest.mark.parametrize("bad_params", [123, "true", True])
def test_tpq_in_02_scalar_params_rejected(
    params_env: ParamsEnv, method: str, bad_params: Any
) -> None:
    """TPQ-IN-02: Scalar `params` on pool query methods fails with -32600 Invalid request."""
    resp = params_env.client.call_full(method, bad_params)
    # Real CKB 0.210.0 (`jsonrpc-core` Call::Invalid) returns -32600 Invalid request.
    assert_jsonrpc_error(resp, -32600, "Invalid request")


# TEST-MAP: TPQ-IN-03
@pytest.mark.atomic_ids("TPQ-IN-03")
def test_tpq_in_03_get_raw_tx_pool_default_forms(params_env: ParamsEnv) -> None:
    """TPQ-IN-03: Omitted, `null`, `[]`, and `[null]` all return identical 2-key Ids."""
    params_env.ensure_pending_tx()
    baseline = assert_jsonrpc_result(
        params_env.client.call_full("get_raw_tx_pool", [False])
    )
    assert_raw_tx_pool_schema(baseline, verbose=False)
    for params in (UNSET, None, [], [None]):
        got = assert_jsonrpc_result(
            params_env.client.call_full("get_raw_tx_pool", params)
        )
        assert_raw_tx_pool_schema(got, verbose=False)
        assert got == baseline


# TEST-MAP: TPQ-IN-04
@pytest.mark.atomic_ids("TPQ-IN-04")
def test_tpq_in_04_get_raw_tx_pool_valid_booleans(params_env: ParamsEnv) -> None:
    """TPQ-IN-04: `[False]` returns 2-key Ids; `[True]` returns 3-key Verbose entries."""
    pending_h = params_env.ensure_pending_tx()
    ids = assert_jsonrpc_result(params_env.client.call_full("get_raw_tx_pool", [False]))
    assert_raw_tx_pool_schema(ids, verbose=False)
    assert pending_h in ids["pending"]

    verbose = assert_jsonrpc_result(
        params_env.client.call_full("get_raw_tx_pool", [True])
    )
    assert_raw_tx_pool_schema(verbose, verbose=True)
    assert pending_h in verbose["pending"]


# TEST-MAP: TPQ-IN-05
@pytest.mark.atomic_ids("TPQ-IN-05")
@pytest.mark.parametrize("case_id,bad_bool", INVALID_BOOL_CASES)
def test_tpq_in_05_get_raw_tx_pool_wrong_types(
    params_env: ParamsEnv, case_id: str, bad_bool: Any
) -> None:
    """TPQ-IN-05: Non-boolean `verbose` returns -32602 expected a boolean."""
    resp = params_env.client.call_full("get_raw_tx_pool", [bad_bool])
    assert_jsonrpc_error(resp, -32602, "expected a boolean")
    assert case_id


# TEST-MAP: TPQ-IN-06
@pytest.mark.atomic_ids("TPQ-IN-06")
@pytest.mark.parametrize("map_params", [{"verbose": True}, {}])
def test_tpq_in_06_get_raw_tx_pool_params_map(
    params_env: ParamsEnv, map_params: Dict[str, Any]
) -> None:
    """TPQ-IN-06: `Params::Map` (non-empty and `{}`) returns -32602."""
    resp = params_env.client.call_full("get_raw_tx_pool", map_params)
    assert_jsonrpc_error(
        resp, -32602, "Invalid params: invalid type map, expect an array or null"
    )


# TEST-MAP: TPQ-IN-07
@pytest.mark.atomic_ids("TPQ-IN-07")
@pytest.mark.known_ckb_bug("FIND-12")
def test_tpq_in_07_get_raw_tx_pool_extra_positional_args(
    params_env: ParamsEnv,
) -> None:
    """TPQ-IN-07 (FIND-12): Extra trailing positional args are silently ignored."""
    params_env.ensure_pending_tx()
    v_true = assert_jsonrpc_result(
        params_env.client.call_full("get_raw_tx_pool", [True, "extra"])
    )
    assert_raw_tx_pool_schema(v_true, verbose=True)
    v_false = assert_jsonrpc_result(
        params_env.client.call_full("get_raw_tx_pool", [False, 123])
    )
    assert_raw_tx_pool_schema(v_false, verbose=False)
    v_null = assert_jsonrpc_result(
        params_env.client.call_full("get_raw_tx_pool", [None, True])
    )
    assert_raw_tx_pool_schema(v_null, verbose=False)


# TEST-MAP: TPQ-IN-08
@pytest.mark.atomic_ids("TPQ-IN-08")
@pytest.mark.parametrize("params", [UNSET, None, []])
def test_tpq_in_08_tx_pool_info_valid_zero_arg_forms(
    params_env: ParamsEnv, params: Any
) -> None:
    """TPQ-IN-08: Omitted, `null`, and `[]` all return valid 13-key TxPoolInfo."""
    info = assert_jsonrpc_result(params_env.client.call_full("tx_pool_info", params))
    assert_tx_pool_info_schema(info)


# TEST-MAP: TPQ-IN-09
@pytest.mark.atomic_ids("TPQ-IN-09")
@pytest.mark.parametrize("bad_arr", [[None], [False], [0], ["extra"], [1, 2]])
def test_tpq_in_09_tx_pool_info_rejects_extra_args(
    params_env: ParamsEnv, bad_arr: List[Any]
) -> None:
    """TPQ-IN-09: Non-empty array (including `[null]`) fails expect_no_params (-32602)."""
    resp = params_env.client.call_full("tx_pool_info", bad_arr)
    err = assert_jsonrpc_error(
        resp, -32602, "Invalid parameters: No parameters were expected"
    )
    assert err.get("data"), f"Expected non-empty error.data: {err}"


# TEST-MAP: TPQ-IN-10
@pytest.mark.atomic_ids("TPQ-IN-10")
@pytest.mark.parametrize("bad_map", [{}, {"verbose": True}])
def test_tpq_in_10_tx_pool_info_rejects_params_map(
    params_env: ParamsEnv, bad_map: Dict[str, Any]
) -> None:
    """TPQ-IN-10: Even empty `{}` Params::Map is rejected by `tx_pool_info` (-32602)."""
    resp = params_env.client.call_full("tx_pool_info", bad_map)
    assert_jsonrpc_error(
        resp, -32602, "Invalid parameters: No parameters were expected"
    )


# TEST-MAP: TPQ-IN-11
@pytest.mark.atomic_ids("TPQ-IN-11")
def test_tpq_in_11_detail_info_missing_required_param(params_env: ParamsEnv) -> None:
    """TPQ-IN-11: Omitted / `null` vs `[]` fail tuple-of-size-1 parse with -32602."""
    for params in (UNSET, None):
        resp = params_env.client.call_full("get_pool_tx_detail_info", params)
        assert_jsonrpc_error(resp, -32602, "invalid type: null")
    resp_empty = params_env.client.call_full("get_pool_tx_detail_info", [])
    assert_jsonrpc_error(resp_empty, -32602, "invalid length 0")


# TEST-MAP: TPQ-IN-12
@pytest.mark.atomic_ids("TPQ-IN-12")
def test_tpq_in_12_detail_info_params_map_rejected(params_env: ParamsEnv) -> None:
    """TPQ-IN-12: `Params::Map` rejected by `get_pool_tx_detail_info` (-32602)."""
    pending_h = params_env.ensure_pending_tx()
    for bad_map in ({"tx_hash": pending_h}, {}):
        resp = params_env.client.call_full("get_pool_tx_detail_info", bad_map)
        assert_jsonrpc_error(resp, -32602, "invalid type: map")


# TEST-MAP: TPQ-IN-13
@pytest.mark.atomic_ids("TPQ-IN-13")
@pytest.mark.known_ckb_bug("FIND-12")
@pytest.mark.parametrize("extra_arg", ["extra", None])
def test_tpq_in_13_detail_info_strictly_rejects_extra_arg(
    params_env: ParamsEnv, extra_arg: Any
) -> None:
    """TPQ-IN-13 (FIND-12 contrast): Non-Option method strictly rejects 2nd positional arg."""
    pending_h = params_env.ensure_pending_tx()
    resp = params_env.client.call_full(
        "get_pool_tx_detail_info", [pending_h, extra_arg]
    )
    assert_jsonrpc_error(resp, -32602, "invalid length 2")


# TEST-MAP: TPQ-IN-14
@pytest.mark.atomic_ids("TPQ-IN-14")
def test_tpq_in_14_detail_info_valid_lowercase_hash(params_env: ParamsEnv) -> None:
    """TPQ-IN-14: Lowercase in-pool `tx_hash` returns non-unknown PoolTxDetailInfo."""
    pending_h = params_env.ensure_pending_tx()
    detail = assert_jsonrpc_result(
        params_env.client.call_full("get_pool_tx_detail_info", [pending_h])
    )
    assert_pool_tx_detail_schema(detail)
    assert detail["entry_status"] == "pending"


# TEST-MAP: TPQ-IN-15
@pytest.mark.atomic_ids("TPQ-IN-15")
def test_tpq_in_15_detail_info_uppercase_and_mixed_case(params_env: ParamsEnv) -> None:
    """TPQ-IN-15: Uppercase and mixed-case H256 return identical PoolTxDetailInfo."""
    pending_h = params_env.ensure_pending_tx()
    baseline = assert_jsonrpc_result(
        params_env.client.call_full("get_pool_tx_detail_info", [pending_h])
    )
    upper_h = "0x" + pending_h[2:].upper()
    mixed_h = "0x" + "".join(
        ch.upper() if idx % 2 == 0 else ch.lower()
        for idx, ch in enumerate(pending_h[2:])
    )
    for variant in (upper_h, mixed_h):
        got = assert_jsonrpc_result(
            params_env.client.call_full("get_pool_tx_detail_info", [variant])
        )
        assert got == baseline


# TEST-MAP: TPQ-IN-16
@pytest.mark.atomic_ids("TPQ-IN-16")
def test_tpq_in_16_detail_info_all_zero_lower_bound(params_env: ParamsEnv) -> None:
    """TPQ-IN-16: All-zero H256 returns all-zero `unknown` PoolTxDetailInfo."""
    detail = assert_jsonrpc_result(
        params_env.client.call_full("get_pool_tx_detail_info", [ZERO_H256])
    )
    _assert_unknown_detail_all_zero(detail)


# TEST-MAP: TPQ-IN-17
@pytest.mark.atomic_ids("TPQ-IN-17")
@pytest.mark.parametrize("ff_hash", [ALL_FF_LOWER, ALL_FF_UPPER])
def test_tpq_in_17_detail_info_all_ff_upper_bound(
    params_env: ParamsEnv, ff_hash: str
) -> None:
    """TPQ-IN-17: All-F upper bound H256 (lower/upper) returns all-zero `unknown`."""
    detail = assert_jsonrpc_result(
        params_env.client.call_full("get_pool_tx_detail_info", [ff_hash])
    )
    _assert_unknown_detail_all_zero(detail)


# TEST-MAP: TPQ-IN-18
@pytest.mark.atomic_ids("TPQ-IN-18")
@pytest.mark.parametrize("bad_hash", ["a" * 64, "0X" + "a" * 64, "0x", ""])
def test_tpq_in_18_detail_info_format_errors(
    params_env: ParamsEnv, bad_hash: str
) -> None:
    """TPQ-IN-18: Missing 0x / 0X / short string returns -32602 invalid format."""
    resp = params_env.client.call_full("get_pool_tx_detail_info", [bad_hash])
    assert_jsonrpc_error(resp, -32602, "invalid format")


# TEST-MAP: TPQ-IN-19
@pytest.mark.atomic_ids("TPQ-IN-19")
@pytest.mark.parametrize(
    "bad_hash",
    ["0x" + "a" * 62, "0x" + "a" * 63, "0x" + "a" * 65, "0x" + "a" * 66],
    ids=["len_62", "len_63", "len_65", "len_66"],
)
def test_tpq_in_19_detail_info_length_boundaries(
    params_env: ParamsEnv, bad_hash: str
) -> None:
    """TPQ-IN-19: H256 length 64+-1 / 64+-2 returns -32602 invalid length."""
    resp = params_env.client.call_full("get_pool_tx_detail_info", [bad_hash])
    assert_jsonrpc_error(resp, -32602, "invalid length")


# TEST-MAP: TPQ-IN-20
@pytest.mark.atomic_ids("TPQ-IN-20")
@pytest.mark.parametrize(
    "bad_hash",
    [
        "0x" + "a" * 63 + "g",
        "0x" + "a" * 31 + " " + "a" * 32,
        "0x" + "-" + "a" * 63,
        "0x" + "\u4e2d" + "a" * 63,
    ],
    ids=["trailing_g", "mid_space", "leading_dash", "non_ascii"],
)
def test_tpq_in_20_detail_info_invalid_chars(
    params_env: ParamsEnv, bad_hash: str
) -> None:
    """TPQ-IN-20: Non-hex characters inside `tx_hash` return -32602."""
    resp = params_env.client.call_full("get_pool_tx_detail_info", [bad_hash])
    assert_jsonrpc_error(resp, -32602)


# TEST-MAP: TPQ-IN-21
@pytest.mark.atomic_ids("TPQ-IN-21")
@pytest.mark.parametrize("bad_val", [None, 0, True, {}, []])
def test_tpq_in_21_detail_info_wrong_types(params_env: ParamsEnv, bad_val: Any) -> None:
    """TPQ-IN-21: Wrong JSON types for `tx_hash` return -32602 invalid type."""
    resp = params_env.client.call_full("get_pool_tx_detail_info", [bad_val])
    assert_jsonrpc_error(resp, -32602, "invalid type")


# TEST-MAP: TPQ-IN-22
@pytest.mark.atomic_ids("TPQ-IN-22")
@pytest.mark.parametrize(
    "bad_hash,expected_frag",
    [
        (" 0x" + "a" * 64, "invalid format"),
        ("0x" + "a" * 64 + " ", "invalid length 65"),
        ("0x" + "a" * 64 + "\n", "invalid length 65"),
        ("0x" + "a" * 10240, "invalid length 10240"),
    ],
    ids=["leading_space", "trailing_space", "trailing_newline", "oversized_10kb"],
)
def test_tpq_in_22_detail_info_whitespace_and_10kb_dos(
    params_env: ParamsEnv, bad_hash: str, expected_frag: str
) -> None:
    """TPQ-IN-22: Whitespace-padded and 10KB strings fail O(1) with -32602."""
    resp = params_env.client.call_full("get_pool_tx_detail_info", [bad_hash])
    assert_jsonrpc_error(resp, -32602, expected_frag)


# TEST-MAP: TPQ-ST-05
@pytest.mark.atomic_ids("TPQ-ST-05")
def test_tpq_st_05_batch_mixed_query_requests(params_env: ParamsEnv) -> None:
    """TPQ-ST-05: Mixed Batch across all 3 pool query RPCs returns independent results/errors."""
    pending_h = params_env.ensure_pending_tx()
    batch = [
        {"jsonrpc": "2.0", "id": 201, "method": "tx_pool_info", "params": []},
        {"jsonrpc": "2.0", "id": 202, "method": "get_raw_tx_pool", "params": [False]},
        {"jsonrpc": "2.0", "id": 203, "method": "get_raw_tx_pool", "params": [True]},
        {
            "jsonrpc": "2.0",
            "id": 204,
            "method": "get_pool_tx_detail_info",
            "params": [pending_h],
        },
        {"jsonrpc": "2.0", "id": 205, "method": "tx_pool_info", "params": [None]},
        {"jsonrpc": "2.0", "id": 206, "method": "get_raw_tx_pool", "params": ["true"]},
        {
            "jsonrpc": "2.0",
            "id": 207,
            "method": "get_pool_tx_detail_info",
            "params": ["0xbad"],
        },
    ]
    http_resp = params_env.client.call_raw(batch)
    assert http_resp.status_code == 200
    items = http_resp.json()
    assert isinstance(items, list) and len(items) == 7
    by_id = {item["id"]: item for item in items}
    assert_tx_pool_info_schema(assert_jsonrpc_result(by_id[201]))
    assert_raw_tx_pool_schema(assert_jsonrpc_result(by_id[202]), verbose=False)
    assert_raw_tx_pool_schema(assert_jsonrpc_result(by_id[203]), verbose=True)
    assert_pool_tx_detail_schema(assert_jsonrpc_result(by_id[204]))
    assert_jsonrpc_error(by_id[205], -32602, "No parameters were expected")
    assert_jsonrpc_error(by_id[206], -32602, "expected a boolean")
    assert_jsonrpc_error(by_id[207], -32602)


# TEST-MAP: TPQ-CFG-02
@pytest.mark.atomic_ids("TPQ-CFG-02")
def test_tpq_cfg_02_not_affected_by_deprecated_rpc_disabled(
    params_env: ParamsEnv,
) -> None:
    """TPQ-CFG-02: All 3 pool query RPCs succeed when `enable_deprecated_rpc = false`."""
    pending_h = params_env.ensure_pending_tx()
    assert_tx_pool_info_schema(
        assert_jsonrpc_result(params_env.client.call_full("tx_pool_info", []))
    )
    assert_raw_tx_pool_schema(
        assert_jsonrpc_result(params_env.client.call_full("get_raw_tx_pool", [False])),
        verbose=False,
    )
    assert_pool_tx_detail_schema(
        assert_jsonrpc_result(
            params_env.client.call_full("get_pool_tx_detail_info", [pending_h])
        )
    )


# ===========================================================================
# Part 4: TPO-* (24 atomic points: TPO-IN-01..22, TPO-ST-09, TPO-CFG-04)
# ===========================================================================


# TEST-MAP: TPO-IN-01
@pytest.mark.atomic_ids("TPO-IN-01")
def test_tpo_in_01_protocol_framing_and_http_get_405(params_env: ParamsEnv) -> None:
    """TPO-IN-01: Malformed JSON/UTF-8 -> -32700; scalar params -> -32600; GET -> 405."""
    for raw_body in (
        '{"jsonrpc":"2.0","id":1,"method":"test_tx_pool_accept",',
        '{"jsonrpc":"2.0","id":1,"method":"estimate_cycles",',
        b"\x80\xfe\xff",
    ):
        resp = params_env.client.call_raw(raw_body)
        assert resp.status_code == 200
        assert_jsonrpc_error(resp.json(), -32700, "Parse error")

    for method in (
        "test_tx_pool_accept",
        "estimate_cycles",
        "remove_transaction",
        "clear_tx_pool",
        "tx_pool_ready",
        "get_fee_rate_statistics",
        "send_test_transaction",
    ):
        # Real CKB 0.210.0 (`jsonrpc-core` Call::Invalid) returns -32600 Invalid request.
        assert_jsonrpc_error(
            params_env.client.call_full(method, "abc"), -32600, "Invalid request"
        )
        assert_jsonrpc_error(
            params_env.client.call_full(method, 123), -32600, "Invalid request"
        )

    assert params_env.client.call_raw(None, method="GET").status_code == 405


# TEST-MAP: TPO-IN-02
@pytest.mark.atomic_ids("TPO-IN-02")
def test_tpo_in_02_missing_required_param_and_params_map(
    params_env: ParamsEnv,
) -> None:
    """TPO-IN-02: Missing required arg & `Params::Map` across 4 required-param TPO RPCs."""
    tx_dict = params_env.build_valid_tx(slot=12)
    for method in VALIDATOR_METHODS:
        assert_jsonrpc_error(
            params_env.client.call_full(method, []),
            -32602,
            "Missing required parameter `tx`",
        )
        assert_jsonrpc_error(
            params_env.client.call_full(method, UNSET),
            -32602,
            "Missing required parameter `tx`",
        )
        assert_jsonrpc_error(
            params_env.client.call_full(method, {"tx": tx_dict}),
            -32602,
            "Invalid params: invalid type map, expect an array or null",
        )

    for method, map_obj in (
        ("estimate_cycles", {"tx": tx_dict}),
        ("remove_transaction", {"tx_hash": ZERO_H256}),
    ):
        assert_jsonrpc_error(params_env.client.call_full(method, []), -32602)
        assert_jsonrpc_error(params_env.client.call_full(method, UNSET), -32602)
        assert_jsonrpc_error(
            params_env.client.call_full(method, map_obj), -32602, "invalid type: map"
        )


# TEST-MAP: TPO-IN-03
@pytest.mark.atomic_ids("TPO-IN-03")
@pytest.mark.known_ckb_bug("FIND-12")
def test_tpo_in_03_extra_positional_arg_asymmetry(params_env: ParamsEnv) -> None:
    """TPO-IN-03 (FIND-12): Trailing-Option RPCs ignore extra arg; fixed-arity RPCs reject."""
    tx_dict = params_env.build_valid_tx(slot=12)
    tx_hash = calc_tx_hash(tx_dict)

    # (a) Trailing Option methods accept extra positional arg
    accept_res = assert_jsonrpc_result(
        params_env.client.call_full("test_tx_pool_accept", [tx_dict, None, "extra"])
    )
    assert "cycles" in accept_res and "fee" in accept_res

    for method in FEE_RATE_METHODS:
        stat_res = assert_jsonrpc_result(
            params_env.client.call_full(method, ["0x15", "extra"])
        )
        assert stat_res is not None and "mean" in stat_res and "median" in stat_res

    try:
        sent_h = assert_jsonrpc_result(
            params_env.client.call_full(
                "send_test_transaction", [tx_dict, None, "extra"]
            )
        )
        assert sent_h == tx_hash
    finally:
        params_env.wait_and_remove(tx_hash)

    # (b) Fixed-arity / zero-arg methods strictly reject extra positional arg (-32602)
    assert_jsonrpc_error(
        params_env.client.call_full("estimate_cycles", [tx_dict, "extra"]),
        -32602,
        "invalid length 2",
    )
    assert_jsonrpc_error(
        params_env.client.call_full("remove_transaction", [ZERO_H256, "extra"]),
        -32602,
        "invalid length 2",
    )
    assert_jsonrpc_error(
        params_env.client.call_full("clear_tx_pool", ["extra"]),
        -32602,
        "No parameters were expected",
    )
    assert_jsonrpc_error(
        params_env.client.call_full("tx_pool_ready", ["extra"]),
        -32602,
        "No parameters were expected",
    )


# TEST-MAP: TPO-IN-04
@pytest.mark.atomic_ids("TPO-IN-04")
def test_tpo_in_04_zero_arg_clear_and_ready_boundaries(params_env: ParamsEnv) -> None:
    """TPO-IN-04: `clear_tx_pool` & `tx_pool_ready` accept []/None/omitted, reject others."""
    try:
        for params in ([], UNSET, None):
            assert (
                assert_jsonrpc_result(
                    params_env.client.call_full("tx_pool_ready", params)
                )
                is True
            )
            assert (
                assert_jsonrpc_result(
                    params_env.client.call_full("clear_tx_pool", params)
                )
                is None
            )

        for method in ("tx_pool_ready", "clear_tx_pool"):
            for bad_params in ([None], [0], [True], {}):
                assert_jsonrpc_error(
                    params_env.client.call_full(method, bad_params),
                    -32602,
                    "No parameters were expected",
                )
    finally:
        params_env.ensure_pending_tx()


# TEST-MAP: TPO-IN-05
@pytest.mark.atomic_ids("TPO-IN-05")
def test_tpo_in_05_transaction_deny_unknown_fields(params_env: ParamsEnv) -> None:
    """TPO-IN-05: `Transaction` with `hash` or nested unknown fields returns -32602."""
    base_tx = params_env.build_valid_tx(slot=13)
    # Valid baseline accepted by estimate_cycles and test_tx_pool_accept
    assert "cycles" in assert_jsonrpc_result(
        params_env.client.call_full("estimate_cycles", [base_tx])
    )
    assert "fee" in assert_jsonrpc_result(
        params_env.client.call_full("test_tx_pool_accept", [base_tx])
    )

    for path in (
        "tx_hash",
        "tx_extra",
        "cell_dep",
        "out_point",
        "cell_input",
        "cell_output",
        "script",
    ):
        mutated = _mutate_nested_tx_unknown_field(base_tx, path)
        for method in TX_ARG_TPO_METHODS:
            assert_jsonrpc_error(
                params_env.client.call_full(method, [mutated]), -32602, "unknown field"
            )


# TEST-MAP: TPO-IN-06
@pytest.mark.atomic_ids("TPO-IN-06")
def test_tpo_in_06_transaction_missing_fields_and_wrong_types(
    params_env: ParamsEnv,
) -> None:
    """TPO-IN-06: Missing required `Transaction` fields and wrong JSON types -> -32602."""
    base_tx = params_env.build_valid_tx(slot=13)
    for method in TX_ARG_TPO_METHODS:
        for req_field in TX_REQUIRED_FIELDS:
            mutated = {k: v for k, v in base_tx.items() if k != req_field}
            assert_jsonrpc_error(
                params_env.client.call_full(method, [mutated]),
                -32602,
                f"missing field `{req_field}`",
            )
        for _, bad_tx in INVALID_STRUCT_TYPE_CASES:
            expected_frag = (
                "invalid length 0" if isinstance(bad_tx, list) else "invalid type"
            )
            assert_jsonrpc_error(
                params_env.client.call_full(method, [bad_tx]), -32602, expected_frag
            )


# TEST-MAP: TPO-IN-07
@pytest.mark.atomic_ids("TPO-IN-07")
def test_tpo_in_07_transaction_nested_common_type_boundaries(
    params_env: ParamsEnv,
) -> None:
    """TPO-IN-07: Nested Uint32/Uint64/H256/JsonBytes/Enum errors return -32602."""
    base_tx = params_env.build_valid_tx(slot=13)

    mutations: List[Dict[str, Any]] = []
    for bad_ver in ("0x00", 0, "0x100000000"):
        mutations.append({**deepcopy(base_tx), "version": bad_ver})
    for bad_since in ("0x00", 0, "0x10000000000000000"):
        tx_m = deepcopy(base_tx)
        tx_m["inputs"][0]["since"] = bad_since
        mutations.append(tx_m)
    for bad_cap in ("0x00", 0, "0x10000000000000000"):
        tx_m = deepcopy(base_tx)
        tx_m["outputs"][0]["capacity"] = bad_cap
        mutations.append(tx_m)
    for bad_hash in ("0x" + "a" * 63, "0x" + "a" * 65, "a" * 64):
        tx_m = deepcopy(base_tx)
        tx_m["header_deps"] = [bad_hash]
        mutations.append(tx_m)
    for bad_bytes in ("0x0", "0xabc", "abcd"):
        tx_m = deepcopy(base_tx)
        tx_m["outputs_data"] = [bad_bytes]
        mutations.append(tx_m)
    for bad_dep_type in ("Code", "unknown"):
        tx_m = deepcopy(base_tx)
        tx_m["cell_deps"][0]["dep_type"] = bad_dep_type
        mutations.append(tx_m)
    for bad_hash_type in ("DATA", "unknown"):
        tx_m = deepcopy(base_tx)
        tx_m["outputs"][0]["lock"]["hash_type"] = bad_hash_type
        mutations.append(tx_m)

    for method in TX_ARG_TPO_METHODS:
        for mutated in mutations:
            assert_jsonrpc_error(params_env.client.call_full(method, [mutated]), -32602)


# TEST-MAP: TPO-IN-08
@pytest.mark.atomic_ids("TPO-IN-08")
def test_tpo_in_08_semantic_malformed_tx_three_method_divergence(
    params_env: ParamsEnv,
) -> None:
    """TPO-IN-08: Empty/mismatch/cellbase-like/dup-input/version=1 diverge across 3 RPCs."""
    base_tx = params_env.build_valid_tx(slot=14)

    # (a) Empty inputs/outputs/outputs_data
    tx_empty = {**deepcopy(base_tx), "inputs": [], "outputs": [], "outputs_data": []}
    for method in VALIDATOR_METHODS:
        assert_jsonrpc_error(params_env.client.call_full(method, [tx_empty]), -302)
    assert assert_jsonrpc_result(
        params_env.client.call_full("estimate_cycles", [tx_empty])
    ) == {"cycles": "0x0"}

    # (b) outputs.len() != outputs_data.len() (re-signed so lock script passes in estimate_cycles)
    tx_mismatch = deepcopy(base_tx)
    tx_mismatch["outputs_data"].append("0x")
    tx_mismatch = sign_secp256k1_tx(
        tx_mismatch, [params_env.utxo(14)], ACCOUNT_PRIVATE_1
    )
    for method in VALIDATOR_METHODS:
        assert_jsonrpc_error(
            params_env.client.call_full(method, [tx_mismatch]),
            -302,
            "OutputsDataLengthMismatch",
        )
    est_mismatch = assert_jsonrpc_result(
        params_env.client.call_full("estimate_cycles", [tx_mismatch])
    )
    assert_wire_hex_uint(est_mismatch["cycles"], "estimate_cycles.cycles")

    # (c) cellbase-like (null outpoint + 1 witness)
    tx_cb = {
        **deepcopy(base_tx),
        "inputs": [
            {
                "previous_output": {"tx_hash": ZERO_H256, "index": "0xffffffff"},
                "since": "0x0",
            }
        ],
        "outputs": [],
        "outputs_data": [],
        "witnesses": ["0x"],
    }
    for method in VALIDATOR_METHODS:
        assert_jsonrpc_error(
            params_env.client.call_full(method, [tx_cb]), -1108, "cellbase like"
        )
    assert assert_jsonrpc_result(
        params_env.client.call_full("estimate_cycles", [tx_cb])
    ) == {"cycles": "0x0"}

    # (d) duplicate inputs in same tx -> -301 Dead on estimate_cycles & test_tx_pool_accept;
    #     duplicate cell_deps -> -302 DuplicateCellDeps on test_tx_pool_accept & send_test_tx
    tx_dup_in = deepcopy(base_tx)
    tx_dup_in["inputs"].append(deepcopy(tx_dup_in["inputs"][0]))
    assert_jsonrpc_error(
        params_env.client.call_full("estimate_cycles", [tx_dup_in]), -301, "Dead"
    )
    assert_jsonrpc_error(
        params_env.client.call_full("test_tx_pool_accept", [tx_dup_in]), -301, "Dead"
    )
    tx_dup_dep = deepcopy(base_tx)
    tx_dup_dep["cell_deps"].append(deepcopy(tx_dup_dep["cell_deps"][0]))
    for method in VALIDATOR_METHODS:
        assert_jsonrpc_error(
            params_env.client.call_full(method, [tx_dup_dep]), -302, "DuplicateCellDeps"
        )

    # (e) version = "0x1" (re-signed so lock script passes in estimate_cycles)
    tx_v1 = sign_secp256k1_tx(
        {**deepcopy(base_tx), "version": "0x1"},
        [params_env.utxo(14)],
        ACCOUNT_PRIVATE_1,
    )
    for method in VALIDATOR_METHODS:
        assert_jsonrpc_error(
            params_env.client.call_full(method, [tx_v1]), -302, "MismatchedVersion"
        )
    est_v1 = assert_jsonrpc_result(
        params_env.client.call_full("estimate_cycles", [tx_v1])
    )
    assert_wire_hex_uint(est_v1["cycles"], "estimate_cycles.cycles")


# TEST-MAP: TPO-IN-09
@pytest.mark.atomic_ids("TPO-IN-09")
def test_tpo_in_09_outputs_validator_default_and_passthrough(
    params_env: ParamsEnv,
) -> None:
    """TPO-IN-09: Omitted, `null`, and `"passthrough"` accept custom lock on both RPCs."""
    custom_out = OutputSpec(
        capacity=params_env.utxo(15).capacity - 5_000,
        lock={"code_hash": CUSTOM_CODE_HASH, "hash_type": "data", "args": "0x09"},
    )
    tx_dict = params_env.build_valid_tx(slot=15, outputs=[custom_out])
    tx_hash = calc_tx_hash(tx_dict)

    for params in ([tx_dict], [tx_dict, None], [tx_dict, "passthrough"]):
        res = assert_jsonrpc_result(
            params_env.client.call_full("test_tx_pool_accept", params)
        )
        assert "cycles" in res and "fee" in res

    for params in ([tx_dict], [tx_dict, None], [tx_dict, "passthrough"]):
        try:
            got = assert_jsonrpc_result(
                params_env.client.call_full("send_test_transaction", params)
            )
            assert got == tx_hash
        finally:
            params_env.wait_and_remove(tx_hash)


# TEST-MAP: TPO-IN-10
@pytest.mark.atomic_ids("TPO-IN-10")
def test_tpo_in_10_well_known_scripts_only_matrix(params_env: ParamsEnv) -> None:
    """TPO-IN-10: `well_known_scripts_only` valid & invalid matrices on accept & test-send."""
    for label, tx_dict in _build_well_known_valid_txs(params_env, slot=16):
        res = assert_jsonrpc_result(
            params_env.client.call_full(
                "test_tx_pool_accept", [tx_dict, "well_known_scripts_only"]
            )
        )
        assert "cycles" in res and "fee" in res, f"{label}: {res}"

        tx_hash = calc_tx_hash(tx_dict)
        try:
            got = assert_jsonrpc_result(
                params_env.client.call_full(
                    "send_test_transaction", [tx_dict, "well_known_scripts_only"]
                )
            )
            assert got == tx_hash, f"{label} send_test_transaction mismatch"
        finally:
            params_env.wait_and_remove(tx_hash)

    for label, tx_dict, expected_data in _build_well_known_invalid_txs(
        params_env, slot=16
    ):
        tx_hash = calc_tx_hash(tx_dict)
        for method in VALIDATOR_METHODS:
            resp = params_env.client.call_full(
                method, [tx_dict, "well_known_scripts_only"]
            )
            assert_jsonrpc_error(resp, -1102, expected_data)
            _assert_not_in_recent_reject(params_env.client, tx_hash)
            assert label


# TEST-MAP: TPO-IN-11
@pytest.mark.atomic_ids("TPO-IN-11")
def test_tpo_in_11_outputs_validator_invalid_enum_and_types(
    params_env: ParamsEnv,
) -> None:
    """TPO-IN-11: Invalid `outputs_validator` values return -32602 on both RPCs."""
    tx_dict = params_env.build_valid_tx(slot=16)
    bad_vals = [
        val
        for _, val in INVALID_ENUM_CASES(
            ["passthrough", "well_known_scripts_only"], include_none=False
        )
    ] + ["default", "other"]
    for method in VALIDATOR_METHODS:
        for bad_val in bad_vals:
            resp = params_env.client.call_full(method, [tx_dict, bad_val])
            assert_jsonrpc_error(resp, -32602, "outputs_validator")


# TEST-MAP: TPO-IN-12
@pytest.mark.atomic_ids("TPO-IN-12")
def test_tpo_in_12_fee_rate_target_defaults_and_alias_equivalence(
    params_env: ParamsEnv,
) -> None:
    """TPO-IN-12: `[]`, omitted, and `[null]` equal `["0x15"]` across both aliases."""
    expected = assert_jsonrpc_result(
        params_env.client.call_full("get_fee_rate_statistics", ["0x15"])
    )
    assert expected is not None and set(expected.keys()) == {"mean", "median"}
    for method in FEE_RATE_METHODS:
        for params in ([], UNSET, [None], ["0x15"]):
            got = assert_jsonrpc_result(params_env.client.call_full(method, params))
            assert got == expected


# TEST-MAP: TPO-IN-13
@pytest.mark.atomic_ids("TPO-IN-13")
def test_tpo_in_13_fee_rate_target_lower_bound_and_even_to_odd(
    params_env: ParamsEnv,
) -> None:
    """TPO-IN-13: Even `target` rounds up to odd with strict window boundary diffs."""
    for method in FEE_RATE_METHODS:
        res_0 = assert_jsonrpc_result(params_env.client.call_full(method, ["0x0"]))
        res_1 = assert_jsonrpc_result(params_env.client.call_full(method, ["0x1"]))
        res_2 = assert_jsonrpc_result(params_env.client.call_full(method, ["0x2"]))
        res_3 = assert_jsonrpc_result(params_env.client.call_full(method, ["0x3"]))
        res_19 = assert_jsonrpc_result(params_env.client.call_full(method, ["0x13"]))
        res_20 = assert_jsonrpc_result(params_env.client.call_full(method, ["0x14"]))
        res_21 = assert_jsonrpc_result(params_env.client.call_full(method, ["0x15"]))

        # Exact ladder at H (10k), H-2 (100k), H-20 (500k) proves:
        # 0==1 != 2==3 == 19 != 20==21
        assert res_0 == res_1 and res_0 is not None
        assert res_1 != res_2 and res_2 == res_3
        assert res_19 == res_3
        assert res_19 != res_20 and res_20 == res_21

    for target in (1, 3, 19, 21):
        assert assert_fee_rate_statistics_consistent(params_env.client, target=target)


# TEST-MAP: TPO-IN-14
@pytest.mark.atomic_ids("TPO-IN-14")
def test_tpo_in_14_fee_rate_target_upper_bound_and_101_clamp(
    params_env: ParamsEnv,
) -> None:
    """TPO-IN-14: Targets 100..u64::MAX clamp to 101, differ from 21/99, exclude H-101."""
    upper_targets = [
        "0x64",
        "0x65",
        "0x66",
        "0xfffffffffffffffe",
        "0xffffffffffffffff",
    ]
    for method in FEE_RATE_METHODS:
        res_21 = assert_jsonrpc_result(params_env.client.call_full(method, ["0x15"]))
        res_99 = assert_jsonrpc_result(params_env.client.call_full(method, ["0x63"]))
        results = [
            assert_jsonrpc_result(params_env.client.call_full(method, [target]))
            for target in upper_targets
        ]
        assert results[0] is not None
        assert results[0] != res_21
        assert results[0] != res_99
        for res in results[1:]:
            assert res == results[0]

    # Independent oracle confirms H-100 (2M) is included and H-101 (5M) is excluded.
    assert assert_fee_rate_statistics_consistent(params_env.client, target=101)


# TEST-MAP: TPO-IN-15
@pytest.mark.atomic_ids("TPO-IN-15")
def test_tpo_in_15_fee_rate_target_u64_overflow(params_env: ParamsEnv) -> None:
    """TPO-IN-15: `target = u64::MAX + 1` returns -32602 overflow on both aliases."""
    for method in FEE_RATE_METHODS:
        resp = params_env.client.call_full(method, ["0x10000000000000000"])
        assert_jsonrpc_error(resp, -32602, "number too large to fit in target type")


# TEST-MAP: TPO-IN-16
@pytest.mark.atomic_ids("TPO-IN-16")
def test_tpo_in_16_fee_rate_target_invalid_uint64_encoding(
    params_env: ParamsEnv,
) -> None:
    """TPO-IN-16: Invalid Uint64 encodings and wrong JSON types return -32602 on both aliases."""
    bad_targets = [val for _, val in INVALID_UINT64_CASES] + ["0x015", "21", "0X15", -1]
    for method in FEE_RATE_METHODS:
        for bad_val in bad_targets:
            resp = params_env.client.call_full(method, [bad_val])
            assert_jsonrpc_error(resp, -32602)


# TEST-MAP: TPO-IN-17
@pytest.mark.atomic_ids("TPO-IN-17")
@pytest.mark.known_ckb_bug("FIND-12")
def test_tpo_in_17_fee_rate_target_rust_plus_sign(params_env: ParamsEnv) -> None:
    """TPO-IN-17 (FIND-12): Rust `from_str_radix` accepts `"0x+1"` & `"0x+15"` as 1 & 21."""
    for method in FEE_RATE_METHODS:
        assert assert_jsonrpc_result(
            params_env.client.call_full(method, ["0x+1"])
        ) == assert_jsonrpc_result(params_env.client.call_full(method, ["0x1"]))
        assert assert_jsonrpc_result(
            params_env.client.call_full(method, ["0x+15"])
        ) == assert_jsonrpc_result(params_env.client.call_full(method, ["0x15"]))


# TEST-MAP: TPO-IN-18
@pytest.mark.atomic_ids("TPO-IN-18")
def test_tpo_in_18_remove_transaction_valid_case_and_extremes(
    params_env: ParamsEnv,
) -> None:
    """TPO-IN-18: Lower/upper/mixed case remove pending tx -> True; 0x00/0xff -> False."""
    # (a) Lowercase removal
    tx_a = params_env.build_valid_tx(slot=17)
    h_a = assert_jsonrpc_result(
        params_env.client.call_full("send_transaction", [tx_a, "passthrough"])
    )
    assert (
        assert_jsonrpc_result(params_env.client.call_full("remove_transaction", [h_a]))
        is True
    )

    # (b) Uppercase & mixed-case removal
    tx_b = params_env.build_valid_tx(slot=17)
    h_b = assert_jsonrpc_result(
        params_env.client.call_full("send_transaction", [tx_b, "passthrough"])
    )
    assert (
        assert_jsonrpc_result(
            params_env.client.call_full("remove_transaction", ["0x" + h_b[2:].upper()])
        )
        is True
    )

    tx_c = params_env.build_valid_tx(slot=17)
    h_c = assert_jsonrpc_result(
        params_env.client.call_full("send_transaction", [tx_c, "passthrough"])
    )
    mixed_c = "0x" + "".join(
        ch.upper() if idx % 2 == 0 else ch.lower() for idx, ch in enumerate(h_c[2:])
    )
    assert (
        assert_jsonrpc_result(
            params_env.client.call_full("remove_transaction", [mixed_c])
        )
        is True
    )

    # (c) All-zero and all-F extremes -> False
    for extreme_hash in (ZERO_H256, ALL_FF_LOWER, ALL_FF_UPPER):
        assert (
            assert_jsonrpc_result(
                params_env.client.call_full("remove_transaction", [extreme_hash])
            )
            is False
        )


# TEST-MAP: TPO-IN-19
@pytest.mark.atomic_ids("TPO-IN-19")
@pytest.mark.parametrize(
    "bad_hash",
    [
        "a" * 64,
        "0X" + "a" * 64,
        "0x",
        "",
        "0x" + "a" * 62,
        "0x" + "a" * 63,
        "0x" + "a" * 65,
        "0x" + "a" * 66,
    ],
    ids=[
        "missing_prefix",
        "upper_prefix",
        "prefix_only",
        "empty",
        "len_62",
        "len_63",
        "len_65",
        "len_66",
    ],
)
def test_tpo_in_19_remove_transaction_prefix_and_length_errors(
    params_env: ParamsEnv, bad_hash: str
) -> None:
    """TPO-IN-19: `remove_transaction` rejects H256 prefix & 64+-1/2 length errors (-32602)."""
    resp = params_env.client.call_full("remove_transaction", [bad_hash])
    assert_jsonrpc_error(resp, -32602)


# TEST-MAP: TPO-IN-20
@pytest.mark.atomic_ids("TPO-IN-20")
@pytest.mark.parametrize(
    "case_id,bad_val",
    [
        ("trailing_g", "0x" + "a" * 63 + "g"),
        ("inner_space", "0x" + "a" * 31 + " " + "a" * 32),
        ("inner_minus", "0x" + "-" + "a" * 63),
        ("non_ascii", "0x" + "\u4e2d" + "a" * 63),
        ("null", None),
        ("int", 0),
        ("bool", True),
        ("dict", {}),
        ("list", []),
        ("leading_space", " 0x" + "a" * 64),
        ("trailing_space", "0x" + "a" * 64 + " "),
        ("trailing_newline", "0x" + "a" * 64 + "\n"),
        ("oversized_10kb", "0x" + "a" * 10240),
    ],
    ids=[
        "trailing_g",
        "inner_space",
        "inner_minus",
        "non_ascii",
        "null",
        "int",
        "bool",
        "dict",
        "list",
        "leading_space",
        "trailing_space",
        "trailing_newline",
        "oversized_10kb",
    ],
)
def test_tpo_in_20_remove_transaction_chars_types_whitespace_dos(
    params_env: ParamsEnv, case_id: str, bad_val: Any
) -> None:
    """TPO-IN-20: `remove_transaction` rejects bad chars, types, whitespace, 10KB string."""
    resp = params_env.client.call_full("remove_transaction", [bad_val])
    assert_jsonrpc_error(resp, -32602)
    assert case_id


# TEST-MAP: TPO-IN-21
@pytest.mark.atomic_ids("TPO-IN-21")
def test_tpo_in_21_pipeline_validation_priority(params_env: ParamsEnv) -> None:
    """1. 分别组合低费率或超限大小与非标准锁，先验证输出校验，再放行到大小检查。
    2. 破坏池中交易的见证，核对重复检查优先。
    """
    # 1. 分别组合低费率或超限大小与非标准锁，先验证输出校验，再放行到大小检查。
    custom_out = OutputSpec(
        capacity=params_env.utxo(18).capacity - 600_000,
        lock={"code_hash": CUSTOM_CODE_HASH, "hash_type": "data", "args": "0x"},
    )
    oversize_tx = build_sized_tx(
        TxBuildParams(
            inputs=[params_env.utxo(18)],
            fee=600_000,
            outputs=[custom_out],
            cell_deps=[params_env.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
            validate_capacity=False,
        ),
        target_size_in_block=TX_SIZE_LIMIT + 1,
        pad_via="outputs_data",
    )
    low_fee = params_env.build_valid_tx(
        slot=18,
        fee=1,
        outputs=[
            OutputSpec(capacity=params_env.utxo(18).capacity - 1, lock=custom_out.lock)
        ],
    )
    for method in VALIDATOR_METHODS:
        assert_jsonrpc_error(
            params_env.client.call_full(method, [low_fee, "well_known_scripts_only"]),
            -1102,
            "NotWellKnownLockScript",
        )
        assert_jsonrpc_error(
            params_env.client.call_full(
                method, [oversize_tx, "well_known_scripts_only"]
            ),
            -1102,
            "NotWellKnownLockScript",
        )
        # Same oversize tx under passthrough hits -1110 (size limit before resolve/fee)
        assert_jsonrpc_error(
            params_env.client.call_full(method, [oversize_tx, "passthrough"]),
            -1110,
            "512000",
        )

    assert_jsonrpc_error(
        params_env.client.call_full("test_tx_pool_accept", [low_fee, "passthrough"]),
        -1104,
        "LowFeeRate",
    )

    # 2. 破坏池中交易的见证，核对重复检查优先。
    params_env.ensure_pending_tx()
    dup_bad_sig = deepcopy(params_env.pending_tx)
    dup_bad_sig["witnesses"] = ["0x00"]
    assert_jsonrpc_error(
        params_env.client.call_full(
            "test_tx_pool_accept", [dup_bad_sig, "passthrough"]
        ),
        -1107,
        "already exists",
    )


# TEST-MAP: TPO-IN-22
@pytest.mark.atomic_ids("TPO-IN-22")
def test_tpo_in_22_multi_arg_deserialization_order(params_env: ParamsEnv) -> None:
    """TPO-IN-22: Left-to-right arg parse (`tx` before `validator`, serde before fee)."""
    low_fee_tx = params_env.build_valid_tx(slot=18, fee=1)
    for method in VALIDATOR_METHODS:
        assert_jsonrpc_error(
            params_env.client.call_full(method, ["bad_tx", "bad_validator"]),
            -32602,
            "`tx`",
        )
        assert_jsonrpc_error(
            params_env.client.call_full(method, [low_fee_tx, "bad_validator"]),
            -32602,
            "`outputs_validator`",
        )


# TEST-MAP: TPO-ST-09
@pytest.mark.atomic_ids("TPO-ST-09")
def test_tpo_st_09_batch_mixed_ops_and_estimation(params_env: ParamsEnv) -> None:
    """TPO-ST-09: Mixed Batch across TPO methods returns matching IDs & independent errors."""
    tx_dict = params_env.build_valid_tx(slot=19)
    batch = [
        {"jsonrpc": "2.0", "id": 301, "method": "tx_pool_ready", "params": []},
        {
            "jsonrpc": "2.0",
            "id": 302,
            "method": "get_fee_rate_statistics",
            "params": [],
        },
        {
            "jsonrpc": "2.0",
            "id": 303,
            "method": "get_fee_rate_statics",
            "params": ["0x1"],
        },
        {"jsonrpc": "2.0", "id": 304, "method": "estimate_cycles", "params": [tx_dict]},
        {
            "jsonrpc": "2.0",
            "id": 305,
            "method": "test_tx_pool_accept",
            "params": [tx_dict],
        },
        {
            "jsonrpc": "2.0",
            "id": 306,
            "method": "remove_transaction",
            "params": ["0xbad"],
        },
        {
            "jsonrpc": "2.0",
            "id": 307,
            "method": "get_fee_rate_statistics",
            "params": ["0x00"],
        },
    ]
    http_resp = params_env.client.call_raw(batch)
    assert http_resp.status_code == 200
    items = http_resp.json()
    assert isinstance(items, list) and len(items) == 7
    by_id = {item["id"]: item for item in items}
    assert assert_jsonrpc_result(by_id[301]) is True
    assert "mean" in assert_jsonrpc_result(by_id[302])
    assert "median" in assert_jsonrpc_result(by_id[303])
    assert "cycles" in assert_jsonrpc_result(by_id[304])
    assert "fee" in assert_jsonrpc_result(by_id[305])
    assert_jsonrpc_error(by_id[306], -32602)
    assert_jsonrpc_error(by_id[307], -32602, "with redundant leading zeros")


# TEST-MAP: TPO-CFG-04
@pytest.mark.atomic_ids("TPO-CFG-04")
@pytest.mark.known_ckb_bug("FIND-11")
def test_tpo_cfg_04_deprecated_statics_not_disabled(params_env: ParamsEnv) -> None:
    """TPO-CFG-04 (FIND-11): `get_fee_rate_statics` still works with enable_deprecated_rpc=false."""
    resp_statics = params_env.client.call_full("get_fee_rate_statics", [])
    resp_statistics = params_env.client.call_full("get_fee_rate_statistics", [])
    assert "error" not in resp_statics and "result" in resp_statics
    assert "error" not in resp_statistics and "result" in resp_statistics
    statics = assert_jsonrpc_result(resp_statics)
    statistics = assert_jsonrpc_result(resp_statistics)
    assert statics is not None and set(statics.keys()) == {"mean", "median"}
    assert statics == statistics
