# pylint: disable=too-many-lines
"""Domain 5 (FG-SUB-02 / 5.B.2): 6-Topic Truth, Log Hot-Filter, RBF & HTTP Reconcile.

Covers all 23 FG-SUB-02 atomic test points (20 L0 + 3 L1) with event-driven
deadline waits, pure-socket/WebSocket duplex clients, and strict WS/TCP <->
HTTP RPC reconciliation via `SubscriptionAsserter`:
- L0 (20): SUB-OUT-04 .. SUB-OUT-16, SUB-OUT-18 .. SUB-OUT-22, SUB-ST-05, SUB-ST-07
- L1 (3):  SUB-OUT-17, SUB-ST-10, SUB-ST-13
"""

from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
import signal
import socket
import subprocess
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple

import pytest
import requests

from framework.config import ACCOUNT_PRIVATE_1, ACCOUNT_PRIVATE_2
from framework.helper.tx_pool_builder import (
    BlockBuildOptions,
    DevGenesisContext,
    InputCell,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_block_from_template,
    build_rbf_replacement_tx,
    build_sized_tx,
    build_transfer_tx,
    calc_tx_hash,
    ckb_blake2b_hex,
    discover_dev_context,
    make_output_cell_input,
    mine_block,
    mine_empty_blocks,
    mine_tx_to_state,
    pack_transaction,
    proposal_short_id,
    serialized_size_in_block,
    wait_tx_pool_synced,
    wait_until,
)
from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    LightDevNode,
    LightNodeOptions,
    assert_jsonrpc_error,
    assert_jsonrpc_result,
    find_free_port,
    wait_rpc_ready,
)
from framework.subscription_asserter import (
    ALL_TOPICS,
    SubscriptionAsserter,
    assert_block_view_schema,
    assert_header_block_pair,
    assert_header_view_schema,
    assert_log_entry_schema,
    assert_no_cross_subscription_leak,
    assert_pool_transaction_entry_schema,
    assert_rejected_transaction_schema,
    assert_subscription_id,
    assert_ws_tcp_parity,
    decode_push_frame,
    parse_push_payload,
)
from framework.subscription_client import (
    BaseSubscriptionClient,
    TcpSubscriptionClient,
    WsSubscriptionClient,
)
from framework.util import get_project_root
from test_cases.subscription_v2.conftest import (
    DEFAULT_SUB_MODULES,
    SubNodeHandle,
    SubNodeSpec,
    connect_and_sync_sub_pair,
    generate_distinct_blocks,
)

pytestmark = [pytest.mark.domain_subscription]

_UTXO_SPLIT_COUNT = 40
_UTXO_CAPACITY = 1_000 * SHANNON_PER_CKB
_NORMAL_FEE = 5_000
_RBF_FEE = 60_000
_SMALL_POOL_LIMIT = 2_000
_PADDED_TX_SIZE = 600
_INVALIDATED_CHAIN_LEN = 1_000


@dataclass(frozen=True)
class TxBundle:
    """Pure-Python transaction paired with oracle metadata."""

    tx_dict: Dict[str, Any]
    tx_hash: str
    fee: int
    size_in_block: int
    input_cap: int
    output_cap: int


@dataclass(frozen=True)
class DualSubPair:
    """Bundled WS + TCP clients and their topic -> subscription_id maps."""

    ws_client: WsSubscriptionClient
    tcp_client: TcpSubscriptionClient
    ws_ids: Dict[str, str]
    tcp_ids: Dict[str, str]

    def clients(self) -> Tuple[WsSubscriptionClient, TcpSubscriptionClient]:
        return (self.ws_client, self.tcp_client)

    def ids_for(self, topic: str) -> Tuple[str, str]:
        return (self.ws_ids[topic], self.tcp_ids[topic])

    def drain_all(self, topic: Optional[str] = None) -> None:
        if topic is None:
            self.ws_client.drain_pushes()
            self.tcp_client.drain_pushes()
        else:
            self.ws_client.drain_pushes(sub_id=self.ws_ids[topic])
            self.tcp_client.drain_pushes(sub_id=self.tcp_ids[topic])

    def expect_silent(
        self,
        topic: Optional[str] = None,
        timeout: float = 0.3,
        predicate: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ) -> None:
        ws_id = None if topic is None else self.ws_ids[topic]
        tcp_id = None if topic is None else self.tcp_ids[topic]
        self.ws_client.expect_no_push(
            timeout=timeout, sub_id=ws_id, predicate=predicate
        )
        self.tcp_client.expect_no_push(
            timeout=timeout, sub_id=tcp_id, predicate=predicate
        )


@dataclass
class SubTopicEnv:
    """Shared funded single-node context for L0 FG-SUB-02 tests."""

    handle: SubNodeHandle
    asserter: SubscriptionAsserter
    dev_ctx: DevGenesisContext
    utxos: List[InputCell] = field(default_factory=list)
    _next_utxo: int = 0

    @property
    def client(self) -> Any:
        return self.handle.client

    def take_utxo(self) -> InputCell:
        assert self._next_utxo < len(self.utxos), "Exhausted pre-split UTXOs"
        cell = self.utxos[self._next_utxo]
        self._next_utxo += 1
        return cell

    def make_tx(
        self,
        inp: InputCell,
        fee: int = _NORMAL_FEE,
        data: str = "0x",
        extra_deps: Sequence[Dict[str, Any]] = (),
    ) -> TxBundle:
        return _build_secp_tx(
            self.dev_ctx, inp, fee=fee, data=data, extra_deps=extra_deps
        )


def _get_header(client: Any, block_hash: str) -> Dict[str, Any]:
    return assert_jsonrpc_result(client.call_full("get_header", [block_hash]))


def _build_secp_tx(
    dev_ctx: DevGenesisContext,
    inp: InputCell,
    fee: int = _NORMAL_FEE,
    data: str = "0x",
    extra_deps: Sequence[Dict[str, Any]] = (),
) -> TxBundle:
    out_cap = inp.capacity - fee
    out_spec = OutputSpec(capacity=out_cap, lock=dict(inp.lock), data=data)
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[inp],
            fee=fee,
            outputs=[out_spec],
            cell_deps=[dev_ctx.secp256k1_dep_group, *extra_deps],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    return TxBundle(
        tx_dict=tx_dict,
        tx_hash=calc_tx_hash(tx_dict),
        fee=fee,
        size_in_block=serialized_size_in_block(tx_dict),
        input_cap=inp.capacity,
        output_cap=out_cap,
    )


def _build_sized_secp_tx(
    dev_ctx: DevGenesisContext,
    inp: InputCell,
    fee: int,
    target_size: int,
) -> TxBundle:
    out_cap = inp.capacity - fee
    params = TxBuildParams(
        inputs=[inp],
        fee=fee,
        outputs=[OutputSpec(capacity=out_cap, lock=dict(inp.lock))],
        cell_deps=[dev_ctx.secp256k1_dep_group],
        private_key=ACCOUNT_PRIVATE_1,
    )
    tx_dict = build_sized_tx(params, target_size_in_block=target_size)
    return TxBundle(
        tx_dict=tx_dict,
        tx_hash=calc_tx_hash(tx_dict),
        fee=fee,
        size_in_block=serialized_size_in_block(tx_dict),
        input_cap=inp.capacity,
        output_cap=out_cap,
    )


def _split_genesis_utxos(
    client: Any, dev_ctx: DevGenesisContext, count: int
) -> List[InputCell]:
    lock = dict(dev_ctx.account1_cell.lock)
    change_cap = dev_ctx.account1_cell.capacity - count * _UTXO_CAPACITY - _NORMAL_FEE
    outputs = [OutputSpec(capacity=_UTXO_CAPACITY, lock=lock) for _ in range(count)]
    outputs.append(OutputSpec(capacity=change_cap, lock=lock))
    fund_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            fee=_NORMAL_FEE,
            outputs=outputs,
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    fund_hash = client.send_transaction(fund_tx, "passthrough")
    mine_tx_to_state(client, fund_hash, "committed")
    wait_tx_pool_synced(client)
    return [make_output_cell_input(fund_tx, idx) for idx in range(count)]


def _clear_pool_and_wait(client: Any) -> None:
    client.clear_tx_pool()
    wait_until(
        lambda: client.tx_pool_info()["pending"] == "0x0"
        and client.tx_pool_info()["proposed"] == "0x0",
        timeout=10.0,
        interval=0.05,
        desc="tx pool cleared",
    )


@contextmanager
def _ws_tcp_pair(handle: SubNodeHandle, topics: Sequence[str]) -> Iterator[DualSubPair]:
    ws_cli = handle.open_ws(timeout=10.0)
    try:
        tcp_cli = handle.open_tcp(timeout=10.0)
    except BaseException:
        ws_cli.close()
        raise
    try:
        ws_ids = {topic: ws_cli.subscribe(topic) for topic in topics}
        tcp_ids = {topic: tcp_cli.subscribe(topic) for topic in topics}
        yield DualSubPair(
            ws_client=ws_cli, tcp_client=tcp_cli, ws_ids=ws_ids, tcp_ids=tcp_ids
        )
    finally:
        ws_cli.close()
        tcp_cli.close()


def _strip_block_view_to_block(block_view: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a `BlockView` dict into a `Block` input payload (no `hash` keys)."""
    header = {k: v for k, v in block_view["header"].items() if k != "hash"}
    txs = [
        {k: v for k, v in tx_view.items() if k != "hash"}
        for tx_view in block_view["transactions"]
    ]
    uncles = [
        {
            "header": {k: v for k, v in uncle["header"].items() if k != "hash"},
            "proposals": list(uncle["proposals"]),
        }
        for uncle in block_view["uncles"]
    ]
    raw_block: Dict[str, Any] = {
        "header": header,
        "uncles": uncles,
        "transactions": txs,
        "proposals": list(block_view["proposals"]),
    }
    if "extension" in block_view:
        raw_block["extension"] = block_view["extension"]
    return raw_block


def _pred_pool_tx_hash(tx_hash: str) -> Callable[[Dict[str, Any]], bool]:
    def _match(frame: Dict[str, Any]) -> bool:
        payload = parse_push_payload(frame)
        return (
            isinstance(payload, dict)
            and isinstance(payload.get("transaction"), dict)
            and payload["transaction"].get("hash") == tx_hash
        )

    return _match


def _pred_rejected_tx_hash(tx_hash: str) -> Callable[[Dict[str, Any]], bool]:
    def _match(frame: Dict[str, Any]) -> bool:
        payload = parse_push_payload(frame)
        return (
            isinstance(payload, list)
            and len(payload) == 2
            and isinstance(payload[0], dict)
            and isinstance(payload[0].get("transaction"), dict)
            and payload[0]["transaction"].get("hash") == tx_hash
        )

    return _match


def _pred_rejected_in_set(hashes: Set[str]) -> Callable[[Dict[str, Any]], bool]:
    def _match(frame: Dict[str, Any]) -> bool:
        payload = parse_push_payload(frame)
        return (
            isinstance(payload, list)
            and len(payload) == 2
            and isinstance(payload[0], dict)
            and isinstance(payload[0].get("transaction"), dict)
            and payload[0]["transaction"].get("hash") in hashes
        )

    return _match


def _pred_log_block(
    block_num: int, block_hash: str
) -> Callable[[Dict[str, Any]], bool]:
    needle = f"block: {block_num}, hash: {block_hash}"

    def _match(frame: Dict[str, Any]) -> bool:
        payload = parse_push_payload(frame)
        return (
            isinstance(payload, dict)
            and payload.get("target") == "ckb_chain::verify"
            and needle in str(payload.get("message", ""))
        )

    return _match


def _pred_log_level(level: str) -> Callable[[Dict[str, Any]], bool]:
    def _match(frame: Dict[str, Any]) -> bool:
        payload = parse_push_payload(frame)
        return isinstance(payload, dict) and payload.get("level") == level

    return _match


def _wait_and_reconcile(
    pair: DualSubPair,
    asserter: SubscriptionAsserter,
    topic: str,
    predicate: Optional[Callable[[Dict[str, Any]], bool]] = None,
    timeout: float = 10.0,
) -> Any:
    """Wait on WS & TCP for `topic`, assert HTTP reconciliation & parity, return payload."""
    ws_id, tcp_id = pair.ids_for(topic)
    ws_frame = pair.ws_client.wait_push(
        sub_id=ws_id, predicate=predicate, timeout=timeout
    )
    tcp_frame = pair.tcp_client.wait_push(
        sub_id=tcp_id, predicate=predicate, timeout=timeout
    )
    ws_dec = asserter.assert_topic_matches_http(topic, ws_frame, expected_sub_id=ws_id)
    asserter.assert_topic_matches_http(topic, tcp_frame, expected_sub_id=tcp_id)
    assert_ws_tcp_parity([ws_frame], [tcp_frame], topic=topic)
    return ws_dec


def _wait_pool_status(
    client: Any, tx_hash: str, expected_status: str, timeout: float = 10.0
) -> Dict[str, Any]:
    holder: Dict[str, Any] = {}

    def _check() -> bool:
        detail = client.get_pool_tx_detail_info(tx_hash)
        if detail.get("entry_status") == expected_status:
            holder["detail"] = detail
            return True
        return False

    wait_until(
        _check,
        timeout=timeout,
        interval=0.05,
        desc=f"tx {tx_hash[:10]} detail status == {expected_status}",
    )
    return holder["detail"]


def _probe_ws_ping(host: str, port: int) -> bool:
    try:
        resp = requests.get(f"http://{host}:{port}/ping", timeout=0.5)
        return resp.status_code == 200 and resp.text.strip() == "pong"
    except requests.RequestException:
        return False


def _probe_tcp_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _restore_main_logger(client: Any) -> None:
    assert_jsonrpc_result(
        client.call_full(
            "update_main_logger",
            [{"filter": "info", "to_stdout": True, "to_file": True, "color": True}],
        )
    )


@pytest.fixture(scope="module", name="sub_env")
def fixture_sub_env(
    sub_golden_node: SubNodeHandle, sub_asserter: SubscriptionAsserter
) -> SubTopicEnv:
    """Pre-split funded UTXOs on `sub_golden_node` shared across L0 tests."""
    client = sub_golden_node.client
    dev_ctx = discover_dev_context(client)
    utxos = _split_genesis_utxos(client, dev_ctx, _UTXO_SPLIT_COUNT)
    return SubTopicEnv(
        handle=sub_golden_node,
        asserter=sub_asserter,
        dev_ctx=dev_ctx,
        utxos=utxos,
    )


# ---------------------------------------------------------------------------
# 1. Header & Block Topics (SUB-OUT-04 .. SUB-OUT-10) — L0 Smoke
# ---------------------------------------------------------------------------


# TEST-MAP: SUB-OUT-04
# TEST-MAP: SUB-OUT-05
# TEST-MAP: SUB-OUT-09
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("SUB-OUT-04", "SUB-OUT-05", "SUB-OUT-09")
def test_header_and_block_1to1_schema_and_http_reconcile(sub_env: SubTopicEnv) -> None:
    """Verify `new_tip_header` 12-key schema, 3-block chain parity, and 1:1 block lockstep."""
    client = sub_env.client
    _clear_pool_and_wait(client)

    tx_commit = sub_env.make_tx(sub_env.take_utxo())
    assert (
        client.send_transaction(tx_commit.tx_dict, "passthrough") == tx_commit.tx_hash
    )
    mine_tx_to_state(client, tx_commit.tx_hash, "proposed")

    start_hdr = client.get_tip_header("0x1")
    prev_num = int(start_hdr["number"], 16)
    prev_hash = start_hdr["hash"]

    with _ws_tcp_pair(sub_env.handle, ("new_tip_header", "new_tip_block")) as pair:
        mined_hashes = [
            mine_block(client),
            *generate_distinct_blocks(client, 2),
        ]
        last_hdr: Dict[str, Any] = {}
        for expected_hash in mined_hashes:
            hdr = _wait_and_reconcile(pair, sub_env.asserter, "new_tip_header")
            blk = _wait_and_reconcile(pair, sub_env.asserter, "new_tip_block")
            assert_header_block_pair(hdr, blk)
            assert hdr["hash"] == expected_hash
            assert int(hdr["number"], 16) == prev_num + 1
            assert hdr["parent_hash"] == prev_hash
            prev_num += 1
            prev_hash = expected_hash
            last_hdr = hdr

        assert client.get_tip_header("0x1") == last_hdr
        pair.expect_silent(timeout=0.25)


def _assert_empty_block_without_extension(
    client: Any, pair: DualSubPair, asserter: SubscriptionAsserter
) -> None:
    """Submit a cellbase-only block with `extension=None`, reconcile, then truncate back."""
    tpl = client.get_block_template()
    parent_hash = tpl["parent_hash"]
    raw_no_ext = build_block_from_template(
        tpl, BlockBuildOptions(include_transactions=False, include_proposals=False)
    )
    raw_no_ext["extension"] = None
    no_ext_hash = assert_jsonrpc_result(
        client.call_full("process_block_without_verify", [raw_no_ext, False])
    )
    wait_tx_pool_synced(client)

    pushed = _wait_and_reconcile(pair, asserter, "new_tip_block")
    assert pushed["header"]["hash"] == no_ext_hash
    assert "extension" not in pushed
    assert set(pushed.keys()) == {"header", "uncles", "transactions", "proposals"}
    assert len(pushed["transactions"]) == 1
    assert (
        client.get_block_by_number(pushed["header"]["number"], "0x2", False) == pushed
    )

    # Truncate back to parent_hash so consensus stays clean for subsequent blocks
    client.truncate(parent_hash)
    wait_until(
        lambda: client.get_tip_header()["hash"] == parent_hash,
        timeout=10.0,
        interval=0.05,
        desc="truncate no-extension probe block",
    )
    wait_tx_pool_synced(client)


# TEST-MAP: SUB-OUT-07
# TEST-MAP: SUB-OUT-08
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("SUB-OUT-07", "SUB-OUT-08")
def test_new_tip_block_empty_and_nonempty_with_extension_reconcile(
    sub_env: SubTopicEnv,
) -> None:
    """Verify `new_tip_block` 4-key (no extension) vs 5-key (32B extension + tx + proposal)."""
    client = sub_env.client
    _clear_pool_and_wait(client)

    # 1. Cellbase-only block without `extension` -> exact 4 keys (skip_serializing_if)
    # Run before staging txs because truncating the probe block clears tx_pool.
    with _ws_tcp_pair(sub_env.handle, ("new_tip_block",)) as pair:
        _assert_empty_block_without_extension(client, pair, sub_env.asserter)

    # 2. Non-empty block with tx_commit, proposal, and valid 32B RFC0044 extension
    tx_commit = sub_env.make_tx(sub_env.take_utxo())
    assert (
        client.send_transaction(tx_commit.tx_dict, "passthrough") == tx_commit.tx_hash
    )
    mine_tx_to_state(client, tx_commit.tx_hash, "proposed")

    tx_prop = sub_env.make_tx(sub_env.take_utxo())
    assert client.send_transaction(tx_prop.tx_dict, "passthrough") == tx_prop.tx_hash
    prop_short_id = proposal_short_id(tx_prop.tx_hash)

    with _ws_tcp_pair(sub_env.handle, ("new_tip_block",)) as pair:
        tpl = client.get_block_template()
        expected_ext = tpl["extension"]
        assert isinstance(expected_ext, str) and len(expected_ext) == 66
        raw_blk = build_block_from_template(
            tpl,
            BlockBuildOptions(
                include_transactions=True,
                include_proposals=True,
                extra_proposals=[prop_short_id],
            ),
        )
        ext_hash = client.submit_block(tpl["work_id"], raw_blk)
        wait_tx_pool_synced(client)

        pushed_ext = _wait_and_reconcile(pair, sub_env.asserter, "new_tip_block")
        assert pushed_ext["header"]["hash"] == ext_hash
        assert set(pushed_ext.keys()) == {
            "header",
            "uncles",
            "transactions",
            "proposals",
            "extension",
        }
        assert pushed_ext["extension"] == expected_ext
        assert prop_short_id in pushed_ext["proposals"]
        tx_hashes = [tx_obj["hash"] for tx_obj in pushed_ext["transactions"]]
        assert tx_commit.tx_hash in tx_hashes

        assert (
            client.get_block_by_number(pushed_ext["header"]["number"], "0x2", False)
            == pushed_ext
        )
        tx_view = client.get_transaction(tx_commit.tx_hash, "0x2", False)
        tx_idx = tx_hashes.index(tx_commit.tx_hash)
        assert pushed_ext["transactions"][tx_idx] == tx_view["transaction"]
        blk_cycles = client.get_block(ext_hash, "0x2", True)
        assert blk_cycles["cycles"][tx_idx - 1] == tx_view["cycles"]

    _clear_pool_and_wait(client)


def _assert_header_block_push(
    pair: DualSubPair, asserter: SubscriptionAsserter, expected_hash: str
) -> None:
    hdr = _wait_and_reconcile(pair, asserter, "new_tip_header")
    blk = _wait_and_reconcile(pair, asserter, "new_tip_block")
    assert hdr["hash"] == expected_hash
    assert_header_block_pair(hdr, blk)


# TEST-MAP: SUB-OUT-06
# TEST-MAP: SUB-OUT-10
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("SUB-OUT-06", "SUB-OUT-10")
def test_header_and_block_silent_boundaries_and_process_without_verify(
    sub_env: SubTopicEnv,
) -> None:
    """Verify duplicate, sidechain, and truncate silence; verify process_block_without_verify."""
    client = sub_env.client
    _clear_pool_and_wait(client)

    tpl = client.get_block_template()
    parent_hash = tpl["parent_hash"]
    blk_opts = BlockBuildOptions(include_transactions=False, include_proposals=False)
    blk_main = build_block_from_template(tpl, blk_opts)
    blk_main["header"]["nonce"] = "0x1"
    blk_side = build_block_from_template(tpl, blk_opts)
    blk_side["header"]["nonce"] = "0x2"

    main_hash = client.submit_block(tpl["work_id"], blk_main)
    wait_tx_pool_synced(client)
    pbwv_input = _strip_block_view_to_block(client.get_block(main_hash, "0x2", False))
    # Distinct nonce guarantees a brand-new unverified block hash with valid roots/DAO
    pbwv_input["header"]["nonce"] = "0x3"

    with _ws_tcp_pair(sub_env.handle, ("new_tip_header", "new_tip_block")) as pair:
        # 1. Duplicate tip block -> idempotent result matching main_hash, tip unchanged, silent
        dup_resp = client.call_full("submit_block", [tpl["work_id"], blk_main])
        assert assert_jsonrpc_result(dup_resp) == main_hash
        assert client.get_tip_header()["hash"] == main_hash

        # 2. Equal-height sidechain/uncle block (new_best_block == false) -> silent
        side_hash = client.submit_block(tpl["work_id"], blk_side)
        assert side_hash != main_hash
        assert client.get_tip_header()["hash"] == main_hash
        assert client.get_fork_block(side_hash, "0x2") is not None

        # 3. Truncate back 1 block -> silent
        client.truncate(parent_hash)
        wait_until(
            lambda: client.get_tip_header()["hash"] == parent_hash,
            timeout=10.0,
            interval=0.05,
            desc="truncate to parent_hash",
        )
        wait_tx_pool_synced(client)
        pair.expect_silent(timeout=0.35)

        # 4. process_block_without_verify advancing tip -> pushes header + block
        pbwv_hash = assert_jsonrpc_result(
            client.call_full("process_block_without_verify", [pbwv_input, False])
        )
        assert pbwv_hash is not None and pbwv_hash != main_hash
        wait_tx_pool_synced(client)
        _assert_header_block_push(pair, sub_env.asserter, pbwv_hash)

        # 5. Sentinel generate_block confirms single clean push
        sentinel_hash = client.generate_block()
        _assert_header_block_push(pair, sub_env.asserter, sentinel_hash)


# ---------------------------------------------------------------------------
# 2. Transaction Topics: new_tx, proposed_tx, orphan & window (SUB-OUT-11..15)
# ---------------------------------------------------------------------------


def _assert_new_tx_math_oracle(
    client: Any, entry: Dict[str, Any], bundle: TxBundle, before_ms: int
) -> None:
    expected_cycles = client.estimate_cycles(bundle.tx_dict)["cycles"]
    assert int(entry["fee"], 16) == bundle.input_cap - bundle.output_cap
    assert int(entry["size"], 16) == len(pack_transaction(bundle.tx_dict)) + 4
    assert int(entry["size"], 16) == bundle.size_in_block
    assert entry["cycles"] == expected_cycles
    after_ms = int(time.time() * 1000)
    assert before_ms - 60_000 <= int(entry["timestamp"], 16) <= after_ms + 60_000


def _mine_until_entry_status(
    client: Any,
    tx_hash: str,
    target_status: str,
    extra_proposals: Sequence[str] = (),
    max_blocks: int = 16,
) -> None:
    if extra_proposals:
        mine_block(
            client,
            BlockBuildOptions(
                include_transactions=False,
                include_proposals=False,
                extra_proposals=extra_proposals,
            ),
        )
    empty_opts = BlockBuildOptions(include_transactions=False, include_proposals=False)
    for _ in range(max_blocks):
        if client.get_pool_tx_detail_info(tx_hash)["entry_status"] == target_status:
            return
        mine_block(client, options=empty_opts)
    raise AssertionError(
        f"Tx {tx_hash} did not reach {target_status!r} within {max_blocks} blocks"
    )


def _propose_tx_past_closest(client: Any, tx_hash: str) -> None:
    mine_block(
        client,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[proposal_short_id(tx_hash)],
        ),
    )
    closest = int(client.get_consensus()["tx_proposal_window"]["closest"], 16)
    mine_empty_blocks(client, closest)


# TEST-MAP: SUB-OUT-11
# TEST-MAP: SUB-OUT-12
# TEST-MAP: SUB-OUT-14
# TEST-MAP: SUB-OUT-15
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("SUB-OUT-11", "SUB-OUT-12", "SUB-OUT-14", "SUB-OUT-15")
def test_new_and_proposed_transaction_oracle_dual_paths_and_window_expiry(
    sub_env: SubTopicEnv,
) -> None:
    """Verify `new_transaction` math oracle, dual `proposed_transaction` paths, and expiry."""
    client = sub_env.client
    _clear_pool_and_wait(client)

    topics = ("new_transaction", "proposed_transaction", "rejected_transaction")
    with _ws_tcp_pair(sub_env.handle, topics) as pair:
        # Path A: Pending -> Gap (silent) -> Proposed (#1) -> expire (silent) -> Proposed (#2)
        tx_a = sub_env.make_tx(sub_env.take_utxo(), fee=7_500, data="0x1122")
        before_ms = int(time.time() * 1000)
        assert client.send_transaction(tx_a.tx_dict, "passthrough") == tx_a.tx_hash
        entry_a = _wait_and_reconcile(
            pair, sub_env.asserter, "new_transaction", _pred_pool_tx_hash(tx_a.tx_hash)
        )
        _assert_new_tx_math_oracle(client, entry_a, tx_a, before_ms)
        orig_ts = entry_a["timestamp"]

        mine_block(
            client,
            BlockBuildOptions(
                include_transactions=False,
                include_proposals=False,
                extra_proposals=[proposal_short_id(tx_a.tx_hash)],
            ),
        )
        assert client.get_pool_tx_detail_info(tx_a.tx_hash)["entry_status"] == "gap"
        pair.expect_silent("proposed_transaction", timeout=0.3)

        _mine_until_entry_status(client, tx_a.tx_hash, "proposed")
        prop1 = _wait_and_reconcile(
            pair,
            sub_env.asserter,
            "proposed_transaction",
            _pred_pool_tx_hash(tx_a.tx_hash),
        )
        assert prop1["timestamp"] == orig_ts
        pair.expect_silent("proposed_transaction", timeout=0.25)
        ws_prop_after_p1 = sum(
            1
            for f in pair.ws_client.all_pushes
            if f["params"]["subscription"] == pair.ws_ids["proposed_transaction"]
        )
        tcp_prop_after_p1 = sum(
            1
            for f in pair.tcp_client.all_pushes
            if f["params"]["subscription"] == pair.tcp_ids["proposed_transaction"]
        )
        assert ws_prop_after_p1 == 1 and tcp_prop_after_p1 == 1
        pair.drain_all()

        _mine_until_entry_status(client, tx_a.tx_hash, "pending")
        pair.expect_silent("new_transaction", timeout=0.3)
        pair.expect_silent("rejected_transaction", timeout=0.3)
        pair.expect_silent("proposed_transaction", timeout=0.2)

        _mine_until_entry_status(
            client,
            tx_a.tx_hash,
            "proposed",
            extra_proposals=[proposal_short_id(tx_a.tx_hash)],
        )
        prop2 = _wait_and_reconcile(
            pair,
            sub_env.asserter,
            "proposed_transaction",
            _pred_pool_tx_hash(tx_a.tx_hash),
        )
        assert prop2["timestamp"] == orig_ts
        pair.expect_silent("proposed_transaction", timeout=0.25)
        assert (
            sum(
                1
                for f in pair.ws_client.all_pushes
                if f["params"]["subscription"] == pair.ws_ids["proposed_transaction"]
            )
            == ws_prop_after_p1 + 1
            == 2
        )
        assert (
            sum(
                1
                for f in pair.tcp_client.all_pushes
                if f["params"]["subscription"] == pair.tcp_ids["proposed_transaction"]
            )
            == tcp_prop_after_p1 + 1
            == 2
        )

        # Path B: pre-proposed past closest -> enters Proposed directly (no new_transaction)
        tx_b = sub_env.make_tx(sub_env.take_utxo(), fee=6_000, data="0x3344")
        _propose_tx_past_closest(client, tx_b.tx_hash)
        pair.drain_all()
        path_b_starts = (
            len(pair.ws_client.all_pushes),
            len(pair.tcp_client.all_pushes),
        )
        assert client.send_transaction(tx_b.tx_dict, "passthrough") == tx_b.tx_hash
        assert (
            client.get_pool_tx_detail_info(tx_b.tx_hash)["entry_status"] == "proposed"
        )
        _wait_and_reconcile(
            pair,
            sub_env.asserter,
            "proposed_transaction",
            _pred_pool_tx_hash(tx_b.tx_hash),
        )
        _assert_proposed_hashes_since(pair, path_b_starts, [tx_b.tx_hash])
        pair.expect_silent("new_transaction", timeout=0.3)
        pair.expect_silent("rejected_transaction", timeout=0.1)

    _clear_pool_and_wait(client)


def _assert_proposed_hashes_since(
    pair: DualSubPair, starts: Tuple[int, int], expected_hashes: List[str]
) -> None:
    """Assert WS & TCP `proposed_transaction` arrivals since `starts` equal `expected_hashes`."""
    pair.expect_silent("proposed_transaction", timeout=0.25)
    for cli, start_idx, sid in (
        (pair.ws_client, starts[0], pair.ws_ids["proposed_transaction"]),
        (pair.tcp_client, starts[1], pair.tcp_ids["proposed_transaction"]),
    ):
        actual = [
            parse_push_payload(f, expected_sub_id=sid)["transaction"]["hash"]
            for f in cli.all_pushes[start_idx:]
            if f["params"]["subscription"] == sid
        ]
        assert actual == expected_hashes, f"Expected {expected_hashes}, got {actual}"


def _verify_orphan_entry_silence_and_wakeup(
    sub_env: SubTopicEnv,
    peer_handle: SubNodeHandle,
) -> None:
    """Stage an orphan tx on `peer_handle` via P2P relay, verify silence, then wake it."""
    src_client = sub_env.client
    peer_client = peer_handle.client
    peer_asserter = SubscriptionAsserter(peer_client)
    connect_and_sync_sub_pair(sub_env.handle, peer_handle, wait_indexer=False)

    tx_parent = sub_env.make_tx(sub_env.take_utxo(), fee=_NORMAL_FEE)
    tx_orphan = sub_env.make_tx(
        make_output_cell_input(tx_parent.tx_dict, 0), fee=_NORMAL_FEE
    )
    assert (
        src_client.send_transaction(tx_parent.tx_dict, "passthrough")
        == tx_parent.tx_hash
    )
    wait_until(
        lambda: tx_parent.tx_hash in peer_client.get_raw_tx_pool(False)["pending"],
        timeout=15.0,
        interval=0.05,
        desc="parent tx relayed to peer",
    )
    assert peer_client.remove_transaction(tx_parent.tx_hash) is True

    with _ws_tcp_pair(peer_handle, ("new_transaction",)) as peer_pair:
        assert (
            src_client.send_transaction(tx_orphan.tx_dict, "passthrough")
            == tx_orphan.tx_hash
        )
        wait_until(
            lambda: int(peer_client.tx_pool_info()["orphan"], 16) >= 1,
            timeout=15.0,
            interval=0.05,
            desc="orphan tx entered peer orphan pool",
        )
        peer_pair.expect_silent("new_transaction", timeout=0.35)

        assert (
            peer_client.send_transaction(tx_parent.tx_dict, "passthrough")
            == tx_parent.tx_hash
        )
        _wait_pool_status(peer_client, tx_orphan.tx_hash, "pending")
        _wait_and_reconcile(
            peer_pair,
            peer_asserter,
            "new_transaction",
            _pred_pool_tx_hash(tx_parent.tx_hash),
        )
        _wait_and_reconcile(
            peer_pair,
            peer_asserter,
            "new_transaction",
            _pred_pool_tx_hash(tx_orphan.tx_hash),
        )
        assert peer_client.tx_pool_info()["orphan"] == "0x0"


# TEST-MAP: SUB-OUT-13
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("SUB-OUT-13")
def test_new_transaction_triggers_silent_boundaries_and_orphan_wakeup(
    sub_env: SubTopicEnv,
    sub_custom_node_factory: Callable[..., SubNodeHandle],
) -> None:
    """Verify Pending/Gap push, pre-proposed/failed/preflight silence, and orphan wakeup."""
    client = sub_env.client
    _clear_pool_and_wait(client)

    with _ws_tcp_pair(
        sub_env.handle, ("new_transaction", "proposed_transaction")
    ) as pair:
        # 1. Pending -> pushes new_transaction
        tx_pend = sub_env.make_tx(sub_env.take_utxo(), fee=_NORMAL_FEE)
        assert (
            client.send_transaction(tx_pend.tx_dict, "passthrough") == tx_pend.tx_hash
        )
        _wait_and_reconcile(
            pair,
            sub_env.asserter,
            "new_transaction",
            _pred_pool_tx_hash(tx_pend.tx_hash),
        )

        # 2. Gap -> pushes new_transaction, NOT proposed_transaction
        tx_gap = sub_env.make_tx(sub_env.take_utxo(), fee=_NORMAL_FEE)
        mine_block(
            client,
            BlockBuildOptions(
                include_transactions=False,
                include_proposals=False,
                extra_proposals=[proposal_short_id(tx_gap.tx_hash)],
            ),
        )
        assert client.send_transaction(tx_gap.tx_dict, "passthrough") == tx_gap.tx_hash
        assert client.get_pool_tx_detail_info(tx_gap.tx_hash)["entry_status"] == "gap"
        _wait_and_reconcile(
            pair,
            sub_env.asserter,
            "new_transaction",
            _pred_pool_tx_hash(tx_gap.tx_hash),
        )
        pair.expect_silent("proposed_transaction", timeout=0.25)

        # 3. Pre-proposed past closest -> pushes proposed_transaction ONLY
        tx_pre = sub_env.make_tx(sub_env.take_utxo(), fee=_NORMAL_FEE)
        _propose_tx_past_closest(client, tx_pre.tx_hash)
        pair.drain_all()
        assert client.send_transaction(tx_pre.tx_dict, "passthrough") == tx_pre.tx_hash
        _wait_and_reconcile(
            pair,
            sub_env.asserter,
            "proposed_transaction",
            _pred_pool_tx_hash(tx_pre.tx_hash),
        )
        pair.expect_silent("new_transaction", timeout=0.25)

        # 4. Duplicate -1107, sync failure -1104, test_tx_pool_accept, estimate_cycles -> silent
        assert_jsonrpc_error(
            client.call_full("send_transaction", [tx_pend.tx_dict, "passthrough"]),
            -1107,
        )
        tx_low = sub_env.make_tx(sub_env.take_utxo(), fee=10)
        assert_jsonrpc_error(
            client.call_full("send_transaction", [tx_low.tx_dict, "passthrough"]), -1104
        )
        tx_probe = sub_env.make_tx(sub_env.take_utxo(), fee=_NORMAL_FEE)
        assert_jsonrpc_result(
            client.call_full("test_tx_pool_accept", [tx_probe.tx_dict, "passthrough"])
        )
        assert_jsonrpc_result(client.call_full("estimate_cycles", [tx_probe.tx_dict]))
        pair.expect_silent("new_transaction", timeout=0.3)

    _clear_pool_and_wait(client)

    # 5. Orphan entry (silent) -> parent submission wakes orphan (pushes new_transaction)
    peer_handle = sub_custom_node_factory(
        name="sub_orphan_peer", premine_blocks=0, wait_indexer=False
    )
    _verify_orphan_entry_silence_and_wakeup(sub_env, peer_handle)
    _clear_pool_and_wait(client)


# ---------------------------------------------------------------------------
# 3. Rejected Transaction Silence, Schema & RBF Descendants (SUB-OUT-16, 18, SUB-ST-07)
# ---------------------------------------------------------------------------


def _build_bad_script_tx(dev_ctx: DevGenesisContext, inp: InputCell) -> Dict[str, Any]:
    return build_transfer_tx(
        TxBuildParams(
            inputs=[inp],
            fee=_NORMAL_FEE,
            outputs=[
                OutputSpec(capacity=inp.capacity - _NORMAL_FEE, lock=dict(inp.lock))
            ],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_2,
        )
    )


def _build_nonstandard_output_tx(
    dev_ctx: DevGenesisContext, inp: InputCell
) -> Dict[str, Any]:
    nonstandard_lock = {
        "code_hash": "0x" + "99" * 32,
        "hash_type": "type",
        "args": "0x1234",
    }
    return build_transfer_tx(
        TxBuildParams(
            inputs=[inp],
            fee=_NORMAL_FEE,
            outputs=[
                OutputSpec(capacity=inp.capacity - _NORMAL_FEE, lock=nonstandard_lock)
            ],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )


def _trigger_six_silent_reject_counterexamples(
    sub_env: SubTopicEnv, pair: DualSubPair
) -> None:
    """Exercise all 6 actions that must never emit `rejected_transaction`."""
    client = sub_env.client
    # 1. Sync low fee (-1104)
    tx_low = sub_env.make_tx(sub_env.take_utxo(), fee=10)
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_low.tx_dict, "passthrough"]), -1104
    )
    # 2. Sync script failure (-302)
    tx_bad_sig = _build_bad_script_tx(sub_env.dev_ctx, sub_env.take_utxo())
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_bad_sig, "passthrough"]), -302
    )
    # 3. Sync outputs_validator="well_known_scripts_only" (-1102)
    tx_nonstd = _build_nonstandard_output_tx(sub_env.dev_ctx, sub_env.take_utxo())
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_nonstd, "well_known_scripts_only"]),
        -1102,
    )
    # 4. Sync duplicate (-1107) + 5. remove_transaction
    tx_rm = sub_env.make_tx(sub_env.take_utxo(), fee=_NORMAL_FEE)
    assert client.send_transaction(tx_rm.tx_dict, "passthrough") == tx_rm.tx_hash
    _wait_and_reconcile(
        pair, sub_env.asserter, "new_transaction", _pred_pool_tx_hash(tx_rm.tx_hash)
    )
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_rm.tx_dict, "passthrough"]), -1107
    )
    assert client.remove_transaction(tx_rm.tx_hash) is True

    # 6. clear_tx_pool
    tx_clr = sub_env.make_tx(sub_env.take_utxo(), fee=_NORMAL_FEE)
    assert client.send_transaction(tx_clr.tx_dict, "passthrough") == tx_clr.tx_hash
    _wait_and_reconcile(
        pair, sub_env.asserter, "new_transaction", _pred_pool_tx_hash(tx_clr.tx_hash)
    )
    _clear_pool_and_wait(client)


# TEST-MAP: SUB-OUT-16
# TEST-MAP: SUB-OUT-18
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("SUB-OUT-16", "SUB-OUT-18")
def test_rejected_transaction_silent_counterexamples_and_rbf_reconcile(
    sub_env: SubTopicEnv,
) -> None:
    """Verify 6 silent reject counterexamples followed by an RBF sentinel reconciled vs HTTP."""
    client = sub_env.client
    _clear_pool_and_wait(client)

    with _ws_tcp_pair(
        sub_env.handle, ("new_transaction", "rejected_transaction")
    ) as pair:
        _trigger_six_silent_reject_counterexamples(sub_env, pair)

        # 7. Sentinel RBF replacement -> VERY FIRST rejected_transaction frame (no predicate)
        sentinel_inp = sub_env.take_utxo()
        tx_old = sub_env.make_tx(sentinel_inp, fee=_NORMAL_FEE, data="0xaa")
        assert client.send_transaction(tx_old.tx_dict, "passthrough") == tx_old.tx_hash
        orig_entry = _wait_and_reconcile(
            pair,
            sub_env.asserter,
            "new_transaction",
            _pred_pool_tx_hash(tx_old.tx_hash),
        )

        tx_new = sub_env.make_tx(sentinel_inp, fee=_RBF_FEE, data="0xbb")
        assert client.send_transaction(tx_new.tx_dict, "passthrough") == tx_new.tx_hash

        rej_entry, rej_obj = _wait_and_reconcile(
            pair, sub_env.asserter, "rejected_transaction"
        )
        assert rej_entry == orig_entry
        assert rej_obj["type"] == "RBFRejected"
        assert tx_new.tx_hash in rej_obj["description"]
        pair.expect_silent("rejected_transaction", timeout=0.25)

    _clear_pool_and_wait(client)


def _build_rbf_pair_tx(
    dev_ctx: DevGenesisContext, base_inp: InputCell, new_fee: int, change_data: str
) -> Tuple[Dict[str, Any], str]:
    tx_dict = build_rbf_replacement_tx(
        TxBuildParams(
            inputs=[base_inp],
            fee=_NORMAL_FEE,
            outputs=[
                OutputSpec(
                    capacity=base_inp.capacity - _NORMAL_FEE, lock=dict(base_inp.lock)
                )
            ],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        ),
        new_fee=new_fee,
        change_data=change_data,
    )
    return tx_dict, calc_tx_hash(tx_dict)


def _assert_rbf_window_counts_and_parity(
    pair: DualSubPair,
    starts: Tuple[int, int],
    expected_rej_hashes: Set[str],
    expected_new_hash: str,
) -> None:
    """Assert exact RBF window cardinality (2 rejected + 1 new) & WS/TCP ordered parity."""
    pair.expect_silent("rejected_transaction", timeout=0.25)
    pair.expect_silent("new_transaction", timeout=0.25)
    ws_win = pair.ws_client.all_pushes[starts[0] :]
    tcp_win = pair.tcp_client.all_pushes[starts[1] :]
    ws_rej = [
        f
        for f in ws_win
        if f["params"]["subscription"] == pair.ws_ids["rejected_transaction"]
    ]
    tcp_rej = [
        f
        for f in tcp_win
        if f["params"]["subscription"] == pair.tcp_ids["rejected_transaction"]
    ]
    ws_new = [
        f
        for f in ws_win
        if f["params"]["subscription"] == pair.ws_ids["new_transaction"]
    ]
    tcp_new = [
        f
        for f in tcp_win
        if f["params"]["subscription"] == pair.tcp_ids["new_transaction"]
    ]
    assert len(ws_rej) == 2 and len(tcp_rej) == 2
    assert len(ws_new) == 1 and len(tcp_new) == 1
    assert {
        parse_push_payload(f)[0]["transaction"]["hash"] for f in ws_rej
    } == expected_rej_hashes
    assert parse_push_payload(ws_new[0])["transaction"]["hash"] == expected_new_hash
    assert_ws_tcp_parity(ws_rej, tcp_rej, topic="rejected_transaction")
    assert_ws_tcp_parity(ws_new, tcp_new, topic="new_transaction")


# TEST-MAP: SUB-ST-07
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("SUB-ST-07")
def test_rbf_descendant_chain_eviction_and_full_view_reconcile(
    sub_env: SubTopicEnv,
) -> None:
    """Verify RBF replacing parent->child `A->B` rejects both A & B and submits `A'`."""
    _clear_pool_and_wait(sub_env.client)

    base_inp = sub_env.take_utxo()
    tx_a = sub_env.make_tx(base_inp, fee=_NORMAL_FEE, data="0x01")
    tx_b = sub_env.make_tx(make_output_cell_input(tx_a.tx_dict, 0), fee=_NORMAL_FEE)
    tx_a_prime, tx_a_prime_hash = _build_rbf_pair_tx(
        sub_env.dev_ctx, base_inp, new_fee=100_000, change_data="0x02"
    )

    with _ws_tcp_pair(
        sub_env.handle, ("new_transaction", "rejected_transaction")
    ) as pair:
        assert (
            sub_env.client.send_transaction(tx_a.tx_dict, "passthrough") == tx_a.tx_hash
        )
        orig_a = _wait_and_reconcile(
            pair, sub_env.asserter, "new_transaction", _pred_pool_tx_hash(tx_a.tx_hash)
        )
        assert (
            sub_env.client.send_transaction(tx_b.tx_dict, "passthrough") == tx_b.tx_hash
        )
        orig_b = _wait_and_reconcile(
            pair, sub_env.asserter, "new_transaction", _pred_pool_tx_hash(tx_b.tx_hash)
        )

        pair.drain_all()
        rbf_starts = (len(pair.ws_client.all_pushes), len(pair.tcp_client.all_pushes))
        assert (
            sub_env.client.send_transaction(tx_a_prime, "passthrough")
            == tx_a_prime_hash
        )

        for old_hash, orig_entry in ((tx_a.tx_hash, orig_a), (tx_b.tx_hash, orig_b)):
            rej_entry, rej_obj = _wait_and_reconcile(
                pair,
                sub_env.asserter,
                "rejected_transaction",
                _pred_rejected_tx_hash(old_hash),
            )
            assert rej_entry == orig_entry
            assert rej_obj["type"] == "RBFRejected"
            assert tx_a_prime_hash in rej_obj["description"]

        assert int(
            _wait_and_reconcile(
                pair,
                sub_env.asserter,
                "new_transaction",
                _pred_pool_tx_hash(tx_a_prime_hash),
            )["timestamp"],
            16,
        ) >= max(int(orig_a["timestamp"], 16), int(orig_b["timestamp"], 16))
        _assert_rbf_window_counts_and_parity(
            pair, rbf_starts, {tx_a.tx_hash, tx_b.tx_hash}, tx_a_prime_hash
        )
        pending = sub_env.client.get_raw_tx_pool(True)["pending"]
        assert tx_a.tx_hash not in pending and tx_b.tx_hash not in pending
        assert tx_a_prime_hash in pending

    _clear_pool_and_wait(sub_env.client)


# ---------------------------------------------------------------------------
# 4. Log Topic: Schema, Verify Reconcile, Hot-Filter & Isolation (SUB-OUT-19..22)
# ---------------------------------------------------------------------------


# TEST-MAP: SUB-OUT-19
# TEST-MAP: SUB-OUT-20
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("SUB-OUT-19", "SUB-OUT-20")
def test_log_topic_schema_no_ansi_and_verify_block_reconcile(
    sub_env: SubTopicEnv,
) -> None:
    """Verify `log` 4-key schema, UTC ms date, zero ANSI with color=true, and block log parity."""
    client = sub_env.client
    _restore_main_logger(client)

    with _ws_tcp_pair(sub_env.handle, ("log",)) as pair:
        pair.drain_all()
        block_hash = client.generate_block()
        tip_hdr = client.get_tip_header("0x1")
        block_num = int(tip_hdr["number"], 16)
        assert tip_hdr["hash"] == block_hash

        log_entry = _wait_and_reconcile(
            pair, sub_env.asserter, "log", _pred_log_block(block_num, block_hash)
        )
        assert log_entry["level"] == "info"
        assert log_entry["target"] == "ckb_chain::verify"
        assert f"block: {block_num}, hash: {block_hash}" in log_entry["message"]


def _mine_and_assert_log_suppressed(
    client: Any, pair: DualSubPair, filter_spec: str
) -> None:
    assert_jsonrpc_result(
        client.call_full("update_main_logger", [{"filter": filter_spec}])
    )
    pair.drain_all()
    blk_hash = client.generate_block()
    blk_num = int(_get_header(client, blk_hash)["number"], 16)
    pair.ws_client.wait_push(sub_id=pair.ws_ids["new_tip_header"], timeout=10.0)
    pair.tcp_client.wait_push(sub_id=pair.tcp_ids["new_tip_header"], timeout=10.0)
    pair.expect_silent(
        "log", timeout=0.35, predicate=_pred_log_block(blk_num, blk_hash)
    )


# TEST-MAP: SUB-OUT-21
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("SUB-OUT-21")
def test_log_topic_hot_update_main_logger_filtering(sub_env: SubTopicEnv) -> None:
    """Verify `update_main_logger` hot-switching off/error/info/debug on one live subscription."""
    client = sub_env.client
    try:
        with _ws_tcp_pair(sub_env.handle, ("log", "new_tip_header")) as pair:
            # 1 & 2. filter="off" and filter="error" suppress info block logs
            _mine_and_assert_log_suppressed(client, pair, "off")
            _mine_and_assert_log_suppressed(client, pair, "error")

            # 3. filter="info" immediately resumes info block logs
            assert_jsonrpc_result(
                client.call_full("update_main_logger", [{"filter": "info"}])
            )
            pair.drain_all()
            h_info = client.generate_block()
            num_info = int(_get_header(client, h_info)["number"], 16)
            _wait_and_reconcile(pair, sub_env.asserter, "new_tip_header")
            info_log = _wait_and_reconcile(
                pair, sub_env.asserter, "log", _pred_log_block(num_info, h_info)
            )
            assert info_log["level"] == "info"

            # 4. filter="debug" immediately streams debug-level logs
            assert_jsonrpc_result(
                client.call_full("update_main_logger", [{"filter": "debug"}])
            )
            pair.drain_all()
            tx_dbg = sub_env.make_tx(sub_env.take_utxo(), fee=_NORMAL_FEE)
            assert (
                client.send_transaction(tx_dbg.tx_dict, "passthrough") == tx_dbg.tx_hash
            )
            client.generate_block()
            dbg_ws = pair.ws_client.wait_push(
                sub_id=pair.ws_ids["log"],
                predicate=_pred_log_level("debug"),
                timeout=10.0,
            )
            dbg_tcp = pair.tcp_client.wait_push(
                sub_id=pair.tcp_ids["log"],
                predicate=_pred_log_level("debug"),
                timeout=10.0,
            )
            assert (
                sub_env.asserter.assert_log_entry(dbg_ws, pair.ws_ids["log"])["level"]
                == "debug"
            )
            assert (
                sub_env.asserter.assert_log_entry(dbg_tcp, pair.tcp_ids["log"])["level"]
                == "debug"
            )
    finally:
        _restore_main_logger(client)
        _clear_pool_and_wait(client)


def _assert_only_error_logs_in_window(
    pair: DualSubPair, starts: Tuple[int, int]
) -> None:
    """Assert any WS/TCP `log` push in window satisfies schema and has `level == 'error'`."""
    pair.expect_silent(
        "log",
        timeout=0.35,
        predicate=lambda f: parse_push_payload(f).get("level") != "error",
    )
    for cli, start_idx, log_sid in (
        (pair.ws_client, starts[0], pair.ws_ids["log"]),
        (pair.tcp_client, starts[1], pair.tcp_ids["log"]),
    ):
        for frame in cli.all_pushes[start_idx:]:
            if frame["params"]["subscription"] == log_sid:
                entry = parse_push_payload(frame, expected_sub_id=log_sid)
                assert_log_entry_schema(entry)
                assert (
                    entry["level"] == "error"
                ), f"Non-error log leaked into log topic: {entry!r}"


def _verify_extra_logger_removed(
    sub_env: SubTopicEnv, pair: DualSubPair, extra_name: str, extra_log_path: Path
) -> None:
    """Delete `extra_name` via `set_extra_logger(name, None)` and confirm logging stops."""
    del_resp = sub_env.client.call_full("set_extra_logger", [extra_name, None])
    assert "error" not in del_resp, f"set_extra_logger delete failed: {del_resp!r}"
    assert del_resp["result"] is None
    pair.drain_all()
    h_after = sub_env.client.generate_block()
    num_after = int(_get_header(sub_env.client, h_after)["number"], 16)
    _wait_and_reconcile(pair, sub_env.asserter, "new_tip_header")
    _wait_and_reconcile(
        pair, sub_env.asserter, "log", _pred_log_block(num_after, h_after)
    )
    after_needle = f"block: {num_after}, hash: {h_after}"
    assert after_needle not in extra_log_path.read_text(
        encoding="utf-8", errors="ignore"
    ), f"Removed extra logger still wrote {after_needle!r}"


# TEST-MAP: SUB-OUT-22
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("SUB-OUT-22")
def test_log_topic_extra_logger_isolation_and_output_independence(
    sub_env: SubTopicEnv,
) -> None:
    """Verify `extra_logger` never leaks into `log` Topic and stdout/file/color independence."""
    client = sub_env.client
    extra_name = "sub_probe"
    extra_log_path = (
        Path(sub_env.handle.ckb_dir) / "data" / "logs" / f"{extra_name}.log"
    )
    try:
        with _ws_tcp_pair(sub_env.handle, ("log", "new_tip_header")) as pair:
            # 1. Main filter="error", extra="info" -> extra file logs, `log` Topic silent
            assert_jsonrpc_result(
                client.call_full("update_main_logger", [{"filter": "error"}])
            )
            assert_jsonrpc_result(
                client.call_full("set_extra_logger", [extra_name, {"filter": "info"}])
            )
            pair.drain_all()
            iso_starts = (
                len(pair.ws_client.all_pushes),
                len(pair.tcp_client.all_pushes),
            )

            h_iso = client.generate_block()
            num_iso = int(_get_header(client, h_iso)["number"], 16)
            _wait_and_reconcile(pair, sub_env.asserter, "new_tip_header")

            needle = f"block: {num_iso}, hash: {h_iso}"
            wait_until(
                lambda: extra_log_path.is_file()
                and needle
                in extra_log_path.read_text(encoding="utf-8", errors="ignore"),
                timeout=10.0,
                interval=0.05,
                desc=f"extra logger {extra_name}.log recorded {needle}",
            )
            _assert_only_error_logs_in_window(pair, iso_starts)

            # 2 & 3. to_stdout=False, to_file=False, color=False/True -> clean ANSI-free pushes
            for color_flag in (False, True):
                assert_jsonrpc_result(
                    client.call_full(
                        "update_main_logger",
                        [
                            {
                                "filter": "info",
                                "to_stdout": False,
                                "to_file": False,
                                "color": color_flag,
                            }
                        ],
                    )
                )
                pair.drain_all()
                h_blk = client.generate_block()
                num_blk = int(_get_header(client, h_blk)["number"], 16)
                _wait_and_reconcile(pair, sub_env.asserter, "new_tip_header")
                _wait_and_reconcile(
                    pair, sub_env.asserter, "log", _pred_log_block(num_blk, h_blk)
                )

            # 4. Removing extra logger via `set_extra_logger(name, null)` stops extra log writes
            _verify_extra_logger_removed(sub_env, pair, extra_name, extra_log_path)
    finally:
        cleanup_resp = client.call_full("set_extra_logger", [extra_name, None])
        assert (
            "error" not in cleanup_resp
        ), f"cleanup extra logger failed: {cleanup_resp!r}"
        _restore_main_logger(client)


# ---------------------------------------------------------------------------
# 5. WS & TCP Full 6-Topic Synchronized Parity (SUB-ST-05) — L0 Smoke
# ---------------------------------------------------------------------------


def _validate_channel_topic_routing(
    pushes: Sequence[Dict[str, Any]],
    sub_ids: Dict[str, str],
) -> Dict[str, List[Dict[str, Any]]]:
    """Verify every frame's inner schema matches its `sub_id -> topic`, grouped by topic."""
    id_to_topic = {sid: topic for topic, sid in sub_ids.items()}
    grouped: Dict[str, List[Dict[str, Any]]] = {topic: [] for topic in sub_ids}
    validators: Dict[str, Callable[[Any], None]] = {
        "new_tip_header": assert_header_view_schema,
        "new_tip_block": assert_block_view_schema,
        "new_transaction": assert_pool_transaction_entry_schema,
        "proposed_transaction": assert_pool_transaction_entry_schema,
        "rejected_transaction": assert_rejected_transaction_schema,
        "log": assert_log_entry_schema,
    }
    for frame in pushes:
        event = decode_push_frame(frame)
        assert event.sub_id in id_to_topic, f"Unknown sub_id {event.sub_id!r}"
        topic = id_to_topic[event.sub_id]
        validators[topic](event.payload)
        grouped[topic].append(frame)
    return grouped


def _slice_logs_to_sentinel(
    log_frames: Sequence[Dict[str, Any]], sentinel_num: int, sentinel_hash: str
) -> List[Dict[str, Any]]:
    """Slice `log_frames` up to and including the `ckb_chain::verify` sentinel block log."""
    needle = f"block: {sentinel_num}, hash: {sentinel_hash}"
    for idx, frame in enumerate(log_frames):
        payload = parse_push_payload(frame)
        if payload.get("target") == "ckb_chain::verify" and needle in payload.get(
            "message", ""
        ):
            return list(log_frames[: idx + 1])
    raise AssertionError(f"Sentinel log {needle!r} not found in {len(log_frames)} logs")


def _assert_six_topic_window_parity(
    pair: DualSubPair, sentinel_num: int, sentinel_hash: str
) -> None:
    """Assert zero cross-topic misrouting & exact WS/TCP cardinality/sequence parity."""
    assert_no_cross_subscription_leak(
        pair.ws_client.all_pushes,
        allowed_sub_ids=pair.ws_ids.values(),
        forbidden_sub_ids=pair.tcp_ids.values(),
    )
    assert_no_cross_subscription_leak(
        pair.tcp_client.all_pushes,
        allowed_sub_ids=pair.tcp_ids.values(),
        forbidden_sub_ids=pair.ws_ids.values(),
    )
    ws_grouped = _validate_channel_topic_routing(pair.ws_client.all_pushes, pair.ws_ids)
    tcp_grouped = _validate_channel_topic_routing(
        pair.tcp_client.all_pushes, pair.tcp_ids
    )
    for topic in (
        "new_tip_header",
        "new_tip_block",
        "new_transaction",
        "proposed_transaction",
        "rejected_transaction",
    ):
        assert len(ws_grouped[topic]) == len(tcp_grouped[topic]) >= 1, (
            f"WS/TCP cardinality mismatch on {topic}: "
            f"ws={len(ws_grouped[topic])} tcp={len(tcp_grouped[topic])}"
        )
        assert_ws_tcp_parity(ws_grouped[topic], tcp_grouped[topic], topic=topic)
    assert len(ws_grouped["new_transaction"]) == 2
    assert len(ws_grouped["proposed_transaction"]) == 1
    assert len(ws_grouped["rejected_transaction"]) == 1
    assert len(ws_grouped["new_tip_header"]) == len(ws_grouped["new_tip_block"])

    ws_logs = _slice_logs_to_sentinel(ws_grouped["log"], sentinel_num, sentinel_hash)
    tcp_logs = _slice_logs_to_sentinel(tcp_grouped["log"], sentinel_num, sentinel_hash)
    assert len(ws_logs) == len(tcp_logs) >= 1
    assert_ws_tcp_parity(ws_logs, tcp_logs, topic="log")


# TEST-MAP: SUB-ST-05
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("SUB-ST-05")
def test_ws_and_tcp_full_six_topic_synchronized_parity(sub_env: SubTopicEnv) -> None:
    """Verify WS and TCP receive identical decoded payloads & exact counts across all 6 topics."""
    client = sub_env.client
    _clear_pool_and_wait(client)
    _restore_main_logger(client)

    with _ws_tcp_pair(sub_env.handle, ALL_TOPICS) as pair:
        assert len(set(pair.ws_ids.values()) | set(pair.tcp_ids.values())) == 12
        for sid in (*pair.ws_ids.values(), *pair.tcp_ids.values()):
            assert_subscription_id(sid)

        # 1. new_transaction
        base_inp = sub_env.take_utxo()
        tx1 = sub_env.make_tx(base_inp, fee=_NORMAL_FEE, data="0x55")
        assert client.send_transaction(tx1.tx_dict, "passthrough") == tx1.tx_hash
        _wait_and_reconcile(
            pair, sub_env.asserter, "new_transaction", _pred_pool_tx_hash(tx1.tx_hash)
        )

        # 2. proposed_transaction + new_tip_header + new_tip_block + log
        _mine_until_entry_status(
            client,
            tx1.tx_hash,
            "proposed",
            extra_proposals=[proposal_short_id(tx1.tx_hash)],
        )
        _wait_and_reconcile(
            pair,
            sub_env.asserter,
            "proposed_transaction",
            _pred_pool_tx_hash(tx1.tx_hash),
        )

        tip_hdr = client.get_tip_header("0x1")
        tip_hash = tip_hdr["hash"]
        tip_num = int(tip_hdr["number"], 16)
        _wait_and_reconcile(
            pair,
            sub_env.asserter,
            "new_tip_header",
            lambda f: parse_push_payload(f).get("hash") == tip_hash,
        )
        _wait_and_reconcile(
            pair,
            sub_env.asserter,
            "new_tip_block",
            lambda f: parse_push_payload(f)["header"].get("hash") == tip_hash,
        )
        _wait_and_reconcile(
            pair, sub_env.asserter, "log", _pred_log_block(tip_num, tip_hash)
        )

        # 3. rejected_transaction + new_transaction (RBF replace proposed tx1 -> tx2)
        tx2 = sub_env.make_tx(base_inp, fee=_RBF_FEE, data="0x66")
        assert client.send_transaction(tx2.tx_dict, "passthrough") == tx2.tx_hash
        _wait_and_reconcile(
            pair,
            sub_env.asserter,
            "rejected_transaction",
            _pred_rejected_tx_hash(tx1.tx_hash),
        )
        _wait_and_reconcile(
            pair, sub_env.asserter, "new_transaction", _pred_pool_tx_hash(tx2.tx_hash)
        )

        # 4. Close the full observation window with an empty sentinel block
        sentinel_hash = mine_block(
            client,
            BlockBuildOptions(include_transactions=False, include_proposals=False),
        )
        sentinel_num = int(_get_header(client, sentinel_hash)["number"], 16)
        _wait_and_reconcile(
            pair,
            sub_env.asserter,
            "new_tip_header",
            lambda f: parse_push_payload(f).get("hash") == sentinel_hash,
        )
        _wait_and_reconcile(
            pair,
            sub_env.asserter,
            "new_tip_block",
            lambda f: parse_push_payload(f)["header"].get("hash") == sentinel_hash,
        )
        _wait_and_reconcile(
            pair, sub_env.asserter, "log", _pred_log_block(sentinel_num, sentinel_hash)
        )
        _assert_six_topic_window_parity(pair, sentinel_num, sentinel_hash)

    _clear_pool_and_wait(client)


# ---------------------------------------------------------------------------
# 6. L1 Core: All 5 Reject Reasons, SIGTERM Restart, Concurrency Race
# ---------------------------------------------------------------------------


def _assert_rejected_type(
    pair: DualSubPair,
    asserter: SubscriptionAsserter,
    tx_hash: str,
    expected_type: str,
) -> None:
    _, rej_obj = _wait_and_reconcile(
        pair, asserter, "rejected_transaction", _pred_rejected_tx_hash(tx_hash)
    )
    assert rej_obj["type"] == expected_type


def _run_rbf_resolve_and_full_reasons(
    handle: SubNodeHandle, dev_ctx: DevGenesisContext, utxos: List[InputCell]
) -> None:
    client = handle.client
    asserter = SubscriptionAsserter(client)
    with _ws_tcp_pair(handle, ("new_transaction", "rejected_transaction")) as pair:
        # 1. RBFRejected
        tx_old = _build_secp_tx(dev_ctx, utxos[0], fee=_NORMAL_FEE, data="0x01")
        tx_new = _build_secp_tx(dev_ctx, utxos[0], fee=_RBF_FEE, data="0x02")
        assert client.send_transaction(tx_old.tx_dict, "passthrough") == tx_old.tx_hash
        _wait_and_reconcile(
            pair, asserter, "new_transaction", _pred_pool_tx_hash(tx_old.tx_hash)
        )
        assert client.send_transaction(tx_new.tx_dict, "passthrough") == tx_new.tx_hash
        _assert_rejected_type(pair, asserter, tx_old.tx_hash, "RBFRejected")
        _clear_pool_and_wait(client)

        # 2. Resolve (on-chain block double-spends in-pool tx)
        tx_pool = _build_secp_tx(dev_ctx, utxos[1], fee=_NORMAL_FEE, data="0x10")
        tx_blk = _build_secp_tx(dev_ctx, utxos[1], fee=6_000, data="0x20")
        _propose_tx_past_closest(client, tx_blk.tx_hash)
        assert (
            client.send_transaction(tx_pool.tx_dict, "passthrough") == tx_pool.tx_hash
        )
        _wait_and_reconcile(
            pair, asserter, "new_transaction", _pred_pool_tx_hash(tx_pool.tx_hash)
        )
        mine_block(
            client,
            BlockBuildOptions(
                include_transactions=False,
                include_proposals=False,
                extra_transactions=[tx_blk.tx_dict],
            ),
        )
        _assert_rejected_type(pair, asserter, tx_pool.tx_hash, "Resolve")
        _clear_pool_and_wait(client)

        # 3. Full (small max_tx_pool_size=2000 evicts lowest-fee-rate tx)
        tx_low = _build_sized_secp_tx(
            dev_ctx, utxos[2], fee=2_000, target_size=_PADDED_TX_SIZE
        )
        tx_m1 = _build_sized_secp_tx(
            dev_ctx, utxos[3], fee=4_000, target_size=_PADDED_TX_SIZE
        )
        tx_m2 = _build_sized_secp_tx(
            dev_ctx, utxos[4], fee=6_000, target_size=_PADDED_TX_SIZE
        )
        for bundle in (tx_low, tx_m1, tx_m2):
            assert (
                client.send_transaction(bundle.tx_dict, "passthrough") == bundle.tx_hash
            )
            _wait_and_reconcile(
                pair, asserter, "new_transaction", _pred_pool_tx_hash(bundle.tx_hash)
            )
        tx_hi = _build_sized_secp_tx(
            dev_ctx, utxos[5], fee=_RBF_FEE, target_size=_PADDED_TX_SIZE
        )
        assert client.send_transaction(tx_hi.tx_dict, "passthrough") == tx_hi.tx_hash
        _assert_rejected_type(pair, asserter, tx_low.tx_hash, "Full")


def _send_tx_batch(
    client: Any, txs: Sequence[Dict[str, Any]], chunk_size: int = 50
) -> List[str]:
    hashes: List[str] = []
    for start in range(0, len(txs), chunk_size):
        chunk = txs[start : start + chunk_size]
        batch = [
            {
                "jsonrpc": "2.0",
                "id": start + offset,
                "method": "send_transaction",
                "params": [tx_item, "passthrough"],
            }
            for offset, tx_item in enumerate(chunk)
        ]
        resp = client.call_raw(batch, timeout=30)
        resp.raise_for_status()
        items = sorted(resp.json(), key=lambda item: item["id"])
        for item in items:
            hashes.append(assert_jsonrpc_result(item))
    return hashes


def _deploy_always_success_pair(
    client: Any, dev_ctx: DevGenesisContext, funding_cell: InputCell
) -> Tuple[Dict[str, Any], InputCell, InputCell]:
    as_bytes = (
        Path(get_project_root()) / "source" / "contract" / "always_success"
    ).read_bytes()
    as_cap = (len(as_bytes) + 100) * SHANNON_PER_CKB
    as_lock = {
        "code_hash": ckb_blake2b_hex(as_bytes),
        "hash_type": "data1",
        "args": "0x",
    }
    cell_cap = 200 * SHANNON_PER_CKB
    change_cap = funding_cell.capacity - as_cap - 2 * cell_cap - _NORMAL_FEE
    deploy_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[funding_cell],
            fee=_NORMAL_FEE,
            outputs=[
                OutputSpec(as_cap, dict(funding_cell.lock), data="0x" + as_bytes.hex()),
                OutputSpec(cell_cap, as_lock),
                OutputSpec(cell_cap, as_lock),
                OutputSpec(change_cap, dict(funding_cell.lock)),
            ],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    deploy_hash = client.send_transaction(deploy_tx, "passthrough")
    mine_tx_to_state(client, deploy_hash, "committed")
    wait_tx_pool_synced(client)
    as_dep = {"out_point": {"tx_hash": deploy_hash, "index": "0x0"}, "dep_type": "code"}
    return (
        as_dep,
        make_output_cell_input(deploy_tx, 1),
        make_output_cell_input(deploy_tx, 2),
    )


def _build_cell_ref_chain_txs(
    as_dep: Dict[str, Any], cell_a: InputCell, cell_b: InputCell
) -> List[Dict[str, Any]]:
    dep_a = {
        "out_point": {"tx_hash": cell_a.tx_hash, "index": hex(cell_a.index)},
        "dep_type": "code",
    }
    chain_txs: List[Dict[str, Any]] = []
    cur = cell_b
    for idx in range(_INVALIDATED_CHAIN_LEN):
        deps = [as_dep, dep_a] if idx in (0, _INVALIDATED_CHAIN_LEN - 1) else [as_dep]
        tx_item = build_transfer_tx(
            TxBuildParams(
                inputs=[cur],
                fee=10_000 if idx == _INVALIDATED_CHAIN_LEN - 1 else 1_000,
                cell_deps=deps,
                sign=False,
            )
        )
        chain_txs.append(tx_item)
        cur = make_output_cell_input(tx_item, 0)
    return chain_txs


def _run_invalidated_reason(
    handle: SubNodeHandle, dev_ctx: DevGenesisContext, funding_cell: InputCell
) -> None:
    """Verify `Invalidated` callback push via 1000-tx `cell_ref_parents` eviction."""
    as_dep, cell_a, cell_b = _deploy_always_success_pair(
        handle.client, dev_ctx, funding_cell
    )
    chain_hash_set = set(
        _send_tx_batch(
            handle.client,
            _build_cell_ref_chain_txs(as_dep, cell_a, cell_b),
            chunk_size=50,
        )
    )
    assert len(chain_hash_set) == _INVALIDATED_CHAIN_LEN

    tx_consume = build_transfer_tx(
        TxBuildParams(
            inputs=[cell_a],
            fee=10_000,
            outputs=[OutputSpec(cell_a.capacity - 10_000, cell_a.lock)],
            cell_deps=[as_dep],
            sign=False,
        )
    )
    asserter = SubscriptionAsserter(handle.client)
    with _ws_tcp_pair(handle, ("rejected_transaction",)) as pair:
        assert handle.client.send_transaction(
            tx_consume, "passthrough"
        ) == calc_tx_hash(tx_consume)
        for cli, sub_id in (
            (pair.ws_client, pair.ws_ids["rejected_transaction"]),
            (pair.tcp_client, pair.tcp_ids["rejected_transaction"]),
        ):
            entry, rej_obj = asserter.reconcile_rejected_tx(
                cli.wait_push(
                    sub_id=sub_id,
                    predicate=_pred_rejected_in_set(chain_hash_set),
                    timeout=15.0,
                ),
                expected_type="Invalidated",
                expected_sub_id=sub_id,
            )
            assert entry["transaction"]["hash"] in chain_hash_set
            assert "invalidated by tx" in rej_obj["description"].lower()


def _run_expiry_reason(handle: SubNodeHandle) -> None:
    """Verify `Expiry` callback push on a node configured with `expiry_hours = 0`."""
    client = handle.client
    asserter = SubscriptionAsserter(client)
    dev_ctx = discover_dev_context(client)
    with _ws_tcp_pair(handle, ("new_transaction", "rejected_transaction")) as pair:
        tx_exp = _build_secp_tx(dev_ctx, dev_ctx.account1_cell, fee=_NORMAL_FEE)
        assert client.send_transaction(tx_exp.tx_dict, "passthrough") == tx_exp.tx_hash
        _wait_and_reconcile(
            pair, asserter, "new_transaction", _pred_pool_tx_hash(tx_exp.tx_hash)
        )
        added_ms = int(
            client.get_transaction(tx_exp.tx_hash, "0x2", False)["time_added_to_pool"],
            16,
        )
        wait_until(
            lambda: int(time.time() * 1000) > added_ms + 25,
            timeout=2.0,
            interval=0.005,
            desc="wall clock > 25ms past time_added_to_pool",
        )
        mine_empty_blocks(client, 1)
        _assert_rejected_type(pair, asserter, tx_exp.tx_hash, "Expiry")


# TEST-MAP: SUB-OUT-17
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-OUT-17")
def test_rejected_transaction_all_five_callback_reasons(
    sub_custom_node_factory: Callable[..., SubNodeHandle],
) -> None:
    """Verify all 5 pool callback reject types: RBFRejected, Resolve, Full, Invalidated, Expiry."""
    # 1..3: Small pool node (max_tx_pool_size=2000) for RBFRejected, Resolve, Full
    small_pool_node = sub_custom_node_factory(
        spec=SubNodeSpec(
            name="sub_reject_small_pool",
            premine_blocks=DEFAULT_PREMINE_BLOCKS,
            ckb_config_overrides={
                "ckb_tx_pool_max_tx_pool_size": str(_SMALL_POOL_LIMIT)
            },
            wait_indexer=False,
        )
    )
    dev_ctx_1 = discover_dev_context(small_pool_node.client)
    utxos_1 = _split_genesis_utxos(small_pool_node.client, dev_ctx_1, 8)
    _run_rbf_resolve_and_full_reasons(small_pool_node, dev_ctx_1, utxos_1)

    # 4: Default pool size node for 1000-tx cell_ref_parents Invalidated eviction
    inv_node = sub_custom_node_factory(
        spec=SubNodeSpec(
            name="sub_reject_invalidated",
            premine_blocks=DEFAULT_PREMINE_BLOCKS,
            wait_indexer=False,
        )
    )
    dev_ctx_inv = discover_dev_context(inv_node.client)
    _run_invalidated_reason(inv_node, dev_ctx_inv, dev_ctx_inv.account1_cell)

    # 5: expiry_hours=0 node using genesis account1_cell directly (no UTXO split needed)
    expiry_node = sub_custom_node_factory(
        spec=SubNodeSpec(
            name="sub_reject_expiry",
            premine_blocks=1,
            ckb_config_overrides={
                "ckb_tx_pool_min_rbf_rate": "1_500\nexpiry_hours = 0"
            },
            wait_indexer=False,
        )
    )
    _run_expiry_reason(expiry_node)


def _allocate_four_distinct_ports() -> Tuple[int, int, int, int]:
    ports: List[int] = []
    used: Set[int] = set()
    while len(ports) < 4:
        cand = find_free_port("127.0.0.1")
        if cand not in used:
            used.add(cand)
            ports.append(cand)
    return (ports[0], ports[1], ports[2], ports[3])


def _wait_ws_tcp_ports_ready(
    ws_port: int, tcp_port: int, proc: Optional[subprocess.Popen] = None
) -> None:
    def _ready() -> bool:
        if proc is not None:
            assert proc.poll() is None, f"CKB exited early: {proc.returncode}"
        return _probe_ws_ping("127.0.0.1", ws_port) and _probe_tcp_open(
            "127.0.0.1", tcp_port
        )

    wait_until(_ready, timeout=20.0, interval=0.05, desc="WS/TCP ports ready")


def _stop_node_via_sigterm_and_verify_close(
    managed: LightDevNode, ws_port: int, tcp_port: int
) -> Tuple[str, str]:
    """Subscribe WS+TCP, verify push, send SIGTERM, and assert clean close & port release."""
    assert managed.node is not None
    client = managed.node.getClient()
    ws_cli = WsSubscriptionClient("127.0.0.1", ws_port, timeout=10.0)
    tcp_cli = TcpSubscriptionClient("127.0.0.1", tcp_port, timeout=10.0)
    try:
        sub_id_ws = ws_cli.subscribe("new_tip_header")
        sub_id_tcp = tcp_cli.subscribe("new_tip_header")
        blk1 = client.generate_block()
        assert (
            parse_push_payload(
                ws_cli.wait_push(sub_id=sub_id_ws, timeout=10.0), sub_id_ws
            )["hash"]
            == blk1
        )
        assert (
            parse_push_payload(
                tcp_cli.wait_push(sub_id=sub_id_tcp, timeout=10.0), sub_id_tcp
            )["hash"]
            == blk1
        )

        # pylint: disable=protected-access
        orig_proc = managed._process
        assert orig_proc is not None
        orig_proc.send_signal(signal.SIGTERM)
        exit_code = orig_proc.wait(timeout=15)
        assert exit_code == 0, f"Expected clean SIGTERM exit 0, got {exit_code}"
        managed.stop(save_logs=False, clean=False)

        assert ws_cli.wait_closed(timeout=10.0) is True
        assert tcp_cli.wait_closed(timeout=10.0) is True
        assert ws_cli.closed_by_peer is True
        assert tcp_cli.closed_by_peer is True
    finally:
        ws_cli.close()
        tcp_cli.close()

    wait_until(
        lambda: not _probe_ws_ping("127.0.0.1", ws_port)
        and not _probe_tcp_open("127.0.0.1", tcp_port),
        timeout=10.0,
        interval=0.05,
        desc="WS and TCP listeners stopped after SIGTERM",
    )
    return sub_id_ws, sub_id_tcp


def _verify_restarted_sub_node(
    client: Any,
    ws_tcp_ports: Tuple[int, int],
    old_ids: Tuple[str, str],
) -> None:
    """Verify old sub_ids return False after restart and fresh subscriptions recover."""
    ws_port, tcp_port = ws_tcp_ports
    old_ws_id, old_tcp_id = old_ids
    asserter = SubscriptionAsserter(client)
    with (
        WsSubscriptionClient("127.0.0.1", ws_port, timeout=10.0) as ws_new,
        TcpSubscriptionClient("127.0.0.1", tcp_port, timeout=10.0) as tcp_new,
    ):
        assert ws_new.unsubscribe(old_ws_id) is False
        assert tcp_new.unsubscribe(old_tcp_id) is False
        new_ws_id = ws_new.subscribe("new_tip_header")
        new_tcp_id = tcp_new.subscribe("new_tip_header")
        assert new_ws_id != old_ws_id and new_tcp_id != old_tcp_id

        blk2 = client.generate_block()
        pair = DualSubPair(
            ws_client=ws_new,
            tcp_client=tcp_new,
            ws_ids={"new_tip_header": new_ws_id},
            tcp_ids={"new_tip_header": new_tcp_id},
        )
        hdr = _wait_and_reconcile(pair, asserter, "new_tip_header")
        assert hdr["hash"] == blk2


# TEST-MAP: SUB-ST-10
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-ST-10")
def test_graceful_sigterm_shutdown_and_restart_non_persistence() -> None:
    """Verify SIGTERM cleanly closes WS/TCP subscribers and subscriptions do not persist."""
    rpc_port, p2p_port, ws_port, tcp_port = _allocate_four_distinct_ports()
    managed = LightDevNode(
        LightNodeOptions(
            name="sub_sigterm_restart",
            premine_blocks=5,
            rpc_port=rpc_port,
            p2p_port=p2p_port,
            wait_indexer=False,
            ckb_config_overrides={
                "ckb_rpc_modules": list(DEFAULT_SUB_MODULES),
                "ckb_ws_listen_address": f"127.0.0.1:{ws_port}",
                "ckb_tcp_listen_address": f"127.0.0.1:{tcp_port}",
            },
        )
    )
    restarted_proc: Optional[subprocess.Popen] = None
    restarted_log: Any = None
    try:
        node = managed.start(keep_logs_on_error=True)
        _wait_ws_tcp_ports_ready(ws_port, tcp_port)
        old_ids = _stop_node_via_sigterm_and_verify_close(managed, ws_port, tcp_port)

        # Restart in-place in the same ckb_dir & data_dir
        # pylint: disable=consider-using-with
        restarted_log = open(Path(node.ckb_dir) / "node.log", "ab")
        restarted_proc = subprocess.Popen(
            ["./ckb", "run", "--skip-spec-check"],
            cwd=node.ckb_dir,
            stdout=restarted_log,
            stderr=subprocess.STDOUT,
        )
        node.ckb_pid = restarted_proc.pid
        wait_rpc_ready(
            node, timeout=20.0, process=restarted_proc, expected_p2p_port=p2p_port
        )
        _wait_ws_tcp_ports_ready(ws_port, tcp_port, restarted_proc)
        _verify_restarted_sub_node(node.getClient(), (ws_port, tcp_port), old_ids)
    finally:
        if restarted_proc is not None and restarted_proc.poll() is None:
            restarted_proc.terminate()
            try:
                restarted_proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                restarted_proc.kill()
                restarted_proc.wait(timeout=5)
        if restarted_log is not None:
            restarted_log.close()
        managed.stop(save_logs=False, clean=True)


def _churn_worker(
    handle: SubNodeHandle,
    worker_idx: int,
    stop_event: threading.Event,
    errors: List[BaseException],
) -> None:
    topics = (
        "new_tip_header",
        "new_tip_block",
        "new_transaction",
        "rejected_transaction",
    )
    cycle = 0
    try:
        while not stop_event.is_set() or cycle < 4:
            use_ws = (worker_idx + cycle) % 2 == 0
            client: BaseSubscriptionClient = (
                handle.open_ws(timeout=10.0)
                if use_ws
                else handle.open_tcp(timeout=10.0)
            )
            try:
                topic = topics[(worker_idx + cycle) % len(topics)]
                resp = client.call_full("subscribe", [topic])
                assert "error" not in resp and "result" in resp, resp
                sub_id = assert_subscription_id(resp["result"])
                tip_resp = client.call_full("get_tip_block_number", [])
                assert "error" not in tip_resp and "result" in tip_resp, tip_resp
                for frame in client.drain_pushes():
                    decode_push_frame(frame)
                if cycle % 3 == 0:
                    assert client.unsubscribe(sub_id) is True
                elif not use_ws and isinstance(client, TcpSubscriptionClient):
                    client.close_abrupt()
                assert not client.malformed_frames, client.malformed_frames
            finally:
                client.close()
            cycle += 1
    except BaseException as exc:  # pylint: disable=broad-exception-caught
        errors.append(exc)


def _writer_worker(
    client: Any,
    dev_ctx: DevGenesisContext,
    utxos: Sequence[InputCell],
    stop_churn: threading.Event,
    errors: List[BaseException],
) -> None:
    try:
        for inp in utxos:
            tx_old = _build_secp_tx(dev_ctx, inp, fee=_NORMAL_FEE, data="0x01")
            tx_new = _build_secp_tx(dev_ctx, inp, fee=_RBF_FEE, data="0x02")
            assert_jsonrpc_result(
                client.call_full("send_transaction", [tx_old.tx_dict, "passthrough"])
            )
            assert_jsonrpc_result(
                client.call_full("send_transaction", [tx_new.tx_dict, "passthrough"])
            )
            assert_jsonrpc_result(client.call_full("generate_block", []))
    except BaseException as exc:  # pylint: disable=broad-exception-caught
        errors.append(exc)
    finally:
        stop_churn.set()


def _assert_consecutive_stream_integrity(
    pair: DualSubPair,
    asserter: SubscriptionAsserter,
    expected_nums: Sequence[int],
) -> None:
    ws_hdrs: List[Dict[str, Any]] = []
    tcp_hdrs: List[Dict[str, Any]] = []
    ws_blks: List[Dict[str, Any]] = []
    tcp_blks: List[Dict[str, Any]] = []
    for expected_num in expected_nums:
        w_h = pair.ws_client.wait_push(
            sub_id=pair.ws_ids["new_tip_header"], timeout=15.0
        )
        t_h = pair.tcp_client.wait_push(
            sub_id=pair.tcp_ids["new_tip_header"], timeout=15.0
        )
        w_b = pair.ws_client.wait_push(
            sub_id=pair.ws_ids["new_tip_block"], timeout=15.0
        )
        t_b = pair.tcp_client.wait_push(
            sub_id=pair.tcp_ids["new_tip_block"], timeout=15.0
        )
        hdr = parse_push_payload(w_h, pair.ws_ids["new_tip_header"])
        blk = parse_push_payload(w_b, pair.ws_ids["new_tip_block"])
        assert int(hdr["number"], 16) == expected_num
        assert_header_block_pair(hdr, blk)
        ws_hdrs.append(w_h)
        tcp_hdrs.append(t_h)
        ws_blks.append(w_b)
        tcp_blks.append(t_b)

    assert_ws_tcp_parity(ws_hdrs, tcp_hdrs, topic="new_tip_header")
    assert_ws_tcp_parity(ws_blks, tcp_blks, topic="new_tip_block")
    asserter.reconcile_header(
        ws_hdrs[-1], expected_sub_id=pair.ws_ids["new_tip_header"]
    )
    asserter.reconcile_block(ws_blks[-1], expected_sub_id=pair.ws_ids["new_tip_block"])
    assert not pair.ws_client.malformed_frames and not pair.tcp_client.malformed_frames
    assert_no_cross_subscription_leak(
        pair.ws_client.all_pushes,
        allowed_sub_ids=pair.ws_ids.values(),
        forbidden_sub_ids=pair.tcp_ids.values(),
    )
    assert_no_cross_subscription_leak(
        pair.tcp_client.all_pushes,
        allowed_sub_ids=pair.tcp_ids.values(),
        forbidden_sub_ids=pair.ws_ids.values(),
    )


# TEST-MAP: SUB-ST-13
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-ST-13")
def test_high_concurrency_read_write_and_dynamic_churn_race(
    sub_custom_node_factory: Callable[..., SubNodeHandle],
) -> None:
    """Verify concurrent mining/RBF + rapid subscribe/unsubscribe/RST churn has zero loss."""
    handle = sub_custom_node_factory(
        spec=SubNodeSpec(
            name="sub_concurrency_race",
            premine_blocks=DEFAULT_PREMINE_BLOCKS,
            wait_indexer=False,
        )
    )
    client = handle.client
    asserter = SubscriptionAsserter(client)
    dev_ctx = discover_dev_context(client)
    utxos = _split_genesis_utxos(client, dev_ctx, 8)
    start_tip = client.get_tip_block_number()

    stop_churn = threading.Event()
    errors: List[BaseException] = []

    with _ws_tcp_pair(handle, ("new_tip_header", "new_tip_block")) as pair:
        threads = [
            threading.Thread(
                target=_writer_worker,
                args=(client, dev_ctx, utxos, stop_churn, errors),
                name="sub-writer",
            )
        ] + [
            threading.Thread(
                target=_churn_worker,
                args=(handle, idx, stop_churn, errors),
                name=f"sub-churn-{idx}",
            )
            for idx in range(3)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=45.0)
            assert not thread.is_alive(), f"Thread {thread.name} hung"

        assert not errors, f"Concurrency worker errors: {errors!r}"
        end_tip = client.get_tip_block_number()
        assert end_tip == start_tip + len(utxos)
        _assert_consecutive_stream_integrity(
            pair, asserter, list(range(start_tip + 1, end_tip + 1))
        )
