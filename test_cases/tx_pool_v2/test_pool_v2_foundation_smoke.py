# pylint: disable=too-many-lines
"""Foundation unit tests and real-node smoke suite for Domain 2 (2.B.0).

Covers offline unit tests, adversarial mutation tests against `tx_pool_asserter`,
and real CKB node smoke tests for `tx_pool_builder`, `tx_pool_asserter`, and the
shared Domain 2 fixtures in `conftest.py`.
"""

from copy import deepcopy
from typing import Any, Dict, List
from unittest.mock import Mock

import pytest

from framework.config import ACCOUNT_PRIVATE_1, ACCOUNT_PRIVATE_2, MINER_PRIVATE_1
from framework.helper.tx_pool_builder import (
    AncestorChainSpec,
    BlockBuildOptions,
    DevGenesisContext,
    InputCell,
    OutputSpec,
    SECP256K1_MAX_WITNESS_BYTES,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_ancestor_chain,
    build_block_from_template,
    build_rbf_replacement_tx,
    build_sized_tx,
    build_transfer_tx,
    calc_tx_hash,
    calc_witness_hash,
    make_output_cell_input,
    make_secp_lock,
    mine_block,
    mine_empty_blocks,
    mine_tx_to_state,
    occupied_capacity,
    pack_transaction,
    private_key_to_lock_arg,
    private_key_to_pubkey,
    proposal_short_id,
    serialized_size_in_block,
    unpack_transaction,
    wait_tx_pool_synced,
)
from framework.light_fixture import assert_jsonrpc_error
from framework.test_node import CkbNode
from framework.tx_pool_asserter import (
    ExpectedTxState,
    PoolSnapshot,
    ReconcileOptions,
    TX_SIZE_LIMIT,
    TxOracleSpec,
    TxPoolAsserter,
    assert_block_template_consistent,
    assert_fee_rate_statistics_consistent,
    assert_pool_snapshot_consistent,
    assert_pool_tx_detail_schema,
    assert_preflight_matches_pool,
    assert_transaction_view_schema,
    assert_tx_schema,
    assert_tx_verbosity_triplet,
    assert_tx_views_reconciled,
    assert_wire_h256,
    assert_wire_hex_bytes,
    assert_wire_hex_uint,
    calc_fee_rate_stats,
    calc_min_fee,
    calc_min_replace_fee,
    calc_tx_weight,
    compare_sort_keys,
    wait_until,
)

# Builder/asserter self-tests, not RPC design-card cases.
pytestmark = [pytest.mark.l0_smoke, pytest.mark.domain_tx_pool]

_DUMMY_TX_HASH = "0x" + "11" * 32
_DUMMY_DEP = {
    "out_point": {"tx_hash": "0x" + "22" * 32, "index": "0x0"},
    "dep_type": "dep_group",
}


def _dummy_input(capacity_ckb: int = 10_000, index: int = 0) -> InputCell:
    lock = make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_1))
    return InputCell(
        tx_hash=_DUMMY_TX_HASH,
        index=index,
        capacity=capacity_ckb * SHANNON_PER_CKB,
        lock=lock,
    )


def _make_chain_pool_snapshot() -> PoolSnapshot:
    """Build a valid 2-tx parent->child PoolSnapshot with complete tx bodies."""
    parent_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[_dummy_input()],
            fee=5_000,
            cell_deps=[_DUMMY_DEP],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    child_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[make_output_cell_input(parent_tx, 0)],
            fee=7_000,
            cell_deps=[_DUMMY_DEP],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    p_hash, c_hash = calc_tx_hash(parent_tx), calc_tx_hash(child_tx)
    p_sz, c_sz = serialized_size_in_block(parent_tx), serialized_size_in_block(child_tx)
    p_cyc, c_cyc = 500_000, 600_000
    tip_hash, ts_ms = "0x" + "cd" * 32, 1_700_000_000_000

    def _view(tx_d: Dict[str, Any], h_str: str, cyc: int, fee: int, mrbf: int):
        return {
            "transaction": {**tx_d, "hash": h_str},
            "cycles": hex(cyc),
            "time_added_to_pool": hex(ts_ms),
            "fee": hex(fee),
            "min_replace_fee": hex(mrbf),
            "tx_status": {
                "status": "pending",
                "block_number": None,
                "block_hash": None,
                "tx_index": None,
                "reason": None,
            },
        }

    return PoolSnapshot(
        tip_header={"hash": tip_hash, "number": "0xf"},
        pool_info={
            "tip_hash": tip_hash,
            "tip_number": "0xf",
            "pending": "0x2",
            "proposed": "0x0",
            "orphan": "0x0",
            "total_tx_size": hex(p_sz + c_sz),
            "total_tx_cycles": hex(p_cyc + c_cyc),
            "min_fee_rate": "0x3e8",
            "min_rbf_rate": "0x5dc",
            "last_txs_updated_at": hex(ts_ms),
            "tx_size_limit": hex(TX_SIZE_LIMIT),
            "max_tx_pool_size": hex(180_000_000),
            "verify_queue_size": "0x0",
        },
        raw_ids={"pending": [c_hash, p_hash], "proposed": []},
        raw_verbose={
            "pending": {
                p_hash: {
                    "cycles": hex(p_cyc),
                    "size": hex(p_sz),
                    "fee": hex(5_000),
                    "ancestors_size": hex(p_sz),
                    "ancestors_cycles": hex(p_cyc),
                    "ancestors_count": "0x1",
                    "timestamp": hex(ts_ms),
                },
                c_hash: {
                    "cycles": hex(c_cyc),
                    "size": hex(c_sz),
                    "fee": hex(7_000),
                    "ancestors_size": hex(p_sz + c_sz),
                    "ancestors_cycles": hex(p_cyc + c_cyc),
                    "ancestors_count": "0x2",
                    "timestamp": hex(ts_ms),
                },
            },
            "proposed": {},
            "conflicted": [],
        },
        details={
            p_hash: {
                "timestamp": hex(ts_ms),
                "entry_status": "pending",
                "rank_in_pending": "0x2",
                "pending_count": "0x2",
                "proposed_count": "0x0",
                "descendants_count": "0x1",
                "ancestors_count": "0x0",
                "score_sortkey": {
                    "fee": hex(5_000),
                    "weight": hex(calc_tx_weight(p_sz, p_cyc)),
                    "ancestors_fee": hex(5_000),
                    "ancestors_weight": hex(calc_tx_weight(p_sz, p_cyc)),
                },
            },
            c_hash: {
                "timestamp": hex(ts_ms),
                "entry_status": "pending",
                "rank_in_pending": "0x1",
                "pending_count": "0x2",
                "proposed_count": "0x0",
                "descendants_count": "0x0",
                "ancestors_count": "0x1",
                "score_sortkey": {
                    "fee": hex(7_000),
                    "weight": hex(calc_tx_weight(c_sz, c_cyc)),
                    "ancestors_fee": hex(12_000),
                    "ancestors_weight": hex(calc_tx_weight(p_sz + c_sz, p_cyc + c_cyc)),
                },
            },
        },
        tx_views={
            p_hash: _view(
                parent_tx,
                p_hash,
                p_cyc,
                5_000,
                calc_min_replace_fee(5_000, 7_000, p_sz, 1_500),
            ),
            c_hash: _view(
                child_tx,
                c_hash,
                c_cyc,
                7_000,
                calc_min_replace_fee(7_000, 0, c_sz, 1_500),
            ),
        },
    )


# ---------------------------------------------------------------------------
# 1. Offline Unit Tests (< 1s, zero CKB binary needed)
# ---------------------------------------------------------------------------


@pytest.mark.foundation
def test_unit_secp256k1_key_derivation_matches_dev_accounts():
    assert (
        private_key_to_pubkey(ACCOUNT_PRIVATE_1).hex()
        == "03fe6c6d09d1a0f70255cddf25c5ed57d41b5c08822ae710dc10f8c88290e0acdf"
    )
    assert (
        private_key_to_lock_arg(ACCOUNT_PRIVATE_1)
        == "0xc8328aabcd9b9e8e64fbc566c4385c3bdeb219d7"
    )
    assert (
        private_key_to_lock_arg(ACCOUNT_PRIVATE_2)
        == "0x470dcdc5e44064909650113a274b3b36aecb6dc7"
    )
    assert (
        private_key_to_lock_arg(MINER_PRIVATE_1)
        == "0x8883a512ee2383c01574a328f60eeccbb4d78240"
    )


@pytest.mark.foundation
def test_unit_molecule_roundtrip_hash_and_size():
    params = TxBuildParams(
        inputs=[_dummy_input()],
        fee=5_000,
        cell_deps=[_DUMMY_DEP],
        private_key=ACCOUNT_PRIVATE_1,
    )
    tx_dict = build_transfer_tx(params)
    packed = pack_transaction(tx_dict)
    assert unpack_transaction(packed) == tx_dict
    assert serialized_size_in_block(tx_dict) == len(packed) + 4

    tx_extra_w = deepcopy(tx_dict)
    tx_extra_w["witnesses"].append("0xdeadbeef")
    assert calc_tx_hash(tx_extra_w) == calc_tx_hash(tx_dict)
    assert calc_witness_hash(tx_extra_w) != calc_witness_hash(tx_dict)
    assert (
        serialized_size_in_block(tx_extra_w) == serialized_size_in_block(tx_dict) + 12
    )


@pytest.mark.foundation
@pytest.mark.parametrize(
    "target_size,pad_via",
    [
        (512_000, "outputs_data"),
        (512_001, "outputs_data"),
        (550_000, "outputs_data"),
        (33_241, "witnesses"),  # delta near 32777 remainder edge
        (512_000, "witnesses"),
        (512_001, "witnesses"),
        (550_000, "witnesses"),
        (512_000, "outputs"),
    ],
)
def test_unit_build_sized_tx_exact_byte_lengths(target_size, pad_via):
    params = TxBuildParams(
        inputs=[_dummy_input(capacity_ckb=10_000_000)],
        fee=target_size * 2,
        cell_deps=[_DUMMY_DEP],
        private_key=ACCOUNT_PRIVATE_1,
    )
    tx_dict = build_sized_tx(params, target_size_in_block=target_size, pad_via=pad_via)
    assert serialized_size_in_block(tx_dict) == target_size
    assert unpack_transaction(pack_transaction(tx_dict)) == tx_dict
    if pad_via == "witnesses":
        for wit in tx_dict["witnesses"]:
            assert len(bytes.fromhex(wit[2:])) <= SECP256K1_MAX_WITNESS_BYTES


@pytest.mark.foundation
def test_unit_capacity_validation_and_multi_output_rbf():
    lock = make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_1))
    assert occupied_capacity({"lock": lock, "type": None}, b"") == 61 * SHANNON_PER_CKB
    assert (
        occupied_capacity({"lock": lock, "type": None}, "0x00") == 62 * SHANNON_PER_CKB
    )

    # 1 Shannon below occupied_capacity raises ValueError
    tight_in = InputCell(_DUMMY_TX_HASH, 0, 61 * SHANNON_PER_CKB, lock)
    with pytest.raises(ValueError, match="occupied_capacity"):
        build_transfer_tx(TxBuildParams(inputs=[tight_in], fee=1, sign=False))

    # 1 byte of outputs_data pushing required capacity above 61 CKB raises ValueError
    exact_61 = InputCell(_DUMMY_TX_HASH, 0, 61 * SHANNON_PER_CKB + 5_000, lock)
    with pytest.raises(ValueError, match="occupied_capacity"):
        build_transfer_tx(
            TxBuildParams(
                inputs=[exact_61], fee=5_000, outputs_data=["0xaa"], sign=False
            )
        )

    # Insufficient capacity for ancestor chain raises ValueError
    with pytest.raises(ValueError, match="occupied_capacity"):
        build_ancestor_chain(
            InputCell(_DUMMY_TX_HASH, 0, 61 * SHANNON_PER_CKB + 7_000, lock),
            AncestorChainSpec(length=2, fee_per_tx=5_000, dep_mode="input"),
        )

    # Multi-output RBF keeps len(outputs) == len(outputs_data) and exact fee delta
    seed = _dummy_input(capacity_ckb=1_000)
    multi_params = TxBuildParams(
        inputs=[seed],
        fee=5_000,
        outputs=[
            OutputSpec(200 * SHANNON_PER_CKB, lock, data="0x11"),
            OutputSpec(800 * SHANNON_PER_CKB - 5_000, lock, data="0x22"),
        ],
        outputs_data=["0x11", "0x22"],
        cell_deps=[_DUMMY_DEP],
        private_key=ACCOUNT_PRIVATE_1,
    )
    orig_tx = build_transfer_tx(multi_params)
    rbf_tx = build_rbf_replacement_tx(multi_params, new_fee=15_000, change_data="0x33")
    assert len(rbf_tx["outputs"]) == len(rbf_tx["outputs_data"]) == 2
    assert rbf_tx["outputs_data"] == ["0x11", "0x33"]
    assert (
        sum(int(o["capacity"], 16) for o in rbf_tx["outputs"]) == seed.capacity - 15_000
    )
    assert calc_tx_hash(rbf_tx) != calc_tx_hash(orig_tx)


@pytest.mark.foundation
def test_unit_cell_dep_chain_exact_fee_without_remainder_leak():
    lock = make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_1))
    # Capacity chosen so (capacity - fee_per_tx) % 3 == 2
    seed = InputCell(_DUMMY_TX_HASH, 0, 1_000 * SHANNON_PER_CKB + 2, lock)
    chain = build_ancestor_chain(
        seed,
        AncestorChainSpec(
            length=3,
            fee_per_tx=5_000,
            dep_mode="cell_dep",
            cell_deps=[_DUMMY_DEP],
            private_key=ACCOUNT_PRIVATE_1,
        ),
    )
    assert len(chain) == 3
    tx0_fee = seed.capacity - sum(int(o["capacity"], 16) for o in chain[0]["outputs"])
    assert tx0_fee == 5_000
    assert chain[1]["cell_deps"][-1]["out_point"]["tx_hash"] == calc_tx_hash(chain[0])
    assert chain[2]["cell_deps"][-1]["out_point"]["tx_hash"] == calc_tx_hash(chain[1])


@pytest.mark.foundation
def test_unit_math_oracles_and_wait_until():
    assert calc_tx_weight(500, 500_000) == 500
    assert calc_tx_weight(500, 3_500_000_000) == 597_000
    assert calc_min_fee(512_000, 1_000) == 512_000
    assert calc_min_replace_fee(5_000, 3_000, 464, 1_500) == 5_000 + 3_000 + 696
    assert calc_fee_rate_stats([]) is None
    assert calc_fee_rate_stats([(1_000, 1_000, 100), (3_000, 1_000, 100)]) == {
        "mean": 2_000,
        "median": 2_000,
    }
    key_hi = {
        "fee": "0x2000",
        "weight": "0x400",
        "ancestors_fee": "0x2000",
        "ancestors_weight": "0x400",
    }
    key_lo = {
        "fee": "0x1000",
        "weight": "0x400",
        "ancestors_fee": "0x1000",
        "ancestors_weight": "0x400",
    }
    assert compare_sort_keys(key_hi, key_lo) > 0
    assert compare_sort_keys(key_lo, key_hi) < 0

    calls = {"count": 0}

    def _ready_on_third():
        calls["count"] += 1
        return "ok" if calls["count"] >= 3 else None

    assert wait_until(_ready_on_third, timeout=1.0, interval=0.005) == "ok"
    with pytest.raises(TimeoutError, match="never ready"):
        wait_until(lambda: False, timeout=0.03, interval=0.01, desc="never ready")


@pytest.mark.foundation
def test_unit_asserter_rejects_trailing_newline_and_unhashable_enums():
    snap = _make_chain_pool_snapshot()
    parent_h = snap.raw_ids["pending"][1]

    # Strict hex uint / bytes / h256 reject trailing newline & malformed values
    for bad_uint in ("0x1_0", "0x01", "0xAB", "0x10000000000000000", "0x1\n"):
        with pytest.raises(AssertionError):
            assert_wire_hex_uint(bad_uint, "uint_test")
    with pytest.raises(AssertionError):
        assert_wire_hex_bytes("0xaa\n", "bytes_test")
    with pytest.raises(AssertionError):
        assert_wire_h256("0x" + "11" * 32 + "\n", "h256_test")
    with pytest.raises(AssertionError, match="exceeds u32"):
        assert_wire_hex_uint("0x100000000", "u32_test", max_bits=32)

    # Unknown or unhashable enum fields raise AssertionError (never TypeError)
    bad_rej = deepcopy(snap.tx_views[parent_h])
    bad_rej["tx_status"]["status"] = "rejected"
    bad_rej["tx_status"]["reason"] = '{"type":"NotARealReject","description":"bad"}'
    with pytest.raises(AssertionError, match="unknown PoolTransactionReject"):
        assert_tx_schema(bad_rej)
    bad_rej["tx_status"]["reason"] = '{"type":[],"description":"bad"}'
    with pytest.raises(AssertionError, match="unknown PoolTransactionReject"):
        assert_tx_schema(bad_rej)
    bad_rej["tx_status"]["status"] = []
    with pytest.raises(AssertionError, match="Invalid tx_status.status"):
        assert_tx_schema(bad_rej)
    bad_detail = deepcopy(snap.details[parent_h])
    bad_detail["entry_status"] = {}
    with pytest.raises(AssertionError, match="bad status"):
        assert_pool_tx_detail_schema(bad_detail)


@pytest.mark.foundation
def test_unit_asserter_detects_schema_uint_reject_and_molecule_mutations():
    snap = _make_chain_pool_snapshot()
    parent_h = snap.raw_ids["pending"][1]

    # Bad Molecule bytes in verbosity=0 raises AssertionError (NOT ValueError)
    fake_rpc = Mock()
    v2_ok = deepcopy(snap.tx_views[parent_h])
    v0_bad = {**v2_ok, "transaction": "0xdeadbeef"}
    v1_ok = {
        **v2_ok,
        "transaction": None,
        "time_added_to_pool": None,
        "fee": None,
        "min_replace_fee": None,
    }
    fake_rpc.get_transaction.side_effect = [v0_bad, v1_ok, v2_ok]
    with pytest.raises(AssertionError, match="Invalid Molecule"):
        assert_tx_verbosity_triplet(fake_rpc, parent_h, "pending")

    # Missing raw["pending"] key raises AssertionError (NOT KeyError)
    bad_raw = deepcopy(snap)
    bad_raw.raw_verbose.pop("pending")
    with pytest.raises(AssertionError):
        TxPoolAsserter(None).assert_all(bad_raw)

    # TransactionView missing required key (e.g. "inputs") raises AssertionError
    missing_inputs = deepcopy(snap.tx_views[parent_h])
    missing_inputs["transaction"].pop("inputs")
    with pytest.raises(AssertionError, match="TransactionView keys mismatch"):
        assert_tx_schema(missing_inputs)

    bad_view_snap = deepcopy(snap)
    bad_view_snap.tx_views[parent_h]["transaction"].pop("inputs")
    with pytest.raises(AssertionError, match="TransactionView keys mismatch"):
        TxPoolAsserter(None).assert_inv_pool_02_views(bad_view_snap, ())

    # Malformed nested tx body (non-dict input) converts TypeError -> AssertionError
    bad_body_snap = deepcopy(snap)
    bad_body_snap.tx_views[parent_h]["transaction"]["inputs"] = [None]
    with pytest.raises(AssertionError):
        TxPoolAsserter(None).assert_inv_pool_02_views(bad_body_snap, ())
    with pytest.raises(AssertionError):
        TxPoolAsserter(None).assert_inv_pool_06_07_ancestors_and_rank(
            bad_body_snap, ReconcileOptions()
        )

    # Non-dict malformed get_block_template / get_block raise AssertionError
    bad_rpc = Mock()
    bad_rpc.get_block_template.return_value = "not-a-dict"
    bad_rpc.get_raw_tx_pool.return_value = {"pending": [], "proposed": []}
    bad_rpc.get_tip_header.return_value = {"hash": "0x" + "11" * 32, "number": "0x1"}
    with pytest.raises(AssertionError):
        assert_block_template_consistent(bad_rpc)
    bad_rpc.get_block.return_value = {"block": None, "cycles": []}
    with pytest.raises(AssertionError):
        TxPoolAsserter(bad_rpc).assert_inv_chain_02_block_cycles("0x" + "11" * 32)


@pytest.mark.foundation
def test_unit_extra_tx_dedupe_and_preflight_invariance():
    # 1. build_block_from_template deduplicates extra_transactions already in template
    tx_a = build_transfer_tx(
        TxBuildParams(inputs=[_dummy_input()], fee=5_000, sign=False)
    )
    tx_a_hash = calc_tx_hash(tx_a)
    template = {
        "cellbase": {"data": {"version": "0x0"}},
        "transactions": [{"hash": tx_a_hash, "data": tx_a}],
        "proposals": [],
        "compact_target": "0x20010000",
        "dao": "0x" + "00" * 32,
        "epoch": "0x0",
        "number": "0x2",
        "parent_hash": "0x" + "11" * 32,
        "current_time": "0x1",
    }
    block = build_block_from_template(
        template,
        BlockBuildOptions(include_transactions=True, extra_transactions=[tx_a, tx_a]),
    )
    assert len(block["transactions"]) == 2

    # 2. assert_preflight_matches_pool catches unrelated tx vanishing during preflight
    snap_before = _make_chain_pool_snapshot()
    snap_after = deepcopy(snap_before)
    dropped_h = snap_after.raw_ids["pending"].pop()
    snap_after.raw_verbose["pending"].pop(dropped_h)
    snap_after.pool_info["pending"] = hex(len(snap_after.raw_ids["pending"]))
    preflight_rpc = Mock()
    preflight_rpc.tx_pool_info.side_effect = [
        snap_before.pool_info,
        snap_after.pool_info,
    ]
    preflight_rpc.get_raw_tx_pool.side_effect = [
        snap_before.raw_ids,
        snap_before.raw_verbose,
        snap_after.raw_ids,
        snap_after.raw_verbose,
    ]
    preflight_rpc.test_tx_pool_accept.return_value = {
        "cycles": "0x100",
        "fee": "0x1388",
    }
    with pytest.raises(AssertionError, match="mutated"):
        assert_preflight_matches_pool(preflight_rpc, tx_a)


def _build_65_io_pending_mock(bad_kind: str):
    lock = make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_1))
    big_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[
                InputCell(_DUMMY_TX_HASH, i, 200 * SHANNON_PER_CKB, lock)
                for i in range(65)
            ],
            fee=5_000,
            outputs=[OutputSpec(200 * SHANNON_PER_CKB, lock) for _ in range(64)]
            + [OutputSpec(200 * SHANNON_PER_CKB - 5_000, lock)],
            sign=False,
        )
    )
    big_h = calc_tx_hash(big_tx)
    big_sz = serialized_size_in_block(big_tx)
    big_w = calc_tx_weight(big_sz, 1_000)
    raw_hex = "0x" + pack_transaction(big_tx).hex()
    tip_h = "0x" + "11" * 32
    v2_view = {
        "transaction": assert_transaction_view_schema({**big_tx, "hash": big_h}),
        "cycles": "0x3e8",
        "time_added_to_pool": "0x10",
        "fee": "0x1388",
        "min_replace_fee": hex(calc_min_replace_fee(5_000, 0, big_sz, 1_500)),
        "tx_status": {
            "status": "pending",
            "block_number": None,
            "block_hash": None,
            "tx_index": None,
            "reason": None,
        },
    }
    unknown_view = {
        "transaction": None,
        "cycles": None,
        "time_added_to_pool": None,
        "fee": None,
        "min_replace_fee": None,
        "tx_status": {
            "status": "unknown",
            "block_number": None,
            "block_hash": None,
            "tx_index": None,
            "reason": None,
        },
    }

    def _get_tx(_h: str, ver: str, only_committed: bool):
        if only_committed:
            return unknown_view
        if ver == "0x0":
            return {**v2_view, "transaction": raw_hex}
        if ver == "0x1":
            return {
                **v2_view,
                "transaction": None,
                "time_added_to_pool": None,
                "fee": None,
                "min_replace_fee": None,
            }
        return v2_view

    def _live_cell(idx_hex: str, tx_h: str, _with_data: bool, inc_pool: bool):
        idx = int(idx_hex, 16)
        if tx_h == _DUMMY_TX_HASH:
            if bad_kind == "input64" and idx == 64 and inc_pool:
                return {"status": "live"}
            return {"status": "unknown" if inc_pool else "live"}
        if bad_kind == "output16" and idx == 16 and inc_pool:
            return {"status": "unknown"}
        return {"status": "live" if inc_pool else "unknown"}

    client = Mock()
    client.get_tip_header.return_value = {"hash": tip_h, "number": "0x1"}
    client.tx_pool_info.return_value = {
        "tip_hash": tip_h,
        "tip_number": "0x1",
        "pending": "0x1",
        "proposed": "0x0",
        "orphan": "0x0",
        "total_tx_size": hex(big_sz),
        "total_tx_cycles": "0x3e8",
        "min_fee_rate": "0x3e8",
        "min_rbf_rate": "0x5dc",
        "last_txs_updated_at": "0x10",
        "tx_size_limit": hex(TX_SIZE_LIMIT),
        "max_tx_pool_size": "0x1000000",
        "verify_queue_size": "0x0",
    }
    entry = {
        "cycles": "0x3e8",
        "size": hex(big_sz),
        "fee": "0x1388",
        "ancestors_size": hex(big_sz),
        "ancestors_cycles": "0x3e8",
        "ancestors_count": "0x1",
        "timestamp": "0x10",
    }
    client.get_raw_tx_pool.side_effect = lambda verbose=False: (
        {"pending": {big_h: entry}, "proposed": {}, "conflicted": []}
        if verbose
        else {"pending": [big_h], "proposed": []}
    )
    client.get_pool_tx_detail_info.return_value = {
        "timestamp": "0x10",
        "entry_status": "pending",
        "rank_in_pending": "0x1",
        "pending_count": "0x1",
        "proposed_count": "0x0",
        "descendants_count": "0x0",
        "ancestors_count": "0x0",
        "score_sortkey": {
            "fee": "0x1388",
            "weight": hex(big_w),
            "ancestors_fee": "0x1388",
            "ancestors_weight": hex(big_w),
        },
    }
    client.get_transaction.side_effect = _get_tx
    client.get_live_cell_with_include_tx_pool.side_effect = _live_cell
    return client, big_h


@pytest.mark.foundation
def test_unit_live_cells_65_inputs_outputs_no_truncation():
    """Verify full input/output live_cell checks catch input[64] and output[16]."""
    ok_client, big_h = _build_65_io_pending_mock("none")
    assert_tx_views_reconciled(ok_client, big_h, ExpectedTxState("pending"))

    for bad_kind in ("input64", "output16"):
        bad_client, tx_h = _build_65_io_pending_mock(bad_kind)
        with pytest.raises(AssertionError):
            assert_tx_views_reconciled(bad_client, tx_h, ExpectedTxState("pending"))

    # Explicit opt-in sampling skips index 16 when caller passes max_live_cell_checks=10
    sampled_client, tx_h = _build_65_io_pending_mock("output16")
    assert_tx_views_reconciled(
        sampled_client,
        tx_h,
        ExpectedTxState("pending", max_live_cell_checks=10),
    )


@pytest.mark.foundation
def test_unit_asserter_detects_graph_rbf_forged_and_committed_mutations():
    snap = _make_chain_pool_snapshot()
    child_h, parent_h = snap.raw_ids["pending"][0], snap.raw_ids["pending"][1]
    asserter = TxPoolAsserter(rpc_client=None)
    asserter.assert_all(snap)

    # 1. Tampered child ancestors_size / ancestors_cycles / ancestors_fee (+1) caught!
    for field_name, target in (
        ("ancestors_size", "raw"),
        ("ancestors_cycles", "raw"),
        ("ancestors_fee", "score"),
    ):
        mutated = deepcopy(snap)
        if target == "raw":
            val = int(mutated.raw_verbose["pending"][child_h][field_name], 16)
            mutated.raw_verbose["pending"][child_h][field_name] = hex(val + 1)
            mutated.details[child_h]["score_sortkey"]["ancestors_weight"] = hex(
                calc_tx_weight(
                    int(mutated.raw_verbose["pending"][child_h]["ancestors_size"], 16),
                    int(
                        mutated.raw_verbose["pending"][child_h]["ancestors_cycles"], 16
                    ),
                )
            )
        else:
            val = int(mutated.details[child_h]["score_sortkey"][field_name], 16)
            mutated.details[child_h]["score_sortkey"][field_name] = hex(val + 1)
        with pytest.raises(AssertionError, match=field_name):
            asserter.assert_inv_pool_06_07_ancestors_and_rank(
                mutated, ReconcileOptions()
            )

    # 2. Tampered parent min_replace_fee (+1) caught WITHOUT passing manual specs!
    bad_rbf = deepcopy(snap)
    bad_rbf.tx_views[parent_h]["min_replace_fee"] = hex(
        int(bad_rbf.tx_views[parent_h]["min_replace_fee"], 16) + 1
    )
    with pytest.raises(AssertionError, match="min_replace_fee mismatch"):
        asserter.assert_inv_pool_03_rbf(bad_rbf, ())

    # 3. u64 overflow in min_replace_fee accepts None and rejects non-None
    ovf_snap = deepcopy(snap)
    ovf_snap.pool_info["min_rbf_rate"] = hex((1 << 64) - 1)
    ovf_snap.raw_verbose["pending"][parent_h]["fee"] = hex((1 << 64) - 1)
    ovf_snap.raw_verbose["pending"][child_h]["fee"] = hex((1 << 64) - 1)
    ovf_snap.tx_views[parent_h]["min_replace_fee"] = None
    ovf_snap.tx_views[child_h]["min_replace_fee"] = None
    asserter.assert_inv_pool_03_rbf(ovf_snap, ())
    ovf_snap.tx_views[parent_h]["min_replace_fee"] = "0x1"
    with pytest.raises(AssertionError, match="u64 overflow"):
        asserter.assert_inv_pool_03_rbf(ovf_snap, ())

    # 4. Out-of-pool forged pending view caught by assert_inv_pool_02_views
    forged = deepcopy(snap)
    ghost = "0x" + "ee" * 32
    forged.tx_views[ghost] = deepcopy(snap.tx_views[parent_h])
    with pytest.raises(AssertionError, match="Out-of-pool"):
        asserter.assert_inv_pool_02_views(forged, ())

    # 5. Committed block pointing to unrelated block or extra cycles caught
    fake_client = Mock()
    blk_h = "0x" + "33" * 32
    cb_tx_view = {
        "hash": "0x" + "44" * 32,
        "version": "0x0",
        "cell_deps": [],
        "header_deps": [],
        "inputs": [],
        "outputs": [],
        "outputs_data": [],
        "witnesses": [],
    }
    fake_client.get_block_hash.return_value = blk_h
    fake_client.get_block.return_value = {
        "block": {
            "header": {"hash": blk_h, "number": "0x2"},
            "transactions": [cb_tx_view],
        },
        "cycles": ["0x10"],  # extra cycle entry for 1-tx block!
    }
    with pytest.raises(AssertionError, match="block cycles len mismatch"):
        TxPoolAsserter(fake_client).assert_inv_chain_02_block_cycles(blk_h, parent_h)

    fake_client.get_block.return_value["cycles"] = []
    fake_client.get_transaction.return_value = {
        "transaction": cb_tx_view,
        "cycles": None,
        "time_added_to_pool": None,
        "fee": None,
        "min_replace_fee": None,
        "tx_status": {
            "status": "committed",
            "block_number": "0x2",
            "block_hash": blk_h,
            "tx_index": "0x0",
            "reason": None,
        },
    }
    with pytest.raises(AssertionError, match="missing from block"):
        TxPoolAsserter(fake_client).assert_inv_chain_02_block_cycles(blk_h, parent_h)


# ---------------------------------------------------------------------------
# 2. Real CKB Node Smoke Tests (shared 15-block node + pair + factory)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", name="smoke_wallet_cells")
def fixture_smoke_wallet_cells(
    pool_single_node: CkbNode,
    pool_dev_context: DevGenesisContext,
) -> List[InputCell]:
    """Split genesis account1 cell once into independent funded cells for smoke tests."""
    client = pool_single_node.getClient()
    lock = pool_dev_context.account1_cell.lock
    split_count = 8
    chunk_cap = 1_000_000 * SHANNON_PER_CKB
    fee = 10_000
    change_cap = pool_dev_context.account1_cell.capacity - split_count * chunk_cap - fee
    outputs = [OutputSpec(capacity=chunk_cap, lock=lock) for _ in range(split_count)]
    outputs.append(OutputSpec(capacity=change_cap, lock=lock))
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[pool_dev_context.account1_cell],
            fee=fee,
            outputs=outputs,
            cell_deps=[pool_dev_context.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx_hash = client.send_transaction(split_tx, "passthrough")
    assert tx_hash == calc_tx_hash(split_tx)
    mine_tx_to_state(client, tx_hash, "committed")
    return [make_output_cell_input(split_tx, idx) for idx in range(split_count)]


# TEST-MAP: GT-OUT-03
# TEST-MAP: TPO-OUT-01
# TEST-MAP: TPQ-OUT-18
@pytest.mark.atomic_ids("GT-OUT-03", "TPO-OUT-01", "TPQ-OUT-18")
def test_real_node_pure_python_tx_full_lifecycle(
    pool_single_node: CkbNode,
    pool_dev_context: DevGenesisContext,
    pool_asserter: TxPoolAsserter,
    smoke_wallet_cells: List[InputCell],
):
    """1. 构造独立签名交易，在提交前确认各视图均为未知。
    2. 预检后实发，核对原始字节及提案、池和上链视图。
    """
    # 1. 构造独立签名交易，在提交前确认各视图均为未知。
    client = pool_single_node.getClient()
    fee = 6_000
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[smoke_wallet_cells[0]],
            fee=fee,
            cell_deps=[pool_dev_context.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    expected_size = serialized_size_in_block(tx_dict)
    expected_raw_hex = "0x" + pack_transaction(tx_dict).hex()

    assert_tx_views_reconciled(client, calc_tx_hash(tx_dict), "unknown")

    # 2. 预检后实发，核对原始字节及提案、池和上链视图。
    rpc_hash, accept = assert_preflight_matches_pool(client, tx_dict)
    assert (
        client.get_transaction(rpc_hash, "0x0", False)["transaction"]
        == expected_raw_hex
    )
    wait_until(
        lambda: proposal_short_id(rpc_hash) in client.get_block_template()["proposals"],
        timeout=5.0,
        desc="block template proposal refresh",
    )
    assert_block_template_consistent(
        client, expected_empty=False, watch_hashes=[rpc_hash]
    )

    snap = assert_tx_views_reconciled(
        client,
        rpc_hash,
        ExpectedTxState(status="pending", fee=fee, size_in_block=expected_size),
    )
    pool_asserter.assert_all(
        snap,
        specs=[TxOracleSpec(rpc_hash, expected_size, fee, expected_bucket="pending")],
    )

    mine_tx_to_state(client, rpc_hash, "gap")
    assert_tx_views_reconciled(
        client,
        rpc_hash,
        ExpectedTxState(status="gap", fee=fee, size_in_block=expected_size),
    )

    mine_tx_to_state(client, rpc_hash, "proposed")
    assert_tx_views_reconciled(
        client,
        rpc_hash,
        ExpectedTxState(status="proposed", fee=fee, size_in_block=expected_size),
    )

    mine_tx_to_state(client, rpc_hash, "committed")
    expected_cycles = int(accept["cycles"], 16)
    assert_tx_views_reconciled(
        client,
        rpc_hash,
        ExpectedTxState(
            status="committed",
            cycles=expected_cycles,
            size_in_block=expected_size,
        ),
    )
    with pytest.raises(AssertionError, match="cycles mismatch"):
        assert_tx_views_reconciled(
            client,
            rpc_hash,
            ExpectedTxState(status="committed", cycles=expected_cycles - 1),
        )
    assert_fee_rate_statistics_consistent(client)


# TEST-MAP: STX-ST-02
# TEST-MAP: GT-OUT-17
# TEST-MAP: GT-OUT-15
@pytest.mark.atomic_ids("STX-ST-02", "GT-OUT-17", "GT-OUT-15")
def test_real_node_parent_child_live_cells_and_multi_output_rbf(
    pool_single_node: CkbNode,
    pool_dev_context: DevGenesisContext,
    pool_asserter: TxPoolAsserter,
    smoke_wallet_cells: List[InputCell],
):
    """1. 将双输出父交易与消费其首个输出的子交易入池。
    2. 按父子包总费用计算替换门槛，核对两笔拒绝原因和清池结果。
    """
    # 1. 将双输出父交易与消费其首个输出的子交易入池。
    client = pool_single_node.getClient()
    lock = pool_dev_context.account1_cell.lock
    parent_params = TxBuildParams(
        inputs=[smoke_wallet_cells[1]],
        fee=5_000,
        outputs=[
            OutputSpec(500_000 * SHANNON_PER_CKB, lock, data="0x01"),
            OutputSpec(500_000 * SHANNON_PER_CKB - 5_000, lock, data="0x02"),
        ],
        outputs_data=["0x01", "0x02"],
        cell_deps=[pool_dev_context.secp256k1_dep_group],
        private_key=ACCOUNT_PRIVATE_1,
    )
    parent_tx = build_transfer_tx(parent_params)
    parent_hash = client.send_transaction(parent_tx, "passthrough")
    child_hash = client.send_transaction(
        build_transfer_tx(
            TxBuildParams(
                inputs=[make_output_cell_input(parent_tx, 0)],
                fee=7_000,
                cell_deps=[pool_dev_context.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        ),
        "passthrough",
    )

    # Reconcile BOTH parent (output[0] spent by child, output[1] live) and child
    assert_tx_views_reconciled(client, parent_hash, "pending")
    assert_tx_views_reconciled(client, child_hash, "pending")

    # 2. 按父子包总费用计算替换门槛，核对两笔拒绝原因和清池结果。
    probe_size = serialized_size_in_block(
        build_rbf_replacement_tx(parent_params, new_fee=20_000, change_data="0xaa")
    )
    exact_rbf_fee = calc_min_replace_fee(
        5_000, 7_000, probe_size, int(client.tx_pool_info()["min_rbf_rate"], 16)
    )
    rbf_tx = build_rbf_replacement_tx(
        parent_params, new_fee=exact_rbf_fee, change_data="0xaa"
    )
    rbf_hash = client.send_transaction(rbf_tx, "passthrough")
    assert_tx_views_reconciled(
        client,
        rbf_hash,
        ExpectedTxState(
            status="pending",
            fee=exact_rbf_fee,
            size_in_block=serialized_size_in_block(rbf_tx),
        ),
    )
    pool_asserter.assert_inv_pool_05_reject_boundary(
        parent_hash, expect_recorded=True, expect_type="RBFRejected"
    )
    pool_asserter.assert_inv_pool_05_reject_boundary(
        child_hash, expect_recorded=True, expect_type="RBFRejected"
    )
    client.clear_tx_pool()
    wait_until(
        lambda: not client.get_block_template()["proposals"]
        and not client.get_block_template()["transactions"],
        timeout=10.0,
        interval=0.05,
        desc="block template reset after clear_tx_pool",
    )
    assert_block_template_consistent(client, expected_empty=True)
    assert_tx_verbosity_triplet(client, rbf_hash, "unknown")


# TEST-MAP: TPQ-OUT-18
@pytest.mark.atomic_ids("TPQ-OUT-18")
def test_real_node_mine_empty_blocks_with_proposed_data_tx(
    pool_single_node: CkbNode,
    pool_dev_context: DevGenesisContext,
    smoke_wallet_cells: List[InputCell],
):
    """1. 带数据的交易进入提案期后挖空块，核对仍为已提案。
    2. 把已提案交易再次放入模板，核对去重后的上链结果。
    """
    # 1. 带数据的交易进入提案期后挖空块，核对仍为已提案。
    client = pool_single_node.getClient()
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[smoke_wallet_cells[2]],
            fee=10_000,
            outputs_data=["0x" + "ab" * 128],
            cell_deps=[pool_dev_context.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx_hash = client.send_transaction(tx_dict, "passthrough")
    mine_tx_to_state(client, tx_hash, "proposed")
    tip_before = client.get_tip_block_number()

    mine_empty_blocks(client, 1)
    assert client.get_tip_block_number() == tip_before + 1
    assert client.get_pool_tx_detail_info(tx_hash)["entry_status"] == "proposed"

    assert_tx_views_reconciled(client, tx_hash, "proposed")

    # 2. 把已提案交易再次放入模板，核对去重后的上链结果。
    mine_block(
        client,
        BlockBuildOptions(include_transactions=True, extra_transactions=[tx_dict]),
    )
    assert_tx_views_reconciled(client, tx_hash, ExpectedTxState(status="committed"))


def _commit_tx_via_submit_block(client: Any, tx_dict: Dict[str, Any]) -> str:
    tx_hash = calc_tx_hash(tx_dict)
    mine_block(
        client,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[proposal_short_id(tx_hash)],
        ),
    )
    mine_empty_blocks(client, 1)
    mine_block(
        client,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_transactions=[tx_dict],
        ),
    )
    return tx_hash


# TEST-MAP: TPQ-SC-01
# TEST-MAP: STX-SC-02
# TEST-MAP: GT-SC-03
@pytest.mark.atomic_ids("TPQ-SC-01", "STX-SC-02", "GT-SC-03")
def test_real_node_sized_tx_outputs_data_and_witnesses_secp256k1(
    pool_single_node: CkbNode,
    pool_dev_context: DevGenesisContext,
    smoke_wallet_cells: List[InputCell],
):
    """1. 分别用输出数据和见证填满交易池的单笔大小上限，逐笔对账。
    2. 多一个字节时应拒绝入池，但可直接随合法区块上链。
    3. 直接打包 550000 字节交易，按提交原文验证已确认交易字节。
    """
    # 1. 分别用输出数据和见证填满交易池的单笔大小上限，逐笔对账。
    client = pool_single_node.getClient()
    dep = [pool_dev_context.secp256k1_dep_group]

    for cell_idx, pad_via in ((3, "outputs_data"), (4, "witnesses")):
        tx_512k = build_sized_tx(
            TxBuildParams(
                inputs=[smoke_wallet_cells[cell_idx]],
                fee=TX_SIZE_LIMIT * 2,
                cell_deps=dep,
                private_key=ACCOUNT_PRIVATE_1,
            ),
            target_size_in_block=TX_SIZE_LIMIT,
            pad_via=pad_via,
        )
        tx_h = client.send_transaction(tx_512k, "passthrough")
        snap = assert_pool_snapshot_consistent(client)
        assert int(snap.raw_verbose["pending"][tx_h]["size"], 16) == TX_SIZE_LIMIT
        assert client.remove_transaction(tx_h) is True

    # 2. 多一个字节时应拒绝入池，但可直接随合法区块上链。
    tx_512001 = build_sized_tx(
        TxBuildParams(
            inputs=[smoke_wallet_cells[5]],
            fee=600_000 * 2,
            cell_deps=dep,
            private_key=ACCOUNT_PRIVATE_1,
        ),
        target_size_in_block=TX_SIZE_LIMIT + 1,
        pad_via="witnesses",
    )
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_512001, "passthrough"]), -1110
    )
    assert_tx_views_reconciled(
        client, _commit_tx_via_submit_block(client, tx_512001), "committed"
    )

    # 3. 直接打包 550000 字节交易，按提交原文验证已确认交易字节。
    tx_550k = build_sized_tx(
        TxBuildParams(
            inputs=[smoke_wallet_cells[6]],
            fee=600_000 * 2,
            cell_deps=dep,
            private_key=ACCOUNT_PRIVATE_1,
        ),
        target_size_in_block=550_000,
        pad_via="witnesses",
    )
    large_hash = _commit_tx_via_submit_block(client, tx_550k)
    assert_tx_views_reconciled(client, large_hash, "committed")
    assert (
        client.get_transaction(large_hash, "0x0", True)["transaction"]
        == "0x" + pack_transaction(tx_550k).hex()
    )


# TEST-MAP: TPQ-CFG-04
@pytest.mark.atomic_ids("TPQ-CFG-04")
def test_real_node_custom_factory_genesis_zero_sync(pool_node_factory):
    """1. 在创世高度启动最低费率与替换费率相等的节点。
    2. 核对自定义费率原样回显和空池状态。
    """
    # 1. 在创世高度启动最低费率与替换费率相等的节点。
    custom_node = pool_node_factory(
        name="pool_v2_custom_rbf_off",
        premine_blocks=0,
        ckb_config_overrides={
            "ckb_tx_pool_min_fee_rate": 2000,
            "ckb_tx_pool_min_rbf_rate": 2000,
        },
        wait_indexer=False,
    )
    client = custom_node.getClient()
    assert wait_tx_pool_synced(client, timeout=5.0) == 0

    # 2. 核对自定义费率原样回显和空池状态。
    info: Dict[str, str] = client.tx_pool_info()
    assert int(info["min_fee_rate"], 16) == 2000
    assert int(info["min_rbf_rate"], 16) == 2000
    assert_pool_snapshot_consistent(client)


# TEST-MAP: TPQ-OUT-10
@pytest.mark.atomic_ids("TPQ-OUT-10")
def test_real_node_pair_fixture_synced(pool_node_pair):
    """1. 在高度 15 核对双节点链尖和交易池基线。
    2. 推进一个空块，等待两端交易池追平，再与各自链尖逐字段比对。
    """
    # 1. 在高度 15 核对双节点链尖和交易池基线。
    node_a, node_b = pool_node_pair
    client_a, client_b = node_a.getClient(), node_b.getClient()
    assert client_a.get_tip_block_number() == 15
    assert client_b.get_tip_block_number() == 15
    assert client_a.get_tip_header()["hash"] == client_b.get_tip_header()["hash"]
    assert_pool_snapshot_consistent(client_a)
    assert_pool_snapshot_consistent(client_b)

    # 2. 推进一个空块，等待两端交易池追平，再与各自链尖逐字段比对。
    mine_empty_blocks(client_a, 1)
    tip = client_a.get_tip_header()
    assert int(tip["number"], 16) == 16
    wait_until(
        lambda: client_b.tx_pool_info()["tip_hash"] == tip["hash"],
        timeout=15.0,
        interval=0.05,
        desc="pool tip synced after empty block",
    )
    for client in (client_a, client_b):
        info = client.tx_pool_info()
        assert info["tip_hash"] == client.get_tip_header()["hash"] == tip["hash"]
        assert info["tip_number"] == client.get_tip_header()["number"] == tip["number"]
