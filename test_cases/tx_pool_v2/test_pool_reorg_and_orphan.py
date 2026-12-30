# pylint: disable=too-many-lines
"""Domain 2 (FG-POOL-03 / 2.B.3): Dual-node Reorg, Side-Chain Isolation & Orphan Pool.

Covers FG-POOL-03 and the duplicate relay branches of STX-OUT-08 on a lightweight
pair plus a fresh relay observer for the duplicate case:
- GT (8): GT-OUT-16, GT-OUT-22, GT-ST-03 .. GT-ST-08
- STX (2): STX-ST-06, STX-OUT-08
- TPQ (4): TPQ-OUT-08, TPQ-OUT-14, TPQ-ST-02, TPQ-ST-03
- TPO (4): TPO-OUT-18, TPO-OUT-21, TPO-ST-04, TPO-ST-05
"""

from dataclasses import dataclass
import json
from typing import Any, Dict, Sequence, Tuple

import pytest

from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.tx_pool_builder import (
    BlockBuildOptions,
    DevGenesisContext,
    InputCell,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_block_from_template,
    build_transfer_tx,
    calc_tx_hash,
    discover_dev_context,
    make_output_cell_input,
    mine_block,
    mine_tx_to_state,
    proposal_short_id,
    serialized_size_in_block,
    wait_tx_pool_synced,
    wait_until,
)
from framework.light_fixture import assert_jsonrpc_error, assert_jsonrpc_result
from framework.test_node import CkbNode
from framework.tx_pool_asserter import (
    ExpectedTxState,
    TxOracleSpec,
    TxPoolAsserter,
    assert_block_template_consistent,
    assert_fee_rate_statistics_consistent,
    assert_pool_tx_detail_schema,
    assert_raw_tx_pool_schema,
    assert_tx_pool_info_schema,
    assert_tx_schema,
    assert_tx_verbosity_triplet,
    assert_tx_views_reconciled,
    assert_wire_hex_uint,
)

pytestmark = [pytest.mark.l1_core, pytest.mark.domain_tx_pool]

_FUND_UTXO_COUNT = 16
_FUND_UTXO_CAPACITY = 1_000 * SHANNON_PER_CKB
_LOW_FEE = 1_000
_NORMAL_FEE = 5_000
_HIGH_FEE = 500_000


@dataclass(frozen=True)
class PairSetupContext:
    """Shared funded UTXOs and genesis context synced across both pair nodes."""

    node_a: CkbNode
    node_b: CkbNode
    dev_ctx: DevGenesisContext
    utxos: Tuple[InputCell, ...]


@dataclass(frozen=True)
class TxBundle:
    """Constructed transaction paired with its hash, fee, and block size."""

    tx_dict: Dict[str, Any]
    tx_hash: str
    fee: int
    size_in_block: int


@dataclass(frozen=True)
class BlockRef:
    """Block hash and height pair."""

    block_hash: str
    block_num: int


@dataclass(frozen=True)
class OrphanSetupResult:
    """Handles created during orphan pool staging on node B."""

    parent_wake: TxBundle
    orphan_wake: TxBundle
    orphan_remove: TxBundle
    normal_b: TxBundle
    rejected_b_hash: str
    rejected_b_reason: str


@dataclass(frozen=True)
class ChainATxs:
    """Transactions staged on Chain A before Reorg."""

    tx_a: TxBundle
    tx_b: TxBundle
    tx_conflict_a: TxBundle
    tx_e: TxBundle
    tx_hdep: TxBundle
    tx_hdep_child: TxBundle
    probe_u4_tx: Dict[str, Any]


@dataclass(frozen=True)
class ChainAForkState:
    """Recorded pre-reorg Chain A transactions, blocks, and baseline stats."""

    txs: ChainATxs
    block_a3: BlockRef
    block_a4_hash: str
    cellbase_a4_hash: str
    added_ts_before: Tuple[int, int]
    fee_stats_window_before: Dict[str, str]


@dataclass(frozen=True)
class ChainBForkState:
    """Recorded Chain B transactions, blocks, and verified side-chain fork block."""

    tx_conflict_b: TxBundle
    tx_e_pad: TxBundle
    tx_fork: TxBundle
    block_b3_hash: str
    block_b4: BlockRef
    tip_b: BlockRef
    fork_block_hash: str


def _make_tx(
    dev_ctx: DevGenesisContext,
    inp: InputCell,
    fee: int,
    header_deps: Sequence[str] = (),
    data: str = "0x",
) -> TxBundle:
    """Build and sign a single-input secp256k1 transfer transaction."""
    out_spec = OutputSpec(capacity=inp.capacity - fee, lock=dict(inp.lock), data=data)
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[inp],
            fee=fee,
            outputs=[out_spec],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            header_deps=header_deps,
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    return TxBundle(
        tx_dict=tx_dict,
        tx_hash=calc_tx_hash(tx_dict),
        fee=fee,
        size_in_block=serialized_size_in_block(tx_dict),
    )


def _sync_node_to_tip(
    target_client: Any,
    expected_tip: BlockRef,
    timeout: float = 20.0,
) -> None:
    """Wait until `target_client` chain tip and tx_pool tip match target."""

    def _reached() -> bool:
        if target_client.get_tip_block_number() != expected_tip.block_num:
            return False
        if target_client.get_tip_header()["hash"] != expected_tip.block_hash:
            return False
        info = target_client.tx_pool_info()
        return (
            int(info["tip_number"], 16) == expected_tip.block_num
            and info["tip_hash"] == expected_tip.block_hash
        )

    wait_until(
        _reached,
        timeout=timeout,
        interval=0.05,
        desc=f"sync to tip #{expected_tip.block_num} ({expected_tip.block_hash[:10]})",
    )


def _disconnect_pair(node_a: CkbNode, node_b: CkbNode) -> None:
    """Disable networking on both ends and remove active peer sessions cleanly."""
    client_a, client_b = node_a.getClient(), node_b.getClient()
    client_a.set_network_active(False)
    client_b.set_network_active(False)
    client_a.remove_node(node_b.get_peer_id())
    client_b.remove_node(node_a.get_peer_id())
    wait_until(
        lambda: not client_a.get_peers() and not client_b.get_peers(),
        timeout=15.0,
        interval=0.05,
        desc="pair P2P disconnect",
    )


def _reconnect_pair(node_a: CkbNode, node_b: CkbNode) -> None:
    """Re-enable networking on both ends and reconnect node A to node B."""
    client_a, client_b = node_a.getClient(), node_b.getClient()
    client_a.set_network_active(True)
    client_b.set_network_active(True)
    client_a.add_node(node_b.get_peer_id(), node_b.get_peer_address())
    wait_until(
        lambda: bool(client_a.get_peers()) and bool(client_b.get_peers()),
        timeout=15.0,
        interval=0.05,
        desc="pair P2P reconnect",
    )


def _clear_both_pools(
    client_a: Any, client_b: Any, orphan_hashes: Sequence[str] = ()
) -> None:
    """Clear both node tx pools (and optional stray orphans) until empty."""
    for tx_hash in orphan_hashes:
        client_b.remove_transaction(tx_hash)
    client_a.clear_tx_pool()
    client_b.clear_tx_pool()
    for client in (client_a, client_b):
        wait_until(
            lambda cli=client: cli.tx_pool_info()["pending"] == "0x0"
            and cli.tx_pool_info()["proposed"] == "0x0"
            and cli.tx_pool_info()["orphan"] == "0x0",
            timeout=10.0,
            interval=0.05,
            desc="tx pool cleared",
        )


def _prepare_deferred_block(
    client: Any, extra_tx: Dict[str, Any]
) -> Tuple[str, Dict[str, Any]]:
    """Build a valid block payload at current tip without submitting it yet."""
    template = client.get_block_template()
    tx_entry = {
        "data": extra_tx,
        "hash": calc_tx_hash(extra_tx),
        "cycles": "0x0",
        "depends": None,
        "required": False,
    }
    mod_tpl = {**template, "transactions": [tx_entry]}
    dao_resp = client.call_full("calculate_dao_field", [mod_tpl])
    assert "result" in dao_resp and dao_resp["result"] is not None, dao_resp
    mod_tpl["dao"] = dao_resp["result"]
    opts = BlockBuildOptions(
        include_transactions=False,
        include_proposals=False,
        extra_transactions=[extra_tx],
    )
    return template["work_id"], build_block_from_template(mod_tpl, opts)


def _assert_detail_is_unknown(client: Any, tx_hash: str) -> None:
    """Assert `get_pool_tx_detail_info` reports unknown with all-zero fields."""
    detail = assert_pool_tx_detail_schema(client.get_pool_tx_detail_info(tx_hash))
    assert detail["entry_status"] == "unknown", detail
    for key in (
        "timestamp",
        "rank_in_pending",
        "pending_count",
        "proposed_count",
        "descendants_count",
        "ancestors_count",
    ):
        assert detail[key] == "0x0", f"{tx_hash} detail.{key}={detail[key]}"
    for key in ("fee", "weight", "ancestors_fee", "ancestors_weight"):
        assert detail["score_sortkey"][key] == "0x0", detail["score_sortkey"]


@pytest.fixture(scope="module", name="reorg_pair_ctx")
def fixture_reorg_pair_ctx(
    pool_node_pair: Tuple[CkbNode, CkbNode],
) -> PairSetupContext:
    """Split genesis account1 into 16 independent UTXOs synced on both pair nodes."""
    node_a, node_b = pool_node_pair
    client_a, client_b = node_a.getClient(), node_b.getClient()
    dev_ctx = discover_dev_context(client_a)
    lock = dict(dev_ctx.account1_cell.lock)
    change_cap = (
        dev_ctx.account1_cell.capacity
        - _FUND_UTXO_COUNT * _FUND_UTXO_CAPACITY
        - _NORMAL_FEE
    )
    outputs = [
        OutputSpec(capacity=_FUND_UTXO_CAPACITY, lock=lock)
        for _ in range(_FUND_UTXO_COUNT)
    ] + [OutputSpec(capacity=change_cap, lock=lock)]
    fund_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            fee=_NORMAL_FEE,
            outputs=outputs,
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    fund_hash = client_a.send_transaction(fund_tx)
    mine_tx_to_state(client_a, fund_hash, "committed")
    tip_num = wait_tx_pool_synced(client_a)
    tip_hash = client_a.get_tip_header()["hash"]
    _sync_node_to_tip(client_b, BlockRef(block_hash=tip_hash, block_num=tip_num))
    utxos = tuple(
        make_output_cell_input(fund_tx, idx) for idx in range(_FUND_UTXO_COUNT)
    )
    return PairSetupContext(node_a=node_a, node_b=node_b, dev_ctx=dev_ctx, utxos=utxos)


def _stage_orphans_and_reject_on_b(
    ctx: PairSetupContext,
    tracked_orphans: list,
) -> OrphanSetupResult:
    """Populate node B with 2 orphans, 1 normal pending tx, and 1 recent_reject."""
    client_a, client_b = ctx.node_a.getClient(), ctx.node_b.getClient()
    dev_ctx = ctx.dev_ctx

    parent_wake = _make_tx(dev_ctx, ctx.utxos[0], _NORMAL_FEE)
    parent_remove = _make_tx(dev_ctx, ctx.utxos[1], _NORMAL_FEE)
    orphan_wake = _make_tx(
        dev_ctx, make_output_cell_input(parent_wake.tx_dict, 0), _NORMAL_FEE + 1_000
    )
    orphan_remove = _make_tx(
        dev_ctx, make_output_cell_input(parent_remove.tx_dict, 0), _NORMAL_FEE + 2_000
    )
    tracked_orphans.extend([orphan_wake.tx_hash, orphan_remove.tx_hash])

    # Relay both parents A -> B, then delete them on B so children become orphans.
    assert client_a.send_transaction(parent_wake.tx_dict) == parent_wake.tx_hash
    assert client_a.send_transaction(parent_remove.tx_dict) == parent_remove.tx_hash
    wait_until(
        lambda: {parent_wake.tx_hash, parent_remove.tx_hash}.issubset(
            set(client_b.get_raw_tx_pool(False)["pending"])
        ),
        timeout=15.0,
        interval=0.05,
        desc="parents relayed to node B",
    )
    assert client_b.remove_transaction(parent_wake.tx_hash) is True
    assert client_b.remove_transaction(parent_remove.tx_hash) is True
    assert client_b.tx_pool_info()["pending"] == "0x0"

    assert client_a.send_transaction(orphan_wake.tx_dict) == orphan_wake.tx_hash
    assert client_a.send_transaction(orphan_remove.tx_dict) == orphan_remove.tx_hash
    wait_until(
        lambda: int(client_b.tx_pool_info()["orphan"], 16) == 2,
        timeout=15.0,
        interval=0.05,
        desc="two child txs entered node B orphan pool",
    )

    # Also stage a recent_reject record (-1104 LowFeeRate) and a normal pending tx on B.
    low_fee_tx = _make_tx(dev_ctx, ctx.utxos[3], fee=1)
    reject_resp = client_b.call_full(
        "send_transaction", [low_fee_tx.tx_dict, "passthrough"]
    )
    assert_jsonrpc_error(reject_resp, -1104, "LowFeeRate")
    rej_view = assert_tx_schema(
        client_b.get_transaction(low_fee_tx.tx_hash, "0x2", False)
    )
    assert rej_view["tx_status"]["status"] == "rejected"
    rej_reason = rej_view["tx_status"]["reason"]

    normal_b = _make_tx(dev_ctx, ctx.utxos[2], _NORMAL_FEE)
    assert client_b.send_transaction(normal_b.tx_dict) == normal_b.tx_hash

    return OrphanSetupResult(
        parent_wake=parent_wake,
        orphan_wake=orphan_wake,
        orphan_remove=orphan_remove,
        normal_b=normal_b,
        rejected_b_hash=low_fee_tx.tx_hash,
        rejected_b_reason=rej_reason,
    )


def _assert_orphan_invisibility_and_isolation(
    client_b: Any,
    orphan_hashes: Sequence[str],
    expected_orphan_count: int,
    expect_pool_empty: bool,
) -> None:
    """Assert orphan txs are hidden from get_tx/raw/detail and isolated in pool_info."""
    info = assert_tx_pool_info_schema(client_b.tx_pool_info())
    assert int(info["orphan"], 16) == expected_orphan_count
    raw_ids = assert_raw_tx_pool_schema(client_b.get_raw_tx_pool(False), verbose=False)
    raw_verbose = assert_raw_tx_pool_schema(
        client_b.get_raw_tx_pool(True), verbose=True
    )

    if expect_pool_empty:
        assert info["pending"] == "0x0"
        assert info["proposed"] == "0x0"
        assert info["total_tx_size"] == "0x0"
        assert info["total_tx_cycles"] == "0x0"
        assert info["last_txs_updated_at"] == "0x0"
    else:
        TxPoolAsserter(client_b).assert_all(TxPoolAsserter(client_b).capture())

    for tx_hash in orphan_hashes:
        assert tx_hash not in raw_ids["pending"]
        assert tx_hash not in raw_ids["proposed"]
        assert tx_hash not in raw_verbose["pending"]
        assert tx_hash not in raw_verbose["proposed"]
        assert tx_hash not in raw_verbose["conflicted"]
        assert_tx_verbosity_triplet(client_b, tx_hash, "unknown", only_committed=False)
        _assert_detail_is_unknown(client_b, tx_hash)


def _assert_orphan_wakeup_and_reconcile(
    client_b: Any, staged: OrphanSetupResult
) -> None:
    """Promote remaining orphan via local parent send_transaction and full-reconcile."""
    assert (
        client_b.send_transaction(staged.parent_wake.tx_dict)
        == staged.parent_wake.tx_hash
    )
    wait_until(
        lambda: client_b.tx_pool_info()["orphan"] == "0x0"
        and int(client_b.tx_pool_info()["pending"], 16) == 2,
        timeout=15.0,
        interval=0.05,
        desc="orphan_wake promoted to pending after parent submission",
    )
    asserter_b = TxPoolAsserter(client_b)
    snap = asserter_b.capture(
        watch_hashes=[
            staged.parent_wake.tx_hash,
            staged.orphan_wake.tx_hash,
            staged.orphan_remove.tx_hash,
        ]
    )
    specs = [
        TxOracleSpec(
            tx_hash=staged.parent_wake.tx_hash,
            size_in_block=staged.parent_wake.size_in_block,
            fee=staged.parent_wake.fee,
            expected_bucket="pending",
            descendant_hashes=(staged.orphan_wake.tx_hash,),
        ),
        TxOracleSpec(
            tx_hash=staged.orphan_wake.tx_hash,
            size_in_block=staged.orphan_wake.size_in_block,
            fee=staged.orphan_wake.fee,
            expected_bucket="pending",
        ),
        TxOracleSpec(
            tx_hash=staged.orphan_remove.tx_hash,
            size_in_block=staged.orphan_remove.size_in_block,
            fee=staged.orphan_remove.fee,
            expected_bucket="unknown",
        ),
    ]
    asserter_b.assert_all(snap, specs=specs)
    assert snap.tx_views[staged.orphan_wake.tx_hash]["tx_status"]["status"] == "pending"
    assert (
        snap.tx_views[staged.orphan_remove.tx_hash]["tx_status"]["status"] == "unknown"
    )


def _assert_no_preflight_side_effects(
    client: Any,
    before_info: Dict[str, Any],
    before_raw: Dict[str, Any],
    tx_hashes: Sequence[str],
) -> None:
    """Assert `tx_pool_info`, `get_raw_tx_pool(False)`, and tx views are unchanged."""
    after_info = assert_tx_pool_info_schema(client.tx_pool_info())
    for field_name in (
        "pending",
        "proposed",
        "orphan",
        "verify_queue_size",
        "total_tx_size",
        "total_tx_cycles",
    ):
        assert after_info[field_name] == before_info[field_name]
    assert client.get_raw_tx_pool(False) == before_raw
    for tx_h in tx_hashes:
        assert (
            client.get_transaction(tx_h, "0x2", False)["tx_status"]["status"]
            == "unknown"
        )
        assert (
            assert_pool_tx_detail_schema(client.get_pool_tx_detail_info(tx_h))[
                "entry_status"
            ]
            == "unknown"
        )


# TEST-MAP: TPO-OUT-02
@pytest.mark.atomic_ids("TPO-OUT-02")
def test_preflight_accept_zero_peer_propagation(
    reorg_pair_ctx: PairSetupContext,
) -> None:
    """TPO-OUT-02: `test_tx_pool_accept` has zero local or peer propagation side effects."""
    client_a = reorg_pair_ctx.node_a.getClient()
    client_b = reorg_pair_ctx.node_b.getClient()
    _clear_both_pools(client_a, client_b)
    assert len(client_a.get_peers()) >= 1 and len(client_b.get_peers()) >= 1
    assert client_a.get_tip_header()["hash"] == client_b.get_tip_header()["hash"]

    info_a_before = assert_tx_pool_info_schema(client_a.tx_pool_info())
    info_b_before = assert_tx_pool_info_schema(client_b.tx_pool_info())
    raw_a_before = client_a.get_raw_tx_pool(False)
    raw_b_before = client_b.get_raw_tx_pool(False)

    tx_ok = _make_tx(reorg_pair_ctx.dev_ctx, reorg_pair_ctx.utxos[11], _NORMAL_FEE)
    tx_low = _make_tx(reorg_pair_ctx.dev_ctx, reorg_pair_ctx.utxos[12], fee=1)
    tx_bad_sig_base = _make_tx(
        reorg_pair_ctx.dev_ctx, reorg_pair_ctx.utxos[13], _NORMAL_FEE
    )
    tx_bad_sig = {**tx_bad_sig_base.tx_dict, "witnesses": ["0x"]}
    bad_sig_hash = calc_tx_hash(tx_bad_sig)

    ok_res = assert_jsonrpc_result(
        client_a.call_full("test_tx_pool_accept", [tx_ok.tx_dict, "passthrough"])
    )
    assert assert_wire_hex_uint(ok_res["cycles"], "cycles") > 0
    assert assert_wire_hex_uint(ok_res["fee"], "fee") == _NORMAL_FEE

    assert_jsonrpc_error(
        client_a.call_full("test_tx_pool_accept", [tx_low.tx_dict, "passthrough"]),
        -1104,
        "LowFeeRate",
    )
    assert_jsonrpc_error(
        client_a.call_full("test_tx_pool_accept", [tx_bad_sig, "passthrough"]),
        -302,
    )

    watched = (tx_ok.tx_hash, tx_low.tx_hash, bad_sig_hash)
    _assert_no_preflight_side_effects(client_a, info_a_before, raw_a_before, watched)
    _assert_no_preflight_side_effects(client_b, info_b_before, raw_b_before, watched)


def _wait_relayed(client: Any, tx_hash: str) -> None:
    wait_until(
        lambda: tx_hash in client.get_raw_tx_pool(False)["pending"],
        timeout=15.0,
        interval=0.05,
        desc=f"peer received {tx_hash}",
    )


# TEST-MAP: STX-OUT-08
@pytest.mark.atomic_ids("STX-OUT-08")
def test_duplicate_relay_pending_vs_orphan(
    reorg_pair_ctx: PairSetupContext, pool_node_factory
) -> None:
    """1. A 首发父子交易，B 移除父交易后只留孤儿，C 尚未接入。
    2. C 与 A 联通，验证父交易重发虽报重复却仍传播。
    3. C 只连 B，重发孤儿并发送对照交易；C 有父交易但只收到对照。
    """
    # 1. 无在线 peer 时首发通知会排队，必须用 B 确认首发已送达，再接入 C。
    ctx = reorg_pair_ctx
    node_a, node_b = ctx.node_a, ctx.node_b
    client_a, client_b = node_a.getClient(), node_b.getClient()
    observer = pool_node_factory(
        name="relay_observer", premine_blocks=0, wait_indexer=False
    )
    client_c = observer.getClient()
    parent = _make_tx(ctx.dev_ctx, ctx.utxos[14], _NORMAL_FEE)
    child = _make_tx(
        ctx.dev_ctx, make_output_cell_input(parent.tx_dict, 0), _NORMAL_FEE
    )
    control = _make_tx(ctx.dev_ctx, ctx.utxos[15], _NORMAL_FEE)
    _clear_both_pools(client_a, client_b)
    try:
        assert client_a.send_transaction(parent.tx_dict) == parent.tx_hash
        _wait_relayed(client_b, parent.tx_hash)
        assert client_b.remove_transaction(parent.tx_hash) is True
        assert client_a.send_transaction(child.tx_dict) == child.tx_hash
        wait_until(
            lambda: client_b.tx_pool_info()["orphan"] == "0x1",
            timeout=15.0,
            interval=0.05,
            desc="orphan on B",
        )
        _disconnect_pair(node_a, node_b)

        # 2. C 同步相同链尖且未见首发；A 重发后，C 收到父交易。
        _reconnect_pair(observer, node_a)
        _sync_node_to_tip(
            client_c,
            BlockRef(
                block_hash=client_a.get_tip_header()["hash"],
                block_num=client_a.get_tip_block_number(),
            ),
        )
        assert (
            client_c.get_transaction(parent.tx_hash)["tx_status"]["status"] == "unknown"
        )
        assert_jsonrpc_error(
            client_a.call_full("send_transaction", [parent.tx_dict]), -1107
        )
        _wait_relayed(client_c, parent.tx_hash)
        assert parent.tx_hash in client_a.get_raw_tx_pool(False)["pending"]
        assert (
            client_c.get_transaction(parent.tx_hash)["tx_status"]["status"] == "pending"
        )
        assert client_a.remove_transaction(parent.tx_hash) is True
        assert (
            client_a.get_transaction(parent.tx_hash)["tx_status"]["status"] == "unknown"
        )
        _disconnect_pair(node_a, observer)

        # 3. B 的孤儿不传播；用后发的正常交易作传播屏障，排除网络不可达。
        _reconnect_pair(observer, node_b)
        assert client_b.tx_pool_info()["orphan"] == "0x1"
        assert_jsonrpc_error(
            client_b.call_full("send_transaction", [child.tx_dict]), -1107
        )
        assert client_b.send_transaction(control.tx_dict) == control.tx_hash
        _wait_relayed(client_c, control.tx_hash)
        assert parent.tx_hash in client_c.get_raw_tx_pool(False)["pending"]
        assert (
            client_c.get_transaction(child.tx_hash)["tx_status"]["status"] == "unknown"
        )
        assert client_c.tx_pool_info()["orphan"] == "0x0"
        assert client_b.tx_pool_info()["orphan"] == "0x1"
        _disconnect_pair(node_b, observer)
    finally:
        client_c.set_network_active(False)
        _clear_both_pools(client_a, client_b, orphan_hashes=[child.tx_hash])
        _reconnect_pair(node_a, node_b)


# TEST-MAP: GT-OUT-16
# TEST-MAP: STX-ST-06
# TEST-MAP: TPQ-OUT-08
# TEST-MAP: TPQ-OUT-14
# TEST-MAP: TPO-OUT-18
# TEST-MAP: TPO-OUT-21
# TEST-MAP: STX-OUT-08
# TEST-MAP: TPO-OUT-04
@pytest.mark.atomic_ids(
    "TPO-OUT-04",
    "GT-OUT-16",
    "STX-ST-06",
    "TPQ-OUT-08",
    "TPQ-OUT-14",
    "TPO-OUT-18",
    "TPO-OUT-21",
    "STX-OUT-08",
)
def test_orphan_pool_isolation_clear_remove_and_wakeup(
    reorg_pair_ctx: PairSetupContext,
) -> None:
    """1. 在对端构造两个孤儿，核对预检与重复提交、各视图隔离和统计排除。
    2. 清空交易池和验证队列，核对孤儿与拒绝记录保留。
    3. 移除指定孤儿，核对数目减少和重复移除失败。
    4. 补交另一笔父交易并对账孤儿晋升结果。
    """
    # 1. 在对端构造两个孤儿，核对预检与重复提交、各视图隔离和统计排除。
    client_a = reorg_pair_ctx.node_a.getClient()
    client_b = reorg_pair_ctx.node_b.getClient()
    tracked_orphans: list = []

    try:
        staged = _stage_orphans_and_reject_on_b(reorg_pair_ctx, tracked_orphans)
        orphan_hashes = (staged.orphan_wake.tx_hash, staged.orphan_remove.tx_hash)
        # TPO-OUT-04：孤儿预检与实发均报重复，不应改变孤儿计数或写入拒绝库。
        params = [staged.orphan_remove.tx_dict, "passthrough"]
        assert_jsonrpc_error(client_b.call_full("test_tx_pool_accept", params), -1107)
        assert (
            client_b.get_transaction(staged.orphan_remove.tx_hash)["tx_status"][
                "status"
            ]
            == "unknown"
        )
        duplicate = client_b.call_full("send_transaction", params)
        assert_jsonrpc_error(duplicate, -1107, "already exists")

        # 只有普通 pending 交易应计入池总量。
        _assert_orphan_invisibility_and_isolation(
            client_b, orphan_hashes, expected_orphan_count=2, expect_pool_empty=False
        )
        info_with_normal = client_b.tx_pool_info()
        assert int(info_with_normal["pending"], 16) == 1
        assert (
            int(info_with_normal["total_tx_size"], 16) == staged.normal_b.size_in_block
        )
        wait_until(
            lambda: proposal_short_id(staged.normal_b.tx_hash)
            in client_b.get_block_template()["proposals"],
            timeout=10.0,
            interval=0.05,
            desc="normal_b proposal reflected in block template",
        )
        assert_block_template_consistent(
            client_b, expected_empty=False, watch_hashes=[staged.normal_b.tx_hash]
        )

        # 2. 清空交易池和验证队列，核对孤儿与拒绝记录保留。
        clear_resp = client_b.call_full("clear_tx_pool", [])
        assert "result" in clear_resp and clear_resp["result"] is None
        wait_until(
            lambda: not client_b.get_block_template()["proposals"]
            and not client_b.get_block_template()["transactions"],
            timeout=10.0,
            interval=0.05,
            desc="block template reset after clear_tx_pool",
        )
        assert_block_template_consistent(client_b, expected_empty=True)
        _assert_orphan_invisibility_and_isolation(
            client_b, orphan_hashes, expected_orphan_count=2, expect_pool_empty=True
        )
        rej_after = assert_tx_schema(
            client_b.get_transaction(staged.rejected_b_hash, "0x2", False)
        )
        assert rej_after["tx_status"]["status"] == "rejected"
        assert rej_after["tx_status"]["reason"] == staged.rejected_b_reason
        clear_vq_resp = client_b.call_full("clear_tx_verify_queue", [])
        assert "result" in clear_vq_resp and clear_vq_resp["result"] is None
        assert client_b.tx_pool_info()["verify_queue_size"] == "0x0"

        # 3. 移除指定孤儿，核对数目减少和重复移除失败。
        assert client_b.remove_transaction(staged.orphan_remove.tx_hash) is True
        assert int(client_b.tx_pool_info()["orphan"], 16) == 1
        assert client_b.remove_transaction(staged.orphan_remove.tx_hash) is False

        # 4. 补交另一笔父交易并对账孤儿晋升结果。
        _assert_orphan_wakeup_and_reconcile(client_b, staged)
    finally:
        _clear_both_pools(client_a, client_b, orphan_hashes=tracked_orphans)


def _commit_chain_a_blocks(
    client_a: Any,
    tx_e: TxBundle,
    high_fee_txs: Tuple[TxBundle, TxBundle, TxBundle],
) -> Tuple[BlockRef, str, str]:
    """Mine A1..A15 committing T_e in A3, high-fee txs in A4, and unique cellbase in A15."""
    tx_a, tx_b, tx_conflict_a = high_fee_txs
    empty_opts = BlockBuildOptions(include_transactions=False, include_proposals=False)
    mine_block(
        client_a,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[proposal_short_id(tx_e.tx_hash)],
        ),
    )
    mine_block(
        client_a,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[
                proposal_short_id(tx_a.tx_hash),
                proposal_short_id(tx_b.tx_hash),
                proposal_short_id(tx_conflict_a.tx_hash),
            ],
        ),
    )
    block_a3_hash = mine_block(
        client_a,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_transactions=[tx_e.tx_dict],
        ),
    )
    block_a3_num = client_a.get_tip_block_number()
    tx_e_view_a = assert_tx_schema(client_a.get_transaction(tx_e.tx_hash, "0x2", False))
    assert tx_e_view_a["tx_status"]["status"] == "committed"
    assert tx_e_view_a["tx_status"]["block_hash"] == block_a3_hash
    assert tx_e_view_a["tx_status"]["tx_index"] == "0x1"

    mine_block(
        client_a,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_transactions=[tx_a.tx_dict, tx_b.tx_dict, tx_conflict_a.tx_dict],
        ),
    )
    # Advance 11 blocks (FINALIZATION_DELAY_LENGTH) so A15's cellbase pays A4's high fees,
    # giving cellbase_A15 a distinct capacity & tx_hash from Chain B's height-matched block.
    tip_a_hash = ""
    for _ in range(11):
        tip_a_hash = mine_block(client_a, empty_opts)
    block_a_tip = client_a.get_block(tip_a_hash, "0x2", False)
    cellbase_a_tip_hash = block_a_tip["transactions"][0]["hash"]
    assert_tx_verbosity_triplet(
        client_a,
        cellbase_a_tip_hash,
        ExpectedTxState(status="committed", is_cellbase=True),
        only_committed=False,
    )
    return BlockRef(block_a3_hash, block_a3_num), tip_a_hash, cellbase_a_tip_hash


def _stage_chain_a_hdep_and_baselines(
    ctx: PairSetupContext, block_a4_hash: str
) -> Tuple[TxBundle, TxBundle, Dict[str, Any], Dict[str, str]]:
    """Submit header_dep chain on node A and record pre-reorg fee/cycles baselines."""
    client_a = ctx.node_a.getClient()
    tx_hdep = _make_tx(
        ctx.dev_ctx, ctx.utxos[9], _NORMAL_FEE, header_deps=[block_a4_hash], data="0xd1"
    )
    tx_hdep_child = _make_tx(
        ctx.dev_ctx,
        make_output_cell_input(tx_hdep.tx_dict, 0),
        _NORMAL_FEE,
        data="0xd2",
    )
    assert client_a.send_transaction(tx_hdep.tx_dict) == tx_hdep.tx_hash
    assert client_a.send_transaction(tx_hdep_child.tx_dict) == tx_hdep_child.tx_hash
    TxPoolAsserter(client_a).assert_all(TxPoolAsserter(client_a).capture())

    fee_stats_before = assert_fee_rate_statistics_consistent(client_a, target=15)
    assert fee_stats_before is not None
    est_hdep_before = client_a.call_full("estimate_cycles", [tx_hdep.tx_dict])
    assert "result" in est_hdep_before and "cycles" in est_hdep_before["result"]

    probe_u4_tx = _make_tx(ctx.dev_ctx, ctx.utxos[4], _LOW_FEE, data="0x44").tx_dict
    assert_jsonrpc_error(client_a.call_full("estimate_cycles", [probe_u4_tx]), -301)
    return tx_hdep, tx_hdep_child, probe_u4_tx, fee_stats_before


def _build_chain_a_fork(ctx: PairSetupContext) -> ChainAForkState:
    """Mine 4 blocks on disconnected node A covering all 6 Reorg state sources."""
    client_a = ctx.node_a.getClient()
    tx_a = _make_tx(ctx.dev_ctx, ctx.utxos[4], _HIGH_FEE, data="0xa1")
    tx_b = _make_tx(ctx.dev_ctx, ctx.utxos[5], _HIGH_FEE, data="0xb1")
    tx_conflict_a = _make_tx(ctx.dev_ctx, ctx.utxos[6], _HIGH_FEE, data="0xca")
    tx_e = _make_tx(ctx.dev_ctx, ctx.utxos[7], _LOW_FEE, data="0xe1")
    for bundle in (tx_e, tx_a, tx_b, tx_conflict_a):
        assert client_a.send_transaction(bundle.tx_dict) == bundle.tx_hash

    added_ts_before = (
        int(
            client_a.get_transaction(tx_a.tx_hash, "0x2", False)["time_added_to_pool"],
            16,
        ),
        int(
            client_a.get_transaction(tx_b.tx_hash, "0x2", False)["time_added_to_pool"],
            16,
        ),
    )
    block_a3, block_a4_hash, cellbase_a4_hash = _commit_chain_a_blocks(
        client_a, tx_e, (tx_a, tx_b, tx_conflict_a)
    )
    tx_hdep, tx_hdep_child, probe_u4_tx, fee_stats_before = (
        _stage_chain_a_hdep_and_baselines(ctx, block_a4_hash)
    )
    return ChainAForkState(
        txs=ChainATxs(
            tx_a=tx_a,
            tx_b=tx_b,
            tx_conflict_a=tx_conflict_a,
            tx_e=tx_e,
            tx_hdep=tx_hdep,
            tx_hdep_child=tx_hdep_child,
            probe_u4_tx=probe_u4_tx,
        ),
        block_a3=block_a3,
        block_a4_hash=block_a4_hash,
        cellbase_a4_hash=cellbase_a4_hash,
        added_ts_before=added_ts_before,
        fee_stats_window_before=fee_stats_before,
    )


def _submit_and_verify_side_chain_fork_block(
    client_b: Any,
    fork_payload: Tuple[str, Dict[str, Any]],
    tx_fork: TxBundle,
    canonical_b3_hash: str,
    tip_b: BlockRef,
) -> str:
    """Verify GT-OUT-22 (INV-CHAIN-03): fork block stored, tx_fork isolated as unknown."""
    fork_work_id, fork_block = fork_payload
    fork_block_hash = client_b.submit_block(fork_work_id, fork_block)
    assert fork_block_hash != canonical_b3_hash
    assert client_b.get_tip_block_number() == tip_b.block_num
    assert client_b.get_tip_header()["hash"] == tip_b.block_hash
    assert client_b.get_block(fork_block_hash, "0x2", False) is None
    fork_resp = client_b.get_fork_block(fork_block_hash, "0x2")
    assert isinstance(fork_resp, dict), f"get_fork_block returned {fork_resp!r}"
    assert fork_resp["header"]["hash"] == fork_block_hash
    assert tx_fork.tx_hash in [tx["hash"] for tx in fork_resp["transactions"]]
    assert_tx_verbosity_triplet(
        client_b, tx_fork.tx_hash, "unknown", only_committed=False
    )
    _assert_detail_is_unknown(client_b, tx_fork.tx_hash)
    return fork_block_hash


def _build_chain_b_and_verify_side_chain(
    ctx: PairSetupContext, chain_a: ChainAForkState
) -> ChainBForkState:
    """Mine 6-block longer Chain B on node B and verify GT-OUT-22 side-chain isolation."""
    client_b = ctx.node_b.getClient()
    dev_ctx, utxos = ctx.dev_ctx, ctx.utxos
    empty_opts = BlockBuildOptions(include_transactions=False, include_proposals=False)

    tx_conflict_b = _make_tx(dev_ctx, utxos[6], _LOW_FEE, data="0xcb")
    tx_e_pad = _make_tx(dev_ctx, utxos[8], _LOW_FEE, data="0xe0")
    tx_fork = _make_tx(dev_ctx, utxos[10], _LOW_FEE, data="0xf0")

    # B1: propose conflict_b, e_pad, T_e, and fork-only tx_fork; B2: advance window.
    mine_block(
        client_b,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[
                proposal_short_id(tx_conflict_b.tx_hash),
                proposal_short_id(tx_e_pad.tx_hash),
                proposal_short_id(chain_a.txs.tx_e.tx_hash),
                proposal_short_id(tx_fork.tx_hash),
            ],
        ),
    )
    mine_block(client_b, empty_opts)
    fork_payload = _prepare_deferred_block(client_b, tx_fork.tx_dict)

    # B3: commit tx_conflict_b; B4: commit [tx_e_pad, T_e]; B5..B16: out-length A (16 > 15)
    # with T_b proposed in B14 (inside proposal window [2, 10] at tip B16) and empty tip B16.
    block_b3_hash = mine_block(
        client_b,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_transactions=[tx_conflict_b.tx_dict],
        ),
    )
    block_b4_hash = mine_block(
        client_b,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_transactions=[tx_e_pad.tx_dict, chain_a.txs.tx_e.tx_dict],
        ),
    )
    block_b4 = BlockRef(block_b4_hash, client_b.get_tip_block_number())
    for _ in range(9):
        mine_block(client_b, empty_opts)
    mine_block(
        client_b,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[proposal_short_id(chain_a.txs.tx_b.tx_hash)],
        ),
    )
    mine_block(client_b, empty_opts)
    tip_b = BlockRef(mine_block(client_b, empty_opts), client_b.get_tip_block_number())

    fork_block_hash = _submit_and_verify_side_chain_fork_block(
        client_b, fork_payload, tx_fork, block_b3_hash, tip_b
    )
    return ChainBForkState(
        tx_conflict_b=tx_conflict_b,
        tx_e_pad=tx_e_pad,
        tx_fork=tx_fork,
        block_b3_hash=block_b3_hash,
        block_b4=block_b4,
        tip_b=tip_b,
        fork_block_hash=fork_block_hash,
    )


def _assert_reorg_pool_and_six_states(
    client_a: Any,
    chain_a: ChainAForkState,
    chain_b: ChainBForkState,
) -> None:
    """Assert Reorg-A..F (GT-ST-03..08) and TxPool query invariants (TPQ-ST-02/03)."""
    txs = chain_a.txs
    asserter_a = TxPoolAsserter(client_a)
    snap = asserter_a.capture(
        watch_hashes=[
            txs.tx_a.tx_hash,
            txs.tx_b.tx_hash,
            txs.tx_conflict_a.tx_hash,
            chain_b.tx_conflict_b.tx_hash,
            chain_a.cellbase_a4_hash,
            txs.tx_e.tx_hash,
            txs.tx_hdep.tx_hash,
            txs.tx_hdep_child.tx_hash,
        ]
    )
    specs = [
        TxOracleSpec(
            txs.tx_a.tx_hash, txs.tx_a.size_in_block, txs.tx_a.fee, None, "pending"
        ),
        TxOracleSpec(
            txs.tx_b.tx_hash, txs.tx_b.size_in_block, txs.tx_b.fee, None, "proposed"
        ),
        TxOracleSpec(
            txs.tx_conflict_a.tx_hash,
            txs.tx_conflict_a.size_in_block,
            txs.tx_conflict_a.fee,
            None,
            "unknown",
        ),
        TxOracleSpec(
            txs.tx_hdep.tx_hash,
            txs.tx_hdep.size_in_block,
            txs.tx_hdep.fee,
            None,
            "unknown",
        ),
        TxOracleSpec(
            txs.tx_hdep_child.tx_hash,
            txs.tx_hdep_child.size_in_block,
            txs.tx_hdep_child.fee,
            None,
            "unknown",
        ),
    ]
    asserter_a.assert_all(snap, specs=specs)
    assert snap.pool_info["tip_hash"] == chain_b.tip_b.block_hash
    assert int(snap.pool_info["tip_number"], 16) == chain_b.tip_b.block_num
    assert int(snap.pool_info["pending"], 16) == 1
    assert int(snap.pool_info["proposed"], 16) == 1

    # Reorg-A (GT-ST-03, TPQ-ST-02): T_a back in pending with refreshed timestamp.
    assert_tx_views_reconciled(
        client_a,
        txs.tx_a.tx_hash,
        ExpectedTxState(
            status="pending", fee=txs.tx_a.fee, size_in_block=txs.tx_a.size_in_block
        ),
    )
    assert snap.tx_views[txs.tx_a.tx_hash]["min_replace_fee"] is not None
    tx_a_ts_after = int(snap.tx_views[txs.tx_a.tx_hash]["time_added_to_pool"], 16)
    assert tx_a_ts_after > chain_a.added_ts_before[0]

    # Reorg-B (GT-ST-04, TPQ-ST-02): T_b directly in proposed with min_replace_fee=None.
    assert_tx_views_reconciled(
        client_a,
        txs.tx_b.tx_hash,
        ExpectedTxState(
            status="proposed", fee=txs.tx_b.fee, size_in_block=txs.tx_b.size_in_block
        ),
    )
    tx_b_ts_after = int(snap.tx_views[txs.tx_b.tx_hash]["time_added_to_pool"], 16)
    assert tx_b_ts_after > chain_a.added_ts_before[1]
    assert int(snap.pool_info["last_txs_updated_at"], 16) == max(
        tx_a_ts_after, tx_b_ts_after
    )

    # Reorg-C (GT-ST-05, TPQ-ST-03, PATH-09): T_conflict_b committed; T_conflict_a silent unknown.
    assert_tx_views_reconciled(
        client_a,
        chain_b.tx_conflict_b.tx_hash,
        ExpectedTxState(
            status="committed", size_in_block=chain_b.tx_conflict_b.size_in_block
        ),
    )
    asserter_a.assert_inv_pool_05_reject_boundary(
        txs.tx_conflict_a.tx_hash, expect_recorded=False
    )
    detached_a4 = client_a.get_fork_block(chain_a.block_a4_hash, "0x2")
    assert isinstance(detached_a4, dict)
    assert detached_a4["header"]["hash"] == chain_a.block_a4_hash

    # Reorg-D (GT-ST-06, TPQ-ST-03): detached block cellbase becomes unknown.
    assert_tx_verbosity_triplet(
        client_a, chain_a.cellbase_a4_hash, "unknown", only_committed=False
    )
    _assert_detail_is_unknown(client_a, chain_a.cellbase_a4_hash)

    # Reorg-E (GT-ST-07): T_e re-committed at new block_hash, block_number, and tx_index=0x2.
    assert_tx_views_reconciled(
        client_a,
        txs.tx_e.tx_hash,
        ExpectedTxState(status="committed", size_in_block=txs.tx_e.size_in_block),
    )
    tx_e_status = snap.tx_views[txs.tx_e.tx_hash]["tx_status"]
    assert (
        tx_e_status["block_hash"]
        == chain_b.block_b4.block_hash
        != chain_a.block_a3.block_hash
    )
    assert (
        int(tx_e_status["block_number"], 16)
        == chain_b.block_b4.block_num
        != chain_a.block_a3.block_num
    )
    assert tx_e_status["tx_index"] == "0x2"

    # Reorg-F (GT-ST-08, TPQ-ST-03, PATH-05): header_dep tx rejected(Resolve/InvalidHeader),
    # and its descendant is evicted from the pool.
    asserter_a.assert_inv_pool_05_reject_boundary(
        txs.tx_hdep.tx_hash, expect_recorded=True, expect_type="Resolve"
    )
    hdep_reason = json.loads(snap.tx_views[txs.tx_hdep.tx_hash]["tx_status"]["reason"])
    assert "InvalidHeader" in hdep_reason["description"], hdep_reason
    _assert_detail_is_unknown(client_a, txs.tx_hdep_child.tx_hash)
    assert txs.tx_hdep_child.tx_hash not in snap.raw_verbose["pending"]
    assert txs.tx_hdep_child.tx_hash not in snap.raw_verbose["proposed"]


def _assert_reorg_fee_stats_and_snapshot_ops(
    ctx: PairSetupContext,
    chain_a: ChainAForkState,
) -> None:
    """Assert TPO-ST-04 (fee stats recalc) and TPO-ST-05 (estimate_cycles/accept snapshot)."""
    client_a, client_b = ctx.node_a.getClient(), ctx.node_b.getClient()

    # TPO-ST-04: fee rate statistics (both aliases) drop stale Chain A high-fee data.
    assert assert_fee_rate_statistics_consistent(client_a, target=1) is None
    stats_after_15 = assert_fee_rate_statistics_consistent(client_a, target=15)
    assert stats_after_15 is not None
    assert int(stats_after_15["mean"], 16) < int(
        chain_a.fee_stats_window_before["mean"], 16
    )
    assert int(stats_after_15["median"], 16) < int(
        chain_a.fee_stats_window_before["median"], 16
    )
    stats_default_a = assert_fee_rate_statistics_consistent(client_a, target=None)
    stats_default_b = assert_fee_rate_statistics_consistent(client_b, target=None)
    assert stats_default_a == stats_default_b

    # TPO-ST-05(a): detached utxos[4] is live again in canonical Snapshot -> estimate_cycles Ok.
    live_u4 = client_a.get_live_cell_with_include_tx_pool(
        hex(ctx.utxos[4].index), ctx.utxos[4].tx_hash, False, False
    )
    assert live_u4["status"] == "live", live_u4
    est_u4_after = client_a.call_full("estimate_cycles", [chain_a.txs.probe_u4_tx])
    assert "result" in est_u4_after, est_u4_after
    assert assert_wire_hex_uint(est_u4_after["result"]["cycles"], "cycles") > 0

    # TPO-ST-05(b): detached header_dep rejected immediately by estimate_cycles & accept.
    est_hdep_after = client_a.call_full(
        "estimate_cycles", [chain_a.txs.tx_hdep.tx_dict]
    )
    assert_jsonrpc_error(est_hdep_after, -301, "InvalidHeader")
    acc_hdep_after = client_a.call_full(
        "test_tx_pool_accept", [chain_a.txs.tx_hdep.tx_dict, "passthrough"]
    )
    assert_jsonrpc_error(acc_hdep_after, -301, "InvalidHeader")


# TEST-MAP: GT-OUT-22
# TEST-MAP: GT-ST-03
# TEST-MAP: GT-ST-04
# TEST-MAP: GT-ST-05
# TEST-MAP: GT-ST-06
# TEST-MAP: GT-ST-07
# TEST-MAP: GT-ST-08
# TEST-MAP: TPQ-ST-02
# TEST-MAP: TPQ-ST-03
# TEST-MAP: TPO-ST-04
# TEST-MAP: TPO-ST-05
@pytest.mark.atomic_ids(
    "GT-OUT-22",
    "GT-ST-03",
    "GT-ST-04",
    "GT-ST-05",
    "GT-ST-06",
    "GT-ST-07",
    "GT-ST-08",
    "TPQ-ST-02",
    "TPQ-ST-03",
    "TPO-ST-04",
    "TPO-ST-05",
)
def test_dual_node_side_chain_and_reorg_six_states(
    reorg_pair_ctx: PairSetupContext,
) -> None:
    """Verify GT-OUT-22 side-chain isolation and all 6 Reorg states + ops linkage."""
    node_a, node_b = reorg_pair_ctx.node_a, reorg_pair_ctx.node_b
    client_a, client_b = node_a.getClient(), node_b.getClient()
    _clear_both_pools(client_a, client_b)

    _disconnect_pair(node_a, node_b)
    try:
        chain_a = _build_chain_a_fork(reorg_pair_ctx)
        chain_b = _build_chain_b_and_verify_side_chain(reorg_pair_ctx, chain_a)
    finally:
        _reconnect_pair(node_a, node_b)

    _sync_node_to_tip(client_a, chain_b.tip_b)
    _assert_reorg_pool_and_six_states(client_a, chain_a, chain_b)
    _assert_reorg_fee_stats_and_snapshot_ops(reorg_pair_ctx, chain_a)
    _clear_both_pools(
        client_a, client_b, orphan_hashes=[chain_a.txs.tx_hdep_child.tx_hash]
    )
