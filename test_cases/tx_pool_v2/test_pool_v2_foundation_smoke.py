"""Foundation unit tests and real-node smoke suite for Domain 2 (2.B.0).

Verifies:
1. Offline unit tests (< 1s):
   - Pure-Python secp256k1 key derivation against dev-chain pre-funded accounts
   - Molecule Transaction pack/unpack round-trip, `calc_tx_hash`, and
     `serialized_size_in_block`
   - Exact byte-length transaction padding (`512_000`, `512_001`, `550_000`) via
     `outputs_data`, `witnesses`, and `outputs`
   - RBF replacement & ancestor chain builders (`input` and `cell_dep` modes)
   - Independent math oracles (`calc_tx_weight`, `calc_min_replace_fee`,
     `calc_fee_rate_stats`, `compare_sort_keys`)
   - Negative mutation tests confirming `tx_pool_asserter` catches corrupted
     schemas, mismatched totals, off-by-1 violations, bad ranks, and bad RBF fees
2. Real CKB node smoke tests (<= 10s):
   - Pure-Python signed transfer -> `send_transaction` -> exact hash, size, and
     `verbosity="0x0"` byte equality -> full `pending -> gap -> proposed -> committed`
     multi-view reconciliation
   - Ancestor chain + RBF replacement reconciliation (`min_replace_fee`, off-by-1
     `ancestors_count`, `rejected` JSON `reason`, `only_committed=True` masking)
   - Exact `512_000`-byte transaction acceptance and `size == 512_000` check
   - Custom config `pool_node_factory` lifecycle & RBF-disabled verification
"""

from copy import deepcopy
from typing import Dict, List

import pytest

from framework.config import ACCOUNT_PRIVATE_1, ACCOUNT_PRIVATE_2, MINER_PRIVATE_1
from framework.helper.tx_pool_builder import (
    AncestorChainSpec,
    DevGenesisContext,
    InputCell,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_ancestor_chain,
    build_rbf_replacement_tx,
    build_sized_tx,
    build_transfer_tx,
    calc_tx_hash,
    calc_witness_hash,
    make_output_cell_input,
    make_secp_lock,
    mine_tx_to_state,
    pack_transaction,
    private_key_to_lock_arg,
    private_key_to_pubkey,
    serialized_size_in_block,
    unpack_transaction,
)
from framework.test_node import CkbNode
from framework.tx_pool_asserter import (
    ExpectedTxState,
    PoolSnapshot,
    ReconcileOptions,
    TX_SIZE_LIMIT,
    TxOracleSpec,
    TxPoolAsserter,
    assert_pool_snapshot_consistent,
    assert_tx_schema,
    assert_tx_verbosity_triplet,
    assert_tx_views_reconciled,
    assert_wire_hex_uint,
    calc_fee_rate_stats,
    calc_min_fee,
    calc_min_replace_fee,
    calc_tx_weight,
    compare_sort_keys,
    wait_until,
)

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


def _make_valid_pool_snapshot() -> PoolSnapshot:
    tx_hash = "0x" + "ab" * 32
    tip_hash = "0x" + "cd" * 32
    size = 464
    cycles = 500_000
    fee = 5_000
    timestamp_ms = 1_700_000_000_000
    min_rbf = calc_min_replace_fee(fee, 0, size, 1_500)
    weight = calc_tx_weight(size, cycles)
    entry = {
        "cycles": hex(cycles),
        "size": hex(size),
        "fee": hex(fee),
        "ancestors_size": hex(size),
        "ancestors_cycles": hex(cycles),
        "ancestors_count": "0x1",
        "timestamp": hex(timestamp_ms),
    }
    detail = {
        "timestamp": hex(timestamp_ms),
        "entry_status": "pending",
        "rank_in_pending": "0x1",
        "pending_count": "0x1",
        "proposed_count": "0x0",
        "descendants_count": "0x0",
        "ancestors_count": "0x0",
        "score_sortkey": {
            "fee": hex(fee),
            "weight": hex(weight),
            "ancestors_fee": hex(fee),
            "ancestors_weight": hex(weight),
        },
    }
    tx_view = {
        "transaction": {"hash": tx_hash},
        "cycles": hex(cycles),
        "time_added_to_pool": hex(timestamp_ms),
        "fee": hex(fee),
        "min_replace_fee": hex(min_rbf),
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
            "pending": "0x1",
            "proposed": "0x0",
            "orphan": "0x0",
            "total_tx_size": hex(size),
            "total_tx_cycles": hex(cycles),
            "min_fee_rate": "0x3e8",
            "min_rbf_rate": "0x5dc",
            "last_txs_updated_at": hex(timestamp_ms),
            "tx_size_limit": hex(TX_SIZE_LIMIT),
            "max_tx_pool_size": hex(180_000_000),
            "verify_queue_size": "0x0",
        },
        raw_ids={"pending": [tx_hash], "proposed": []},
        raw_verbose={"pending": {tx_hash: entry}, "proposed": {}, "conflicted": []},
        details={tx_hash: detail},
        tx_views={tx_hash: tx_view},
    )


# ---------------------------------------------------------------------------
# 1. Offline Unit Tests (< 1s, zero CKB binary needed)
# ---------------------------------------------------------------------------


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


@pytest.mark.parametrize(
    "target_size,pad_via",
    [
        (512_000, "outputs_data"),
        (512_001, "outputs_data"),
        (550_000, "outputs_data"),
        (512_000, "witnesses"),
        (512_001, "witnesses"),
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


def test_unit_rbf_and_ancestor_chain_builders():
    seed = _dummy_input(capacity_ckb=100_000)
    params = TxBuildParams(
        inputs=[seed],
        fee=5_000,
        cell_deps=[_DUMMY_DEP],
        private_key=ACCOUNT_PRIVATE_1,
    )
    orig_tx = build_transfer_tx(params)
    rbf_tx = build_rbf_replacement_tx(params, new_fee=12_000, change_data="0x01")
    assert calc_tx_hash(rbf_tx) != calc_tx_hash(orig_tx)
    assert rbf_tx["inputs"] == orig_tx["inputs"]
    assert (
        int(orig_tx["outputs"][0]["capacity"], 16)
        - int(rbf_tx["outputs"][0]["capacity"], 16)
        == 7_000
    )

    in_chain = build_ancestor_chain(
        seed,
        AncestorChainSpec(
            length=3,
            fee_per_tx=5_000,
            dep_mode="input",
            cell_deps=[_DUMMY_DEP],
            private_key=ACCOUNT_PRIVATE_1,
        ),
    )
    assert len(in_chain) == 3
    assert in_chain[1]["inputs"][0]["previous_output"]["tx_hash"] == calc_tx_hash(
        in_chain[0]
    )
    assert in_chain[2]["inputs"][0]["previous_output"]["tx_hash"] == calc_tx_hash(
        in_chain[1]
    )

    dep_chain = build_ancestor_chain(
        seed,
        AncestorChainSpec(
            length=3,
            fee_per_tx=5_000,
            dep_mode="cell_dep",
            cell_deps=[_DUMMY_DEP],
            private_key=ACCOUNT_PRIVATE_1,
        ),
    )
    assert len(dep_chain) == 3
    assert dep_chain[1]["cell_deps"][-1]["out_point"]["tx_hash"] == calc_tx_hash(
        dep_chain[0]
    )
    assert dep_chain[2]["cell_deps"][-1]["out_point"]["tx_hash"] == calc_tx_hash(
        dep_chain[1]
    )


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


def test_unit_asserter_detects_schema_and_reconciliation_mutations():
    snap = _make_valid_pool_snapshot()
    tx_hash = snap.raw_ids["pending"][0]
    asserter = TxPoolAsserter(rpc_client=None)
    asserter.assert_all(snap)

    missing_top = deepcopy(snap.tx_views[tx_hash])
    missing_top.pop("min_replace_fee")
    with pytest.raises(AssertionError, match="top keys mismatch"):
        assert_tx_schema(missing_top)

    missing_status = deepcopy(snap.tx_views[tx_hash])
    missing_status["tx_status"].pop("reason")
    with pytest.raises(AssertionError, match="tx_status keys mismatch"):
        assert_tx_schema(missing_status)

    bad_reject = deepcopy(snap.tx_views[tx_hash])
    bad_reject["tx_status"]["status"] = "rejected"
    bad_reject["tx_status"]["reason"] = "not-valid-json"
    with pytest.raises(AssertionError, match="not valid JSON"):
        assert_tx_schema(bad_reject)

    with pytest.raises(AssertionError, match="leading zero"):
        assert_wire_hex_uint("0x01", "test")
    with pytest.raises(AssertionError, match="not lowercase"):
        assert_wire_hex_uint("0xAB", "test")

    bad_size_snap = deepcopy(snap)
    bad_size_snap.pool_info["total_tx_size"] = "0x1"
    with pytest.raises(AssertionError, match="total_tx_size mismatch"):
        asserter.assert_inv_pool_01_counts(bad_size_snap, ReconcileOptions())

    bad_anc_snap = deepcopy(snap)
    bad_anc_snap.details[tx_hash]["ancestors_count"] = "0x1"
    with pytest.raises(AssertionError, match="off-by-1"):
        asserter.assert_inv_pool_06_07_ancestors_and_rank(
            bad_anc_snap, ReconcileOptions()
        )

    bad_rank_snap = deepcopy(snap)
    bad_rank_snap.details[tx_hash]["rank_in_pending"] = "0x0"
    with pytest.raises(AssertionError, match="rank mismatch"):
        asserter.assert_inv_pool_06_07_ancestors_and_rank(
            bad_rank_snap, ReconcileOptions()
        )

    bad_rbf_snap = deepcopy(snap)
    bad_rbf_snap.tx_views[tx_hash]["min_replace_fee"] = "0x1"
    with pytest.raises(AssertionError, match="min_replace_fee mismatch"):
        asserter.assert_inv_pool_03_rbf(bad_rbf_snap, ())


# ---------------------------------------------------------------------------
# 2. Real CKB Node Smoke Tests (<= 10s, single shared 15-block node)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", name="smoke_wallet_cells")
def fixture_smoke_wallet_cells(
    pool_single_node: CkbNode,
    pool_dev_context: DevGenesisContext,
) -> List[InputCell]:
    """Split genesis account1 cell once into independent funded cells for smoke tests."""
    client = pool_single_node.getClient()
    lock = pool_dev_context.account1_cell.lock
    split_count = 5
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


def test_real_node_pure_python_tx_full_lifecycle(
    pool_single_node: CkbNode,
    pool_dev_context: DevGenesisContext,
    pool_asserter: TxPoolAsserter,
    smoke_wallet_cells: List[InputCell],
):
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
    expected_hash = calc_tx_hash(tx_dict)
    expected_size = serialized_size_in_block(tx_dict)
    expected_raw_hex = "0x" + pack_transaction(tx_dict).hex()

    rpc_hash = client.send_transaction(tx_dict, "passthrough")
    assert rpc_hash == expected_hash

    raw_verbose = client.get_raw_tx_pool(True)
    assert int(raw_verbose["pending"][rpc_hash]["size"], 16) == expected_size
    assert (
        client.get_transaction(rpc_hash, "0x0", False)["transaction"]
        == expected_raw_hex
    )

    snap = assert_tx_views_reconciled(
        client,
        rpc_hash,
        ExpectedTxState(status="pending", fee=fee, size_in_block=expected_size),
    )
    pool_asserter.assert_all(
        snap,
        specs=[
            TxOracleSpec(
                tx_hash=rpc_hash,
                size_in_block=expected_size,
                fee=fee,
                expected_bucket="pending",
            )
        ],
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
    assert_tx_views_reconciled(client, rpc_hash, ExpectedTxState(status="committed"))


def test_real_node_ancestor_chain_and_rbf_reconcile(
    pool_single_node: CkbNode,
    pool_dev_context: DevGenesisContext,
    pool_asserter: TxPoolAsserter,
    smoke_wallet_cells: List[InputCell],
):
    client = pool_single_node.getClient()
    parent_params = TxBuildParams(
        inputs=[smoke_wallet_cells[1]],
        fee=5_000,
        cell_deps=[pool_dev_context.secp256k1_dep_group],
        private_key=ACCOUNT_PRIVATE_1,
    )
    parent_tx = build_transfer_tx(parent_params)
    child_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[make_output_cell_input(parent_tx, 0)],
            fee=7_000,
            cell_deps=[pool_dev_context.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    parent_hash = client.send_transaction(parent_tx, "passthrough")
    child_hash = client.send_transaction(child_tx, "passthrough")

    snap = pool_asserter.capture(watch_hashes=[parent_hash, child_hash])
    pool_asserter.assert_all(
        snap,
        specs=[
            TxOracleSpec(
                tx_hash=parent_hash,
                size_in_block=serialized_size_in_block(parent_tx),
                fee=5_000,
                expected_bucket="pending",
                descendant_hashes=(child_hash,),
            ),
            TxOracleSpec(
                tx_hash=child_hash,
                size_in_block=serialized_size_in_block(child_tx),
                fee=7_000,
                expected_bucket="pending",
            ),
        ],
    )
    assert int(snap.raw_verbose["pending"][child_hash]["ancestors_count"], 16) == 2
    assert int(snap.details[child_hash]["ancestors_count"], 16) == 1

    probe_rbf = build_rbf_replacement_tx(
        parent_params, new_fee=17_000, change_data="0xaa"
    )
    exact_rbf_fee = calc_min_replace_fee(
        5_000,
        7_000,
        serialized_size_in_block(probe_rbf),
        int(snap.pool_info["min_rbf_rate"], 16),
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
    assert client.remove_transaction(rbf_hash) is True
    assert_tx_verbosity_triplet(client, rbf_hash, "unknown")


def test_real_node_exact_512000_byte_tx_accepted(
    pool_single_node: CkbNode,
    pool_dev_context: DevGenesisContext,
    smoke_wallet_cells: List[InputCell],
):
    client = pool_single_node.getClient()
    big_tx = build_sized_tx(
        TxBuildParams(
            inputs=[smoke_wallet_cells[2]],
            fee=TX_SIZE_LIMIT * 2,
            cell_deps=[pool_dev_context.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        ),
        target_size_in_block=TX_SIZE_LIMIT,
        pad_via="outputs_data",
    )
    assert serialized_size_in_block(big_tx) == TX_SIZE_LIMIT

    tx_hash = client.send_transaction(big_tx, "passthrough")
    assert tx_hash == calc_tx_hash(big_tx)

    snap = assert_pool_snapshot_consistent(client)
    assert int(snap.raw_verbose["pending"][tx_hash]["size"], 16) == TX_SIZE_LIMIT
    assert int(snap.pool_info["total_tx_size"], 16) >= TX_SIZE_LIMIT
    assert client.remove_transaction(tx_hash) is True


def test_real_node_custom_factory_rbf_disabled(pool_node_factory):
    custom_node = pool_node_factory(
        name="pool_v2_custom_rbf_off",
        premine_blocks=0,
        ckb_config_overrides={
            "ckb_tx_pool_min_fee_rate": 2000,
            "ckb_tx_pool_min_rbf_rate": 2000,
        },
        wait_indexer=False,
    )
    info: Dict[str, str] = custom_node.getClient().tx_pool_info()
    assert int(info["min_fee_rate"], 16) == 2000
    assert int(info["min_rbf_rate"], 16) == 2000
    assert_pool_snapshot_consistent(custom_node.getClient())


def test_real_node_pair_fixture_synced(pool_node_pair):
    node_a, node_b = pool_node_pair
    client_a, client_b = node_a.getClient(), node_b.getClient()
    assert client_a.get_tip_block_number() == 15
    assert client_b.get_tip_block_number() == 15
    assert client_a.get_tip_header()["hash"] == client_b.get_tip_header()["hash"]
    assert_pool_snapshot_consistent(client_a)
    assert_pool_snapshot_consistent(client_b)
