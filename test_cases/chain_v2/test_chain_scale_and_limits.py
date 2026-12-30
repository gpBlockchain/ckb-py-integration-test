# pylint: disable=too-many-lines
"""Domain 1 (FG-CHAIN-04) 597KB full-block, 550KB gap-tx, deep CBMT & high-epoch scale suite.

Covers the exact 24 atomic test points assigned to `FG-CHAIN-04` (`1.B.4`) in
`docs/test-design/domains/chain.md` (L1: 20, L2: 4):
- `CBH-SC-01`..`06` (6, L1): empty blocks, 550KB gap blocks, near-1000-tx full block
  vs 597_001B, 1_500/1_501 proposals & 2 uncles, 550KB side-chain fork block,
  2 MiB request limit vs >5 MiB response Batch asymmetry.
- `CPD-SC-01`..`06` (6, L1): deep 10-level CBMT Merkle proofs, 512KB/550KB large
  witness proofs, 512KB/550KB `outputs_data` LiveCell (with `FIND-CH-09`),
  500+ outputs high `out_point.index` (with `FIND-CH-11`), 1_500-proposal +
  hundreds-tx economic state per-Shannon conservation, 2 MiB request boundary.
- `CES-SC-01`..`04` (4, 2 L1 + 2 L2): full-block/proposal alignment (`CES-SC-01`),
  64-halving high epoch `>= 65` (`CES-SC-02`, L2), `MAX_EPOCH_LENGTH=1800` &
  37-block median window (`CES-SC-03`, L2), 2 MiB Batch limit (`CES-SC-04`).
- `CMM-SC-01`..`08` (8, 6 L1 + 2 L2): 597_000B vs 597_001B (`submit_block` vs
  `process_block_without_verify`), 550KB gap tx `submit_block` + Reorg re-add,
  near-1000-tx template packing, 1_500/1_501 block/template/uncle proposals,
  `MAX_BLOCK_CYCLES=3.5B` contract (`CMM-SC-05`, L2), cellbase witness args &
  RFC0044 extension size boundaries, 2 MiB full-block multi-transport boundary,
  multi-epoch `generate_epochs` & large-span `truncate` (`CMM-SC-08`, L2).

All tests run against real CKB dev nodes with zero bare `time.sleep()`, zero
hardcoded local paths, and independent pure-Python crypto/math oracles.
"""

from copy import deepcopy
from dataclasses import dataclass, field
import json
from pathlib import Path
import socket
import struct
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest
from websocket import create_connection

from framework.chain_asserter import (
    ChainAsserter,
    ChainReconcileOptions,
    EconomicOracleInputs,
    HEADER_MOLECULE_BYTES,
    assert_block_filter_schema,
    assert_block_template_schema,
    assert_block_view_schema,
    assert_block_with_cycles_schema,
    assert_blockchain_info_schema,
    assert_consensus_schema,
    assert_deployments_info_schema,
    assert_epoch_view_schema,
    assert_header_view_schema,
    assert_live_cell_schema,
    assert_wire_h256,
    assert_wire_hex_bytes,
    assert_wire_hex_uint,
    calc_epoch_block_primary_reward,
    calc_epoch_block_secondary_issuance,
    unpack_dao_field,
    unpack_epoch_number_with_fraction,
)
from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.chain_builder import (
    DevGenesisContext,
    InputCell,
    OutputSpec,
    PureBlockBuildOptions,
    SHANNON_PER_CKB,
    SideChainBlockOptions,
    TxBuildParams,
    ZERO_H256,
    build_block_from_template_pure,
    build_side_chain_block,
    build_sized_tx,
    build_transfer_tx,
    calc_extra_hash,
    calc_header_hash,
    calc_proposals_hash,
    calc_script_hash,
    calc_tx_hash,
    calc_witness_hash,
    ckb_blake2b_hex,
    connect_nodes,
    decode_gcs_filter,
    disconnect_nodes,
    discover_dev_context,
    gcs_contains,
    generate_block_with_template_pure,
    make_output_cell_input,
    mine_block_pure,
    mine_empty_blocks,
    mine_tx_to_state,
    occupied_capacity,
    proposal_short_id,
    serialized_size_in_block,
    serialized_size_without_uncle_proposals,
    submit_block_without_verify,
    unpack_block,
    unpack_header_208b,
    wait_tx_pool_synced,
    wait_until,
)
from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    LightNodeOptions,
    assert_jsonrpc_error,
    assert_jsonrpc_result,
    find_free_port,
    light_dev_node,
)
from framework.rpc import RPCClient
from framework.test_node import CkbNode
from framework.tx_pool_asserter import MAX_BLOCK_BYTES, TX_SIZE_LIMIT
from framework.util import get_project_root
from test_cases.chain_v2.conftest import CustomNodeSpec

pytestmark = [pytest.mark.domain_chain]

MAX_BLOCK_PROPOSALS_LIMIT = 1_500
MAX_UNCLES_NUM = 2
MAX_EPOCH_LENGTH = 1_800
MAX_BLOCK_CYCLES_MAINNET = 3_500_000_000
GAP_TX_SIZE = 550_000
AXUM_AND_TCP_BODY_LIMIT = 2 * 1024 * 1024
RPC_CONFIGURED_BODY_LIMIT = 10 * 1024 * 1024
ALWAYS_SUCCESS_PATH = (
    Path(get_project_root()) / "source" / "contract" / "always_success"
)


# ---------------------------------------------------------------------------
# Minimal Calibrated RISC-V 64 ELF Builder (for L2 CMM-SC-05 3.5B Cycles)
# ---------------------------------------------------------------------------


def _encode_bne(rs1: int, rs2: int, offset: int) -> bytes:
    """Encode a RISC-V B-type `bne rs1, rs2, offset` instruction."""
    imm = offset & 0x1FFF
    b12 = (imm >> 12) & 1
    b10_5 = (imm >> 5) & 0x3F
    b4_1 = (imm >> 1) & 0xF
    b11 = (imm >> 11) & 1
    word = (
        (b12 << 31)
        | (b10_5 << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (1 << 12)
        | (b4_1 << 8)
        | (b11 << 7)
        | 0x63
    )
    return struct.pack("<I", word)


def _build_calibrated_load_burn_elf(iterations: int) -> bytes:
    """Build a 2-segment W^X RISC-V 64 ELF burning `~iterations * 98_800` cycles.

    Calls `SYS_LOAD_CELL_DATA` (2092) on `cell_deps[0]` (384 KiB chunk) in a
    counted loop so `~1.2B` cycles finishes in ~0.1s inside CKB VM.
    """
    hi20 = ((iterations + 0x800) >> 12) & 0xFFFFF
    lo12 = (iterations - (hi20 << 12)) & 0xFFF
    code = b"".join(
        (
            struct.pack("<I", (hi20 << 12) | (5 << 7) | 0x37),  # lui  t0, hi20
            struct.pack("<I", (lo12 << 20) | (5 << 15) | (5 << 7) | 0x13),  # addi t0
            struct.pack("<I", (0x20 << 12) | (8 << 7) | 0x37),  # lui  s0, 0x20
            struct.pack("<I", (8 << 20) | (8 << 15) | (8 << 7) | 0x13),  # s0=0x20008
            struct.pack("<I", (0x20 << 12) | (9 << 7) | 0x37),  # s1 = 0x20000
            struct.pack("<I", (0x60 << 12) | (18 << 7) | 0x37),  # s2 = 0x60000
            # loop (offset = 24): 11 instructions = 44 bytes
            struct.pack("<I", (18 << 20) | (9 << 15) | (3 << 12) | 0x23),  # sd s2,0(s1)
            struct.pack("<I", (8 << 15) | (10 << 7) | 0x13),  # mv   a0, s0
            struct.pack("<I", (9 << 15) | (11 << 7) | 0x13),  # mv   a1, s1
            struct.pack("<I", (12 << 7) | 0x13),  # li   a2, 0
            struct.pack("<I", (13 << 7) | 0x13),  # li   a3, 0
            struct.pack("<I", (3 << 20) | (14 << 7) | 0x13),  # li   a4, 3 (CELL_DEP)
            struct.pack("<I", (1 << 12) | (17 << 7) | 0x37),  # lui  a7, 1
            struct.pack(
                "<I", ((-2004 & 0xFFF) << 20) | (17 << 15) | (17 << 7) | 0x13
            ),  # addi a7, a7, -2004 (2092)
            struct.pack("<I", 0x00000073),  # ecall
            struct.pack("<I", 0xFFF28293),  # addi t0, t0, -1
            _encode_bne(5, 0, -40),  # bne  t0, zero, loop
            struct.pack("<I", 0x00000513),  # addi a0, zero, 0
            struct.pack("<I", 0x05D00893),  # addi a7, zero, 93 (exit)
            struct.pack("<I", 0x00000073),  # ecall
        )
    )
    ehdr_size, phdr_size = 64, 56
    code_off = ehdr_size + 2 * phdr_size
    vaddr_rx, vaddr_rw = 0x10000, 0x20000
    filesz = code_off + len(code)
    ehdr = struct.pack(
        "<16sHHIQQQIHHHHHH",
        b"\x7fELF\x02\x01\x01" + b"\x00" * 9,
        2,
        0xF3,
        1,
        vaddr_rx + code_off,
        ehdr_size,
        0,
        0,
        ehdr_size,
        phdr_size,
        2,
        0,
        0,
        0,
    )
    phdr_rx = struct.pack(
        "<IIQQQQQQ", 1, 5, 0, vaddr_rx, vaddr_rx, filesz, filesz, 0x1000
    )
    phdr_rw = struct.pack("<IIQQQQQQ", 1, 6, 0, vaddr_rw, vaddr_rw, 0, 0x70000, 0x1000)
    return ehdr + phdr_rx + phdr_rw + code


# ---------------------------------------------------------------------------
# Multi-Transport, Wait, Sizing & Batch Helpers (<= 5 args per function)
# ---------------------------------------------------------------------------


def _tcp_rpc_send_raw(
    port: int, payload: bytes, timeout: float = 20.0
) -> Optional[str]:
    """Send a newline-delimited JSON-RPC frame over TCP; return None on disconnect."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(payload + b"\n")
            chunks: List[bytes] = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
                if b"\n" in chunk:
                    break
            raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
            return raw or None
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
        return None


def _tcp_rpc_json(port: int, obj: Any, timeout: float = 20.0) -> Any:
    raw = _tcp_rpc_send_raw(port, json.dumps(obj).encode("utf-8"), timeout=timeout)
    assert raw is not None, "Expected TCP JSON-RPC response, got EOF/disconnect"
    return json.loads(raw)


def _ws_rpc_json(port: int, obj: Any, timeout: float = 20.0) -> Any:
    ws_conn = create_connection(f"ws://127.0.0.1:{port}", timeout=timeout)
    try:
        ws_conn.send(json.dumps(obj))
        return json.loads(ws_conn.recv())
    finally:
        ws_conn.close()


def _wait_block_filter_height(
    client: RPCClient, block_hash: str, timeout: float = 15.0
) -> Dict[str, Any]:
    """Wait until `get_block_filter(block_hash)` is built and return it."""
    box: Dict[str, Any] = {}

    def _ready() -> bool:
        res = client.get_block_filter(block_hash)
        if res is not None:
            box["flt"] = res
            return True
        return False

    wait_until(_ready, timeout=timeout, interval=0.05, desc=f"filter {block_hash[:12]}")
    return assert_block_filter_schema(box["flt"])


def _send_tx_batch(
    client: RPCClient, txs: Sequence[Dict[str, Any]], chunk_size: int = 100
) -> List[str]:
    """Submit a sequence of transactions via ordered HTTP JSON-RPC batches."""
    hashes: List[str] = []
    for start in range(0, len(txs), chunk_size):
        chunk = txs[start : start + chunk_size]
        batch = [
            {
                "id": start + idx + 1,
                "jsonrpc": "2.0",
                "method": "send_transaction",
                "params": [tx_item, "passthrough"],
            }
            for idx, tx_item in enumerate(chunk)
        ]
        http_resp = client.call_raw(batch, timeout=30)
        assert http_resp.status_code == 200, f"Batch HTTP {http_resp.status_code}"
        items = http_resp.json()
        assert isinstance(items, list) and len(items) == len(chunk)
        for item in items:
            hashes.append(assert_jsonrpc_result(item))
    return hashes


def _build_batch_of_target_size(
    templates: Sequence[Dict[str, Any]], target_bytes: int
) -> bytes:
    """Build a valid JSON-RPC Batch array cycling `templates` until >= `target_bytes`."""
    id_pad = "p" * 4_000
    sample = json.dumps({**templates[0], "id": f"{id_pad}_9999"}).encode("utf-8")
    count = max(len(templates) * 2, target_bytes // (len(sample) + 2) + 1)
    payload = [
        {**templates[idx % len(templates)], "id": f"{id_pad}_{idx + 1}"}
        for idx in range(count)
    ]
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    while len(encoded) < target_bytes:
        idx = len(payload)
        payload.append({**templates[idx % len(templates)], "id": f"{id_pad}_{idx + 1}"})
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return encoded


def _assert_oversized_http_and_tcp_rejected(
    client: RPCClient, tcp_port: int, payload: bytes, label: str
) -> None:
    """Assert payload > 2 MiB gets HTTP 413 & TCP disconnect, with server still alive."""
    assert len(payload) > AXUM_AND_TCP_BODY_LIMIT, f"{label}: payload <= 2 MiB"
    http_resp = client.call_raw(payload, timeout=25)
    assert http_resp.status_code == 413, (
        f"{label}: expected HTTP 413 Payload Too Large, "
        f"got {http_resp.status_code}: {http_resp.text[:200]!r}"
    )
    tcp_resp = _tcp_rpc_send_raw(tcp_port, payload, timeout=20)
    assert (
        tcp_resp is None
    ), f"{label}: expected TCP LinesCodec disconnect > 2 MiB, got {tcp_resp!r}"
    probe = _tcp_rpc_json(
        tcp_port,
        {"id": 999, "jsonrpc": "2.0", "method": "get_tip_block_number", "params": []},
    )
    assert_wire_hex_uint(assert_jsonrpc_result(probe), "tcp_probe.tip")


def _build_single_witness_sized_tx(
    src: InputCell,
    always_dep: Dict[str, Any],
    target_size_in_block: int,
    fee: int = 600_000,
) -> Dict[str, Any]:
    """Build an `always_success` tx padded by ONE giant witness to exact target bytes."""
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[src],
            fee=fee,
            cell_deps=[always_dep],
            witnesses=["0x"],
            sign=False,
        )
    )
    delta = target_size_in_block - serialized_size_in_block(tx_dict)
    assert delta >= 0, f"target {target_size_in_block} < base tx size"
    tx_dict["witnesses"][0] = "0x" + ("ab" * delta)
    actual = serialized_size_in_block(tx_dict)
    assert (
        actual == target_size_in_block
    ), f"witness tx {actual} != {target_size_in_block}"
    return tx_dict


def _submit_txs_bypassing_pool_pure(
    client: RPCClient,
    txs: Sequence[Dict[str, Any]],
    extra_proposals: Sequence[str] = (),
) -> str:
    """Propose `txs`, mine 1 gap block, and commit them via pure `submit_block`."""
    short_ids = list(
        dict.fromkeys(
            [*(proposal_short_id(calc_tx_hash(t)) for t in txs), *extra_proposals]
        )
    )
    mine_block_pure(
        client,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_proposals=short_ids,
        ),
    )
    mine_empty_blocks(client, 1)
    return mine_block_pure(
        client,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_transactions=list(txs),
        ),
        timeout=30.0,
    )


def _propose_and_assemble_single_tx_block(
    client: RPCClient, big_tx: Dict[str, Any]
) -> Tuple[Dict[str, Any], Dict[str, Any], str]:
    """Propose `big_tx`, mine 1 gap block, compute DAO, and assemble candidate block."""
    tx_hash = calc_tx_hash(big_tx)
    mine_block_pure(
        client,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_proposals=[proposal_short_id(tx_hash)],
        ),
    )
    mine_empty_blocks(client, 1)
    tpl = assert_block_template_schema(client.get_block_template())
    mod_tpl = {
        **deepcopy(tpl),
        "transactions": [
            {
                "data": big_tx,
                "hash": tx_hash,
                "cycles": "0x0",
                "depends": None,
                "required": False,
            }
        ],
    }
    mod_tpl["dao"] = assert_wire_h256(
        assert_jsonrpc_result(client.call_full("calculate_dao_field", [mod_tpl])),
        "exact_size_block.dao",
    )
    block = build_block_from_template_pure(
        mod_tpl,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_transactions=[big_tx],
        ),
    )
    return block, tpl, tx_hash


def _build_exact_size_block(
    client: RPCClient,
    src_cell: InputCell,
    always_dep: Dict[str, Any],
    target_block_bytes: int,
) -> Tuple[Dict[str, Any], Dict[str, Any], str]:
    """Build a proposed-window block with exact `serialized_size_without_uncle_proposals`."""
    tpl0 = assert_block_template_schema(client.get_block_template())
    empty_blk = build_block_from_template_pure(
        tpl0,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
        ),
    )
    tx_target = target_block_bytes - serialized_size_without_uncle_proposals(empty_blk)
    params = TxBuildParams(
        inputs=[src_cell], fee=700_000, cell_deps=[always_dep], sign=False
    )
    big_tx = build_sized_tx(
        params, target_size_in_block=tx_target, pad_via="outputs_data"
    )
    block, tpl, tx_hash = _propose_and_assemble_single_tx_block(client, big_tx)
    actual_bytes = serialized_size_without_uncle_proposals(block)
    if actual_bytes != target_block_bytes:
        delta = target_block_bytes - actual_bytes
        big_tx = build_sized_tx(
            params, target_size_in_block=tx_target + delta, pad_via="outputs_data"
        )
        block, tpl, tx_hash = _propose_and_assemble_single_tx_block(client, big_tx)
    final_size = serialized_size_without_uncle_proposals(block)
    assert (
        final_size == target_block_bytes
    ), f"Block size mismatch: {final_size} != {target_block_bytes}"
    return block, tpl, tx_hash


def _split_always_success_cells(
    client: RPCClient,
    dev_ctx: DevGenesisContext,
    rem_cell: InputCell,
    always_lock: Dict[str, str],
) -> List[InputCell]:
    """Split `rem_cell` into 30 funded `always_success` cells."""
    cell_count = 30
    per_cell = 2_000_000 * SHANNON_PER_CKB
    split_fee = 50_000
    outs = [OutputSpec(per_cell, always_lock) for _ in range(cell_count)]
    outs.append(
        OutputSpec(
            rem_cell.capacity - cell_count * per_cell - split_fee,
            dev_ctx.account1_cell.lock,
        )
    )
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[rem_cell],
            fee=split_fee,
            outputs=outs,
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    split_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [split_tx, "passthrough"])
    )
    mine_tx_to_state(client, split_hash, "committed")
    return [make_output_cell_input(split_tx, idx) for idx in range(cell_count)]


def _deploy_always_success(
    client: RPCClient, dev_ctx: DevGenesisContext
) -> Tuple[Dict[str, Any], Dict[str, str], List[InputCell]]:
    """Deploy `always_success` binary and split account1 into 30 funded cells."""
    as_bytes = ALWAYS_SUCCESS_PATH.read_bytes()
    secp_lock = dev_ctx.account1_cell.lock
    as_cap = occupied_capacity({"lock": secp_lock, "type": None}, as_bytes) + (
        100 * SHANNON_PER_CKB
    )
    deploy_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            fee=20_000,
            outputs=[
                OutputSpec(as_cap, secp_lock, data="0x" + as_bytes.hex()),
                OutputSpec(dev_ctx.account1_cell.capacity - as_cap - 20_000, secp_lock),
            ],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    deploy_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [deploy_tx, "passthrough"])
    )
    mine_tx_to_state(client, deploy_hash, "committed")
    always_dep = {
        "out_point": {"tx_hash": deploy_hash, "index": "0x0"},
        "dep_type": "code",
    }
    always_lock = {
        "code_hash": ckb_blake2b_hex(as_bytes),
        "hash_type": "data1",
        "args": "0x",
    }
    cells = _split_always_success_cells(
        client, dev_ctx, make_output_cell_input(deploy_tx, 1), always_lock
    )
    return always_dep, always_lock, cells


# ---------------------------------------------------------------------------
# Module-Scoped Shared L1 Scale Environment (`GoldenChainScaleFixture`)
# ---------------------------------------------------------------------------


@dataclass
class ChainScaleEnv:  # pylint: disable=too-many-instance-attributes
    """Shared lightweight L1 dev node with HTTP/WS/TCP & `always_success` cells."""

    node: CkbNode
    client: RPCClient
    asserter: ChainAsserter
    dev_ctx: DevGenesisContext
    tcp_port: int
    ws_port: int
    always_dep: Dict[str, Any]
    always_lock: Dict[str, str]
    as_cells: List[InputCell]
    large_block_hashes: List[str] = field(default_factory=list)

    def pop_as(self) -> InputCell:
        assert self.as_cells, "Exhausted pre-allocated always_success cells"
        return self.as_cells.pop(0)


@pytest.fixture(scope="module", name="scale_env")
def fixture_scale_env(request: pytest.FixtureRequest) -> Iterator[ChainScaleEnv]:
    """Module-scoped dev node with HTTP/WS/TCP, 10 MiB body config & `always_success`."""
    tcp_port = find_free_port()
    ws_port = find_free_port()
    while ws_port == tcp_port:
        ws_port = find_free_port()
    options = LightNodeOptions(
        name="chain_v2_scale_l1",
        premine_blocks=DEFAULT_PREMINE_BLOCKS,
        ckb_config_overrides={
            "ckb_tcp_listen_address": f"127.0.0.1:{tcp_port}",
            "ckb_ws_listen_address": f"127.0.0.1:{ws_port}",
            "ckb_rpc_max_request_body_size": str(RPC_CONFIGURED_BODY_LIMIT),
        },
        wait_indexer=True,
    )
    with light_dev_node(
        options=options,
        keep_logs_on_error=True,
        request=request,
    ) as node:
        client = node.getClient()
        dev_ctx = discover_dev_context(client)
        always_dep, always_lock, cells = _deploy_always_success(client, dev_ctx)
        yield ChainScaleEnv(
            node=node,
            client=client,
            asserter=ChainAsserter(client),
            dev_ctx=dev_ctx,
            tcp_port=tcp_port,
            ws_port=ws_port,
            always_dep=always_dep,
            always_lock=always_lock,
            as_cells=cells,
        )


# ---------------------------------------------------------------------------
# L1 Helper Routines
# ---------------------------------------------------------------------------


def _assert_block_4_combos_and_filter(
    env: ChainScaleEnv, blk_hash: str, expected_tx_count: int
) -> Dict[str, Any]:
    """Verify `(v0/v2 x with_cycles False/True)`, `INV-CHAIN-02/05`, and filter."""
    client = env.client
    blk_v2 = assert_block_view_schema(
        client.get_block(blk_hash, "0x2", False), blk_hash
    )
    blk_num_hex = blk_v2["header"]["number"]
    blk_num = int(blk_num_hex, 16)
    assert len(blk_v2["transactions"]) == expected_tx_count
    assert client.get_block_by_number(blk_num_hex, "0x2", False) == blk_v2

    blk_v0 = assert_wire_hex_bytes(
        client.get_block(blk_hash, "0x0", False), f"block[{blk_num}].v0"
    )
    assert client.get_block_by_number(blk_num_hex, "0x0", False) == "0x" + blk_v0.hex()
    assert unpack_block(blk_v0, include_hashes=True) == blk_v2

    env.asserter.assert_inv_chain_02_cycles_and_dao(blk_hash)
    _wait_block_filter_height(client, blk_hash)
    env.asserter.assert_inv_chain_04_filter_chain([blk_num], check_gcs_members=True)
    return blk_v2


def _assert_witness_proof_compact_and_tamper(
    env: ChainScaleEnv, blk_hash: str, tx_hash: str
) -> None:
    """Verify O(log N) witness proof size, offline CBMT rebuild & 1-bit tamper -32602."""
    _, tx_w_proof = env.asserter.assert_inv_chain_07_merkle_proofs(blk_hash, [tx_hash])
    proof_json_len = len(json.dumps(tx_w_proof))
    assert proof_json_len < 2_048, f"Witness proof bloated to {proof_json_len} bytes"
    assert tx_w_proof["witnesses_proof"][
        "lemmas"
    ], "Multi-tx block needs non-empty lemmas"

    tampered = deepcopy(tx_w_proof)
    orig_lemma = tampered["witnesses_proof"]["lemmas"][0]
    flipped_last = hex(int(orig_lemma[-1], 16) ^ 1)[2:]
    tampered["witnesses_proof"]["lemmas"][0] = orig_lemma[:-1] + flipped_last
    assert_jsonrpc_error(
        env.client.call_full("verify_transaction_and_witness_proof", [tampered]),
        -32602,
    )


def _assert_large_data_live_cell_and_dao(
    env: ChainScaleEnv, tx_dict: Dict[str, Any], tx_hash: str, expected_data_bytes: int
) -> None:
    """Verify >1 MiB `get_live_cell(True)` vs lightweight `False` and DAO occupancy."""
    client = env.client
    out_point = {"tx_hash": tx_hash, "index": "0x0"}
    raw_with = client.call_raw(
        {
            "id": 1,
            "jsonrpc": "2.0",
            "method": "get_live_cell",
            "params": [out_point, True, False],
        },
        timeout=20,
    )
    assert raw_with.status_code == 200
    assert len(raw_with.content) > 2 * expected_data_bytes
    live_with = assert_live_cell_schema(assert_jsonrpc_result(raw_with.json()))
    assert live_with["status"] == "live" and live_with["block_hash"] is not None
    assert live_with["cell"]["data"]["content"] == tx_dict["outputs_data"][0]
    raw_bytes = bytes.fromhex(tx_dict["outputs_data"][0][2:])
    assert len(raw_bytes) == expected_data_bytes
    assert live_with["cell"]["data"]["hash"] == ckb_blake2b_hex(raw_bytes)

    raw_no = client.call_raw(
        {
            "id": 2,
            "jsonrpc": "2.0",
            "method": "get_live_cell",
            "params": [out_point, False, False],
        },
        timeout=15,
    )
    assert raw_no.status_code == 200 and len(raw_no.content) < 1_024
    live_no = assert_live_cell_schema(assert_jsonrpc_result(raw_no.json()))
    assert live_no["status"] == "live" and live_no["cell"]["data"] is None
    assert live_no["block_hash"] == live_with["block_hash"]

    withdraw_hdr_hash = mine_empty_blocks(client, 1)[0]
    env.asserter.assert_inv_chain_09_dao_withdraw(out_point, withdraw_hdr_hash)


def _capture_ces_6_snapshot(client: RPCClient, blk_hash: str) -> Dict[str, Any]:
    """Capture all 6 CES RPC responses for zero-pollution before/after comparisons."""
    cur_ep = assert_epoch_view_schema(client.get_current_epoch())
    return {
        "current_epoch": cur_ep,
        "epoch_by_number": assert_epoch_view_schema(
            client.get_epoch_by_number(cur_ep["number"])
        ),
        "consensus": assert_consensus_schema(client.get_consensus()),
        "median_time": client.get_block_median_time(blk_hash),
        "blockchain_info": assert_blockchain_info_schema(client.get_blockchain_info()),
        "deployments_info": assert_deployments_info_schema(
            client.get_deployments_info()
        ),
    }


def _assert_oversize_597001_invisible_to_9_cbh(
    env: ChainScaleEnv, blk_597001: Dict[str, Any], tpl_work_id: str, inner_tx_hash: str
) -> None:
    """Reject 597_001B block and verify zero visibility across all 9 CBH RPCs."""
    client = env.client
    tip_before = client.get_tip_header("0x1")
    tip_num_before = client.get_tip_block_number()
    rej = client.call_full("submit_block", [tpl_work_id, blk_597001], timeout=25)
    assert_jsonrpc_error(rej, -3, "ExceededMaximumBlockBytes")
    assert client.get_tip_block_number() == tip_num_before
    assert client.get_tip_header("0x1") == tip_before
    next_hex = hex(tip_num_before + 1)
    assert client.get_block_hash(next_hex) is None
    assert client.get_block_by_number(next_hex, "0x2", False) is None
    assert client.get_header_by_number(next_hex, "0x1") is None
    rej_blk_hash = calc_header_hash(blk_597001["header"])
    assert client.get_block(rej_blk_hash, "0x2", False) is None
    assert client.get_header(rej_blk_hash, "0x1") is None
    assert client.get_fork_block(rej_blk_hash, "0x2") is None
    assert client.get_block_filter(rej_blk_hash) is None
    tx_resp = client.get_transaction(inner_tx_hash, "0x2", False)
    assert tx_resp["tx_status"]["status"] == "unknown"


def _split_batch_utxos(
    env: ChainScaleEnv, total_cells: int
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Commit a split tx yielding `total_cells` spendable cells + 7 read-only deps."""
    src = env.pop_as()
    per_cap = 1_000 * SHANNON_PER_CKB
    split_fee = 500_000
    outs = [OutputSpec(per_cap, env.always_lock) for _ in range(total_cells)]
    outs.append(
        OutputSpec(src.capacity - total_cells * per_cap - split_fee, env.always_lock)
    )
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[src],
            fee=split_fee,
            outputs=outs,
            cell_deps=[env.always_dep],
            sign=False,
        )
    )
    split_h = assert_jsonrpc_result(
        env.client.call_full("send_transaction", [split_tx, "passthrough"])
    )
    mine_tx_to_state(env.client, split_h, "committed")
    extra_deps = [
        {
            "out_point": {"tx_hash": split_h, "index": hex(total_cells - 1 - i)},
            "dep_type": "code",
        }
        for i in range(7)
    ]
    return split_tx, extra_deps


def _build_multi_in_out_txs(
    env: ChainScaleEnv, split_tx: Dict[str, Any], extra_deps: Sequence[Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], Dict[str, int], int]:
    """Build 10 multi-input (3-in) and 10 multi-output (4-out) varied-fee txs."""
    txs: List[Dict[str, Any]] = []
    fee_by_hash: Dict[str, int] = {}
    cursor = 0
    for idx in range(10):
        inps = [make_output_cell_input(split_tx, cursor + j) for j in range(3)]
        cursor += 3
        fee = 2_001 + idx * 7
        tx_item = build_transfer_tx(
            TxBuildParams(
                inputs=inps,
                fee=fee,
                outputs=[
                    OutputSpec(sum(i.capacity for i in inps) - fee, env.always_lock)
                ],
                cell_deps=[env.always_dep, *extra_deps[:4]],
                witnesses=["0x" + struct.pack("<I", idx).hex(), "0x", "0x"],
                sign=False,
            )
        )
        txs.append(tx_item)
        fee_by_hash[calc_tx_hash(tx_item)] = fee

    out_cap = 100 * SHANNON_PER_CKB
    for idx in range(10):
        inp = make_output_cell_input(split_tx, cursor)
        cursor += 1
        fee = 2_103 + idx * 9
        tx_item = build_transfer_tx(
            TxBuildParams(
                inputs=[inp],
                fee=fee,
                outputs=[
                    OutputSpec(out_cap, env.always_lock),
                    OutputSpec(out_cap, env.always_lock),
                    OutputSpec(out_cap, env.always_lock),
                    OutputSpec(inp.capacity - 3 * out_cap - fee, env.always_lock),
                ],
                cell_deps=[env.always_dep, *extra_deps[:2]],
                witnesses=["0x" + struct.pack("<I", 100 + idx).hex()],
                sign=False,
            )
        )
        txs.append(tx_item)
        fee_by_hash[calc_tx_hash(tx_item)] = fee
    return txs, fee_by_hash, cursor


def _build_varied_900_tx_batch(
    env: ChainScaleEnv,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Create ~1_200 varied-fee txs totaling >607KB (multi-in/multi-out/cell_deps)."""
    split_tx, extra_deps = _split_batch_utxos(env, total_cells=1_230)
    txs, fee_by_hash, cursor = _build_multi_in_out_txs(env, split_tx, extra_deps)
    for idx in range(1_180):
        inp = make_output_cell_input(split_tx, cursor + idx)
        fee = 1_501 + (idx % 23) * 137 + (idx % 5)
        tx_item = build_transfer_tx(
            TxBuildParams(
                inputs=[inp],
                fee=fee,
                outputs=[OutputSpec(inp.capacity - fee, env.always_lock)],
                cell_deps=[env.always_dep, *extra_deps],
                witnesses=["0x" + struct.pack("<I", 200 + idx).hex()],
                sign=False,
            )
        )
        txs.append(tx_item)
        fee_by_hash[calc_tx_hash(tx_item)] = fee
    total_bytes = sum(serialized_size_in_block(t) for t in txs)
    assert total_bytes > MAX_BLOCK_BYTES + 10_000, f"Batch too small: {total_bytes}"
    return txs, fee_by_hash


def _assert_full_block_sample_txs(
    client: RPCClient,
    full_hash: str,
    blk_txs: Sequence[Dict[str, Any]],
    blk_cycles: Sequence[str],
) -> None:
    """Spot-check continuous `tx_index` and `cycles` parity via a single JSON-RPC batch."""
    tx_count = len(blk_cycles)
    sample_indices = sorted(
        {0, 1, 2, 10, 100, 0x180, 0x300, tx_count // 2, tx_count - 1, tx_count}
    )
    batch = [
        {
            "id": idx + 1,
            "jsonrpc": "2.0",
            "method": "get_transaction",
            "params": [blk_txs[idx]["hash"], "0x2", False],
        }
        for idx in sample_indices
    ]
    for idx, item in zip(sample_indices, client.call_raw(batch, timeout=30).json()):
        tx_res = assert_jsonrpc_result(item)
        assert tx_res["tx_status"]["status"] == "committed"
        assert tx_res["tx_status"]["block_hash"] == full_hash
        assert int(tx_res["tx_status"]["tx_index"], 16) == idx
        assert tx_res["cycles"] == (None if idx == 0 else blk_cycles[idx - 1])


def _assert_full_block_transports_and_cycles(
    env: ChainScaleEnv, full_hash: str, tx_count: int
) -> Dict[str, Any]:
    """Verify full block over HTTP/WS/TCP, v0/v2 parity, tx_index & cycles."""
    client = env.client
    bwc_http = assert_block_with_cycles_schema(
        assert_jsonrpc_result(
            client.call_full("get_block", [full_hash, "0x2", True], timeout=30)
        )
    )
    req_v2 = {
        "id": 1,
        "jsonrpc": "2.0",
        "method": "get_block",
        "params": [full_hash, "0x2", True],
    }
    assert bwc_http == assert_jsonrpc_result(
        _ws_rpc_json(env.ws_port, req_v2, timeout=30)
    )
    assert bwc_http == assert_jsonrpc_result(
        _tcp_rpc_json(env.tcp_port, req_v2, timeout=30)
    )

    raw_v2_len = len(json.dumps(bwc_http["block"]))
    blk_v0_hex = assert_jsonrpc_result(
        client.call_full("get_block", [full_hash, "0x0", False], timeout=30)
    )
    assert len(blk_v0_hex) > 1_000_000
    assert raw_v2_len > 1_500_000, f"Expected JSON 2.5x+ expansion, got {raw_v2_len}"
    assert (
        unpack_block(
            assert_wire_hex_bytes(blk_v0_hex, "full_block.v0"), include_hashes=True
        )
        == bwc_http["block"]
    )

    blk_txs, blk_cycles = bwc_http["block"]["transactions"], bwc_http["cycles"]
    assert len(blk_txs) == tx_count + 1 and len(blk_cycles) == tx_count >= 0x300
    _assert_full_block_sample_txs(client, full_hash, blk_txs, blk_cycles)

    flt = _wait_block_filter_height(client, full_hash)
    blk_num = int(bwc_http["block"]["header"]["number"], 16)
    env.asserter.assert_inv_chain_04_filter_chain([blk_num], check_gcs_members=False)
    for idx in (0, 1, tx_count // 2, tx_count):
        for out in blk_txs[idx]["outputs"]:
            assert gcs_contains(flt["data"], calc_script_hash(out["lock"]))
    return bwc_http["block"]


def _assert_cbmt_subset_20(
    env: ChainScaleEnv, blk_hash: str, txs: Sequence[Dict[str, Any]]
) -> None:
    """Verify 20-tx unsorted subset CBMT proof & tx_hash vs witness_hash lex diff."""
    step = max(1, (len(txs) - 1) // 20)
    subset_indices = [1 + i * step for i in range(20)]
    subset_hashes = [txs[i]["hash"] for i in reversed(subset_indices)]
    tx_p20, tx_wp20 = env.asserter.assert_inv_chain_07_merkle_proofs(
        blk_hash, subset_hashes
    )
    assert set(tx_p20["proof"]["indices"]) == set(tx_wp20["witnesses_proof"]["indices"])
    tx_order = [
        txs[i]["hash"] for i in sorted(subset_indices, key=lambda k: txs[k]["hash"])
    ]
    wit_order = [
        txs[i]["hash"]
        for i in sorted(subset_indices, key=lambda k: calc_witness_hash(txs[k]))
    ]
    assert tx_order != wit_order, "Expected distinct tx_hash vs witness_hash sort order"
    assert tx_p20["proof"]["indices"] != tx_wp20["witnesses_proof"]["indices"]


def _assert_deep_cbmt_proofs(env: ChainScaleEnv, full_blk: Dict[str, Any]) -> None:
    """Verify CPD-SC-01: >=10-level CBMT single, 20-tx unsorted subset & all-N proof."""
    blk_hash = full_blk["header"]["hash"]
    txs = full_blk["transactions"]
    total = len(txs)
    tree_depth = (total - 1).bit_length()
    assert total >= 769 and tree_depth >= 10

    for pos in (0, total // 2, total - 1):
        tx_p, tx_wp = env.asserter.assert_inv_chain_07_merkle_proofs(
            blk_hash, [txs[pos]["hash"]]
        )
        assert len(tx_p["proof"]["lemmas"]) in (tree_depth - 1, tree_depth)
        assert len(tx_wp["witnesses_proof"]["lemmas"]) in (tree_depth - 1, tree_depth)
        assert int(tx_p["proof"]["indices"][0], 16) == total - 1 + pos

    _assert_cbmt_subset_20(env, blk_hash, txs)

    tx_p_all, tx_wp_all = env.asserter.assert_inv_chain_07_merkle_proofs(
        blk_hash, [tx["hash"] for tx in txs]
    )
    assert (
        len(tx_p_all["proof"]["indices"]) == total and not tx_p_all["proof"]["lemmas"]
    )
    assert (
        len(tx_wp_all["witnesses_proof"]["indices"]) == total
        and not tx_wp_all["witnesses_proof"]["lemmas"]
    )


def _build_block_econ_inputs(
    client: RPCClient,
    consensus: Dict[str, Any],
    blk_h: str,
    fee_pair: Tuple[Tuple[int, ...], Tuple[int, ...]],
) -> EconomicOracleInputs:
    """Build independent `EconomicOracleInputs` for `blk_h`."""
    blk = assert_block_view_schema(client.get_block(blk_h, "0x2", False), blk_h)
    blk_num = int(blk["header"]["number"], 16)
    ep_num = unpack_epoch_number_with_fraction(int(blk["header"]["epoch"], 16))[0]
    ep_view = assert_epoch_view_schema(client.get_epoch_by_number(hex(ep_num)))
    ep_len = int(ep_view["length"], 16)
    idx_in_ep = blk_num - int(ep_view["start_number"], 16)
    parent_hdr = assert_header_view_schema(
        client.get_header(blk["header"]["parent_hash"], "0x1")
    )
    return EconomicOracleInputs(
        block_number=blk_num,
        block_tx_fees=fee_pair[0],
        earliest_proposed_tx_fees=fee_pair[1],
        parent_dao=unpack_dao_field(parent_hdr["dao"]),
        epoch_primary_reward=calc_epoch_block_primary_reward(
            int(consensus["initial_primary_epoch_reward"], 16),
            int(consensus["primary_epoch_reward_halving_interval"], 16),
            (ep_num, ep_len, idx_in_ep),
        ),
        epoch_secondary_issuance=calc_epoch_block_secondary_issuance(
            int(consensus["secondary_epoch_reward"], 16), ep_len, idx_in_ep
        ),
        proposer_ratio=(
            int(consensus["proposer_reward_ratio"]["numer"], 16),
            int(consensus["proposer_reward_ratio"]["denom"], 16),
        ),
    )


def _assert_econ_state_for_full_block(
    env: ChainScaleEnv,
    proposal_hash: str,
    full_hash: str,
    committed_fees: Tuple[int, ...],
) -> None:
    """Verify CPD-SC-05: exact per-Shannon conservation on 1_500-prop & full block."""
    consensus = assert_consensus_schema(env.client.get_consensus())
    for blk_h, fee_pair in (
        (proposal_hash, ((), committed_fees)),
        (full_hash, (committed_fees, ())),
    ):
        econ_inp = _build_block_econ_inputs(env.client, consensus, blk_h, fee_pair)
        assert (
            env.asserter.assert_inv_chain_08_economic_state(blk_h, econ_inp) is not None
        )


# ---------------------------------------------------------------------------
# L1 Core Tests (20 Atomic Test Points)
# ---------------------------------------------------------------------------


# TEST-MAP: CBH-SC-01
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CBH-SC-01")
def test_empty_blocks_scale_lower_bound(scale_env: ChainScaleEnv) -> None:
    """Verify CBH-SC-01: cellbase-only empty blocks (no-output 1..11 & >=12 w/ output)."""
    client = scale_env.client
    # Fresh empty block at height >= 12 via generate_block
    fresh_empty_hash = assert_wire_h256(client.generate_block(), "generate_block")
    wait_tx_pool_synced(client)
    fresh_empty_num = int(
        assert_header_view_schema(client.get_header(fresh_empty_hash, "0x1"))["number"],
        16,
    )
    assert fresh_empty_num >= 12

    # Check height 1 (no cellbase output), height 11 (last no-output), height 12 & fresh
    for height in (1, 11, 12, fresh_empty_num):
        blk_hash = assert_wire_h256(client.get_block_hash(hex(height)), f"h[{height}]")
        blk_v2 = _assert_block_4_combos_and_filter(scale_env, blk_hash, 1)
        bwc = assert_block_with_cycles_schema(client.get_block(blk_hash, "0x2", True))
        assert bwc["cycles"] == []

        hdr_v0 = assert_wire_hex_bytes(
            client.get_header(blk_hash, "0x0"), f"hdr[{height}].v0"
        )
        assert len(hdr_v0) == HEADER_MOLECULE_BYTES
        assert client.get_header_by_number(hex(height), "0x0") == "0x" + hdr_v0.hex()
        assert unpack_header_208b(hdr_v0, include_hash=True) == blk_v2["header"]

        flt = _wait_block_filter_height(client, blk_hash)
        count, values = decode_gcs_filter(flt["data"])
        if height <= 11:
            assert blk_v2["transactions"][0]["outputs"] == []
            assert count == 0 and not values
        else:
            assert len(blk_v2["transactions"][0]["outputs"]) == 1
            assert count >= 1

    tip_v0 = assert_wire_hex_bytes(client.get_tip_header("0x0"), "tip_header.v0")
    assert len(tip_v0) == HEADER_MOLECULE_BYTES


def _verify_512kb_pool_and_committed_data(scale_env: ChainScaleEnv) -> None:
    """Verify exact 512_000B `outputs_data` tx in-pool (`FIND-CH-09`) & committed."""
    client = scale_env.client
    tx_512_data = build_sized_tx(
        TxBuildParams(
            inputs=[scale_env.pop_as()],
            fee=600_000,
            cell_deps=[scale_env.always_dep],
            sign=False,
        ),
        target_size_in_block=TX_SIZE_LIMIT,
        pad_via="outputs_data",
    )
    h_512_data = assert_jsonrpc_result(
        client.call_full("send_transaction", [tx_512_data, "passthrough"])
    )
    op_512_data = {"tx_hash": h_512_data, "index": "0x0"}
    data_512_len = len(bytes.fromhex(tx_512_data["outputs_data"][0][2:]))
    assert data_512_len > 500_000

    scale_env.asserter.assert_inv_chain_06_live_cell(
        op_512_data, expect_live=True, include_tx_pool=True, expected_in_pool=True
    )
    pool_no_data_raw = client.call_raw(
        {
            "id": 10,
            "jsonrpc": "2.0",
            "method": "get_live_cell",
            "params": [op_512_data, False, True],
        },
        timeout=20,
    )
    assert (
        pool_no_data_raw.status_code == 200
        and len(pool_no_data_raw.content) > 1_000_000
    )
    mine_tx_to_state(client, h_512_data, "committed")
    _assert_large_data_live_cell_and_dao(
        scale_env, tx_512_data, h_512_data, data_512_len
    )


def _verify_512kb_witness_in_multi_tx_block(scale_env: ChainScaleEnv) -> None:
    """Verify exact 512_000B single-large-witness tx proof inside a multi-tx block."""
    client = scale_env.client
    tx_512_wit = _build_single_witness_sized_tx(
        scale_env.pop_as(), scale_env.always_dep, TX_SIZE_LIMIT
    )
    h_512_wit = assert_jsonrpc_result(
        client.call_full("send_transaction", [tx_512_wit, "passthrough"])
    )
    for _ in range(3):
        aux = build_transfer_tx(
            TxBuildParams(
                inputs=[scale_env.pop_as()],
                fee=5_000,
                cell_deps=[scale_env.always_dep],
                sign=False,
            )
        )
        assert_jsonrpc_result(
            client.call_full("send_transaction", [aux, "passthrough"])
        )
    commit_512_wit = mine_tx_to_state(client, h_512_wit, "committed")
    _assert_witness_proof_compact_and_tamper(
        scale_env, commit_512_wit["tx_status"]["block_hash"], h_512_wit
    )


# TEST-MAP: CBH-SC-02
# TEST-MAP: CPD-SC-02
# TEST-MAP: CPD-SC-03
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-CH-09")
@pytest.mark.atomic_ids("CBH-SC-02", "CPD-SC-02", "CPD-SC-03")
def test_512kb_and_550kb_witness_and_data_live_cells_and_proofs(
    scale_env: ChainScaleEnv,
) -> None:
    """Verify CBH-SC-02, CPD-SC-02, CPD-SC-03 across 512KB pool & 550KB gap blocks."""
    client = scale_env.client
    _verify_512kb_pool_and_committed_data(scale_env)
    _verify_512kb_witness_in_multi_tx_block(scale_env)

    # Part C: ~550KB outputs_data consensus-gap block (CBH-SC-02 + CPD-SC-03)
    tx_550_data = build_sized_tx(
        TxBuildParams(
            inputs=[scale_env.pop_as()],
            fee=600_000,
            cell_deps=[scale_env.always_dep],
            sign=False,
        ),
        target_size_in_block=GAP_TX_SIZE,
        pad_via="outputs_data",
    )
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_550_data, "passthrough"]), -1110
    )
    blk_550_data = _submit_txs_bypassing_pool_pure(client, [tx_550_data])
    scale_env.large_block_hashes.append(blk_550_data)
    _assert_block_4_combos_and_filter(scale_env, blk_550_data, 2)
    _assert_large_data_live_cell_and_dao(
        scale_env,
        tx_550_data,
        calc_tx_hash(tx_550_data),
        len(bytes.fromhex(tx_550_data["outputs_data"][0][2:])),
    )

    # Part D: ~550KB single-large-witness gap block (CBH-SC-02 + CPD-SC-02)
    tx_550_wit = _build_single_witness_sized_tx(
        scale_env.pop_as(), scale_env.always_dep, GAP_TX_SIZE
    )
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_550_wit, "passthrough"]), -1110
    )
    blk_550_wit = _submit_txs_bypassing_pool_pure(client, [tx_550_wit])
    scale_env.large_block_hashes.append(blk_550_wit)
    _assert_block_4_combos_and_filter(scale_env, blk_550_wit, 2)
    _assert_witness_proof_compact_and_tamper(
        scale_env, blk_550_wit, calc_tx_hash(tx_550_wit)
    )


# TEST-MAP: CBH-SC-05
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CBH-SC-05")
def test_550kb_side_chain_fork_block(scale_env: ChainScaleEnv) -> None:
    """Verify CBH-SC-05: ~550KB non-canonical side-chain block via `get_fork_block`."""
    client = scale_env.client
    tx_fork = build_sized_tx(
        TxBuildParams(
            inputs=[scale_env.pop_as()],
            fee=600_000,
            cell_deps=[scale_env.always_dep],
            sign=False,
        ),
        target_size_in_block=GAP_TX_SIZE,
        pad_via="outputs_data",
    )
    tx_fork_hash = calc_tx_hash(tx_fork)
    mine_block_pure(
        client,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_proposals=[proposal_short_id(tx_fork_hash)],
        ),
    )
    # Mine 2 empty blocks: gap block + canonical child at height H
    mine_empty_blocks(client, 2)
    tip_num = client.get_tip_block_number()
    parent_hash = assert_wire_h256(client.get_block_hash(hex(tip_num - 1)), "parent")

    fork_blk = build_side_chain_block(
        client,
        parent_hash,
        SideChainBlockOptions(
            nonce="0x550f04c",
            extra_transactions=[tx_fork],
            recalc_dao=True,
        ),
    )
    assert (
        GAP_TX_SIZE
        < serialized_size_without_uncle_proposals(fork_blk)
        <= MAX_BLOCK_BYTES
    )
    fork_hash = assert_wire_h256(
        assert_jsonrpc_result(client.call_full("submit_block", ["0x0", fork_blk])),
        "fork_hash",
    )
    assert client.get_tip_block_number() == tip_num
    assert client.get_block(fork_hash, "0x2", False) is None
    fork_v0_hex = assert_jsonrpc_result(
        client.call_full("get_fork_block", [fork_hash, "0x0"], timeout=25)
    )
    assert len(fork_v0_hex) > 1_100_000
    scale_env.asserter.assert_inv_chain_03_fork_isolation(fork_hash, [tx_fork_hash])


def _verify_isolated_no_verify_597001(
    chain_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """Verify exact 597_001B block succeeds via `process_block_without_verify`."""
    iso_node = chain_custom_node_factory(
        CustomNodeSpec(
            name="chain_v2_cmm_sc01_noverify",
            premine_blocks=2,
            wait_indexer=False,
        )
    )
    iso_client = iso_node.getClient()
    iso_dep, _, iso_cells = _deploy_always_success(
        iso_client, discover_dev_context(iso_client)
    )
    iso_blk, _, _ = _build_exact_size_block(
        iso_client, iso_cells[0], iso_dep, MAX_BLOCK_BYTES + 1
    )
    nv_hash = assert_wire_h256(
        submit_block_without_verify(iso_client, iso_blk, broadcast=False),
        "no_verify_597001_hash",
    )
    bwc = assert_block_with_cycles_schema(iso_client.get_block(nv_hash, "0x2", True))
    assert bwc["cycles"] is None


# TEST-MAP: CMM-SC-01
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CMM-SC-01")
def test_597000_vs_597001_block_bytes_boundary(
    scale_env: ChainScaleEnv,
    chain_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """Verify CMM-SC-01: exact 597_000B passes, 597_001B fails -3 vs no-verify bypass."""
    client = scale_env.client

    blk_597000, tpl_ok, _ = _build_exact_size_block(
        client, scale_env.pop_as(), scale_env.always_dep, MAX_BLOCK_BYTES
    )
    ok_hash = assert_wire_h256(
        assert_jsonrpc_result(
            client.call_full(
                "submit_block", [tpl_ok["work_id"], blk_597000], timeout=25
            )
        ),
        "597000_hash",
    )
    wait_tx_pool_synced(client)
    scale_env.large_block_hashes.append(ok_hash)
    scale_env.asserter.assert_inv_chain_02_cycles_and_dao(ok_hash)

    blk_597001, tpl_bad, inner_tx_h = _build_exact_size_block(
        client, scale_env.pop_as(), scale_env.always_dep, MAX_BLOCK_BYTES + 1
    )
    _assert_oversize_597001_invisible_to_9_cbh(
        scale_env, blk_597001, tpl_bad["work_id"], inner_tx_h
    )
    _verify_isolated_no_verify_597001(chain_custom_node_factory)


def _verify_1510_outputs_and_dao_index(scale_env: ChainScaleEnv) -> Dict[str, Any]:
    """Commit 1_510-output tx and verify CPD-SC-04 & FIND-CH-11 high-index boundaries."""
    client = scale_env.client
    out_count = 1_510
    src = scale_env.pop_as()
    outs = [
        OutputSpec(200 * SHANNON_PER_CKB, scale_env.always_lock)
        for _ in range(out_count - 1)
    ]
    outs.append(
        OutputSpec(
            src.capacity - (out_count - 1) * 200 * SHANNON_PER_CKB - 500_000,
            scale_env.always_lock,
        )
    )
    many_out_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[src],
            fee=500_000,
            outputs=outs,
            cell_deps=[scale_env.always_dep],
            sign=False,
        )
    )
    many_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [many_out_tx, "passthrough"])
    )
    mine_tx_to_state(client, many_hash, "committed")

    probe_w_hash = assert_jsonrpc_result(
        client.call_full(
            "send_transaction",
            [
                build_transfer_tx(
                    TxBuildParams(
                        inputs=[scale_env.pop_as()],
                        fee=5_000,
                        cell_deps=[scale_env.always_dep],
                        sign=False,
                    )
                ),
                "passthrough",
            ],
        )
    )
    w_hdr_hash = mine_tx_to_state(client, probe_w_hash, "committed")["tx_status"][
        "block_hash"
    ]

    for idx in (0, 0x100, out_count - 1):
        out_point = {"tx_hash": many_hash, "index": hex(idx)}
        scale_env.asserter.assert_inv_chain_06_live_cell(out_point, expect_live=True)
        scale_env.asserter.assert_inv_chain_09_dao_withdraw(out_point, w_hdr_hash)
    oob_op = {"tx_hash": many_hash, "index": hex(out_count)}
    scale_env.asserter.assert_inv_chain_06_live_cell(oob_op, expect_live=False)
    assert_jsonrpc_error(
        client.call_full("calculate_dao_maximum_withdraw", [oob_op, w_hdr_hash]), -32602
    )
    # FIND-CH-11: WithdrawingOutPoint ignores deposit out_point.index even out-of-bounds
    w_op_valid = {"tx_hash": probe_w_hash, "index": "0x0"}
    val_oob_dep = assert_wire_hex_uint(
        assert_jsonrpc_result(
            client.call_full("calculate_dao_maximum_withdraw", [oob_op, w_op_valid])
        ),
        "dao_oob_deposit_withdrawing_outpoint",
    )
    assert val_oob_dep == scale_env.asserter.assert_inv_chain_09_dao_withdraw(
        {"tx_hash": many_hash, "index": "0x0"}, w_op_valid
    )
    return many_out_tx


def _verify_template_caps_1500_proposals(
    scale_env: ChainScaleEnv, many_out_tx: Dict[str, Any]
) -> None:
    """Verify CMM-SC-04(b): >1_500 pending txs in pool -> template capped at 1_500."""
    client = scale_env.client
    pending_txs = [
        build_transfer_tx(
            TxBuildParams(
                inputs=[make_output_cell_input(many_out_tx, idx)],
                fee=1_000,
                cell_deps=[scale_env.always_dep],
                sign=False,
            )
        )
        for idx in range(1_505)
    ]
    _send_tx_batch(client, pending_txs, chunk_size=150)
    wait_until(
        lambda: int(
            assert_jsonrpc_result(client.call_full("tx_pool_info", []))["pending"], 16
        )
        >= 1_505,
        timeout=20.0,
        desc="1505 pending txs in pool",
    )
    wait_until(
        lambda: len(
            assert_jsonrpc_result(client.call_full("get_block_template", []))[
                "proposals"
            ]
        )
        == MAX_BLOCK_PROPOSALS_LIMIT,
        timeout=15.0,
        desc="block template capped at 1500 proposals",
    )
    client.clear_tx_pool()
    wait_until(
        lambda: int(
            assert_jsonrpc_result(client.call_full("tx_pool_info", []))["pending"], 16
        )
        == 0,
        timeout=10.0,
        desc="tx_pool cleared",
    )


def _verify_1500_1501_block_and_uncle_proposals(scale_env: ChainScaleEnv) -> None:
    """Verify CBH-SC-04 & CMM-SC-04(a)(c): 1_500/1_501 block & uncle proposals."""
    client = scale_env.client
    tip_num = client.get_tip_block_number()
    parent_hash = assert_wire_h256(client.get_block_hash(hex(tip_num - 1)), "parent_h")
    uncles = [
        build_side_chain_block(
            client,
            parent_hash,
            SideChainBlockOptions(nonce=nonce, extra_proposals=[prop]),
        )
        for nonce, prop in (
            ("0xc1e0001", "0x" + "11" * 10),
            ("0xc1e0002", "0x" + "22" * 10),
        )
    ]
    exact_1500 = [f"0xaa{i:018x}" for i in range(MAX_BLOCK_PROPOSALS_LIMIT)]
    over_1501 = [*exact_1500, "0xbb000000000000000001"]
    tpl = assert_block_template_schema(client.get_block_template())

    blk_1501 = build_block_from_template_pure(
        tpl,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_proposals=over_1501,
        ),
    )
    assert_jsonrpc_error(
        client.call_full("submit_block", [tpl["work_id"], blk_1501]),
        -3,
        "ExceededMaximumProposalsLimit",
    )
    blk_1501_hash = calc_header_hash(blk_1501["header"])
    assert client.get_tip_block_number() == tip_num
    assert client.get_block(blk_1501_hash, "0x2", False) is None
    assert client.get_fork_block(blk_1501_hash, "0x2") is None

    # Uncle w/ 1_501 proposals fails submit_block (-3) & process_block_without_verify (None)
    blk_bad_uncle = build_block_from_template_pure(
        tpl,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_uncles=[
                build_side_chain_block(
                    client,
                    parent_hash,
                    SideChainBlockOptions(nonce="0xc1e0bad", extra_proposals=over_1501),
                )
            ],
        ),
    )
    assert_jsonrpc_error(
        client.call_full("submit_block", [tpl["work_id"], blk_bad_uncle]),
        -3,
        "ExceededMaximumProposalsLimit",
    )
    assert submit_block_without_verify(client, blk_bad_uncle, broadcast=False) is None
    assert client.get_tip_block_number() == tip_num

    blk_1500 = build_block_from_template_pure(
        tpl,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_proposals=exact_1500,
            extra_uncles=uncles,
        ),
    )
    ok_hash = assert_wire_h256(
        assert_jsonrpc_result(
            client.call_full("submit_block", [tpl["work_id"], blk_1500])
        ),
        "1500_proposals_uncles_hash",
    )
    wait_tx_pool_synced(client)
    blk_v2 = _assert_block_4_combos_and_filter(scale_env, ok_hash, 1)
    assert len(blk_v2["proposals"]) == MAX_BLOCK_PROPOSALS_LIMIT
    assert len(blk_v2["uncles"]) == MAX_UNCLES_NUM
    assert blk_v2["header"]["proposals_hash"] == calc_proposals_hash(
        blk_v2["proposals"]
    )
    assert blk_v2["header"]["extra_hash"] == calc_extra_hash(
        blk_v2["uncles"], blk_v2.get("extension")
    )


# TEST-MAP: CPD-SC-04
# TEST-MAP: CBH-SC-04
# TEST-MAP: CMM-SC-04
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-CH-11")
@pytest.mark.atomic_ids("CPD-SC-04", "CBH-SC-04", "CMM-SC-04")
def test_multi_output_high_index_and_1500_proposals_uncles(
    scale_env: ChainScaleEnv,
) -> None:
    """Verify CPD-SC-04 (1_510 outputs), CMM-SC-04 (1500/1501 & uncle) & CBH-SC-04."""
    many_out_tx = _verify_1510_outputs_and_dao_index(scale_env)
    _verify_template_caps_1500_proposals(scale_env, many_out_tx)
    _verify_1500_1501_block_and_uncle_proposals(scale_env)


def _propose_and_commit_template_full_block(
    scale_env: ChainScaleEnv, tx_hashes: Sequence[str]
) -> Tuple[str, str, int]:
    """Propose `tx_hashes` in a 1_500-proposal block, then commit template full block."""
    client = scale_env.client
    short_ids = [proposal_short_id(h) for h in tx_hashes]
    exact_1500 = short_ids + [
        f"0xcc{i:018x}" for i in range(MAX_BLOCK_PROPOSALS_LIMIT - len(short_ids))
    ]
    assert len(exact_1500) == MAX_BLOCK_PROPOSALS_LIMIT
    proposal_hash = mine_block_pure(
        client,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_proposals=exact_1500,
        ),
    )
    mine_empty_blocks(client, 1)
    wait_until(
        lambda: len(
            assert_jsonrpc_result(client.call_full("get_block_template", []))[
                "transactions"
            ]
        )
        >= 768,
        timeout=20.0,
        desc="template packed >= 768 proposed txs",
    )
    full_tpl = assert_block_template_schema(client.get_block_template())
    full_blk_req = build_block_from_template_pure(
        full_tpl,
        PureBlockBuildOptions(
            include_transactions=True,
            include_proposals=False,
            include_uncles=False,
        ),
    )
    packed_bytes = serialized_size_without_uncle_proposals(full_blk_req)
    assert (
        580_000 <= packed_bytes <= MAX_BLOCK_BYTES
    ), f"Template block size {packed_bytes} not close to {MAX_BLOCK_BYTES}"
    full_hash = assert_wire_h256(
        assert_jsonrpc_result(
            client.call_full(
                "submit_block", [full_tpl["work_id"], full_blk_req], timeout=30
            )
        ),
        "full_900tx_block_hash",
    )
    wait_tx_pool_synced(client, timeout=30.0)
    return proposal_hash, full_hash, len(full_tpl["transactions"])


def _verify_ces_sc01_zero_pollution(scale_env: ChainScaleEnv) -> None:
    """Verify CES-SC-01: all 6 CES RPCs healthy & unchanged after oversize rejections."""
    client = scale_env.client
    snap = scale_env.asserter.capture()
    scale_env.asserter.assert_all(
        snap,
        ChainReconcileOptions(
            check_filter_chain=False,
            check_molecule_v0=True,
            check_epoch_linear=True,
            check_median_window=True,
        ),
    )
    assert int(snap.consensus["max_block_bytes"], 16) == MAX_BLOCK_BYTES
    assert (
        int(snap.consensus["max_block_proposals_limit"], 16)
        == MAX_BLOCK_PROPOSALS_LIMIT
    )

    blk_597001, tpl_over, tx_over_h = _build_exact_size_block(
        client, scale_env.pop_as(), scale_env.always_dep, MAX_BLOCK_BYTES + 1
    )
    tip_h = client.get_tip_header("0x1")["hash"]
    ces_before = _capture_ces_6_snapshot(client, tip_h)
    _assert_oversize_597001_invisible_to_9_cbh(
        scale_env, blk_597001, tpl_over["work_id"], tx_over_h
    )
    blk_1501 = build_block_from_template_pure(
        tpl_over,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_proposals=[
                f"0xdd{i:018x}" for i in range(MAX_BLOCK_PROPOSALS_LIMIT + 1)
            ],
        ),
    )
    assert_jsonrpc_error(
        client.call_full("submit_block", [tpl_over["work_id"], blk_1501]),
        -3,
        "ExceededMaximumProposalsLimit",
    )
    assert (
        _capture_ces_6_snapshot(client, client.get_tip_header("0x1")["hash"])
        == ces_before
    )


# TEST-MAP: CBH-SC-03
# TEST-MAP: CPD-SC-01
# TEST-MAP: CPD-SC-05
# TEST-MAP: CES-SC-01
# TEST-MAP: CMM-SC-03
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CBH-SC-03", "CPD-SC-01", "CPD-SC-05", "CES-SC-01", "CMM-SC-03")
def test_near_thousand_tx_full_block_merkle_economic_and_ces_alignment(
    scale_env: ChainScaleEnv,
) -> None:
    """Verify CBH-SC-03, CPD-SC-01, CPD-SC-05, CES-SC-01 & CMM-SC-03 on ~1000-tx block."""
    client = scale_env.client
    client.clear_tx_pool()
    txs, fee_by_hash = _build_varied_900_tx_batch(scale_env)
    tx_hashes = _send_tx_batch(client, txs, chunk_size=100)
    assert len(tx_hashes) == len(txs)

    proposal_hash, full_hash, packed_count = _propose_and_commit_template_full_block(
        scale_env, tx_hashes
    )
    scale_env.large_block_hashes.append(full_hash)

    full_blk = _assert_full_block_transports_and_cycles(
        scale_env, full_hash, packed_count
    )
    _assert_deep_cbmt_proofs(scale_env, full_blk)

    client.clear_tx_pool()
    delay = int(client.get_consensus()["tx_proposal_window"]["farthest"], 16) + 1
    mine_empty_blocks(client, delay)
    committed_fees = tuple(
        fee_by_hash[tx["hash"]] for tx in full_blk["transactions"][1:]
    )
    _assert_econ_state_for_full_block(
        scale_env, proposal_hash, full_hash, committed_fees
    )
    _verify_ces_sc01_zero_pollution(scale_env)


def _verify_cellbase_witness_args_limit(client: RPCClient, tpl: Dict[str, Any]) -> None:
    """Verify CMM-SC-06(a): `CellbaseWitness.lock.args` 596_182B vs 596_183B limit."""
    over_lock = {
        "code_hash": ZERO_H256,
        "hash_type": "data",
        "args": "0x" + ("00" * 596_183),
    }
    blk_over_args = build_block_from_template_pure(
        tpl,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            cellbase_lock=over_lock,
            cellbase_witness_message=b"",
            keep_template_extension=False,
        ),
    )
    assert_jsonrpc_error(
        client.call_full("submit_block", [tpl["work_id"], blk_over_args], timeout=25),
        -3,
        "InvalidWitnessLock",
    )
    ok_lock = {
        "code_hash": ZERO_H256,
        "hash_type": "data",
        "args": "0x" + ("00" * 596_182),
    }
    blk_ok_args = build_block_from_template_pure(
        tpl,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            cellbase_lock=ok_lock,
            cellbase_witness_message=b"",
        ),
    )
    assert serialized_size_without_uncle_proposals(blk_ok_args) <= MAX_BLOCK_BYTES
    ok_args_hash = assert_wire_h256(
        assert_jsonrpc_result(
            client.call_full("submit_block", [tpl["work_id"], blk_ok_args], timeout=25)
        ),
        "ok_cellbase_args_hash",
    )
    wait_tx_pool_synced(client)
    assert client.get_block(ok_args_hash, "0x2", False) is not None


def _verify_rfc0044_extension_boundaries(client: RPCClient) -> None:
    """Verify CMM-SC-06(b): RFC0044 extension 0B/31B/97B rejected vs 32B/96B accepted."""
    tpl2 = assert_block_template_schema(client.get_block_template())
    mmr_root_hex = tpl2["extension"]
    assert isinstance(mmr_root_hex, str) and len(bytes.fromhex(mmr_root_hex[2:])) == 32

    for bad_ext, err_substr in (
        ("0x", "EmptyBlockExtension"),
        ("0x" + mmr_root_hex[2:64], "UnknownFields"),
        (mmr_root_hex + ("ab" * 65), "ExceededMaximumBlockExtensionBytes"),
    ):
        blk_bad = build_block_from_template_pure(
            tpl2,
            PureBlockBuildOptions(
                include_transactions=False,
                include_proposals=False,
                include_uncles=False,
                extension=bad_ext,
            ),
        )
        resp = client.call_full("submit_block", [tpl2["work_id"], blk_bad])
        assert_jsonrpc_error(resp, -3)
        err_msg = resp["error"]["message"]
        assert (
            err_substr in err_msg or "BlockExtension" in err_msg
        ), f"Unexpected extension error for len={len(bad_ext)//2 - 1}: {err_msg!r}"

    for ext_suffix in ("ab" * 64, ""):
        tpl_cur = assert_block_template_schema(client.get_block_template())
        ext_val = tpl_cur["extension"] + ext_suffix
        blk_ext = build_block_from_template_pure(
            tpl_cur,
            PureBlockBuildOptions(
                include_transactions=False,
                include_proposals=False,
                include_uncles=False,
                extension=ext_val,
            ),
        )
        blk_h = assert_wire_h256(
            assert_jsonrpc_result(
                client.call_full("submit_block", [tpl_cur["work_id"], blk_ext])
            ),
            f"ext_{len(ext_val)//2 - 1}_hash",
        )
        wait_tx_pool_synced(client)
        assert client.get_block(blk_h, "0x2", False)["extension"] == ext_val


# TEST-MAP: CMM-SC-06
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CMM-SC-06")
def test_cellbase_witness_args_and_extension_boundaries(
    scale_env: ChainScaleEnv,
) -> None:
    """Verify CMM-SC-06: cellbase witness lock args limit & RFC0044 extension 0/31/32/96/97B."""
    client = scale_env.client
    client.clear_tx_pool()
    wait_until(
        lambda: len(client.get_block_template()["transactions"]) == 0,
        timeout=10.0,
        desc="empty block template before cellbase args check",
    )
    tpl = assert_block_template_schema(client.get_block_template())
    assert (
        isinstance(tpl["extension"], str)
        and len(bytes.fromhex(tpl["extension"][2:])) == 32
    )
    _verify_cellbase_witness_args_limit(client, tpl)
    _verify_rfc0044_extension_boundaries(client)


def _verify_5mib_full_blocks_batch(scale_env: ChainScaleEnv) -> None:
    """Verify CBH-SC-06(c): <1KB Batch fetching full blocks yields >5 MiB HTTP response."""
    assert len(scale_env.large_block_hashes) >= 4
    big_batch = [
        {
            "id": idx + 1,
            "jsonrpc": "2.0",
            "method": "get_block",
            "params": [blk_h, "0x2", True],
        }
        for idx, blk_h in enumerate(
            [*scale_env.large_block_hashes[:4], scale_env.large_block_hashes[3]]
        )
    ]
    req_bytes = json.dumps(big_batch).encode("utf-8")
    assert len(req_bytes) < 1_024
    resp_5mb = scale_env.client.call_raw(req_bytes, timeout=30)
    assert resp_5mb.status_code == 200
    assert (
        len(resp_5mb.content) > 5 * 1024 * 1024
    ), f"Expected >5 MiB HTTP response, got {len(resp_5mb.content)} bytes"
    resp_items = resp_5mb.json()
    assert isinstance(resp_items, list) and len(resp_items) == 5
    for item in resp_items:
        assert_block_with_cycles_schema(assert_jsonrpc_result(item))


def _verify_cpd_and_ces_2mib_limits(scale_env: ChainScaleEnv, tip_hash: str) -> None:
    """Verify CPD-SC-06 & CES-SC-04 <2 MiB acceptance vs >2 MiB HTTP 413 & TCP reject."""
    client, tcp_port = scale_env.client, scale_env.tcp_port
    cpd_under = json.dumps(
        {
            "id": 1,
            "jsonrpc": "2.0",
            "method": "get_transaction_proof",
            "params": [[f"0x{i:064x}" for i in range(27_000)], tip_hash],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    assert 1_800_000 < len(cpd_under) < AXUM_AND_TCP_BODY_LIMIT
    cpd_ok_resp = client.call_raw(cpd_under, timeout=25)
    assert cpd_ok_resp.status_code == 200
    assert_jsonrpc_error(cpd_ok_resp.json(), -32602)

    cpd_over = json.dumps(
        {
            "id": 2,
            "jsonrpc": "2.0",
            "method": "get_transaction_proof",
            "params": [[f"0x{i:064x}" for i in range(32_000)], tip_hash],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    _assert_oversized_http_and_tcp_rejected(client, tcp_port, cpd_over, "CPD-SC-06")

    ces_templates = [
        {"jsonrpc": "2.0", "method": "get_epoch_by_number", "params": ["0x0"]},
        {"jsonrpc": "2.0", "method": "get_block_median_time", "params": [tip_hash]},
        {"jsonrpc": "2.0", "method": "get_blockchain_info", "params": []},
    ]
    ces_under = _build_batch_of_target_size(ces_templates, 1_900_000)
    assert len(ces_under) < AXUM_AND_TCP_BODY_LIMIT
    ces_ok = client.call_raw(ces_under, timeout=25)
    assert ces_ok.status_code == 200 and len(ces_ok.json()) > 100
    assert_epoch_view_schema(assert_jsonrpc_result(ces_ok.json()[0]))
    ces_over = _build_batch_of_target_size(
        ces_templates, AXUM_AND_TCP_BODY_LIMIT + 32_768
    )
    _assert_oversized_http_and_tcp_rejected(client, tcp_port, ces_over, "CES-SC-04")


def _verify_cmm_sc07_full_block_transports(scale_env: ChainScaleEnv) -> None:
    """Verify CMM-SC-07: ~597KB block <2 MiB across HTTP/WS/TCP vs 2x batch >2 MiB."""
    client, tcp_port = scale_env.client, scale_env.tcp_port
    blk_597k, tpl_597k, _ = _build_exact_size_block(
        client, scale_env.pop_as(), scale_env.always_dep, MAX_BLOCK_BYTES
    )
    big_tx = blk_597k["transactions"][1]
    dao_tpl = {
        **deepcopy(tpl_597k),
        "uncles": [],
        "proposals": [],
        "transactions": [
            {
                "data": big_tx,
                "hash": calc_tx_hash(big_tx),
                "cycles": "0x0",
                "depends": None,
                "required": False,
            }
        ],
    }
    dao_req = {
        "id": 77,
        "jsonrpc": "2.0",
        "method": "calculate_dao_field",
        "params": [dao_tpl],
    }
    assert (
        1_150_000
        < len(json.dumps(dao_req, separators=(",", ":")))
        < AXUM_AND_TCP_BODY_LIMIT
    )
    dao_http = assert_wire_h256(
        assert_jsonrpc_result(
            client.call_full("calculate_dao_field", [dao_tpl], timeout=25)
        ),
        "cmm_sc07.http",
    )
    assert dao_http == assert_jsonrpc_result(
        _ws_rpc_json(scale_env.ws_port, dao_req, 25)
    )
    assert dao_http == assert_jsonrpc_result(_tcp_rpc_json(tcp_port, dao_req, 25))

    dao_tpl["dao"] = dao_http
    gen_hash = generate_block_with_template_pure(client, dao_tpl, timeout=25.0)
    assert client.get_block(gen_hash, "0x2", False) is not None

    cmm_over = json.dumps(
        [
            {
                "id": 1,
                "jsonrpc": "2.0",
                "method": "submit_block",
                "params": ["0x0", blk_597k],
            },
            {
                "id": 2,
                "jsonrpc": "2.0",
                "method": "submit_block",
                "params": ["0x1", blk_597k],
            },
        ],
        separators=(",", ":"),
    ).encode("utf-8")
    _assert_oversized_http_and_tcp_rejected(client, tcp_port, cmm_over, "CMM-SC-07")


# TEST-MAP: CBH-SC-06
# TEST-MAP: CPD-SC-06
# TEST-MAP: CES-SC-04
# TEST-MAP: CMM-SC-07
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CBH-SC-06", "CPD-SC-06", "CES-SC-04", "CMM-SC-07")
def test_2mib_request_limit_vs_5mib_response_asymmetry(
    scale_env: ChainScaleEnv,
) -> None:
    """Verify 2 MiB Axum/TCP request cap vs >5 MiB multi-full-block HTTP response."""
    client = scale_env.client
    tip_hash = client.get_tip_header("0x1")["hash"]

    cbh_over = _build_batch_of_target_size(
        [{"jsonrpc": "2.0", "method": "get_block_hash", "params": ["0x0"]}],
        AXUM_AND_TCP_BODY_LIMIT + 32_768,
    )
    _assert_oversized_http_and_tcp_rejected(
        client, scale_env.tcp_port, cbh_over, "CBH-SC-06"
    )
    _verify_5mib_full_blocks_batch(scale_env)
    _verify_cpd_and_ces_2mib_limits(scale_env, tip_hash)
    _verify_cmm_sc07_full_block_transports(scale_env)


def _verify_550kb_reorg_readd(
    node_a: CkbNode, node_b: CkbNode, gap_hashes: Tuple[str, str]
) -> None:
    """Mine longer chain on B, reconnect, and verify both 550KB txs re-enter A's pool."""
    cli_a, cli_b = node_a.getClient(), node_b.getClient()
    blocks_needed = (cli_a.get_tip_block_number() - cli_b.get_tip_block_number()) + 2
    for idx in range(blocks_needed):
        mine_block_pure(
            cli_b,
            PureBlockBuildOptions(
                include_transactions=False,
                include_proposals=False,
                include_uncles=False,
                nonce=hex(0xB000 + idx),
            ),
        )
    connect_nodes(node_b, node_a, wait_sync=True, timeout=25.0)
    wait_tx_pool_synced(cli_a)

    def _both_in_pool() -> bool:
        pool = cli_a.get_raw_tx_pool(False)
        all_ids = set(pool["pending"]) | set(pool["proposed"])
        return gap_hashes[0] in all_ids and gap_hashes[1] in all_ids

    wait_until(_both_in_pool, timeout=15.0, desc="both 550KB txs re-added to pool")
    for tx_h in gap_hashes:
        status = cli_a.get_transaction(tx_h, "0x2", False)["tx_status"]["status"]
        assert status in (
            "pending",
            "proposed",
        ), f"Expected in-pool after reorg: {status}"


# TEST-MAP: CMM-SC-02
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CMM-SC-02")
def test_550kb_gap_txs_reorg_readd_to_pool(
    chain_dual_nodes: Callable[..., Tuple[CkbNode, CkbNode]],
) -> None:
    """Verify CMM-SC-02: 550KB data/witness txs commit via submit_block & re-enter pool."""
    node_a, node_b = chain_dual_nodes(
        CustomNodeSpec(
            name="chain_v2_cmm_sc02_reorg",
            premine_blocks=DEFAULT_PREMINE_BLOCKS,
            wait_indexer=False,
        ),
        connect=True,
    )
    cli_a, cli_b = node_a.getClient(), node_b.getClient()
    always_dep, _, cells = _deploy_always_success(cli_a, discover_dev_context(cli_a))
    wait_until(
        lambda: cli_b.get_tip_header()["hash"] == cli_a.get_tip_header()["hash"],
        timeout=20.0,
        desc="dual nodes synced after always_success deploy",
    )
    disconnect_nodes(node_a, node_b)

    tx_data = build_sized_tx(
        TxBuildParams(
            inputs=[cells[0]], fee=600_000, cell_deps=[always_dep], sign=False
        ),
        target_size_in_block=GAP_TX_SIZE,
        pad_via="outputs_data",
    )
    tx_wit = _build_single_witness_sized_tx(
        cells[1], always_dep, GAP_TX_SIZE, fee=600_000
    )
    h_data, h_wit = calc_tx_hash(tx_data), calc_tx_hash(tx_wit)

    for tx_gap in (tx_data, tx_wit):
        assert_jsonrpc_error(
            cli_a.call_full("send_transaction", [tx_gap, "passthrough"]), -1110
        )

    for tx_gap, tx_h in ((tx_data, h_data), (tx_wit, h_wit)):
        blk_h = _submit_txs_bypassing_pool_pure(cli_a, [tx_gap])
        bwc = assert_block_with_cycles_schema(cli_a.get_block(blk_h, "0x2", True))
        assert len(bwc["cycles"]) == 1
        assert (
            cli_a.get_transaction(tx_h, "0x2", False)["tx_status"]["status"]
            == "committed"
        )
        assert cli_a.get_live_cell("0x0", tx_h, False)["status"] == "live"

    _verify_550kb_reorg_readd(node_a, node_b, (h_data, h_wit))


# ---------------------------------------------------------------------------
# L2 Full Tests (4 Atomic Test Points)
# ---------------------------------------------------------------------------


# TEST-MAP: CES-SC-02
@pytest.mark.l2_full
@pytest.mark.atomic_ids("CES-SC-02")
def test_high_epoch_64_halvings_depth(
    chain_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """Verify CES-SC-02: epoch >= 65 (>63 halvings) zero panic, full epoch scan & 0 primary."""
    node = chain_custom_node_factory(
        CustomNodeSpec(
            name="chain_v2_ces_sc02_halving",
            premine_blocks=0,
            spec_overrides={
                "params.primary_epoch_reward_halving_interval": 1,
                "params.genesis_epoch_length": 2,
                "params.epoch_duration_target": 16,
            },
            wait_indexer=False,
        )
    )
    client = node.getClient()
    asserter = ChainAsserter(client)

    assert_jsonrpc_result(client.call_full("generate_epochs", ["0x41"], timeout=30))
    wait_tx_pool_synced(client)

    cur_ep = assert_epoch_view_schema(client.get_current_epoch())
    cur_num = int(cur_ep["number"], 16)
    assert cur_num >= 65, f"Expected epoch >= 65, got {cur_num}"

    snap = asserter.capture()
    asserter.assert_all(
        snap,
        ChainReconcileOptions(
            check_filter_chain=False,
            check_molecule_v0=True,
            check_epoch_linear=True,
            check_median_window=True,
        ),
    )
    packed_ep_num, _, _ = unpack_epoch_number_with_fraction(
        int(snap.blockchain_info["epoch"], 16)
    )
    assert packed_ep_num == cur_num
    assert int(snap.deployments_info["epoch"], 16) == cur_num

    # Mine past finalized delay so a block in epoch 64 has finalized economic state (primary==0)
    ep64 = assert_epoch_view_schema(client.get_epoch_by_number("0x40"))
    ep64_start = int(ep64["start_number"], 16)
    delay = int(snap.consensus["tx_proposal_window"]["farthest"], 16) + 1
    need = (ep64_start + delay) - client.get_tip_block_number()
    if need > 0:
        mine_empty_blocks(client, need)
    ep64_blk_hash = assert_wire_h256(
        client.get_block_hash(hex(ep64_start)), "ep64_start_hash"
    )
    econ = asserter.assert_inv_chain_08_economic_state(ep64_blk_hash)
    assert econ is not None
    assert int(econ["issuance"]["primary"], 16) == 0


# TEST-MAP: CES-SC-03
@pytest.mark.l2_full
@pytest.mark.atomic_ids("CES-SC-03")
def test_max_epoch_length_1800_and_37_block_median_window(
    chain_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """Verify CES-SC-03: `MAX_EPOCH_LENGTH=1800` (0x708) & full 37-block median window."""
    node = chain_custom_node_factory(
        CustomNodeSpec(
            name="chain_v2_ces_sc03_max_len",
            premine_blocks=0,
            spec_overrides={
                "params.genesis_epoch_length": 900,
                "params.epoch_duration_target": 14_400,
                "params.permanent_difficulty_in_dummy": False,
            },
            wait_indexer=False,
        )
    )
    client = node.getClient()
    asserter = ChainAsserter(client)

    # Cross Epoch 0 -> Epoch 1; fast 10 blocks << 14_400s clamps Epoch 1 length to 1800
    assert_jsonrpc_result(client.call_full("generate_epochs", ["0x1"], timeout=30))
    wait_tx_pool_synced(client)

    cur_ep = assert_epoch_view_schema(client.get_current_epoch())
    assert int(cur_ep["number"], 16) == 1
    assert cur_ep["length"] == hex(MAX_EPOCH_LENGTH)

    bc_info = assert_blockchain_info_schema(client.get_blockchain_info())
    ep_num, _, ep_len = unpack_epoch_number_with_fraction(int(bc_info["epoch"], 16))
    assert ep_num == 1 and ep_len == MAX_EPOCH_LENGTH

    # Advance 42+ blocks into Epoch 1 (total height >= 52 > 37) and check 37-block median window
    for _ in range(42):
        client.generate_block()
    wait_tx_pool_synced(client)
    tip_num = client.get_tip_block_number()
    assert tip_num >= 50

    for height in (0, 10, 36, 37, 38, 45, tip_num):
        blk_hash = assert_wire_h256(
            client.get_block_hash(hex(height)), f"med[{height}]"
        )
        asserter.assert_inv_chain_12_median_time(blk_hash)


@dataclass(frozen=True)
class _FastBurnBundle:
    """Deployed fast-burn RISC-V contract deps and 3 funded `always_success` cells."""

    cell_deps: Tuple[Dict[str, Any], ...]
    always_lock: Dict[str, str]
    burn_type: Dict[str, str]
    cells: Tuple[InputCell, ...]


def _deploy_fast_burn_bundle(client: RPCClient) -> _FastBurnBundle:
    """Deploy calibrated ~1.2B-cycle ELF, 384KiB data cell & `always_success`."""
    dev_ctx = discover_dev_context(client)
    secp_lock = dev_ctx.account1_cell.lock
    as_bytes = ALWAYS_SUCCESS_PATH.read_bytes()
    burn_elf = _build_calibrated_load_burn_elf(12_200)
    dep_blobs = [b"\x5a" * (384 * 1024), burn_elf, as_bytes]
    dep_outs = [
        OutputSpec(
            occupied_capacity({"lock": secp_lock, "type": None}, blob)
            + 100 * SHANNON_PER_CKB,
            secp_lock,
            data="0x" + blob.hex(),
        )
        for blob in dep_blobs
    ]
    deploy_fee = 500_000
    rem_cap = (
        dev_ctx.account1_cell.capacity - sum(o.capacity for o in dep_outs) - deploy_fee
    )
    deploy_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            fee=deploy_fee,
            outputs=[*dep_outs, OutputSpec(rem_cap, secp_lock)],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    deploy_h = assert_jsonrpc_result(
        client.call_full("send_transaction", [deploy_tx, "passthrough"])
    )
    mine_tx_to_state(client, deploy_h, "committed")

    always_lock = {
        "code_hash": ckb_blake2b_hex(as_bytes),
        "hash_type": "data1",
        "args": "0x",
    }
    rem_cell = make_output_cell_input(deploy_tx, 3)
    per_cap = 1_000 * SHANNON_PER_CKB
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[rem_cell],
            fee=50_000,
            outputs=[
                *(OutputSpec(per_cap, always_lock) for _ in range(3)),
                OutputSpec(rem_cell.capacity - 3 * per_cap - 50_000, secp_lock),
            ],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    mine_tx_to_state(
        client,
        assert_jsonrpc_result(
            client.call_full("send_transaction", [split_tx, "passthrough"])
        ),
        "committed",
    )
    return _FastBurnBundle(
        cell_deps=tuple(
            {"out_point": {"tx_hash": deploy_h, "index": hex(i)}, "dep_type": "code"}
            for i in range(3)
        ),
        always_lock=always_lock,
        burn_type={
            "code_hash": ckb_blake2b_hex(burn_elf),
            "hash_type": "data1",
            "args": "0x",
        },
        cells=tuple(make_output_cell_input(split_tx, i) for i in range(3)),
    )


def _submit_3_heavy_cycle_txs(
    client: RPCClient, bundle: _FastBurnBundle
) -> Tuple[List[Dict[str, Any]], List[int]]:
    """Build, estimate, submit & propose 3 txs (~1.2B cycles each; 2<=3.5B<3)."""
    heavy_txs: List[Dict[str, Any]] = []
    heavy_cycles: List[int] = []
    for idx, inp in enumerate(bundle.cells):
        fee = 500_000 + (3 - idx) * 10_000
        tx_heavy = build_transfer_tx(
            TxBuildParams(
                inputs=[inp],
                fee=fee,
                outputs=[
                    OutputSpec(
                        inp.capacity - fee,
                        bundle.always_lock,
                        type_script=bundle.burn_type,
                    )
                ],
                cell_deps=list(bundle.cell_deps),
                sign=False,
            )
        )
        est = assert_jsonrpc_result(
            client.call_full("estimate_cycles", [tx_heavy], timeout=30)
        )
        cyc = assert_wire_hex_uint(est["cycles"], f"heavy_tx[{idx}].cycles")
        assert 1_170_000_000 <= cyc <= 1_700_000_000, f"Unexpected heavy cycles: {cyc}"
        heavy_txs.append(tx_heavy)
        heavy_cycles.append(cyc)
        assert_jsonrpc_result(
            client.call_full("send_transaction", [tx_heavy, "passthrough"], timeout=30)
        )
    assert sum(heavy_cycles[:2]) <= MAX_BLOCK_CYCLES_MAINNET < sum(heavy_cycles)
    mine_block_pure(
        client,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_proposals=[proposal_short_id(calc_tx_hash(t)) for t in heavy_txs],
        ),
    )
    mine_empty_blocks(client, 1)
    return heavy_txs, heavy_cycles


# TEST-MAP: CMM-SC-05
@pytest.mark.l2_full
@pytest.mark.atomic_ids("CMM-SC-05")
def test_max_block_cycles_3_5b_template_and_submit_limit(
    chain_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """Verify CMM-SC-05: 3x ~1.2B-cycle txs -> template packs 2, 3-tx submit fails -3."""
    node = chain_custom_node_factory(
        CustomNodeSpec(
            name="chain_v2_cmm_sc05_cycles",
            premine_blocks=DEFAULT_PREMINE_BLOCKS,
            spec_overrides={"params.max_block_cycles": MAX_BLOCK_CYCLES_MAINNET},
            ckb_config_overrides={
                "ckb_tx_pool_max_tx_verify_cycles": "2_000_000_000",
                "ckb_tx_pool_min_fee_rate": "0",
            },
            wait_indexer=False,
        )
    )
    client = node.getClient()
    assert (
        int(client.get_consensus()["max_block_cycles"], 16) == MAX_BLOCK_CYCLES_MAINNET
    )

    bundle = _deploy_fast_burn_bundle(client)
    heavy_txs, heavy_cycles = _submit_3_heavy_cycle_txs(client, bundle)

    wait_until(
        lambda: len(client.get_block_template()["transactions"]) == 2,
        timeout=20.0,
        desc="template packed 2 heavy txs under 3.5B cycles",
    )
    tpl = assert_block_template_schema(client.get_block_template())
    assert len(tpl["transactions"]) == 2
    assert (
        sum(int(entry["cycles"], 16) for entry in tpl["transactions"])
        <= MAX_BLOCK_CYCLES_MAINNET
    )

    all_3_tpl = {
        **deepcopy(tpl),
        "transactions": [
            {
                "data": tx_item,
                "hash": calc_tx_hash(tx_item),
                "cycles": hex(cyc),
                "depends": None,
                "required": False,
            }
            for tx_item, cyc in zip(heavy_txs, heavy_cycles)
        ],
    }
    all_3_tpl["dao"] = assert_wire_h256(
        assert_jsonrpc_result(client.call_full("calculate_dao_field", [all_3_tpl])),
        "all_3_heavy.dao",
    )
    blk_3 = build_block_from_template_pure(
        all_3_tpl,
        PureBlockBuildOptions(
            include_transactions=True, include_proposals=False, include_uncles=False
        ),
    )
    tip_before = client.get_tip_block_number()
    assert_jsonrpc_error(
        client.call_full("submit_block", [tpl["work_id"], blk_3], timeout=30),
        -3,
        "ExceededMaximumCycles",
    )
    assert client.get_tip_block_number() == tip_before

    blk_2 = build_block_from_template_pure(
        tpl,
        PureBlockBuildOptions(
            include_transactions=True, include_proposals=False, include_uncles=False
        ),
    )
    ok_h = assert_wire_h256(
        assert_jsonrpc_result(
            client.call_full("submit_block", [tpl["work_id"], blk_2], timeout=30)
        ),
        "2_heavy_tx_block_hash",
    )
    bwc = assert_block_with_cycles_schema(client.get_block(ok_h, "0x2", True))
    assert len(bwc["cycles"]) == 2
    assert sum(int(c, 16) for c in bwc["cycles"]) <= MAX_BLOCK_CYCLES_MAINNET


def _assert_post_truncate_tx_works(client: RPCClient) -> None:
    """Confirm fresh tx submission, proposal & commit succeed after large truncate."""
    dev_ctx = discover_dev_context(client)
    fresh_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            fee=5_000,
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    fresh_h = assert_jsonrpc_result(
        client.call_full("send_transaction", [fresh_tx, "passthrough"])
    )
    assert (
        mine_tx_to_state(client, fresh_h, "committed")["tx_status"]["status"]
        == "committed"
    )


# TEST-MAP: CMM-SC-08
@pytest.mark.l2_full
@pytest.mark.atomic_ids("CMM-SC-08")
def test_multi_epoch_generate_and_large_span_truncate(
    chain_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """Verify CMM-SC-08: `generate_epochs("0x3")` across 3 epochs & one-shot `truncate`."""
    node = chain_custom_node_factory(
        CustomNodeSpec(
            name="chain_v2_cmm_sc08_epochs_trunc",
            premine_blocks=15,
            spec_overrides={
                "params.genesis_epoch_length": 20,
                "params.epoch_duration_target": 160,
                "params.permanent_difficulty_in_dummy": False,
            },
            wait_indexer=False,
        )
    )
    client = node.getClient()
    init_tip = assert_header_view_schema(client.get_tip_header("0x1"))
    init_hash, init_num = init_tip["hash"], int(init_tip["number"], 16)
    init_epoch = assert_epoch_view_schema(client.get_current_epoch())
    assert init_num == 15 and int(init_epoch["number"], 16) == 0

    assert_jsonrpc_result(client.call_full("generate_epochs", ["0x3"], timeout=60))
    wait_tx_pool_synced(client, timeout=30.0)

    high_ep_num = int(
        assert_epoch_view_schema(client.get_current_epoch())["number"], 16
    )
    assert high_ep_num >= 3 and client.get_tip_block_number() > init_num + 200

    epochs = [
        assert_epoch_view_schema(client.get_epoch_by_number(hex(e)))
        for e in range(high_ep_num + 1)
    ]
    assert epochs[0]["length"] != epochs[1]["length"]
    assert len({ep["compact_target"] for ep in epochs}) >= 2
    for prev_ep, cur_ep in zip(epochs, epochs[1:]):
        assert int(cur_ep["start_number"], 16) == int(
            prev_ep["start_number"], 16
        ) + int(prev_ep["length"], 16)

    assert_jsonrpc_result(client.call_full("truncate", [init_hash], timeout=30))
    wait_tx_pool_synced(client, timeout=20.0)

    assert client.get_tip_block_number() == init_num
    assert client.get_tip_header("0x1")["hash"] == init_hash
    assert assert_epoch_view_schema(client.get_current_epoch()) == init_epoch
    tpl_after = assert_block_template_schema(client.get_block_template())
    assert tpl_after["parent_hash"] == init_hash
    assert int(tpl_after["number"], 16) == init_num + 1
    _assert_post_truncate_tx_works(client)
