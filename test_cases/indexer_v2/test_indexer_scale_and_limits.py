# pylint: disable=too-many-lines
"""Domain 3 (FG-IDX-05 / 3.B.5) scale, limits & extreme-payload black-box suite.

Covers the exact 10 atomic test points assigned to `FG-IDX-05` in
`docs/test-design/domains/indexer.md` and
`docs/test-design/rpc/indexer_and_rich_indexer.md`:
- L1 (7): `IDX-SC-01`, `IDX-SC-02`, `IDX-SC-03`, `IDX-SC-04`, `IDX-SC-05`,
  `IDX-SC-06`, `IDX-SC-10`
- L2 (3): `IDX-SC-07`, `IDX-SC-08`, `IDX-SC-09`

Locks upstream bug sentinel `FIND-IDX-08` (RocksDB `args.len() == 65535` `Desc`
reverse-iterator miss) with `@pytest.mark.known_ckb_bug("FIND-IDX-08")`, uses
pure-Python transaction/block construction with zero bare `time.sleep()` calls,
and validates both RocksDB `Indexer` and SQLite `RichIndexer` against
`INV-IDX-01` .. `INV-IDX-07`.
"""

from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass
import json
from pathlib import Path
import socket
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest
import requests
import websocket

from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.indexer_builder import (
    DEFAULT_TX_FEE,
    DeployedContract,
    deploy_always_success,
    make_script,
)
from framework.helper.tx_pool_builder import (
    BlockBuildOptions,
    DevGenesisContext,
    InputCell,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_block_from_template,
    build_sized_tx,
    build_transfer_tx,
    calc_tx_hash,
    discover_dev_context,
    make_output_cell_input,
    mine_block,
    mine_empty_blocks,
    mine_tx_to_state,
    proposal_short_id,
    serialized_size_in_block,
    wait_tx_pool_synced,
    wait_until,
)
from framework.indexer_asserter import (
    IndexerAsserter,
    IndexerQuerySpec,
    assert_cells_capacity_schema,
    assert_cells_page_schema,
    assert_dual_backend_parity,
    assert_indexer_tip_schema,
    assert_transactions_page_schema,
)
from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    assert_jsonrpc_error,
    assert_jsonrpc_result,
)
from framework.rpc import RPCClient
from framework.test_node import CkbNode
from test_cases.indexer_v2.conftest import (
    IndexerNodeSpec,
    connect_and_sync_indexer_pair,
    indexer_light_node,
    wait_for_indexer_tip,
)

pytestmark = [pytest.mark.domain_indexer]

BACKENDS: Tuple[str, str] = ("indexer", "rich_indexer")
TRANSACTION_SIZE_LIMIT = 512_000
SINGLE_GAP_TX_SIZE = 550_000
MAX_BLOCK_BYTES = 597_000
TWO_MIB_LIMIT = 2 * 1024 * 1024
TEN_MIB_BYTES = 10 * 1024 * 1024
MAX_PREFIX_SEARCH_SIZE = 65_535
RICH_BATCH_THRESHOLD = 1_000
THOUSAND_OUTPUT_COUNT = 1_050
CHAIN_SPEND_DEPTH = 300
HUNDRED_OUTPUT_COUNT = 120
HUNDRED_NEXT_OUTPUT_COUNT = 10
PENDING_STRESS_COUNT = 100
PENDING_UNTOUCHED_COUNT = 5
RPC_BATCH_LIMIT = 6
PRUNE_TARGET_HEIGHT = 1_005
I64_MAX_HEX = "0x7fffffffffffffff"
I64_MAX_PLUS_1_HEX = "0x8000000000000000"
U64_MAX_HEX = "0xffffffffffffffff"
BUCKET_NAMES: Tuple[str, ...] = (
    "sc01_pool",
    "sc01_gap",
    "sc02",
    "sc03",
    "sc04",
    "sc05",
    "sc06",
    "sc08",
)


@dataclass(frozen=True)
class ScaleDualEnv:  # pylint: disable=too-many-instance-attributes
    """Synced RocksDB + RichIndexer pair with TCP/WS, batch limit & funding buckets."""

    indexer_node: CkbNode
    rich_node: CkbNode
    indexer_rpc: RPCClient
    rich_rpc: RPCClient
    dev_ctx: DevGenesisContext
    contract: DeployedContract
    buckets: Dict[str, InputCell]

    def rpc_for(self, backend: str) -> RPCClient:
        """Return the RPCClient for `backend` (`indexer` or `rich_indexer`)."""
        return self.indexer_rpc if backend == "indexer" else self.rich_rpc

    def node_for(self, backend: str) -> CkbNode:
        """Return the CkbNode for `backend` (`indexer` or `rich_indexer`)."""
        return self.indexer_node if backend == "indexer" else self.rich_node

    def asserter_for(self, backend: str) -> IndexerAsserter:
        """Return an IndexerAsserter bound to `backend`."""
        return IndexerAsserter(self.rpc_for(backend), backend=backend)


def _make_search_key(
    script: Dict[str, str],
    script_type: str = "lock",
    search_mode: str = "exact",
    **extras: Any,
) -> Dict[str, Any]:
    key: Dict[str, Any] = {
        "script": dict(script),
        "script_type": script_type,
        "script_search_mode": search_mode,
    }
    key.update(extras)
    return key


def _build_always_tx(
    inputs: Sequence[InputCell],
    outputs: Sequence[OutputSpec],
    cell_dep: Dict[str, Any],
    fee: int = DEFAULT_TX_FEE,
) -> Dict[str, Any]:
    return build_transfer_tx(
        TxBuildParams(
            inputs=list(inputs),
            fee=fee,
            outputs=list(outputs),
            cell_deps=[cell_dep],
            sign=False,
        )
    )


def _send_and_verify(rpc: RPCClient, tx_dict: Dict[str, Any]) -> str:
    tx_hash = rpc.send_transaction(tx_dict, "passthrough")
    expected = calc_tx_hash(tx_dict)
    assert tx_hash == expected, f"tx hash mismatch: {tx_hash} != {expected}"
    return tx_hash


def _submit_and_commit(rpc: RPCClient, tx_dict: Dict[str, Any]) -> Tuple[str, int, int]:
    tx_hash = _send_and_verify(rpc, tx_dict)
    tx_resp = mine_tx_to_state(rpc, tx_hash, "committed", timeout=25.0)
    status = tx_resp["tx_status"]
    return tx_hash, int(status["block_number"], 16), int(status["tx_index"], 16)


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


def _submit_txs_bypassing_pool(
    rpc: RPCClient,
    txs: Sequence[Dict[str, Any]],
) -> Tuple[str, int, Dict[str, Any]]:
    """Propose `txs`, mine 1 gap block, recalculate DAO, and commit via `submit_block`."""
    short_ids = [proposal_short_id(calc_tx_hash(tx_item)) for tx_item in txs]
    mine_block(
        rpc,
        options=BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=short_ids,
        ),
        timeout=25.0,
    )
    mine_empty_blocks(rpc, 1, timeout=25.0)
    opts = BlockBuildOptions(
        include_transactions=False,
        include_proposals=False,
        extra_transactions=list(txs),
    )
    template = rpc.get_block_template()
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
    mod_tpl["dao"] = assert_jsonrpc_result(
        rpc.call_full("calculate_dao_field", [mod_tpl], timeout=30)
    )
    block = build_block_from_template(mod_tpl, opts)
    block_hash = assert_jsonrpc_result(
        rpc.call_full("submit_block", [template["work_id"], block], timeout=30)
    )
    target_num = int(template["number"], 16)
    wait_until(
        lambda: rpc.get_tip_block_number() >= target_num
        and wait_tx_pool_synced(rpc, timeout=25.0) >= target_num,
        timeout=30.0,
        interval=0.05,
        desc=f"bypass block #{target_num} commit",
    )
    return block_hash, target_num, block


def _sync_pair_indexers(
    indexer_node: CkbNode,
    rich_node: CkbNode,
    timeout: float = 35.0,
) -> Tuple[int, str]:
    """Wait until `rich_node` chain and both indexers match `indexer_node` tip."""
    src_rpc = indexer_node.getClient()
    dst_rpc = rich_node.getClient()
    tip_header = src_rpc.get_tip_header()
    target_num = int(tip_header["number"], 16)
    target_hash = tip_header["hash"].lower()

    def _chain_synced() -> bool:
        hdr = dst_rpc.get_tip_header()
        return (
            int(hdr["number"], 16) == target_num and hdr["hash"].lower() == target_hash
        )

    wait_until(
        _chain_synced,
        timeout=timeout,
        interval=0.05,
        desc=f"rich_node chain sync to #{target_num}",
    )
    wait_for_indexer_tip(src_rpc, target_num, target_hash, timeout=timeout)
    wait_for_indexer_tip(dst_rpc, target_num, target_hash, timeout=timeout)
    return target_num, target_hash


def _wait_pool_indexer_ready(
    node: CkbNode, expected_count: int = 1, timeout: float = 15.0
) -> None:
    """Wait until `PoolService` logs `check_index_tx_pool_ready finished`."""
    log_path = Path(node.ckb_dir) / "node.log"

    def _ready_count() -> int:
        if not log_path.is_file():
            return 0
        return log_path.read_text(encoding="utf-8", errors="ignore").count(
            "check_index_tx_pool_ready finished"
        )

    wait_until(
        lambda: _ready_count() >= expected_count,
        timeout=timeout,
        interval=0.05,
        desc=f"index_tx_pool ready marker count >= {expected_count} ({node.ckb_dir})",
    )


def _prepare_fork_node(
    factory: Callable[..., CkbNode],
    env: ScaleDualEnv,
    name: str,
) -> CkbNode:
    """Launch an isolated `none`-backend fork node synced to `env` then disconnect it."""
    fork_node = factory(
        IndexerNodeSpec(backend="none", name=name, premine_blocks=0, wait_indexer=False)
    )
    src_rpc = env.indexer_rpc
    fork_rpc = fork_node.getClient()
    tip_header = src_rpc.get_tip_header()
    target_num = int(tip_header["number"], 16)
    target_hash = tip_header["hash"].lower()

    fork_rpc.add_node(
        env.indexer_node.get_peer_id(), env.indexer_node.get_peer_address()
    )
    wait_until(
        lambda: fork_rpc.get_tip_block_number() == target_num
        and fork_rpc.get_tip_header()["hash"].lower() == target_hash,
        timeout=30.0,
        interval=0.05,
        desc=f"{name} initial sync to #{target_num}",
    )
    fork_rpc.set_network_active(False)
    fork_rpc.remove_node(env.indexer_node.get_peer_id())
    src_rpc.remove_node(fork_node.get_peer_id())
    wait_until(
        lambda: not fork_rpc.get_peers(),
        timeout=15.0,
        interval=0.05,
        desc=f"{name} disconnected",
    )
    return fork_node


def _trigger_pair_reorg(
    env: ScaleDualEnv,
    fork_node: CkbNode,
    min_target_height: int,
) -> Tuple[int, str]:
    """Mine a heavier chain on `fork_node` and reorg both `indexer_node` & `rich_node`."""
    fork_rpc = fork_node.getClient()
    env.indexer_rpc.clear_tx_pool()
    env.rich_rpc.clear_tx_pool()

    blocks_needed = max(1, min_target_height - fork_rpc.get_tip_block_number())
    mine_empty_blocks(fork_rpc, blocks_needed, timeout=25.0)
    win_header = fork_rpc.get_tip_header()
    win_num = int(win_header["number"], 16)
    win_hash = win_header["hash"].lower()

    fork_rpc.set_network_active(True)
    env.indexer_rpc.add_node(fork_node.get_peer_id(), fork_node.get_peer_address())

    def _pair_reorged() -> bool:
        idx_hdr = env.indexer_rpc.get_tip_header()
        rich_hdr = env.rich_rpc.get_tip_header()
        return (
            int(idx_hdr["number"], 16) == win_num
            and idx_hdr["hash"].lower() == win_hash
            and int(rich_hdr["number"], 16) == win_num
            and rich_hdr["hash"].lower() == win_hash
        )

    wait_until(
        _pair_reorged,
        timeout=35.0,
        interval=0.05,
        desc=f"dual-backend reorg to #{win_num} ({win_hash[:10]})",
    )
    wait_for_indexer_tip(env.indexer_rpc, win_num, win_hash, timeout=35.0)
    wait_for_indexer_tip(env.rich_rpc, win_num, win_hash, timeout=35.0)

    fork_rpc.set_network_active(False)
    env.indexer_rpc.remove_node(fork_node.get_peer_id())
    fork_rpc.remove_node(env.indexer_node.get_peer_id())
    return win_num, win_hash


def _tcp_send_line(
    port: int, payload_bytes: bytes, timeout: float = 15.0
) -> Optional[bytes]:
    """Send a newline-terminated JSON-RPC line over raw TCP; return None on peer close."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        try:
            sock.sendall(payload_bytes + b"\n")
        except OSError:
            return None
        buf = bytearray()
        while True:
            try:
                chunk = sock.recv(65_536)
            except OSError:
                return None
            if not chunk:
                return None if not buf else bytes(buf)
            buf.extend(chunk)
            if b"\n" in buf:
                return bytes(buf[: buf.index(b"\n")])


def _ws_send_json(port: int, payload: Any, timeout: float = 15.0) -> Any:
    """Send a JSON-RPC request or batch over WebSocket and return decoded JSON."""
    ws_conn = websocket.create_connection(f"ws://127.0.0.1:{port}", timeout=timeout)
    try:
        ws_conn.send(json.dumps(payload, separators=(",", ":")))
        return json.loads(ws_conn.recv())
    finally:
        ws_conn.close()


def _mine_blocks_keepalive(rpc: RPCClient, target_height: int) -> int:
    """Fast-forward chain to `target_height` via `generate_epochs` + keep-alive top-up."""
    if rpc.get_tip_block_number() + 1_000 <= target_height + 20:
        assert_jsonrpc_result(rpc.call_full("generate_epochs", ["0x1"], timeout=60))
    gen_payload = b'{"id":1,"jsonrpc":"2.0","method":"generate_block","params":[]}'
    tip_payload = (
        b'{"id":2,"jsonrpc":"2.0","method":"get_tip_block_number","params":[]}'
    )
    headers = {"Content-Type": "application/json"}
    with requests.Session() as session:
        for _ in range(200):
            tip_resp = session.post(
                rpc.url, data=tip_payload, headers=headers, timeout=15
            )
            tip_resp.raise_for_status()
            tip = int(assert_jsonrpc_result(tip_resp.json()), 16)
            if tip >= target_height:
                break
            for _ in range(min(25, target_height - tip)):
                resp = session.post(
                    rpc.url, data=gen_payload, headers=headers, timeout=15
                )
                resp.raise_for_status()
                assert_jsonrpc_result(resp.json())
    wait_until(
        lambda: rpc.get_tip_block_number() >= target_height,
        timeout=30.0,
        interval=0.05,
        desc=f"chain tip >= {target_height}",
    )
    return wait_tx_pool_synced(rpc, timeout=25.0)


def _commit_pool_batch(
    rpc: RPCClient, tx_hashes: Sequence[str], max_blocks: int
) -> None:
    """Propose `tx_hashes`, mine 1 gap block, then mine until tx pool drains."""
    mine_block(
        rpc,
        options=BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[proposal_short_id(tx_h) for tx_h in tx_hashes],
        ),
        timeout=25.0,
    )
    mine_empty_blocks(rpc, 1, timeout=25.0)
    for _ in range(max_blocks):
        info = rpc.tx_pool_info()
        if info["pending"] == "0x0" and info["proposed"] == "0x0":
            return
        mine_block(rpc, timeout=25.0)
    assert rpc.tx_pool_info()["proposed"] == "0x0"


def _seed_scale_buckets(
    rpc: RPCClient,
    dev_ctx: DevGenesisContext,
    contract: DeployedContract,
) -> Dict[str, InputCell]:
    """Split `contract.change_cell` into isolated 10M-CKB `always_success` buckets."""
    bucket_cap = 10_000_000 * SHANNON_PER_CKB
    specs = [
        OutputSpec(
            bucket_cap,
            make_script(contract.type_hash, "type", f"0xf0{idx:02x}"),
        )
        for idx in range(len(BUCKET_NAMES))
    ]
    rem_cap = contract.change_cell.capacity - len(specs) * bucket_cap - DEFAULT_TX_FEE
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[contract.change_cell],
            fee=DEFAULT_TX_FEE,
            outputs=specs + [OutputSpec(rem_cap, contract.change_cell.lock)],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    _submit_and_commit(rpc, split_tx)
    return {
        name: make_output_cell_input(split_tx, idx)
        for idx, name in enumerate(BUCKET_NAMES)
    }


@pytest.fixture(scope="module", name="scale_env")
def fixture_scale_env(request: pytest.FixtureRequest) -> Iterator[ScaleDualEnv]:
    """Module-scoped dual-backend scale fixture (`rpc_batch_limit=6`, TCP+WS)."""
    with ExitStack() as stack:
        overrides = {"ckb_rpc_batch_limit": RPC_BATCH_LIMIT}
        indexer_node = stack.enter_context(
            indexer_light_node(
                spec=IndexerNodeSpec(
                    backend="indexer",
                    name="idx_scale_rocksdb",
                    premine_blocks=DEFAULT_PREMINE_BLOCKS,
                    enable_tcp=True,
                    enable_ws=True,
                    ckb_config_overrides=overrides,
                ),
                keep_logs_on_error=True,
                request=request,
            )
        )
        rich_node = stack.enter_context(
            indexer_light_node(
                spec=IndexerNodeSpec(
                    backend="rich_indexer",
                    name="idx_scale_rich",
                    premine_blocks=0,
                    enable_tcp=True,
                    enable_ws=True,
                    ckb_config_overrides=overrides,
                ),
                keep_logs_on_error=True,
                request=request,
            )
        )
        connect_and_sync_indexer_pair(indexer_node, rich_node, timeout=30.0)

        indexer_rpc = indexer_node.getClient()
        rich_rpc = rich_node.getClient()
        dev_ctx = discover_dev_context(indexer_rpc)
        contract = deploy_always_success(indexer_rpc, dev_ctx.account1_cell, dev_ctx)
        buckets = _seed_scale_buckets(indexer_rpc, dev_ctx, contract)
        _sync_pair_indexers(indexer_node, rich_node)

        yield ScaleDualEnv(
            indexer_node=indexer_node,
            rich_node=rich_node,
            indexer_rpc=indexer_rpc,
            rich_rpc=rich_rpc,
            dev_ctx=dev_ctx,
            contract=contract,
            buckets=buckets,
        )


# ---------------------------------------------------------------------------
# IDX-SC-01 (L1): Large outputs_data (512_000 B pool limit + ~550 KB block gap)
# ---------------------------------------------------------------------------


def _build_marked_large_tx(
    funding: InputCell,
    target_lock: Dict[str, str],
    cell_dep: Dict[str, Any],
    target_tx_size: int,
    markers: Tuple[bytes, bytes],
) -> Tuple[Dict[str, Any], bytes]:
    """Build exact-sized tx with distinct 16B head and 16B tail markers in `outputs_data`."""
    head_marker, tail_marker = markers
    fee = 700_000
    base_tx = build_sized_tx(
        TxBuildParams(
            inputs=[funding],
            fee=fee,
            outputs=[OutputSpec(funding.capacity - fee, target_lock, None, "0x")],
            cell_deps=[cell_dep],
            sign=False,
        ),
        target_size_in_block=target_tx_size,
        pad_via="outputs_data",
    )
    total_data_len = len(bytes.fromhex(base_tx["outputs_data"][0][2:]))
    assert total_data_len > len(head_marker) + len(tail_marker)
    mid_len = total_data_len - len(head_marker) - len(tail_marker)
    payload = head_marker + (b"\x42" * mid_len) + tail_marker
    final_tx = _build_always_tx(
        [funding],
        [OutputSpec(funding.capacity - fee, target_lock, None, "0x" + payload.hex())],
        cell_dep,
        fee=fee,
    )
    assert serialized_size_in_block(final_tx) == target_tx_size
    return final_tx, payload


def _assert_large_cell_filters_for_backend(
    rpc: RPCClient,
    backend: str,
    target_lock: Dict[str, str],
    payload: bytes,
    markers: Tuple[bytes, bytes],
) -> None:
    """Assert `output_data` (`prefix`/`exact`/`partial`) & `output_data_len_range`."""
    full_hex = "0x" + payload.hex()
    data_len = len(payload)
    mode_probes = (
        ("prefix", "0x" + markers[0].hex(), 1),
        ("exact", full_hex, 1),
        ("partial", "0x" + markers[1].hex(), 1),
        ("partial", "0x" + ("99" * 16), 0),
    )
    for mode, data_filter, exp_count in mode_probes:
        key = _make_search_key(
            target_lock,
            with_data=False,
            filter={"output_data": data_filter, "output_data_filter_mode": mode},
        )
        page = assert_cells_page_schema(
            rpc.get_cells(key, "asc", "0xa", None), with_data=False, backend=backend
        )
        assert (
            len(page["objects"]) == exp_count
        ), f"{backend} mode={mode} expected {exp_count}, got {len(page['objects'])}"

    range_probes = (
        ([hex(data_len), hex(data_len + 1)], 1),
        ([hex(data_len), hex(data_len)], 0),
        ([hex(data_len + 1), hex(data_len + 2)], 0),
    )
    for len_range, exp_count in range_probes:
        key = _make_search_key(
            target_lock, with_data=False, filter={"output_data_len_range": len_range}
        )
        page = assert_cells_page_schema(
            rpc.get_cells(key, "asc", "0xa", None), with_data=False, backend=backend
        )
        assert len(page["objects"]) == exp_count


def _assert_large_cell_queries(
    env: ScaleDualEnv,
    target_lock: Dict[str, str],
    payload: bytes,
    markers: Tuple[bytes, bytes],
) -> None:
    """Verify full data integrity, `with_data=False`, filter modes & dual-backend parity."""
    full_hex = "0x" + payload.hex()
    base_key = _make_search_key(target_lock)
    no_data_key = _make_search_key(target_lock, with_data=False)

    for backend in BACKENDS:
        rpc = env.rpc_for(backend)
        with_data_page = assert_cells_page_schema(
            rpc.get_cells(base_key, "asc", "0xa", None), with_data=True, backend=backend
        )
        assert len(with_data_page["objects"]) == 1
        cell = with_data_page["objects"][0]
        assert len(cell["output_data"]) == 2 + 2 * len(payload)
        assert cell["output_data"] == full_hex
        env.asserter_for(backend).assert_inv_idx_04_live_cell_cross_check([cell])

        no_data_page = assert_cells_page_schema(
            rpc.get_cells(no_data_key, "asc", "0xa", None),
            with_data=False,
            backend=backend,
        )
        assert len(no_data_page["objects"]) == 1
        assert no_data_page["objects"][0]["output_data"] is None
        assert no_data_page["objects"][0]["out_point"] == cell["out_point"]

        _assert_large_cell_filters_for_backend(
            rpc, backend, target_lock, payload, markers
        )

    env.asserter_for("indexer").assert_inv_idx_05_dual_backend_parity(
        env.asserter_for("rich_indexer"),
        IndexerQuerySpec(base_key, "asc", 10),
    )


# TEST-MAP: IDX-SC-01
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-SC-01")
def test_idx_sc_01_large_outputs_data_pool_512kb_and_block_550kb(
    scale_env: ScaleDualEnv,
) -> None:
    """IDX-SC-01: 512_000 B pool-limit & ~550 KB block-gap `outputs_data` cells."""
    type_code = scale_env.contract.type_hash
    dep = scale_env.contract.cell_dep

    pool_lock = make_script(type_code, "type", "0x5c0101")
    pool_markers = (bytes.fromhex("a1" * 16), bytes.fromhex("b1" * 16))
    pool_tx, pool_payload = _build_marked_large_tx(
        scale_env.buckets["sc01_pool"],
        pool_lock,
        dep,
        TRANSACTION_SIZE_LIMIT,
        pool_markers,
    )
    _submit_and_commit(scale_env.indexer_rpc, pool_tx)

    gap_lock = make_script(type_code, "type", "0x5c0102")
    gap_markers = (bytes.fromhex("c2" * 16), bytes.fromhex("d2" * 16))
    gap_tx, gap_payload = _build_marked_large_tx(
        scale_env.buckets["sc01_gap"],
        gap_lock,
        dep,
        SINGLE_GAP_TX_SIZE,
        gap_markers,
    )
    pool_rej = scale_env.indexer_rpc.call_full(
        "send_transaction", [gap_tx, "passthrough"], timeout=20
    )
    assert "error" in pool_rej, f"Expected >512KB tx rejected by pool, got {pool_rej!r}"

    _, _, gap_block = _submit_txs_bypassing_pool(scale_env.indexer_rpc, [gap_tx])
    assert TRANSACTION_SIZE_LIMIT < _calc_block_bytes(gap_block) <= MAX_BLOCK_BYTES

    _sync_pair_indexers(scale_env.indexer_node, scale_env.rich_node)
    _assert_large_cell_queries(scale_env, pool_lock, pool_payload, pool_markers)
    _assert_large_cell_queries(scale_env, gap_lock, gap_payload, gap_markers)


# ---------------------------------------------------------------------------
# IDX-SC-02 (L1): 1,050 outputs full block (~597 KB, >1,000 SQL batch) + Reorg
# ---------------------------------------------------------------------------


def _collect_sc02_pages(
    rpc: RPCClient, backend: str, search_no_data: Dict[str, Any]
) -> Tuple[List[int], int]:
    """Paginate `get_cells(limit=100)` across 1,050 outputs asserting zero duplicates."""
    page_sizes: List[int] = []
    collected_ops = set()
    after: Optional[str] = None
    for _ in range(15):
        page = assert_cells_page_schema(
            rpc.get_cells(search_no_data, "asc", hex(100), after),
            with_data=False,
            backend=backend,
        )
        objs = page["objects"]
        page_sizes.append(len(objs))
        if not objs:
            break
        for item in objs:
            op_key = (
                item["out_point"]["tx_hash"],
                int(item["out_point"]["index"], 16),
            )
            assert op_key not in collected_ops, f"{backend}: dup {op_key}"
            collected_ops.add(op_key)
        after = page["last_cursor"]
    return page_sizes, len(collected_ops)


def _assert_sc02_1050_live_state(
    env: ScaleDualEnv,
    sc02_lock: Dict[str, str],
    per_data_hex: str,
    expected_total_cap: int,
) -> None:
    """Assert 11-page pagination (10x100 + 50), capacity sum & parity for 1,050 outputs."""
    search_no_data = _make_search_key(sc02_lock, with_data=False)
    for backend in BACKENDS:
        rpc = env.rpc_for(backend)
        page_sizes, unique_count = _collect_sc02_pages(rpc, backend, search_no_data)
        assert page_sizes == [100] * 10 + [50, 0], f"{backend} pages: {page_sizes}"
        assert unique_count == THOUSAND_OUTPUT_COUNT

        sample = assert_cells_page_schema(
            rpc.get_cells(_make_search_key(sc02_lock), "asc", "0x5", None),
            with_data=True,
            backend=backend,
        )
        assert len(sample["objects"]) == 5
        assert all(obj["output_data"] == per_data_hex for obj in sample["objects"])

        cap_resp = assert_cells_capacity_schema(
            rpc.get_cells_capacity(_make_search_key(sc02_lock)), allow_null=False
        )
        assert cap_resp is not None
        assert int(cap_resp["capacity"], 16) == expected_total_cap

    env.asserter_for("indexer").assert_inv_idx_05_dual_backend_parity(
        env.asserter_for("rich_indexer"),
        IndexerQuerySpec(search_no_data, "asc", 200),
        check_transactions=False,
    )


def _assert_sc02_post_reorg_state(
    env: ScaleDualEnv,
    sc02_lock: Dict[str, str],
    funding: InputCell,
) -> None:
    """Assert zero ghost cells/txs and restored funding cell after 1,050-output reorg."""
    search_no_data = _make_search_key(sc02_lock, with_data=False)
    funding_key = _make_search_key(funding.lock)
    for backend in BACKENDS:
        rpc = env.rpc_for(backend)
        empty_cells = assert_cells_page_schema(
            rpc.get_cells(search_no_data, "asc", "0x64", None),
            with_data=False,
            backend=backend,
        )
        assert empty_cells["objects"] == [], f"{backend}: ghost cells after reorg"
        empty_txs = assert_transactions_page_schema(
            rpc.get_transactions(
                _make_search_key(sc02_lock, group_by_transaction=True),
                "asc",
                "0x64",
                None,
            ),
            grouped=True,
            backend=backend,
        )
        assert empty_txs["objects"] == [], f"{backend}: ghost txs after reorg"

        restored = assert_cells_page_schema(
            rpc.get_cells(funding_key, "asc", "0xa", None),
            with_data=True,
            backend=backend,
        )
        restored_ops = [
            (c["out_point"]["tx_hash"], int(c["out_point"]["index"], 16))
            for c in restored["objects"]
        ]
        assert (funding.tx_hash, funding.index) in restored_ops
        live = rpc.get_live_cell_with_include_tx_pool(
            hex(funding.index), funding.tx_hash, False, False
        )
        assert live["status"] == "live"

    assert_dual_backend_parity(
        env.indexer_rpc.get_cells_capacity(_make_search_key(sc02_lock)),
        env.rich_rpc.get_cells_capacity(_make_search_key(sc02_lock)),
        mode="capacity",
        allowed_divergences=("FIND-IDX-01",),
    )


# TEST-MAP: IDX-SC-02
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-SC-02")
def test_idx_sc_02_thousand_outputs_full_block_cross_batch_and_reorg(
    scale_env: ScaleDualEnv,
    indexer_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """IDX-SC-02: 1,050 outputs near 597_000 B (> BATCH_SIZE_THRESHOLD=1000) + Reorg."""
    fork_node = _prepare_fork_node(
        indexer_custom_node_factory, scale_env, "idx_sc02_fork"
    )
    funding = scale_env.buckets["sc02"]
    sc02_lock = make_script(scale_env.contract.type_hash, "type", "0x5c0201")
    per_data_hex = "0x" + ("52" * 450)
    per_cap = 600 * SHANNON_PER_CKB
    fee = 700_000

    outputs = [
        OutputSpec(per_cap, sc02_lock, None, per_data_hex)
        for _ in range(THOUSAND_OUTPUT_COUNT)
    ]
    rem_cap = funding.capacity - (THOUSAND_OUTPUT_COUNT * per_cap) - fee
    sink_lock = make_script(scale_env.contract.type_hash, "type", "0x5c02fe")
    outputs.append(OutputSpec(rem_cap, sink_lock, None, "0x"))
    heavy_tx = _build_always_tx(
        [funding], outputs, scale_env.contract.cell_dep, fee=fee
    )

    _, heavy_height, heavy_block = _submit_txs_bypassing_pool(
        scale_env.indexer_rpc, [heavy_tx]
    )
    blk_bytes = _calc_block_bytes(heavy_block)
    assert RICH_BATCH_THRESHOLD < THOUSAND_OUTPUT_COUNT
    assert 500_000 < blk_bytes <= MAX_BLOCK_BYTES, f"Block bytes: {blk_bytes}"

    _sync_pair_indexers(scale_env.indexer_node, scale_env.rich_node, timeout=45.0)
    _assert_sc02_1050_live_state(
        scale_env, sc02_lock, per_data_hex, THOUSAND_OUTPUT_COUNT * per_cap
    )

    _trigger_pair_reorg(scale_env, fork_node, heavy_height + 2)
    _assert_sc02_post_reorg_state(scale_env, sc02_lock, funding)


# ---------------------------------------------------------------------------
# IDX-SC-03 (L1): High tx_index full block + intra-block chain spend + Reorg
# ---------------------------------------------------------------------------


def _build_chained_spend_txs(
    root_cell: InputCell,
    sc03_lock: Dict[str, str],
    cell_dep: Dict[str, Any],
) -> Tuple[List[Dict[str, Any]], List[str], int]:
    """Build 300-deep chained spend txs (`tx[k]` spends `tx[k-1]`) near 597_000 B."""
    chained_txs: List[Dict[str, Any]] = []
    chained_hashes: List[str] = []
    current = root_cell
    step_fee = 2_000
    step_data = "0x" + ("33" * 1_650)
    for _ in range(CHAIN_SPEND_DEPTH):
        tx_dict = _build_always_tx(
            [current],
            [OutputSpec(current.capacity - step_fee, sc03_lock, None, step_data)],
            cell_dep,
            fee=step_fee,
        )
        chained_txs.append(tx_dict)
        chained_hashes.append(calc_tx_hash(tx_dict))
        current = make_output_cell_input(tx_dict, 0)
    return chained_txs, chained_hashes, current.capacity


def _assert_sc03_grouped_history(
    asserter: IndexerAsserter,
    sc03_lock: Dict[str, str],
    root_tx_hash: str,
    chained_hashes: Sequence[str],
    chain_height: int,
) -> None:
    """Assert 301 grouped txs with exact `tx_index` and `(input, output)` pairs."""
    grouped_key = _make_search_key(sc03_lock, group_by_transaction=True)
    grouped_txs = asserter.collect_all_pages(
        "get_transactions",
        IndexerQuerySpec(grouped_key, "asc", 100, asserter.backend),
    )
    assert len(grouped_txs) == CHAIN_SPEND_DEPTH + 1
    assert grouped_txs[0]["tx_hash"] == root_tx_hash
    expected_pairs = Counter([("input", "0x0"), ("output", "0x0")])
    for step_idx, entry in enumerate(grouped_txs[1:], start=1):
        assert entry["tx_hash"] == chained_hashes[step_idx - 1]
        assert int(entry["block_number"], 16) == chain_height
        assert int(entry["tx_index"], 16) == step_idx
        assert Counter(tuple(pair) for pair in entry["cells"]) == expected_pairs


def _assert_sc03_chain_live_state(
    env: ScaleDualEnv,
    sc03_lock: Dict[str, str],
    chain_meta: Tuple[str, List[str], int, int],
) -> None:
    """Verify high `tx_index=300` live cell, full 301-tx grouped history & parity."""
    root_tx_hash, chained_hashes, chain_height, final_cap = chain_meta
    search_key = _make_search_key(sc03_lock)

    for backend in BACKENDS:
        asserter = env.asserter_for(backend)
        cells = asserter.collect_all_pages(
            "get_cells", IndexerQuerySpec(search_key, "asc", 100, backend)
        )
        assert len(cells) == 1, f"{backend}: expected 1 live cell, got {len(cells)}"
        sole = cells[0]
        assert sole["out_point"] == {"tx_hash": chained_hashes[-1], "index": "0x0"}
        assert int(sole["block_number"], 16) == chain_height
        assert int(sole["tx_index"], 16) == CHAIN_SPEND_DEPTH
        asserter.assert_inv_idx_04_live_cell_cross_check(cells)

        cap_resp = assert_cells_capacity_schema(
            env.rpc_for(backend).get_cells_capacity(search_key), allow_null=False
        )
        assert cap_resp is not None and int(cap_resp["capacity"], 16) == final_cap
        _assert_sc03_grouped_history(
            asserter, sc03_lock, root_tx_hash, chained_hashes, chain_height
        )

    env.asserter_for("indexer").assert_inv_idx_05_dual_backend_parity(
        env.asserter_for("rich_indexer"),
        IndexerQuerySpec(search_key, "asc", 100),
    )


def _assert_sc03_post_reorg_state(
    env: ScaleDualEnv,
    sc03_lock: Dict[str, str],
    root_tx_hash: str,
    root_cap: int,
) -> None:
    """Verify 300 chained txs vanished and `root_cell` restored live on both backends."""
    search_key = _make_search_key(sc03_lock)
    grouped_key = _make_search_key(sc03_lock, group_by_transaction=True)
    for backend in BACKENDS:
        asserter = env.asserter_for(backend)
        restored = asserter.collect_all_pages(
            "get_cells", IndexerQuerySpec(search_key, "asc", 100, backend)
        )
        assert len(restored) == 1
        assert restored[0]["out_point"] == {"tx_hash": root_tx_hash, "index": "0x0"}
        assert int(restored[0]["output"]["capacity"], 16) == root_cap
        asserter.assert_inv_idx_04_live_cell_cross_check(restored)

        cap_after = assert_cells_capacity_schema(
            env.rpc_for(backend).get_cells_capacity(search_key), allow_null=False
        )
        assert cap_after is not None and int(cap_after["capacity"], 16) == root_cap

        txs_after = asserter.collect_all_pages(
            "get_transactions", IndexerQuerySpec(grouped_key, "asc", 100, backend)
        )
        assert [item["tx_hash"] for item in txs_after] == [root_tx_hash]

    env.asserter_for("indexer").assert_inv_idx_05_dual_backend_parity(
        env.asserter_for("rich_indexer"),
        IndexerQuerySpec(search_key, "asc", 100),
    )


# TEST-MAP: IDX-SC-03
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-SC-03")
def test_idx_sc_03_high_tx_index_full_block_intra_block_chain_spend_and_reorg(
    scale_env: ScaleDualEnv,
    indexer_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """IDX-SC-03: 300-deep intra-block chained spend near 597_000 B + Reorg recovery."""
    sc03_lock = make_script(scale_env.contract.type_hash, "type", "0x5c0301")
    funding = scale_env.buckets["sc03"]
    root_cap = 5_000 * SHANNON_PER_CKB
    root_tx = _build_always_tx(
        [funding],
        [
            OutputSpec(root_cap, sc03_lock, None, "0x5c03"),
            OutputSpec(funding.capacity - root_cap - DEFAULT_TX_FEE, funding.lock),
        ],
        scale_env.contract.cell_dep,
    )
    root_tx_hash, _, _ = _submit_and_commit(scale_env.indexer_rpc, root_tx)
    _sync_pair_indexers(scale_env.indexer_node, scale_env.rich_node)

    fork_node = _prepare_fork_node(
        indexer_custom_node_factory, scale_env, "idx_sc03_fork"
    )
    chained_txs, chained_hashes, final_cap = _build_chained_spend_txs(
        make_output_cell_input(root_tx, 0), sc03_lock, scale_env.contract.cell_dep
    )
    _, chain_height, chain_block = _submit_txs_bypassing_pool(
        scale_env.indexer_rpc, chained_txs
    )
    assert 500_000 < _calc_block_bytes(chain_block) <= MAX_BLOCK_BYTES
    assert len(chain_block["transactions"]) == CHAIN_SPEND_DEPTH + 1

    _sync_pair_indexers(scale_env.indexer_node, scale_env.rich_node, timeout=45.0)
    _assert_sc03_chain_live_state(
        scale_env, sc03_lock, (root_tx_hash, chained_hashes, chain_height, final_cap)
    )

    _trigger_pair_reorg(scale_env, fork_node, chain_height + 2)
    _assert_sc03_post_reorg_state(scale_env, sc03_lock, root_tx_hash, root_cap)


# ---------------------------------------------------------------------------
# IDX-SC-04 (L1, FIND-IDX-08): 65_535 B args Desc miss & 65_536 B rejection
# ---------------------------------------------------------------------------


def _assert_sc04_65535_mode_behavior(
    env: ScaleDualEnv,
    lock_65535: Dict[str, str],
    tx_hash: str,
    mode: str,
) -> None:
    """Assert 65_535 B args hits both directions on RichIndexer vs Asc-only on RocksDB."""
    key_65535 = _make_search_key(lock_65535, search_mode=mode)
    for order in ("asc", "desc"):
        rich_cells = assert_cells_page_schema(
            env.rich_rpc.get_cells(key_65535, order, "0xa", None),
            with_data=True,
            backend="rich_indexer",
        )
        assert len(rich_cells["objects"]) == 1
        assert rich_cells["objects"][0]["out_point"] == {
            "tx_hash": tx_hash,
            "index": "0x0",
        }
        rich_txs = assert_transactions_page_schema(
            env.rich_rpc.get_transactions(key_65535, order, "0xa", None),
            grouped=False,
            backend="rich_indexer",
        )
        assert (
            len(rich_txs["objects"]) == 1
            and rich_txs["objects"][0]["tx_hash"] == tx_hash
        )

    idx_asc_cells = assert_cells_page_schema(
        env.indexer_rpc.get_cells(key_65535, "asc", "0xa", None),
        with_data=True,
        backend="indexer",
    )
    assert len(idx_asc_cells["objects"]) == 1
    assert idx_asc_cells["objects"][0]["out_point"] == {
        "tx_hash": tx_hash,
        "index": "0x0",
    }
    idx_desc_cells = assert_cells_page_schema(
        env.indexer_rpc.get_cells(key_65535, "desc", "0xa", None),
        with_data=True,
        backend="indexer",
    )
    assert idx_desc_cells["objects"] == [], (
        f"FIND-IDX-08 ({mode}): expected RocksDB Desc miss on 65535B args, "
        f"got {len(idx_desc_cells['objects'])} cell(s)"
    )

    idx_asc_txs = assert_transactions_page_schema(
        env.indexer_rpc.get_transactions(key_65535, "asc", "0xa", None),
        grouped=False,
        backend="indexer",
    )
    assert len(idx_asc_txs["objects"]) == 1
    idx_tx_entry = idx_asc_txs["objects"][0]
    assert idx_tx_entry["tx_hash"] == tx_hash
    assert idx_tx_entry["io_type"] == "output"
    assert idx_tx_entry["io_index"] == "0x0"
    idx_desc_txs = assert_transactions_page_schema(
        env.indexer_rpc.get_transactions(key_65535, "desc", "0xa", None),
        grouped=False,
        backend="indexer",
    )
    assert (
        idx_desc_txs["objects"] == []
    ), f"FIND-IDX-08 ({mode}): expected RocksDB Desc tx miss on 65535B args"


def _assert_sc04_65536_rejection(env: ScaleDualEnv, type_code: str) -> None:
    """Assert 65_536 B args returns -1200 on RocksDB and empty success on RichIndexer."""
    lock_65536 = make_script(
        type_code, "type", "0x" + ("54" * (MAX_PREFIX_SEARCH_SIZE + 1))
    )
    key_65536 = _make_search_key(lock_65536, search_mode="prefix")
    for method, params in (
        ("get_cells", [key_65536, "asc", "0xa", None]),
        ("get_transactions", [key_65536, "asc", "0xa", None]),
        ("get_cells_capacity", [key_65536]),
    ):
        idx_err = env.indexer_rpc.call_full(method, params, timeout=15)
        assert_jsonrpc_error(idx_err, expected_code=-1200, msg_contains="65535")

        rich_ok = assert_jsonrpc_result(
            env.rich_rpc.call_full(method, params, timeout=15)
        )
        if method == "get_cells_capacity":
            assert rich_ok is None
        else:
            assert rich_ok["objects"] == []


# TEST-MAP: IDX-SC-04
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-SC-04")
@pytest.mark.known_ckb_bug("FIND-IDX-08")
def test_idx_sc_04_long_script_args_65535_desc_miss_and_65536_rejection(
    scale_env: ScaleDualEnv,
) -> None:
    """IDX-SC-04 / FIND-IDX-08: 65_535 B args RocksDB `Desc` miss vs 65_536 B `-1200`.

    Upstream CKB source reference:
    - `util/indexer/src/service.rs:857,873-899`: `MAX_PREFIX_SEARCH_SIZE = u16::MAX = 65535`.
      When `args.len() == 65535` and `order == "desc"` with `after == None`, RocksDB pads
      `from_key` with `65535 - 65535 = 0` `0xff` bytes (`from_key == prefix`), placing the
      reverse iterator strictly before `prefix || block_num || tx_idx || out_idx` so
      `get_cells(..., "desc", ...)` and `get_transactions(..., "desc", ...)` silently return
      `objects: []` while `order == "asc"` hits. Meanwhile `args.len() == 65536` fails with
      `-1200` ("less than 65535" message despite allowing 65535).
    - Post-fix expectation: once CKB appends enough `0xff` sentinel bytes for the trailing
      key suffix (or uses an exclusive upper bound), RocksDB `Desc` must hit the 65535 B
      args cell & tx identically to `Asc` and `RichIndexer`.
    """
    type_code = scale_env.contract.type_hash
    funding = scale_env.buckets["sc04"]
    lock_65535 = make_script(type_code, "type", "0x" + ("54" * MAX_PREFIX_SEARCH_SIZE))
    cell_cap = 70_000 * SHANNON_PER_CKB
    fee = 100_000

    tx_dict = _build_always_tx(
        [funding],
        [
            OutputSpec(cell_cap, lock_65535, None, "0x5c04"),
            OutputSpec(funding.capacity - cell_cap - fee, funding.lock),
        ],
        scale_env.contract.cell_dep,
        fee=fee,
    )
    tx_hash, _, _ = _submit_and_commit(scale_env.indexer_rpc, tx_dict)
    _sync_pair_indexers(scale_env.indexer_node, scale_env.rich_node)

    for mode in ("prefix", "exact"):
        _assert_sc04_65535_mode_behavior(scale_env, lock_65535, tx_hash, mode)

    for backend in BACKENDS:
        cap = assert_cells_capacity_schema(
            scale_env.rpc_for(backend).get_cells_capacity(_make_search_key(lock_65535)),
            allow_null=False,
        )
        assert cap is not None and int(cap["capacity"], 16) == cell_cap

    _assert_sc04_65536_rejection(scale_env, type_code)


# ---------------------------------------------------------------------------
# IDX-SC-05 (L1): Single tx with 100+ matching cells (grouped & ungrouped)
# ---------------------------------------------------------------------------


def _launch_isolated_pair(
    factory: Callable[..., CkbNode],
    prefix: str,
    index_tx_pool: Optional[bool] = None,
) -> Tuple[CkbNode, CkbNode, DevGenesisContext, DeployedContract]:
    """Launch an isolated synced RocksDB + RichIndexer pair with `always_success`."""
    indexer_node = factory(
        IndexerNodeSpec(
            backend="indexer",
            name=f"{prefix}_rocksdb",
            premine_blocks=DEFAULT_PREMINE_BLOCKS,
            index_tx_pool=index_tx_pool,
        )
    )
    rich_node = factory(
        IndexerNodeSpec(
            backend="rich_indexer",
            name=f"{prefix}_rich",
            premine_blocks=0,
            index_tx_pool=index_tx_pool,
        )
    )
    connect_and_sync_indexer_pair(indexer_node, rich_node, timeout=30.0)
    idx_rpc = indexer_node.getClient()
    dev_ctx = discover_dev_context(idx_rpc)
    contract = deploy_always_success(idx_rpc, dev_ctx.account1_cell, dev_ctx)
    return indexer_node, rich_node, dev_ctx, contract


def _seed_sc05_hundred_cell_txs(
    env: ScaleDualEnv, sc05_lock: Dict[str, str]
) -> Tuple[str, str]:
    """Commit tx1 (120 outputs) and tx2 (120 inputs + 10 outputs) for `sc05_lock`."""
    dep = env.contract.cell_dep
    funding = env.buckets["sc05"]
    per_cap, fee = 100 * SHANNON_PER_CKB, 50_000

    rem1 = funding.capacity - (HUNDRED_OUTPUT_COUNT * per_cap) - fee
    tx1 = _build_always_tx(
        [funding],
        [OutputSpec(per_cap, sc05_lock)] * HUNDRED_OUTPUT_COUNT
        + [OutputSpec(rem1, funding.lock)],
        dep,
        fee=fee,
    )
    tx1_hash, _, _ = _submit_and_commit(env.indexer_rpc, tx1)

    tx2_inputs = [
        make_output_cell_input(tx1, idx) for idx in range(HUNDRED_OUTPUT_COUNT)
    ]
    each_out, rem_out = divmod(
        sum(inp.capacity for inp in tx2_inputs) - fee, HUNDRED_NEXT_OUTPUT_COUNT
    )
    tx2 = _build_always_tx(
        tx2_inputs,
        [
            OutputSpec(each_out + (rem_out if idx == 0 else 0), sc05_lock)
            for idx in range(HUNDRED_NEXT_OUTPUT_COUNT)
        ],
        dep,
        fee=fee,
    )
    tx2_hash, _, _ = _submit_and_commit(env.indexer_rpc, tx2)
    _sync_pair_indexers(env.indexer_node, env.rich_node)
    return tx1_hash, tx2_hash


def _assert_sc05_backend_results(
    asserter: IndexerAsserter,
    sc05_lock: Dict[str, str],
    tx_hashes: Tuple[str, str],
) -> None:
    """Assert grouped (120 + 130 cells) and ungrouped (250 IO items) for one backend."""
    exp_tx1 = Counter(("output", hex(i)) for i in range(HUNDRED_OUTPUT_COUNT))
    exp_tx2 = Counter(
        [("input", hex(i)) for i in range(HUNDRED_OUTPUT_COUNT)]
        + [("output", hex(j)) for j in range(HUNDRED_NEXT_OUTPUT_COUNT)]
    )
    grouped = asserter.collect_all_pages(
        "get_transactions",
        IndexerQuerySpec(
            _make_search_key(sc05_lock, group_by_transaction=True),
            "asc",
            10,
            asserter.backend,
        ),
    )
    assert [item["tx_hash"] for item in grouped] == list(tx_hashes)
    assert Counter(tuple(c) for c in grouped[0]["cells"]) == exp_tx1
    assert Counter(tuple(c) for c in grouped[1]["cells"]) == exp_tx2

    page_lim = 50 if asserter.backend == "indexer" else 300
    ungrouped = asserter.collect_all_pages(
        "get_transactions",
        IndexerQuerySpec(
            _make_search_key(sc05_lock, group_by_transaction=False),
            "asc",
            page_lim,
            asserter.backend,
        ),
    )
    assert len(ungrouped) == (2 * HUNDRED_OUTPUT_COUNT) + HUNDRED_NEXT_OUTPUT_COUNT
    assert Counter((it["io_type"], it["io_index"]) for it in ungrouped) == (
        exp_tx1 + exp_tx2
    )
    live_cells = asserter.collect_all_pages(
        "get_cells",
        IndexerQuerySpec(_make_search_key(sc05_lock), "asc", 50, asserter.backend),
    )
    assert len(live_cells) == HUNDRED_NEXT_OUTPUT_COUNT


# TEST-MAP: IDX-SC-05
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-SC-05")
def test_idx_sc_05_single_tx_hundred_plus_cells_grouping_and_pagination(
    scale_env: ScaleDualEnv,
) -> None:
    """IDX-SC-05: 120-output tx1 & 120-in/10-out (130-cell) tx2 grouped without truncation."""
    sc05_lock = make_script(scale_env.contract.type_hash, "type", "0x5c0501")
    tx_hashes = _seed_sc05_hundred_cell_txs(scale_env, sc05_lock)
    for backend in BACKENDS:
        _assert_sc05_backend_results(
            scale_env.asserter_for(backend), sc05_lock, tx_hashes
        )
    scale_env.asserter_for("indexer").assert_inv_idx_05_dual_backend_parity(
        scale_env.asserter_for("rich_indexer"),
        IndexerQuerySpec(_make_search_key(sc05_lock), "asc", 50),
    )


# ---------------------------------------------------------------------------
# IDX-SC-06 (L1): >10 MiB HTTP response vs 2 MiB HTTP 413 & TCP disconnect
# ---------------------------------------------------------------------------


def _seed_sc06_eleven_500kb_cells(
    env: ScaleDualEnv, sc06_lock: Dict[str, str], cell_count: int
) -> str:
    """Commit `cell_count` 500 KB `outputs_data` live cells and return their payload hex."""
    dep = env.contract.cell_dep
    funding = env.buckets["sc06"]
    each_bucket_cap = 510_000 * SHANNON_PER_CKB
    payload_hex = "0x" + ("6a" * 500_000)

    rem = funding.capacity - (cell_count * each_bucket_cap) - DEFAULT_TX_FEE
    split_tx = _build_always_tx(
        [funding],
        [OutputSpec(each_bucket_cap, funding.lock)] * cell_count
        + [OutputSpec(rem, funding.lock)],
        dep,
    )
    _submit_and_commit(env.indexer_rpc, split_tx)

    tx_fee = 600_000
    large_hashes: List[str] = []
    for idx in range(cell_count):
        inp = make_output_cell_input(split_tx, idx)
        tx_dict = _build_always_tx(
            [inp],
            [OutputSpec(inp.capacity - tx_fee, sc06_lock, None, payload_hex)],
            dep,
            fee=tx_fee,
        )
        assert serialized_size_in_block(tx_dict) <= TRANSACTION_SIZE_LIMIT
        large_hashes.append(_send_and_verify(env.indexer_rpc, tx_dict))

    _commit_pool_batch(env.indexer_rpc, large_hashes, cell_count + 4)
    _sync_pair_indexers(env.indexer_node, env.rich_node, timeout=45.0)
    return payload_hex


def _build_sc06_2mib_probes(sc06_lock: Dict[str, str]) -> Tuple[bytes, bytes]:
    """Build `< 2 MiB` control and `> 2 MiB` oversized `get_cells` JSON-RPC bodies."""
    under_key = _make_search_key(
        sc06_lock, with_data=False, filter={"output_data": "0x" + ("bb" * 700_000)}
    )
    over_key = _make_search_key(
        sc06_lock, with_data=False, filter={"output_data": "0x" + ("aa" * 1_050_000)}
    )
    under_bytes = json.dumps(
        {
            "id": 602,
            "jsonrpc": "2.0",
            "method": "get_cells",
            "params": [under_key, "asc", "0xa", None],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    over_bytes = json.dumps(
        {
            "id": 601,
            "jsonrpc": "2.0",
            "method": "get_cells",
            "params": [over_key, "asc", "0xa", None],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    assert len(over_bytes) > TWO_MIB_LIMIT > len(under_bytes) > 1_400_000
    return under_bytes, over_bytes


def _assert_sc06_backend_io_limits(
    rpc: RPCClient,
    backend: str,
    tcp_port: int,
    probes: Tuple[Dict[str, Any], bytes, bytes],
    expected_payload: Tuple[int, str],
) -> None:
    """Assert >10 MiB HTTP response, >2 MiB HTTP 413 & TCP disconnect on one backend."""
    big_req, under_bytes, over_bytes = probes
    big_resp = rpc.call_raw(big_req, timeout=30)
    assert big_resp.status_code == 200
    assert (
        len(big_resp.content) > TEN_MIB_BYTES
    ), f"{backend}: expected >10 MiB response, got {len(big_resp.content)} B"
    parsed = assert_cells_page_schema(
        assert_jsonrpc_result(big_resp.json()), with_data=True, backend=backend
    )
    assert len(parsed["objects"]) == expected_payload[0]
    assert all(obj["output_data"] == expected_payload[1] for obj in parsed["objects"])

    under_http = rpc.call_raw(under_bytes, timeout=20)
    assert under_http.status_code == 200
    assert assert_jsonrpc_result(under_http.json())["objects"] == []
    assert rpc.call_raw(over_bytes, timeout=20).status_code == 413

    under_tcp = _tcp_send_line(tcp_port, under_bytes, timeout=20.0)
    assert under_tcp is not None
    assert assert_jsonrpc_result(json.loads(under_tcp.decode("utf-8")))["objects"] == []
    assert _tcp_send_line(tcp_port, over_bytes, timeout=20.0) is None

    alive_line = _tcp_send_line(
        tcp_port,
        b'{"id":603,"jsonrpc":"2.0","method":"get_indexer_tip","params":[]}',
    )
    assert alive_line is not None
    assert_indexer_tip_schema(
        assert_jsonrpc_result(json.loads(alive_line.decode("utf-8")))
    )


# TEST-MAP: IDX-SC-06
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-SC-06")
def test_idx_sc_06_large_http_response_over_10mib_and_2mib_request_limits(
    scale_env: ScaleDualEnv,
) -> None:
    """IDX-SC-06: >10 MiB HTTP 200 response intact vs >2 MiB HTTP 413 & TCP close."""
    cell_count = 11
    sc06_lock = make_script(scale_env.contract.type_hash, "type", "0x5c0601")
    payload_hex = _seed_sc06_eleven_500kb_cells(scale_env, sc06_lock, cell_count)
    under_bytes, over_bytes = _build_sc06_2mib_probes(sc06_lock)
    big_req = {
        "id": 600,
        "jsonrpc": "2.0",
        "method": "get_cells",
        "params": [_make_search_key(sc06_lock), "asc", "0x20", None],
    }
    for backend in BACKENDS:
        tcp_port = scale_env.node_for(backend).indexer_managed.tcp_port
        assert tcp_port is not None
        _assert_sc06_backend_io_limits(
            scale_env.rpc_for(backend),
            backend,
            tcp_port,
            (big_req, under_bytes, over_bytes),
            (cell_count, payload_hex),
        )


# ---------------------------------------------------------------------------
# IDX-SC-10 (L1): Mixed Batch requests (HTTP/WS/TCP) & rpc_batch_limit boundary
# ---------------------------------------------------------------------------


def _assert_mixed_batch_responses(
    responses: Any,
    expected_single: Dict[int, Any],
    label: str,
) -> None:
    assert (
        isinstance(responses, list) and len(responses) == RPC_BATCH_LIMIT
    ), f"{label}: expected {RPC_BATCH_LIMIT}-item batch response, got {responses!r}"
    assert [item.get("id") for item in responses] == [1, 2, 3, 4, 5, 6]
    for req_id in (1, 2, 3, 4):
        assert (
            assert_jsonrpc_result(responses[req_id - 1]) == expected_single[req_id]
        ), f"{label} id={req_id} mismatch vs single call"
    assert_jsonrpc_error(responses[4], expected_code=-32602)
    assert_jsonrpc_error(responses[5], expected_code=-1200)


def _build_sc10_mixed_batch(probe_key: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Build a 6-item mixed batch: 4 valid indexer RPCs + 1 `-32602` + 1 `-1200`."""
    return [
        {"id": 1, "jsonrpc": "2.0", "method": "get_indexer_tip", "params": []},
        {
            "id": 2,
            "jsonrpc": "2.0",
            "method": "get_cells",
            "params": [probe_key, "asc", "0x5", None],
        },
        {
            "id": 3,
            "jsonrpc": "2.0",
            "method": "get_transactions",
            "params": [probe_key, "asc", "0x5", None],
        },
        {
            "id": 4,
            "jsonrpc": "2.0",
            "method": "get_cells_capacity",
            "params": [probe_key],
        },
        {
            "id": 5,
            "jsonrpc": "2.0",
            "method": "get_cells",
            "params": [probe_key, "INVALID_ORDER", "0x5", None],
        },
        {
            "id": 6,
            "jsonrpc": "2.0",
            "method": "get_cells",
            "params": [probe_key, "asc", "0x0", None],
        },
    ]


# TEST-MAP: IDX-SC-10
@pytest.mark.l1_core
@pytest.mark.atomic_ids("IDX-SC-10")
@pytest.mark.parametrize("backend", BACKENDS)
def test_idx_sc_10_mixed_batch_requests_and_rpc_batch_limit(
    scale_env: ScaleDualEnv,
    backend: str,
) -> None:
    """IDX-SC-10: Mixed 4-method + `-32602` + `-1200` batch (HTTP/WS/TCP) & limit+1."""
    rpc = scale_env.rpc_for(backend)
    managed = scale_env.node_for(backend).indexer_managed
    assert managed.tcp_port is not None and managed.ws_port is not None

    probe_key = _make_search_key(scale_env.buckets["sc08"].lock, with_data=False)
    mixed_batch = _build_sc10_mixed_batch(probe_key)
    expected_single = {
        1: assert_jsonrpc_result(rpc.call_full("get_indexer_tip", [])),
        2: assert_jsonrpc_result(
            rpc.call_full("get_cells", [probe_key, "asc", "0x5", None])
        ),
        3: assert_jsonrpc_result(
            rpc.call_full("get_transactions", [probe_key, "asc", "0x5", None])
        ),
        4: assert_jsonrpc_result(rpc.call_full("get_cells_capacity", [probe_key])),
    }

    http_resp = rpc.call_raw(mixed_batch, timeout=15)
    assert http_resp.status_code == 200
    _assert_mixed_batch_responses(http_resp.json(), expected_single, f"{backend}:HTTP")
    _assert_mixed_batch_responses(
        _ws_send_json(managed.ws_port, mixed_batch, timeout=15.0),
        expected_single,
        f"{backend}:WS",
    )
    tcp_raw = _tcp_send_line(
        managed.tcp_port,
        json.dumps(mixed_batch, separators=(",", ":")).encode("utf-8"),
        timeout=15.0,
    )
    assert tcp_raw is not None
    _assert_mixed_batch_responses(
        json.loads(tcp_raw.decode("utf-8")), expected_single, f"{backend}:TCP"
    )

    exact_batch = [
        {"id": i, "jsonrpc": "2.0", "method": "get_indexer_tip", "params": []}
        for i in range(1, RPC_BATCH_LIMIT + 1)
    ]
    exact_http = rpc.call_raw(exact_batch, timeout=15)
    assert exact_http.status_code == 200
    exact_json = exact_http.json()
    assert isinstance(exact_json, list) and len(exact_json) == RPC_BATCH_LIMIT
    assert all(assert_jsonrpc_result(item) == expected_single[1] for item in exact_json)

    over_http = rpc.call_raw(
        exact_batch
        + [
            {
                "id": RPC_BATCH_LIMIT + 1,
                "jsonrpc": "2.0",
                "method": "get_indexer_tip",
                "params": [],
            }
        ],
        timeout=15,
    )
    assert over_http.status_code == 200
    assert_jsonrpc_error(over_http.json(), expected_code=-32602)


# ---------------------------------------------------------------------------
# IDX-SC-07 (L2): RocksDB prune_interval=1_000 / keep_num=100 vs RichIndexer
# ---------------------------------------------------------------------------


def _assert_sc07_post_prune_parity(
    idx_rpc: RPCClient,
    rich_rpc: RPCClient,
    lock_expectations: Sequence[Tuple[Dict[str, str], int, List[str]]],
) -> None:
    """Assert live cells, tx history & dual-backend parity hold after height > 1,000."""
    idx_asserter = IndexerAsserter(idx_rpc, backend="indexer")
    rich_asserter = IndexerAsserter(rich_rpc, backend="rich_indexer")
    idx_asserter.assert_inv_idx_01_tip()
    rich_asserter.assert_inv_idx_01_tip()

    for lock, exp_cells, exp_txs in lock_expectations:
        key = _make_search_key(lock)
        grouped_key = _make_search_key(lock, group_by_transaction=True)
        for asserter in (idx_asserter, rich_asserter):
            cells = asserter.collect_all_pages(
                "get_cells", IndexerQuerySpec(key, "asc", 20, asserter.backend)
            )
            assert len(cells) == exp_cells
            asserter.assert_inv_idx_04_live_cell_cross_check(cells)
            txs = asserter.collect_all_pages(
                "get_transactions",
                IndexerQuerySpec(grouped_key, "asc", 20, asserter.backend),
            )
            assert [item["tx_hash"] for item in txs] == exp_txs
        idx_asserter.assert_inv_idx_05_dual_backend_parity(
            rich_asserter,
            IndexerQuerySpec(key, "asc", 20),
            allowed_divergences=("FIND-IDX-01", "FIND-IDX-06"),
        )


def _seed_sc07_early_txs(
    idx_rpc: RPCClient,
    dev_ctx: DevGenesisContext,
    contract: DeployedContract,
    locks: Sequence[Dict[str, str]],
) -> Tuple[str, str, InputCell]:
    """Commit early seed + spend txs below height 100 and return `(seed_h, spend_h, change)`."""
    per_cap = 500 * SHANNON_PER_CKB
    seed_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[contract.change_cell],
            fee=DEFAULT_TX_FEE,
            outputs=[
                OutputSpec(per_cap, locks[0], None, "0x0701"),
                OutputSpec(per_cap, locks[1], None, "0x0702"),
                OutputSpec(
                    contract.change_cell.capacity - 2 * per_cap - DEFAULT_TX_FEE,
                    make_script(contract.type_hash, "type", "0x5c0700"),
                ),
            ],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    seed_hash, seed_height, _ = _submit_and_commit(idx_rpc, seed_tx)
    assert seed_height < 100
    spent_in = make_output_cell_input(seed_tx, 1)
    spend_tx = _build_always_tx(
        [spent_in],
        [OutputSpec(spent_in.capacity - DEFAULT_TX_FEE, locks[0], None, "0x0703")],
        contract.cell_dep,
    )
    spend_hash, _, _ = _submit_and_commit(idx_rpc, spend_tx)
    return seed_hash, spend_hash, make_output_cell_input(seed_tx, 2)


# TEST-MAP: IDX-SC-07
@pytest.mark.l2_full
@pytest.mark.atomic_ids("IDX-SC-07")
def test_idx_sc_07_rocksdb_prune_window_1000_blocks_vs_rich_indexer(
    indexer_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """IDX-SC-07: Cross RocksDB `prune_interval=1_000` (`keep_num=100`) vs RichIndexer."""
    indexer_node, rich_node, dev_ctx, contract = _launch_isolated_pair(
        indexer_custom_node_factory, "idx_sc07"
    )
    idx_rpc, rich_rpc = indexer_node.getClient(), rich_node.getClient()
    locks = (
        make_script(contract.type_hash, "type", "0x5c0701"),
        make_script(contract.type_hash, "type", "0x5c0702"),
        make_script(contract.type_hash, "type", "0x5c0703"),
    )
    seed_hash, spend_hash, change_for_late = _seed_sc07_early_txs(
        idx_rpc, dev_ctx, contract, locks
    )
    _sync_pair_indexers(indexer_node, rich_node)

    _mine_blocks_keepalive(idx_rpc, PRUNE_TARGET_HEIGHT)

    late_tx = _build_always_tx(
        [change_for_late],
        [
            OutputSpec(500 * SHANNON_PER_CKB, locks[2], None, "0x0704"),
            OutputSpec(
                change_for_late.capacity - (500 * SHANNON_PER_CKB) - DEFAULT_TX_FEE,
                change_for_late.lock,
            ),
        ],
        contract.cell_dep,
    )
    late_hash, late_height, _ = _submit_and_commit(idx_rpc, late_tx)
    assert late_height > PRUNE_TARGET_HEIGHT
    final_tip, _ = _sync_pair_indexers(indexer_node, rich_node, timeout=60.0)
    assert final_tip >= late_height > 1_000

    _assert_sc07_post_prune_parity(
        idx_rpc,
        rich_rpc,
        (
            (locks[0], 2, [seed_hash, spend_hash]),
            (locks[1], 0, [seed_hash, spend_hash]),
            (locks[2], 1, [late_hash]),
        ),
    )


# ---------------------------------------------------------------------------
# IDX-SC-08 (L2): RichIndexer i64::MAX range clamping vs RocksDB parity
# ---------------------------------------------------------------------------


def _assert_sc08_full_range_hits(
    env: ScaleDualEnv,
    sc08_lock: Dict[str, str],
    tx_hash: str,
    cell_cap: int,
    range_fields: Sequence[str],
) -> None:
    """Assert `[0, u64::MAX)` hits the target cell on both backends across all 4 ranges."""
    for field in range_fields:
        key = _make_search_key(sc08_lock, filter={field: ["0x0", U64_MAX_HEX]})
        for backend in BACKENDS:
            rpc = env.rpc_for(backend)
            page = assert_cells_page_schema(
                rpc.get_cells(key, "asc", "0xa", None), with_data=True, backend=backend
            )
            assert len(page["objects"]) == 1
            assert page["objects"][0]["out_point"] == {
                "tx_hash": tx_hash,
                "index": "0x0",
            }
            cap = assert_cells_capacity_schema(
                rpc.get_cells_capacity(key), allow_null=False
            )
            assert cap is not None and int(cap["capacity"], 16) == cell_cap

        rich_txs = assert_transactions_page_schema(
            env.rich_rpc.get_transactions(key, "asc", "0xa", None),
            grouped=False,
            backend="rich_indexer",
        )
        assert [t["tx_hash"] for t in rich_txs["objects"]] == [tx_hash]
        if field == "block_range":
            idx_txs = assert_transactions_page_schema(
                env.indexer_rpc.get_transactions(key, "asc", "0xa", None),
                grouped=False,
                backend="indexer",
            )
            assert [t["tx_hash"] for t in idx_txs["objects"]] == [tx_hash]


def _assert_sc08_clamped_ranges_empty(
    env: ScaleDualEnv,
    sc08_lock: Dict[str, str],
    range_fields: Sequence[str],
) -> None:
    """Assert `[i64::MAX, i64::MAX+1)`, `[i64::MAX+1, u64::MAX)` & extreme bounds return empty."""
    empty_ranges = (
        [I64_MAX_HEX, I64_MAX_PLUS_1_HEX],
        [I64_MAX_PLUS_1_HEX, U64_MAX_HEX],
        [U64_MAX_HEX, U64_MAX_HEX],
        [U64_MAX_HEX, "0x0"],
    )
    for field in range_fields:
        for pair_range in empty_ranges:
            key = _make_search_key(sc08_lock, filter={field: pair_range})
            idx_page = assert_cells_page_schema(
                env.indexer_rpc.get_cells(key, "asc", "0xa", None),
                with_data=True,
                backend="indexer",
            )
            rich_page = assert_cells_page_schema(
                env.rich_rpc.get_cells(key, "asc", "0xa", None),
                with_data=True,
                backend="rich_indexer",
            )
            assert idx_page["objects"] == [] and rich_page["objects"] == []
            assert_dual_backend_parity(
                env.indexer_rpc.get_cells_capacity(key),
                env.rich_rpc.get_cells_capacity(key),
                mode="capacity",
                allowed_divergences=("FIND-IDX-01",),
            )
            rich_tx = assert_transactions_page_schema(
                env.rich_rpc.get_transactions(key, "asc", "0xa", None),
                grouped=False,
                backend="rich_indexer",
            )
            assert rich_tx["objects"] == []


# TEST-MAP: IDX-SC-08
@pytest.mark.l2_full
@pytest.mark.atomic_ids("IDX-SC-08")
def test_idx_sc_08_rich_indexer_i64_max_range_clamping_parity(
    scale_env: ScaleDualEnv,
) -> None:
    """IDX-SC-08: `i64::MAX` (`0x7fffffffffffffff`) & `u64::MAX` range clamping parity."""
    funding = scale_env.buckets["sc08"]
    sc08_lock = make_script(scale_env.contract.type_hash, "type", "0x5c0801")
    sc08_type = make_script(scale_env.contract.type_hash, "type", "0x5c0802")
    cell_cap = 300 * SHANNON_PER_CKB

    tx_dict = _build_always_tx(
        [funding],
        [
            OutputSpec(cell_cap, sc08_lock, sc08_type, "0x5c08abcd"),
            OutputSpec(funding.capacity - cell_cap - DEFAULT_TX_FEE, funding.lock),
        ],
        scale_env.contract.cell_dep,
    )
    tx_hash, _, _ = _submit_and_commit(scale_env.indexer_rpc, tx_dict)
    _sync_pair_indexers(scale_env.indexer_node, scale_env.rich_node)

    range_fields = (
        "script_len_range",
        "output_data_len_range",
        "output_capacity_range",
        "block_range",
    )
    _assert_sc08_full_range_hits(scale_env, sc08_lock, tx_hash, cell_cap, range_fields)
    _assert_sc08_clamped_ranges_empty(scale_env, sc08_lock, range_fields)


# ---------------------------------------------------------------------------
# IDX-SC-09 (L2): index_tx_pool=true 100 pending txs dead_cells SQL NOT IN stress
# ---------------------------------------------------------------------------


def _submit_100_pending_spends(
    rpcs: Tuple[RPCClient, RPCClient],
    split_tx: Dict[str, Any],
    sink_lock: Dict[str, str],
    cell_dep: Dict[str, Any],
) -> List[str]:
    """Submit 100 independent pending spend txs to both RocksDB & RichIndexer pools."""
    idx_rpc, rich_rpc = rpcs
    pending_hashes: List[str] = []
    for idx in range(PENDING_STRESS_COUNT):
        inp = make_output_cell_input(split_tx, idx)
        tx_dict = _build_always_tx(
            [inp],
            [OutputSpec(inp.capacity - DEFAULT_TX_FEE, sink_lock, None, "0x5c09aa")],
            cell_dep,
        )
        pending_hashes.append(_send_and_verify(idx_rpc, tx_dict))
        rich_resp = rich_rpc.call_full("send_transaction", [tx_dict, "passthrough"])
        if "error" in rich_resp:
            assert (
                rich_resp["error"]["code"] == -1107
            ), f"Unexpected rich_node pool error: {rich_resp!r}"
    return pending_hashes


def _assert_sc09_backend_hidden(
    rpc: RPCClient,
    backend: str,
    keys: Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]],
    expected_ops: set,
    expected_rem_cap: int,
) -> None:
    """Assert 5 untouched cells remain visible and pending outputs/txs stay hidden."""
    src_key, src_data_key, sink_key = keys
    for key in (src_key, src_data_key):
        page = assert_cells_page_schema(
            rpc.get_cells(key, "asc", "0xc8", None),
            with_data=True,
            backend=backend,
        )
        actual_ops = {
            (c["out_point"]["tx_hash"], int(c["out_point"]["index"], 16))
            for c in page["objects"]
        }
        assert actual_ops == expected_ops
        cap = assert_cells_capacity_schema(
            rpc.get_cells_capacity(key), allow_null=False
        )
        assert cap is not None and int(cap["capacity"], 16) == expected_rem_cap
    assert rpc.get_cells(sink_key, "asc", "0xc8", None)["objects"] == []
    assert rpc.get_transactions(sink_key, "asc", "0xc8", None)["objects"] == []


def _assert_sc09_pending_overlay_state(
    rpcs: Tuple[RPCClient, RPCClient],
    locks: Tuple[Dict[str, str], Dict[str, str]],
    split_tx_hash: str,
    expected_rem_cap: int,
) -> None:
    """Verify 100 dead_cells are hidden cleanly (with & without `filter.output_data`)."""
    idx_rpc, rich_rpc = rpcs
    sc09_lock, sink_lock = locks
    src_key = _make_search_key(sc09_lock)
    src_data_key = _make_search_key(sc09_lock, filter={"output_data": "0x5c09"})
    sink_key = _make_search_key(sink_lock)

    for rpc, label in ((idx_rpc, "indexer"), (rich_rpc, "rich_indexer")):
        wait_until(
            lambda r=rpc: int(r.tx_pool_info()["pending"], 16) == PENDING_STRESS_COUNT
            and len(r.get_cells(src_key, "asc", "0xc8", None)["objects"])
            == PENDING_UNTOUCHED_COUNT,
            timeout=25.0,
            interval=0.05,
            desc=f"{label} hiding 100 pending dead_cells",
        )

    expected_ops = {
        (split_tx_hash, idx)
        for idx in range(
            PENDING_STRESS_COUNT, PENDING_STRESS_COUNT + PENDING_UNTOUCHED_COUNT
        )
    }
    for rpc, backend in ((idx_rpc, "indexer"), (rich_rpc, "rich_indexer")):
        _assert_sc09_backend_hidden(
            rpc,
            backend,
            (src_key, src_data_key, sink_key),
            expected_ops,
            expected_rem_cap,
        )

    IndexerAsserter(idx_rpc, backend="indexer").assert_inv_idx_05_dual_backend_parity(
        IndexerAsserter(rich_rpc, backend="rich_indexer"),
        IndexerQuerySpec(src_data_key, "asc", 200),
        check_transactions=False,
    )


def _seed_sc09_split_tx(
    idx_rpc: RPCClient,
    dev_ctx: DevGenesisContext,
    contract: DeployedContract,
    sc09_lock: Dict[str, str],
    per_cap: int,
) -> Tuple[str, Dict[str, Any]]:
    """Create 105 outputs locked by `sc09_lock` with `0x5c0901` data."""
    total_cells = PENDING_STRESS_COUNT + PENDING_UNTOUCHED_COUNT
    split_fee = 50_000
    rem_cap = contract.change_cell.capacity - (total_cells * per_cap) - split_fee
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[contract.change_cell],
            fee=split_fee,
            outputs=[OutputSpec(per_cap, sc09_lock, None, "0x5c0901")] * total_cells
            + [OutputSpec(rem_cap, contract.change_cell.lock)],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    split_hash, _, _ = _submit_and_commit(idx_rpc, split_tx)
    return split_hash, split_tx


# TEST-MAP: IDX-SC-09
@pytest.mark.l2_full
@pytest.mark.atomic_ids("IDX-SC-09")
def test_idx_sc_09_index_tx_pool_100_pending_txs_dead_cells_stress(
    indexer_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """IDX-SC-09: 100 pending txs hide 100 inputs via `dead_cells` SQL `NOT IN` cleanly."""
    indexer_node, rich_node, dev_ctx, contract = _launch_isolated_pair(
        indexer_custom_node_factory, "idx_sc09", index_tx_pool=True
    )
    idx_rpc, rich_rpc = indexer_node.getClient(), rich_node.getClient()
    sc09_lock = make_script(contract.type_hash, "type", "0x5c0901")
    sink_lock = make_script(contract.type_hash, "type", "0x5c09fe")
    split_hash, split_tx = _seed_sc09_split_tx(
        idx_rpc, dev_ctx, contract, sc09_lock, 150 * SHANNON_PER_CKB
    )
    _sync_pair_indexers(indexer_node, rich_node)
    _wait_pool_indexer_ready(indexer_node)
    _wait_pool_indexer_ready(rich_node)

    pending_hashes = _submit_100_pending_spends(
        (idx_rpc, rich_rpc), split_tx, sink_lock, contract.cell_dep
    )
    _assert_sc09_pending_overlay_state(
        (idx_rpc, rich_rpc),
        (sc09_lock, sink_lock),
        split_hash,
        PENDING_UNTOUCHED_COUNT * 150 * SHANNON_PER_CKB,
    )

    _commit_pool_batch(idx_rpc, pending_hashes, 10)
    _sync_pair_indexers(indexer_node, rich_node, timeout=35.0)

    for rpc, backend in ((idx_rpc, "indexer"), (rich_rpc, "rich_indexer")):
        asserter = IndexerAsserter(rpc, backend=backend)
        assert (
            len(
                asserter.collect_all_pages(
                    "get_cells",
                    IndexerQuerySpec(_make_search_key(sink_lock), "asc", 200, backend),
                )
            )
            == PENDING_STRESS_COUNT
        )
        assert (
            len(
                asserter.collect_all_pages(
                    "get_cells",
                    IndexerQuerySpec(_make_search_key(sc09_lock), "asc", 200, backend),
                )
            )
            == PENDING_UNTOUCHED_COUNT
        )
