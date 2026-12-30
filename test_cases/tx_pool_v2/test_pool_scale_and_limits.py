# pylint: disable=too-many-lines
"""Domain 2 (FG-POOL-04) Tx/Block extreme scale, high Cycles, 1000+ ancestors & 2 MiB limits.

Covers the exact 26 atomic test points assigned to `FG-POOL-04` (`2.B.4`) in
`docs/test-design/domains/tx-pool.md`:
- `GT-*`  (5, L1): `GT-SC-01`..`GT-SC-05`
- `STX-*` (10, 5 L1 + 5 L2):
  - L1: `STX-OUT-10`, `STX-SC-01`..`STX-SC-04`
  - L2: `STX-OUT-06`, `STX-OUT-12`, `STX-SC-05`, `STX-SC-07`, `STX-CFG-09`
- `TPQ-*` (5, L1): `TPQ-SC-01`..`TPQ-SC-05`
- `TPO-*` (6, L1): `TPO-SC-01`..`TPO-SC-06`

All tests execute against real CKB dev nodes using pure-Python Molecule/secp256k1
builders, zero bare `time.sleep()`, and strict cross-RPC multi-view assertions.
"""

from contextlib import ExitStack
from dataclasses import dataclass
import json
from pathlib import Path
import socket
import struct
import subprocess
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest
from websocket import create_connection

from framework.config import ACCOUNT_PRIVATE_1, ACCOUNT_PRIVATE_2
from framework.helper.tx_pool_builder import (
    BlockBuildOptions,
    DevGenesisContext,
    InputCell,
    MIN_SECP_CELL_CAPACITY,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_block_from_template,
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
    pack_out_point,
    proposal_short_id,
    serialized_size_in_block,
    sign_secp256k1_tx,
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
from framework.rpc import RPCClient
from framework.test_node import CkbNode
from framework.tx_pool_asserter import (
    ExpectedTxState,
    MAX_BLOCK_BYTES,
    ReconcileOptions,
    TX_SIZE_LIMIT,
    TxOracleSpec,
    TxPoolAsserter,
    assert_fee_rate_statistics_consistent,
    assert_pool_tx_detail_schema,
    assert_raw_tx_pool_schema,
    assert_tx_pool_info_schema,
    assert_tx_schema,
    assert_tx_verbosity_triplet,
    assert_wire_hex_uint,
    calc_fee_rate_stats,
    calc_min_fee,
    calc_tx_weight,
    compare_sort_keys,
)
from framework.util import get_project_root

pytestmark = [pytest.mark.domain_tx_pool]

MAX_BLOCK_PROPOSALS_LIMIT = 1_500
MAX_DEP_EXPANSION_LIMIT = 2_048
AXUM_AND_TCP_BODY_LIMIT = 2 * 1024 * 1024
DEFAULT_MAX_TX_VERIFY_CYCLES = 70_000_000
DEFAULT_MAINNET_MAX_BLOCK_CYCLES = 3_500_000_000
GAP_TX_SIZE = 550_000
ALWAYS_SUCCESS_PATH = (
    Path(get_project_root()) / "source" / "contract" / "always_success"
)


# ---------------------------------------------------------------------------
# Minimal RISC-V 64 ELF Builders (Zero external toolchain / ckb-cli needed)
# ---------------------------------------------------------------------------


def _build_riscv_loop_elf(lui_imm: int) -> bytes:
    """Build a minimal W^X RISC-V 64 ELF burning `~4 * (lui_imm << 12)` cycles."""
    code = b"".join(
        (
            struct.pack("<I", ((lui_imm & 0xFFFFF) << 12) | (5 << 7) | 0x37),
            struct.pack("<I", 0xFFF28293),  # addi t0, t0, -1
            struct.pack("<I", 0xFE029EE3),  # bne  t0, zero, -4
            struct.pack("<I", 0x00000513),  # addi a0, zero, 0
            struct.pack("<I", 0x05D00893),  # addi a7, zero, 93 (exit)
            struct.pack("<I", 0x00000073),  # ecall
        )
    )
    ehdr_size, phdr_size = 64, 56
    code_off = ehdr_size + phdr_size
    vaddr = 0x10000
    filesz = code_off + len(code)
    ehdr = struct.pack(
        "<16sHHIQQQIHHHHHH",
        b"\x7fELF\x02\x01\x01" + b"\x00" * 9,
        2,
        0xF3,
        1,
        vaddr + code_off,
        ehdr_size,
        0,
        0,
        ehdr_size,
        phdr_size,
        1,
        0,
        0,
        0,
    )
    phdr = struct.pack("<IIQQQQQQ", 1, 5, 0, vaddr, vaddr, filesz, filesz, 0x1000)
    return ehdr + phdr + code


def _build_riscv_fast_burn_elf() -> bytes:
    """Build a 2-segment W^X RISC-V 64 ELF exceeding 10B cycles in ~1s via load_cell_data."""
    off = -36 & 0x1FFFFF
    jal_back = (
        (((off >> 20) & 1) << 31)
        | (((off >> 1) & 0x3FF) << 21)
        | (((off >> 11) & 1) << 20)
        | (((off >> 12) & 0xFF) << 12)
        | 0x6F
    )
    code = b"".join(
        (
            struct.pack("<I", (0x20 << 12) | (8 << 7) | 0x37),
            struct.pack("<I", (8 << 20) | (8 << 15) | (8 << 7) | 0x13),
            struct.pack("<I", (0x20 << 12) | (9 << 7) | 0x37),
            struct.pack("<I", (0x60 << 12) | (18 << 7) | 0x37),
            struct.pack("<I", (18 << 20) | (9 << 15) | (3 << 12) | 0x23),
            struct.pack("<I", (8 << 15) | (10 << 7) | 0x13),
            struct.pack("<I", (9 << 15) | (11 << 7) | 0x13),
            struct.pack("<I", (12 << 7) | 0x13),
            struct.pack("<I", (13 << 7) | 0x13),
            struct.pack("<I", (3 << 20) | (14 << 7) | 0x13),
            struct.pack("<I", (1 << 12) | (17 << 7) | 0x37),
            struct.pack("<I", ((-2004 & 0xFFF) << 20) | (17 << 15) | (17 << 7) | 0x13),
            struct.pack("<I", 0x00000073),
            struct.pack("<I", jal_back),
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
# Multi-Transport, Batch, Block, Reorg & Graceful Restart Helpers
# ---------------------------------------------------------------------------


def _tcp_rpc_send_raw(
    port: int, payload: bytes, timeout: float = 15.0
) -> Optional[str]:
    """Send a newline-delimited JSON-RPC frame over TCP; return None on peer close."""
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
    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
        return None


def _tcp_rpc_json(port: int, obj: Any, timeout: float = 15.0) -> Any:
    raw = _tcp_rpc_send_raw(port, json.dumps(obj).encode("utf-8"), timeout=timeout)
    assert raw is not None, "Expected TCP JSON-RPC response, got EOF/disconnect"
    return json.loads(raw)


def _ws_rpc_json(port: int, obj: Any, timeout: float = 15.0) -> Any:
    ws_conn = create_connection(f"ws://127.0.0.1:{port}", timeout=timeout)
    try:
        ws_conn.send(json.dumps(obj))
        return json.loads(ws_conn.recv())
    finally:
        ws_conn.close()


def _send_tx_batch(
    client: RPCClient, txs: Sequence[Dict[str, Any]], chunk_size: int = 50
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
    item_template: Dict[str, Any], target_bytes: int
) -> bytes:
    """Build a valid JSON-RPC Batch array (>= 100 items) whose size >= `target_bytes`."""
    id_pad = "p" * 4_000
    sample = json.dumps({**item_template, "id": f"{id_pad}_9999"}).encode("utf-8")
    count = max(120, target_bytes // (len(sample) + 2) + 1)
    payload = [{**item_template, "id": f"{id_pad}_{idx + 1}"} for idx in range(count)]
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    while len(encoded) < target_bytes:
        payload.append({**item_template, "id": f"{id_pad}_{len(payload) + 1}"})
        encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return encoded


def _pack_outpoint_vec(outpoints: Sequence[Dict[str, Any]]) -> bytes:
    return struct.pack("<I", len(outpoints)) + b"".join(
        pack_out_point(op) for op in outpoints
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


def _submit_txs_bypassing_pool(client: RPCClient, txs: Sequence[Dict[str, Any]]) -> str:
    """Propose `txs`, mine 1 gap block, and commit them directly via `submit_block`."""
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
    return mine_block(
        client,
        options=BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_transactions=list(txs),
        ),
        timeout=30.0,
    )


def _disconnect_nodes(node_a: CkbNode, node_b: CkbNode) -> None:
    """Cleanly sever P2P links between two dev nodes without bare sleep."""
    cli_a, cli_b = node_a.getClient(), node_b.getClient()
    peer_a, peer_b = node_a.get_peer_id(), node_b.get_peer_id()
    cli_a.set_network_active(False)
    cli_b.set_network_active(False)
    cli_a.remove_node(peer_b)
    cli_b.remove_node(peer_a)
    wait_until(
        lambda: node_a.get_connected_count() == 0 and node_b.get_connected_count() == 0,
        timeout=15.0,
        desc="nodes disconnected",
    )


def _connect_and_wait_tip(
    winner: CkbNode, follower: CkbNode, timeout: float = 25.0
) -> Tuple[int, str]:
    """Connect `follower` to `winner` and wait until `follower` chain & pool match `winner`."""
    win_cli, fol_cli = winner.getClient(), follower.getClient()
    win_cli.set_network_active(True)
    fol_cli.set_network_active(True)
    target_height = win_cli.get_tip_block_number()
    target_hash = win_cli.get_tip_header()["hash"]
    fol_cli.add_node(winner.get_peer_id(), winner.get_peer_address())

    def _synced() -> bool:
        if fol_cli.get_tip_block_number() != target_height:
            return False
        if fol_cli.get_tip_header()["hash"] != target_hash:
            return False
        info = fol_cli.tx_pool_info()
        return (
            int(info["tip_number"], 16) == target_height
            and info["tip_hash"] == target_hash
        )

    wait_until(_synced, timeout=timeout, interval=0.1, desc=f"sync to {target_hash}")
    return target_height, target_hash


def _graceful_restart_light_node(managed: LightDevNode, stack: ExitStack) -> RPCClient:
    """Gracefully stop `managed` (triggering `save_pool`), restart in same dir, ensure cleanup."""
    assert managed.node is not None
    node = managed.node
    managed.stop(save_logs=False, clean=False)

    log_path = Path(node.ckb_dir) / "node.log"
    # pylint: disable=consider-using-with
    log_handle = stack.enter_context(open(log_path, "ab"))
    proc = subprocess.Popen(
        ["./ckb", "run", "--indexer", "--skip-spec-check"],
        cwd=node.ckb_dir,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )
    # pylint: enable=consider-using-with

    def _terminate_restarted() -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

    stack.callback(_terminate_restarted)
    wait_rpc_ready(node, timeout=20.0, process=proc, expected_p2p_port=managed.p2p_port)
    client = node.getClient()
    wait_until(
        lambda: client.call_full("tx_pool_ready", []).get("result") is True,
        timeout=15.0,
        desc="restarted node tx_pool_ready",
    )
    wait_tx_pool_synced(client, timeout=15.0)
    return client


def _start_light_pair(
    stack: ExitStack,
    name_prefix: str,
    overrides_a: Optional[Dict[str, Any]] = None,
    overrides_b: Optional[Dict[str, Any]] = None,
) -> Tuple[LightDevNode, LightDevNode]:
    """Launch and sync a lightweight 2-node dev pair with guaranteed teardown."""
    managed_a = LightDevNode(
        LightNodeOptions(
            name=f"{name_prefix}_a",
            premine_blocks=DEFAULT_PREMINE_BLOCKS,
            ckb_config_overrides=overrides_a,
            wait_indexer=False,
        )
    )
    managed_b = LightDevNode(
        LightNodeOptions(
            name=f"{name_prefix}_b",
            premine_blocks=0,
            ckb_config_overrides=overrides_b,
            wait_indexer=False,
        )
    )
    stack.callback(managed_a.stop, False, True)
    stack.callback(managed_b.stop, False, True)
    node_a = managed_a.start(keep_logs_on_error=True)
    node_b = managed_b.start(keep_logs_on_error=True)
    _connect_and_wait_tip(node_a, node_b)
    return managed_a, managed_b


def _deploy_always_success_only(
    client: RPCClient, dev_ctx: DevGenesisContext
) -> Tuple[Dict[str, Any], Dict[str, str], InputCell]:
    """Deploy `always_success` in 1 tx and return `(dep, lock, change_cell)`."""
    as_bytes = ALWAYS_SUCCESS_PATH.read_bytes()
    secp_lock = dev_ctx.account1_cell.lock
    as_cap = (
        occupied_capacity({"lock": secp_lock, "type": None}, as_bytes)
        + 10 * SHANNON_PER_CKB
    )
    rem_cap = dev_ctx.account1_cell.capacity - as_cap - 50_000
    deploy_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            outputs=[
                OutputSpec(as_cap, secp_lock, data="0x" + as_bytes.hex()),
                OutputSpec(rem_cap, secp_lock),
            ],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    deploy_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [deploy_tx, "passthrough"])
    )
    mine_tx_to_state(client, deploy_hash, "committed")
    as_dep = {
        "out_point": {"tx_hash": deploy_hash, "index": "0x0"},
        "dep_type": "code",
    }
    as_lock = {
        "code_hash": ckb_blake2b_hex(as_bytes),
        "hash_type": "data2",
        "args": "0x",
    }
    return as_dep, as_lock, make_output_cell_input(deploy_tx, 1)


def _assert_oversized_http_and_tcp_rejected(
    client: RPCClient, tcp_port: int, payload: bytes, label: str
) -> None:
    """Assert payload > 2 MiB gets HTTP 413 and TCP LinesCodec disconnect, server alive."""
    assert len(payload) > AXUM_AND_TCP_BODY_LIMIT, f"{label}: payload <= 2 MiB"
    http_resp = client.call_raw(payload, timeout=15)
    assert http_resp.status_code == 413, (
        f"{label}: expected HTTP 413 Payload Too Large, "
        f"got {http_resp.status_code}: {http_resp.text[:200]}"
    )
    tcp_resp = _tcp_rpc_send_raw(tcp_port, payload, timeout=15)
    assert (
        tcp_resp is None
    ), f"{label}: expected TCP disconnect > 2 MiB, got {tcp_resp!r}"
    probe = _tcp_rpc_json(
        tcp_port, {"id": 99, "jsonrpc": "2.0", "method": "tx_pool_ready", "params": []}
    )
    assert assert_jsonrpc_result(probe) is True


# ---------------------------------------------------------------------------
# Shared Module-Scoped Scale Environment (1 Node with TCP + WS + Contracts)
# ---------------------------------------------------------------------------


@dataclass
class ScaleEnv:  # pylint: disable=too-many-instance-attributes
    """Shared lightweight single-node context for L1 scale & cycles suites."""

    node: CkbNode
    client: RPCClient
    tcp_port: int
    ws_port: int
    dev_ctx: DevGenesisContext
    always_dep: Dict[str, Any]
    always_lock: Dict[str, str]
    loop_100m_dep: Dict[str, Any]
    loop_100m_type: Dict[str, str]
    fast_burn_dep: Dict[str, Any]
    fast_burn_type: Dict[str, str]
    big_data_dep: Dict[str, Any]
    secp_cells: List[InputCell]
    as_cells: List[InputCell]

    def pop_secp(self) -> InputCell:
        """Pop a fresh pre-funded secp256k1 UTXO (~1,000,000 CKB)."""
        return self.secp_cells.pop()

    def pop_as(self) -> InputCell:
        """Pop a fresh pre-funded always_success UTXO (~1,000,000 CKB)."""
        return self.as_cells.pop()


def _deploy_scale_contracts(
    client: RPCClient, dev_ctx: DevGenesisContext
) -> Tuple[str, Dict[str, bytes], InputCell]:
    """Deploy `always_success`, `loop_100m`, `fast_burn`, and 400KB `big_data` in 1 tx."""
    secp_lock = dev_ctx.account1_cell.lock
    blobs = {
        "always": ALWAYS_SUCCESS_PATH.read_bytes(),
        "loop_100m": _build_riscv_loop_elf(lui_imm=6_000),
        "fast_burn": _build_riscv_fast_burn_elf(),
        "big_data": b"\xab" * 400_000,
    }
    contract_outs = [
        OutputSpec(
            occupied_capacity({"lock": secp_lock, "type": None}, blob)
            + 10 * SHANNON_PER_CKB,
            secp_lock,
            data="0x" + blob.hex(),
        )
        for blob in blobs.values()
    ]
    rem_cap = (
        dev_ctx.account1_cell.capacity
        - sum(out.capacity for out in contract_outs)
        - 600_000
    )
    deploy_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            outputs=[*contract_outs, OutputSpec(rem_cap, secp_lock)],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    deploy_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [deploy_tx, "passthrough"])
    )
    mine_tx_to_state(client, deploy_hash, "committed")
    return deploy_hash, blobs, make_output_cell_input(deploy_tx, 4)


def _split_scale_funds(
    client: RPCClient,
    dev_ctx: DevGenesisContext,
    funding_src: InputCell,
    as_lock: Dict[str, str],
) -> Tuple[List[InputCell], List[InputCell]]:
    """Split funding cell into 16 secp256k1 cells and 16 always_success cells."""
    secp_lock = dev_ctx.account1_cell.lock
    slot_cap = 1_000_000 * SHANNON_PER_CKB
    count = 16
    split_outs = [OutputSpec(slot_cap, secp_lock) for _ in range(count)] + [
        OutputSpec(slot_cap, as_lock) for _ in range(count)
    ]
    change_cap = funding_src.capacity - (2 * count) * slot_cap - 100_000
    split_outs.append(OutputSpec(change_cap, secp_lock))
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[funding_src],
            outputs=split_outs,
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    split_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [split_tx, "passthrough"])
    )
    mine_tx_to_state(client, split_hash, "committed")
    secp_cells = [make_output_cell_input(split_tx, idx) for idx in range(count)]
    as_cells = [make_output_cell_input(split_tx, count + idx) for idx in range(count)]
    return secp_cells, as_cells


def _init_scale_env(node: CkbNode, tcp_port: int, ws_port: int) -> ScaleEnv:
    client = node.getClient()
    dev_ctx = discover_dev_context(client)
    deploy_hash, blobs, funding_src = _deploy_scale_contracts(client, dev_ctx)
    as_lock = {
        "code_hash": ckb_blake2b_hex(blobs["always"]),
        "hash_type": "data2",
        "args": "0x",
    }
    secp_cells, as_cells = _split_scale_funds(client, dev_ctx, funding_src, as_lock)

    def _code_dep(idx: int) -> Dict[str, Any]:
        return {
            "out_point": {"tx_hash": deploy_hash, "index": hex(idx)},
            "dep_type": "code",
        }

    return ScaleEnv(
        node=node,
        client=client,
        tcp_port=tcp_port,
        ws_port=ws_port,
        dev_ctx=dev_ctx,
        always_dep=_code_dep(0),
        always_lock=as_lock,
        loop_100m_dep=_code_dep(1),
        loop_100m_type={
            "code_hash": ckb_blake2b_hex(blobs["loop_100m"]),
            "hash_type": "data2",
            "args": "0x",
        },
        fast_burn_dep=_code_dep(2),
        fast_burn_type={
            "code_hash": ckb_blake2b_hex(blobs["fast_burn"]),
            "hash_type": "data2",
            "args": "0x",
        },
        big_data_dep=_code_dep(3),
        secp_cells=secp_cells,
        as_cells=as_cells,
    )


@pytest.fixture(scope="module", name="scale_env")
def fixture_scale_env(request: pytest.FixtureRequest) -> Iterator[ScaleEnv]:
    """Module-scoped dev node with TCP/WS RPC & deployed scale/cycle test contracts."""
    tcp_port = find_free_port()
    ws_port = find_free_port()
    while ws_port == tcp_port:
        ws_port = find_free_port()
    managed = LightDevNode(
        LightNodeOptions(
            name="pool_v2_scale",
            premine_blocks=DEFAULT_PREMINE_BLOCKS,
            ckb_config_overrides={
                "ckb_tcp_listen_address": f"127.0.0.1:{tcp_port}",
                "ckb_ws_listen_address": f"127.0.0.1:{ws_port}",
            },
            wait_indexer=False,
        )
    )
    initial_failed = getattr(getattr(request, "session", None), "testsfailed", 0)
    failed = False
    try:
        node = managed.start(keep_logs_on_error=True)
        yield _init_scale_env(node, tcp_port, ws_port)
    except BaseException:
        failed = True
        raise
    finally:
        session_failed = (
            getattr(getattr(request, "session", None), "testsfailed", 0)
            > initial_failed
        )
        managed.stop(save_logs=failed or session_failed, clean=True)


# ---------------------------------------------------------------------------
# Internal Verification Sub-Routines (Focused Helpers, <= 15 locals each)
# ---------------------------------------------------------------------------


def _verify_512kb_tpo_and_pool_entry(
    client: RPCClient, tx_dict: Dict[str, Any], fee: int, commit: bool
) -> str:
    """Verify exact 512_000B tx across estimate_cycles, accept, send_test, send, queries."""
    assert serialized_size_in_block(tx_dict) == TX_SIZE_LIMIT
    tx_hash = calc_tx_hash(tx_dict)

    est = assert_jsonrpc_result(client.call_full("estimate_cycles", [tx_dict]))
    acc = assert_jsonrpc_result(
        client.call_full("test_tx_pool_accept", [tx_dict, "passthrough"])
    )
    expected_cycles = assert_wire_hex_uint(est["cycles"], "estimate.cycles")
    assert assert_wire_hex_uint(acc["cycles"], "accept.cycles") == expected_cycles
    assert assert_wire_hex_uint(acc["fee"], "accept.fee") == fee

    # TPO-SC-01: send_test_transaction async -> total_tx_size == 512_000 -> remove -> 0
    assert (
        assert_jsonrpc_result(
            client.call_full("send_test_transaction", [tx_dict, "passthrough"])
        )
        == tx_hash
    )
    wait_until(
        lambda: int(client.call_full("tx_pool_info", [])["result"]["pending"], 16) == 1,
        timeout=15.0,
        desc="512KB send_test_transaction pending",
    )
    info_async = assert_tx_pool_info_schema(
        assert_jsonrpc_result(client.call_full("tx_pool_info", []))
    )
    assert int(info_async["total_tx_size"], 16) == TX_SIZE_LIMIT
    assert (
        assert_jsonrpc_result(client.call_full("remove_transaction", [tx_hash])) is True
    )
    assert (
        int(
            assert_jsonrpc_result(client.call_full("tx_pool_info", []))[
                "total_tx_size"
            ],
            16,
        )
        == 0
    )

    # GT-SC-01 / STX-SC-01 / TPQ-SC-01: sync send_transaction & full multi-view check
    assert (
        assert_jsonrpc_result(
            client.call_full("send_transaction", [tx_dict, "passthrough"])
        )
        == tx_hash
    )
    asserter = TxPoolAsserter(client)
    snap = asserter.capture(watch_hashes=[tx_hash])
    asserter.assert_all(
        snap,
        specs=[
            TxOracleSpec(
                tx_hash=tx_hash,
                size_in_block=TX_SIZE_LIMIT,
                fee=fee,
                expected_cycles=expected_cycles,
                expected_bucket="pending",
            )
        ],
    )
    entry = snap.raw_verbose["pending"][tx_hash]
    assert entry["size"] == "0x7d000" and entry["ancestors_size"] == "0x7d000"
    assert (
        snap.pool_info["total_tx_size"] == snap.pool_info["tx_size_limit"] == "0x7d000"
    )
    assert snap.details[tx_hash]["score_sortkey"]["weight"] == "0x7d000"
    assert_tx_verbosity_triplet(
        client,
        tx_hash,
        ExpectedTxState(
            status="pending",
            fee=fee,
            size_in_block=TX_SIZE_LIMIT,
            cycles=expected_cycles,
        ),
    )

    if commit:
        mine_tx_to_state(client, tx_hash, "committed")
        assert_tx_verbosity_triplet(
            client,
            tx_hash,
            ExpectedTxState(
                status="committed",
                size_in_block=TX_SIZE_LIMIT,
                cycles=expected_cycles,
            ),
        )
    else:
        assert (
            assert_jsonrpc_result(client.call_full("remove_transaction", [tx_hash]))
            is True
        )
    return tx_hash


def _verify_multi_inputs_bloat(scale_env: ScaleEnv, split_tx: Dict[str, Any]) -> None:
    """Verify STX-SC-03 multi-inputs bloat source (250 inputs aggregated)."""
    client = scale_env.client
    many_inputs = [make_output_cell_input(split_tx, idx) for idx in range(250)]
    many_in_tx = build_transfer_tx(
        TxBuildParams(
            inputs=many_inputs,
            fee=50_000,
            cell_deps=[scale_env.always_dep],
            sign=False,
        )
    )
    many_in_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [many_in_tx, "passthrough"])
    )
    raw_v = assert_raw_tx_pool_schema(
        assert_jsonrpc_result(client.call_full("get_raw_tx_pool", [True])), verbose=True
    )
    assert int(raw_v["pending"][many_in_hash]["size"], 16) == serialized_size_in_block(
        many_in_tx
    )
    assert (
        assert_jsonrpc_result(client.call_full("remove_transaction", [many_in_hash]))
        is True
    )


def _create_dep_group_cells(
    scale_env: ScaleEnv, split_hash: str, rem_cell: InputCell
) -> Tuple[str, InputCell]:
    """Commit 7 dep_group cells (256 outpoints each = 1792) and return `(dg_hash, spend_cell)`."""
    dg_outs: List[OutputSpec] = []
    for grp in range(7):
        raw = _pack_outpoint_vec(
            [{"tx_hash": split_hash, "index": hex(grp * 256 + i)} for i in range(256)]
        )
        cap = (
            occupied_capacity({"lock": scale_env.always_lock, "type": None}, raw)
            + SHANNON_PER_CKB
        )
        dg_outs.append(OutputSpec(cap, scale_env.always_lock, data="0x" + raw.hex()))
    dg_outs.append(
        OutputSpec(
            rem_cell.capacity - sum(o.capacity for o in dg_outs) - 200_000,
            scale_env.always_lock,
        )
    )
    dg_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[rem_cell],
            outputs=dg_outs,
            cell_deps=[scale_env.always_dep],
            sign=False,
        )
    )
    dg_hash = assert_jsonrpc_result(
        scale_env.client.call_full("send_transaction", [dg_tx, "passthrough"])
    )
    mine_tx_to_state(scale_env.client, dg_hash, "committed")
    return dg_hash, make_output_cell_input(dg_tx, 7)


def _verify_dep_expansion_limit(
    scale_env: ScaleEnv, split_hash: str, rem_cell: InputCell
) -> None:
    """Verify STX-SC-03 exact 2048 vs 2049 cell_deps expansion limit."""
    client = scale_env.client
    dg_hash, spend_cell = _create_dep_group_cells(scale_env, split_hash, rem_cell)
    deps_2048 = (
        [scale_env.always_dep]
        + [
            {
                "out_point": {"tx_hash": dg_hash, "index": hex(g)},
                "dep_type": "dep_group",
            }
            for g in range(7)
        ]
        + [
            {
                "out_point": {"tx_hash": split_hash, "index": hex(1792 + i)},
                "dep_type": "code",
            }
            for i in range(255)
        ]
    )
    tx_2048 = build_transfer_tx(
        TxBuildParams(inputs=[spend_cell], fee=100_000, cell_deps=deps_2048, sign=False)
    )
    h_2048 = assert_jsonrpc_result(
        client.call_full("send_transaction", [tx_2048, "passthrough"])
    )
    raw_2048 = assert_raw_tx_pool_schema(
        assert_jsonrpc_result(client.call_full("get_raw_tx_pool", [True])), verbose=True
    )
    assert int(raw_2048["pending"][h_2048]["size"], 16) == serialized_size_in_block(
        tx_2048
    )
    assert (
        assert_jsonrpc_result(client.call_full("remove_transaction", [h_2048])) is True
    )

    tx_2049 = build_transfer_tx(
        TxBuildParams(
            inputs=[spend_cell],
            fee=100_000,
            cell_deps=[
                *deps_2048,
                {
                    "out_point": {"tx_hash": split_hash, "index": hex(1792 + 255)},
                    "dep_type": "code",
                },
            ],
            sign=False,
        )
    )
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_2049, "passthrough"]),
        -301,
        "OverMaxDepExpansionLimit",
    )
    TxPoolAsserter(client).assert_inv_pool_05_reject_boundary(
        calc_tx_hash(tx_2049), expect_recorded=True, expect_type="Resolve"
    )


def _verify_multi_input_and_dep_expansion(scale_env: ScaleEnv) -> None:
    """Split 2050 cells and verify multi-inputs aggregation plus 2048/2049 dep expansion."""
    client = scale_env.client
    src = scale_env.pop_as()
    total_cells = MAX_DEP_EXPANSION_LIMIT + 2
    cell_cap = MIN_SECP_CELL_CAPACITY
    split_outs = [
        OutputSpec(cell_cap, scale_env.always_lock) for _ in range(total_cells)
    ]
    split_outs.append(
        OutputSpec(
            src.capacity - total_cells * cell_cap - 500_000, scale_env.always_lock
        )
    )
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[src],
            outputs=split_outs,
            cell_deps=[scale_env.always_dep],
            sign=False,
        )
    )
    split_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [split_tx, "passthrough"])
    )
    mine_tx_to_state(client, split_hash, "committed")
    _verify_multi_inputs_bloat(scale_env, split_tx)
    _verify_dep_expansion_limit(
        scale_env, split_hash, make_output_cell_input(split_tx, total_cells)
    )


def _assert_size_limit_1110_unrecorded(
    client: RPCClient,
    tx_over: Dict[str, Any],
    target_size: int,
    pool_before: Tuple[Dict[str, Any], Dict[str, Any]],
) -> None:
    """Verify 512_001..=597_000B tx returns -1110 without pollution and estimate_cycles passes."""
    info_before, raw_before = pool_before
    tx_h = calc_tx_hash(tx_over)
    for method in ("test_tx_pool_accept", "send_transaction", "send_test_transaction"):
        err = assert_jsonrpc_error(
            client.call_full(method, [tx_over, "passthrough"]), -1110, str(target_size)
        )
        assert "512000" in err["message"]
        TxPoolAsserter(client).assert_inv_pool_05_reject_boundary(
            tx_h, expect_recorded=False
        )
    assert (
        assert_tx_pool_info_schema(
            assert_jsonrpc_result(client.call_full("tx_pool_info", []))
        )
        == info_before
    )
    assert (
        assert_raw_tx_pool_schema(
            assert_jsonrpc_result(client.call_full("get_raw_tx_pool", [True])),
            verbose=True,
        )
        == raw_before
    )
    est = assert_jsonrpc_result(client.call_full("estimate_cycles", [tx_over]))
    assert assert_wire_hex_uint(est["cycles"], "estimate_cycles.cycles") > 0


def _fetch_detail_batch(
    client: RPCClient, hashes: Sequence[str]
) -> Dict[str, Dict[str, Any]]:
    batch_req = [
        {
            "id": idx + 1,
            "jsonrpc": "2.0",
            "method": "get_pool_tx_detail_info",
            "params": [tx_h],
        }
        for idx, tx_h in enumerate(hashes)
    ]
    batch_resp = client.call_raw(batch_req, timeout=30)
    assert batch_resp.status_code == 200
    return {
        hashes[idx]: assert_pool_tx_detail_schema(assert_jsonrpc_result(item))
        for idx, item in enumerate(batch_resp.json())
    }


def _assert_pool_batch_reconciled(
    client: RPCClient, expected_min_pending: int, expected_min_proposed: int
) -> None:
    """Verify INV-POOL-01 & INV-POOL-06 over hundreds of pool txs using a single HTTP Batch."""
    info = assert_tx_pool_info_schema(
        assert_jsonrpc_result(client.call_full("tx_pool_info", []))
    )
    raw_ids = assert_raw_tx_pool_schema(
        assert_jsonrpc_result(client.call_full("get_raw_tx_pool", [False])),
        verbose=False,
    )
    raw_v = assert_raw_tx_pool_schema(
        assert_jsonrpc_result(client.call_full("get_raw_tx_pool", [True])),
        verbose=True,
    )
    assert len(raw_ids["pending"]) >= expected_min_pending
    assert len(raw_ids["proposed"]) >= expected_min_proposed
    assert int(info["pending"], 16) == len(raw_ids["pending"]) == len(raw_v["pending"])
    assert (
        int(info["proposed"], 16) == len(raw_ids["proposed"]) == len(raw_v["proposed"])
    )
    assert set(raw_ids["pending"]) == set(raw_v["pending"])
    assert set(raw_ids["proposed"]) == set(raw_v["proposed"])

    all_entries = [*raw_v["pending"].values(), *raw_v["proposed"].values()]
    assert int(info["total_tx_size"], 16) == sum(
        int(e["size"], 16) for e in all_entries
    )
    assert int(info["total_tx_cycles"], 16) == sum(
        int(e["cycles"], 16) for e in all_entries
    )
    assert int(info["last_txs_updated_at"], 16) == max(
        (int(e["timestamp"], 16) for e in all_entries), default=0
    )

    details = _fetch_detail_batch(client, [*raw_ids["pending"], *raw_ids["proposed"]])
    for bucket in ("pending", "proposed"):
        hashes = raw_ids[bucket]
        for idx, tx_h in enumerate(hashes):
            detail = details[tx_h]
            assert int(detail["rank_in_pending"], 16) == (
                idx + 1 if bucket == "pending" else 0
            )
            assert int(raw_v[bucket][tx_h]["ancestors_count"], 16) == (
                int(detail["ancestors_count"], 16) + 1
            )
            if idx > 0:
                assert (
                    compare_sort_keys(
                        details[hashes[idx - 1]]["score_sortkey"],
                        detail["score_sortkey"],
                    )
                    >= 0
                ), f"Descending sort order violated in {bucket} at index {idx}"


def _build_880_tx_full_block_batch(
    scale_env: ScaleEnv,
) -> Tuple[List[Dict[str, Any]], List[int], List[int], InputCell]:
    """Create 880 always_success txs totaling ~563KB (near MAX_BLOCK_BYTES) plus 1 extra cell."""
    src = scale_env.pop_as()
    tx_count, per_cell_cap = 880, 600 * SHANNON_PER_CKB
    split_outs = [
        OutputSpec(per_cell_cap, scale_env.always_lock) for _ in range(tx_count + 1)
    ] + [
        OutputSpec(
            src.capacity - (tx_count + 1) * per_cell_cap - 500_000,
            scale_env.always_lock,
        )
    ]
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[src],
            outputs=split_outs,
            cell_deps=[scale_env.always_dep],
            sign=False,
        )
    )
    mine_tx_to_state(
        scale_env.client,
        assert_jsonrpc_result(
            scale_env.client.call_full("send_transaction", [split_tx, "passthrough"])
        ),
        "committed",
    )

    pad_data = "0x" + ("11" * 408)
    full_txs: List[Dict[str, Any]] = []
    full_fees: List[int] = []
    full_sizes: List[int] = []
    for idx in range(tx_count):
        fee = 1_500 + (idx % 19) * 350
        inp = make_output_cell_input(split_tx, idx)
        tx_item = build_transfer_tx(
            TxBuildParams(
                inputs=[inp],
                outputs=[
                    OutputSpec(inp.capacity - fee, scale_env.always_lock, data=pad_data)
                ],
                cell_deps=[scale_env.always_dep],
                sign=False,
            )
        )
        full_txs.append(tx_item)
        full_fees.append(fee)
        full_sizes.append(serialized_size_in_block(tx_item))
    assert 550_000 < sum(full_sizes) < MAX_BLOCK_BYTES - 1_500
    return full_txs, full_fees, full_sizes, make_output_cell_input(split_tx, tx_count)


def _assert_fee_stats_exact(
    client: RPCClient, target_hex: str, samples: Sequence[Tuple[int, int, int]]
) -> None:
    expected = calc_fee_rate_stats(samples)
    assert expected is not None
    stat_new = assert_jsonrpc_result(
        client.call_full("get_fee_rate_statistics", [target_hex])
    )
    stat_old = assert_jsonrpc_result(
        client.call_full("get_fee_rate_statics", [target_hex])
    )
    assert stat_new == stat_old
    assert assert_wire_hex_uint(stat_new["mean"], "mean") == expected["mean"]
    assert assert_wire_hex_uint(stat_new["median"], "median") == expected["median"]


def _assert_oversize_597001_block_rejected(scale_env: ScaleEnv) -> None:
    """Verify exact 597_001B block rejected by submit_block and inner tx stays unknown."""
    client = scale_env.client
    tpl = assert_jsonrpc_result(client.call_full("get_block_template", []))
    overhead = _calc_block_bytes(
        build_block_from_template(
            tpl, BlockBuildOptions(include_transactions=False, include_proposals=False)
        )
    )
    oversize_tx = build_sized_tx(
        TxBuildParams(
            inputs=[scale_env.pop_as()],
            fee=700_000,
            cell_deps=[scale_env.always_dep],
            sign=False,
        ),
        target_size_in_block=(MAX_BLOCK_BYTES + 1) - overhead,
        pad_via="outputs_data",
    )
    oversize_hash = calc_tx_hash(oversize_tx)
    mine_block(
        client,
        options=BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[proposal_short_id(oversize_hash)],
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
    tip_before = client.get_tip_block_number()
    rej_blk = client.call_full("submit_block", [tpl2["work_id"], oversize_blk])
    assert "error" in rej_blk, f"597_001B block must be rejected: {rej_blk}"
    assert client.get_tip_block_number() == tip_before
    TxPoolAsserter(client).assert_inv_pool_05_reject_boundary(
        oversize_hash, expect_recorded=False
    )


def _assert_full_block_indices_and_cycles(
    client: RPCClient, full_blk_hash: str, tx_count: int
) -> List[str]:
    """Verify get_block(with_cycles=True) & spot-check high tx_index alignment (INV-CHAIN-02)."""
    bwc = assert_jsonrpc_result(
        client.call_full("get_block", [full_blk_hash, "0x2", True])
    )
    blk_txs, blk_cycles = bwc["block"]["transactions"], bwc["cycles"]
    assert len(blk_txs) == tx_count + 1 and len(blk_cycles) == tx_count
    for tx_idx in (0, 1, 0x180, tx_count):
        resp = assert_tx_schema(
            assert_jsonrpc_result(
                client.call_full(
                    "get_transaction", [blk_txs[tx_idx]["hash"], "0x2", False]
                )
            )
        )
        assert resp["tx_status"]["status"] == "committed"
        assert resp["tx_status"]["block_hash"] == full_blk_hash
        assert int(resp["tx_status"]["tx_index"], 16) == tx_idx
        assert resp["cycles"] == (None if tx_idx == 0 else blk_cycles[tx_idx - 1])
    return blk_cycles


def _verify_full_block_and_oversize_rejection(scale_env: ScaleEnv) -> None:
    """Commit 880-tx near-597KB block, verify 1500/1501 proposals, tx_index, stats & 597_001B."""
    client = scale_env.client
    full_txs, full_fees, full_sizes, odd_src = _build_880_tx_full_block_batch(scale_env)
    short_ids = [proposal_short_id(calc_tx_hash(t)) for t in full_txs]
    exact_1500 = short_ids + [
        f"0x{i:020x}" for i in range(1, MAX_BLOCK_PROPOSALS_LIMIT - len(short_ids) + 1)
    ]
    assert len(exact_1500) == MAX_BLOCK_PROPOSALS_LIMIT

    # Reject 1_501 proposals block
    tpl_bad = assert_jsonrpc_result(client.call_full("get_block_template", []))
    tip_before = client.get_tip_block_number()
    assert "error" in client.call_full(
        "submit_block",
        [
            tpl_bad["work_id"],
            build_block_from_template(
                tpl_bad,
                BlockBuildOptions(
                    include_transactions=False,
                    include_proposals=False,
                    extra_proposals=[*exact_1500, "0xffffffffffffffffff01"],
                ),
            ),
        ],
    )
    assert client.get_tip_block_number() == tip_before

    # Commit exact 1_500 proposals -> gap -> 880-tx full block
    mine_block(
        client,
        options=BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=exact_1500,
        ),
    )
    mine_empty_blocks(client, 1)
    full_blk_hash = mine_block(
        client,
        options=BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_transactions=full_txs,
        ),
        timeout=30.0,
    )
    blk_cycles = _assert_full_block_indices_and_cycles(
        client, full_blk_hash, len(full_txs)
    )
    samples_even = [
        (full_fees[i], full_sizes[i], int(blk_cycles[i], 16))
        for i in range(len(full_txs))
    ]
    _assert_fee_stats_exact(client, "0x1", samples_even)

    # Add 1 extra tx so multi-block window covers odd sample count (881)
    odd_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[odd_src], fee=7_777, cell_deps=[scale_env.always_dep], sign=False
        )
    )
    odd_bwc = assert_jsonrpc_result(
        client.call_full(
            "get_block", [_submit_txs_bypassing_pool(client, [odd_tx]), "0x2", True]
        )
    )
    _assert_fee_stats_exact(
        client,
        "0x5",
        [
            *samples_even,
            (7_777, serialized_size_in_block(odd_tx), int(odd_bwc["cycles"][0], 16)),
        ],
    )
    _assert_oversize_597001_block_rejected(scale_env)


def _verify_100m_cycles_weight(scale_env: ScaleEnv) -> None:
    """Verify TPO-SC-05(a): 70M < cycles <= 3.5B passes all 3 RPCs & hits cycles-bound weight."""
    client = scale_env.client
    src = scale_env.pop_secp()
    fee = 50_000
    tx_100m = build_transfer_tx(
        TxBuildParams(
            inputs=[src],
            outputs=[
                OutputSpec(
                    src.capacity - fee, src.lock, type_script=scale_env.loop_100m_type
                )
            ],
            cell_deps=[scale_env.dev_ctx.secp256k1_dep_group, scale_env.loop_100m_dep],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx_h, tx_sz = calc_tx_hash(tx_100m), serialized_size_in_block(tx_100m)
    cyc = assert_wire_hex_uint(
        assert_jsonrpc_result(client.call_full("estimate_cycles", [tx_100m]))["cycles"],
        "loop_100m.cycles",
    )
    assert DEFAULT_MAX_TX_VERIFY_CYCLES < cyc <= DEFAULT_MAINNET_MAX_BLOCK_CYCLES
    exp_weight = calc_tx_weight(tx_sz, cyc)
    assert exp_weight > tx_sz

    acc = assert_jsonrpc_result(
        client.call_full("test_tx_pool_accept", [tx_100m, "passthrough"])
    )
    assert int(acc["cycles"], 16) == cyc and int(acc["fee"], 16) == fee
    assert (
        assert_jsonrpc_result(
            client.call_full("send_test_transaction", [tx_100m, "passthrough"])
        )
        == tx_h
    )
    wait_until(
        lambda: client.call_full("get_transaction", [tx_h, "0x2", False])["result"][
            "tx_status"
        ]["status"]
        == "pending",
        timeout=15.0,
        desc="100M-cycles tx pending",
    )
    detail = assert_pool_tx_detail_schema(
        assert_jsonrpc_result(client.call_full("get_pool_tx_detail_info", [tx_h]))
    )
    assert int(detail["score_sortkey"]["weight"], 16) == exp_weight

    mine_tx_to_state(client, tx_h, "committed")
    stats = assert_fee_rate_statistics_consistent(client, target=1)
    assert stats is not None
    assert (
        int(stats["mean"], 16) == int(stats["median"], 16) == (fee * 1000) // exp_weight
    )


def _verify_over_max_cycles_tpo(scale_env: ScaleEnv) -> None:
    """Verify TPO-SC-05(b): > max_block_cycles sync -302 on accept/est, async reject."""
    client = scale_env.client
    src = scale_env.pop_secp()
    tx_burn = build_transfer_tx(
        TxBuildParams(
            inputs=[src],
            outputs=[
                OutputSpec(
                    src.capacity - 200_000,
                    src.lock,
                    type_script=scale_env.fast_burn_type,
                )
            ],
            cell_deps=[
                scale_env.big_data_dep,
                scale_env.fast_burn_dep,
                scale_env.dev_ctx.secp256k1_dep_group,
            ],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    burn_h = calc_tx_hash(tx_burn)
    assert_jsonrpc_error(
        client.call_full("estimate_cycles", [tx_burn], timeout=30),
        -302,
        "ExceededMaximumCycles",
    )
    assert_jsonrpc_error(
        client.call_full("test_tx_pool_accept", [tx_burn, "passthrough"], timeout=30),
        -302,
        "ExceededMaximumCycles",
    )
    assert client.get_transaction(burn_h)["tx_status"]["status"] == "unknown"
    assert (
        assert_jsonrpc_result(
            client.call_full(
                "send_test_transaction", [tx_burn, "passthrough"], timeout=30
            )
        )
        == burn_h
    )
    wait_until(
        lambda: client.call_full("get_transaction", [burn_h, "0x2", False])["result"][
            "tx_status"
        ]["status"]
        == "rejected",
        timeout=25.0,
        desc="over-cycles tx async rejected",
    )
    rej = assert_tx_schema(
        assert_jsonrpc_result(
            client.call_full("get_transaction", [burn_h, "0x2", False])
        )
    )
    reason = json.loads(rej["tx_status"]["reason"])
    assert reason["type"] == "Verification"
    assert "ExceededMaximumCycles" in reason["description"]


def _assert_three_transports_equal(
    scale_env: ScaleEnv, method: str, params: List[Any]
) -> Any:
    """Call `method(params)` via HTTP, WS, and TCP and assert exact result parity."""
    req = {"id": 1, "jsonrpc": "2.0", "method": method, "params": params}
    r_http = assert_jsonrpc_result(
        scale_env.client.call_full(method, params, timeout=20)
    )
    assert r_http == assert_jsonrpc_result(
        _ws_rpc_json(scale_env.ws_port, req, timeout=20)
    )
    assert r_http == assert_jsonrpc_result(
        _tcp_rpc_json(scale_env.tcp_port, req, timeout=20)
    )
    return r_http


def _verify_512kb_three_transports(scale_env: ScaleEnv, tx_wit: Dict[str, Any]) -> str:
    """Verify 512_000B witnesses tx (~1.03MB JSON) matches across HTTP, WS & TCP."""
    client = scale_env.client
    tx_hash = calc_tx_hash(tx_wit)
    _assert_three_transports_equal(scale_env, "estimate_cycles", [tx_wit])
    _assert_three_transports_equal(
        scale_env, "test_tx_pool_accept", [tx_wit, "passthrough"]
    )

    r_tcp_send = _tcp_rpc_json(
        scale_env.tcp_port,
        {
            "id": 2,
            "jsonrpc": "2.0",
            "method": "send_test_transaction",
            "params": [tx_wit, "passthrough"],
        },
        timeout=20,
    )
    assert assert_jsonrpc_result(r_tcp_send) == tx_hash
    wait_until(
        lambda: client.call_full("get_transaction", [tx_hash, "0x2", False])["result"][
            "tx_status"
        ]["status"]
        == "pending",
        timeout=15.0,
        desc="512KB witness tx pending via TCP",
    )
    for ver in ("0x0", "0x2"):
        _assert_three_transports_equal(
            scale_env, "get_transaction", [tx_hash, ver, False]
        )
    assert (
        assert_jsonrpc_result(client.call_full("remove_transaction", [tx_hash])) is True
    )
    return tx_hash


def _verify_2mib_payload_and_query_batches(
    scale_env: ScaleEnv, tx_wit: Dict[str, Any], tx_wit_hash: str
) -> None:
    """Verify <2 MiB passes HTTP/TCP while >2 MiB hits HTTP 413 & TCP LinesCodec close."""
    client, tcp_port = scale_env.client, scale_env.tcp_port

    def _make_raw_tx(size_bytes: int) -> Dict[str, Any]:
        return build_sized_tx(
            TxBuildParams(
                inputs=[scale_env.pop_secp()],
                fee=1_000_000,
                cell_deps=[scale_env.dev_ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
                validate_capacity=False,
            ),
            target_size_in_block=size_bytes,
            pad_via="outputs_data",
        )

    # ~950KB raw tx (~1.92 MiB JSON < 2 MiB) passes HTTP & TCP -> business -302
    tx_950k = _make_raw_tx(950_000)
    req_950k = {
        "id": 4,
        "jsonrpc": "2.0",
        "method": "send_transaction",
        "params": [tx_950k, "passthrough"],
    }
    assert (
        1_850_000 < len(json.dumps(req_950k).encode("utf-8")) < AXUM_AND_TCP_BODY_LIMIT
    )
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_950k, "passthrough"], timeout=20),
        -302,
        "ExceededMaximumBlockBytes",
    )
    assert_jsonrpc_error(
        _tcp_rpc_json(tcp_port, req_950k, timeout=20), -302, "ExceededMaximumBlockBytes"
    )

    # ~1.06MB raw tx (~2.12 MiB JSON > 2 MiB) -> HTTP 413 & TCP disconnect
    payload_1060k = json.dumps(
        {
            "id": 5,
            "jsonrpc": "2.0",
            "method": "send_transaction",
            "params": [_make_raw_tx(1_060_000), "passthrough"],
        }
    ).encode("utf-8")
    _assert_oversized_http_and_tcp_rejected(
        client, tcp_port, payload_1060k, "STX-SC-04 1.06MB tx"
    )

    # Batch of 3 x 512_000B txs (~3.07 MB > 2 MiB) -> HTTP 413 & TCP disconnect
    for method in ("send_transaction", "test_tx_pool_accept"):
        batch_over = json.dumps(
            [
                {
                    "id": idx + 1,
                    "jsonrpc": "2.0",
                    "method": method,
                    "params": [tx_wit, "passthrough"],
                }
                for idx in range(3)
            ]
        ).encode("utf-8")
        _assert_oversized_http_and_tcp_rejected(
            client, tcp_port, batch_over, f"{method} 3x512KB batch"
        )

    # GT-SC-05 & TPQ-SC-05: < 2 MiB query batch succeeds vs > 2 MiB HTTP 413 & TCP close
    for label, template in (
        (
            "GT-SC-05 get_transaction batch",
            {
                "jsonrpc": "2.0",
                "method": "get_transaction",
                "params": [tx_wit_hash, "0x1", False],
            },
        ),
        (
            "TPQ-SC-05 get_pool_tx_detail_info batch",
            {
                "jsonrpc": "2.0",
                "method": "get_pool_tx_detail_info",
                "params": [tx_wit_hash],
            },
        ),
    ):
        under_bytes = _build_batch_of_target_size(template, 1_900_000)
        assert len(under_bytes) < AXUM_AND_TCP_BODY_LIMIT
        ok_resp = client.call_raw(under_bytes, timeout=25)
        assert ok_resp.status_code == 200 and len(ok_resp.json()) > 100
        _assert_oversized_http_and_tcp_rejected(
            client,
            tcp_port,
            _build_batch_of_target_size(template, AXUM_AND_TCP_BODY_LIMIT + 32_768),
            label,
        )


def _prepare_550kb_gap_txs_committed(
    node_a: CkbNode, node_b: CkbNode
) -> Tuple[str, str, int, int]:
    """Fork A/B, commit 550KB high-fee & low-fee txs via submit_block on A, verify TPO-SC-03."""
    cli_a = node_a.getClient()
    dev_ctx = discover_dev_context(cli_a)
    half_cap = 1_000_000 * SHANNON_PER_CKB
    lock = dev_ctx.account1_cell.lock
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            outputs=[
                OutputSpec(half_cap, lock),
                OutputSpec(half_cap, lock),
                OutputSpec(
                    dev_ctx.account1_cell.capacity - 2 * half_cap - 50_000, lock
                ),
            ],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    mine_tx_to_state(
        cli_a,
        assert_jsonrpc_result(
            cli_a.call_full("send_transaction", [split_tx, "passthrough"])
        ),
        "committed",
    )
    _connect_and_wait_tip(node_a, node_b)
    _disconnect_nodes(node_a, node_b)

    fee_high, fee_low = 600_000, 1_000
    tx_high, tx_low = (
        build_sized_tx(
            TxBuildParams(
                inputs=[make_output_cell_input(split_tx, idx)],
                fee=fee,
                cell_deps=[dev_ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            ),
            target_size_in_block=GAP_TX_SIZE,
            pad_via="outputs_data",
        )
        for idx, fee in ((0, fee_high), (1, fee_low))
    )
    for tx_gap in (tx_high, tx_low):
        assert_jsonrpc_error(
            cli_a.call_full("send_transaction", [tx_gap, "passthrough"]), -1110
        )

    _submit_txs_bypassing_pool(cli_a, [tx_high])
    stats_550k = assert_fee_rate_statistics_consistent(cli_a, target=1)
    assert stats_550k is not None
    assert (
        int(stats_550k["mean"], 16)
        == int(stats_550k["median"], 16)
        == (fee_high * 1000) // GAP_TX_SIZE
    )

    _submit_txs_bypassing_pool(cli_a, [tx_low])
    h_high, h_low = calc_tx_hash(tx_high), calc_tx_hash(tx_low)
    assert_tx_verbosity_triplet(
        cli_a, h_high, ExpectedTxState(status="committed", size_in_block=GAP_TX_SIZE)
    )
    assert_tx_verbosity_triplet(
        cli_a, h_low, ExpectedTxState(status="committed", size_in_block=GAP_TX_SIZE)
    )
    return h_high, h_low, fee_high, fee_low


# ---------------------------------------------------------------------------
# L1 Core Tests (21 Atomic Test Points)
# ---------------------------------------------------------------------------


# TEST-MAP: GT-SC-01
# TEST-MAP: STX-SC-01
# TEST-MAP: STX-SC-03
# TEST-MAP: TPQ-SC-01
# TEST-MAP: TPO-SC-01
@pytest.mark.l1_core
@pytest.mark.atomic_ids(
    "GT-SC-01",
    "STX-SC-01",
    "STX-SC-03",
    "TPQ-SC-01",
    "TPO-SC-01",
)
def test_512kb_boundary_and_five_bloat_sources(scale_env: ScaleEnv) -> None:
    """Verify exact 512_000B admission across all 5 bloat sources and full multi-view alignment."""
    client = scale_env.client
    client.clear_tx_pool()
    min_fee_rate = int(
        assert_jsonrpc_result(client.call_full("tx_pool_info", []))["min_fee_rate"], 16
    )
    exact_min_fee = calc_min_fee(TX_SIZE_LIMIT, min_fee_rate)

    # 1. outputs_data bloat -> exact 512_000B with exact min_fee (pending + committed)
    tx_data = build_sized_tx(
        TxBuildParams(
            inputs=[scale_env.pop_secp()],
            fee=exact_min_fee,
            cell_deps=[scale_env.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        ),
        target_size_in_block=TX_SIZE_LIMIT,
        pad_via="outputs_data",
    )
    _verify_512kb_tpo_and_pool_entry(client, tx_data, exact_min_fee, commit=True)

    # 2. witnesses bloat -> exact 512_000B (verify witness change keeps tx_hash invariant)
    wit_inp = scale_env.pop_secp()
    tx_wit = build_sized_tx(
        TxBuildParams(
            inputs=[wit_inp],
            fee=exact_min_fee,
            cell_deps=[scale_env.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        ),
        target_size_in_block=TX_SIZE_LIMIT,
        pad_via="witnesses",
    )
    wit_hash = _verify_512kb_tpo_and_pool_entry(
        client, tx_wit, exact_min_fee, commit=False
    )
    tx_wit_over = sign_secp256k1_tx(
        {
            **tx_wit,
            "witnesses": [*tx_wit["witnesses"][:-1], tx_wit["witnesses"][-1] + "00"],
        },
        [wit_inp],
        private_key=ACCOUNT_PRIVATE_1,
    )
    assert calc_tx_hash(tx_wit_over) == wit_hash
    assert serialized_size_in_block(tx_wit_over) == TX_SIZE_LIMIT + 1
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_wit_over, "passthrough"]),
        -1110,
        "512001",
    )

    # 3. outputs bloat -> exact 512_000B via thousands of 61 CKB outputs
    tx_outs = build_sized_tx(
        TxBuildParams(
            inputs=[scale_env.pop_secp()],
            fee=exact_min_fee,
            cell_deps=[scale_env.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        ),
        target_size_in_block=TX_SIZE_LIMIT,
        pad_via="outputs",
    )
    assert len(tx_outs["outputs"]) > 1_000
    outs_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [tx_outs, "passthrough"])
    )
    raw_outs = assert_raw_tx_pool_schema(
        assert_jsonrpc_result(client.call_full("get_raw_tx_pool", [True])), verbose=True
    )
    assert int(raw_outs["pending"][outs_hash]["size"], 16) == TX_SIZE_LIMIT
    assert (
        assert_jsonrpc_result(client.call_full("remove_transaction", [outs_hash]))
        is True
    )

    # 4 & 5. Multi-inputs aggregation + exact 2048/2049 cell_deps expansion limit
    _verify_multi_input_and_dep_expansion(scale_env)


# TEST-MAP: GT-SC-02
# TEST-MAP: STX-OUT-10
# TEST-MAP: STX-SC-02
# TEST-MAP: TPQ-SC-02
# TEST-MAP: TPO-SC-02
# TEST-MAP: STX-OUT-17
@pytest.mark.l1_core
@pytest.mark.atomic_ids(
    "GT-SC-02", "STX-OUT-10", "STX-SC-02", "TPQ-SC-02", "TPO-SC-02", "STX-OUT-17"
)
def test_512001b_and_597001b_size_rejection_boundaries(scale_env: ScaleEnv) -> None:
    """Verify 512_001B/597_000B (-1110) vs 597_001B (-302), zero pollution & estimate_cycles."""
    client = scale_env.client
    client.clear_tx_pool()
    src = scale_env.pop_secp()
    pool_before = (
        assert_tx_pool_info_schema(
            assert_jsonrpc_result(client.call_full("tx_pool_info", []))
        ),
        assert_raw_tx_pool_schema(
            assert_jsonrpc_result(client.call_full("get_raw_tx_pool", [True])),
            verbose=True,
        ),
    )

    for target_size in (TX_SIZE_LIMIT + 1, MAX_BLOCK_BYTES):
        tx_over = build_sized_tx(
            TxBuildParams(
                inputs=[src],
                fee=700_000,
                cell_deps=[scale_env.dev_ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            ),
            target_size_in_block=target_size,
            pad_via="outputs_data",
        )
        _assert_size_limit_1110_unrecorded(client, tx_over, target_size, pool_before)

    tx_597001 = build_sized_tx(
        TxBuildParams(
            inputs=[src],
            fee=700_000,
            cell_deps=[scale_env.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        ),
        target_size_in_block=MAX_BLOCK_BYTES + 1,
        pad_via="outputs_data",
    )
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_597001, "passthrough"]),
        -302,
        "ExceededMaximumBlockBytes",
    )
    TxPoolAsserter(client).assert_inv_pool_05_reject_boundary(
        calc_tx_hash(tx_597001), expect_recorded=False
    )


# TEST-MAP: GT-SC-04
# TEST-MAP: TPQ-SC-04
# TEST-MAP: TPO-SC-04
@pytest.mark.l1_core
@pytest.mark.atomic_ids("GT-SC-04", "TPQ-SC-04", "TPO-SC-04")
def test_full_block_high_tx_index_proposals_and_pool_batch_scale(
    scale_env: ScaleEnv,
) -> None:
    """Verify empty block, 350-tx pool reconciliation, 1_500 proposals & 880-tx full block."""
    client = scale_env.client
    client.clear_tx_pool()

    # 1. Empty block (cellbase only): cycles == [] and cellbase cycles is None
    empty_hash = mine_empty_blocks(client, 1)[0]
    TxPoolAsserter(client).assert_inv_chain_02_block_cycles(empty_hash)

    # 2. TPQ-SC-04: Batch-submit 350 distinct always_success txs with varied fees into pool
    src = scale_env.pop_as()
    pool_count = 350
    cell_cap = MIN_SECP_CELL_CAPACITY
    split_outs = [
        OutputSpec(cell_cap, scale_env.always_lock) for _ in range(pool_count)
    ]
    split_outs.append(
        OutputSpec(
            src.capacity - pool_count * cell_cap - 200_000, scale_env.always_lock
        )
    )
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[src],
            outputs=split_outs,
            cell_deps=[scale_env.always_dep],
            sign=False,
        )
    )
    split_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [split_tx, "passthrough"])
    )
    mine_tx_to_state(client, split_hash, "committed")

    pool_txs = [
        build_transfer_tx(
            TxBuildParams(
                inputs=[make_output_cell_input(split_tx, idx)],
                fee=1_000 + (idx % 25) * 400,
                cell_deps=[scale_env.always_dep],
                sign=False,
            )
        )
        for idx in range(pool_count)
    ]
    pool_hashes = _send_tx_batch(client, pool_txs, chunk_size=50)
    _assert_pool_batch_reconciled(
        client, expected_min_pending=pool_count, expected_min_proposed=0
    )

    proposed_subset = [proposal_short_id(h) for h in pool_hashes[:150]]
    filler_props = [
        f"0x{0xaa000000000000000000 + i:020x}"
        for i in range(MAX_BLOCK_PROPOSALS_LIMIT - len(proposed_subset))
    ]
    mine_block(
        client,
        options=BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=proposed_subset + filler_props,
        ),
    )
    mine_empty_blocks(client, 1)
    _assert_pool_batch_reconciled(
        client, expected_min_pending=200, expected_min_proposed=150
    )
    client.clear_tx_pool()

    # 3. GT-SC-04 & TPO-SC-04: ~880-tx full block near 597KB, 1500/1501 proposals, 597_001B
    _verify_full_block_and_oversize_rejection(scale_env)


# TEST-MAP: TPO-SC-05
# TEST-MAP: TPO-OUT-04
@pytest.mark.l1_core
@pytest.mark.atomic_ids("TPO-OUT-04", "TPO-SC-05")
def test_high_cycles_tiers_and_cycles_bound_weight(scale_env: ScaleEnv) -> None:
    """1. 验证高开销交易以执行开销决定权重。
    2. 超过区块上限时，对照同步预检不落库和异步拒绝落库。
    """
    # 1. 验证高开销交易以执行开销决定权重。
    scale_env.client.clear_tx_pool()
    _verify_100m_cycles_weight(scale_env)

    # 2. 超过区块上限时，对照同步预检不落库和异步拒绝落库。
    _verify_over_max_cycles_tpo(scale_env)


# TEST-MAP: GT-SC-05
# TEST-MAP: STX-SC-04
# TEST-MAP: TPQ-SC-05
# TEST-MAP: TPO-SC-06
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-03")
@pytest.mark.atomic_ids("GT-SC-05", "STX-SC-04", "TPQ-SC-05", "TPO-SC-06")
def test_rpc_2mib_body_limit_across_http_ws_and_tcp(scale_env: ScaleEnv) -> None:
    """Lock FIND-03: HTTP Axum 2 MiB DefaultBodyLimit (413) & TCP 2 MiB LinesCodec vs 10 MiB cfg.

    Upstream bug (`rpc/src/server.rs:119-129,165`): `rpc.max_request_body_size` (10 MiB)
    is not mounted on Axum Router (`DefaultBodyLimit` stays 2 MiB) and TCP `LinesCodec`
    is hardcoded to 2 MiB. Flip the >2 MiB assertions once upstream mounts the config.
    """
    client = scale_env.client
    client.clear_tx_pool()
    min_fee_rate = int(
        assert_jsonrpc_result(client.call_full("tx_pool_info", []))["min_fee_rate"], 16
    )
    tx_wit = build_sized_tx(
        TxBuildParams(
            inputs=[scale_env.pop_secp()],
            fee=calc_min_fee(TX_SIZE_LIMIT, min_fee_rate),
            cell_deps=[scale_env.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        ),
        target_size_in_block=TX_SIZE_LIMIT,
        pad_via="witnesses",
    )
    tx_wit_hash = _verify_512kb_three_transports(scale_env, tx_wit)
    _verify_2mib_payload_and_query_batches(scale_env, tx_wit, tx_wit_hash)


# TEST-MAP: GT-SC-03
# TEST-MAP: TPQ-SC-03
# TEST-MAP: TPO-SC-03
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-04")
@pytest.mark.atomic_ids("GT-SC-03", "TPQ-SC-03", "TPO-SC-03")
def test_550kb_gap_tx_reorg_bypass_restart_and_fee_stats() -> None:
    """Lock FIND-04 (PATH-01): 550KB submit_block -> Reorg(>512KB in pool) -> Restart(unknown).

    Upstream quirk (`tx-pool/src/process.rs:885-922`): `readd_detached_tx` skips
    `non_contextual_verify` (512KB limit), so a ~550KB tx with sufficient fee enters
    `pending` with `size > tx_size_limit` after Reorg until graceful restart causes
    `load_persisted_data -> submit_local_tx` to reject it back to `"unknown"`.
    """
    with ExitStack() as stack:
        managed_a, managed_b = _start_light_pair(stack, "gap550k")
        assert managed_a.node is not None and managed_b.node is not None
        node_a, node_b = managed_a.node, managed_b.node
        cli_a, cli_b = node_a.getClient(), node_b.getClient()

        h_high, h_low, fee_high, fee_low = _prepare_550kb_gap_txs_committed(
            node_a, node_b
        )

        # Node B mines strictly longer empty chain -> reconnect triggers Reorg on Node A
        mine_empty_blocks(
            cli_b, cli_a.get_tip_block_number() - cli_b.get_tip_block_number() + 3
        )
        _connect_and_wait_tip(node_b, node_a)

        # FIND-04 assertions after Reorg:
        asserter_a = TxPoolAsserter(cli_a)
        asserter_a.assert_inv_pool_05_reject_boundary(h_low, expect_recorded=False)

        snap = asserter_a.capture(watch_hashes=[h_high, h_low])
        asserter_a.assert_all(
            snap,
            specs=[
                TxOracleSpec(h_high, GAP_TX_SIZE, fee_high, expected_bucket="pending"),
                TxOracleSpec(h_low, GAP_TX_SIZE, fee_low, expected_bucket="unknown"),
            ],
            options=ReconcileOptions(allow_reorg_oversize=True),
        )
        assert (
            int(snap.raw_verbose["pending"][h_high]["size"], 16)
            == GAP_TX_SIZE
            > TX_SIZE_LIMIT
        )
        assert int(snap.pool_info["total_tx_size"], 16) == GAP_TX_SIZE > TX_SIZE_LIMIT
        assert int(snap.details[h_high]["score_sortkey"]["weight"], 16) >= GAP_TX_SIZE
        assert_tx_verbosity_triplet(
            cli_a,
            h_high,
            ExpectedTxState(status="pending", fee=fee_high, size_in_block=GAP_TX_SIZE),
        )

        # Stop Node B, then gracefully restart Node A -> load_persisted_data rejects 550KB
        managed_b.stop(save_logs=False, clean=True)
        cli_restarted = _graceful_restart_light_node(managed_a, stack)
        TxPoolAsserter(cli_restarted).assert_inv_pool_05_reject_boundary(
            h_high, expect_recorded=False
        )
        info_after = assert_tx_pool_info_schema(
            assert_jsonrpc_result(cli_restarted.call_full("tx_pool_info", []))
        )
        assert int(info_after["pending"], 16) == 0
        assert int(info_after["total_tx_size"], 16) == 0


# ---------------------------------------------------------------------------
# L2 Full Tests (Exact 5 Atomic Test Points: STX-OUT-06/12, STX-SC-05/07, STX-CFG-09)
# ---------------------------------------------------------------------------


def _run_ancestor_limit_chain(
    client: RPCClient,
    as_dep: Dict[str, Any],
    root_cell: InputCell,
    effective_limit: int,
) -> None:
    """Submit linear chain up to `effective_limit` + verify (limit+1)th fails -1105."""
    chain_txs: List[Dict[str, Any]] = []
    current = root_cell
    for _ in range(effective_limit + 1):
        tx_item = build_transfer_tx(
            TxBuildParams(inputs=[current], fee=1_000, cell_deps=[as_dep], sign=False)
        )
        chain_txs.append(tx_item)
        current = make_output_cell_input(tx_item, 0)

    admitted = _send_tx_batch(client, chain_txs[:effective_limit], chunk_size=50)
    tail_hash = admitted[-1]
    raw_v = assert_raw_tx_pool_schema(
        assert_jsonrpc_result(client.call_full("get_raw_tx_pool", [True])), verbose=True
    )
    assert int(raw_v["pending"][tail_hash]["ancestors_count"], 16) == effective_limit
    tail_detail = assert_pool_tx_detail_schema(
        assert_jsonrpc_result(client.call_full("get_pool_tx_detail_info", [tail_hash]))
    )
    assert int(tail_detail["ancestors_count"], 16) == effective_limit - 1

    overflow_tx = chain_txs[effective_limit]
    preflight = assert_jsonrpc_result(
        client.call_full("test_tx_pool_accept", [overflow_tx, "passthrough"])
    )
    assert int(preflight["fee"], 16) == 1_000
    TxPoolAsserter(client).assert_inv_pool_05_reject_boundary(
        calc_tx_hash(overflow_tx), expect_recorded=False
    )
    assert_jsonrpc_error(
        client.call_full("send_transaction", [overflow_tx, "passthrough"]),
        -1105,
        "ancestors",
    )
    TxPoolAsserter(client).assert_inv_pool_05_reject_boundary(
        calc_tx_hash(overflow_tx),
        expect_recorded=True,
        expect_type="ExceededMaximumAncestorsCount",
    )


def _verify_cell_ref_parents_eviction_invalidated(
    client: RPCClient,
    as_dep: Dict[str, Any],
    cell_a: InputCell,
    cell_b: InputCell,
) -> None:
    """Verify STX-OUT-12: consuming cell A evicts cell_ref_parents chain as Invalidated."""
    dep_a = {
        "out_point": {"tx_hash": cell_a.tx_hash, "index": hex(cell_a.index)},
        "dep_type": "code",
    }
    chain_txs: List[Dict[str, Any]] = []
    current = cell_b
    for idx in range(1_000):
        # Give tail reader 10x fee so head reader's score is strictly lower -> cascades all 1,000
        tx_item = build_transfer_tx(
            TxBuildParams(
                inputs=[current],
                fee=10_000 if idx == 999 else 1_000,
                cell_deps=[as_dep, dep_a] if idx in (0, 999) else [as_dep],
                sign=False,
            )
        )
        chain_txs.append(tx_item)
        current = make_output_cell_input(tx_item, 0)

    chain_hashes = _send_tx_batch(client, chain_txs, chunk_size=50)
    assert len(chain_hashes) == 1_000

    tx_consume = build_transfer_tx(
        TxBuildParams(
            inputs=[cell_a],
            outputs=[OutputSpec(cell_a.capacity - 10_000, cell_a.lock)],
            cell_deps=[as_dep],
            sign=False,
        )
    )
    consume_hash = assert_jsonrpc_result(
        client.call_full("send_transaction", [tx_consume, "passthrough"])
    )
    assert consume_hash == calc_tx_hash(tx_consume)

    assert set(
        assert_raw_tx_pool_schema(
            assert_jsonrpc_result(client.call_full("get_raw_tx_pool", [True])),
            verbose=True,
        )["pending"]
    ) == {consume_hash}
    for evicted_h in (chain_hashes[0], chain_hashes[500], chain_hashes[-1]):
        resp = assert_tx_schema(
            assert_jsonrpc_result(
                client.call_full("get_transaction", [evicted_h, "0x2", False])
            )
        )
        assert resp["tx_status"]["status"] == "rejected"
        reason = json.loads(resp["tx_status"]["reason"])
        assert reason["type"] == "Invalidated"
        assert "invalidated by tx" in reason["description"].lower()


def _run_max_ancestors_node_case(
    name: str, cfg_value: int, expected_limit: int, run_eviction: bool
) -> None:
    """Start an isolated node with `max_ancestors_count=cfg_value` and verify limit/eviction."""
    with ExitStack() as stack:
        managed = LightDevNode(
            LightNodeOptions(
                name=name,
                premine_blocks=DEFAULT_PREMINE_BLOCKS,
                ckb_config_overrides={"ckb_tx_pool_max_ancestors_count": cfg_value},
                wait_indexer=False,
            )
        )
        stack.callback(managed.stop, False, True)
        client = managed.start(keep_logs_on_error=True).getClient()
        dev_ctx = discover_dev_context(client)
        as_dep, as_lock, rem = _deploy_always_success_only(client, dev_ctx)

        cell_cnt = 3 if run_eviction else 1
        unit_cap = 10_000 * SHANNON_PER_CKB
        split_tx = build_transfer_tx(
            TxBuildParams(
                inputs=[rem],
                outputs=[OutputSpec(unit_cap, as_lock) for _ in range(cell_cnt)]
                + [OutputSpec(rem.capacity - cell_cnt * unit_cap - 50_000, rem.lock)],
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

        _run_ancestor_limit_chain(
            client, as_dep, make_output_cell_input(split_tx, 0), expected_limit
        )
        if run_eviction:
            client.clear_tx_pool()
            _verify_cell_ref_parents_eviction_invalidated(
                client,
                as_dep,
                make_output_cell_input(split_tx, 1),
                make_output_cell_input(split_tx, 2),
            )


# TEST-MAP: STX-OUT-06
# TEST-MAP: STX-OUT-12
# TEST-MAP: STX-CFG-09
# TEST-MAP: STX-OUT-17
# TEST-MAP: TPO-OUT-06
@pytest.mark.l2_full
@pytest.mark.atomic_ids(
    "STX-OUT-06", "STX-OUT-12", "STX-CFG-09", "STX-OUT-17", "TPO-OUT-06"
)
def test_max_ancestors_count_clamp_raise_and_cell_ref_eviction() -> None:
    """1. 配置 25 个祖先，验证实际下限 1000、预检与实发差异及引用驱逐。
    2. 提高至 1005，核对新上限及再多一个祖先的拒绝。
    """
    # 1. 配置 25 个祖先，验证实际下限 1000、预检与实发差异及引用驱逐。
    _run_max_ancestors_node_case(
        "pool_v2_anc25", cfg_value=25, expected_limit=1_000, run_eviction=True
    )

    # 2. 提高至 1005，核对新上限及再多一个祖先的拒绝。
    _run_max_ancestors_node_case(
        "pool_v2_anc1005", cfg_value=1005, expected_limit=1_005, run_eviction=False
    )


def _verify_low_max_tx_verify_cycles_reorg() -> None:
    """Verify STX-SC-05(a): max_tx_verify_cycles=5000 allows send/send_test, drops on Reorg."""
    with ExitStack() as stack:
        managed_a, managed_b = _start_light_pair(
            stack,
            "low_cyc",
            overrides_a={"ckb_tx_pool_max_tx_verify_cycles": 5_000},
        )
        assert managed_a.node is not None and managed_b.node is not None
        node_a, node_b = managed_a.node, managed_b.node
        cli_a, cli_b = node_a.getClient(), node_b.getClient()
        dev_ctx = discover_dev_context(cli_a)
        _disconnect_nodes(node_a, node_b)

        tx_sync = build_transfer_tx(
            TxBuildParams(
                inputs=[dev_ctx.account1_cell],
                fee=5_000,
                cell_deps=[dev_ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )
        h_sync = assert_jsonrpc_result(
            cli_a.call_full("send_transaction", [tx_sync, "passthrough"])
        )
        assert h_sync == calc_tx_hash(tx_sync)

        tx_async = build_transfer_tx(
            TxBuildParams(
                inputs=[dev_ctx.account2_cell],
                fee=5_000,
                cell_deps=[dev_ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_2,
            )
        )
        h_async = assert_jsonrpc_result(
            cli_a.call_full("send_test_transaction", [tx_async, "passthrough"])
        )
        wait_until(
            lambda: cli_a.call_full("get_transaction", [h_async, "0x2", False])[
                "result"
            ]["tx_status"]["status"]
            == "pending",
            timeout=15.0,
            desc="low max_tx_verify_cycles send_test_transaction pending",
        )
        assert (
            assert_jsonrpc_result(cli_a.call_full("remove_transaction", [h_async]))
            is True
        )

        mine_tx_to_state(cli_a, h_sync, "committed")
        delta = cli_a.get_tip_block_number() - cli_b.get_tip_block_number()
        mine_empty_blocks(cli_b, delta + 3)
        _connect_and_wait_tip(node_b, node_a)

        TxPoolAsserter(cli_a).assert_inv_pool_05_reject_boundary(
            h_sync, expect_recorded=False
        )


def _verify_over_max_block_cycles_send(scale_env: ScaleEnv) -> None:
    """Verify STX-SC-05(b): > consensus.max_block_cycles sync -302 and writes recent_reject."""
    client = scale_env.client
    src = scale_env.pop_secp()
    tx_over = build_transfer_tx(
        TxBuildParams(
            inputs=[src],
            outputs=[
                OutputSpec(
                    src.capacity - 200_000,
                    src.lock,
                    type_script=scale_env.fast_burn_type,
                )
            ],
            cell_deps=[
                scale_env.big_data_dep,
                scale_env.fast_burn_dep,
                scale_env.dev_ctx.secp256k1_dep_group,
            ],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    over_hash = calc_tx_hash(tx_over)
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_over, "passthrough"], timeout=30),
        -302,
        "ExceededMaximumCycles",
    )
    TxPoolAsserter(client).assert_inv_pool_05_reject_boundary(
        over_hash, expect_recorded=True, expect_type="Verification"
    )
    rej_info = assert_jsonrpc_result(
        client.call_full("get_transaction", [over_hash, "0x2", False])
    )
    assert "ExceededMaximumCycles" in rej_info["tx_status"]["reason"]


def _verify_v211_cpu_budget_sentinel(scale_env: ScaleEnv) -> None:
    """Verify STX-SC-07: v0.211.0 CPU budget divergence sentinel (send_transaction never -1113)."""
    client = scale_env.client
    src = scale_env.pop_secp()
    tx_hi = build_transfer_tx(
        TxBuildParams(
            inputs=[src],
            outputs=[
                OutputSpec(
                    src.capacity - 100_000,
                    src.lock,
                    type_script=scale_env.loop_100m_type,
                )
            ],
            cell_deps=[scale_env.dev_ctx.secp256k1_dep_group, scale_env.loop_100m_dep],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    hi_hash = calc_tx_hash(tx_hi)
    accept_resp = client.call_full(
        "test_tx_pool_accept", [tx_hi, "passthrough"], timeout=20
    )
    if "error" in accept_resp:
        assert_jsonrpc_error(accept_resp, -1113)
        TxPoolAsserter(client).assert_inv_pool_05_reject_boundary(
            hi_hash, expect_recorded=False
        )
    else:
        acc_res = assert_jsonrpc_result(accept_resp)
        assert (
            assert_wire_hex_uint(acc_res["cycles"], "accept.cycles")
            > DEFAULT_MAX_TX_VERIFY_CYCLES
        )

    assert (
        assert_jsonrpc_result(
            client.call_full("send_transaction", [tx_hi, "passthrough"], timeout=20)
        )
        == hi_hash
    )
    raw_hi = assert_raw_tx_pool_schema(
        assert_jsonrpc_result(client.call_full("get_raw_tx_pool", [True])), verbose=True
    )
    assert int(raw_hi["pending"][hi_hash]["cycles"], 16) > DEFAULT_MAX_TX_VERIFY_CYCLES
    assert (
        assert_jsonrpc_result(client.call_full("remove_transaction", [hi_hash])) is True
    )


# TEST-MAP: STX-SC-05
# TEST-MAP: STX-SC-07
@pytest.mark.l2_full
@pytest.mark.atomic_ids("STX-SC-05", "STX-SC-07")
def test_cycles_limit_fork_reorg_and_v211_cpu_budget_sentinel(
    scale_env: ScaleEnv,
) -> None:
    """Verify max_tx_verify_cycles vs max_block_cycles fork, Reorg drop & v0.211.0 sentinel."""
    _verify_low_max_tx_verify_cycles_reorg()
    scale_env.client.clear_tx_pool()
    _verify_over_max_block_cycles_send(scale_env)
    _verify_v211_cpu_budget_sentinel(scale_env)
