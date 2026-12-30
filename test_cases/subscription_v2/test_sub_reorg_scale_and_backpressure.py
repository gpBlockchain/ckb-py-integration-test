# pylint: disable=too-many-lines
"""Domain 5 (FG-SUB-03) Dual-node Reorg, 512KB/597KB scale (TCP 2 MiB) & Lag backpressure.

Covers the exact 9 atomic test points assigned to `FG-SUB-03` (`5.B.3`) in
`docs/test-design/domains/subscription.md` and `docs/test-design/rpc/subscription_ws_tcp.md`:
- `SUB-SC-01` .. `SUB-SC-06` (6, L1): 512_000 B tx (outputs_data & witnesses), 512_001 B sync
  rejection silence, ~550 KB single-tx full block (<2 MiB), multi-tx ~597 KB full block >2 MiB
  double-JSON wire overflow (`FIND-SUB-03`) vs 597_001 B consensus rejection, inbound >2 MiB
  TCP/HTTP 413 defense, and slow-consumer `NOTIFY_CHANNEL_SIZE(128)` lag recovery (`FIND-SUB-09`).
- `SUB-SC-07` (1, L2): 60-connection (30 WS + 30 TCP) 6-topic fanout & teardown recovery.
- `SUB-ST-08`, `SUB-ST-09` (2, L1): dual-node multi-block Reorg skipping intermediate fork
  blocks (`FIND-SUB-05`) and Reorg 4-class tx-pool subscription event matrix.

Reuses `framework/helper/tx_pool_builder.py` primitives, `framework/subscription_client.py`,
`framework/subscription_asserter.py`, and `test_cases/subscription_v2/conftest.py` fixtures
with zero bare sleep calls, zero legacy telnet clients, and zero hardcoded local paths.
"""

from contextlib import ExitStack
from dataclasses import dataclass
import json
from pathlib import Path
import selectors
import socket
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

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
    occupied_capacity,
    proposal_short_id,
    serialized_size_in_block,
    wait_tx_pool_synced,
    wait_until,
)
from framework.light_fixture import assert_jsonrpc_error, assert_jsonrpc_result
from framework.rpc import RPCClient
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
)
from framework.subscription_client import BaseSubscriptionClient
from framework.tx_pool_asserter import MAX_BLOCK_BYTES, TX_SIZE_LIMIT
from framework.util import get_project_root
from test_cases.subscription_v2.conftest import (
    SubNodeHandle,
    generate_distinct_blocks,
)

pytestmark = [pytest.mark.domain_subscription]

TWO_MIB_LIMIT = 2 * 1024 * 1024
SINGLE_LARGE_TX_SIZE = 550_000
LAG_FILLER_TX_SIZE = 480_000
LAG_BURST_BLOCKS = 150
ALWAYS_SUCCESS_PATH = (
    Path(get_project_root()) / "source" / "contract" / "always_success"
)


@dataclass
class ScaleUtxoPool:
    """Module-scoped pre-funded UTXO pool and `always_success` contract on `sub_golden_node`."""

    dev_ctx: DevGenesisContext
    always_dep: Dict[str, Any]
    always_lock: Dict[str, str]
    secp_cells: List[InputCell]
    always_cells: List[InputCell]

    def pop_secp(self) -> InputCell:
        """Pop a fresh high-capacity secp256k1 UTXO (2,000,000 CKB)."""
        assert self.secp_cells, "Exhausted pre-funded secp256k1 UTXOs"
        return self.secp_cells.pop(0)

    def pop_always(self) -> InputCell:
        """Pop a fresh high-capacity `always_success` UTXO (2,000,000 CKB)."""
        assert self.always_cells, "Exhausted pre-funded always_success UTXOs"
        return self.always_cells.pop(0)


@dataclass(frozen=True)
class ReorgTxFixture:
    """Four staged transactions plus sentinel UTXO for `SUB-ST-09` Reorg testing."""

    tx_readd_hash: str
    tx_conflict_detached_hash: str
    tx_header_dep_hash: str
    tx_pool_conflict_hash: str
    sentinel_cell: InputCell


@dataclass(frozen=True)
class DualChannel:
    """Paired WS and TCP clients with their topic -> `sub_id` maps."""

    ws_cli: BaseSubscriptionClient
    tcp_cli: BaseSubscriptionClient
    ws_ids: Dict[str, str]
    tcp_ids: Dict[str, str]


@dataclass(frozen=True)
class SlowTcpHandle:
    """Raw TCP socket with tiny `SO_RCVBUF` for genuine server-side lag testing."""

    sock: socket.socket
    buf: bytearray
    sub_id: str


def _subscribe_pair(
    ws_cli: BaseSubscriptionClient,
    tcp_cli: BaseSubscriptionClient,
    topics: Sequence[str],
) -> DualChannel:
    """Subscribe both WS and TCP clients to every topic in `topics`."""
    return DualChannel(
        ws_cli=ws_cli,
        tcp_cli=tcp_cli,
        ws_ids={topic: ws_cli.subscribe(topic) for topic in topics},
        tcp_ids={topic: tcp_cli.subscribe(topic) for topic in topics},
    )


def _clear_tx_pool(client: RPCClient) -> None:
    """Clear `client` tx pool and wait until pending/proposed/orphan reach zero."""
    client.clear_tx_pool()
    wait_until(
        lambda: client.tx_pool_info()["pending"] == "0x0"
        and client.tx_pool_info()["proposed"] == "0x0"
        and client.tx_pool_info()["orphan"] == "0x0",
        timeout=10.0,
        interval=0.05,
        desc="tx pool cleared",
    )


def _calc_block_bytes(block: Dict[str, Any]) -> int:
    """Compute exact `Block::serialized_size_without_uncle_proposals` for empty uncles."""
    tx_table_size = 4 + sum(
        serialized_size_in_block(tx_item) for tx_item in block["transactions"]
    )
    proposals_size = 4 + 10 * len(block["proposals"])
    ext_hex = block.get("extension")
    if ext_hex is None:
        return 4 + 4 * 4 + 208 + 4 + tx_table_size + proposals_size
    ext_len = len(bytes.fromhex(ext_hex[2:]))
    return 4 + 4 * 5 + 208 + 4 + tx_table_size + proposals_size + (4 + ext_len)


def _wait_decoded_push(
    client: BaseSubscriptionClient,
    sub_id: str,
    match_fn: Callable[[Any], bool],
    timeout: float = 15.0,
) -> Tuple[Dict[str, Any], Any]:
    """Wait for a push on `sub_id` matching `match_fn`, returning `(raw_frame, payload)`."""
    raw = client.wait_push(
        sub_id=sub_id,
        predicate=lambda frame: match_fn(decode_push_frame(frame, sub_id).payload),
        timeout=timeout,
    )
    return raw, decode_push_frame(raw, sub_id).payload


def _wait_pair_push(
    pair: DualChannel,
    topic: str,
    match_fn: Callable[[Any], bool],
    timeout: float = 15.0,
) -> Tuple[Dict[str, Any], Dict[str, Any], Any]:
    """Wait for matching push on both WS & TCP and return `(ws_raw, tcp_raw, payload)`."""
    ws_raw, payload = _wait_decoded_push(
        pair.ws_cli, pair.ws_ids[topic], match_fn, timeout=timeout
    )
    tcp_raw, _ = _wait_decoded_push(
        pair.tcp_cli, pair.tcp_ids[topic], match_fn, timeout=timeout
    )
    return ws_raw, tcp_raw, payload


def _reconcile_pair_block(
    pair: DualChannel,
    asserter: SubscriptionAsserter,
    blk_hash: str,
    timeout: float = 25.0,
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
    """Wait & reconcile paired `new_tip_header` + `new_tip_block` on WS and TCP."""
    ws_hdr, tcp_hdr, hdr_p = _wait_pair_push(
        pair, "new_tip_header", lambda p: p["hash"] == blk_hash, timeout=timeout
    )
    ws_blk, tcp_blk, blk_p = _wait_pair_push(
        pair,
        "new_tip_block",
        lambda p: p["header"]["hash"] == blk_hash,
        timeout=timeout,
    )
    assert_header_block_pair(hdr_p, blk_p)
    asserter.reconcile_header(ws_hdr, pair.ws_ids["new_tip_header"])
    asserter.reconcile_block(ws_blk, pair.ws_ids["new_tip_block"])
    assert_ws_tcp_parity([ws_hdr], [tcp_hdr], topic="new_tip_header")
    assert_ws_tcp_parity([ws_blk], [tcp_blk], topic="new_tip_block")
    return tcp_blk, hdr_p, blk_p


def _assert_pool_tx_pair_sized(
    pair: DualChannel,
    asserter: SubscriptionAsserter,
    topic: str,
    tx_hash: str,
    expected_size: int,
) -> Dict[str, Any]:
    """Wait for `new_transaction`/`proposed_transaction`, verify size & WS/TCP parity."""
    ws_raw, tcp_raw, payload = _wait_pair_push(
        pair, topic, lambda p: p["transaction"]["hash"] == tx_hash
    )
    assert payload["size"] == hex(expected_size)
    asserter.reconcile_pool_tx(ws_raw, topic, pair.ws_ids[topic])
    assert_ws_tcp_parity([ws_raw], [tcp_raw], topic=topic)
    return tcp_raw


def _submit_txs_bypassing_pool(
    client: RPCClient,
    txs: Sequence[Dict[str, Any]],
    ws_submitter: Optional[BaseSubscriptionClient] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Propose `txs`, mine 1 gap block, and commit via `submit_block` (HTTP or WS)."""
    short_ids = [proposal_short_id(calc_tx_hash(tx_item)) for tx_item in txs]
    mine_block(
        client,
        options=BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=short_ids,
        ),
    )
    mine_empty_blocks(client, 1)
    opts = BlockBuildOptions(
        include_transactions=False,
        include_proposals=False,
        extra_transactions=list(txs),
    )
    template = client.get_block_template()
    mod_tpl = {
        **template,
        "transactions": [
            {
                "data": tx_item,
                "hash": calc_tx_hash(tx_item),
                "cycles": "0x0",
                "depends": None,
                "required": False,
            }
            for tx_item in txs
        ],
    }
    caller = ws_submitter if ws_submitter is not None else client
    mod_tpl["dao"] = assert_jsonrpc_result(
        caller.call_full("calculate_dao_field", [mod_tpl])
    )
    block = build_block_from_template(mod_tpl, opts)
    block_hash = assert_jsonrpc_result(
        caller.call_full("submit_block", [template["work_id"], block])
    )
    target_num = int(template["number"], 16)
    wait_until(
        lambda: client.get_tip_block_number() >= target_num
        and wait_tx_pool_synced(client, timeout=20.0) >= target_num,
        timeout=25.0,
        interval=0.05,
        desc=f"bypass block #{target_num} commit",
    )
    return block_hash, block


def _deploy_and_fund_scale_pool(node: SubNodeHandle) -> ScaleUtxoPool:
    """Deploy `always_success` and split high-capacity UTXOs on `node`."""
    dev_ctx = discover_dev_context(node.client)
    as_bytes = ALWAYS_SUCCESS_PATH.read_bytes()
    secp_lock = dev_ctx.account1_cell.lock
    as_cap = (
        occupied_capacity({"lock": secp_lock, "type": None}, as_bytes)
        + 10 * SHANNON_PER_CKB
    )
    as_lock = {
        "code_hash": ckb_blake2b_hex(as_bytes),
        "hash_type": "data2",
        "args": "0x",
    }
    count, per_cell = 10, 2_000_000 * SHANNON_PER_CKB
    rem_cap = dev_ctx.account1_cell.capacity - as_cap - (2 * count) * per_cell - 200_000
    deploy_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            outputs=(
                [OutputSpec(as_cap, secp_lock, data="0x" + as_bytes.hex())]
                + [OutputSpec(per_cell, secp_lock) for _ in range(count)]
                + [OutputSpec(per_cell, as_lock) for _ in range(count)]
                + [OutputSpec(rem_cap, secp_lock)]
            ),
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    deploy_hash = assert_jsonrpc_result(
        node.client.call_full("send_transaction", [deploy_tx, "passthrough"])
    )
    mine_tx_to_state(node.client, deploy_hash, "committed")
    return ScaleUtxoPool(
        dev_ctx=dev_ctx,
        always_dep={
            "out_point": {"tx_hash": deploy_hash, "index": "0x0"},
            "dep_type": "code",
        },
        always_lock=as_lock,
        secp_cells=[make_output_cell_input(deploy_tx, i) for i in range(1, 1 + count)],
        always_cells=[
            make_output_cell_input(deploy_tx, i)
            for i in range(1 + count, 1 + 2 * count)
        ],
    )


@pytest.fixture(scope="module", name="scale_utxo_pool")
def fixture_scale_utxo_pool(sub_golden_node: SubNodeHandle) -> ScaleUtxoPool:
    """Module-scoped funded UTXOs and `always_success` dep on `sub_golden_node`."""
    return _deploy_and_fund_scale_pool(sub_golden_node)


def _disconnect_sub_pair(node_a: SubNodeHandle, node_b: SubNodeHandle) -> None:
    """Sever P2P connectivity cleanly between two subscription nodes."""
    node_a.client.set_network_active(False)
    node_b.client.set_network_active(False)
    node_a.client.remove_node(node_b.node.get_peer_id())
    node_b.client.remove_node(node_a.node.get_peer_id())
    wait_until(
        lambda: not node_a.client.get_peers() and not node_b.client.get_peers(),
        timeout=15.0,
        interval=0.05,
        desc="dual sub nodes disconnected",
    )


def _reconnect_and_wait_sync(
    winner: SubNodeHandle, follower: SubNodeHandle, timeout: float = 25.0
) -> Tuple[int, str]:
    """Reconnect `follower` to `winner` and wait until chain tip & tx_pool match."""
    target_num = winner.client.get_tip_block_number()
    target_hash = winner.client.get_tip_header()["hash"]
    winner.client.set_network_active(True)
    follower.client.set_network_active(True)
    follower.client.add_node(winner.node.get_peer_id(), winner.node.get_peer_address())

    def _synced() -> bool:
        if follower.client.get_tip_block_number() != target_num:
            return False
        if follower.client.get_tip_header()["hash"] != target_hash:
            return False
        info = follower.client.tx_pool_info()
        return (
            int(info["tip_number"], 16) == target_num
            and info["tip_hash"] == target_hash
        )

    wait_until(
        _synced,
        timeout=timeout,
        interval=0.05,
        desc=f"reorg follower sync to #{target_num} ({target_hash[:10]})",
    )
    return target_num, target_hash


def _make_secp_tx(
    dev_ctx: DevGenesisContext,
    inp: InputCell,
    fee: int,
    header_deps: Sequence[str] = (),
    data: str = "0x",
) -> Tuple[Dict[str, Any], str]:
    """Build and sign a 1-in 1-out secp256k1 transfer transaction."""
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[inp],
            fee=fee,
            outputs=[OutputSpec(inp.capacity - fee, dict(inp.lock), data=data)],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            header_deps=header_deps,
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    return tx_dict, calc_tx_hash(tx_dict)


def _assert_hash_absent_from_tx_pushes(
    clients: Sequence[BaseSubscriptionClient], forbidden_hash: str
) -> None:
    """Assert `forbidden_hash` never appeared in any tx-topic push on `clients`."""
    for cli in clients:
        for push in cli.all_pushes:
            payload = decode_push_frame(push).payload
            pushed_hash = (
                payload[0]["transaction"]["hash"]
                if isinstance(payload, list)
                else payload["transaction"]["hash"]
            )
            assert (
                pushed_hash != forbidden_hash
            ), f"Forbidden tx {forbidden_hash} leaked into push: {push!r}"


def _open_raw_slow_tcp(host: str, port: int, rcvbuf_bytes: int = 4096) -> SlowTcpHandle:
    """Open a raw TCP socket with tiny `SO_RCVBUF`, subscribe `new_tip_block`, stop reading."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf_bytes)
    sock.settimeout(10.0)
    sock.connect((host, port))
    req = {
        "id": 1,
        "jsonrpc": "2.0",
        "method": "subscribe",
        "params": ["new_tip_block"],
    }
    sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
    buf = bytearray()
    while b"\n" not in buf:
        chunk = sock.recv(4096)
        assert chunk, "Raw slow TCP closed before subscribe response"
        buf.extend(chunk)
    nl_idx = buf.index(b"\n")
    resp = json.loads(bytes(buf[:nl_idx]).decode("utf-8"))
    del buf[: nl_idx + 1]
    sub_id = assert_subscription_id(assert_jsonrpc_result(resp))
    sock.setblocking(False)
    return SlowTcpHandle(sock=sock, buf=buf, sub_id=sub_id)


def _drain_raw_tcp_until_block(
    handle: SlowTcpHandle,
    target_hash: str,
    timeout: float = 20.0,
) -> Tuple[List[str], Dict[str, Any]]:
    """Resume reading on a raw TCP socket until `target_hash` `new_tip_block` arrives."""
    seen_hashes: List[str] = []
    target_frame: Optional[Dict[str, Any]] = None
    deadline = time.monotonic() + timeout

    def _consume_lines() -> None:
        nonlocal target_frame
        while b"\n" in handle.buf:
            nl_idx = handle.buf.index(b"\n")
            raw_line = bytes(handle.buf[:nl_idx]).rstrip(b"\r")
            del handle.buf[: nl_idx + 1]
            if not raw_line:
                continue
            frame = json.loads(raw_line.decode("utf-8"))
            if frame.get("method") == "subscribe" and "id" not in frame:
                event = decode_push_frame(frame, expected_sub_id=handle.sub_id)
                blk_hash = event.payload["header"]["hash"]
                seen_hashes.append(blk_hash)
                if blk_hash == target_hash:
                    target_frame = frame

    _consume_lines()
    with selectors.DefaultSelector() as sel:
        sel.register(handle.sock, selectors.EVENT_READ)
        while target_frame is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Slow TCP did not recover to sentinel block {target_hash} "
                    f"(seen={len(seen_hashes)})"
                )
            if not sel.select(timeout=min(0.25, remaining)):
                continue
            chunk = handle.sock.recv(65536)
            assert (
                chunk
            ), f"Slow TCP disconnected during lag recovery (seen={len(seen_hashes)})"
            handle.buf.extend(chunk)
            _consume_lines()
    assert target_frame is not None
    return seen_hashes, target_frame


def _raw_tcp_rpc_call(
    handle: SlowTcpHandle,
    req: Dict[str, Any],
    timeout: float = 10.0,
) -> Dict[str, Any]:
    """Send a JSON-RPC request on a recovered raw TCP socket, skipping interleaved pushes."""
    handle.sock.setblocking(True)
    handle.sock.settimeout(timeout)
    handle.sock.sendall((json.dumps(req) + "\n").encode("utf-8"))
    handle.sock.setblocking(False)
    deadline = time.monotonic() + timeout
    with selectors.DefaultSelector() as sel:
        sel.register(handle.sock, selectors.EVENT_READ)
        while True:
            while b"\n" in handle.buf:
                nl_idx = handle.buf.index(b"\n")
                raw_line = bytes(handle.buf[:nl_idx]).rstrip(b"\r")
                del handle.buf[: nl_idx + 1]
                if not raw_line:
                    continue
                msg = json.loads(raw_line.decode("utf-8"))
                if msg.get("id") == req["id"]:
                    return msg
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Timed out waiting raw TCP RPC reply id={req['id']}"
                )
            if not sel.select(timeout=min(0.25, remaining)):
                continue
            chunk = handle.sock.recv(65536)
            assert chunk, "Recovered raw TCP socket closed during RPC call"
            handle.buf.extend(chunk)


# ---------------------------------------------------------------------------
# SUB-SC-01: 512_000 B exact tx limit (outputs_data & witnesses) WS/TCP parity
# ---------------------------------------------------------------------------


# TEST-MAP: SUB-SC-01
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-SC-01")
@pytest.mark.parametrize("pad_via", ["outputs_data", "witnesses"])
def test_sub_sc_01_tx_512kb_boundary_ws_and_tcp_reconciled(
    sub_golden_node: SubNodeHandle,
    sub_asserter: SubscriptionAsserter,
    scale_utxo_pool: ScaleUtxoPool,
    pad_via: str,
) -> None:
    """Exact 512_000 B tx (outputs_data & witnesses) streams intact on WS and TCP."""
    client = sub_golden_node.client
    params = TxBuildParams(
        inputs=[scale_utxo_pool.pop_secp()],
        fee=700_000,
        cell_deps=[scale_utxo_pool.dev_ctx.secp256k1_dep_group],
        private_key=ACCOUNT_PRIVATE_1,
    )
    tx_512k = build_sized_tx(params, TX_SIZE_LIMIT, pad_via=pad_via)
    tx_hash = calc_tx_hash(tx_512k)
    assert serialized_size_in_block(tx_512k) == TX_SIZE_LIMIT

    with (
        sub_golden_node.open_ws(timeout=20.0) as ws_cli,
        sub_golden_node.open_tcp(timeout=20.0) as tcp_cli,
    ):
        pair = _subscribe_pair(
            ws_cli,
            tcp_cli,
            ("new_transaction", "proposed_transaction", "rejected_transaction"),
        )
        assert (
            assert_jsonrpc_result(
                client.call_full("send_transaction", [tx_512k, "passthrough"])
            )
            == tx_hash
        )
        tcp_new = _assert_pool_tx_pair_sized(
            pair, sub_asserter, "new_transaction", tx_hash, TX_SIZE_LIMIT
        )
        assert len(json.dumps(tcp_new, separators=(",", ":"))) < TWO_MIB_LIMIT

        mine_tx_to_state(client, tx_hash, "proposed")
        _assert_pool_tx_pair_sized(
            pair, sub_asserter, "proposed_transaction", tx_hash, TX_SIZE_LIMIT
        )

        assert_jsonrpc_result(
            client.call_full(
                "send_transaction",
                [
                    build_rbf_replacement_tx(
                        params, new_fee=2_500_000, change_data="0xab"
                    ),
                    "passthrough",
                ],
            )
        )
        ws_rej, tcp_rej, _ = _wait_pair_push(
            pair,
            "rejected_transaction",
            lambda p: p[0]["transaction"]["hash"] == tx_hash,
        )
        rej_entry, _ = sub_asserter.reconcile_rejected_tx(
            ws_rej,
            expected_type="RBFRejected",
            expected_sub_id=pair.ws_ids["rejected_transaction"],
        )
        assert rej_entry["size"] == hex(TX_SIZE_LIMIT)
        assert_ws_tcp_parity([ws_rej], [tcp_rej], topic="rejected_transaction")
        _clear_tx_pool(client)


# ---------------------------------------------------------------------------
# SUB-SC-02: 512_001 B oversize tx returns -1110 and stays strictly silent
# ---------------------------------------------------------------------------


# TEST-MAP: SUB-SC-02
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-SC-02")
def test_sub_sc_02_tx_512001b_rejected_sync_silent_on_ws_and_tcp(
    sub_golden_node: SubNodeHandle,
    sub_asserter: SubscriptionAsserter,
    scale_utxo_pool: ScaleUtxoPool,
) -> None:
    """512_001 B tx fails synchronously with -1110 and emits zero WS/TCP pushes."""
    client = sub_golden_node.client
    tx_over = build_sized_tx(
        TxBuildParams(
            inputs=[scale_utxo_pool.pop_secp()],
            fee=700_000,
            cell_deps=[scale_utxo_pool.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        ),
        TX_SIZE_LIMIT + 1,
        pad_via="outputs_data",
    )
    over_hash = calc_tx_hash(tx_over)
    assert serialized_size_in_block(tx_over) == TX_SIZE_LIMIT + 1

    with sub_golden_node.open_ws() as ws_cli, sub_golden_node.open_tcp() as tcp_cli:
        pair = _subscribe_pair(
            ws_cli, tcp_cli, ("new_transaction", "rejected_transaction")
        )
        resp = client.call_full("send_transaction", [tx_over, "passthrough"])
        assert_jsonrpc_error(resp, expected_code=-1110)

        sentinel_params = TxBuildParams(
            inputs=[scale_utxo_pool.pop_secp()],
            fee=5_000,
            cell_deps=[scale_utxo_pool.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
        s_hash1 = assert_jsonrpc_result(
            client.call_full(
                "send_transaction", [build_transfer_tx(sentinel_params), "passthrough"]
            )
        )
        _wait_pair_push(
            pair, "new_transaction", lambda p: p["transaction"]["hash"] == s_hash1
        )
        assert_jsonrpc_result(
            client.call_full(
                "send_transaction",
                [
                    build_rbf_replacement_tx(sentinel_params, new_fee=50_000),
                    "passthrough",
                ],
            )
        )
        ws_rej, tcp_rej, _ = _wait_pair_push(
            pair,
            "rejected_transaction",
            lambda p: p[0]["transaction"]["hash"] == s_hash1,
        )
        sub_asserter.reconcile_rejected_tx(
            ws_rej,
            expected_type="RBFRejected",
            expected_sub_id=pair.ws_ids["rejected_transaction"],
        )
        assert_ws_tcp_parity([ws_rej], [tcp_rej], topic="rejected_transaction")
        _assert_hash_absent_from_tx_pushes((ws_cli, tcp_cli), over_hash)
        assert (
            client.get_transaction(over_hash, "0x2", False)["tx_status"]["status"]
            == "unknown"
        )
        _clear_tx_pool(client)


# ---------------------------------------------------------------------------
# SUB-SC-03: ~550 KB single-tx full block (<= 597_000 B, wire < 2 MiB)
# ---------------------------------------------------------------------------


# TEST-MAP: SUB-SC-03
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-SC-03")
def test_sub_sc_03_single_large_tx_full_block_under_2mib_ws_tcp_parity(
    sub_golden_node: SubNodeHandle,
    sub_asserter: SubscriptionAsserter,
    scale_utxo_pool: ScaleUtxoPool,
) -> None:
    """~550 KB single-tx block via `submit_block` (<2 MiB wire) delivers intact on WS & TCP."""
    gap_tx = build_sized_tx(
        TxBuildParams(
            inputs=[scale_utxo_pool.pop_always()],
            fee=700_000,
            cell_deps=[scale_utxo_pool.always_dep],
            sign=False,
        ),
        SINGLE_LARGE_TX_SIZE,
        pad_via="outputs_data",
    )
    assert serialized_size_in_block(gap_tx) == SINGLE_LARGE_TX_SIZE

    with (
        sub_golden_node.open_ws(timeout=20.0) as ws_cli,
        sub_golden_node.open_tcp(timeout=20.0) as tcp_cli,
    ):
        pair = _subscribe_pair(ws_cli, tcp_cli, ("new_tip_header", "new_tip_block"))
        blk_hash, built_blk = _submit_txs_bypassing_pool(
            sub_golden_node.client, [gap_tx]
        )
        assert SINGLE_LARGE_TX_SIZE < _calc_block_bytes(built_blk) <= MAX_BLOCK_BYTES
        tcp_blk, _, _ = _reconcile_pair_block(pair, sub_asserter, blk_hash)
        wire_len = len(json.dumps(tcp_blk, separators=(",", ":")).encode("utf-8"))
        assert 1_050_000 < wire_len < TWO_MIB_LIMIT


# ---------------------------------------------------------------------------
# SUB-SC-04: Multi-tx ~597 KB full block >2 MiB wire (`FIND-SUB-03`) & 597_001 B
# ---------------------------------------------------------------------------


def _build_multi_tx_over_2mib_wire_batch(
    node: SubNodeHandle, pool: ScaleUtxoPool
) -> List[Dict[str, Any]]:
    """Build 285 small `always_success` txs (50 cell_deps each): <=597 KB mol, >2 MiB wire."""
    extra_deps, tx_count, per_cell = 49, 285, 100 * SHANNON_PER_CKB
    src = pool.pop_always()
    total_cells = extra_deps + tx_count
    rem_cap = src.capacity - total_cells * per_cell - 500_000
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[src],
            outputs=[OutputSpec(per_cell, pool.always_lock) for _ in range(total_cells)]
            + [OutputSpec(rem_cap, pool.always_lock)],
            cell_deps=[pool.always_dep],
            sign=False,
        )
    )
    split_hash = assert_jsonrpc_result(
        node.client.call_full("send_transaction", [split_tx, "passthrough"])
    )
    mine_tx_to_state(node.client, split_hash, "committed")

    shared_deps = [pool.always_dep] + [
        {"out_point": {"tx_hash": split_hash, "index": hex(i)}, "dep_type": "code"}
        for i in range(extra_deps)
    ]
    return [
        build_transfer_tx(
            TxBuildParams(
                inputs=[make_output_cell_input(split_tx, extra_deps + i)],
                fee=5_000,
                outputs=[OutputSpec(per_cell - 5_000, pool.always_lock)],
                cell_deps=shared_deps,
                witnesses=[],
                sign=False,
            )
        )
        for i in range(tx_count)
    ]


def _assert_window_only_sentinel_block(
    pair: DualChannel,
    starts: Tuple[int, int],
    sentinel_hash: str,
) -> None:
    """Assert both WS and TCP saw strictly `[sentinel_hash]` on header & block topics."""
    for topic in ("new_tip_header", "new_tip_block"):
        pair.ws_cli.expect_no_push(timeout=0.2, sub_id=pair.ws_ids[topic])
        pair.tcp_cli.expect_no_push(timeout=0.2, sub_id=pair.tcp_ids[topic])
    for cli, ids, start_idx in (
        (pair.ws_cli, pair.ws_ids, starts[0]),
        (pair.tcp_cli, pair.tcp_ids, starts[1]),
    ):
        hdr_hashes = [
            decode_push_frame(f, ids["new_tip_header"]).payload["hash"]
            for f in cli.all_pushes[start_idx:]
            if f["params"]["subscription"] == ids["new_tip_header"]
        ]
        blk_hashes = [
            decode_push_frame(f, ids["new_tip_block"]).payload["header"]["hash"]
            for f in cli.all_pushes[start_idx:]
            if f["params"]["subscription"] == ids["new_tip_block"]
        ]
        assert hdr_hashes == [sentinel_hash], f"Unexpected header pushes: {hdr_hashes}"
        assert blk_hashes == [sentinel_hash], f"Unexpected block pushes: {blk_hashes}"


def _assert_oversize_597001b_block_silent(
    node: SubNodeHandle, pool: ScaleUtxoPool, pair: DualChannel
) -> None:
    """Submit an exact 597_001 B block; assert consensus -3 error and zero WS/TCP pushes."""
    client = node.client
    tpl = assert_jsonrpc_result(client.call_full("get_block_template", []))
    overhead = _calc_block_bytes(
        build_block_from_template(
            tpl, BlockBuildOptions(include_transactions=False, include_proposals=False)
        )
    )
    oversize_tx = build_sized_tx(
        TxBuildParams(
            inputs=[pool.pop_always()],
            fee=700_000,
            cell_deps=[pool.always_dep],
            sign=False,
        ),
        target_size_in_block=(MAX_BLOCK_BYTES + 1) - overhead,
        pad_via="outputs_data",
    )
    mine_block(
        client,
        options=BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[proposal_short_id(calc_tx_hash(oversize_tx))],
        ),
    )
    mine_empty_blocks(client, 1)

    tpl2 = assert_jsonrpc_result(client.call_full("get_block_template", []))
    oversize_blk = build_block_from_template(
        tpl2,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_transactions=[oversize_tx],
        ),
    )
    assert _calc_block_bytes(oversize_blk) == MAX_BLOCK_BYTES + 1

    # Ensure setup blocks have fully delivered before opening the rejection silence window.
    _wait_pair_push(pair, "new_tip_header", lambda p: p["hash"] == tpl2["parent_hash"])
    _wait_pair_push(
        pair, "new_tip_block", lambda p: p["header"]["hash"] == tpl2["parent_hash"]
    )
    pair.ws_cli.drain_pushes()
    pair.tcp_cli.drain_pushes()
    starts = (len(pair.ws_cli.all_pushes), len(pair.tcp_cli.all_pushes))

    tip_before = client.get_tip_block_number()
    assert_jsonrpc_error(
        client.call_full("submit_block", [tpl2["work_id"], oversize_blk]),
        expected_code=-3,
    )
    assert client.get_tip_block_number() == tip_before

    sentinel_hash = client.generate_block()
    _, _, ws_sentinel = _wait_pair_push(
        pair, "new_tip_header", lambda p: p["hash"] == sentinel_hash
    )
    _, _, ws_sentinel_blk = _wait_pair_push(
        pair, "new_tip_block", lambda p: p["header"]["hash"] == sentinel_hash
    )
    assert int(ws_sentinel["number"], 16) == tip_before + 1
    assert_header_block_pair(ws_sentinel, ws_sentinel_blk)
    _assert_window_only_sentinel_block(pair, starts, sentinel_hash)


# TEST-MAP: SUB-SC-04
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-SUB-03")
@pytest.mark.atomic_ids("SUB-SC-04")
def test_sub_sc_04_multi_tx_597kb_block_tcp_2mib_wire_overflow_and_597001b_rejected(
    sub_golden_node: SubNodeHandle,
    sub_asserter: SubscriptionAsserter,
    scale_utxo_pool: ScaleUtxoPool,
) -> None:
    """Lock FIND-SUB-03: ~597 KB multi-tx block double-JSON line exceeds 2 MiB & 597_001 B -3.

    Empirical truth verified against real CKB 0.210.0 (`rpc/src/server.rs:165,182-188`,
    `rpc/src/module/subscription.rs:206-207`):
    - Double-JSON escaping (`"` -> `\"`) inflates a valid 285-tx `<= 597_000 B` block to a
      `new_tip_block` wire line strictly exceeding 2 MiB (`> 2,097,152 B`).
    - Although CKB constructs both TCP `FramedRead` and `FramedWrite` with
      `LinesCodec::new_with_max_length(2 * 1024 * 1024)`, `tokio_util::codec::LinesCodec`'s
      `Encoder::encode` ignores `max_length` while `Decoder::decode` enforces it inbound
      (see `SUB-SC-05`). Thus CKB writes the full `> 2 MiB` line intact over both WS and TCP
      with 100% `get_block` parity, exposing a >2 MiB outbound wire-overflow hazard to any
      downstream 2 MiB-bounded TCP client using `LinesCodec::new_with_max_length(2 MiB)`.
    """
    txs = _build_multi_tx_over_2mib_wire_batch(sub_golden_node, scale_utxo_pool)

    with (
        sub_golden_node.open_ws(timeout=30.0) as ws_sub,
        sub_golden_node.open_ws(timeout=30.0) as ws_ctrl,
        sub_golden_node.open_tcp(timeout=30.0) as tcp_sub,
    ):
        pair = _subscribe_pair(ws_sub, tcp_sub, ("new_tip_header", "new_tip_block"))
        full_blk_hash, built_blk = _submit_txs_bypassing_pool(
            sub_golden_node.client, txs, ws_submitter=ws_ctrl
        )
        assert 550_000 < _calc_block_bytes(built_blk) <= MAX_BLOCK_BYTES

        tcp_blk, _, blk_payload = _reconcile_pair_block(
            pair, sub_asserter, full_blk_hash, timeout=25.0
        )
        wire_bytes = len(json.dumps(tcp_blk, separators=(",", ":")).encode("utf-8"))
        assert (
            wire_bytes > TWO_MIB_LIMIT
        ), f"Expected double-JSON TCP new_tip_block > 2 MiB, got {wire_bytes} B"
        assert tcp_sub.is_closed is False
        assert len(blk_payload["transactions"]) == len(txs) + 1

        _assert_oversize_597001b_block_silent(sub_golden_node, scale_utxo_pool, pair)


# ---------------------------------------------------------------------------
# SUB-SC-05: Inbound >2 MiB TCP frame close vs HTTP 413 Payload Too Large
# ---------------------------------------------------------------------------


# TEST-MAP: SUB-SC-05
@pytest.mark.l1_core
@pytest.mark.atomic_ids("SUB-SC-05")
def test_sub_sc_05_inbound_2mib_frame_limit_tcp_and_http_413(
    sub_golden_node: SubNodeHandle,
    sub_asserter: SubscriptionAsserter,
) -> None:
    """Inbound >2 MiB frame closes offending TCP client & returns HTTP 413; healthy peers live."""
    assert sub_golden_node.ws_port is not None
    oversize_bytes = (
        json.dumps(
            {
                "id": 1,
                "jsonrpc": "2.0",
                "method": "unsubscribe",
                "params": ["0x" + ("a" * (TWO_MIB_LIMIT + 4096))],
            },
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    under_bytes = (
        json.dumps(
            {
                "id": 2,
                "jsonrpc": "2.0",
                "method": "unsubscribe",
                "params": ["0x" + ("b" * 1_500_000)],
            },
            separators=(",", ":"),
        )
        + "\n"
    ).encode("utf-8")
    assert len(oversize_bytes) > TWO_MIB_LIMIT > len(under_bytes)

    with sub_golden_node.open_ws() as ws_watch, sub_golden_node.open_tcp() as tcp_watch:
        pair = _subscribe_pair(ws_watch, tcp_watch, ("new_tip_header",))

        with sub_golden_node.open_tcp(timeout=15.0) as tcp_under:
            assert (
                assert_jsonrpc_result(tcp_under.call_raw(under_bytes, timeout=15.0))
                is False
            )

        with sub_golden_node.open_tcp(timeout=15.0) as tcp_victim:
            try:
                tcp_victim.send_raw_bytes(oversize_bytes)
            except OSError:
                pass
            assert tcp_victim.wait_closed(
                timeout=10.0
            ), "Expected TCP server to close connection on inbound line > 2 MiB"
            assert tcp_victim.closed_by_peer is True

        ws_http = RPCClient(
            f"http://{sub_golden_node.rpc_host}:{sub_golden_node.ws_port}"
        )
        for http_cli in (sub_golden_node.client, ws_http):
            http_resp = http_cli.call_raw(oversize_bytes.rstrip(b"\n"), timeout=15)
            assert http_resp.status_code == 413

        sentinel_hash = sub_golden_node.client.generate_block()
        ws_raw, tcp_raw, _ = _wait_pair_push(
            pair, "new_tip_header", lambda p: p["hash"] == sentinel_hash
        )
        sub_asserter.reconcile_header(ws_raw, pair.ws_ids["new_tip_header"])
        assert_ws_tcp_parity([ws_raw], [tcp_raw], topic="new_tip_header")


# ---------------------------------------------------------------------------
# SUB-SC-06: Slow consumer NOTIFY_CHANNEL_SIZE(128) Lag recovery (`FIND-SUB-09`)
# ---------------------------------------------------------------------------


def _assert_burst_received_zero_drop(
    pair: DualChannel, burst_hashes: Sequence[str]
) -> None:
    """Assert healthy parallel WS and TCP subscribers receive 100% of `burst_hashes`."""
    ws_seen = set()
    tcp_seen = set()
    for blk_hash in burst_hashes:
        _, _, payload = _wait_pair_push(
            pair, "new_tip_header", lambda p, h=blk_hash: p["hash"] == h
        )
        ws_seen.add(payload["hash"])
        tcp_seen.add(blk_hash)
    assert ws_seen == set(burst_hashes)
    assert tcp_seen == set(burst_hashes)


def _assert_slow_tcp_lagged_and_healthy(
    slow: SlowTcpHandle,
    sub_asserter: SubscriptionAsserter,
    sentinel_hash: str,
    burst_hashes: Sequence[str],
) -> None:
    """Drain slow TCP to sentinel, prove genuine lag skip, and verify RPC health."""
    seen_hashes, sentinel_frame = _drain_raw_tcp_until_block(
        slow, sentinel_hash, timeout=25.0
    )
    sub_asserter.reconcile_block(sentinel_frame, expected_sub_id=slow.sub_id)
    assert len(set(seen_hashes).intersection(burst_hashes)) < len(burst_hashes)
    unsub_resp = _raw_tcp_rpc_call(
        slow,
        {
            "id": 99,
            "jsonrpc": "2.0",
            "method": "unsubscribe",
            "params": [slow.sub_id],
        },
    )
    assert assert_jsonrpc_result(unsub_resp) is True
    ping_resp = _raw_tcp_rpc_call(
        slow, {"id": 100, "jsonrpc": "2.0", "method": "ping", "params": []}
    )
    assert assert_jsonrpc_result(ping_resp) == "pong"


# TEST-MAP: SUB-SC-06
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-SUB-09")
@pytest.mark.atomic_ids("SUB-SC-06")
def test_sub_sc_06_slow_consumer_lag_recovery_and_healthy_isolation(
    sub_golden_node: SubNodeHandle,
    sub_asserter: SubscriptionAsserter,
    scale_utxo_pool: ScaleUtxoPool,
) -> None:
    """Lock FIND-SUB-09: slow consumer lags past 128-slot channel, stays open, and recovers.

    Source evidence:
    - `rpc/src/module/subscription.rs:230-232` catches `RecvError::Lagged(cnt)`, logs
      `error!("subscription lagged error: {:?}", cnt)` (which loops into `"log"` topic when
      main filter includes `error`), skips stale messages, and keeps the stream alive.
    - `notify/src/lib.rs:381-388,494-498` uses non-blocking `try_send` for log fanout so a
      lagging subscriber never stalls block production or healthy parallel subscribers.
    """
    assert sub_golden_node.tcp_port is not None
    client = sub_golden_node.client
    filler_txs = [
        build_sized_tx(
            TxBuildParams(
                inputs=[scale_utxo_pool.pop_always()],
                fee=700_000,
                cell_deps=[scale_utxo_pool.always_dep],
                sign=False,
            ),
            LAG_FILLER_TX_SIZE,
            pad_via="outputs_data",
        )
        for _ in range(3)
    ]

    with (
        sub_golden_node.open_ws(timeout=20.0) as ws_ok,
        sub_golden_node.open_tcp(timeout=20.0) as tcp_ok,
    ):
        pair = _subscribe_pair(ws_ok, tcp_ok, ("new_tip_header",))
        ws_log = ws_ok.subscribe("log")
        slow = _open_raw_slow_tcp(sub_golden_node.rpc_host, sub_golden_node.tcp_port)
        try:
            for filler_tx in filler_txs:
                _submit_txs_bypassing_pool(client, [filler_tx])
            burst_hashes = generate_distinct_blocks(client, LAG_BURST_BLOCKS)
            _assert_burst_received_zero_drop(pair, burst_hashes)

            sentinel_hash = generate_distinct_blocks(client, 1)[0]
            _assert_slow_tcp_lagged_and_healthy(
                slow, sub_asserter, sentinel_hash, burst_hashes
            )
            lag_log_raw, lag_log = _wait_decoded_push(
                ws_ok,
                ws_log,
                lambda p: "subscription lagged error" in p["message"],
                timeout=10.0,
            )
            sub_asserter.assert_log_entry(lag_log_raw, expected_sub_id=ws_log)
            assert lag_log["level"] == "error"
        finally:
            slow.sock.close()


# ---------------------------------------------------------------------------
# SUB-SC-07 (L2): 60 concurrent connections (30 WS + 30 TCP) 6-topic fanout
# ---------------------------------------------------------------------------


_FANOUT_VALIDATORS: Dict[str, Callable[[Any], None]] = {
    "new_tip_header": assert_header_view_schema,
    "new_tip_block": assert_block_view_schema,
    "new_transaction": assert_pool_transaction_entry_schema,
    "proposed_transaction": assert_pool_transaction_entry_schema,
    "rejected_transaction": assert_rejected_transaction_schema,
    "log": assert_log_entry_schema,
}


def _assert_fanout_tx_phase_settled(
    entries: Sequence[Tuple[BaseSubscriptionClient, str, str]],
    tx_targets: Dict[str, Any],
    pre_tip_hash: str,
) -> List[int]:
    """Wait for tx-phase & pre-burst tip delivery on all 60 conns; return burst window starts."""
    starts: List[int] = []
    for cli, topic, sub_id in entries:
        if topic == "new_tip_header":
            _wait_decoded_push(cli, sub_id, lambda p, h=pre_tip_hash: p["hash"] == h)
        elif topic == "new_tip_block":
            _wait_decoded_push(
                cli, sub_id, lambda p, h=pre_tip_hash: p["header"]["hash"] == h
            )
        elif topic == "new_transaction":
            for tx_hash in tx_targets["tx_new_hashes"]:
                _wait_decoded_push(
                    cli, sub_id, lambda p, h=tx_hash: p["transaction"]["hash"] == h
                )
        elif topic == "proposed_transaction":
            _wait_decoded_push(
                cli,
                sub_id,
                lambda p, h=tx_targets["tx_prop_hash"]: p["transaction"]["hash"] == h,
            )
        elif topic == "rejected_transaction":
            _, payload = _wait_decoded_push(
                cli,
                sub_id,
                lambda p, h=tx_targets["tx_rej_hash"]: p[0]["transaction"]["hash"] == h,
            )
            assert_rejected_transaction_schema(payload, expected_type="RBFRejected")
        elif topic == "log":
            _wait_decoded_push(cli, sub_id, lambda p, h=pre_tip_hash: h in p["message"])
        else:
            raise AssertionError(f"Unexpected topic: {topic!r}")
        cli.drain_pushes()
        starts.append(len(cli.all_pushes))
    return starts


def _assert_fanout_burst_window(
    cli: BaseSubscriptionClient,
    topic: str,
    sub_id: str,
    window_spec: Tuple[int, Sequence[str]],
) -> None:
    """Validate every frame schema & exact ordered `[h1, h2, h3]` burst window on 1 conn."""
    win_start, blk_hashes = window_spec
    expected_list = list(blk_hashes)
    if topic == "new_tip_header":
        for blk_hash in expected_list:
            _wait_decoded_push(cli, sub_id, lambda p, h=blk_hash: p["hash"] == h)
        cli.expect_no_push(timeout=0.05, sub_id=sub_id)
    elif topic == "new_tip_block":
        for blk_hash in expected_list:
            _wait_decoded_push(
                cli, sub_id, lambda p, h=blk_hash: p["header"]["hash"] == h
            )
        cli.expect_no_push(timeout=0.05, sub_id=sub_id)
    elif topic == "log":
        for blk_hash in expected_list:
            _wait_decoded_push(
                cli,
                sub_id,
                lambda p, h=blk_hash: p.get("target") == "ckb_chain::verify"
                and f"hash: {h}" in p["message"],
            )

    assert_no_cross_subscription_leak(cli.all_pushes, allowed_sub_ids=[sub_id])
    validator = _FANOUT_VALIDATORS[topic]
    for frame in cli.all_pushes:
        validator(decode_push_frame(frame, sub_id).payload)

    window_payloads = [
        decode_push_frame(frame, sub_id).payload for frame in cli.all_pushes[win_start:]
    ]
    if topic == "new_tip_header":
        actual = [p["hash"] for p in window_payloads]
        assert actual == expected_list, f"Header burst mismatch: {actual}"
    elif topic == "new_tip_block":
        actual = [p["header"]["hash"] for p in window_payloads]
        assert actual == expected_list, f"Block burst mismatch: {actual}"
    elif topic == "log":
        seen_verify = [
            blk_hash
            for p in window_payloads
            if p.get("target") == "ckb_chain::verify"
            for blk_hash in expected_list
            if f"hash: {blk_hash}" in p.get("message", "")
        ]
        assert seen_verify == expected_list, f"Log burst mismatch: {seen_verify}"


def _drive_six_topic_fanout_tx_phase(
    client: RPCClient, pool: ScaleUtxoPool
) -> Dict[str, Any]:
    """Trigger all tx-pool fanout events and return target tx hashes & pre-burst tip."""
    tx_prop, tx_prop_hash = _make_secp_tx(pool.dev_ctx, pool.pop_secp(), 5_000)
    assert_jsonrpc_result(
        client.call_full("send_transaction", [tx_prop, "passthrough"])
    )
    mine_tx_to_state(client, tx_prop_hash, "proposed")

    rbf_params = TxBuildParams(
        inputs=[pool.pop_secp()],
        fee=5_000,
        cell_deps=[pool.dev_ctx.secp256k1_dep_group],
        private_key=ACCOUNT_PRIVATE_1,
    )
    tx_old_hash = assert_jsonrpc_result(
        client.call_full(
            "send_transaction", [build_transfer_tx(rbf_params), "passthrough"]
        )
    )
    tx_new_hash = assert_jsonrpc_result(
        client.call_full(
            "send_transaction",
            [build_rbf_replacement_tx(rbf_params, new_fee=50_000), "passthrough"],
        )
    )
    tx_extra, tx_extra_hash = _make_secp_tx(pool.dev_ctx, pool.pop_secp(), 5_000)
    assert_jsonrpc_result(
        client.call_full("send_transaction", [tx_extra, "passthrough"])
    )
    return {
        "tx_new_hashes": [tx_prop_hash, tx_old_hash, tx_new_hash, tx_extra_hash],
        "tx_prop_hash": tx_prop_hash,
        "tx_rej_hash": tx_old_hash,
        "pre_tip_hash": client.get_tip_header()["hash"],
    }


def _open_fanout_connections(
    stack: ExitStack, node: SubNodeHandle
) -> List[Tuple[BaseSubscriptionClient, str, str]]:
    """Open 60 connections (30 WS + 30 TCP) distributed evenly across all 6 topics."""
    entries: List[Tuple[BaseSubscriptionClient, str, str]] = []
    for topic in ALL_TOPICS:
        for _ in range(5):
            ws_c = stack.enter_context(node.open_ws(timeout=20.0))
            entries.append((ws_c, topic, ws_c.subscribe(topic)))
            tcp_c = stack.enter_context(node.open_tcp(timeout=20.0))
            entries.append((tcp_c, topic, tcp_c.subscribe(topic)))
    assert len(entries) == 60
    assert len({sub_id for _, _, sub_id in entries}) == 60
    return entries


def _teardown_and_verify_fanout_recovery(
    entries: Sequence[Tuple[BaseSubscriptionClient, str, str]],
    sub_golden_node: SubNodeHandle,
    sub_asserter: SubscriptionAsserter,
) -> None:
    """Unsubscribe half, close half, verify fresh subs & zero residual pushes."""
    for cli, _, sub_id in entries[:30]:
        assert cli.unsubscribe(sub_id) is True
        cli.drain_pushes()
    for cli, _, _ in entries[30:]:
        cli.close()

    with (
        sub_golden_node.open_ws() as fresh_ws,
        sub_golden_node.open_tcp() as fresh_tcp,
    ):
        pair = _subscribe_pair(fresh_ws, fresh_tcp, ("new_tip_header",))
        sentinel_hash = sub_golden_node.client.generate_block()
        ws_raw, tcp_raw, _ = _wait_pair_push(
            pair, "new_tip_header", lambda p: p["hash"] == sentinel_hash
        )
        sub_asserter.reconcile_header(ws_raw, pair.ws_ids["new_tip_header"])
        assert_ws_tcp_parity([ws_raw], [tcp_raw], topic="new_tip_header")

    for cli, _, sub_id in entries[:30]:
        cli.expect_no_push(timeout=0.05, sub_id=sub_id)
    _clear_tx_pool(sub_golden_node.client)


# TEST-MAP: SUB-SC-07
@pytest.mark.l2_full
@pytest.mark.atomic_ids("SUB-SC-07")
def test_sub_sc_07_60_connections_6_topic_fanout_and_cleanup(
    sub_golden_node: SubNodeHandle,
    sub_asserter: SubscriptionAsserter,
    scale_utxo_pool: ScaleUtxoPool,
) -> None:
    """60 concurrent connections (30 WS + 30 TCP) across 6 topics fan out & recycle cleanly."""
    with ExitStack() as stack:
        entries = _open_fanout_connections(stack, sub_golden_node)
        tx_targets = _drive_six_topic_fanout_tx_phase(
            sub_golden_node.client, scale_utxo_pool
        )
        win_starts = _assert_fanout_tx_phase_settled(
            entries, tx_targets, tx_targets["pre_tip_hash"]
        )
        blk_hashes = generate_distinct_blocks(sub_golden_node.client, 3)
        for (cli, topic, sub_id), start_idx in zip(entries, win_starts):
            _assert_fanout_burst_window(cli, topic, sub_id, (start_idx, blk_hashes))
        _teardown_and_verify_fanout_recovery(entries, sub_golden_node, sub_asserter)


# ---------------------------------------------------------------------------
# SUB-ST-08: Dual-node multi-block Reorg skips intermediate fork blocks (`FIND-SUB-05`)
# ---------------------------------------------------------------------------


def _assert_only_overtaking_and_sentinel(
    pair: DualChannel,
    expected_hashes: List[str],
    skipped_hashes: Sequence[str],
) -> None:
    """Assert both WS and TCP saw only `expected_hashes` and none of `skipped_hashes`."""
    for cli, ids in ((pair.ws_cli, pair.ws_ids), (pair.tcp_cli, pair.tcp_ids)):
        hdr_id, blk_id = ids["new_tip_header"], ids["new_tip_block"]
        hdr_hashes = [
            decode_push_frame(f, hdr_id).payload["hash"]
            for f in cli.all_pushes
            if f["params"]["subscription"] == hdr_id
        ]
        blk_hashes = [
            decode_push_frame(f, blk_id).payload["header"]["hash"]
            for f in cli.all_pushes
            if f["params"]["subscription"] == blk_id
        ]
        assert hdr_hashes == expected_hashes, f"Unexpected header stream: {hdr_hashes}"
        assert blk_hashes == expected_hashes, f"Unexpected block stream: {blk_hashes}"
        for skipped in skipped_hashes:
            assert skipped not in hdr_hashes and skipped not in blk_hashes


def _assert_reorg_chain_replaced(
    client: RPCClient,
    base_height: int,
    fork_a: Sequence[str],
    fork_b: Sequence[str],
) -> None:
    """Assert `fork_b` replaced `fork_a` on the canonical chain and `fork_a` was detached."""
    for offset, expected_b in enumerate(fork_b, start=1):
        assert (
            client.get_header_by_number(hex(base_height + offset))["hash"] == expected_b
        )
    for rolled_back_a in fork_a:
        assert client.get_block(rolled_back_a) is None


# TEST-MAP: SUB-ST-08
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-SUB-05")
@pytest.mark.atomic_ids("SUB-ST-08")
def test_sub_st_08_dual_node_reorg_skips_intermediate_fork_blocks(
    sub_dual_nodes: Tuple[SubNodeHandle, SubNodeHandle],
) -> None:
    """Lock FIND-SUB-05: multi-block Reorg pushes only final overtaking tip, skipping middle.

    Source evidence:
    - `chain/src/verify.rs:332-409` calls `notify_new_block(block)` solely when
      `new_best_block == true`.
    - When fork B (`H+1'`, `H+2'`, `H+3'`) overtakes chain A (`H+1`, `H+2`), intermediate blocks
      `H+1'` and `H+2'` take the side-chain `else` branch and produce zero notifications; only
      `H+3'` triggers 1 `new_tip_header` + 1 `new_tip_block` push.
    - Flip the single-push assertion if upstream ever emits intermediate reorg branch blocks.
    """
    node_a, node_b = sub_dual_nodes
    ancestor_hdr = node_a.client.get_tip_header()
    common_ancestor = ancestor_hdr["hash"]
    base_height = int(ancestor_hdr["number"], 16)
    assert node_b.client.get_tip_header()["hash"] == common_ancestor

    _disconnect_sub_pair(node_a, node_b)
    fork_a = generate_distinct_blocks(node_a.client, 2)
    fork_b = generate_distinct_blocks(node_b.client, 3)
    assert node_a.client.get_tip_block_number() == base_height + 2
    assert node_b.client.get_tip_block_number() == base_height + 3
    assert node_a.client.get_header(fork_a[0])["parent_hash"] == common_ancestor
    assert node_b.client.get_header(fork_b[0])["parent_hash"] == common_ancestor
    assert fork_b[0] != fork_a[0] and set(fork_a).isdisjoint(set(fork_b))
    assert node_a.client.get_header_by_number(hex(base_height + 1))["hash"] == fork_a[0]
    assert node_a.client.get_header_by_number(hex(base_height + 2))["hash"] == fork_a[1]

    with node_a.open_ws(timeout=20.0) as ws_a, node_a.open_tcp(timeout=20.0) as tcp_a:
        pair = _subscribe_pair(ws_a, tcp_a, ("new_tip_header", "new_tip_block"))
        _reconnect_and_wait_sync(node_b, node_a)

        _, hdr_p, _ = _reconcile_pair_block(
            pair, SubscriptionAsserter(node_a.client), fork_b[2]
        )
        sentinel_hash = node_a.client.generate_block()
        _wait_pair_push(pair, "new_tip_header", lambda p: p["hash"] == sentinel_hash)
        _wait_pair_push(
            pair, "new_tip_block", lambda p: p["header"]["hash"] == sentinel_hash
        )
        _assert_only_overtaking_and_sentinel(
            pair, [fork_b[2], sentinel_hash], [*fork_b[:2], *fork_a]
        )
        assert int(hdr_p["number"], 16) == base_height + 3

    _assert_reorg_chain_replaced(node_a.client, base_height, fork_a, fork_b)
    _reconnect_and_wait_sync(node_a, node_b)


# ---------------------------------------------------------------------------
# SUB-ST-09: Reorg 4-class tx pool subscription matrix
# ---------------------------------------------------------------------------


def _commit_pair_of_txs(
    client: RPCClient, txs: Sequence[Tuple[Dict[str, Any], str]]
) -> str:
    """Submit two txs, propose them, mine 1 gap block, and commit them in 1 block."""
    for tx_dict, _ in txs:
        assert_jsonrpc_result(
            client.call_full("send_transaction", [tx_dict, "passthrough"])
        )
    mine_block(
        client,
        options=BlockBuildOptions(
            include_transactions=False,
            include_proposals=True,
            extra_proposals=[proposal_short_id(tx_hash) for _, tx_hash in txs],
        ),
    )
    mine_empty_blocks(client, 1)
    return mine_block(
        client,
        options=BlockBuildOptions(include_transactions=True, include_proposals=False),
    )


def _fund_reorg_utxos(
    node_a: SubNodeHandle, node_b: SubNodeHandle, dev_ctx: DevGenesisContext
) -> List[InputCell]:
    """Split 5 UTXOs on `node_a`, commit, and sync both dual nodes."""
    per_cell = 1_000 * SHANNON_PER_CKB
    secp_lock = dev_ctx.account1_cell.lock
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            outputs=[OutputSpec(per_cell, secp_lock) for _ in range(5)]
            + [
                OutputSpec(
                    dev_ctx.account1_cell.capacity - 5 * per_cell - 50_000, secp_lock
                )
            ],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    split_hash = assert_jsonrpc_result(
        node_a.client.call_full("send_transaction", [split_tx, "passthrough"])
    )
    mine_tx_to_state(node_a.client, split_hash, "committed")
    _reconnect_and_wait_sync(node_a, node_b)
    return [make_output_cell_input(split_tx, i) for i in range(5)]


def _stage_reorg_four_tx_scenario(
    node_a: SubNodeHandle, node_b: SubNodeHandle, dev_ctx: DevGenesisContext
) -> ReorgTxFixture:
    """Fund 5 UTXOs on both nodes, disconnect, and stage divergent A/B forks."""
    cells = _fund_reorg_utxos(node_a, node_b, dev_ctx)
    _disconnect_sub_pair(node_a, node_b)

    # Fork A (3 blocks): commit tx_readd & tx_conflict_detached, then pool hdep & conflict.
    tx_readd = _make_secp_tx(dev_ctx, cells[0], fee=5_000)
    tx_conf_det = _make_secp_tx(dev_ctx, cells[1], fee=5_000, data="0xaa")
    block_a3_hash = _commit_pair_of_txs(node_a.client, (tx_readd, tx_conf_det))

    tx_hdep, h_hdep = _make_secp_tx(
        dev_ctx, cells[2], fee=5_000, header_deps=[block_a3_hash]
    )
    tx_pool_conf, h_pool_conf = _make_secp_tx(dev_ctx, cells[3], fee=5_000, data="0xbb")
    assert_jsonrpc_result(
        node_a.client.call_full("send_transaction", [tx_hdep, "passthrough"])
    )
    assert_jsonrpc_result(
        node_a.client.call_full("send_transaction", [tx_pool_conf, "passthrough"])
    )

    # Fork B (4 blocks): double-spend cells[1] & cells[3], then overtake A.
    tx_b_det = _make_secp_tx(dev_ctx, cells[1], fee=9_000, data="0xcc")
    tx_b_pool = _make_secp_tx(dev_ctx, cells[3], fee=9_000, data="0xdd")
    _commit_pair_of_txs(node_b.client, (tx_b_det, tx_b_pool))
    mine_empty_blocks(node_b.client, 1)
    assert node_b.client.get_tip_block_number() > node_a.client.get_tip_block_number()

    return ReorgTxFixture(
        tx_readd_hash=tx_readd[1],
        tx_conflict_detached_hash=tx_conf_det[1],
        tx_header_dep_hash=h_hdep,
        tx_pool_conflict_hash=h_pool_conf,
        sentinel_cell=cells[4],
    )


def _flush_reorg_tx_streams(
    client: RPCClient,
    dev_ctx: DevGenesisContext,
    pair: DualChannel,
    sentinel_cell: InputCell,
) -> None:
    """Flush `new_transaction` & `rejected_transaction` via a sentinel tx + RBF."""
    s_params = TxBuildParams(
        inputs=[sentinel_cell],
        fee=5_000,
        cell_deps=[dev_ctx.secp256k1_dep_group],
        private_key=ACCOUNT_PRIVATE_1,
    )
    s_hash1 = assert_jsonrpc_result(
        client.call_full(
            "send_transaction", [build_transfer_tx(s_params), "passthrough"]
        )
    )
    _wait_pair_push(
        pair, "new_transaction", lambda p: p["transaction"]["hash"] == s_hash1
    )
    assert_jsonrpc_result(
        client.call_full(
            "send_transaction",
            [build_rbf_replacement_tx(s_params, new_fee=50_000), "passthrough"],
        )
    )
    _wait_pair_push(
        pair, "rejected_transaction", lambda p: p[0]["transaction"]["hash"] == s_hash1
    )


# TEST-MAP: SUB-ST-09
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-SUB-05")
@pytest.mark.atomic_ids("SUB-ST-09")
def test_sub_st_09_dual_node_reorg_four_tx_pool_events_matrix(
    sub_dual_nodes: Tuple[SubNodeHandle, SubNodeHandle],
) -> None:
    """Reorg emits exact 4-class tx pool events: readd, silent conflict, and 2x Resolve."""
    node_a, node_b = sub_dual_nodes
    dev_ctx = discover_dev_context(node_a.client)
    asserter_a = SubscriptionAsserter(node_a.client)
    staged = _stage_reorg_four_tx_scenario(node_a, node_b, dev_ctx)
    tx_topics = ("new_transaction", "proposed_transaction", "rejected_transaction")

    with node_a.open_ws(timeout=25.0) as ws_a, node_a.open_tcp(timeout=25.0) as tcp_a:
        pair = _subscribe_pair(ws_a, tcp_a, tx_topics)
        _reconnect_and_wait_sync(node_b, node_a)

        ws_readd, tcp_readd, _ = _wait_pair_push(
            pair,
            "new_transaction",
            lambda p: p["transaction"]["hash"] == staged.tx_readd_hash,
        )
        asserter_a.reconcile_pool_tx(
            ws_readd, "new_transaction", pair.ws_ids["new_transaction"]
        )
        assert_ws_tcp_parity([ws_readd], [tcp_readd], topic="new_transaction")

        for rej_hash in (staged.tx_header_dep_hash, staged.tx_pool_conflict_hash):
            ws_r, tcp_r, _ = _wait_pair_push(
                pair,
                "rejected_transaction",
                lambda p, h=rej_hash: p[0]["transaction"]["hash"] == h,
            )
            asserter_a.reconcile_rejected_tx(
                ws_r,
                expected_type="Resolve",
                expected_sub_id=pair.ws_ids["rejected_transaction"],
            )
            assert_ws_tcp_parity([ws_r], [tcp_r], topic="rejected_transaction")

        _flush_reorg_tx_streams(node_a.client, dev_ctx, pair, staged.sentinel_cell)
        assert_no_cross_subscription_leak(
            ws_a.all_pushes, allowed_sub_ids=pair.ws_ids.values()
        )
        assert_no_cross_subscription_leak(
            tcp_a.all_pushes, allowed_sub_ids=pair.tcp_ids.values()
        )
        _assert_hash_absent_from_tx_pushes(
            (ws_a, tcp_a), staged.tx_conflict_detached_hash
        )
        _clear_tx_pool(node_a.client)
