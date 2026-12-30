# pylint: disable=too-many-lines
"""Domain 1 (FG-CHAIN-01) full parameterized protocol, macro-asymmetry & batch suite.

Covers the exact 101 atomic test points assigned to `FG-CHAIN-01` (`1.B.1`) in
`docs/test-design/domains/chain.md`:
- `CBH-*` (26): `CBH-IN-01`..`CBH-IN-24`, `CBH-ST-08`, `CBH-CFG-02`
- `CPD-*` (32): `CPD-IN-01`..`CPD-IN-30`, `CPD-ST-07`, `CPD-CFG-03`
- `CES-*` (25): `CES-IN-01`..`CES-IN-23`, `CES-ST-05`, `CES-CFG-03`
- `CMM-*` (18): `CMM-IN-01`..`CMM-IN-11`, `CMM-IN-18`..`CMM-IN-23`, `CMM-ST-11`

All 101 points are L0 Smoke and share the single module-scoped lightweight
`chain_golden_node` fixture (zero extra node restarts, zero panic/crash probes).
Known CKB upstream quirks (`FIND-CH-05`, `FIND-CH-11`, `FIND-CH-13`, `FIND-CH-15`)
are explicitly tagged with `@pytest.mark.known_ckb_bug(...)`.
"""

from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

import pytest

from framework.boundary_cases import (
    INVALID_BOOL_CASES,
    INVALID_H256_CASES,
    INVALID_UINT32_CASES,
    INVALID_UINT64_CASES,
)
from framework.chain_asserter import (
    HEADER_MOLECULE_BYTES,
    assert_block_filter_schema,
    assert_block_template_schema,
    assert_block_view_schema,
    assert_block_with_cycles_schema,
    assert_blockchain_info_schema,
    assert_consensus_schema,
    assert_deployments_info_schema,
    assert_economic_state_schema,
    assert_epoch_view_schema,
    assert_header_view_schema,
    assert_live_cell_schema,
    assert_transaction_proof_schema,
    assert_tx_and_witness_proof_schema,
    assert_wire_h256,
    assert_wire_hex_bytes,
    assert_wire_hex_uint,
)
from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.chain_builder import (
    InputCell,
    OutputSpec,
    PureBlockBuildOptions,
    SideChainBlockOptions,
    TxBuildParams,
    ZERO_H256,
    build_block_from_template_pure,
    build_side_chain_block,
    build_transfer_tx,
    calc_tx_hash,
    calc_witness_hash,
    mine_block_pure,
    pack_epoch_number_with_fraction,
    proposal_short_id,
    unpack_epoch_number_with_fraction,
    wait_tx_pool_synced,
    wait_until,
)
from framework.light_fixture import assert_jsonrpc_error, assert_jsonrpc_result
from framework.rpc import RPCClient, UNSET
from framework.test_node import CkbNode
from test_cases.chain_v2.conftest import ChainGoldenState

pytestmark = [pytest.mark.l0_smoke, pytest.mark.domain_chain]

ALL_FF_LOWER = "0x" + "f" * 64
ALL_FF_UPPER = "0x" + "F" * 64
UNKNOWN_H256 = "0x" + "5a" * 32

CBH_HASH_METHODS = ("get_block", "get_header", "get_fork_block", "get_block_filter")
CBH_NUMBER_METHODS = ("get_block_by_number", "get_header_by_number", "get_block_hash")
CBH_ALL_9_METHODS = (
    "get_block",
    "get_block_by_number",
    "get_header",
    "get_header_by_number",
    "get_tip_header",
    "get_tip_block_number",
    "get_block_hash",
    "get_fork_block",
    "get_block_filter",
)

CPD_GET_PROOF_METHODS = ("get_transaction_proof", "get_transaction_and_witness_proof")
CES_ZERO_PARAM_METHODS = (
    "get_current_epoch",
    "get_consensus",
    "get_blockchain_info",
    "get_deployments_info",
)
CMM_REQUIRED_PARAM_METHODS = (
    "submit_block",
    "generate_epochs",
    "generate_block_with_template",
    "truncate",
    "process_block_without_verify",
    "calculate_dao_field",
)

HEADER_REQUIRED_FIELDS = (
    "version",
    "compact_target",
    "timestamp",
    "number",
    "epoch",
    "parent_hash",
    "transactions_root",
    "proposals_hash",
    "extra_hash",
    "dao",
    "nonce",
)

BLOCK_TEMPLATE_REQUIRED_FIELDS = (
    "version",
    "compact_target",
    "current_time",
    "number",
    "epoch",
    "parent_hash",
    "cycles_limit",
    "bytes_limit",
    "uncles_count_limit",
    "uncles",
    "transactions",
    "proposals",
    "cellbase",
    "work_id",
    "dao",
)

PROPOSAL_SHORT_ID_INVALID_CASES: List[Tuple[str, Any]] = [
    ("len_18", "0x" + "a" * 18),
    ("len_19", "0x" + "a" * 19),
    ("len_21", "0x" + "a" * 21),
    ("len_22", "0x" + "a" * 22),
    ("missing_0x", "a" * 20),
    ("non_hex", "0x" + "g" * 20),
    ("wrong_type_int", 123),
]


@dataclass
class ChainParamsEnv:  # pylint: disable=too-many-instance-attributes
    """Shared lightweight single-node fixture bundle for all 101 FG-CHAIN-01 points."""

    client: RPCClient
    ckb_dir: str
    golden: ChainGoldenState
    genesis_hash: str
    finalized_block_hash: str
    small_block_raw: Dict[str, Any]
    small_block_hash: str
    multi_tx_block_hash: str
    multi_tx_block_number: int
    multi_tx_hashes: Tuple[str, ...]
    inv_pair_tx_hashes: Tuple[str, str]
    withdrawing_out_point: Dict[str, str]
    fork_block_hash: str
    sidechain_tx_hash: str
    proposed_tx_hash: str
    pending_tx_hash: str
    rejected_tx_hash: str
    valid_tx_proof: Dict[str, Any]
    valid_tx_w_proof: Dict[str, Any]
    valid_multi_tx_proof: Dict[str, Any]
    valid_multi_tx_w_proof: Dict[str, Any]
    template_with_pool_and_uncle: Dict[str, Any]


@dataclass(frozen=True)
class _MultiTxSeed:
    block_hash: str
    block_number: int
    tx_hashes: Tuple[str, ...]
    inv_pair: Tuple[str, str]
    withdraw_op: Dict[str, str]


@dataclass(frozen=True)
class _PoolSidechainSeed:
    fork_hash: str
    sidechain_tx_hash: str
    proposed_hash: str
    pending_hash: str
    rejected_hash: str


def _mix_hex_case(hex_str: str) -> str:
    """Return a deterministic mixed-case variant of a 0x-prefixed hex string."""
    body = hex_str[2:]
    mixed = "".join(
        ch.upper() if idx % 2 == 0 else ch.lower() for idx, ch in enumerate(body)
    )
    return "0x" + mixed


def _strip_block_hashes(block_view: Dict[str, Any]) -> Dict[str, Any]:
    """Strip computed `hash` keys from a `BlockView` to obtain a valid `Block` payload."""
    clean = deepcopy(block_view)
    clean["header"].pop("hash", None)
    for tx_obj in clean["transactions"]:
        tx_obj.pop("hash", None)
    for uncle in clean["uncles"]:
        uncle["header"].pop("hash", None)
    return clean


def _build_inverted_order_pair(
    cell_a: InputCell,
    cell_b: InputCell,
    secp_dep_group: Dict[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Build two signed txs with `tx_hash(A) < tx_hash(B)` and `wit_hash(A) > wit_hash(B)`."""
    tx_one = build_transfer_tx(
        TxBuildParams(
            inputs=[cell_a],
            fee=5_000,
            cell_deps=[secp_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx_two = build_transfer_tx(
        TxBuildParams(
            inputs=[cell_b],
            fee=6_000,
            cell_deps=[secp_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    if calc_tx_hash(tx_one) < calc_tx_hash(tx_two):
        high_tx, low_cell, low_fee = tx_two, cell_a, 5_000
    else:
        high_tx, low_cell, low_fee = tx_one, cell_b, 6_000

    high_wit = calc_witness_hash(high_tx)
    for salt in range(64):
        extra_wit = "0x" + f"{salt:04x}"
        cand = build_transfer_tx(
            TxBuildParams(
                inputs=[low_cell],
                fee=low_fee,
                witnesses=["0x", extra_wit],
                cell_deps=[secp_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )
        if (
            calc_tx_hash(cand) < calc_tx_hash(high_tx)
            and calc_witness_hash(cand) > high_wit
        ):
            return cand, high_tx
    raise RuntimeError(
        "Failed to find inverted tx_hash/witness_hash pair within 64 attempts"
    )


def _seed_multi_tx_block(client: RPCClient, golden: ChainGoldenState) -> _MultiTxSeed:
    """Commit 3 signed txs (including an inverted tx_hash/witness_hash pair) in one block."""
    secp_dep = golden.dev_ctx.secp256k1_dep_group
    tx_a, tx_b = _build_inverted_order_pair(
        golden.wallet_cells[0], golden.wallet_cells[1], secp_dep
    )
    tx_c = build_transfer_tx(
        TxBuildParams(
            inputs=[golden.wallet_cells[2]],
            fee=7_000,
            outputs=[
                OutputSpec(
                    capacity=golden.wallet_cells[2].capacity - 7_000,
                    lock=golden.wallet_cells[2].lock,
                    data="0xdeadbeef",
                )
            ],
            cell_deps=[secp_dep],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    txs = [tx_a, tx_b, tx_c]
    pids = [proposal_short_id(calc_tx_hash(tx)) for tx in txs]
    mine_block_pure(
        client,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=pids,
        ),
    )
    mine_block_pure(client, PureBlockBuildOptions(False, False, False))
    block_hash = mine_block_pure(
        client,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_transactions=txs,
        ),
    )
    block = client.get_block(block_hash)
    return _MultiTxSeed(
        block_hash=block_hash,
        block_number=int(block["header"]["number"], 16),
        tx_hashes=tuple(tx["hash"] for tx in block["transactions"]),
        inv_pair=(calc_tx_hash(tx_a), calc_tx_hash(tx_b)),
        withdraw_op={"tx_hash": calc_tx_hash(tx_c), "index": "0x0"},
    )


def _seed_rejected_tx(
    client: RPCClient, cell: InputCell, secp_dep: Dict[str, Any]
) -> str:
    """Submit a signature-tampered tx so it enters `recent_reject` without spending `cell`."""
    bad_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[cell],
            fee=5_000,
            cell_deps=[secp_dep],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    bad_wit = bytearray(bytes.fromhex(bad_tx["witnesses"][0][2:]))
    bad_wit[-1] ^= 0xFF
    bad_tx["witnesses"][0] = "0x" + bad_wit.hex()
    rejected_hash = calc_tx_hash(bad_tx)
    rej_resp = client.call_full("send_transaction", [bad_tx, "passthrough"])
    assert "error" in rej_resp, f"Expected bad signature rejection, got: {rej_resp!r}"
    wait_until(
        lambda: client.get_transaction(rejected_hash, "0x1", False)["tx_status"][
            "status"
        ]
        == "rejected",
        timeout=5.0,
        interval=0.05,
        desc="rejected_tx recorded in recent_reject",
    )
    return rejected_hash


def _seed_sidechain_block(
    client: RPCClient, cell: InputCell, secp_dep: Dict[str, Any]
) -> Tuple[str, str]:
    """Submit a competing side-chain block containing a unique tx on the single node."""
    sidechain_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[cell],
            fee=8_000,
            cell_deps=[secp_dep],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    sidechain_tx_hash = calc_tx_hash(sidechain_tx)
    parent_hash = client.get_block_hash(hex(client.get_tip_block_number() - 1))
    fork_block = build_side_chain_block(
        client,
        parent_hash,
        SideChainBlockOptions(
            nonce="0x7777",
            extra_transactions=[sidechain_tx],
            extra_proposals=[proposal_short_id(sidechain_tx_hash)],
        ),
    )
    fork_hash = assert_jsonrpc_result(
        client.call_full("submit_block", ["0x0", fork_block])
    )
    assert client.get_fork_block(fork_hash, "0x2") is not None
    assert client.get_block(fork_hash) is None
    return fork_hash, sidechain_tx_hash


def _seed_pool_and_sidechain(
    client: RPCClient, golden: ChainGoldenState
) -> _PoolSidechainSeed:
    """Seed proposed/pending/rejected pool txs plus a real side-chain block."""
    secp_dep = golden.dev_ctx.secp256k1_dep_group
    proposed_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[golden.wallet_cells[3]],
            fee=5_000,
            cell_deps=[secp_dep],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    proposed_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [proposed_tx, "passthrough"])
    )
    mine_block_pure(
        client,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[proposal_short_id(proposed_hash)],
        ),
    )
    mine_block_pure(client, PureBlockBuildOptions(False, False, False))
    wait_until(
        lambda: client.get_transaction(proposed_hash, "0x1", False)["tx_status"][
            "status"
        ]
        == "proposed",
        timeout=10.0,
        interval=0.05,
        desc="proposed_tx reaches proposed state",
    )

    pending_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[golden.wallet_cells[4]],
            fee=5_000,
            cell_deps=[secp_dep],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    pending_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [pending_tx, "passthrough"])
    )
    rejected_hash = _seed_rejected_tx(client, golden.wallet_cells[5], secp_dep)
    fork_hash, sidechain_tx_hash = _seed_sidechain_block(
        client, golden.wallet_cells[5], secp_dep
    )

    wait_until(
        lambda: (
            len(client.get_block_template()["transactions"]) >= 1
            and len(client.get_block_template()["proposals"]) >= 1
            and len(client.get_block_template()["uncles"]) >= 1
        ),
        timeout=10.0,
        interval=0.05,
        desc="block_template seeded with transactions, proposals, and candidate uncle",
    )
    return _PoolSidechainSeed(
        fork_hash=fork_hash,
        sidechain_tx_hash=sidechain_tx_hash,
        proposed_hash=proposed_hash,
        pending_hash=pending_hash,
        rejected_hash=rejected_hash,
    )


@pytest.fixture(scope="module", name="params_env")
def fixture_params_env(
    chain_golden_node: CkbNode,
    chain_golden_state: ChainGoldenState,
) -> ChainParamsEnv:
    """Seed one multi-tx block, pool states, and a side-chain block on `chain_golden_node`."""
    client = chain_golden_node.getClient()
    genesis_hash = client.get_block_hash("0x0")
    small_block_view = client.get_block_by_number("0x1")
    small_block_hash = small_block_view["header"]["hash"]

    multi_seed = _seed_multi_tx_block(client, chain_golden_state)
    pool_seed = _seed_pool_and_sidechain(client, chain_golden_state)

    wait_until(
        lambda: client.get_block_filter(client.get_tip_header()["hash"]) is not None,
        timeout=10.0,
        interval=0.05,
        desc="block filter catchup after params_env seeding",
    )

    single_tx = [multi_seed.tx_hashes[1]]
    inv_list = list(multi_seed.inv_pair)
    return ChainParamsEnv(
        client=client,
        ckb_dir=chain_golden_node.ckb_dir,
        golden=chain_golden_state,
        genesis_hash=genesis_hash,
        finalized_block_hash=small_block_hash,
        small_block_raw=_strip_block_hashes(small_block_view),
        small_block_hash=small_block_hash,
        multi_tx_block_hash=multi_seed.block_hash,
        multi_tx_block_number=multi_seed.block_number,
        multi_tx_hashes=multi_seed.tx_hashes,
        inv_pair_tx_hashes=multi_seed.inv_pair,
        withdrawing_out_point=multi_seed.withdraw_op,
        fork_block_hash=pool_seed.fork_hash,
        sidechain_tx_hash=pool_seed.sidechain_tx_hash,
        proposed_tx_hash=pool_seed.proposed_hash,
        pending_tx_hash=pool_seed.pending_hash,
        rejected_tx_hash=pool_seed.rejected_hash,
        valid_tx_proof=assert_jsonrpc_result(
            client.call_full("get_transaction_proof", [single_tx])
        ),
        valid_tx_w_proof=assert_jsonrpc_result(
            client.call_full("get_transaction_and_witness_proof", [single_tx])
        ),
        valid_multi_tx_proof=assert_jsonrpc_result(
            client.call_full("get_transaction_proof", [inv_list])
        ),
        valid_multi_tx_w_proof=assert_jsonrpc_result(
            client.call_full("get_transaction_and_witness_proof", [inv_list])
        ),
        template_with_pool_and_uncle=deepcopy(client.get_block_template()),
    )


def _assert_protocol_framing(
    client: RPCClient,
    sample_methods: Sequence[str],
) -> None:
    """Shared protocol-frame checks: malformed JSON/UTF-8 (-32700), scalar params, HTTP GET 405."""
    lead = sample_methods[0]
    for raw_body in (
        f'{{"jsonrpc":"2.0","id":1,"method":"{lead}",',
        "",
        b"\x80\x81\xfe\xff",
    ):
        http_resp = client.call_raw(raw_body)
        assert http_resp.status_code == 200
        assert_jsonrpc_error(http_resp.json(), -32700, "Parse error")

    for method in sample_methods:
        for scalar in ("0x0", 123, True):
            resp = client.call_full(method, scalar)
            # CKB 0.210.0 (`jsonrpc-core` Call::Invalid) returns -32600 Invalid request.
            assert_jsonrpc_error(resp, -32600, "Invalid request")

    get_resp = client.call_raw(None, method="GET")
    assert get_resp.status_code == 405


def _assert_strict_one_tuple(
    client: RPCClient,
    method: str,
    valid_arg: Any,
    param_name: str,
) -> None:
    """Assert a strict 1-tuple RPC rejects missing/empty/Map and extra 2nd positional args."""
    for bad_missing in (UNSET, None):
        assert_jsonrpc_error(
            client.call_full(method, bad_missing),
            -32602,
            "invalid type: null, expected a tuple of size 1",
        )
    assert_jsonrpc_error(
        client.call_full(method, []),
        -32602,
        "invalid length 0, expected a tuple of size 1",
    )
    for bad_map in ({}, {param_name: valid_arg}):
        assert_jsonrpc_error(
            client.call_full(method, bad_map),
            -32602,
            "invalid type: map, expected a tuple of size 1",
        )
    for bad_extra in ([valid_arg, None], [valid_arg, "extra"]):
        assert_jsonrpc_error(
            client.call_full(method, bad_extra),
            -32602,
            "invalid length 2, expected fewer elements in array",
        )


def _build_fresh_valid_block(
    client: RPCClient, nonce: str = "0x0"
) -> Tuple[str, Dict[str, Any]]:
    """Build a fresh valid empty block from the latest template without mutating tx_pool."""
    tpl = client.get_block_template()
    opts = PureBlockBuildOptions(
        include_transactions=False,
        include_proposals=False,
        include_uncles=False,
        nonce=nonce,
    )
    if tpl.get("transactions"):
        mod_tpl = {**deepcopy(tpl), "transactions": []}
        dao_res = assert_jsonrpc_result(
            client.call_full("calculate_dao_field", [mod_tpl])
        )
        mod_tpl["dao"] = dao_res
        block = build_block_from_template_pure(mod_tpl, opts)
    else:
        block = build_block_from_template_pure(tpl, opts)
    return tpl["work_id"], block


# ===========================================================================
# Part 1: CBH-* (26 atomic points: CBH-IN-01..24, CBH-ST-08, CBH-CFG-02)
# ===========================================================================


# TEST-MAP: CBH-IN-01
@pytest.mark.atomic_ids("CBH-IN-01")
def test_cbh_in_01_protocol_framing_and_http_get(params_env: ChainParamsEnv) -> None:
    """CBH-IN-01: Malformed JSON/UTF-8 (-32700), scalar params (-32600), HTTP GET (405)."""
    _assert_protocol_framing(params_env.client, CBH_ALL_9_METHODS)


# TEST-MAP: CBH-IN-02
@pytest.mark.atomic_ids("CBH-IN-02")
def test_cbh_in_02_path_a_missing_required_and_params_map(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-02: Path A rejects Params::Map and missing required block_hash/block_number."""
    client = params_env.client
    map_cases = (
        ("get_block", {"block_hash": params_env.genesis_hash}),
        ("get_block_by_number", {"block_number": "0x0"}),
        ("get_header", {"block_hash": params_env.genesis_hash}),
        ("get_header_by_number", {"block_number": "0x0"}),
        ("get_tip_header", {"verbosity": "0x1"}),
        ("get_fork_block", {"block_hash": params_env.fork_block_hash}),
    )
    for method, named_map in map_cases:
        for payload in (named_map, {}):
            resp = client.call_full(method, payload)
            assert_jsonrpc_error(
                resp, -32602, "invalid type map, expect an array or null"
            )

    req_param_names = {
        "get_block": "block_hash",
        "get_block_by_number": "block_number",
        "get_header": "block_hash",
        "get_header_by_number": "block_number",
        "get_fork_block": "block_hash",
    }
    for method, param_name in req_param_names.items():
        for params in ([], UNSET):
            resp = client.call_full(method, params)
            assert_jsonrpc_error(
                resp, -32602, f"Missing required parameter `{param_name}`"
            )


# TEST-MAP: CBH-IN-03
@pytest.mark.atomic_ids("CBH-IN-03")
@pytest.mark.known_ckb_bug("FIND-CH-15")
def test_cbh_in_03_path_a_trailing_extra_positional_args_ignored(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-03: Path A (optional_params > 0) silently ignores trailing extra positional args.

    Source: `jsonrpc-utils-macros 0.3.0 lib.rs:323-353`. If upstream tightens the macro
    to reject trailing args, flip these assertions to `-32602`.
    """
    client = params_env.client
    cases = (
        ("get_block", [params_env.genesis_hash, "0x2", False], "extra"),
        ("get_block_by_number", ["0x0", "0x2", False], 999),
        ("get_header", [params_env.genesis_hash, "0x1"], "extra"),
        ("get_header_by_number", ["0x0", "0x1"], None),
        ("get_tip_header", ["0x1"], "extra"),
        ("get_fork_block", [params_env.fork_block_hash, "0x2"], "extra"),
    )
    for method, base_params, extra in cases:
        baseline = assert_jsonrpc_result(client.call_full(method, base_params))
        with_extra = assert_jsonrpc_result(
            client.call_full(method, [*base_params, extra])
        )
        assert with_extra == baseline, f"{method} differed with extra arg {extra!r}"


# TEST-MAP: CBH-IN-04
@pytest.mark.atomic_ids("CBH-IN-04")
def test_cbh_in_04_get_tip_block_number_zero_param_boundaries(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-04: Path B `get_tip_block_number` accepts UNSET/None/[] and rejects any arg/Map."""
    client = params_env.client
    results = [
        assert_jsonrpc_result(client.call_full("get_tip_block_number", valid_p))
        for valid_p in (UNSET, None, [])
    ]
    for res in results:
        assert_wire_hex_uint(res, "get_tip_block_number")
    assert results[0] == results[1] == results[2]

    for bad_p in ([None], ["0x0"], [0], {}, {"a": 1}):
        resp = client.call_full("get_tip_block_number", bad_p)
        assert_jsonrpc_error(resp, -32602, "No parameters were expected")


# TEST-MAP: CBH-IN-05
@pytest.mark.atomic_ids("CBH-IN-05")
def test_cbh_in_05_path_c_strict_single_param_boundaries(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-05: Path C (`get_block_hash`, `get_block_filter`) enforces strict 1-tuple."""
    _assert_strict_one_tuple(params_env.client, "get_block_hash", "0x0", "block_number")
    _assert_strict_one_tuple(
        params_env.client, "get_block_filter", params_env.genesis_hash, "block_hash"
    )


# TEST-MAP: CBH-IN-06
@pytest.mark.atomic_ids("CBH-IN-06")
def test_cbh_in_06_get_tip_header_default_equivalences(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-06: `get_tip_header` UNSET/None/[]/[None]/["0x1"] return identical HeaderView."""
    client = params_env.client
    variants = [
        assert_jsonrpc_result(client.call_full("get_tip_header", params))
        for params in (UNSET, None, [], [None], ["0x1"])
    ]
    assert_header_view_schema(variants[0])
    for item in variants[1:]:
        assert item == variants[0]


# TEST-MAP: CBH-IN-07
@pytest.mark.atomic_ids("CBH-IN-07")
def test_cbh_in_07_block_hash_case_insensitivity(params_env: ChainParamsEnv) -> None:
    """CBH-IN-07: `block_hash` accepts lower/UPPER/mixed hex across 4 hash methods."""
    client = params_env.client
    targets = (
        ("get_block", params_env.multi_tx_block_hash),
        ("get_header", params_env.multi_tx_block_hash),
        ("get_block_filter", params_env.multi_tx_block_hash),
        ("get_fork_block", params_env.fork_block_hash),
    )
    for method, lower_h in targets:
        upper_h = "0x" + lower_h[2:].upper()
        mixed_h = _mix_hex_case(lower_h)
        res_low = assert_jsonrpc_result(client.call_full(method, [lower_h]))
        res_up = assert_jsonrpc_result(client.call_full(method, [upper_h]))
        res_mix = assert_jsonrpc_result(client.call_full(method, [mixed_h]))
        assert res_low is not None
        assert res_up == res_low and res_mix == res_low
        if method in ("get_block", "get_fork_block"):
            assert_block_view_schema(res_low, expected_hash=lower_h)
        elif method == "get_header":
            assert_header_view_schema(res_low, expected_hash=lower_h)
        else:
            assert_block_filter_schema(res_low)


# TEST-MAP: CBH-IN-08
@pytest.mark.atomic_ids("CBH-IN-08")
def test_cbh_in_08_block_hash_extreme_zero_and_all_ff(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-08: All-zero and all-FF H256 bounds pass parsing and return JSON null."""
    client = params_env.client
    for method in CBH_HASH_METHODS:
        for edge_h in (ZERO_H256, ALL_FF_LOWER, ALL_FF_UPPER):
            res = assert_jsonrpc_result(client.call_full(method, [edge_h]))
            assert res is None, f"{method}({edge_h}) expected None, got {res!r}"


# TEST-MAP: CBH-IN-09
@pytest.mark.atomic_ids("CBH-IN-09")
@pytest.mark.parametrize(
    "case_id,bad_hash,expected_msg",
    [
        ("missing_0x", "a" * 64, "invalid format"),
        ("upper_0X", "0X" + "a" * 64, "invalid format"),
        ("only_0x", "0x", "invalid format"),
        ("empty_str", "", "invalid format"),
        ("len_62", "0x" + "a" * 62, "invalid length 62"),
        ("len_63", "0x" + "a" * 63, "invalid length 63"),
        ("len_65", "0x" + "a" * 65, "invalid length 65"),
        ("len_66", "0x" + "a" * 66, "invalid length 66"),
    ],
    ids=lambda val: val if isinstance(val, str) and len(val) <= 24 else "val",
)
def test_cbh_in_09_block_hash_prefix_and_length_boundaries(
    params_env: ChainParamsEnv,
    case_id: str,
    bad_hash: str,
    expected_msg: str,
) -> None:
    """CBH-IN-09: Invalid H256 prefix or length != 64 rejected with -32602 across 4 methods."""
    assert case_id
    for method in CBH_HASH_METHODS:
        resp = params_env.client.call_full(method, [bad_hash])
        assert_jsonrpc_error(resp, -32602, expected_msg)


# TEST-MAP: CBH-IN-10
@pytest.mark.atomic_ids("CBH-IN-10")
@pytest.mark.parametrize(
    "case_id,bad_hash,expected_msg",
    [
        ("non_hex_g", "0x" + "a" * 63 + "g", "InvalidCharacter"),
        ("mid_space", "0x" + "a" * 32 + " " + "a" * 31, "InvalidCharacter"),
        ("mid_dash", "0x" + "a" * 32 + "-" + "a" * 31, "InvalidCharacter"),
        ("non_ascii", "0x" + "\u4e2d" + "a" * 63, "invalid length"),
        ("leading_space", " 0x" + "a" * 64, "invalid format"),
        ("trailing_space", "0x" + "a" * 64 + " ", "invalid length 65"),
        ("trailing_newline", "0x" + "a" * 64 + "\n", "invalid length 65"),
        ("oversized_10kb", "0x" + "a" * 10240, "invalid length 10240"),
    ],
    ids=lambda val: val if isinstance(val, str) and len(val) <= 24 else "val",
)
def test_cbh_in_10_block_hash_chars_whitespace_and_oversized(
    params_env: ChainParamsEnv,
    case_id: str,
    bad_hash: str,
    expected_msg: str,
) -> None:
    """CBH-IN-10: Non-hex chars, whitespace, and 10KB DoS H256 rejected O(1) with -32602."""
    assert case_id
    for method in CBH_HASH_METHODS:
        resp = params_env.client.call_full(method, [bad_hash])
        assert_jsonrpc_error(resp, -32602, expected_msg)


# TEST-MAP: CBH-IN-11
@pytest.mark.atomic_ids("CBH-IN-11")
@pytest.mark.parametrize(
    "case_id,bad_val",
    [("null", None), ("int", 0), ("bool", True), ("dict", {}), ("list", [])],
)
def test_cbh_in_11_block_hash_wrong_json_types(
    params_env: ChainParamsEnv, case_id: str, bad_val: Any
) -> None:
    """CBH-IN-11: Non-string JSON types for `block_hash` rejected with -32602."""
    assert case_id
    for method in CBH_HASH_METHODS:
        resp = params_env.client.call_full(method, [bad_val])
        assert_jsonrpc_error(resp, -32602, "invalid type")


# TEST-MAP: CBH-IN-12
@pytest.mark.atomic_ids("CBH-IN-12")
def test_cbh_in_12_block_number_valid_boundaries_and_case(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-12: `block_number` handles 0, uppercase 0xA==0xa, tip, tip+1->null, u64::MAX->null."""
    client = params_env.client
    tip = client.get_tip_block_number()
    assert tip >= 10, f"Expected tip >= 10 for 0xA case test, got {tip}"

    for method in CBH_NUMBER_METHODS:
        assert assert_jsonrpc_result(client.call_full(method, ["0x0"])) is not None
        res_a_low = assert_jsonrpc_result(client.call_full(method, ["0xa"]))
        res_a_up = assert_jsonrpc_result(client.call_full(method, ["0xA"]))
        assert res_a_low is not None and res_a_up == res_a_low
        assert assert_jsonrpc_result(client.call_full(method, [hex(tip)])) is not None
        assert assert_jsonrpc_result(client.call_full(method, [hex(tip + 1)])) is None
        assert (
            assert_jsonrpc_result(client.call_full(method, ["0xffffffffffffffff"]))
            is None
        )


# TEST-MAP: CBH-IN-13
@pytest.mark.atomic_ids("CBH-IN-13")
@pytest.mark.parametrize("overflow_hex", ["0x10000000000000000", "0xffffffffffffffff0"])
def test_cbh_in_13_block_number_u64_overflow(
    params_env: ChainParamsEnv, overflow_hex: str
) -> None:
    """CBH-IN-13: `block_number` > u64::MAX rejected with -32602 overflow error."""
    for method in CBH_NUMBER_METHODS:
        resp = params_env.client.call_full(method, [overflow_hex])
        assert_jsonrpc_error(resp, -32602, "number too large to fit in target type")


# TEST-MAP: CBH-IN-14
@pytest.mark.atomic_ids("CBH-IN-14")
def test_cbh_in_14_block_number_leading_zeros_and_prefix(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-14: Redundant leading zeros and missing/bad `0x` prefix rejected with -32602."""
    client = params_env.client
    for method in CBH_NUMBER_METHODS:
        for bad_lz in ("0x00", "0x01", "0x0a"):
            assert_jsonrpc_error(
                client.call_full(method, [bad_lz]),
                -32602,
                "with redundant leading zeros",
            )
        for bad_pfx in ("0", "1", "0x", "", "0X1", "-0x1"):
            assert_jsonrpc_error(
                client.call_full(method, [bad_pfx]), -32602, "without `0x` prefix"
            )


# TEST-MAP: CBH-IN-15
@pytest.mark.atomic_ids("CBH-IN-15")
@pytest.mark.known_ckb_bug("FIND-CH-15")
def test_cbh_in_15_block_number_invalid_digits_types_and_plus_sign(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-15: Invalid digits/types rejected (-32602); locks Rust `0x+1` == `0x1` quirk.

    Source: `util/jsonrpc-types/src/uints.rs:76` (`u64::from_str_radix`). If upstream
    rejects leading `+`, flip the `0x+1` check to `-32602`.
    """
    client = params_env.client
    for method in CBH_NUMBER_METHODS:
        for bad_digit in ("0x-1", "0xg", "0x 1"):
            assert_jsonrpc_error(
                client.call_full(method, [bad_digit]),
                -32602,
                "invalid digit found in string",
            )
        for bad_type in (0, 1, -1, None, True, {}, []):
            assert_jsonrpc_error(
                client.call_full(method, [bad_type]), -32602, "invalid type"
            )

        expected_one = assert_jsonrpc_result(client.call_full(method, ["0x1"]))
        plus_one = assert_jsonrpc_result(client.call_full(method, ["0x+1"]))
        assert plus_one == expected_one


# TEST-MAP: CBH-IN-16
@pytest.mark.atomic_ids("CBH-IN-16")
def test_cbh_in_16_optional_param_default_equivalences(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-16: Omitted optional args equal explicit null and explicit default values."""
    client = params_env.client
    block_cases = (
        ("get_block", params_env.multi_tx_block_hash),
        ("get_block_by_number", hex(params_env.multi_tx_block_number)),
    )
    for method, ident in block_cases:
        res_one = assert_jsonrpc_result(client.call_full(method, [ident]))
        res_two = assert_jsonrpc_result(client.call_full(method, [ident, None]))
        res_three = assert_jsonrpc_result(client.call_full(method, [ident, None, None]))
        res_four = assert_jsonrpc_result(
            client.call_full(method, [ident, "0x2", False])
        )
        assert res_one == res_two == res_three == res_four

    hdr_cases = (
        ("get_header", params_env.multi_tx_block_hash, "0x1"),
        ("get_header_by_number", hex(params_env.multi_tx_block_number), "0x1"),
        ("get_fork_block", params_env.fork_block_hash, "0x2"),
    )
    for method, ident, default_v in hdr_cases:
        res_omit = assert_jsonrpc_result(client.call_full(method, [ident]))
        res_null = assert_jsonrpc_result(client.call_full(method, [ident, None]))
        res_def = assert_jsonrpc_result(client.call_full(method, [ident, default_v]))
        assert res_omit == res_null == res_def


# TEST-MAP: CBH-IN-17
@pytest.mark.atomic_ids("CBH-IN-17")
def test_cbh_in_17_block_verbosity_valid_set(params_env: ChainParamsEnv) -> None:
    """CBH-IN-17: Block methods accept verbosity 0x0 (hex bytes) and 0x2 (BlockView)."""
    client = params_env.client
    targets = (
        ("get_block", params_env.multi_tx_block_hash),
        ("get_block_by_number", hex(params_env.multi_tx_block_number)),
        ("get_fork_block", params_env.fork_block_hash),
    )
    for method, ident in targets:
        verb_zero = assert_jsonrpc_result(client.call_full(method, [ident, "0x0"]))
        verb_two = assert_jsonrpc_result(client.call_full(method, [ident, "0x2"]))
        assert_wire_hex_bytes(verb_zero, f"{method}(v=0)")
        assert_block_view_schema(verb_two)


# TEST-MAP: CBH-IN-18
@pytest.mark.atomic_ids("CBH-IN-18")
@pytest.mark.parametrize("bad_v", ["0x1", "0x3", "0xa", "0xffffffff"])
def test_cbh_in_18_block_verbosity_out_of_range(
    params_env: ChainParamsEnv, bad_v: str
) -> None:
    """CBH-IN-18: Block methods reject verbosity 0x1/0x3/0xa/u32::MAX with -32602."""
    client = params_env.client
    targets = (
        ("get_block", params_env.multi_tx_block_hash),
        ("get_block_by_number", "0x0"),
        ("get_fork_block", params_env.fork_block_hash),
    )
    for method, ident in targets:
        resp = client.call_full(method, [ident, bad_v])
        assert_jsonrpc_error(resp, -32602, "invalid verbosity level")


# TEST-MAP: CBH-IN-19
@pytest.mark.atomic_ids("CBH-IN-19")
def test_cbh_in_19_header_verbosity_valid_and_out_of_range(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-19: Header methods accept 0x0 (208B) and 0x1 (HeaderView), reject 0x2/0x3/MAX."""
    client = params_env.client
    targets = (
        ("get_header", [params_env.multi_tx_block_hash]),
        ("get_header_by_number", [hex(params_env.multi_tx_block_number)]),
        ("get_tip_header", []),
    )
    for method, prefix in targets:
        verb_zero = assert_jsonrpc_result(client.call_full(method, [*prefix, "0x0"]))
        assert_wire_hex_bytes(verb_zero, f"{method}(v=0)")
        assert len(bytes.fromhex(verb_zero[2:])) == HEADER_MOLECULE_BYTES
        verb_one = assert_jsonrpc_result(client.call_full(method, [*prefix, "0x1"]))
        assert_header_view_schema(verb_one)
        for bad_v in ("0x2", "0x3", "0xffffffff"):
            assert_jsonrpc_error(
                client.call_full(method, [*prefix, bad_v]),
                -32602,
                "invalid verbosity level",
            )


# TEST-MAP: CBH-IN-20
@pytest.mark.atomic_ids("CBH-IN-20")
@pytest.mark.known_ckb_bug("FIND-CH-15")
def test_cbh_in_20_verbosity_serde_invalid_and_plus_sign_trap(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-20: Invalid Uint32 verbosity fails serde (-32602); locks `0x+0/+1/+2` quirk.

    Source: `util/jsonrpc-types/src/uints.rs:51-79`. If upstream rejects leading `+`,
    flip `0x+0`/`0x+1`/`0x+2` assertions to serde `-32602`.
    """
    client = params_env.client
    targets = (
        ("get_block", [params_env.multi_tx_block_hash], True),
        ("get_block_by_number", ["0x0"], True),
        ("get_fork_block", [params_env.fork_block_hash], True),
        ("get_header", [params_env.multi_tx_block_hash], False),
        ("get_header_by_number", ["0x0"], False),
        ("get_tip_header", [], False),
    )
    for method, prefix, is_block in targets:
        for _, bad_v in INVALID_UINT32_CASES:
            assert_jsonrpc_error(client.call_full(method, [*prefix, bad_v]), -32602)

        assert assert_jsonrpc_result(
            client.call_full(method, [*prefix, "0x+0"])
        ) == assert_jsonrpc_result(client.call_full(method, [*prefix, "0x0"]))
        if is_block:
            assert_jsonrpc_error(
                client.call_full(method, [*prefix, "0x+1"]),
                -32602,
                "invalid verbosity level",
            )
            assert assert_jsonrpc_result(
                client.call_full(method, [*prefix, "0x+2"])
            ) == assert_jsonrpc_result(client.call_full(method, [*prefix, "0x2"]))
        else:
            assert assert_jsonrpc_result(
                client.call_full(method, [*prefix, "0x+1"])
            ) == assert_jsonrpc_result(client.call_full(method, [*prefix, "0x1"]))
            assert_jsonrpc_error(
                client.call_full(method, [*prefix, "0x+2"]),
                -32602,
                "invalid verbosity level",
            )


# TEST-MAP: CBH-IN-21
@pytest.mark.atomic_ids("CBH-IN-21")
def test_cbh_in_21_with_cycles_valid_and_invalid_bool_types(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-21: `with_cycles` accepts omit/None/False/True and rejects non-bool with -32602."""
    client = params_env.client
    targets = (
        ("get_block", params_env.multi_tx_block_hash),
        ("get_block_by_number", hex(params_env.multi_tx_block_number)),
    )
    for method, ident in targets:
        base = assert_jsonrpc_result(client.call_full(method, [ident]))
        assert (
            assert_jsonrpc_result(client.call_full(method, [ident, None, None])) == base
        )
        assert (
            assert_jsonrpc_result(client.call_full(method, [ident, None, False]))
            == base
        )
        with_cyc = assert_jsonrpc_result(client.call_full(method, [ident, None, True]))
        assert_block_with_cycles_schema(with_cyc)
        assert with_cyc["block"] == base

        for _, bad_bool in INVALID_BOOL_CASES:
            assert_jsonrpc_error(
                client.call_full(method, [ident, None, bad_bool]),
                -32602,
                "expected a boolean",
            )


# TEST-MAP: CBH-IN-22
@pytest.mark.atomic_ids("CBH-IN-22")
def test_cbh_in_22_multi_param_deserialization_priority(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-22: Deserialization fails left-to-right and serde runs before existence lookup."""
    client = params_env.client
    assert_jsonrpc_error(
        client.call_full("get_block", ["bad_hash", "0x99", "bad_bool"]),
        -32602,
        "block_hash",
    )
    assert_jsonrpc_error(
        client.call_full("get_block_by_number", ["0", "0x100000000", 123]),
        -32602,
        "block_number",
    )
    assert_jsonrpc_error(
        client.call_full("get_block", [UNKNOWN_H256, "0x100000000", "bad"]),
        -32602,
        "verbosity",
    )
    assert_jsonrpc_error(
        client.call_full("get_header_by_number", ["0xffffffffffffffff", "0x00"]),
        -32602,
        "verbosity",
    )


# TEST-MAP: CBH-IN-23
@pytest.mark.atomic_ids("CBH-IN-23")
@pytest.mark.known_ckb_bug("FIND-CH-13")
def test_cbh_in_23_existence_short_circuit_before_verbosity(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-23: Non-canonical/missing targets return null BEFORE business verbosity check.

    Source: `rpc/src/module/chain.rs:1652-1655,1678-1680,1704-1707,2289-2291`. If upstream
    validates `verbosity` before `is_main_chain`/`get_block_hash`, flip to `-32602`.
    """
    client = params_env.client
    beyond_tip = hex(client.get_tip_block_number() + 1)
    for bad_h in (UNKNOWN_H256, params_env.fork_block_hash):
        for bad_v in ("0x1", "0x3"):
            assert (
                assert_jsonrpc_result(
                    client.call_full("get_block", [bad_h, bad_v, True])
                )
                is None
            )
        for bad_v in ("0x2", "0x99"):
            assert (
                assert_jsonrpc_result(client.call_full("get_header", [bad_h, bad_v]))
                is None
            )

    for bad_v in ("0x1", "0x3"):
        assert (
            assert_jsonrpc_result(
                client.call_full("get_block_by_number", [beyond_tip, bad_v, True])
            )
            is None
        )
    for bad_v in ("0x2", "0x99"):
        assert (
            assert_jsonrpc_result(
                client.call_full("get_header_by_number", [beyond_tip, bad_v])
            )
            is None
        )


# TEST-MAP: CBH-IN-24
@pytest.mark.atomic_ids("CBH-IN-24")
@pytest.mark.known_ckb_bug("FIND-CH-13")
def test_cbh_in_24_get_fork_block_reverse_short_circuit(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-IN-24: `get_fork_block` swallows bad verbosity on main chain, rejects on unknown hash.

    Source: `rpc/src/module/chain.rs:2127-2145`. Main chain hashes short-circuit `Ok(None)`,
    while unknown hashes pass `!is_main_chain` and hit `-32602 invalid verbosity level`.
    """
    client = params_env.client
    for bad_v in ("0x1", "0x3"):
        assert (
            assert_jsonrpc_result(
                client.call_full(
                    "get_fork_block", [params_env.multi_tx_block_hash, bad_v]
                )
            )
            is None
        )
        assert_jsonrpc_error(
            client.call_full("get_fork_block", [UNKNOWN_H256, bad_v]),
            -32602,
            "invalid verbosity level",
        )


# TEST-MAP: CBH-ST-08
@pytest.mark.atomic_ids("CBH-ST-08")
def test_cbh_st_08_mixed_batch_all_9_methods(params_env: ChainParamsEnv) -> None:
    """CBH-ST-08: Mixed JSON-RPC Batch across all 9 CBH methods with valid/null/error items."""
    client = params_env.client
    h_main = params_env.multi_tx_block_hash
    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "get_block", "params": [h_main]},
        {"jsonrpc": "2.0", "id": 2, "method": "get_block_by_number", "params": ["0x0"]},
        {"jsonrpc": "2.0", "id": 3, "method": "get_header", "params": [h_main]},
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "get_header_by_number",
            "params": ["0x0"],
        },
        {"jsonrpc": "2.0", "id": 5, "method": "get_tip_header", "params": []},
        {"jsonrpc": "2.0", "id": 6, "method": "get_tip_block_number", "params": []},
        {"jsonrpc": "2.0", "id": 7, "method": "get_block_hash", "params": ["0x0"]},
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "get_fork_block",
            "params": [params_env.fork_block_hash],
        },
        {"jsonrpc": "2.0", "id": 9, "method": "get_block_filter", "params": [h_main]},
        {"jsonrpc": "2.0", "id": 10, "method": "get_block", "params": [UNKNOWN_H256]},
        {"jsonrpc": "2.0", "id": 11, "method": "get_block", "params": [h_main, "0x1"]},
        {"jsonrpc": "2.0", "id": 12, "method": "get_block_hash", "params": [123]},
    ]
    http_resp = client.call_raw(batch)
    assert http_resp.status_code == 200
    items = http_resp.json()
    assert isinstance(items, list) and len(items) == len(batch)
    by_id = {entry["id"]: entry for entry in items}
    assert set(by_id.keys()) == set(range(1, 13))
    for ok_id in range(1, 10):
        assert assert_jsonrpc_result(by_id[ok_id]) is not None
    assert assert_jsonrpc_result(by_id[10]) is None
    assert_jsonrpc_error(by_id[11], -32602, "invalid verbosity level")
    assert_jsonrpc_error(by_id[12], -32602, "invalid type")


# TEST-MAP: CBH-CFG-02
@pytest.mark.atomic_ids("CBH-CFG-02")
def test_cbh_cfg_02_non_deprecated_when_deprecated_disabled(
    params_env: ChainParamsEnv,
) -> None:
    """CBH-CFG-02: All 9 CBH methods succeed when `rpc.enable_deprecated_rpc = false`."""
    toml_text = (Path(params_env.ckb_dir) / "ckb.toml").read_text(encoding="utf-8")
    assert "enable_deprecated_rpc = false" in toml_text
    client = params_env.client
    calls = (
        ("get_block", [params_env.genesis_hash]),
        ("get_block_by_number", ["0x0"]),
        ("get_header", [params_env.genesis_hash]),
        ("get_header_by_number", ["0x0"]),
        ("get_tip_header", []),
        ("get_tip_block_number", []),
        ("get_block_hash", ["0x0"]),
        ("get_fork_block", [params_env.fork_block_hash]),
        ("get_block_filter", [params_env.genesis_hash]),
    )
    for method, params in calls:
        res = assert_jsonrpc_result(client.call_full(method, params))
        assert res is not None, f"{method} unexpectedly returned None"


# ===========================================================================
# Part 2: CPD-* (32 atomic points: CPD-IN-01..30, CPD-ST-07, CPD-CFG-03)
# ===========================================================================


# TEST-MAP: CPD-IN-01
@pytest.mark.atomic_ids("CPD-IN-01")
def test_cpd_in_01_malformed_json_and_utf8(params_env: ChainParamsEnv) -> None:
    """CPD-IN-01: Malformed JSON body and non-UTF-8 bytes return -32700 Parse error."""
    for raw_body in (
        '{"jsonrpc":"2.0","id":1,"method":"get_live_cell",',
        "",
        b"\xff\xfe",
    ):
        http_resp = params_env.client.call_raw(raw_body)
        assert http_resp.status_code == 200
        assert_jsonrpc_error(http_resp.json(), -32700, "Parse error")


# TEST-MAP: CPD-IN-02
@pytest.mark.atomic_ids("CPD-IN-02")
def test_cpd_in_02_scalar_params_rejected(params_env: ChainParamsEnv) -> None:
    """CPD-IN-02: Scalar `params` (123/"abc"/True) rejected across all 7 CPD methods."""
    methods = (
        "get_live_cell",
        "get_transaction_proof",
        "verify_transaction_proof",
        "get_transaction_and_witness_proof",
        "verify_transaction_and_witness_proof",
        "get_block_economic_state",
        "calculate_dao_maximum_withdraw",
    )
    for method in methods:
        for scalar in (123, "abc", True):
            resp = params_env.client.call_full(method, scalar)
            assert_jsonrpc_error(resp, -32600, "Invalid request")


# TEST-MAP: CPD-IN-03
@pytest.mark.atomic_ids("CPD-IN-03")
def test_cpd_in_03_get_live_cell_valid_defaults_case_and_max_index(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-03: `get_live_cell` default equivalence, H256 case-insensitivity, u32::MAX index."""
    client = params_env.client
    dao_cell = params_env.golden.dao_deposit_cell
    out_point = {"tx_hash": dao_cell.tx_hash, "index": hex(dao_cell.index)}

    r_omit = assert_jsonrpc_result(client.call_full("get_live_cell", [out_point, True]))
    r_null = assert_jsonrpc_result(
        client.call_full("get_live_cell", [out_point, True, None])
    )
    r_false = assert_jsonrpc_result(
        client.call_full("get_live_cell", [out_point, True, False])
    )
    r_true = assert_jsonrpc_result(
        client.call_full("get_live_cell", [out_point, True, True])
    )
    assert_live_cell_schema(r_omit)
    assert r_omit["status"] == "live"
    assert r_omit == r_null == r_false == r_true

    for variant_h in (
        "0x" + dao_cell.tx_hash[2:].upper(),
        _mix_hex_case(dao_cell.tx_hash),
    ):
        r_case = assert_jsonrpc_result(
            client.call_full(
                "get_live_cell", [{"tx_hash": variant_h, "index": "0x0"}, True]
            )
        )
        assert r_case == r_omit

    r_upper_a = assert_jsonrpc_result(
        client.call_full(
            "get_live_cell", [{"tx_hash": dao_cell.tx_hash, "index": "0xA"}, True]
        )
    )
    r_lower_a = assert_jsonrpc_result(
        client.call_full(
            "get_live_cell", [{"tx_hash": dao_cell.tx_hash, "index": "0xa"}, True]
        )
    )
    assert r_upper_a == r_lower_a

    r_max = assert_jsonrpc_result(
        client.call_full(
            "get_live_cell",
            [{"tx_hash": dao_cell.tx_hash, "index": "0xffffffff"}, True],
        )
    )
    assert r_max == {"cell": None, "status": "unknown", "block_hash": None}


# TEST-MAP: CPD-IN-04
@pytest.mark.atomic_ids("CPD-IN-04")
def test_cpd_in_04_get_live_cell_missing_required_params(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-04: `get_live_cell` rejects missing `out_point` and missing/null `with_data`."""
    client = params_env.client
    out_point = {"tx_hash": params_env.golden.dao_deposit_cell.tx_hash, "index": "0x0"}
    for bad_p in (UNSET, None, []):
        assert_jsonrpc_error(
            client.call_full("get_live_cell", bad_p), -32602, "out_point"
        )
    for bad_p in ([out_point], [out_point, None], [out_point, None, True]):
        assert_jsonrpc_error(
            client.call_full("get_live_cell", bad_p), -32602, "with_data"
        )


# TEST-MAP: CPD-IN-05
@pytest.mark.atomic_ids("CPD-IN-05")
def test_cpd_in_05_get_live_cell_out_point_struct_boundaries(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-05: `OutPoint` enforces required keys, `deny_unknown_fields`, and dict type."""
    client = params_env.client
    h_tx = params_env.golden.dao_deposit_cell.tx_hash
    for bad_op in ({"index": "0x0"}, {"tx_hash": h_tx}, {}, None, [], "", 0):
        assert_jsonrpc_error(
            client.call_full("get_live_cell", [bad_op, True]), -32602, "out_point"
        )

    extra_op = {"tx_hash": h_tx, "index": "0x0", "extra": 1}
    assert_jsonrpc_error(
        client.call_full("get_live_cell", [extra_op, True]),
        -32602,
        "unknown field `extra`",
    )


# TEST-MAP: CPD-IN-06
@pytest.mark.atomic_ids("CPD-IN-06")
@pytest.mark.parametrize(
    "case_id,bad_hash",
    INVALID_H256_CASES,
    ids=[case[0] for case in INVALID_H256_CASES],
)
def test_cpd_in_06_get_live_cell_out_point_tx_hash_invalid(
    params_env: ChainParamsEnv, case_id: str, bad_hash: Any
) -> None:
    """CPD-IN-06: `out_point.tx_hash` rejects full invalid H256 & 10KB DoS suite (-32602)."""
    assert case_id
    resp = params_env.client.call_full(
        "get_live_cell", [{"tx_hash": bad_hash, "index": "0x0"}, True]
    )
    assert_jsonrpc_error(resp, -32602, "out_point")


# TEST-MAP: CPD-IN-07
@pytest.mark.atomic_ids("CPD-IN-07")
@pytest.mark.known_ckb_bug("FIND-CH-15")
def test_cpd_in_07_get_live_cell_out_point_index_invalid_and_plus_sign(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-07: `out_point.index` rejects invalid Uint32 (-32602); locks `0x+0`/`0x+1` quirk."""
    client = params_env.client
    h_tx = params_env.golden.dao_deposit_cell.tx_hash
    for _, bad_idx in INVALID_UINT32_CASES:
        assert_jsonrpc_error(
            client.call_full(
                "get_live_cell", [{"tx_hash": h_tx, "index": bad_idx}, True]
            ),
            -32602,
            "out_point",
        )
    assert assert_jsonrpc_result(
        client.call_full("get_live_cell", [{"tx_hash": h_tx, "index": "0x+0"}, True])
    ) == assert_jsonrpc_result(
        client.call_full("get_live_cell", [{"tx_hash": h_tx, "index": "0x0"}, True])
    )
    assert assert_jsonrpc_result(
        client.call_full("get_live_cell", [{"tx_hash": h_tx, "index": "0x+1"}, True])
    ) == assert_jsonrpc_result(
        client.call_full("get_live_cell", [{"tx_hash": h_tx, "index": "0x1"}, True])
    )


# TEST-MAP: CPD-IN-08
@pytest.mark.atomic_ids("CPD-IN-08")
@pytest.mark.parametrize("case_id,bad_bool", INVALID_BOOL_CASES)
def test_cpd_in_08_get_live_cell_bool_type_boundaries(
    params_env: ChainParamsEnv, case_id: str, bad_bool: Any
) -> None:
    """CPD-IN-08: Non-bool `with_data` and `include_tx_pool` rejected with -32602."""
    assert case_id
    out_point = {"tx_hash": params_env.golden.dao_deposit_cell.tx_hash, "index": "0x0"}
    assert_jsonrpc_error(
        params_env.client.call_full("get_live_cell", [out_point, bad_bool]),
        -32602,
        "with_data",
    )
    assert_jsonrpc_error(
        params_env.client.call_full("get_live_cell", [out_point, True, bad_bool]),
        -32602,
        "include_tx_pool",
    )


# TEST-MAP: CPD-IN-09
@pytest.mark.atomic_ids("CPD-IN-09")
@pytest.mark.known_ckb_bug("FIND-CH-15")
def test_cpd_in_09_get_live_cell_params_map_vs_extra_trailing_args(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-09: `get_live_cell` rejects Params::Map (-32602) but ignores 4th+ positional args."""
    client = params_env.client
    out_point = {"tx_hash": params_env.golden.dao_deposit_cell.tx_hash, "index": "0x0"}
    for bad_map in ({"out_point": out_point, "with_data": True}, {}):
        assert_jsonrpc_error(
            client.call_full("get_live_cell", bad_map),
            -32602,
            "invalid type map, expect an array or null",
        )

    baseline = assert_jsonrpc_result(
        client.call_full("get_live_cell", [out_point, True, False])
    )
    assert (
        assert_jsonrpc_result(
            client.call_full("get_live_cell", [out_point, True, False, "extra", 123])
        )
        == baseline
    )
    assert (
        assert_jsonrpc_result(
            client.call_full("get_live_cell", [out_point, True, None, "extra"])
        )
        == baseline
    )


# TEST-MAP: CPD-IN-10
@pytest.mark.atomic_ids("CPD-IN-10")
def test_cpd_in_10_get_proofs_block_hash_default_and_case_equivalence(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-10: `get_*_proof` treat omitted/None/explicit/uppercase block_hash identically."""
    client = params_env.client
    tx_h = params_env.multi_tx_hashes[1]
    blk_h = params_env.multi_tx_block_hash
    for method in CPD_GET_PROOF_METHODS:
        r_omit = assert_jsonrpc_result(client.call_full(method, [[tx_h]]))
        r_null = assert_jsonrpc_result(client.call_full(method, [[tx_h], None]))
        r_blk = assert_jsonrpc_result(client.call_full(method, [[tx_h], blk_h]))
        r_upper = assert_jsonrpc_result(
            client.call_full(method, [["0x" + tx_h[2:].upper()], _mix_hex_case(blk_h)])
        )
        assert r_omit == r_null == r_blk == r_upper
        if method == "get_transaction_proof":
            assert_transaction_proof_schema(r_omit)
        else:
            assert_tx_and_witness_proof_schema(r_omit)


# TEST-MAP: CPD-IN-11
@pytest.mark.atomic_ids("CPD-IN-11")
@pytest.mark.known_ckb_bug("FIND-CH-15")
def test_cpd_in_11_get_proofs_missing_map_and_extra_trailing_arg(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-11: Both `get_*_proof` reject missing/Map (-32602), ignore extra 3rd arg."""
    client = params_env.client
    tx_h = params_env.multi_tx_hashes[1]
    blk_h = params_env.multi_tx_block_hash
    for method in CPD_GET_PROOF_METHODS:
        for bad_missing in (UNSET, None, []):
            assert_jsonrpc_error(
                client.call_full(method, bad_missing), -32602, "tx_hashes"
            )
        for bad_map in ({"tx_hashes": [tx_h]}, {}):
            assert_jsonrpc_error(
                client.call_full(method, bad_map),
                -32602,
                "invalid type map, expect an array or null",
            )
        base = assert_jsonrpc_result(client.call_full(method, [[tx_h], blk_h]))
        assert (
            assert_jsonrpc_result(client.call_full(method, [[tx_h], None, "extra"]))
            == base
        )
        assert (
            assert_jsonrpc_result(client.call_full(method, [[tx_h], blk_h, 999]))
            == base
        )


# TEST-MAP: CPD-IN-12
@pytest.mark.atomic_ids("CPD-IN-12")
def test_cpd_in_12_get_proofs_empty_tx_hashes_rejected(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-12: Empty `tx_hashes` returns -32602 `Empty transaction hashes`."""
    for method in CPD_GET_PROOF_METHODS:
        for params in ([[]], [[], params_env.multi_tx_block_hash]):
            assert_jsonrpc_error(
                params_env.client.call_full(method, params),
                -32602,
                "Empty transaction hashes",
            )


# TEST-MAP: CPD-IN-13
@pytest.mark.atomic_ids("CPD-IN-13")
def test_cpd_in_13_get_proofs_duplicated_tx_hash_rejected(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-13: Duplicated `tx_hashes` returns -32602 `Duplicated tx_hash`."""
    tx_hash_1 = params_env.multi_tx_hashes[1]
    tx_hash_2 = params_env.multi_tx_hashes[2]
    for method in CPD_GET_PROOF_METHODS:
        for dup_list in ([tx_hash_1, tx_hash_1], [tx_hash_1, tx_hash_2, tx_hash_1]):
            assert_jsonrpc_error(
                params_env.client.call_full(method, [dup_list]),
                -32602,
                f"Duplicated tx_hash {tx_hash_1}",
            )


# TEST-MAP: CPD-IN-14
@pytest.mark.atomic_ids("CPD-IN-14")
def test_cpd_in_14_get_proofs_cross_block_and_uncommitted_rejected(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-14: Cross-block and pending/proposed/rejected/sidechain/unknown hashes rejected."""
    client = params_env.client
    h_b1 = params_env.golden.transfer_tx_hash
    h_b2 = params_env.golden.dao_deposit_tx_hash
    uncommitted = (
        params_env.pending_tx_hash,
        params_env.proposed_tx_hash,
        params_env.rejected_tx_hash,
        params_env.sidechain_tx_hash,
        ZERO_H256,
        ALL_FF_LOWER,
    )
    for method in CPD_GET_PROOF_METHODS:
        assert_jsonrpc_error(
            client.call_full(method, [[h_b1, h_b2]]),
            -32602,
            "Not all transactions found in retrieved block",
        )
        for bad_h in uncommitted:
            assert_jsonrpc_error(
                client.call_full(method, [[bad_h]]), -32602, "not yet in block"
            )
        assert_jsonrpc_error(
            client.call_full(method, [[h_b1, params_env.pending_tx_hash]]),
            -32602,
            "not yet in block",
        )


# TEST-MAP: CPD-IN-15
@pytest.mark.atomic_ids("CPD-IN-15")
def test_cpd_in_15_get_proofs_block_hash_mismatch_and_priority(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-15: Wrong `block_hash` rejected; priority empty > uncommitted/dup/cross > block."""
    client = params_env.client
    h_b1 = params_env.golden.transfer_tx_hash
    b1_hash = params_env.golden.transfer_block_hash
    h_b2 = params_env.golden.dao_deposit_tx_hash
    b2_hash = params_env.golden.dao_deposit_block_hash

    for method in CPD_GET_PROOF_METHODS:
        for wrong_blk in (b2_hash, params_env.fork_block_hash, ZERO_H256, ALL_FF_LOWER):
            assert_jsonrpc_error(
                client.call_full(method, [[h_b1], wrong_blk]),
                -32602,
                "Not all transactions found in specified block",
            )
        assert_jsonrpc_error(
            client.call_full(method, [[], ZERO_H256]),
            -32602,
            "Empty transaction hashes",
        )
        assert_jsonrpc_error(
            client.call_full(method, [[UNKNOWN_H256], ZERO_H256]),
            -32602,
            "not yet in block",
        )
        assert_jsonrpc_error(
            client.call_full(method, [[h_b1, h_b1], b2_hash]),
            -32602,
            "Duplicated tx_hash",
        )
        assert_jsonrpc_error(
            client.call_full(method, [[h_b1, h_b2], b1_hash]),
            -32602,
            "Not all transactions found in retrieved block",
        )


# TEST-MAP: CPD-IN-16
@pytest.mark.atomic_ids("CPD-IN-16")
def test_cpd_in_16_get_proofs_malformed_types_and_h256(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-16: Malformed `tx_hashes` container/elements and malformed `block_hash` -> -32602."""
    client = params_env.client
    valid_h = params_env.multi_tx_hashes[1]
    for method in CPD_GET_PROOF_METHODS:
        for bad_container in (valid_h, None, {}, 123):
            assert_jsonrpc_error(
                client.call_full(method, [bad_container]), -32602, "tx_hashes"
            )
        for _, bad_h in INVALID_H256_CASES:
            assert_jsonrpc_error(
                client.call_full(method, [[bad_h]]), -32602, "tx_hashes"
            )
            if bad_h is not None:
                assert_jsonrpc_error(
                    client.call_full(method, [[valid_h], bad_h]), -32602, "block_hash"
                )


# TEST-MAP: CPD-IN-17
@pytest.mark.atomic_ids("CPD-IN-17")
def test_cpd_in_17_verify_proofs_strict_one_tuple(params_env: ChainParamsEnv) -> None:
    """CPD-IN-17: Both `verify_*_proof` enforce strict 1-tuple (reject missing/Map/2nd arg)."""
    _assert_strict_one_tuple(
        params_env.client,
        "verify_transaction_proof",
        params_env.valid_tx_proof,
        "tx_proof",
    )
    _assert_strict_one_tuple(
        params_env.client,
        "verify_transaction_and_witness_proof",
        params_env.valid_tx_w_proof,
        "tx_proof",
    )


# TEST-MAP: CPD-IN-18
@pytest.mark.atomic_ids("CPD-IN-18")
def test_cpd_in_18_verify_proofs_missing_keys_vs_unknown_fields_allowed(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-18: Missing proof fields -> -32602; unknown fields silently tolerated."""
    client = params_env.client
    p_tx = params_env.valid_tx_proof
    p_tw = params_env.valid_tx_w_proof

    for key in ("block_hash", "witnesses_root", "proof"):
        mut = deepcopy(p_tx)
        del mut[key]
        assert_jsonrpc_error(
            client.call_full("verify_transaction_proof", [mut]),
            -32602,
            f"missing field `{key}`",
        )
    for key in ("indices", "lemmas"):
        mut = deepcopy(p_tx)
        del mut["proof"][key]
        assert_jsonrpc_error(
            client.call_full("verify_transaction_proof", [mut]),
            -32602,
            f"missing field `{key}`",
        )
    for key in ("block_hash", "transactions_proof", "witnesses_proof"):
        mut = deepcopy(p_tw)
        del mut[key]
        assert_jsonrpc_error(
            client.call_full("verify_transaction_and_witness_proof", [mut]),
            -32602,
            f"missing field `{key}`",
        )

    p_tx_extra = deepcopy(p_tx)
    p_tx_extra["extra_field"] = 123
    p_tx_extra["proof"]["extra_nested"] = "ok"
    assert assert_jsonrpc_result(
        client.call_full("verify_transaction_proof", [p_tx_extra])
    ) == [params_env.multi_tx_hashes[1]]

    p_tw_extra = deepcopy(p_tw)
    p_tw_extra["extra_field"] = 123
    p_tw_extra["transactions_proof"]["extra_nested"] = True
    p_tw_extra["witnesses_proof"]["extra_nested"] = False
    assert assert_jsonrpc_result(
        client.call_full("verify_transaction_and_witness_proof", [p_tw_extra])
    ) == [params_env.multi_tx_hashes[1]]


# TEST-MAP: CPD-IN-19
@pytest.mark.atomic_ids("CPD-IN-19")
def test_cpd_in_19_verify_proofs_nested_malformed_and_case_insensitivity(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-19: Malformed nested H256/Uint32/lists -> -32602; uppercase valid proof succeeds."""
    client = params_env.client
    p_tx = params_env.valid_tx_proof
    p_tw = params_env.valid_tx_w_proof

    for bad_h in ("a" * 64, "0x" + "a" * 63, "0x" + "g" * 64, "0x" + "a" * 10240, None):
        for field_name in ("block_hash", "witnesses_root"):
            mut = deepcopy(p_tx)
            mut[field_name] = bad_h
            assert_jsonrpc_error(
                client.call_full("verify_transaction_proof", [mut]), -32602
            )
        mut = deepcopy(p_tx)
        mut["proof"]["lemmas"] = [bad_h]
        assert_jsonrpc_error(
            client.call_full("verify_transaction_proof", [mut]), -32602
        )

    for bad_u32 in ("0x100000000", "0x00", "0x01", 0, None):
        mut = deepcopy(p_tx)
        mut["proof"]["indices"] = [bad_u32]
        assert_jsonrpc_error(
            client.call_full("verify_transaction_proof", [mut]), -32602
        )
        mut = deepcopy(p_tw)
        mut["witnesses_proof"]["indices"] = [bad_u32]
        assert_jsonrpc_error(
            client.call_full("verify_transaction_and_witness_proof", [mut]), -32602
        )

    for bad_arr in (None, "0x0", {}, 123):
        for list_field in ("indices", "lemmas"):
            mut = deepcopy(p_tx)
            mut["proof"][list_field] = bad_arr
            assert_jsonrpc_error(
                client.call_full("verify_transaction_proof", [mut]), -32602
            )

    p_up = {
        "block_hash": "0x" + p_tx["block_hash"][2:].upper(),
        "witnesses_root": "0x" + p_tx["witnesses_root"][2:].upper(),
        "proof": {
            "indices": ["0x" + idx[2:].upper() for idx in p_tx["proof"]["indices"]],
            "lemmas": ["0x" + lm[2:].upper() for lm in p_tx["proof"]["lemmas"]],
        },
    }
    verified = assert_jsonrpc_result(
        client.call_full("verify_transaction_proof", [p_up])
    )
    assert verified == [params_env.multi_tx_hashes[1]]
    assert_wire_h256(verified[0], "verified_tx_hash")


# TEST-MAP: CPD-IN-20
@pytest.mark.atomic_ids("CPD-IN-20")
def test_cpd_in_20_verify_proofs_unknown_block_hash(params_env: ChainParamsEnv) -> None:
    """CPD-IN-20: Non-existent `block_hash` returns -32602 `Cannot find block`."""
    client = params_env.client
    for method, base_proof in (
        ("verify_transaction_proof", params_env.valid_tx_proof),
        ("verify_transaction_and_witness_proof", params_env.valid_tx_w_proof),
    ):
        for missing_h in (UNKNOWN_H256, ZERO_H256, ALL_FF_LOWER):
            mut = deepcopy(base_proof)
            mut["block_hash"] = missing_h
            assert_jsonrpc_error(
                client.call_full(method, [mut]),
                -32602,
                f"Cannot find block {missing_h}",
            )


# TEST-MAP: CPD-IN-21
@pytest.mark.atomic_ids("CPD-IN-21")
def test_cpd_in_21_verify_proofs_invalid_indices_boundaries(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-21: Empty, duplicate, over-length, and out-of-range CBMT indices -> -32602."""
    client = params_env.client
    tx_count = len(params_env.multi_tx_hashes)
    assert tx_count >= 4
    valid_idx = params_env.valid_tx_proof["proof"]["indices"][0]
    over_len = [hex(tx_count - 1 + i) for i in range(tx_count + 1)]

    for bad_indices in ([], [valid_idx, valid_idx], over_len):
        mut_tx = deepcopy(params_env.valid_tx_proof)
        mut_tx["proof"]["indices"] = bad_indices
        assert_jsonrpc_error(
            client.call_full("verify_transaction_proof", [mut_tx]),
            -32602,
            "Invalid transaction proof indices",
        )
        mut_tw = deepcopy(params_env.valid_tx_w_proof)
        mut_tw["transactions_proof"]["indices"] = bad_indices
        assert_jsonrpc_error(
            client.call_full("verify_transaction_and_witness_proof", [mut_tw]),
            -32602,
            "Invalid transaction proof indices",
        )

    for oob_idx in ("0x0", hex(2 * tx_count - 1), "0xffffffff"):
        mut_tx = deepcopy(params_env.valid_tx_proof)
        mut_tx["proof"]["indices"] = [oob_idx]
        assert_jsonrpc_error(
            client.call_full("verify_transaction_proof", [mut_tx]),
            -32602,
            "Invalid transaction proof",
        )
        mut_tw = deepcopy(params_env.valid_tx_w_proof)
        mut_tw["transactions_proof"]["indices"] = [oob_idx]
        mut_tw["witnesses_proof"]["indices"] = [oob_idx]
        assert_jsonrpc_error(
            client.call_full("verify_transaction_and_witness_proof", [mut_tw]),
            -32602,
            "Invalid transaction_and_witness proof",
        )


# TEST-MAP: CPD-IN-22
@pytest.mark.atomic_ids("CPD-IN-22")
def test_cpd_in_22_verify_tx_and_witness_proof_indices_mismatch_and_order(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-22: Dual index mismatch (-32602), same-set different-order valid, and priority."""
    client = params_env.client
    base = params_env.valid_multi_tx_w_proof
    tx_indices = base["transactions_proof"]["indices"]
    wit_indices = base["witnesses_proof"]["indices"]

    # (b) Inverted tx_hash vs witness_hash order: same set, different list order -> VALID.
    assert len(tx_indices) == 2 and set(tx_indices) == set(wit_indices)
    assert tx_indices != wit_indices
    verified = assert_jsonrpc_result(
        client.call_full("verify_transaction_and_witness_proof", [base])
    )
    assert verified == sorted(params_env.inv_pair_tx_hashes)

    # (a) Mismatched sets: same length different element, and different lengths.
    single = deepcopy(params_env.valid_tx_w_proof)
    idx_a, idx_b = tx_indices[0], tx_indices[1]
    single["transactions_proof"]["indices"] = [idx_a]
    single["witnesses_proof"]["indices"] = [idx_b]
    assert_jsonrpc_error(
        client.call_full("verify_transaction_and_witness_proof", [single]),
        -32602,
        "Transaction proof indices do not match witness proof indices",
    )
    diff_len = deepcopy(base)
    diff_len["transactions_proof"]["indices"] = [idx_a]
    assert_jsonrpc_error(
        client.call_full("verify_transaction_and_witness_proof", [diff_len]),
        -32602,
        "Transaction proof indices do not match witness proof indices",
    )

    # (c) Priority: tx_indices checked before witness_indices.
    both_empty = deepcopy(base)
    both_empty["transactions_proof"]["indices"] = []
    both_empty["witnesses_proof"]["indices"] = []
    assert_jsonrpc_error(
        client.call_full("verify_transaction_and_witness_proof", [both_empty]),
        -32602,
        "Invalid transaction proof indices",
    )
    bad_wit = deepcopy(base)
    bad_wit["witnesses_proof"]["indices"] = [idx_a, idx_a]
    assert_jsonrpc_error(
        client.call_full("verify_transaction_and_witness_proof", [bad_wit]),
        -32602,
        "Invalid witness proof indices",
    )


def _flip_first_bit_h256(hex_h256: str) -> str:
    raw = bytearray(bytes.fromhex(hex_h256[2:]))
    raw[0] ^= 0x01
    return "0x" + raw.hex()


# TEST-MAP: CPD-IN-23
@pytest.mark.atomic_ids("CPD-IN-23")
def test_cpd_in_23_verify_proofs_cryptographic_tampering(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-23: All 6 classes of proof tampering return -32602 (never [] or false)."""
    client = params_env.client
    p_single = params_env.valid_tx_proof
    p_multi = params_env.valid_multi_tx_proof
    pw_single = params_env.valid_tx_w_proof
    assert p_single["proof"]["lemmas"], "Single-tx proof in 4-tx block must have lemmas"

    # (a) Flip 1 bit in lemmas[0].
    tampered = deepcopy(p_single)
    tampered["proof"]["lemmas"][0] = _flip_first_bit_h256(
        tampered["proof"]["lemmas"][0]
    )
    assert_jsonrpc_error(
        client.call_full("verify_transaction_proof", [tampered]),
        -32602,
        "Invalid transaction proof",
    )

    # (b) Drop 1 lemma or append 1 trailing lemma.
    tampered = deepcopy(p_single)
    tampered["proof"]["lemmas"] = tampered["proof"]["lemmas"][:-1]
    assert_jsonrpc_error(
        client.call_full("verify_transaction_proof", [tampered]),
        -32602,
        "Invalid transaction proof",
    )
    tampered = deepcopy(p_single)
    tampered["proof"]["lemmas"].append(ZERO_H256)
    assert_jsonrpc_error(
        client.call_full("verify_transaction_proof", [tampered]),
        -32602,
        "Invalid transaction proof",
    )

    # (c) Swap order of 2 indices in multi-tx proof.
    tampered = deepcopy(p_multi)
    tampered["proof"]["indices"] = list(reversed(tampered["proof"]["indices"]))
    assert_jsonrpc_error(
        client.call_full("verify_transaction_proof", [tampered]),
        -32602,
        "Invalid transaction proof",
    )

    # (d) Tamper witnesses_root in verify_transaction_proof.
    for bad_wroot in (ZERO_H256, _flip_first_bit_h256(p_single["witnesses_root"])):
        tampered = deepcopy(p_single)
        tampered["witnesses_root"] = bad_wroot
        assert_jsonrpc_error(
            client.call_full("verify_transaction_proof", [tampered]),
            -32602,
            "Invalid transaction proof",
        )

    # (e) Tamper only witnesses_proof.lemmas in verify_transaction_and_witness_proof.
    tampered = deepcopy(pw_single)
    tampered["witnesses_proof"]["lemmas"][0] = _flip_first_bit_h256(
        tampered["witnesses_proof"]["lemmas"][0]
    )
    assert_jsonrpc_error(
        client.call_full("verify_transaction_and_witness_proof", [tampered]),
        -32602,
        "Invalid transaction_and_witness proof",
    )

    # (f) Swap block_hash to another existing canonical block.
    for method, base_p, expected_msg in (
        ("verify_transaction_proof", p_single, "Invalid transaction proof"),
        (
            "verify_transaction_and_witness_proof",
            pw_single,
            "Invalid transaction_and_witness proof",
        ),
    ):
        tampered = deepcopy(base_p)
        tampered["block_hash"] = params_env.golden.transfer_block_hash
        assert_jsonrpc_error(client.call_full(method, [tampered]), -32602, expected_msg)


# TEST-MAP: CPD-IN-24
@pytest.mark.atomic_ids("CPD-IN-24")
def test_cpd_in_24_get_block_economic_state_strict_one_tuple(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-24: `get_block_economic_state` enforces strict 1-tuple."""
    _assert_strict_one_tuple(
        params_env.client,
        "get_block_economic_state",
        params_env.finalized_block_hash,
        "block_hash",
    )


# TEST-MAP: CPD-IN-25
@pytest.mark.atomic_ids("CPD-IN-25")
def test_cpd_in_25_get_block_economic_state_h256_boundaries(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-25: `get_block_economic_state` H256 case, all-zero/FF -> null, invalid -> -32602."""
    client = params_env.client
    h_fin = params_env.finalized_block_hash
    base = assert_jsonrpc_result(client.call_full("get_block_economic_state", [h_fin]))
    assert_economic_state_schema(base)
    assert (
        assert_jsonrpc_result(
            client.call_full("get_block_economic_state", ["0x" + h_fin[2:].upper()])
        )
        == base
    )
    assert (
        assert_jsonrpc_result(
            client.call_full("get_block_economic_state", [_mix_hex_case(h_fin)])
        )
        == base
    )
    for missing_h in (ZERO_H256, ALL_FF_LOWER):
        assert (
            assert_jsonrpc_result(
                client.call_full("get_block_economic_state", [missing_h])
            )
            is None
        )
    for _, bad_h in INVALID_H256_CASES:
        assert_jsonrpc_error(
            client.call_full("get_block_economic_state", [bad_h]), -32602
        )


# TEST-MAP: CPD-IN-26
@pytest.mark.atomic_ids("CPD-IN-26")
def test_cpd_in_26_calculate_dao_maximum_withdraw_strict_two_tuple(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-26: `calculate_dao_maximum_withdraw` enforces strict 2-tuple."""
    client = params_env.client
    dep_op = {"tx_hash": params_env.golden.dao_deposit_cell.tx_hash, "index": "0x0"}
    kind = params_env.multi_tx_block_hash
    for bad_short in (
        UNSET,
        None,
        [],
        [dep_op],
        {"out_point": dep_op, "kind": kind},
        {},
    ):
        assert_jsonrpc_error(
            client.call_full("calculate_dao_maximum_withdraw", bad_short),
            -32602,
            "expected a tuple of size 2",
        )
    for bad_extra in ([dep_op, kind, "extra"], [dep_op, kind, None]):
        assert_jsonrpc_error(
            client.call_full("calculate_dao_maximum_withdraw", bad_extra),
            -32602,
            "invalid length 3, expected fewer elements in array",
        )


# TEST-MAP: CPD-IN-27
@pytest.mark.atomic_ids("CPD-IN-27")
def test_cpd_in_27_calculate_dao_maximum_withdraw_out_point_malformed(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-27: Malformed `out_point` (missing key/unknown field/bad H256/Uint32) -> -32602."""
    client = params_env.client
    dep_tx = params_env.golden.dao_deposit_cell.tx_hash
    kind = params_env.multi_tx_block_hash

    assert_jsonrpc_error(
        client.call_full(
            "calculate_dao_maximum_withdraw",
            [{"tx_hash": dep_tx, "index": "0x0", "extra": 1}, kind],
        ),
        -32602,
        "unknown field `extra`",
    )
    for bad_op in (
        {"tx_hash": dep_tx},
        {"index": "0x0"},
        {},
        None,
        [],
        "0x0",
        {"tx_hash": "0x" + "a" * 10240, "index": "0x0"},
        {"tx_hash": " 0x" + dep_tx[2:], "index": "0x0"},
        {"tx_hash": dep_tx, "index": "0x100000000"},
        {"tx_hash": dep_tx, "index": "0x00"},
        {"tx_hash": dep_tx, "index": 0},
    ):
        assert_jsonrpc_error(
            client.call_full("calculate_dao_maximum_withdraw", [bad_op, kind]), -32602
        )


# TEST-MAP: CPD-IN-28
@pytest.mark.atomic_ids("CPD-IN-28")
def test_cpd_in_28_calculate_dao_maximum_withdraw_kind_variants(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-28: Untagged `DaoWithdrawingCalculationKind` accepts H256/OutPoint, rejects others."""
    client = params_env.client
    dep_op = {"tx_hash": params_env.golden.dao_deposit_cell.tx_hash, "index": "0x0"}
    w_hash = params_env.multi_tx_block_hash
    w_op = params_env.withdrawing_out_point

    res_h = assert_jsonrpc_result(
        client.call_full("calculate_dao_maximum_withdraw", [dep_op, w_hash])
    )
    assert_wire_hex_uint(res_h, "dao_max_withdraw_hash")
    assert (
        assert_jsonrpc_result(
            client.call_full(
                "calculate_dao_maximum_withdraw", [dep_op, "0x" + w_hash[2:].upper()]
            )
        )
        == res_h
    )
    assert (
        assert_jsonrpc_result(
            client.call_full(
                "calculate_dao_maximum_withdraw", [dep_op, _mix_hex_case(w_hash)]
            )
        )
        == res_h
    )

    res_op = assert_jsonrpc_result(
        client.call_full("calculate_dao_maximum_withdraw", [dep_op, w_op])
    )
    assert_wire_hex_uint(res_op, "dao_max_withdraw_op")
    w_op_upper = {"tx_hash": "0x" + w_op["tx_hash"][2:].upper(), "index": "0x0"}
    assert (
        assert_jsonrpc_result(
            client.call_full("calculate_dao_maximum_withdraw", [dep_op, w_op_upper])
        )
        == res_op
    )

    bad_kinds = (
        "0x" + "a" * 63,
        "a" * 64,
        "0x" + "a" * 10240,
        {"tx_hash": w_op["tx_hash"]},
        {"tx_hash": w_op["tx_hash"], "index": "0x0", "extra": 1},
        {"tx_hash": w_op["tx_hash"], "index": "0x00"},
        None,
        0,
        True,
        [],
    )
    for bad_kind in bad_kinds:
        assert_jsonrpc_error(
            client.call_full("calculate_dao_maximum_withdraw", [dep_op, bad_kind]),
            -32602,
            "data did not match any variant of untagged enum DaoWithdrawingCalculationKind",
        )


# TEST-MAP: CPD-IN-29
@pytest.mark.atomic_ids("CPD-IN-29")
@pytest.mark.known_ckb_bug("FIND-CH-11")
def test_cpd_in_29_calculate_dao_out_point_resolution_and_index_asymmetry(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-29: On-chain out_point checks & `WithdrawingOutPoint` ignoring `out_point.index`.

    Source: `rpc/src/module/experiment.rs:250-257` vs `270-272`. `WithdrawingOutPoint` only
    reads `deposit_header_hash` by `out_point.tx_hash` and skips `out_point.index` bounds.
    If upstream validates `out_point.index` for both variants, flip the success check to `-32602`.
    """
    client = params_env.client
    dep_tx = params_env.golden.dao_deposit_cell.tx_hash
    w_hash = params_env.multi_tx_block_hash
    w_op = params_env.withdrawing_out_point

    for bad_tx in (
        UNKNOWN_H256,
        params_env.pending_tx_hash,
        params_env.sidechain_tx_hash,
    ):
        bad_dep = {"tx_hash": bad_tx, "index": "0x0"}
        assert_jsonrpc_error(
            client.call_full("calculate_dao_maximum_withdraw", [bad_dep, w_hash]),
            -32602,
            "invalid out_point",
        )
        assert_jsonrpc_error(
            client.call_full("calculate_dao_maximum_withdraw", [bad_dep, w_op]),
            -32602,
            "invalid out_point",
        )

    expected_wop_res = assert_jsonrpc_result(
        client.call_full(
            "calculate_dao_maximum_withdraw",
            [{"tx_hash": dep_tx, "index": "0x0"}, w_op],
        )
    )
    for oob_idx in ("0x10", "0xffffffff"):
        oob_dep = {"tx_hash": dep_tx, "index": oob_idx}
        assert_jsonrpc_error(
            client.call_full("calculate_dao_maximum_withdraw", [oob_dep, w_hash]),
            -32602,
            "invalid out_point",
        )
        actual_wop_res = assert_jsonrpc_result(
            client.call_full("calculate_dao_maximum_withdraw", [oob_dep, w_op])
        )
        assert actual_wop_res == expected_wop_res

    valid_dep = {"tx_hash": dep_tx, "index": "0x0"}
    for bad_wop in (
        {"tx_hash": UNKNOWN_H256, "index": "0x0"},
        {"tx_hash": params_env.pending_tx_hash, "index": "0x0"},
        {"tx_hash": w_op["tx_hash"], "index": "0x99"},
    ):
        assert_jsonrpc_error(
            client.call_full("calculate_dao_maximum_withdraw", [valid_dep, bad_wop]),
            -32602,
            "invalid withdrawing_out_point",
        )


# TEST-MAP: CPD-IN-30
@pytest.mark.atomic_ids("CPD-IN-30")
@pytest.mark.known_ckb_bug("FIND-CH-11")
def test_cpd_in_30_calculate_dao_error_code_minus_5_mapping(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-IN-30: `DaoCalculator` errors map to `-5` (`DaoError`), NOT documented `-1`.

    Source: `rpc/src/module/experiment.rs:266,295` maps all `DaoError` variants
    (`InvalidHeader`, `InvalidOutPoint`, `Overflow`) to `-5`.
    """
    client = params_env.client
    dep_op = {"tx_hash": params_env.golden.dao_deposit_cell.tx_hash, "index": "0x0"}
    dep_blk = params_env.golden.dao_deposit_block_hash
    earlier_blk = params_env.golden.transfer_block_hash
    earlier_op = {"tx_hash": params_env.golden.transfer_tx_hash, "index": "0x0"}
    genesis_cb = client.get_block_by_number("0x0")["transactions"][0]["hash"]
    genesis_op = {"tx_hash": genesis_cb, "index": "0x0"}

    for missing_h in (UNKNOWN_H256, ZERO_H256, ALL_FF_LOWER):
        err = assert_jsonrpc_error(
            client.call_full("calculate_dao_maximum_withdraw", [dep_op, missing_h]),
            -5,
            "InvalidHeader",
        )
        assert err["code"] == -5 and err["code"] != -1

    for bad_kind in (
        dep_blk,
        dep_op,
        earlier_blk,
        earlier_op,
        params_env.genesis_hash,
        genesis_op,
    ):
        err = assert_jsonrpc_error(
            client.call_full("calculate_dao_maximum_withdraw", [dep_op, bad_kind]),
            -5,
            "InvalidOutPoint",
        )
        assert err["code"] == -5 and err["code"] != -1


# TEST-MAP: CPD-ST-07
@pytest.mark.atomic_ids("CPD-ST-07")
def test_cpd_st_07_mixed_batch_all_7_methods(params_env: ChainParamsEnv) -> None:
    """CPD-ST-07: Mixed 14-item Batch across all 7 CPD methods with valid, -32602, and -5."""
    client = params_env.client
    dep_op = {"tx_hash": params_env.golden.dao_deposit_cell.tx_hash, "index": "0x0"}
    tx_h = params_env.multi_tx_hashes[1]
    batch = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "get_live_cell",
            "params": [dep_op, True],
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "get_transaction_proof",
            "params": [[tx_h]],
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "verify_transaction_proof",
            "params": [params_env.valid_tx_proof],
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "get_transaction_and_witness_proof",
            "params": [[tx_h]],
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "verify_transaction_and_witness_proof",
            "params": [params_env.valid_tx_w_proof],
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "get_block_economic_state",
            "params": [params_env.finalized_block_hash],
        },
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "calculate_dao_maximum_withdraw",
            "params": [dep_op, params_env.multi_tx_block_hash],
        },
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "get_live_cell",
            "params": [dep_op, "bad"],
        },
        {"jsonrpc": "2.0", "id": 9, "method": "get_transaction_proof", "params": [[]]},
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "verify_transaction_proof",
            "params": [],
        },
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "get_transaction_and_witness_proof",
            "params": [[UNKNOWN_H256]],
        },
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "verify_transaction_and_witness_proof",
            "params": [{}],
        },
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "get_block_economic_state",
            "params": ["0x123"],
        },
        {
            "jsonrpc": "2.0",
            "id": 14,
            "method": "calculate_dao_maximum_withdraw",
            "params": [dep_op, UNKNOWN_H256],
        },
    ]
    http_resp = client.call_raw(batch)
    assert http_resp.status_code == 200
    items = http_resp.json()
    assert isinstance(items, list) and len(items) == 14
    by_id = {entry["id"]: entry for entry in items}
    assert set(by_id.keys()) == set(range(1, 15))
    for ok_id in range(1, 8):
        assert assert_jsonrpc_result(by_id[ok_id]) is not None
    for err_id in range(8, 14):
        assert_jsonrpc_error(by_id[err_id], -32602)
    assert_jsonrpc_error(by_id[14], -5, "InvalidHeader")


# TEST-MAP: CPD-CFG-03
@pytest.mark.atomic_ids("CPD-CFG-03")
def test_cpd_cfg_03_non_deprecated_when_deprecated_disabled(
    params_env: ChainParamsEnv,
) -> None:
    """CPD-CFG-03: All 7 CPD methods succeed when `rpc.enable_deprecated_rpc = false`."""
    toml_text = (Path(params_env.ckb_dir) / "ckb.toml").read_text(encoding="utf-8")
    assert "enable_deprecated_rpc = false" in toml_text
    client = params_env.client
    dep_op = {"tx_hash": params_env.golden.dao_deposit_cell.tx_hash, "index": "0x0"}
    tx_h = params_env.multi_tx_hashes[1]
    calls = (
        ("get_live_cell", [dep_op, False]),
        ("get_transaction_proof", [[tx_h]]),
        ("verify_transaction_proof", [params_env.valid_tx_proof]),
        ("get_transaction_and_witness_proof", [[tx_h]]),
        ("verify_transaction_and_witness_proof", [params_env.valid_tx_w_proof]),
        ("get_block_economic_state", [params_env.finalized_block_hash]),
        ("calculate_dao_maximum_withdraw", [dep_op, params_env.multi_tx_block_hash]),
    )
    for method, params in calls:
        assert assert_jsonrpc_result(client.call_full(method, params)) is not None


# ===========================================================================
# Part 3: CES-* (25 atomic points: CES-IN-01..23, CES-ST-05, CES-CFG-03)
# ===========================================================================


# TEST-MAP: CES-IN-01
@pytest.mark.atomic_ids("CES-IN-01")
def test_ces_in_01_malformed_json_and_utf8(params_env: ChainParamsEnv) -> None:
    """CES-IN-01: Malformed JSON body and invalid UTF-8 return -32700 Parse error."""
    for raw_body in (
        '{"jsonrpc":"2.0","id":1,"method":"get_current_epoch",',
        "",
        b"\xff\xfe",
    ):
        http_resp = params_env.client.call_raw(raw_body)
        assert http_resp.status_code == 200
        assert_jsonrpc_error(http_resp.json(), -32700, "Parse error")


# TEST-MAP: CES-IN-02
@pytest.mark.atomic_ids("CES-IN-02")
def test_ces_in_02_scalar_params_and_http_get_405(params_env: ChainParamsEnv) -> None:
    """CES-IN-02: Scalar params rejected (-32600) across 6 CES methods; HTTP GET returns 405."""
    methods = (*CES_ZERO_PARAM_METHODS, "get_epoch_by_number", "get_block_median_time")
    for method in methods:
        for scalar in (123, "0x0", True):
            assert_jsonrpc_error(
                params_env.client.call_full(method, scalar), -32600, "Invalid request"
            )
    assert params_env.client.call_raw(None, method="GET").status_code == 405


# TEST-MAP: CES-IN-03
@pytest.mark.atomic_ids("CES-IN-03")
def test_ces_in_03_zero_param_methods_valid_equivalences(
    params_env: ChainParamsEnv,
) -> None:
    """CES-IN-03: All 4 zero-param CES methods treat UNSET, None, and [] identically."""
    client = params_env.client
    validators = {
        "get_current_epoch": assert_epoch_view_schema,
        "get_consensus": assert_consensus_schema,
        "get_blockchain_info": assert_blockchain_info_schema,
        "get_deployments_info": assert_deployments_info_schema,
    }
    for method in CES_ZERO_PARAM_METHODS:
        r_unset = assert_jsonrpc_result(client.call_full(method, UNSET))
        r_null = assert_jsonrpc_result(client.call_full(method, None))
        r_empty = assert_jsonrpc_result(client.call_full(method, []))
        validators[method](r_unset)
        assert r_unset == r_null == r_empty


# TEST-MAP: CES-IN-04
@pytest.mark.atomic_ids("CES-IN-04")
def test_ces_in_04_zero_param_methods_reject_extra_array_items(
    params_env: ChainParamsEnv,
) -> None:
    """CES-IN-04: All 4 zero-param CES methods reject non-empty arrays (incl. [None]) -> -32602."""
    for method in CES_ZERO_PARAM_METHODS:
        for bad_arr in ([None], [0], ["0x0"], [False], [1, 2]):
            err = assert_jsonrpc_error(
                params_env.client.call_full(method, bad_arr),
                -32602,
                "No parameters were expected",
            )
            assert err.get(
                "data"
            ), f"{method}({bad_arr!r}) expected non-empty error.data"


# TEST-MAP: CES-IN-05
@pytest.mark.atomic_ids("CES-IN-05")
def test_ces_in_05_zero_param_methods_reject_params_map(
    params_env: ChainParamsEnv,
) -> None:
    """CES-IN-05: All 4 zero-param CES methods reject `{}` and non-empty Params::Map -> -32602."""
    for method in CES_ZERO_PARAM_METHODS:
        for bad_map in ({}, {"epoch": "0x0"}):
            assert_jsonrpc_error(
                params_env.client.call_full(method, bad_map),
                -32602,
                "No parameters were expected",
            )


# TEST-MAP: CES-IN-06
@pytest.mark.atomic_ids("CES-IN-06")
def test_ces_in_06_get_epoch_by_number_strict_one_tuple(
    params_env: ChainParamsEnv,
) -> None:
    """CES-IN-06: `get_epoch_by_number` enforces strict 1-tuple (missing/[]/Map/2nd arg)."""
    _assert_strict_one_tuple(
        params_env.client, "get_epoch_by_number", "0x0", "epoch_number"
    )


# TEST-MAP: CES-IN-07
@pytest.mark.atomic_ids("CES-IN-07")
def test_ces_in_07_get_epoch_by_number_valid_lower_and_regular(
    params_env: ChainParamsEnv,
) -> None:
    """CES-IN-07: `get_epoch_by_number` returns valid EpochView for 0x0 and matches current."""
    client = params_env.client
    cur_epoch = assert_jsonrpc_result(client.call_full("get_current_epoch", []))
    epoch_zero = assert_jsonrpc_result(client.call_full("get_epoch_by_number", ["0x0"]))
    assert_epoch_view_schema(epoch_zero)
    assert epoch_zero["number"] == "0x0" and epoch_zero["start_number"] == "0x0"
    if cur_epoch["number"] == "0x0":
        assert epoch_zero == cur_epoch
    for probe in ("0x1", "0x2"):
        res = assert_jsonrpc_result(client.call_full("get_epoch_by_number", [probe]))
        if res is not None:
            assert_epoch_view_schema(res)
            assert res["number"] == probe


# TEST-MAP: CES-IN-08
@pytest.mark.atomic_ids("CES-IN-08")
def test_ces_in_08_get_epoch_by_number_case_insensitivity(
    params_env: ChainParamsEnv,
) -> None:
    """CES-IN-08: `get_epoch_by_number` accepts uppercase/mixed hex (`0xA`, `0xFF`, `0xfF`)."""
    client = params_env.client
    for upper_val, lower_val in (("0xA", "0xa"), ("0xFF", "0xff"), ("0xfF", "0xff")):
        assert assert_jsonrpc_result(
            client.call_full("get_epoch_by_number", [upper_val])
        ) == assert_jsonrpc_result(client.call_full("get_epoch_by_number", [lower_val]))


# TEST-MAP: CES-IN-09
@pytest.mark.atomic_ids("CES-IN-09")
def test_ces_in_09_get_epoch_by_number_u64_max(params_env: ChainParamsEnv) -> None:
    """CES-IN-09: `get_epoch_by_number` u64::MAX (lower/upper) parses cleanly and returns null."""
    for max_hex in ("0xffffffffffffffff", "0xFFFFFFFFFFFFFFFF"):
        assert (
            assert_jsonrpc_result(
                params_env.client.call_full("get_epoch_by_number", [max_hex])
            )
            is None
        )


# TEST-MAP: CES-IN-10
@pytest.mark.atomic_ids("CES-IN-10")
@pytest.mark.parametrize("overflow_hex", ["0x10000000000000000", "0x" + "f" * 64])
def test_ces_in_10_get_epoch_by_number_u64_overflow(
    params_env: ChainParamsEnv, overflow_hex: str
) -> None:
    """CES-IN-10: `get_epoch_by_number` > u64::MAX rejected with -32602."""
    assert_jsonrpc_error(
        params_env.client.call_full("get_epoch_by_number", [overflow_hex]),
        -32602,
        "number too large to fit in target type",
    )


# TEST-MAP: CES-IN-11
@pytest.mark.atomic_ids("CES-IN-11")
@pytest.mark.parametrize("bad_lz", ["0x00", "0x01", "0x0000", "0x0a"])
def test_ces_in_11_get_epoch_by_number_leading_zeros(
    params_env: ChainParamsEnv, bad_lz: str
) -> None:
    """CES-IN-11: Redundant leading zeros rejected with -32602."""
    assert_jsonrpc_error(
        params_env.client.call_full("get_epoch_by_number", [bad_lz]),
        -32602,
        "with redundant leading zeros",
    )


# TEST-MAP: CES-IN-12
@pytest.mark.atomic_ids("CES-IN-12")
def test_ces_in_12_get_epoch_by_number_prefix_and_whitespace(
    params_env: ChainParamsEnv,
) -> None:
    """CES-IN-12: Missing/bad `0x` prefix, empty string, and whitespace rejected with -32602."""
    client = params_env.client
    for bad_pfx in ("0", "1", "10", "0X0", "0X1", "0x", "", " 0x0"):
        assert_jsonrpc_error(
            client.call_full("get_epoch_by_number", [bad_pfx]),
            -32602,
            "without `0x` prefix",
        )
    # "0x0 " has bytes[2] == '0' and len > 3 -> hits leading-zero guard first.
    assert_jsonrpc_error(
        client.call_full("get_epoch_by_number", ["0x0 "]),
        -32602,
        "with redundant leading zeros",
    )
    for trailing_ws in ("0x1 ", "0x1\n"):
        assert_jsonrpc_error(
            client.call_full("get_epoch_by_number", [trailing_ws]),
            -32602,
            "invalid digit found in string",
        )


# TEST-MAP: CES-IN-13
@pytest.mark.atomic_ids("CES-IN-13")
def test_ces_in_13_get_epoch_by_number_negative_non_hex_and_types(
    params_env: ChainParamsEnv,
) -> None:
    """CES-IN-13: Negative signs, non-hex chars, and non-string JSON types -> -32602."""
    client = params_env.client
    assert_jsonrpc_error(
        client.call_full("get_epoch_by_number", ["-0x1"]),
        -32602,
        "without `0x` prefix",
    )
    for bad_dig in ("0x-1", "0xg", "0x 1", "0x1_0"):
        assert_jsonrpc_error(
            client.call_full("get_epoch_by_number", [bad_dig]),
            -32602,
            "invalid digit found in string",
        )
    for bad_type in (0, 1, -1, None, True, {}, []):
        assert_jsonrpc_error(
            client.call_full("get_epoch_by_number", [bad_type]), -32602, "invalid type"
        )


# TEST-MAP: CES-IN-14
@pytest.mark.atomic_ids("CES-IN-14")
@pytest.mark.known_ckb_bug("FIND-CH-15")
def test_ces_in_14_get_epoch_by_number_plus_sign_trap(
    params_env: ChainParamsEnv,
) -> None:
    """CES-IN-14: Locks Rust `from_str_radix` `+` sign & leading-zero bypass (`0x+0`, `0x+00`).

    Source: `util/jsonrpc-types/src/uints.rs:68-78` checks `bytes[2] == b'0'` which `b'+'`
    bypasses, so `"0x+00"` parses as `0`. Flip to `-32602` if upstream fixes `uints.rs`.
    """
    client = params_env.client
    epoch_zero = assert_jsonrpc_result(client.call_full("get_epoch_by_number", ["0x0"]))
    epoch_one = assert_jsonrpc_result(client.call_full("get_epoch_by_number", ["0x1"]))
    assert (
        assert_jsonrpc_result(client.call_full("get_epoch_by_number", ["0x+0"]))
        == epoch_zero
    )
    assert (
        assert_jsonrpc_result(client.call_full("get_epoch_by_number", ["0x+00"]))
        == epoch_zero
    )
    assert (
        assert_jsonrpc_result(client.call_full("get_epoch_by_number", ["0x+1"]))
        == epoch_one
    )


# TEST-MAP: CES-IN-15
@pytest.mark.atomic_ids("CES-IN-15")
def test_ces_in_15_get_block_median_time_strict_one_tuple(
    params_env: ChainParamsEnv,
) -> None:
    """CES-IN-15: `get_block_median_time` enforces strict 1-tuple."""
    _assert_strict_one_tuple(
        params_env.client,
        "get_block_median_time",
        params_env.multi_tx_block_hash,
        "block_hash",
    )


# TEST-MAP: CES-IN-16
@pytest.mark.atomic_ids("CES-IN-16")
def test_ces_in_16_get_block_median_time_canonical_lowercase(
    params_env: ChainParamsEnv,
) -> None:
    """CES-IN-16: `get_block_median_time` returns canonical wire Uint64 timestamp."""
    res = assert_jsonrpc_result(
        params_env.client.call_full(
            "get_block_median_time", [params_env.multi_tx_block_hash]
        )
    )
    assert_wire_hex_uint(res, "median_time")


# TEST-MAP: CES-IN-17
@pytest.mark.atomic_ids("CES-IN-17")
def test_ces_in_17_get_block_median_time_case_insensitivity(
    params_env: ChainParamsEnv,
) -> None:
    """CES-IN-17: `get_block_median_time` accepts uppercase and mixed-case H256."""
    h_main = params_env.multi_tx_block_hash
    base = assert_jsonrpc_result(
        params_env.client.call_full("get_block_median_time", [h_main])
    )
    assert (
        assert_jsonrpc_result(
            params_env.client.call_full(
                "get_block_median_time", ["0x" + h_main[2:].upper()]
            )
        )
        == base
    )
    assert (
        assert_jsonrpc_result(
            params_env.client.call_full(
                "get_block_median_time", [_mix_hex_case(h_main)]
            )
        )
        == base
    )


# TEST-MAP: CES-IN-18
@pytest.mark.atomic_ids("CES-IN-18")
def test_ces_in_18_get_block_median_time_zero_and_all_ff(
    params_env: ChainParamsEnv,
) -> None:
    """CES-IN-18: All-zero and all-FF hashes pass H256 parsing and return JSON null."""
    for edge_h in (ZERO_H256, ALL_FF_LOWER, ALL_FF_UPPER):
        assert (
            assert_jsonrpc_result(
                params_env.client.call_full("get_block_median_time", [edge_h])
            )
            is None
        )


# TEST-MAP: CES-IN-19
@pytest.mark.atomic_ids("CES-IN-19")
@pytest.mark.parametrize("bad_fmt", ["a" * 64, "0X" + "a" * 64, "0x", ""])
def test_ces_in_19_get_block_median_time_invalid_format(
    params_env: ChainParamsEnv, bad_fmt: str
) -> None:
    """CES-IN-19: Missing/uppercase prefix or short string returns -32602 `invalid format`."""
    assert_jsonrpc_error(
        params_env.client.call_full("get_block_median_time", [bad_fmt]),
        -32602,
        "invalid format",
    )


# TEST-MAP: CES-IN-20
@pytest.mark.atomic_ids("CES-IN-20")
@pytest.mark.parametrize("length", [62, 63, 65, 66])
def test_ces_in_20_get_block_median_time_invalid_length(
    params_env: ChainParamsEnv, length: int
) -> None:
    """CES-IN-20: H256 lengths 62/63/65/66 rejected with -32602 `invalid length`."""
    assert_jsonrpc_error(
        params_env.client.call_full("get_block_median_time", ["0x" + "a" * length]),
        -32602,
        f"invalid length {length}",
    )


# TEST-MAP: CES-IN-21
@pytest.mark.atomic_ids("CES-IN-21")
@pytest.mark.parametrize(
    "case_id,bad_h,expected_msg",
    [
        ("non_hex_g", "0x" + "g" + "a" * 63, "InvalidCharacter"),
        ("mid_space", "0x" + "a" * 32 + " " + "a" * 31, "InvalidCharacter"),
        ("mid_dash", "0x" + "a" * 32 + "-" + "a" * 31, "InvalidCharacter"),
        ("non_ascii", "0x" + "\u4e2d" + "a" * 63, "invalid length"),
    ],
    ids=lambda val: val if isinstance(val, str) and len(val) <= 24 else "val",
)
def test_ces_in_21_get_block_median_time_invalid_chars(
    params_env: ChainParamsEnv, case_id: str, bad_h: str, expected_msg: str
) -> None:
    """CES-IN-21: Non-hex/non-ASCII characters rejected with -32602."""
    assert case_id
    assert_jsonrpc_error(
        params_env.client.call_full("get_block_median_time", [bad_h]),
        -32602,
        expected_msg,
    )


# TEST-MAP: CES-IN-22
@pytest.mark.atomic_ids("CES-IN-22")
@pytest.mark.parametrize("bad_val", [None, 0, True, {}, []])
def test_ces_in_22_get_block_median_time_wrong_json_types(
    params_env: ChainParamsEnv, bad_val: Any
) -> None:
    """CES-IN-22: Wrong JSON types for `block_hash` rejected with -32602 `invalid type`."""
    assert_jsonrpc_error(
        params_env.client.call_full("get_block_median_time", [bad_val]),
        -32602,
        "invalid type",
    )


# TEST-MAP: CES-IN-23
@pytest.mark.atomic_ids("CES-IN-23")
@pytest.mark.parametrize(
    "case_id,bad_h,expected_msg",
    [
        ("leading_space", " 0x" + "a" * 64, "invalid format"),
        ("trailing_space", "0x" + "a" * 64 + " ", "invalid length 65"),
        ("trailing_newline", "0x" + "a" * 64 + "\n", "invalid length 65"),
        ("oversized_10kb", "0x" + "a" * 10240, "invalid length 10240"),
    ],
    ids=lambda val: val if isinstance(val, str) and len(val) <= 24 else "val",
)
def test_ces_in_23_get_block_median_time_whitespace_and_oversized(
    params_env: ChainParamsEnv, case_id: str, bad_h: str, expected_msg: str
) -> None:
    """CES-IN-23: Whitespace and 10KB oversized H256 rejected O(1) with -32602."""
    assert case_id
    assert_jsonrpc_error(
        params_env.client.call_full("get_block_median_time", [bad_h]),
        -32602,
        expected_msg,
    )


# TEST-MAP: CES-ST-05
@pytest.mark.atomic_ids("CES-ST-05")
def test_ces_st_05_mixed_batch_all_6_methods(params_env: ChainParamsEnv) -> None:
    """CES-ST-05: Mixed 12-item Batch across all 6 CES methods (6 valid + 6 invalid)."""
    client = params_env.client
    h_main = params_env.multi_tx_block_hash
    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "get_current_epoch", "params": []},
        {"jsonrpc": "2.0", "id": 2, "method": "get_epoch_by_number", "params": ["0x0"]},
        {"jsonrpc": "2.0", "id": 3, "method": "get_consensus", "params": []},
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "get_block_median_time",
            "params": [h_main],
        },
        {"jsonrpc": "2.0", "id": 5, "method": "get_blockchain_info", "params": []},
        {"jsonrpc": "2.0", "id": 6, "method": "get_deployments_info", "params": []},
        {"jsonrpc": "2.0", "id": 7, "method": "get_current_epoch", "params": [None]},
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "get_epoch_by_number",
            "params": ["0x00"],
        },
        {"jsonrpc": "2.0", "id": 9, "method": "get_consensus", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "get_block_median_time",
            "params": ["0x123"],
        },
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "get_blockchain_info",
            "params": ["extra"],
        },
        {"jsonrpc": "2.0", "id": 12, "method": "get_deployments_info", "params": [0]},
    ]
    http_resp = client.call_raw(batch)
    assert http_resp.status_code == 200
    items = http_resp.json()
    assert isinstance(items, list) and len(items) == 12
    by_id = {entry["id"]: entry for entry in items}
    assert set(by_id.keys()) == set(range(1, 13))
    expected_calls = (
        (1, "get_current_epoch", []),
        (2, "get_epoch_by_number", ["0x0"]),
        (3, "get_consensus", []),
        (4, "get_block_median_time", [h_main]),
        (5, "get_blockchain_info", []),
        (6, "get_deployments_info", []),
    )
    for req_id, method, params in expected_calls:
        assert assert_jsonrpc_result(by_id[req_id]) == assert_jsonrpc_result(
            client.call_full(method, params)
        )
    for err_id in range(7, 13):
        assert_jsonrpc_error(by_id[err_id], -32602)


# TEST-MAP: CES-CFG-03
# TEST-MAP: CES-OUT-22
@pytest.mark.atomic_ids("CES-CFG-03", "CES-OUT-22")
def test_ces_cfg_03_non_deprecated_and_empty_alerts(params_env: ChainParamsEnv) -> None:
    """CES-CFG-03: All 6 CES methods work under `enable_deprecated_rpc=false`; alerts == []."""
    toml_text = (Path(params_env.ckb_dir) / "ckb.toml").read_text(encoding="utf-8")
    assert "enable_deprecated_rpc = false" in toml_text
    client = params_env.client
    calls = (
        ("get_current_epoch", []),
        ("get_epoch_by_number", ["0x0"]),
        ("get_consensus", []),
        ("get_block_median_time", [params_env.genesis_hash]),
        ("get_blockchain_info", []),
        ("get_deployments_info", []),
    )
    for method, params in calls:
        assert assert_jsonrpc_result(client.call_full(method, params)) is not None
    info = assert_jsonrpc_result(client.call_full("get_blockchain_info", []))
    assert info["alerts"] == []


# ===========================================================================
# Part 4A: CMM-* Read-Only & Serde/Priority Tests (before chain mutations)
# ===========================================================================


# TEST-MAP: CMM-IN-01
@pytest.mark.atomic_ids("CMM-IN-01")
def test_cmm_in_01_protocol_framing_and_http_get(params_env: ChainParamsEnv) -> None:
    """CMM-IN-01: Malformed JSON/UTF-8 (-32700), scalar params (-32600), HTTP GET (405)."""
    cmm_all_8 = ("get_block_template", "generate_block", *CMM_REQUIRED_PARAM_METHODS)
    _assert_protocol_framing(params_env.client, cmm_all_8)


# TEST-MAP: CMM-IN-02
@pytest.mark.atomic_ids("CMM-IN-02")
def test_cmm_in_02_required_params_missing_and_params_map(
    params_env: ChainParamsEnv,
) -> None:
    """CMM-IN-02: 6 required-param CMM methods reject missing params and Params::Map (-32602)."""
    client = params_env.client
    tpl = params_env.template_with_pool_and_uncle
    blk = params_env.small_block_raw

    for method in CMM_REQUIRED_PARAM_METHODS:
        for bad_p in ([], UNSET, None, {}):
            assert_jsonrpc_error(client.call_full(method, bad_p), -32602)

    assert_jsonrpc_error(client.call_full("submit_block", ["0x0"]), -32602)
    assert_jsonrpc_error(
        client.call_full("process_block_without_verify", [blk]), -32602
    )

    named_cases = (
        ("submit_block", {"work_id": "0x0", "block": blk}),
        ("generate_epochs", {"num_epochs": "0x0"}),
        ("generate_block_with_template", {"block_template": tpl}),
        ("truncate", {"target_tip_hash": params_env.genesis_hash}),
        ("process_block_without_verify", {"data": blk, "broadcast": False}),
        ("calculate_dao_field", {"block_template": tpl}),
    )
    for method, named_map in named_cases:
        assert_jsonrpc_error(client.call_full(method, named_map), -32602)


# TEST-MAP: CMM-IN-03
@pytest.mark.atomic_ids("CMM-IN-03")
@pytest.mark.known_ckb_bug("FIND-CH-15")
def test_cmm_in_03_extra_positional_arg_asymmetry_all_8_methods(
    params_env: ChainParamsEnv,
) -> None:
    """CMM-IN-03: `get_block_template` ignores 4th+ args; other 7 CMM methods reject (-32602)."""
    client = params_env.client
    tpl = params_env.template_with_pool_and_uncle
    blk = params_env.small_block_raw

    extra_tpl = assert_jsonrpc_result(
        client.call_full("get_block_template", [None, None, None, "extra", 123])
    )
    assert_block_template_schema(extra_tpl)

    strict_cases = (
        ("submit_block", ["0x0", blk, "extra"]),
        ("generate_block", ["extra"]),
        ("generate_epochs", ["0x0", "extra"]),
        ("generate_block_with_template", [tpl, "extra"]),
        ("truncate", [params_env.genesis_hash, "extra"]),
        ("process_block_without_verify", [blk, False, "extra"]),
        ("calculate_dao_field", [tpl, "extra"]),
    )
    for method, bad_params in strict_cases:
        assert_jsonrpc_error(client.call_full(method, bad_params), -32602)


# TEST-MAP: CMM-IN-05
@pytest.mark.atomic_ids("CMM-IN-05")
def test_cmm_in_05_get_block_template_default_equivalences(
    params_env: ChainParamsEnv,
) -> None:
    """CMM-IN-05: `get_block_template` omit/[]/null combinations return identical template."""
    client = params_env.client
    variants = (
        UNSET,
        [],
        [None],
        [None, None],
        [None, None, None],
        ["0x91c08"],
        ["0x91c08", None],
    )
    results = [
        assert_jsonrpc_result(client.call_full("get_block_template", params))
        for params in variants
    ]
    base = results[0]
    assert_block_template_schema(base)
    assert base["bytes_limit"] == "0x91c08"
    assert base["version"] == "0x0"
    for item in results[1:]:
        assert item == base


# TEST-MAP: CMM-IN-06
@pytest.mark.atomic_ids("CMM-IN-06")
@pytest.mark.known_ckb_bug("FIND-CH-05")
@pytest.mark.known_ckb_bug("FIND-CH-15")
def test_cmm_in_06_get_block_template_bytes_limit_silently_dropped(
    params_env: ChainParamsEnv,
) -> None:
    """CMM-IN-06: Locks `FIND-CH-05` — `bytes_limit` (0x0..u64::MAX, 0x+1) silently ignored.

    Source: `tx-pool/src/service.rs:809-813` discards `(_bytes_limit, _proposals_limit,
    _max_version)`. If upstream honors `bytes_limit`, `0x0`/`0x1` should drop transactions.
    """
    client = params_env.client
    base = assert_jsonrpc_result(client.call_full("get_block_template", []))
    assert (
        len(base["transactions"]) >= 1
    ), "Expected seeded proposed_tx in template.transactions"

    for bytes_limit in (
        "0x0",
        "0x1",
        "0x91c08",
        "0x91c09",
        "0xffffffffffffffff",
        "0x+1",
    ):
        tpl = assert_jsonrpc_result(
            client.call_full("get_block_template", [bytes_limit])
        )
        assert tpl["bytes_limit"] == "0x91c08"
        assert tpl["transactions"] == base["transactions"]


# TEST-MAP: CMM-IN-07
@pytest.mark.atomic_ids("CMM-IN-07")
@pytest.mark.known_ckb_bug("FIND-CH-05")
def test_cmm_in_07_get_block_template_proposals_and_version_silently_dropped(
    params_env: ChainParamsEnv,
) -> None:
    """CMM-IN-07: Locks `FIND-CH-05` — `proposals_limit` and `max_version` silently ignored.

    Source: `tx-pool/src/service.rs:809-813`. If upstream honors `proposals_limit`, `0x0`
    should return `proposals == []`.
    """
    client = params_env.client
    base = assert_jsonrpc_result(client.call_full("get_block_template", []))
    assert (
        len(base["proposals"]) >= 1
    ), "Expected seeded pending_tx in template.proposals"

    for prop_lim in ("0x0", "0x1", "0x5dc", "0x5dd", "0xffffffffffffffff"):
        tpl = assert_jsonrpc_result(
            client.call_full("get_block_template", [None, prop_lim])
        )
        assert tpl["proposals"] == base["proposals"]

    for max_ver in ("0x0", "0x1", "0xffffffff"):
        tpl = assert_jsonrpc_result(
            client.call_full("get_block_template", [None, None, max_ver])
        )
        assert tpl["version"] == "0x0"


# TEST-MAP: CMM-IN-08
@pytest.mark.atomic_ids("CMM-IN-08")
def test_cmm_in_08_get_block_template_invalid_uint_params(
    params_env: ChainParamsEnv,
) -> None:
    """CMM-IN-08: Invalid Uint64 bytes/proposals limits & Uint32 max_version -> -32602."""
    client = params_env.client
    for _, bad_u64 in INVALID_UINT64_CASES:
        assert_jsonrpc_error(client.call_full("get_block_template", [bad_u64]), -32602)
        assert_jsonrpc_error(
            client.call_full("get_block_template", [None, bad_u64]), -32602
        )
    for _, bad_u32 in INVALID_UINT32_CASES:
        assert_jsonrpc_error(
            client.call_full("get_block_template", [None, None, bad_u32]), -32602
        )


# TEST-MAP: CMM-IN-22
@pytest.mark.atomic_ids("CMM-IN-22")
def test_cmm_in_22_process_block_without_verify_types_and_doc_correction(
    params_env: ChainParamsEnv,
) -> None:
    """CMM-IN-22: `process_block_without_verify` takes JSON Block + strict bool (not hex)."""
    client = params_env.client
    # (a) Already-verified canonical block #1 is idempotent Ok(false) -> zero chain mutation.
    for bcast in (False, True):
        res = assert_jsonrpc_result(
            client.call_full(
                "process_block_without_verify", [params_env.small_block_raw, bcast]
            )
        )
        assert res == params_env.small_block_hash

    # (b) Non-bool broadcast rejected with -32602.
    for bad_bool in (None, 0, 1, "true", "false", [], {}):
        assert_jsonrpc_error(
            client.call_full(
                "process_block_without_verify", [params_env.small_block_raw, bad_bool]
            ),
            -32602,
        )

    # (c) Hex string (outdated "in binary" doc comment) or null rejected with -32602.
    small_blk_hex = assert_jsonrpc_result(
        client.call_full("get_block_by_number", ["0x1", "0x0"])
    )
    for bad_data in (small_blk_hex, "0x00", None):
        assert_jsonrpc_error(
            client.call_full("process_block_without_verify", [bad_data, False]), -32602
        )


# TEST-MAP: CMM-IN-23
@pytest.mark.atomic_ids("CMM-IN-23")
def test_cmm_in_23_validation_pipeline_priority_sentinels(
    params_env: ChainParamsEnv,
) -> None:
    """CMM-IN-23: Priority: Serde left->right > HeaderVerifier > ProposalsLimit > Cellbase > DAO."""
    client = params_env.client

    assert_jsonrpc_error(
        client.call_full("submit_block", [123, {"not": "a_block"}]),
        -32602,
        "invalid type",
    )

    wid, base_blk = _build_fresh_valid_block(client, nonce="0x101")
    big_blk = deepcopy(base_blk)
    big_blk["transactions"][0]["witnesses"] = ["0x" + "00" * 600_000]

    unknown_parent_big = deepcopy(big_blk)
    unknown_parent_big["header"]["parent_hash"] = UNKNOWN_H256
    assert_jsonrpc_error(
        client.call_full("submit_block", [wid, unknown_parent_big]), -3, "UnknownParent"
    )

    over_props_big = deepcopy(big_blk)
    over_props_big["proposals"] = [f"0x{i:020x}" for i in range(1501)]
    assert_jsonrpc_error(
        client.call_full("submit_block", [wid, over_props_big]),
        -3,
        "ExceededMaximumProposalsLimit",
    )

    bad_dao_and_wit = deepcopy(base_blk)
    bad_dao_and_wit["header"]["dao"] = ZERO_H256
    bad_dao_and_wit["transactions"][0]["witnesses"] = []
    assert_jsonrpc_error(
        client.call_full("submit_block", [wid, bad_dao_and_wit]), -3, "Cellbase"
    )


# ===========================================================================
# Part 4B: CMM-* Mutating / Block-Advancing Tests (run cleanly after read-only)
# ===========================================================================


# TEST-MAP: CMM-IN-20
@pytest.mark.atomic_ids("CMM-IN-20")
def test_cmm_in_20_block_template_serde_asymmetry_and_required_fields(
    params_env: ChainParamsEnv,
) -> None:
    """CMM-IN-20: BlockTemplate ignores unknown fields; nested Tx/Header deny; missing -> -32602."""
    client = params_env.client
    # Runs before generate_block commits proposed_tx, so seeded_tpl inputs are live.
    seeded_tpl = params_env.template_with_pool_and_uncle
    assert seeded_tpl["transactions"] and seeded_tpl["uncles"]

    dao_full = assert_jsonrpc_result(
        client.call_full("calculate_dao_field", [seeded_tpl])
    )
    assert_wire_h256(dao_full, "calculate_dao_field(full)")

    tpl_no_ext = deepcopy(seeded_tpl)
    tpl_no_ext.pop("extension", None)
    assert (
        assert_jsonrpc_result(client.call_full("calculate_dao_field", [tpl_no_ext]))
        == dao_full
    )

    tpl_extra = deepcopy(seeded_tpl)
    tpl_extra["extra"] = 1
    tpl_extra["cellbase"]["extra"] = 1
    tpl_extra["transactions"][0]["extra"] = 1
    tpl_extra["uncles"][0]["extra"] = 1
    assert (
        assert_jsonrpc_result(client.call_full("calculate_dao_field", [tpl_extra]))
        == dao_full
    )

    bad_nested_tx = deepcopy(seeded_tpl)
    bad_nested_tx["cellbase"]["data"]["extra"] = 1
    bad_nested_hdr = deepcopy(seeded_tpl)
    bad_nested_hdr["uncles"][0]["header"]["extra"] = 1
    for method in ("calculate_dao_field", "generate_block_with_template"):
        assert_jsonrpc_error(
            client.call_full(method, [bad_nested_tx]), -32602, "unknown field"
        )
        assert_jsonrpc_error(
            client.call_full(method, [bad_nested_hdr]), -32602, "unknown field"
        )

    for key in BLOCK_TEMPLATE_REQUIRED_FIELDS:
        mut = deepcopy(seeded_tpl)
        del mut[key]
        for method in ("calculate_dao_field", "generate_block_with_template"):
            assert_jsonrpc_error(client.call_full(method, [mut]), -32602, key)

    live_tpl = deepcopy(client.get_block_template())
    live_tpl["extra"] = 1
    live_tpl["cellbase"]["extra"] = 1
    blk_h = assert_jsonrpc_result(
        client.call_full("generate_block_with_template", [live_tpl])
    )
    assert_wire_h256(blk_h, "generate_block_with_template(extra)")
    wait_tx_pool_synced(client, timeout=10.0)


# TEST-MAP: CMM-IN-04
@pytest.mark.atomic_ids("CMM-IN-04")
def test_cmm_in_04_generate_block_strict_zero_param(
    params_env: ChainParamsEnv,
) -> None:
    """CMM-IN-04: `generate_block` accepts []/UNSET (returns H256) and rejects any args/Map."""
    client = params_env.client
    for bad_p in ([None], [None, None], ["0x", False], ["0x1234"], {}):
        assert_jsonrpc_error(client.call_full("generate_block", bad_p), -32602)

    blk_hash_1 = assert_jsonrpc_result(client.call_full("generate_block", []))
    assert_wire_h256(blk_hash_1, "generate_block([])")
    blk_hash_2 = assert_jsonrpc_result(client.call_full("generate_block", UNSET))
    assert_wire_h256(blk_hash_2, "generate_block(UNSET)")
    assert blk_hash_1 != blk_hash_2
    wait_tx_pool_synced(client, timeout=10.0)


# TEST-MAP: CMM-IN-09
@pytest.mark.atomic_ids("CMM-IN-09")
def test_cmm_in_09_submit_block_work_id_boundaries(params_env: ChainParamsEnv) -> None:
    """CMM-IN-09: `submit_block` accepts any string work_id (unchecked) and rejects non-strings."""
    client = params_env.client
    real_wid, sample_blk = _build_fresh_valid_block(client, nonce="0x200")

    for bad_wid in (None, 0, True, [], {}):
        assert_jsonrpc_error(
            client.call_full("submit_block", [bad_wid, sample_blk]), -32602
        )

    h_real = assert_jsonrpc_result(
        client.call_full("submit_block", [real_wid, sample_blk])
    )
    assert_wire_h256(h_real, "submit_block(real_wid)")
    wait_tx_pool_synced(client, timeout=10.0)

    for idx, work_id in enumerate(
        (real_wid, "0x999999", "", "work_id_example", "\u6d4b\u8bd5-work")
    ):
        _, fresh_blk = _build_fresh_valid_block(client, nonce=hex(0x210 + idx))
        blk_h = assert_jsonrpc_result(
            client.call_full("submit_block", [work_id, fresh_blk])
        )
        assert_wire_h256(blk_h, f"submit_block({work_id!r})")
        wait_tx_pool_synced(client, timeout=10.0)


def _make_block_unknown_field_mutations(
    clean_blk: Dict[str, Any], sample_header: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Build 4 Block payloads injecting an unknown field at Block/Header/Uncle/Tx levels."""
    m_blk = deepcopy(clean_blk)
    m_blk["extra"] = "0x0"

    m_hdr = deepcopy(clean_blk)
    m_hdr["header"]["extra"] = "0x0"

    m_unc = deepcopy(clean_blk)
    m_unc["uncles"] = [
        {"header": deepcopy(sample_header), "proposals": [], "extra": "0x0"}
    ]

    m_tx = deepcopy(clean_blk)
    m_tx["transactions"][0]["extra"] = "0x0"
    return [m_blk, m_hdr, m_unc, m_tx]


# TEST-MAP: CMM-IN-10
@pytest.mark.atomic_ids("CMM-IN-10")
def test_cmm_in_10_block_deny_unknown_fields_and_extension(
    params_env: ChainParamsEnv,
) -> None:
    """CMM-IN-10: Block/Header/Uncle/Tx reject unknown fields; `extension` omit==null vs 32B."""
    client = params_env.client
    block_view = client.get_block(client.get_tip_header()["hash"])
    wid, clean_blk = _build_fresh_valid_block(client, nonce="0x300")

    for method, make_params in (
        ("submit_block", lambda payload: [wid, payload]),
        ("process_block_without_verify", lambda payload: [payload, False]),
    ):
        assert_jsonrpc_error(
            client.call_full(method, make_params(block_view)), -32602, "unknown field"
        )
        for mutated in _make_block_unknown_field_mutations(
            clean_blk, params_env.small_block_raw["header"]
        ):
            assert_jsonrpc_error(
                client.call_full(method, make_params(mutated)), -32602, "unknown field"
            )

    blk_omit_ext = deepcopy(clean_blk)
    blk_omit_ext.pop("extension", None)
    assert_jsonrpc_error(
        client.call_full("submit_block", [wid, blk_omit_ext]), -3, "NoBlockExtension"
    )
    blk_null_ext = deepcopy(clean_blk)
    blk_null_ext["extension"] = None
    assert_jsonrpc_error(
        client.call_full("submit_block", [wid, blk_null_ext]), -3, "NoBlockExtension"
    )
    assert clean_blk.get("extension") is not None
    ok_hash = assert_jsonrpc_result(client.call_full("submit_block", [wid, clean_blk]))
    assert_wire_h256(ok_hash, "submit_block(valid_32b_ext)")
    wait_tx_pool_synced(client, timeout=10.0)


# TEST-MAP: CMM-IN-11
@pytest.mark.atomic_ids("CMM-IN-11")
def test_cmm_in_11_block_missing_fields_and_nested_type_boundaries(
    params_env: ChainParamsEnv,
) -> None:
    """CMM-IN-11: Missing Block/Header fields, Uint128 nonce max/overflow, ProposalShortId."""
    client = params_env.client
    wid, base_blk = _build_fresh_valid_block(client, nonce="0x0")

    for key in ("header", "uncles", "transactions", "proposals"):
        mut = deepcopy(base_blk)
        del mut[key]
        assert_jsonrpc_error(client.call_full("submit_block", [wid, mut]), -32602, key)

    for key in HEADER_REQUIRED_FIELDS:
        mut = deepcopy(base_blk)
        del mut["header"][key]
        assert_jsonrpc_error(client.call_full("submit_block", [wid, mut]), -32602, key)

    mut_ovf = deepcopy(base_blk)
    mut_ovf["header"]["nonce"] = "0x100000000000000000000000000000000"
    assert_jsonrpc_error(client.call_full("submit_block", [wid, mut_ovf]), -32602)

    nested_bad = (
        ("version", "0x100000000"),
        ("compact_target", "0x00"),
        ("timestamp", "0x10000000000000000"),
        ("number", 0),
        ("epoch", "0xg"),
        ("parent_hash", "0x" + "a" * 63),
        ("dao", "0x" + "a" * 65),
    )
    for field_name, bad_val in nested_bad:
        mut = deepcopy(base_blk)
        mut["header"][field_name] = bad_val
        assert_jsonrpc_error(client.call_full("submit_block", [wid, mut]), -32602)

    for _, bad_pid in PROPOSAL_SHORT_ID_INVALID_CASES:
        mut = deepcopy(base_blk)
        mut["proposals"] = [bad_pid]
        assert_jsonrpc_error(client.call_full("submit_block", [wid, mut]), -32602)

    max_u128_hex = "0xffffffffffffffffffffffffffffffff"
    wid_max, blk_max = _build_fresh_valid_block(client, nonce=max_u128_hex)
    blk_h = assert_jsonrpc_result(client.call_full("submit_block", [wid_max, blk_max]))
    assert_wire_h256(blk_h, "submit_block(u128_max_nonce)")
    assert client.get_header(blk_h)["nonce"] == max_u128_hex
    wait_tx_pool_synced(client, timeout=10.0)


# TEST-MAP: CMM-IN-18
@pytest.mark.atomic_ids("CMM-IN-18")
def test_cmm_in_18_generate_epochs_valid_equivalences_and_normalize(
    params_env: ChainParamsEnv,
) -> None:
    """CMM-IN-18: `generate_epochs` 0-loop, fractional advance, normalize(len==0), high-bit."""
    client = params_env.client
    epoch_len = int(client.get_current_epoch()["length"], 16)
    tip_before = client.get_tip_block_number()

    # Zero-loop equivalences: 0, 0+0/1, len==0 & index==5 (normalized to 0), high bits 56..63.
    for zero_enc in ("0x0", "0x10000000000", "0x5000000", "0xff00000000000000"):
        res = assert_jsonrpc_result(client.call_full("generate_epochs", [zero_enc]))
        assert_wire_hex_uint(res, f"generate_epochs({zero_enc})")
        assert client.get_tip_block_number() == tip_before

    # Fractional advancement: 1/epoch_len (+1 block), 2/epoch_len (+2 blocks), high-bit masked +1.
    one_block_frac = hex(pack_epoch_number_with_fraction(0, 1, epoch_len))
    res_one = assert_jsonrpc_result(
        client.call_full("generate_epochs", [one_block_frac])
    )
    assert client.get_tip_block_number() == tip_before + 1
    assert unpack_epoch_number_with_fraction(int(res_one, 16)) == (
        unpack_epoch_number_with_fraction(int(client.get_tip_header()["epoch"], 16))
    )

    two_block_frac = hex(pack_epoch_number_with_fraction(0, 2, epoch_len))
    assert_jsonrpc_result(client.call_full("generate_epochs", [two_block_frac]))
    assert client.get_tip_block_number() == tip_before + 3

    hi_mask_one = hex((0xFF << 56) | pack_epoch_number_with_fraction(0, 1, epoch_len))
    assert_jsonrpc_result(client.call_full("generate_epochs", [hi_mask_one]))
    assert client.get_tip_block_number() == tip_before + 4
    wait_tx_pool_synced(client, timeout=10.0)


# TEST-MAP: CMM-IN-19
@pytest.mark.atomic_ids("CMM-IN-19")
@pytest.mark.known_ckb_bug("FIND-CH-15")
def test_cmm_in_19_generate_epochs_invalid_uint64_and_plus_sign(
    params_env: ChainParamsEnv,
) -> None:
    """CMM-IN-19: Invalid Uint64 rejected (-32602); locks Rust `+` sign acceptance."""
    client = params_env.client
    for _, bad_u64 in INVALID_UINT64_CASES:
        assert_jsonrpc_error(client.call_full("generate_epochs", [bad_u64]), -32602)
    assert_jsonrpc_error(client.call_full("generate_epochs", [None]), -32602)

    tip_before = client.get_tip_block_number()
    epoch_len = int(client.get_current_epoch()["length"], 16)
    res_plus0 = assert_jsonrpc_result(client.call_full("generate_epochs", ["0x+0"]))
    assert_wire_hex_uint(res_plus0, "generate_epochs(0x+0)")
    assert client.get_tip_block_number() == tip_before

    one_blk_hex = hex(pack_epoch_number_with_fraction(0, 1, epoch_len))[2:]
    res_plus_one = assert_jsonrpc_result(
        client.call_full("generate_epochs", [f"0x+{one_blk_hex}"])
    )
    assert_wire_hex_uint(res_plus_one, "generate_epochs(0x+frac)")
    assert client.get_tip_block_number() == tip_before + 1
    wait_tx_pool_synced(client, timeout=10.0)


# TEST-MAP: CMM-IN-21
@pytest.mark.atomic_ids("CMM-IN-21")
def test_cmm_in_21_truncate_h256_case_and_business_rejections(
    params_env: ChainParamsEnv,
) -> None:
    """CMM-IN-21: `truncate` accepts upper/mixed canonical hash; rejects bad H256/unknown/fork."""
    client = params_env.client

    for _, bad_h in INVALID_H256_CASES:
        assert_jsonrpc_error(client.call_full("truncate", [bad_h]), -32602)

    for missing_h in (UNKNOWN_H256, ZERO_H256, ALL_FF_LOWER):
        assert_jsonrpc_error(
            client.call_full("truncate", [missing_h]), -3, "block not found"
        )

    assert_jsonrpc_error(
        client.call_full("truncate", [params_env.fork_block_hash]),
        -3,
        "block not on main chain",
    )

    prev_tip_hash = client.get_tip_header()["hash"]
    prev_tip_num = client.get_tip_block_number()
    new_blk_hash = assert_jsonrpc_result(client.call_full("generate_block", []))
    assert new_blk_hash != prev_tip_hash
    assert client.get_tip_block_number() == prev_tip_num + 1

    upper_target = "0x" + prev_tip_hash[2:].upper()
    assert assert_jsonrpc_result(client.call_full("truncate", [upper_target])) is None
    assert client.get_tip_header()["hash"] == prev_tip_hash

    mixed_target = _mix_hex_case(prev_tip_hash)
    assert assert_jsonrpc_result(client.call_full("truncate", [mixed_target])) is None
    assert client.get_tip_header()["hash"] == prev_tip_hash
    wait_tx_pool_synced(client, timeout=10.0)


# TEST-MAP: CMM-ST-11
@pytest.mark.atomic_ids("CMM-ST-11")
def test_cmm_st_11_mixed_batch_cmm_methods(params_env: ChainParamsEnv) -> None:
    """CMM-ST-11: Mixed 6-item Batch (template, dao, generate_block + 3 invalid -32602)."""
    client = params_env.client
    valid_tpl = client.get_block_template()
    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "get_block_template", "params": []},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "calculate_dao_field",
            "params": [valid_tpl],
        },
        {"jsonrpc": "2.0", "id": 3, "method": "generate_block", "params": []},
        {"jsonrpc": "2.0", "id": 4, "method": "truncate", "params": ["0x123"]},
        {"jsonrpc": "2.0", "id": 5, "method": "generate_epochs", "params": ["0x00"]},
        {"jsonrpc": "2.0", "id": 6, "method": "generate_block", "params": ["extra"]},
    ]
    http_resp = client.call_raw(batch)
    assert http_resp.status_code == 200
    items = http_resp.json()
    assert isinstance(items, list) and len(items) == 6
    by_id = {entry["id"]: entry for entry in items}
    assert set(by_id.keys()) == {1, 2, 3, 4, 5, 6}
    assert_block_template_schema(assert_jsonrpc_result(by_id[1]))
    assert_wire_h256(assert_jsonrpc_result(by_id[2]), "batch_dao")
    assert_wire_h256(assert_jsonrpc_result(by_id[3]), "batch_gen_block")
    for err_id in (4, 5, 6):
        assert_jsonrpc_error(by_id[err_id], -32602)
    wait_tx_pool_synced(client, timeout=10.0)
