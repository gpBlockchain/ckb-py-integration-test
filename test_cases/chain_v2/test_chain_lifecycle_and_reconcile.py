# pylint: disable=too-many-lines
"""Domain 1 (FG-CHAIN-02) single-node canonical chain lifecycle & 14-invariant suite.

Covers the exact 82 atomic test points assigned to `FG-CHAIN-02` (`1.B.2`) in
`docs/test-design/domains/chain.md` (78 L0 Smoke + 4 L1 Core):
- `CBH-*` (16, L0): `CBH-OUT-01`..`05`, `07`..`13`, `17`..`19`, `CBH-ST-11`
- `CPD-*` (23, L0): `CPD-OUT-01`..`06`, `08`..`14`, `16`..`25`
- `CES-*` (20, L0): `CES-OUT-01`..`04`, `06`..`08`, `12`..`16`, `18`..`24`, `CES-ST-08`
- `CMM-*` (23: 19 L0 + 4 L1): `CMM-IN-12`..`17`, `CMM-OUT-01`..`07`, `09`..`16`,
  `CMM-ST-07`, `CMM-ST-08`

Known CKB upstream behaviors (`FIND-CH-08`, `FIND-CH-09`, `FIND-CH-10`,
`FIND-CH-12`, `FIND-CH-13`, `FIND-CH-14`, `FIND-02`) are explicitly tagged with
`@pytest.mark.known_ckb_bug(...)`.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import signal
import socket
import struct
import subprocess
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest
import requests
from websocket import create_connection

from framework.chain_asserter import (
    BLOCK_FILTER_KEYS,
    BLOCK_TEMPLATE_KEYS,
    BLOCK_VIEW_BASE_KEYS,
    BLOCK_VIEW_V1_KEYS,
    BLOCK_WITH_CYCLES_KEYS,
    BLOCKCHAIN_INFO_KEYS,
    CONSENSUS_KEYS,
    DEPLOYMENTS_INFO_KEYS,
    DEPLOYMENT_ENTRY_KEYS,
    EPOCH_VIEW_KEYS,
    HEADER_MOLECULE_BYTES,
    HEADER_VIEW_KEYS,
    LIVE_CELL_KEYS,
    TX_AND_WITNESS_PROOF_KEYS,
    TX_PROOF_KEYS,
    U64_MAX,
    ChainAsserter,
    ChainReconcileOptions,
    ChainSnapshot,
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
    assert_wire_int,
    assert_wire_proposal_short_id,
    calc_block_filter_hash,
    calc_cbmt_root,
    calc_epoch_block_primary_reward,
    calc_epoch_block_secondary_issuance,
    calc_median_timestamp,
    compact_to_difficulty,
    reconstruct_cbmt_root,
    unpack_dao_field,
    unpack_epoch_number_with_fraction,
)
from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.chain_builder import (
    DaoFieldStats,
    DaoGenesisContext,
    DaoWithdrawP1Params,
    DaoWithdrawP2Params,
    InputCell,
    OutputSpec,
    PureBlockBuildOptions,
    SHANNON_PER_CKB,
    SideChainBlockOptions,
    TxBuildParams,
    ZERO_H256,
    build_block_from_template_pure,
    build_dao_deposit_tx,
    build_dao_withdraw_p1_tx,
    build_dao_withdraw_p2_tx,
    build_side_chain_block,
    build_transfer_tx,
    build_uncle_from_block,
    calc_extra_hash,
    calc_header_hash,
    calc_proposals_hash,
    calc_script_hash,
    calc_transactions_root,
    calc_tx_hash,
    calc_witness_hash,
    ckb_blake2b_hex,
    collect_block_filter_script_hashes,
    connect_nodes,
    decode_gcs_filter,
    discover_dao_context,
    gcs_contains,
    generate_block_with_template_pure,
    make_output_cell_input,
    mine_block_pure,
    occupied_capacity,
    pack_dao_field,
    pack_epoch_number_with_fraction,
    pack_mol_bytes,
    pack_script,
    proposal_short_id,
    submit_block_without_verify,
    unpack_block,
    unpack_header_208b,
    wait_tx_pool_synced,
    wait_until,
)
from framework.light_fixture import (
    LightNodeOptions,
    assert_jsonrpc_error,
    assert_jsonrpc_result,
    find_free_port,
    light_dev_node,
    wait_rpc_ready,
)
from framework.rpc import RPCClient
from framework.test_node import CkbNode
from test_cases.chain_v2.conftest import CustomNodeSpec, _resolve_chain_config_path

pytestmark = [pytest.mark.domain_chain]

UNKNOWN_H256 = "0x" + "5a" * 32
ALL_FF_H256 = "0x" + "f" * 64
NONEMPTY_CELL_DATA = "0x01020304deadbeef"
SHORT_EPOCH_SPEC: Dict[str, Any] = {
    "params.genesis_epoch_length": 10,
    "params.epoch_duration_target": 80,
    "params.permanent_difficulty_in_dummy": True,
}
PROPOSAL_WINDOW_CLOSEST = 2
PROPOSAL_WINDOW_FARTHEST = 10
FINALIZATION_DELAY = PROPOSAL_WINDOW_FARTHEST + 1


# ---------------------------------------------------------------------------
# Generic Polling, Crypto & Node Lifecycle Helpers (all <= 5 args)
# ---------------------------------------------------------------------------


def _wait_block_filter_ready(
    client: RPCClient, block_hash: str, timeout: float = 15.0
) -> Dict[str, Any]:
    """Poll `get_block_filter(block_hash)` until background Filter catches up."""
    holder: List[Dict[str, Any]] = []

    def _ready() -> bool:
        flt = client.get_block_filter(block_hash)
        if flt is not None:
            holder.append(flt)
            return True
        return False

    wait_until(_ready, timeout=timeout, interval=0.05, desc=f"filter {block_hash[:10]}")
    return holder[-1]


def _wait_tip_and_pool(
    client: RPCClient, min_height: int, timeout: float = 15.0
) -> int:
    """Wait until canonical tip and tx_pool tip both reach `min_height`."""
    wait_until(
        lambda: client.get_tip_block_number() >= min_height
        and wait_tx_pool_synced(client, timeout=timeout) >= min_height,
        timeout=timeout,
        interval=0.05,
        desc=f"tip & tx_pool >= {min_height}",
    )
    return client.get_tip_block_number()


def _wait_node_synced(
    source: RPCClient, target: RPCClient, timeout: float = 20.0
) -> None:
    """Poll until `target` matches `source` canonical tip hash."""
    wait_until(
        lambda: target.get_tip_header()["hash"] == source.get_tip_header()["hash"],
        timeout=timeout,
        interval=0.05,
        desc="peer tip sync",
    )


def _wait_template_proposals(
    client: RPCClient, expected_pids: Sequence[str], timeout: float = 15.0
) -> Dict[str, Any]:
    """Wait until `get_block_template().proposals` contains `expected_pids`."""
    want = set(expected_pids)
    holder: List[Dict[str, Any]] = []

    def _ready() -> bool:
        tpl = client.get_block_template()
        if want.issubset(set(tpl["proposals"])):
            holder.append(tpl)
            return True
        return False

    wait_until(_ready, timeout=timeout, interval=0.05, desc="template proposals")
    return holder[-1]


def _wait_template_txs(
    client: RPCClient, expected_hashes: Sequence[str], timeout: float = 15.0
) -> Dict[str, Any]:
    """Wait until `get_block_template().transactions` contains `expected_hashes`."""
    want = set(expected_hashes)
    holder: List[Dict[str, Any]] = []

    def _ready() -> bool:
        tpl = client.get_block_template()
        if want.issubset({entry["hash"] for entry in tpl["transactions"]}):
            holder.append(tpl)
            return True
        return False

    wait_until(_ready, timeout=timeout, interval=0.05, desc="template txs")
    return holder[-1]


def _wait_template_uncles(
    client: RPCClient, min_count: int, timeout: float = 15.0
) -> Dict[str, Any]:
    """Wait until `get_block_template().uncles` has at least `min_count` items."""
    holder: List[Dict[str, Any]] = []

    def _ready() -> bool:
        tpl = client.get_block_template()
        if len(tpl["uncles"]) >= min_count:
            holder.append(tpl)
            return True
        return False

    wait_until(_ready, timeout=timeout, interval=0.05, desc="template uncles")
    return holder[-1]


def _wait_template_empty(
    client: RPCClient,
    timeout: float = 15.0,
    *,
    min_work_id: Optional[int] = None,
    expected_number: Optional[int] = None,
) -> Dict[str, Any]:
    """Wait until `get_block_template()` reflects an empty pool after `clear_tx_pool`."""
    deadline = time.monotonic() + timeout
    holder: List[Dict[str, Any]] = []

    def _ready() -> bool:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        http_timeout = max(0.2, min(1.0, remaining))
        try:
            tpl = client.call(
                "get_block_template",
                [],
                try_count=1,
                timeout=http_timeout,
                verbose=False,
            )
        except requests.RequestException:
            return False
        if tpl["proposals"] != [] or tpl["transactions"] != []:
            return False
        if expected_number is not None and int(tpl["number"], 16) != expected_number:
            return False
        if min_work_id is not None and int(tpl["work_id"], 16) < min_work_id:
            return False
        holder.append(tpl)
        return True

    wait_until(_ready, timeout=timeout, interval=0.05, desc="empty block template")
    return holder[-1]


def _clear_tx_pool_and_wait_empty_template(
    client: RPCClient, timeout: float = 15.0
) -> Dict[str, Any]:
    """Wait for tip-aligned template, clear tx pool, and wait for rebuilt empty template."""
    expected_num = client.get_tip_block_number() + 1
    holder: List[Dict[str, Any]] = []

    def _tip_aligned() -> bool:
        tpl = client.get_block_template()
        if int(tpl["number"], 16) == expected_num:
            holder.append(tpl)
            return True
        return False

    wait_until(
        _tip_aligned, timeout=timeout, interval=0.05, desc="tip-aligned template"
    )
    prev_work_id = int(holder[-1]["work_id"], 16)
    client.clear_tx_pool()
    return _wait_template_empty(
        client,
        timeout=timeout,
        min_work_id=prev_work_id + 1,
        expected_number=expected_num,
    )


def _strip_block_hashes(block_view: Dict[str, Any]) -> Dict[str, Any]:
    """Remove computed `hash` keys from a `BlockView` to produce a `Block`."""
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
    """Build signed txs with `tx_hash(A) < tx_hash(B)` & `wit_hash(A) > wit_hash(B)`."""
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
        cand = build_transfer_tx(
            TxBuildParams(
                inputs=[low_cell],
                fee=low_fee,
                witnesses=["0x", f"0x{salt:04x}"],
                cell_deps=[secp_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )
        if (
            calc_tx_hash(cand) < calc_tx_hash(high_tx)
            and calc_witness_hash(cand) > high_wit
        ):
            return cand, high_tx
    raise RuntimeError("Failed to find inverted tx_hash/witness_hash pair")


def _pack_mol_table(fields: Sequence[bytes]) -> bytes:
    """Pack raw bytes list as a Molecule table."""
    pos = 4 * (1 + len(fields))
    offsets: List[int] = []
    for item in fields:
        offsets.append(pos)
        pos += len(item)
    return struct.pack(f"<{1 + len(fields)}I", pos, *offsets) + b"".join(fields)


def _build_bad_hash_type_cellbase_witness(valid_lock: Dict[str, str]) -> str:
    """Build Molecule `CellbaseWitness` with invalid `lock.hash_type == 0xff`."""
    lock_bytes = bytearray(pack_script(valid_lock))
    lock_bytes[48] = 0xFF
    return "0x" + _pack_mol_table([bytes(lock_bytes), pack_mol_bytes(b"")]).hex()


def _flip_h256_last_byte(hex_h256: str) -> str:
    """Flip the last byte of a 32-byte lowercase hex string."""
    raw = bytearray(bytes.fromhex(hex_h256[2:]))
    raw[-1] ^= 0x01
    return "0x" + raw.hex()


def _make_simple_tx(
    cell: InputCell, fee: int, secp_dep: Dict[str, Any]
) -> Dict[str, Any]:
    """Construct a signed single-input transfer spending `cell` with `fee`."""
    return build_transfer_tx(
        TxBuildParams(
            inputs=[cell],
            fee=fee,
            cell_deps=[secp_dep],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )


def _calc_expected_dao_for_block_inputs(
    client: RPCClient,
    parent_hash: str,
    header_epoch_hex: str,
    tx_deltas: Tuple[int, int],
) -> str:
    """Independent pure-Python `util/dao` formula computing expected `header.dao`."""
    consensus = client.get_consensus()
    parent_dao = unpack_dao_field(client.get_header(parent_hash, "0x1")["dao"])
    ep_num, idx_in_ep, ep_len = unpack_epoch_number_with_fraction(
        int(header_epoch_hex, 16)
    )
    prim = calc_epoch_block_primary_reward(
        int(consensus["initial_primary_epoch_reward"], 16),
        int(consensus["primary_epoch_reward_halving_interval"], 16),
        (ep_num, ep_len, idx_in_ep),
    )
    sec = calc_epoch_block_secondary_issuance(
        int(consensus["secondary_epoch_reward"], 16), ep_len, idx_in_ep
    )
    u_delta, interest_paid = tx_deltas
    return pack_dao_field(
        DaoFieldStats(
            c_total=parent_dao.c_total + prim + sec,
            ar_accumulated=parent_dao.ar_accumulated
            + (parent_dao.ar_accumulated * sec) // parent_dao.c_total,
            s_secondary=parent_dao.s_secondary
            + sec
            - (sec * parent_dao.u_occupied) // parent_dao.c_total
            - interest_paid,
            u_occupied=parent_dao.u_occupied + u_delta,
        )
    )


def _cellbase_occupied_capacity(tpl: Dict[str, Any]) -> int:
    """Return total occupied capacity of cellbase outputs in `tpl`."""
    cb_data = tpl["cellbase"]["data"]
    return sum(
        occupied_capacity(out, data)
        for out, data in zip(cb_data["outputs"], cb_data["outputs_data"])
    )


def _pid_alive(pid: int) -> bool:
    """Return True if OS process `pid` exists."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _is_port_listening(port: int, host: str = "127.0.0.1") -> bool:
    """Return True only while a TCP listener accepts connections on `(host, port)`."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex((host, port)) == 0


def _process_is_exited_or_zombie(pid: int) -> bool:
    """Return True only when `pid` has definitively exited (absent or zombie).

    Distinguishes real process exit (`ProcessLookupError` from `os.kill(pid, 0)`
    or `ps` stat starting with `'Z'`) from `ps` command unavailability/error
    (which must never falsely mark a live process as exited).
    """
    if not _pid_alive(pid):
        return True
    try:
        proc = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return not _pid_alive(pid)
    if proc.returncode != 0:
        return not _pid_alive(pid)
    stat = proc.stdout.strip()
    if not stat:
        return not _pid_alive(pid)
    return stat.startswith("Z")


@contextmanager
def _graceful_restart_light_node(
    node: CkbNode, timeout: float = 20.0
) -> Iterator[CkbNode]:
    """Stop existing CKB process cleanly and restart in-place with safe cleanup."""
    rpc_port = int(node.rpcUrl.rsplit(":", 1)[1])
    old_pid = node.ckb_pid
    if _pid_alive(old_pid):
        os.kill(old_pid, signal.SIGTERM)
        wait_until(
            lambda: (
                not _is_port_listening(rpc_port, "127.0.0.1")
                and _process_is_exited_or_zombie(old_pid)
            ),
            timeout=10.0,
            interval=0.05,
            desc="graceful CKB process exit and RPC listener close",
        )
    node.ckb_pid = -1
    log_path = Path(node.ckb_dir) / "node_restarted.log"
    with open(log_path, "wb") as log_file:
        proc = subprocess.Popen(
            ["./ckb", "run", "--indexer", "--skip-spec-check"],
            cwd=node.ckb_dir,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        node.ckb_pid = proc.pid
        try:
            wait_rpc_ready(node, timeout=timeout, process=proc)
            yield node
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            node.ckb_pid = -1


def _assert_header_cartesian(client: RPCClient, block_hash: str, num_hex: str) -> None:
    """Verify header `verbosity` in `(None, 0, 1)` matches across hash/number RPCs."""
    hdr_v1 = assert_header_view_schema(client.get_header(block_hash, "0x1"), block_hash)
    hdr_v0 = client.get_header(block_hash, "0x0")
    assert isinstance(hdr_v0, str) and len(bytes.fromhex(hdr_v0[2:])) == 208
    assert unpack_header_208b(bytes.fromhex(hdr_v0[2:]), include_hash=True) == hdr_v1
    for h_verb in (None, "0x0", "0x1"):
        expected = hdr_v0 if h_verb == "0x0" else hdr_v1
        assert client.get_header(block_hash, h_verb) == expected
        assert client.get_header_by_number(num_hex, h_verb) == expected


def _assert_block_cartesian_matrix(
    client: RPCClient,
    block_hash: str,
    block_number: int,
    expect_no_verify: bool = False,
) -> None:
    """Verify full `(verbosity, with_cycles)` cartesian product for block & header RPCs."""
    num_hex = hex(block_number)
    base_v2 = assert_block_view_schema(
        client.get_block(block_hash, "0x2", False), block_hash
    )
    base_v0 = client.get_block(block_hash, "0x0", False)
    assert isinstance(base_v0, str)
    assert unpack_block(bytes.fromhex(base_v0[2:]), include_hashes=True) == base_v2

    exp_cycles = assert_block_with_cycles_schema(
        client.get_block(block_hash, "0x2", True)
    )["cycles"]
    if expect_no_verify:
        assert exp_cycles is None
    elif block_number == 0 or len(base_v2["transactions"]) == 1:
        assert exp_cycles == []
    else:
        assert (
            isinstance(exp_cycles, list)
            and len(exp_cycles) == len(base_v2["transactions"]) - 1
        )

    for verb in (None, "0x0", "0x2"):
        for with_cyc in (None, False, True):
            r_hash = client.get_block(block_hash, verb, with_cyc)
            assert r_hash == client.get_block_by_number(num_hex, verb, with_cyc)
            exp_blk = base_v0 if verb == "0x0" else base_v2
            if with_cyc is True:
                assert_block_with_cycles_schema(r_hash)
                assert r_hash == {"block": exp_blk, "cycles": exp_cycles}
            else:
                assert r_hash == exp_blk
    _assert_header_cartesian(client, block_hash, num_hex)


def _assert_submit_err(
    client: RPCClient, block: Dict[str, Any], expected_reason: str
) -> Dict[str, Any]:
    """Assert `submit_block` rejects `block` with code `-3` matching `expected_reason`."""
    err = assert_jsonrpc_error(client.call_full("submit_block", ["0x0", block]), -3)
    combined = f"{err.get('message', '')} {err.get('data', '')}"
    assert re.search(
        expected_reason, combined, re.IGNORECASE
    ), f"submit_block error did not match /{expected_reason}/i: {err!r}"
    return err


def _assert_header_rejection_cases(
    client: RPCClient, base_tpl: Dict[str, Any], base_ts: int
) -> None:
    """Assert `HeaderVerifier` rejections (`CMM-IN-12(b)(c)` & `CMM-IN-13(a)-(e)`)."""
    tip_num = client.get_tip_block_number()
    med_ts = int(client.get_block_median_time(client.get_tip_header("0x1")["hash"]), 16)
    base_blk = build_block_from_template_pure(
        base_tpl, PureBlockBuildOptions(False, False, False, timestamp_ms=base_ts)
    )

    # CMM-IN-12(b)(c): unknown parent (orphan) & compact number="0x0" blocks
    orphan = deepcopy(base_blk)
    orphan["header"]["parent_hash"] = UNKNOWN_H256
    _assert_submit_err(
        client,
        orphan,
        (
            rf"Block\(UnknownParent\(UnknownParentError\("
            rf"parent_hash: Byte32\({re.escape(UNKNOWN_H256)}\)"
        ),
    )

    compact_gen = deepcopy(base_blk)
    compact_gen["header"] = deepcopy(
        _strip_block_hashes(client.get_block_by_number("0x0", "0x2", False))["header"]
    )
    compact_gen["transactions"][0]["inputs"][0]["since"] = "0x0"
    compact_gen["extension"] = None
    zero_parent_re = (
        rf"Block\(UnknownParent\(UnknownParentError\(parent_hash: "
        rf"Byte32\({re.escape(ZERO_H256)}\)"
    )
    _assert_submit_err(client, compact_gen, zero_parent_re)
    compact_gen["header"]["nonce"] = "0x99"
    _assert_submit_err(client, compact_gen, zero_parent_re)

    # CMM-IN-13(a)-(e): number, epoch malformed/non-continuous, timestamp too old/new
    epoch_parts = unpack_epoch_number_with_fraction(int(base_tpl["epoch"], 16))
    prev_ts = max(0, med_ts - 1)
    bad_headers = (
        (
            {"number": hex(tip_num + 2)},
            rf"Header\(Number\(NumberError\(expected: {tip_num + 1}, actual: {tip_num + 2}\)\)\)",
        ),
        (
            {"number": hex(tip_num)},
            rf"Header\(Number\(NumberError\(expected: {tip_num + 1}, actual: {tip_num}\)\)\)",
        ),
        ({"epoch": "0x1"}, r"Header\(Epoch\(Malformed\(value: 1\(0/0\)\)\)\)"),
        (
            {"epoch": "0x20002000001"},
            r"Header\(Epoch\(Malformed\(value: 1\(2/2\)\)\)\)",
        ),
        (
            {
                "epoch": hex(
                    pack_epoch_number_with_fraction(
                        epoch_parts[0],
                        (epoch_parts[1] + 2) % epoch_parts[2],
                        epoch_parts[2],
                    )
                )
            },
            r"Header\(Epoch\(NonContinuous\(",
        ),
        (
            {"timestamp": hex(med_ts)},
            rf"Header\(Timestamp\(BlockTimeTooOld\(min: {med_ts}, actual: {med_ts}\)\)\)",
        ),
        (
            {"timestamp": hex(prev_ts)},
            rf"Header\(Timestamp\(BlockTimeTooOld\(min: {med_ts}, actual: {prev_ts}\)\)\)",
        ),
        (
            {"timestamp": hex(int(time.time() * 1000) + 25_000)},
            r"Header\(Timestamp\(BlockTimeTooNew\(",
        ),
    )
    for patches, reason_re in bad_headers:
        mut = deepcopy(base_blk)
        mut["header"].update(patches)
        _assert_submit_err(client, mut, reason_re)


def _assert_cellbase_field_rejections(
    client: RPCClient, base_blk: Dict[str, Any]
) -> None:
    """Assert cellbase outputs/data/type/witness/since rejections (`CMM-IN-14(c)-(h)`)."""
    cb_tx = base_blk["transactions"][0]
    cb_lock = cb_tx["outputs"][0]["lock"]

    two_out = deepcopy(base_blk)
    two_out["transactions"][0]["outputs"].append(deepcopy(cb_tx["outputs"][0]))
    two_out["transactions"][0]["outputs_data"].append("0x")
    _assert_submit_err(client, two_out, r"Block\(Cellbase\(InvalidOutputQuantity\)\)")

    len_mis = deepcopy(base_blk)
    len_mis["transactions"][0]["outputs_data"] = []
    _assert_submit_err(client, len_mis, r"Block\(Cellbase\(InvalidOutputQuantity\)\)")

    nonempty_data = deepcopy(base_blk)
    nonempty_data["transactions"][0]["outputs_data"] = ["0x01"]
    _assert_submit_err(client, nonempty_data, r"Block\(Cellbase\(InvalidOutputData\)\)")

    with_type = deepcopy(base_blk)
    with_type["transactions"][0]["outputs"][0]["type"] = dict(cb_lock)
    _assert_submit_err(client, with_type, r"Block\(Cellbase\(InvalidTypeScript\)\)")

    for bad_wits, reason_re in (
        ([], r"Block\(Cellbase\(InvalidQuantity\)\)"),
        (["0xdeadbeef"], r"Block\(Cellbase\(InvalidWitness\)\)"),
        (
            [_build_bad_hash_type_cellbase_witness(cb_lock)],
            r"Block\(Cellbase\(InvalidWitness\)\)",
        ),
    ):
        bad_w = deepcopy(base_blk)
        bad_w["transactions"][0]["witnesses"] = bad_wits
        _assert_submit_err(client, bad_w, reason_re)

    bad_since = deepcopy(base_blk)
    bad_since["transactions"][0]["inputs"][0]["since"] = hex(
        int(base_blk["header"]["number"], 16) + 1
    )
    _assert_submit_err(client, bad_since, r"Block\(Cellbase\(InvalidInput\)\)")


def _assert_block_verifier_rejections(
    client: RPCClient,
    base_tpl: Dict[str, Any],
    base_ts: int,
    sample_tx: Dict[str, Any],
) -> None:
    """Assert non-contextual `CellbaseVerifier` & `DuplicateVerifier` (`CMM-IN-14`)."""
    base_blk = build_block_from_template_pure(
        base_tpl, PureBlockBuildOptions(False, False, False, timestamp_ms=base_ts)
    )
    cb_tx = base_blk["transactions"][0]

    for bad_txs, reason_re in (
        ([], r"Block\(Cellbase\(InvalidQuantity\)\)"),
        (
            [cb_tx, {**deepcopy(cb_tx), "witnesses": ["0x"]}],
            r"Block\(Cellbase\(InvalidQuantity\)\)",
        ),
        ([sample_tx, cb_tx], r"Block\(Cellbase\(InvalidPosition\)\)"),
        ([cb_tx, sample_tx, sample_tx], r"Block\(CommitTransactionDuplicate\("),
    ):
        mut = deepcopy(base_blk)
        mut["transactions"] = bad_txs
        _assert_submit_err(client, mut, reason_re)

    dup_prop = deepcopy(base_blk)
    pid = proposal_short_id(calc_tx_hash(sample_tx))
    dup_prop["proposals"] = [pid, pid]
    _assert_submit_err(client, dup_prop, r"Block\(ProposalTransactionDuplicate\(")
    _assert_cellbase_field_rejections(client, base_blk)


def _assert_uncle_verifier_rejections(
    client: RPCClient,
    base_tpl: Dict[str, Any],
    base_ts: int,
    epoch0_uncle_blk: Dict[str, Any],
) -> None:
    """Assert all 9 `UnclesBodyVerifier` & `UnclesVerifier` rejections (`CMM-IN-15`)."""
    tip_num = client.get_tip_block_number()
    parent_for_u = client.get_block_hash(hex(tip_num - 2))
    side_uncles = [
        build_uncle_from_block(
            build_side_chain_block(
                client, parent_for_u, SideChainBlockOptions(nonce=hex(0x300 + idx))
            )
        )
        for idx in range(3)
    ]

    def _submit_uncles(uncles: List[Dict[str, Any]], reason_re: str) -> None:
        blk = build_block_from_template_pure(
            base_tpl, PureBlockBuildOptions(False, False, False, timestamp_ms=base_ts)
        )
        blk["uncles"] = uncles
        blk["header"]["extra_hash"] = calc_extra_hash(uncles, blk.get("extension"))
        _assert_submit_err(client, blk, reason_re)

    _submit_uncles(side_uncles, r"Block\(Uncles\(OverCount\(max: 2, actual: 3\)\)\)")

    u_many = deepcopy(side_uncles[0])
    u_many["proposals"] = [f"0x{i:020x}" for i in range(1501)]
    u_many["header"]["proposals_hash"] = calc_proposals_hash(u_many["proposals"])
    _submit_uncles([u_many], r"Block\(Uncles\(ExceededMaximumProposalsLimit\)\)")

    u_bad_ph = deepcopy(side_uncles[0])
    u_bad_ph["proposals"] = ["0x" + "ab" * 10]
    _submit_uncles([u_bad_ph], r"Block\(Uncles\(ProposalsHash\)\)")

    u_dup_p = deepcopy(side_uncles[0])
    u_dup_p["proposals"] = ["0x" + "cd" * 10, "0x" + "cd" * 10]
    u_dup_p["header"]["proposals_hash"] = calc_proposals_hash(u_dup_p["proposals"])
    _submit_uncles([u_dup_p], r"Block\(Uncles\(ProposalDuplicate\)\)")

    for patch, reason_re in (
        ({"compact_target": "0x20020000"}, r"Block\(Uncles\(InvalidTarget\)\)"),
        ({"number": base_tpl["number"]}, r"Block\(Uncles\(InvalidNumber\)\)"),
        ({"parent_hash": UNKNOWN_H256}, r"Block\(Uncles\(DescendantLimit\)\)"),
    ):
        mut_u = deepcopy(side_uncles[0])
        mut_u["header"].update(patch)
        _submit_uncles([mut_u], reason_re)

    _submit_uncles(
        [build_uncle_from_block(epoch0_uncle_blk)],
        r"Block\(Uncles\(InvalidDifficultyEpoch\)\)",
    )
    _submit_uncles(
        [side_uncles[0], deepcopy(side_uncles[0])],
        r"Block\(Uncles\(Duplicate\(Byte32\(",
    )
    canon_blk = client.get_block_by_number(hex(tip_num - 1), "0x2", False)
    _submit_uncles(
        [build_uncle_from_block(canon_blk)],
        r"Block\(Uncles\(DoubleInclusion\(Byte32\(",
    )


def _assert_proposed_contextual_tx_rejections(
    client: RPCClient,
    prop_tpl: Dict[str, Any],
    prop_ts: int,
    proposed_cases: Sequence[Tuple[Dict[str, Any], str, bool]],
) -> None:
    """Assert proposed-window tx rejections hit their target verifier (`CMM-IN-16`)."""
    for bad_tx, reason_re, recalc_dao in proposed_cases:
        tpl_use = deepcopy(prop_tpl)
        if recalc_dao:
            tpl_use["transactions"] = [
                {
                    "data": bad_tx,
                    "hash": calc_tx_hash(bad_tx),
                    "depends": None,
                    "cycles": "0x0",
                    "fee": "0x1388",
                    "required": False,
                }
            ]
            tpl_use["dao"] = client.calculate_dao_field(tpl_use)
        blk_tx = build_block_from_template_pure(
            tpl_use,
            PureBlockBuildOptions(
                include_transactions=recalc_dao,
                include_proposals=False,
                include_uncles=False,
                extra_transactions=() if recalc_dao else (bad_tx,),
                timestamp_ms=prop_ts,
            ),
        )
        _assert_submit_err(client, blk_tx, reason_re)


def _assert_contextual_verifier_rejections(
    client: RPCClient,
    base_tpl: Dict[str, Any],
    base_ts: int,
    unproposed_tx: Dict[str, Any],
) -> None:
    """Assert `ContextualBlockVerifier` rejections (`CMM-IN-16`)."""
    base_blk = build_block_from_template_pure(
        base_tpl, PureBlockBuildOptions(False, False, False, timestamp_ms=base_ts)
    )
    blk_dao = deepcopy(base_blk)
    blk_dao["header"]["dao"] = _flip_h256_last_byte(blk_dao["header"]["dao"])
    _assert_submit_err(client, blk_dao, r"Block\(InvalidDAO\(")

    orig_cap = int(base_blk["transactions"][0]["outputs"][0]["capacity"], 16)
    for delta in (1, -1):
        blk_rew = deepcopy(base_blk)
        blk_rew["transactions"][0]["outputs"][0]["capacity"] = hex(orig_cap + delta)
        _assert_submit_err(client, blk_rew, r"Block\(Cellbase\(InvalidRewardAmount\)\)")
    blk_lock = deepcopy(base_blk)
    blk_lock["transactions"][0]["outputs"][0]["lock"]["args"] = "0x" + "99" * 20
    _assert_submit_err(client, blk_lock, r"Block\(Cellbase\(InvalidRewardTarget\)\)")

    valid_ext = base_blk["extension"]
    assert isinstance(valid_ext, str) and len(bytes.fromhex(valid_ext[2:])) == 32
    for bad_ext, ext_reason in (
        (None, r"Block\(NoBlockExtension\("),
        ("0x", r"Block\(EmptyBlockExtension\("),
        ("0x" + "aa" * 31, r"Block\(InvalidBlockExtension\("),
        ("0x" + "bb" * 97, r"Block\(ExceededMaximumBlockExtensionBytes\("),
        (_flip_h256_last_byte(valid_ext), r"Block\(InvalidChainRoot\("),
    ):
        blk_ext = deepcopy(base_blk)
        blk_ext["extension"] = bad_ext
        _assert_submit_err(client, blk_ext, ext_reason)

    blk_unprop = build_block_from_template_pure(
        base_tpl,
        PureBlockBuildOptions(
            False,
            False,
            False,
            extra_transactions=[unproposed_tx],
            timestamp_ms=base_ts,
        ),
    )
    _assert_submit_err(client, blk_unprop, r"Block\(Commit\(Invalid\)\)")


# ---------------------------------------------------------------------------
# Module-Scoped Linear State Machine Fixture (Single Node, Height 0 -> 40 -> +180ep)
# ---------------------------------------------------------------------------


@dataclass
class LifecycleEnv:  # pylint: disable=too-many-instance-attributes
    """Shared linear state machine on ONE lightweight short-epoch dev node."""

    node: CkbNode = field(repr=False)
    client: RPCClient = field(repr=False)
    asserter: ChainAsserter = field(repr=False)
    dao_ctx: DaoGenesisContext = field(repr=False)
    base_ts: int
    timestamps: Dict[int, int] = field(default_factory=dict, repr=False)
    wallet_cells: List[InputCell] = field(default_factory=list, repr=False)
    state_snaps: Dict[str, ChainSnapshot] = field(default_factory=dict, repr=False)
    phase: int = 0
    genesis_hash: str = ""
    genesis_consensus: Dict[str, Any] = field(default_factory=dict, repr=False)
    split_tx: Dict[str, Any] = field(default_factory=dict, repr=False)
    split_tx_hash: str = ""
    split_block_hash: str = ""
    side_u1_block: Dict[str, Any] = field(default_factory=dict, repr=False)
    side_u1_hash: str = ""
    epoch0_uncle_block: Dict[str, Any] = field(default_factory=dict, repr=False)
    h5_hash: str = ""
    h6_hash: str = ""
    h7_hash: str = ""
    h7_txs: Dict[str, Dict[str, Any]] = field(default_factory=dict, repr=False)
    inv_pair: Tuple[str, str] = ("", "")
    dao_dep1_tx: Dict[str, Any] = field(default_factory=dict, repr=False)
    dao_dep1_hash: str = ""
    dao_dep1_block_hash: str = ""
    dao_dep1_block_num: int = 0
    dao_dep1_cell: Optional[InputCell] = field(default=None, repr=False)
    dao_p1_same_tx: Dict[str, Any] = field(default_factory=dict, repr=False)
    dao_p1_same_hash: str = ""
    dao_p1_same_block_hash: str = ""
    dao_p1_same_cell: Optional[InputCell] = field(default=None, repr=False)
    spent_input_ref_tx: Dict[str, Any] = field(default_factory=dict, repr=False)

    def alloc_cell(self) -> InputCell:
        """Pop the next unspent wallet cell from the pre-split UTXO pool."""
        assert self.wallet_cells, "LifecycleEnv wallet_cells exhausted"
        return self.wallet_cells.pop(0)

    def next_linear_ts(self) -> int:
        """Return strictly monotonic wall-safe timestamp for the next height."""
        return self.base_ts + (self.client.get_tip_block_number() + 1) * 1000

    def mine_linear(
        self, options: Optional[PureBlockBuildOptions] = None
    ) -> Tuple[int, str]:
        """Mine next canonical block with controlled monotonic timestamp."""
        next_h = self.client.get_tip_block_number() + 1
        ts_ms = (
            options.timestamp_ms
            if (options is not None and options.timestamp_ms is not None)
            else self.base_ts + next_h * 1000
        )
        base_opts = options or PureBlockBuildOptions(False, False, False)
        merged = PureBlockBuildOptions(
            include_transactions=base_opts.include_transactions,
            include_proposals=base_opts.include_proposals,
            include_uncles=base_opts.include_uncles,
            extra_transactions=base_opts.extra_transactions,
            extra_proposals=base_opts.extra_proposals,
            extra_uncles=base_opts.extra_uncles,
            version=base_opts.version,
            timestamp_ms=ts_ms,
            nonce=base_opts.nonce,
            dao=base_opts.dao,
            extension=base_opts.extension,
            keep_template_extension=base_opts.keep_template_extension,
            use_zero_roots=base_opts.use_zero_roots,
            cellbase_witness_message=base_opts.cellbase_witness_message,
            cellbase_lock=base_opts.cellbase_lock,
        )
        blk_hash = mine_block_pure(self.client, merged)
        _wait_block_filter_ready(self.client, blk_hash)
        self.timestamps[next_h] = ts_ms
        if next_h == 37:
            self.state_snaps["h37"] = self.asserter.capture()
        return next_h, blk_hash

    def build_split_tx(self) -> Tuple[Dict[str, Any], int]:
        """Build 40-cell wallet split tx with out[0] empty & out[1] non-empty data."""
        acct = self.dao_ctx.dev_ctx.account1_cell
        split_n = 40
        chunk_cap = 100_000 * SHANNON_PER_CKB
        data_cap = 1_000 * SHANNON_PER_CKB
        fee = 10_000
        change_cap = acct.capacity - (2 * data_cap) - (split_n * chunk_cap) - fee
        outputs = [
            OutputSpec(data_cap, acct.lock, data="0x"),
            OutputSpec(data_cap, acct.lock, data=NONEMPTY_CELL_DATA),
            *(OutputSpec(chunk_cap, acct.lock) for _ in range(split_n)),
            OutputSpec(change_cap, acct.lock),
        ]
        split_tx = build_transfer_tx(
            TxBuildParams(
                inputs=[acct],
                fee=fee,
                outputs=outputs,
                cell_deps=[self.dao_ctx.dev_ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )
        return split_tx, split_n

    def seed_h5_to_h7_blocks(self) -> None:
        """Create H=5 (uncle+proposals), H=6 (dup proposal), and H=7 (7 txs)."""
        secp_dep = self.dao_ctx.dev_ctx.secp256k1_dep_group
        tx_inv_a, tx_inv_b = _build_inverted_order_pair(
            self.alloc_cell(), self.alloc_cell(), secp_dep
        )
        self.inv_pair = (calc_tx_hash(tx_inv_a), calc_tx_hash(tx_inv_b))
        tx_dao_dep = build_dao_deposit_tx(
            dao_ctx=self.dao_ctx,
            source_cell=self.alloc_cell(),
            deposit_capacity=50_000 * SHANNON_PER_CKB,
            fee=5_000,
            private_key=ACCOUNT_PRIVATE_1,
        )
        self.h7_txs = {
            "f1": _make_simple_tx(self.alloc_cell(), 1001, secp_dep),
            "f2": _make_simple_tx(self.alloc_cell(), 1002, secp_dep),
            "f3": _make_simple_tx(self.alloc_cell(), 1003, secp_dep),
            "uncle_prop": _make_simple_tx(self.alloc_cell(), 1004, secp_dep),
            "dao_dep": tx_dao_dep,
            "inv_a": tx_inv_a,
            "inv_b": tx_inv_b,
        }
        self.spent_input_ref_tx = self.h7_txs["f1"]

        self.side_u1_block = build_side_chain_block(
            self.client,
            self.client.get_block_hash("0x3"),
            SideChainBlockOptions(
                nonce="0x101",
                extra_proposals=[
                    proposal_short_id(calc_tx_hash(self.h7_txs["uncle_prop"]))
                ],
            ),
        )
        self.side_u1_hash = self.client.submit_block("0x0", self.side_u1_block)

        main_pids = [
            proposal_short_id(calc_tx_hash(tx))
            for key, tx in self.h7_txs.items()
            if key != "uncle_prop"
        ]
        blk5_num, self.h5_hash = self.mine_linear(
            PureBlockBuildOptions(
                False,
                False,
                False,
                extra_uncles=[self.side_u1_block],
                extra_proposals=main_pids,
            )
        )
        assert blk5_num == 5
        blk6_num, self.h6_hash = self.mine_linear(
            PureBlockBuildOptions(
                False,
                False,
                False,
                extra_proposals=[proposal_short_id(calc_tx_hash(self.h7_txs["f1"]))],
            )
        )
        assert blk6_num == 6
        blk7_num, self.h7_hash = self.mine_linear(
            PureBlockBuildOptions(
                False, False, False, extra_transactions=list(self.h7_txs.values())
            )
        )
        assert blk7_num == 7
        self.dao_dep1_tx = tx_dao_dep
        self.dao_dep1_hash = calc_tx_hash(tx_dao_dep)
        self.dao_dep1_block_hash = self.h7_hash
        self.dao_dep1_block_num = 7
        self.dao_dep1_cell = make_output_cell_input(tx_dao_dep, 0)

    def ensure_phase1(self) -> None:
        """Advance linear chain from Height 0 through Height 7."""
        if self.phase >= 1:
            return
        blk1_num, _ = self.mine_linear()
        assert blk1_num == 1
        self.state_snaps["h1"] = self.asserter.capture()
        self.split_tx, split_n = self.build_split_tx()
        self.split_tx_hash = self.client.send_transaction(self.split_tx, "passthrough")
        _wait_template_proposals(self.client, [proposal_short_id(self.split_tx_hash)])
        self.mine_linear(PureBlockBuildOptions(False, True, False))
        self.mine_linear(PureBlockBuildOptions(False, False, False))
        _wait_template_txs(self.client, [self.split_tx_hash])
        blk4_num, self.split_block_hash = self.mine_linear(
            PureBlockBuildOptions(True, False, False)
        )
        assert blk4_num == 4
        self.wallet_cells = [
            make_output_cell_input(self.split_tx, idx) for idx in range(2, 2 + split_n)
        ]
        self.seed_h5_to_h7_blocks()
        self.phase = 1

    def ensure_phase2_epoch1_and_delay(self) -> None:
        """Advance linear chain from H=7 through H=12 (Epoch 0->1 & econ delay)."""
        self.ensure_phase1()
        if self.phase >= 2:
            return
        blk8_num, _ = self.mine_linear(
            PureBlockBuildOptions(False, False, False, use_zero_roots=True)
        )
        assert blk8_num == 8
        self.epoch0_uncle_block = build_side_chain_block(
            self.client,
            self.client.get_block_hash("0x7"),
            SideChainBlockOptions(nonce="0x209"),
        )
        self.client.submit_block("0x0", self.epoch0_uncle_block)
        blk9_num, _ = self.mine_linear()
        assert blk9_num == 9
        self.state_snaps["h9"] = self.asserter.capture()
        blk10_num, _ = self.mine_linear()
        assert blk10_num == 10
        self.state_snaps["h10"] = self.asserter.capture()
        self.mine_linear()
        self.mine_linear()
        self.phase = 2


@pytest.fixture(scope="module", name="lifecycle_env")
def fixture_lifecycle_env(request: pytest.FixtureRequest) -> Iterator[LifecycleEnv]:
    """Module-scoped single short-epoch dev node starting cleanly at Height 0."""
    with ExitStack() as stack:
        cfg_path = _resolve_chain_config_path(stack, "dev", SHORT_EPOCH_SPEC)
        options = LightNodeOptions(
            name="chain_v2_lifecycle",
            premine_blocks=0,
            wait_indexer=True,
            config_path=cfg_path,
        )
        node = stack.enter_context(
            light_dev_node(options=options, keep_logs_on_error=True, request=request)
        )
        client = node.getClient()
        asserter = ChainAsserter(client)
        genesis_hash = client.get_block_hash("0x0")
        _wait_block_filter_ready(client, genesis_hash)
        env = LifecycleEnv(
            node=node,
            client=client,
            asserter=asserter,
            dao_ctx=discover_dao_context(client),
            base_ts=int(time.time() * 1000) - 90_000,
            timestamps={
                0: int(client.get_header(genesis_hash, "0x1")["timestamp"], 16)
            },
            genesis_hash=genesis_hash,
            genesis_consensus=client.get_consensus(),
        )
        env.state_snaps["h0"] = asserter.capture()
        yield env


# ---------------------------------------------------------------------------
# Phase 0 Helpers & Test (Height 0)
# ---------------------------------------------------------------------------


def _assert_genesis_consensus_values(
    cons: Dict[str, Any], genesis_blk: Dict[str, Any]
) -> None:
    """Verify all 24 dev-chain `get_consensus` fields against genesis block."""
    assert set(cons.keys()) == CONSENSUS_KEYS
    cb_outs = genesis_blk["transactions"][0]["outputs"]
    expected_pairs = (
        ("id", "ckb_dev"),
        ("genesis_hash", genesis_blk["header"]["hash"]),
        (
            "secp256k1_blake160_sighash_all_type_hash",
            calc_script_hash(cb_outs[1]["type"]),
        ),
        ("dao_type_hash", calc_script_hash(cb_outs[2]["type"])),
        (
            "secp256k1_blake160_multisig_all_type_hash",
            calc_script_hash(cb_outs[4]["type"]),
        ),
        ("max_uncles_num", "0x2"),
        ("tx_proposal_window", {"closest": "0x2", "farthest": "0xa"}),
        ("proposer_reward_ratio", {"numer": "0x4", "denom": "0xa"}),
        ("orphan_rate_target", {"numer": "0x1", "denom": "0x28"}),
        ("median_time_block_count", "0x25"),
        ("max_block_bytes", "0x91c08"),
        ("max_block_proposals_limit", "0x5dc"),
        ("max_block_cycles", "0x2540be400"),
        ("epoch_duration_target", "0x50"),
        ("block_version", "0x0"),
        ("tx_version", "0x0"),
        ("permanent_difficulty_in_dummy", True),
    )
    for key, val in expected_pairs:
        assert cons[key] == val, f"consensus.{key} mismatch: {cons[key]!r} != {val!r}"
    assert cons["type_id_code_hash"].endswith("545950455f4944")
    assert cons["cellbase_maturity"] in ("0x0", "0x10000000000")
    assert unpack_epoch_number_with_fraction(int(cons["cellbase_maturity"], 16))[0] == 0


def _assert_genesis_headers_and_template(
    client: RPCClient, snap0: ChainSnapshot, cons: Dict[str, Any]
) -> None:
    """Verify genesis HeaderView (12k), 208B v=0 struct, & Height 0 template (16k)."""
    gen_hash = cons["genesis_hash"]
    for hdr_obj in (
        client.get_header(gen_hash),
        client.get_header(gen_hash, "0x1"),
        client.get_header_by_number("0x0", "0x1"),
        client.get_tip_header("0x1"),
    ):
        assert_header_view_schema(hdr_obj, gen_hash)
        assert set(hdr_obj.keys()) == HEADER_VIEW_KEYS
        assert hdr_obj["parent_hash"] == ZERO_H256 and hdr_obj["number"] == "0x0"

    v0_hdr = client.get_header(gen_hash, "0x0")
    assert v0_hdr == client.get_header_by_number("0x0", "0x0")
    assert v0_hdr == client.get_tip_header("0x0")
    raw_208 = assert_wire_hex_bytes(v0_hdr, "genesis_header.v0")
    assert len(raw_208) == HEADER_MOLECULE_BYTES and len(v0_hdr) == 418
    assert unpack_header_208b(raw_208, include_hash=True) == snap0.tip_header
    assert ckb_blake2b_hex(raw_208) == snap0.tip_header["hash"]

    tpl0 = assert_block_template_schema(client.get_block_template())
    assert set(tpl0.keys()) == BLOCK_TEMPLATE_KEYS
    assert tpl0["number"] == "0x1" and tpl0["parent_hash"] == gen_hash
    assert tpl0["bytes_limit"] == "0x91c08"
    assert tpl0["cycles_limit"] == cons["max_block_cycles"]
    assert tpl0["uncles_count_limit"] == "0x2"
    assert tpl0["cellbase"]["cycles"] is None
    assert tpl0["cellbase"]["data"]["inputs"][0]["since"] == "0x1"
    assert (
        isinstance(tpl0["extension"], str)
        and len(bytes.fromhex(tpl0["extension"][2:])) == 32
    )


# TEST-MAP: CES-OUT-01
# TEST-MAP: CES-OUT-02
# TEST-MAP: CES-OUT-07
# TEST-MAP: CES-OUT-08
# TEST-MAP: CES-OUT-12
# TEST-MAP: CES-OUT-13
# TEST-MAP: CES-OUT-18
# TEST-MAP: CES-OUT-19
# TEST-MAP: CES-OUT-20
# TEST-MAP: CES-OUT-22
# TEST-MAP: CES-OUT-23
# TEST-MAP: CES-OUT-24
# TEST-MAP: CBH-OUT-08
# TEST-MAP: CBH-OUT-09
# TEST-MAP: CMM-OUT-01
# TEST-MAP: CPD-OUT-17
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-CH-12", "FIND-CH-13")
@pytest.mark.atomic_ids(
    "CES-OUT-01",
    "CES-OUT-02",
    "CES-OUT-07",
    "CES-OUT-08",
    "CES-OUT-12",
    "CES-OUT-13",
    "CES-OUT-18",
    "CES-OUT-19",
    "CES-OUT-20",
    "CES-OUT-22",
    "CES-OUT-23",
    "CES-OUT-24",
    "CBH-OUT-08",
    "CBH-OUT-09",
    "CMM-OUT-01",
    "CPD-OUT-17",
)
def test_l0_phase0_genesis_anchor_and_consensus(lifecycle_env: LifecycleEnv) -> None:
    """1. 在高度 0 读取链快照，对照创世区块与共识，确认没有经济状态。
    2. 核对初始同步、空警报、部署信息和创世头字段。

    Locks upstream behaviors:
    - `FIND-CH-12` (`blockchain.mol:84-87`): `Header` v=0 is a fixed 208B struct
      (418 chars), not a Molecule table.
    - `FIND-CH-13` (`rpc/src/module/stats.rs:111-115`): at Height 0,
      `tip.epoch == "0x0"` while `blockchain_info.epoch == hex(length << 40)`.
    """
    # 1. 在高度 0 读取链快照，对照创世区块与共识，确认没有经济状态。
    client = lifecycle_env.client
    snap0 = lifecycle_env.state_snaps["h0"]
    lifecycle_env.asserter.assert_all(snap0, ChainReconcileOptions(sample_heights=(0,)))

    cur_ep = assert_epoch_view_schema(snap0.current_epoch)
    assert set(cur_ep.keys()) == EPOCH_VIEW_KEYS
    assert cur_ep == assert_epoch_view_schema(client.get_epoch_by_number("0x0"))
    assert (cur_ep["number"], cur_ep["start_number"], cur_ep["length"]) == (
        "0x0",
        "0x0",
        "0xa",
    )
    assert cur_ep["compact_target"] == snap0.tip_header["compact_target"]
    assert client.get_epoch_by_number("0x1") is None

    cons = assert_consensus_schema(snap0.consensus)
    genesis_blk = assert_block_view_schema(
        client.get_block_by_number("0x0", "0x2", False), lifecycle_env.genesis_hash
    )
    _assert_genesis_consensus_values(cons, genesis_blk)
    assert client.get_block_economic_state(lifecycle_env.genesis_hash) is None
    assert snap0.tip_median_time == int(genesis_blk["header"]["timestamp"], 16) == 0

    # 2. 核对初始同步、空警报、部署信息和创世头字段。
    info = assert_blockchain_info_schema(snap0.blockchain_info)
    assert set(info.keys()) == BLOCKCHAIN_INFO_KEYS
    assert info["chain"] == cons["id"] and snap0.tip_header["epoch"] == "0x0"
    assert int(info["epoch"], 16) == (10 << 40)
    assert int(info["difficulty"], 16) == compact_to_difficulty(
        int(snap0.tip_header["compact_target"], 16)
    )
    assert int(info["median_time"], 16) == snap0.tip_median_time
    assert info["is_initial_block_download"] is True and info["alerts"] == []

    depls = assert_deployments_info_schema(snap0.deployments_info)
    assert set(depls.keys()) == DEPLOYMENTS_INFO_KEYS
    assert depls["hash"] == lifecycle_env.genesis_hash and depls["epoch"] == "0x0"
    lc_dep = depls["deployments"]["light_client"]
    assert set(lc_dep.keys()) == DEPLOYMENT_ENTRY_KEYS
    assert_wire_int(lc_dep["bit"], "light_client.bit", 0, 28)

    _assert_genesis_headers_and_template(client, snap0, cons)


# ---------------------------------------------------------------------------
# Phase 1 Helpers & Test (H=1..7)
# ---------------------------------------------------------------------------


def _assert_pool_live_cell_find_ch_09(
    env: LifecycleEnv, split_hash: str, exp_nonempty_hash: str
) -> None:
    """Verify `CPD-OUT-01`/`03`/`04` (`FIND-CH-09`) across Pending -> Gap -> Proposed."""
    client = env.client
    for stage_idx, expected_status in enumerate(("pending", "gap", "proposed")):
        assert (
            client.get_pool_tx_detail_info(split_hash)["entry_status"]
            == expected_status
        )
        tx_st = client.get_transaction(split_hash, "0x2", False)["tx_status"]["status"]
        assert tx_st == ("pending" if expected_status == "gap" else expected_status)
        for inc_flag in (None, False):
            unk = assert_live_cell_schema(
                client.get_live_cell_with_include_tx_pool(
                    "0x1", split_hash, True, inc_flag
                )
            )
            assert set(unk.keys()) == LIVE_CELL_KEYS
            assert unk == {"cell": None, "status": "unknown", "block_hash": None}

        pool_empty = assert_live_cell_schema(
            client.get_live_cell_with_include_tx_pool("0x0", split_hash, True, True)
        )
        assert pool_empty["status"] == "live" and pool_empty["block_hash"] is None
        assert pool_empty["cell"]["data"] == {"content": "0x", "hash": ZERO_H256}
        pool_wd = assert_live_cell_schema(
            client.get_live_cell_with_include_tx_pool("0x1", split_hash, True, True)
        )
        pool_nd = assert_live_cell_schema(
            client.get_live_cell_with_include_tx_pool("0x1", split_hash, False, True)
        )
        assert pool_wd["status"] == "live" and pool_wd["block_hash"] is None
        assert pool_nd["status"] == "live" and pool_nd["block_hash"] is None
        assert pool_wd["cell"]["data"] == {
            "content": NONEMPTY_CELL_DATA,
            "hash": exp_nonempty_hash,
        }
        assert pool_nd["cell"]["data"] == pool_wd["cell"]["data"]
        if stage_idx == 0:
            _wait_template_proposals(client, [proposal_short_id(split_hash)])
            env.mine_linear(PureBlockBuildOptions(False, True, False))
        elif stage_idx == 1:
            env.mine_linear(PureBlockBuildOptions(False, False, False))


def _assert_confirmed_live_cell_matrix(
    client: RPCClient, genesis_hash: str, split_hash: str, split_blk_hash: str
) -> None:
    """Verify `CPD-OUT-02` & `CPD-OUT-03` on confirmed genesis & split outputs."""
    gen_cb_h = client.get_block_by_number("0x0", "0x2", False)["transactions"][0][
        "hash"
    ]
    for tx_h, out_i, exp_blk in (
        (gen_cb_h, "0x1", genesis_hash),
        (split_hash, "0x0", split_blk_hash),
        (split_hash, "0x1", split_blk_hash),
    ):
        for with_data in (True, False):
            for inc_pool in (None, False, True):
                resp = assert_live_cell_schema(
                    client.get_live_cell_with_include_tx_pool(
                        out_i, tx_h, with_data, inc_pool
                    )
                )
                assert resp["status"] == "live" and resp["block_hash"] == exp_blk
                assert (resp["cell"]["data"] is not None) is with_data
    exp_hash = ckb_blake2b_hex(bytes.fromhex(NONEMPTY_CELL_DATA[2:]))
    assert client.get_live_cell_with_include_tx_pool("0x0", split_hash, True, False)[
        "cell"
    ]["data"] == {"content": "0x", "hash": ZERO_H256}
    assert client.get_live_cell_with_include_tx_pool("0x1", split_hash, True, False)[
        "cell"
    ]["data"] == {"content": NONEMPTY_CELL_DATA, "hash": exp_hash}


def _assert_h5_to_h7_views_and_filters(env: LifecycleEnv) -> None:
    """Verify `CBH-OUT-01..04, 07, 10, 11, 17..19` on blocks H=0..7."""
    client = env.client
    for missing_h in (UNKNOWN_H256, env.side_u1_hash):
        assert client.get_block(missing_h, "0x2", False) is None
        assert client.get_header(missing_h, "0x1") is None
    oob_num = hex(client.get_tip_block_number() + 1)
    assert client.get_block_by_number(oob_num, "0x2", False) is None
    assert client.get_header_by_number(oob_num, "0x1") is None

    blk5 = assert_block_view_schema(
        client.get_block(env.h5_hash, "0x2", False), env.h5_hash
    )
    assert len(blk5["uncles"]) == 1 and len(blk5["uncles"][0]["proposals"]) == 1
    assert len(blk5["proposals"]) == 6
    for pid in blk5["proposals"] + blk5["uncles"][0]["proposals"]:
        assert_wire_proposal_short_id(pid, "h5.proposal")
    assert calc_proposals_hash(blk5["proposals"]) == blk5["header"]["proposals_hash"]
    assert (
        calc_transactions_root(blk5["transactions"])
        == blk5["header"]["transactions_root"]
    )
    assert (
        calc_extra_hash(blk5["uncles"], blk5.get("extension"))
        == blk5["header"]["extra_hash"]
    )

    assert (
        client.get_live_cell_with_include_tx_pool(
            "0x1", env.split_tx_hash, False, False
        )["block_hash"]
        == env.split_block_hash
    )

    gen_v2 = assert_block_view_schema(client.get_block(env.genesis_hash, "0x2", False))
    assert set(gen_v2.keys()) == BLOCK_VIEW_BASE_KEYS
    blk7_v2 = assert_block_view_schema(
        client.get_block(env.h7_hash, "0x2", False), env.h7_hash
    )
    assert set(blk7_v2.keys()) == BLOCK_VIEW_V1_KEYS
    assert len(bytes.fromhex(blk7_v2["extension"][2:])) == 32
    assert blk7_v2 == client.get_block_by_number("0x7", "0x2", False)

    env.asserter.assert_inv_chain_02_cycles_and_dao(env.h7_hash)
    env.asserter.assert_inv_chain_01_05_headers_and_blocks(
        env.asserter.capture(), (0, 1, 5, 7), check_molecule_v0=True
    )

    filters = env.asserter.assert_inv_chain_04_filter_chain(
        tuple(range(0, 8)), check_gcs_members=True
    )
    prev_flt_h = ZERO_H256
    for height in range(0, 8):
        assert filters[height]["hash"] == calc_block_filter_hash(
            prev_flt_h, filters[height]["data"]
        )
        prev_flt_h = filters[height]["hash"]
    h7_scripts = collect_block_filter_script_hashes(client, blk7_v2)
    assert calc_script_hash(env.dao_ctx.dao_type_script) in h7_scripts
    for script_hash in h7_scripts:
        assert gcs_contains(filters[7]["data"], script_hash)


def _assert_genesis_and_empty_h1_cycles(
    client: RPCClient, genesis_hash: str, h1_hash: str
) -> None:
    """Verify `CBH-OUT-05` (`cycles == []`) & empty H=1 GCS filter."""
    for blk_h, blk_n in ((genesis_hash, "0x0"), (h1_hash, "0x1")):
        for verb in ("0x0", "0x2"):
            bwc_h = assert_block_with_cycles_schema(client.get_block(blk_h, verb, True))
            assert set(bwc_h.keys()) == BLOCK_WITH_CYCLES_KEYS
            assert (
                bwc_h
                == assert_block_with_cycles_schema(
                    client.get_block_by_number(blk_n, verb, True)
                )
                and bwc_h["cycles"] == []
            )
    flt_h1 = assert_block_filter_schema(client.get_block_filter(h1_hash))
    assert set(flt_h1.keys()) == BLOCK_FILTER_KEYS
    assert decode_gcs_filter(flt_h1["data"]) == (0, [])


# TEST-MAP: CBH-OUT-01
# TEST-MAP: CBH-OUT-02
# TEST-MAP: CBH-OUT-03
# TEST-MAP: CBH-OUT-04
# TEST-MAP: CBH-OUT-05
# TEST-MAP: CBH-OUT-07
# TEST-MAP: CBH-OUT-10
# TEST-MAP: CBH-OUT-11
# TEST-MAP: CBH-OUT-17
# TEST-MAP: CBH-OUT-18
# TEST-MAP: CBH-OUT-19
# TEST-MAP: CPD-OUT-01
# TEST-MAP: CPD-OUT-02
# TEST-MAP: CPD-OUT-03
# TEST-MAP: CPD-OUT-04
# TEST-MAP: CES-OUT-24
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-CH-09", "FIND-CH-12")
@pytest.mark.atomic_ids(
    "CBH-OUT-01",
    "CBH-OUT-02",
    "CBH-OUT-03",
    "CBH-OUT-04",
    "CBH-OUT-05",
    "CBH-OUT-07",
    "CBH-OUT-10",
    "CBH-OUT-11",
    "CBH-OUT-17",
    "CBH-OUT-18",
    "CBH-OUT-19",
    "CPD-OUT-01",
    "CPD-OUT-02",
    "CPD-OUT-03",
    "CPD-OUT-04",
    "CES-OUT-24",
)
def test_l0_phase1_blocks_cycles_filter_and_live_cell_pool(
    lifecycle_env: LifecycleEnv,
) -> None:
    """1. 从创世块挖到高度 1，核对部署哈希与纪元。
    2. 拆分输入并推进至高度 7，核对块、过滤器和池中与已确认的活细胞。

    Locks upstream behaviors:
    - `FIND-CH-09` (`tx-pool/src/pool_cell.rs:19-27`): in-pool `Pending`/`Gap`/
      `Proposed` outputs ignore `with_data=false` and still return non-null `data`.
    - `FIND-CH-12` (`block_filter.rs:50-61`): `BlockFilter.hash` hashes
      `parent_hash || blake2b_256(data)`.
    """
    # 1. 从创世块挖到高度 1，核对部署哈希与纪元。
    client = lifecycle_env.client
    assert lifecycle_env.phase == 0, "Phase 1 must run before advancing past H=0"

    blk1_num, h1_hash = lifecycle_env.mine_linear()
    assert blk1_num == 1
    lifecycle_env.state_snaps["h1"] = lifecycle_env.asserter.capture()
    deployments = lifecycle_env.state_snaps["h1"].deployments_info
    assert deployments["hash"] == h1_hash and deployments["epoch"] == "0x0"
    _assert_genesis_and_empty_h1_cycles(client, lifecycle_env.genesis_hash, h1_hash)

    # 2. 拆分输入并推进至高度 7，核对块、过滤器和池中与已确认的活细胞。
    split_tx, split_n = lifecycle_env.build_split_tx()
    split_h = client.send_transaction(split_tx, "passthrough")
    lifecycle_env.split_tx = split_tx
    lifecycle_env.split_tx_hash = split_h
    _assert_pool_live_cell_find_ch_09(
        lifecycle_env,
        split_h,
        ckb_blake2b_hex(bytes.fromhex(NONEMPTY_CELL_DATA[2:])),
    )

    _wait_template_txs(client, [split_h])
    blk4_num, h4_hash = lifecycle_env.mine_linear(
        PureBlockBuildOptions(True, False, False)
    )
    assert blk4_num == 4
    lifecycle_env.split_block_hash = h4_hash
    lifecycle_env.wallet_cells = [
        make_output_cell_input(split_tx, idx) for idx in range(2, 2 + split_n)
    ]
    _assert_confirmed_live_cell_matrix(
        client, lifecycle_env.genesis_hash, split_h, h4_hash
    )
    lifecycle_env.seed_h5_to_h7_blocks()
    lifecycle_env.phase = 1
    _assert_h5_to_h7_views_and_filters(lifecycle_env)


# ---------------------------------------------------------------------------
# Phase 1b Helpers & Test: LiveCell Chains & Full Merkle Proof Matrix
# ---------------------------------------------------------------------------


def _assert_live_cell_unknown_and_dao_mirror(env: LifecycleEnv) -> None:
    """Verify `CPD-OUT-06` (dead/OOB/unknown) & `CPD-OUT-08` (type!=null mirror)."""
    client = env.client
    spent_acct = env.dao_ctx.dev_ctx.account1_cell
    unknown_ops = (
        (hex(spent_acct.index), spent_acct.tx_hash),
        (hex(len(env.split_tx["outputs"])), env.split_tx_hash),
        ("0xffff", env.split_tx_hash),
        ("0xffffffff", env.split_tx_hash),
        ("0x0", ZERO_H256),
        ("0x0", ALL_FF_H256),
        ("0x0", UNKNOWN_H256),
    )
    for out_i, tx_h in unknown_ops:
        for with_data in (True, False):
            for inc in (False, True):
                assert assert_live_cell_schema(
                    client.get_live_cell_with_include_tx_pool(
                        out_i, tx_h, with_data, inc
                    )
                ) == {"cell": None, "status": "unknown", "block_hash": None}

    dao_tx_resp = client.get_transaction(env.dao_dep1_hash, "0x2", False)
    for out_idx in (0, 1):
        live = env.asserter.assert_inv_chain_06_live_cell(
            {"tx_hash": env.dao_dep1_hash, "index": hex(out_idx)},
            expect_live=True,
            include_tx_pool=False,
        )
        assert live["cell"]["output"] == dao_tx_resp["transaction"]["outputs"][out_idx]
    assert dao_tx_resp["transaction"]["outputs"][0]["type"] is not None
    assert dao_tx_resp["transaction"]["outputs"][1]["type"] is None


def _assert_live_cell_pool_chains_and_unknowns(env: LifecycleEnv) -> None:
    """Verify `CPD-OUT-05`, `CPD-OUT-06`, and `CPD-OUT-08`."""
    client = env.client
    secp_dep = env.dao_ctx.dev_ctx.secp256k1_dep_group
    cell_0 = env.alloc_cell()
    tx_1 = _make_simple_tx(cell_0, 5_000, secp_dep)
    t1_h = client.send_transaction(tx_1, "passthrough")
    t2_h = client.send_transaction(
        _make_simple_tx(make_output_cell_input(tx_1, 0), 5_000, secp_dep),
        "passthrough",
    )
    try:
        assert (
            client.get_live_cell_with_include_tx_pool(
                hex(cell_0.index), cell_0.tx_hash, True, False
            )["status"]
            == "live"
        )
        assert (
            client.get_live_cell_with_include_tx_pool(
                hex(cell_0.index), cell_0.tx_hash, True, True
            )["status"]
            == "unknown"
        )
        for inc in (False, True):
            assert (
                client.get_live_cell_with_include_tx_pool("0x0", t1_h, True, inc)[
                    "status"
                ]
                == "unknown"
            )
        c2_live = assert_live_cell_schema(
            client.get_live_cell_with_include_tx_pool("0x0", t2_h, True, True)
        )
        assert c2_live["status"] == "live" and c2_live["block_hash"] is None
        assert client.remove_transaction(t2_h) is True
        c1_restored = assert_live_cell_schema(
            client.get_live_cell_with_include_tx_pool("0x0", t1_h, True, True)
        )
        assert c1_restored["status"] == "live" and c1_restored["block_hash"] is None
    finally:
        client.clear_tx_pool()
    _assert_live_cell_unknown_and_dao_mirror(env)


def _assert_inverted_pair_and_offline_cbmt(
    env: LifecycleEnv, blk7: Dict[str, Any]
) -> None:
    """Verify `CPD-OUT-13`, `CPD-OUT-14` & `CPD-OUT-16` inverted order & CBMT."""
    client = env.client
    txs7 = blk7["transactions"]
    inv_a, inv_b = env.inv_pair
    assert inv_a < inv_b
    tp_inv, twp_inv = env.asserter.assert_inv_chain_07_merkle_proofs(
        env.h7_hash, [inv_b, inv_a]
    )
    assert set(twp_inv["transactions_proof"]["indices"]) == set(
        twp_inv["witnesses_proof"]["indices"]
    )
    assert (
        twp_inv["transactions_proof"]["indices"]
        != twp_inv["witnesses_proof"]["indices"]
    )
    assert client.verify_transaction_proof(tp_inv) == [inv_a, inv_b]
    assert client.verify_transaction_and_witness_proof(twp_inv) == [inv_a, inv_b]
    assert tp_inv["proof"] == twp_inv["transactions_proof"]

    tx_pos_map = {tx["hash"]: tx for tx in txs7}
    assert inv_a != calc_witness_hash(tx_pos_map[inv_a])
    exp_wit_root = (
        "0x"
        + calc_cbmt_root(
            [bytes.fromhex(calc_witness_hash(tx)[2:]) for tx in txs7]
        ).hex()
    )
    assert tp_inv["witnesses_root"] == exp_wit_root
    rebuilt_tx_root = reconstruct_cbmt_root(
        [int(i, 16) for i in tp_inv["proof"]["indices"]],
        [bytes.fromhex(h[2:]) for h in (inv_a, inv_b)],
        [bytes.fromhex(l[2:]) for l in tp_inv["proof"]["lemmas"]],
    )
    assert (
        ckb_blake2b_hex(rebuilt_tx_root + bytes.fromhex(exp_wit_root[2:]))
        == blk7["header"]["transactions_root"]
    )


def _assert_empty_and_genesis_proofs(env: LifecycleEnv) -> None:
    """Verify `CPD-OUT-09` & `CPD-OUT-10` on empty block (#1) and genesis (#0)."""
    client = env.client
    asserter = env.asserter
    h1_hash = client.get_block_hash("0x1")
    blk1 = client.get_block(h1_hash, "0x2", False)
    tp1, twp1 = asserter.assert_inv_chain_07_merkle_proofs(
        h1_hash, [blk1["transactions"][0]["hash"]]
    )
    assert set(tp1.keys()) == TX_PROOF_KEYS
    assert set(twp1.keys()) == TX_AND_WITNESS_PROOF_KEYS
    assert tp1["proof"] == {"indices": ["0x0"], "lemmas": []}
    assert tp1["witnesses_root"] == calc_witness_hash(blk1["transactions"][0])

    gen_hashes = [
        tx["hash"]
        for tx in client.get_block(env.genesis_hash, "0x2", False)["transactions"]
    ]
    asserter.assert_inv_chain_07_merkle_proofs(env.genesis_hash, [gen_hashes[0]])
    asserter.assert_inv_chain_07_merkle_proofs(env.genesis_hash, gen_hashes)


def _assert_merkle_proof_matrix(env: LifecycleEnv) -> None:
    """Verify `CPD-OUT-09`..`14` & `CPD-OUT-16` across empty/genesis/8-tx blocks."""
    _assert_empty_and_genesis_proofs(env)
    client = env.client
    asserter = env.asserter
    blk7 = client.get_block(env.h7_hash, "0x2", False)
    txs7 = blk7["transactions"]
    n_txs = len(txs7)
    assert n_txs == 8
    single_lemmas: Dict[int, int] = {}
    for pos in (0, 1, 2, n_txs - 1):
        tx_proof, _ = asserter.assert_inv_chain_07_merkle_proofs(
            env.h7_hash, [txs7[pos]["hash"]]
        )
        assert tx_proof["proof"]["indices"] == [hex(n_txs - 1 + pos)]
        assert tx_proof["proof"]["lemmas"]
        single_lemmas[pos] = len(tx_proof["proof"]["lemmas"])

    tp_sib, _ = asserter.assert_inv_chain_07_merkle_proofs(
        env.h7_hash, [txs7[1]["hash"], txs7[2]["hash"]]
    )
    assert len(tp_sib["proof"]["lemmas"]) < single_lemmas[1] + single_lemmas[2]
    asserter.assert_inv_chain_07_merkle_proofs(
        env.h7_hash, [txs7[0]["hash"], txs7[n_txs - 1]["hash"]]
    )
    tp_all, twp_all = asserter.assert_inv_chain_07_merkle_proofs(
        env.h7_hash, [tx["hash"] for tx in txs7]
    )
    assert len(tp_all["proof"]["indices"]) == n_txs and tp_all["proof"]["lemmas"] == []
    assert twp_all["witnesses_proof"]["lemmas"] == []

    ordered_sub = [txs7[0]["hash"], txs7[2]["hash"], txs7[5]["hash"]]
    shuffled_sub = [txs7[5]["hash"], txs7[0]["hash"], txs7[2]["hash"]]
    assert client.get_transaction_proof(
        shuffled_sub, env.h7_hash
    ) == client.get_transaction_proof(ordered_sub, env.h7_hash)
    assert client.get_transaction_and_witness_proof(
        shuffled_sub, env.h7_hash
    ) == client.get_transaction_and_witness_proof(ordered_sub, env.h7_hash)
    _assert_inverted_pair_and_offline_cbmt(env, blk7)


# TEST-MAP: CPD-OUT-05
# TEST-MAP: CPD-OUT-06
# TEST-MAP: CPD-OUT-08
# TEST-MAP: CPD-OUT-09
# TEST-MAP: CPD-OUT-10
# TEST-MAP: CPD-OUT-11
# TEST-MAP: CPD-OUT-12
# TEST-MAP: CPD-OUT-13
# TEST-MAP: CPD-OUT-14
# TEST-MAP: CPD-OUT-16
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-CH-10")
@pytest.mark.atomic_ids(
    "CPD-OUT-05",
    "CPD-OUT-06",
    "CPD-OUT-08",
    "CPD-OUT-09",
    "CPD-OUT-10",
    "CPD-OUT-11",
    "CPD-OUT-12",
    "CPD-OUT-13",
    "CPD-OUT-14",
    "CPD-OUT-16",
)
def test_l0_phase1_live_cell_chains_and_merkle_proofs(
    lifecycle_env: LifecycleEnv,
) -> None:
    """Verify LiveCell pool spending chains, dead/OOB unknown, & full CBMT proofs.

    Locks upstream behavior:
    - `FIND-CH-10` (`merkle-cbt 0.3.2`): `proof.indices` and `verify_*` outputs
      are sorted lexicographically by leaf hash, so `transactions_proof.indices`
      and `witnesses_proof.indices` can contain the same set in different orders.
    """
    lifecycle_env.ensure_phase1()
    _assert_live_cell_pool_chains_and_unknowns(lifecycle_env)
    _assert_merkle_proof_matrix(lifecycle_env)


# ---------------------------------------------------------------------------
# Phase 1c Helpers & Test (H=8..12): into_view(), Uncles, Epoch 0->1, Econ Delay
# ---------------------------------------------------------------------------


def _assert_into_view_rewrote_only_three_roots(
    submitted_block: Dict[str, Any],
    returned_hash: str,
    onchain_block: Dict[str, Any],
) -> None:
    """Bind submitted header to on-chain header: ONLY 3 non-zero roots change & hash matches."""
    exp_tx_root = calc_transactions_root(submitted_block["transactions"])
    exp_prop_hash = calc_proposals_hash(submitted_block["proposals"])
    exp_extra_hash = calc_extra_hash(
        submitted_block["uncles"], submitted_block.get("extension")
    )
    submitted_hdr = submitted_block["header"]
    assert submitted_hdr["transactions_root"] != exp_tx_root
    assert submitted_hdr["proposals_hash"] != exp_prop_hash
    assert submitted_hdr["extra_hash"] != exp_extra_hash

    expected_hdr = deepcopy(submitted_hdr)
    expected_hdr["transactions_root"] = exp_tx_root
    expected_hdr["proposals_hash"] = exp_prop_hash
    expected_hdr["extra_hash"] = exp_extra_hash
    expected_hash = calc_header_hash(expected_hdr)

    assert returned_hash != calc_header_hash(submitted_hdr)
    assert returned_hash == expected_hash
    assert onchain_block["header"] == {**expected_hdr, "hash": expected_hash}
    assert calc_header_hash(onchain_block["header"]) == returned_hash


def _assert_h9_invalid_parent_and_early_cb(env: LifecycleEnv) -> None:
    """Verify invalid-DAO rejection, invalid-parent child rejection & early cellbase."""
    client = env.client
    tpl_h9 = client.get_block_template()
    ts_h9 = env.next_linear_ts()
    b_bad = build_block_from_template_pure(
        tpl_h9, PureBlockBuildOptions(False, False, False, timestamp_ms=ts_h9)
    )
    b_bad["header"]["dao"] = _flip_h256_last_byte(b_bad["header"]["dao"])
    b_bad_hash = calc_header_hash(b_bad["header"])
    _assert_submit_err(client, b_bad, r"Block\(InvalidDAO\(")
    assert client.get_tip_block_number() == 8
    assert client.get_block(b_bad_hash, "0x2", False) is None
    _assert_submit_err(client, b_bad, r"Block\(InvalidDAO\(")

    # Child built on rejected parent with valid height-10 epoch/since/timestamp
    # must hit the invalid-parent rejection rather than Epoch/Cellbase format checks.
    b_child = deepcopy(b_bad)
    b_child["header"]["parent_hash"] = b_bad_hash
    b_child["header"]["number"] = "0xa"
    b_child["header"]["epoch"] = hex(pack_epoch_number_with_fraction(1, 0, 10))
    b_child["header"]["timestamp"] = hex(ts_h9 + 8_000)
    b_child["transactions"][0]["inputs"][0]["since"] = "0xa"
    _assert_submit_err(
        client,
        b_child,
        rf"Internal\(Other\(parent Byte32\({re.escape(b_bad_hash)}\) is invalid",
    )

    # Early-block cellbase rule (CMM-IN-16(c) number <= finalization_delay_length):
    # adjust DAO u_occupied to match added cellbase output so verifier reaches Reward/Cellbase.
    early_out = {
        "capacity": hex(1_000 * SHANNON_PER_CKB),
        "lock": env.dao_ctx.dev_ctx.account1_cell.lock,
        "type": None,
    }
    early_cb = build_block_from_template_pure(
        tpl_h9, PureBlockBuildOptions(False, False, False, timestamp_ms=ts_h9)
    )
    early_cb["transactions"][0]["outputs"] = [early_out]
    early_cb["transactions"][0]["outputs_data"] = ["0x"]
    dao_stats = unpack_dao_field(early_cb["header"]["dao"])
    early_cb["header"]["dao"] = pack_dao_field(
        DaoFieldStats(
            dao_stats.c_total,
            dao_stats.ar_accumulated,
            dao_stats.s_secondary,
            dao_stats.u_occupied + occupied_capacity(early_out, "0x"),
        )
    )
    _assert_submit_err(client, early_cb, r"Block\(Cellbase\(InvalidRewardTarget\)\)")


def _assert_h8_into_view_and_invalid_chain_rejection(env: LifecycleEnv) -> None:
    """Verify `CMM-IN-17` (`FIND-CH-08`), `CMM-OUT-07`, `CMM-OUT-09` & early cellbase."""
    client = env.client
    tpl_h8 = client.get_block_template()
    ts_h8 = env.next_linear_ts()
    # Include a real proposal so ALL 3 computed roots are strictly non-zero.
    zero_blk = build_block_from_template_pure(
        tpl_h8,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_proposals=["0x112233445566778899aa"],
            timestamp_ms=ts_h8,
            use_zero_roots=True,
        ),
    )

    h8_hash = assert_wire_h256(
        client.submit_block(tpl_h8["work_id"], zero_blk), "h8_hash"
    )
    _wait_tip_and_pool(client, 8)
    _wait_block_filter_ready(client, h8_hash)
    env.timestamps[8] = ts_h8
    blk8 = assert_block_view_schema(client.get_block(h8_hash, "0x2", False), h8_hash)
    _assert_into_view_rewrote_only_three_roots(zero_blk, h8_hash, blk8)

    # CMM-OUT-07(a): duplicate submit of valid committed block is idempotent
    assert client.submit_block("0x0", zero_blk) == h8_hash
    assert client.get_tip_block_number() == 8
    _assert_h9_invalid_parent_and_early_cb(env)


def _assert_econ_delay_h11_to_h12(env: LifecycleEnv) -> None:
    """Verify `CPD-OUT-17` & `CPD-OUT-18` transition from `N+farthest` to `N+delay`."""
    client = env.client
    h1_hash = client.get_block_hash("0x1")
    blk11_num, _ = env.mine_linear()
    assert blk11_num == 1 + FINALIZATION_DELAY - 1
    for null_target in (h1_hash, env.genesis_hash, UNKNOWN_H256, env.side_u1_hash):
        assert client.get_block_economic_state(null_target) is None

    blk12_num, h12_hash = env.mine_linear()
    assert blk12_num == 1 + FINALIZATION_DELAY
    econ1 = env.asserter.assert_inv_chain_08_economic_state(h1_hash)
    assert econ1 is not None and econ1["finalized_at"] == h12_hash
    mature_tpl = assert_block_template_schema(client.get_block_template())
    assert len(mature_tpl["cellbase"]["data"]["outputs"]) == 1


# TEST-MAP: CMM-IN-17
# TEST-MAP: CMM-OUT-05
# TEST-MAP: CMM-OUT-07
# TEST-MAP: CMM-OUT-09
# TEST-MAP: CES-OUT-03
# TEST-MAP: CPD-OUT-17
# TEST-MAP: CPD-OUT-18
# TEST-MAP: CES-OUT-24
# TEST-MAP: CES-OUT-19
# TEST-MAP: CMM-OUT-01
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-CH-08")
@pytest.mark.atomic_ids(
    "CMM-IN-17",
    "CMM-OUT-05",
    "CMM-OUT-07",
    "CMM-OUT-09",
    "CES-OUT-03",
    "CPD-OUT-17",
    "CPD-OUT-18",
    "CES-OUT-24",
    "CES-OUT-19",
    "CMM-OUT-01",
)
def test_l0_phase1_into_view_epoch_boundary_and_econ_delay(
    lifecycle_env: LifecycleEnv,
) -> None:
    """1. 构造候选叔块和空根区块，验证提交时按区块内容重算三根。
    2. 跨越高度 9 和 10，核对链尖部署哈希、纪元切换与经济状态延迟。

    Locks upstream behavior:
    - `FIND-CH-08` (`rpc/src/module/miner.rs:260-262`, `extension.rs:33-64`):
      `submit_block` calls `block.into_view()` which silently recalculates and
      overwrites `transactions_root`/`proposals_hash`/`extra_hash` before
      verification; under Dummy PoW a zero-root block commits with a new hash.
    """
    # 1. 构造候选叔块和空根区块，验证提交时按区块内容重算三根。
    lifecycle_env.ensure_phase1()
    assert lifecycle_env.phase == 1, "Must run at tip=7 before crossing Epoch 0->1"
    client = lifecycle_env.client

    h6_hash = client.get_block_hash("0x6")
    for idx in range(3):
        client.submit_block(
            "0x0",
            build_side_chain_block(
                client, h6_hash, SideChainBlockOptions(nonce=hex(0x201 + idx))
            ),
        )
    tpl_u = assert_block_template_schema(_wait_template_uncles(client, 2))
    assert len(tpl_u["uncles"]) == 2
    assert all(u["required"] is False for u in tpl_u["uncles"])

    _assert_h8_into_view_and_invalid_chain_rejection(lifecycle_env)

    assert len(_wait_template_uncles(client, 2)["uncles"]) == 2
    lifecycle_env.epoch0_uncle_block = build_side_chain_block(
        client, client.get_block_hash("0x7"), SideChainBlockOptions(nonce="0x209")
    )
    client.submit_block("0x0", lifecycle_env.epoch0_uncle_block)

    # 2. 跨越高度 9 和 10，核对链尖部署哈希、纪元切换与经济状态延迟。
    blk9_num, _ = lifecycle_env.mine_linear()
    assert blk9_num == 9
    snap9 = lifecycle_env.asserter.capture()
    lifecycle_env.state_snaps["h9"] = snap9
    assert snap9.current_epoch["number"] == "0x0"
    assert client.get_epoch_by_number("0x1") is None
    assert unpack_epoch_number_with_fraction(int(snap9.tip_header["epoch"], 16)) == (
        0,
        9,
        10,
    )
    assert snap9.deployments_info["epoch"] == "0x0"
    assert snap9.deployments_info["hash"] == snap9.tip_header["hash"]
    assert client.get_block_template()["uncles"] == []

    blk10_num, _ = lifecycle_env.mine_linear()
    assert blk10_num == 10
    snap10 = lifecycle_env.asserter.capture()
    lifecycle_env.state_snaps["h10"] = snap10
    assert snap10.current_epoch["number"] == "0x1"
    assert snap10.current_epoch["start_number"] == "0xa"
    assert client.get_epoch_by_number("0x1") == snap10.current_epoch
    assert client.get_epoch_by_number("0x0")["start_number"] == "0x0"
    assert unpack_epoch_number_with_fraction(int(snap10.tip_header["epoch"], 16)) == (
        1,
        0,
        10,
    )
    assert snap10.blockchain_info["epoch"] == snap10.tip_header["epoch"]
    assert snap10.deployments_info["epoch"] == "0x1"
    assert snap10.deployments_info["hash"] == snap10.tip_header["hash"]
    assert client.get_block_template()["uncles"] == []

    _assert_econ_delay_h11_to_h12(lifecycle_env)
    lifecycle_env.phase = 2


# ---------------------------------------------------------------------------
# Phase 2a: Full `submit_block` Consensus Rejections (Header/Block/Uncles/Contextual)
# ---------------------------------------------------------------------------


def _assert_proposed_window_tx_and_doublespend_rejections(
    lifecycle_env: LifecycleEnv,
) -> None:
    """Propose dead/unknown/bad-hdep/bad-sig & double-spend txs into window (`CMM-IN-16`)."""
    client = lifecycle_env.client
    secp_dep = lifecycle_env.dao_ctx.dev_ctx.secp256k1_dep_group
    live_cell = lifecycle_env.alloc_cell()
    spent_cell_tx = lifecycle_env.spent_input_ref_tx
    unknown_in_tx = deepcopy(spent_cell_tx)
    unknown_in_tx["inputs"][0]["previous_output"]["tx_hash"] = UNKNOWN_H256
    bad_hdep_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[live_cell],
            fee=5_000,
            cell_deps=[secp_dep],
            header_deps=[UNKNOWN_H256],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    bad_sig_tx = _make_simple_tx(live_cell, 5_000, secp_dep)
    sig_bytes = bytearray(bytes.fromhex(bad_sig_tx["witnesses"][0][2:]))
    sig_bytes[-1] ^= 0xFF
    bad_sig_tx["witnesses"][0] = "0x" + sig_bytes.hex()

    ds_cell = lifecycle_env.alloc_cell()
    ds_txs = (
        _make_simple_tx(ds_cell, 5_000, secp_dep),
        _make_simple_tx(ds_cell, 6_000, secp_dep),
    )
    lifecycle_env.mine_linear(
        PureBlockBuildOptions(
            False,
            False,
            False,
            extra_proposals=[
                proposal_short_id(calc_tx_hash(tx_item))
                for tx_item in (
                    spent_cell_tx,
                    unknown_in_tx,
                    bad_hdep_tx,
                    bad_sig_tx,
                    *ds_txs,
                )
            ],
        )
    )
    lifecycle_env.mine_linear(PureBlockBuildOptions(False, False, False))
    prop_tpl = client.get_block_template()
    prop_ts = lifecycle_env.next_linear_ts()
    spent_in_hash = spent_cell_tx["inputs"][0]["previous_output"]["tx_hash"]
    _assert_proposed_contextual_tx_rejections(
        client,
        prop_tpl,
        prop_ts,
        (
            (
                spent_cell_tx,
                rf"OutPoint\(Unknown\(OutPoint\({re.escape(spent_in_hash)}",
                False,
            ),
            (
                unknown_in_tx,
                rf"OutPoint\(Unknown\(OutPoint\({re.escape(UNKNOWN_H256)}",
                False,
            ),
            (
                bad_hdep_tx,
                rf"OutPoint\(InvalidHeader\(Byte32\({re.escape(UNKNOWN_H256)}\)\)\)",
                False,
            ),
            (
                bad_sig_tx,
                r"Block\(BlockTransactions\(BlockTransactionsError\(index: 1, "
                r"error: Script\(TransactionScriptError \{ source: Inputs\[0\]\.Lock, "
                r"cause: ValidationFailure",
                True,
            ),
        ),
    )
    _assert_submit_err(
        client,
        build_block_from_template_pure(
            prop_tpl,
            PureBlockBuildOptions(
                False,
                False,
                False,
                extra_transactions=list(ds_txs),
                timestamp_ms=prop_ts,
            ),
        ),
        rf"OutPoint\(Dead\(OutPoint\({re.escape(ds_cell.tx_hash)}",
    )


# TEST-MAP: CMM-IN-12
# TEST-MAP: CMM-IN-13
# TEST-MAP: CMM-IN-14
# TEST-MAP: CMM-IN-15
# TEST-MAP: CMM-IN-16
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids(
    "CMM-IN-12",
    "CMM-IN-13",
    "CMM-IN-14",
    "CMM-IN-15",
    "CMM-IN-16",
)
def test_l0_phase2_submit_block_consensus_rejections(
    lifecycle_env: LifecycleEnv,
) -> None:
    """Verify all `submit_block` consensus rejections & CKB2023 positive version."""
    lifecycle_env.ensure_phase2_epoch1_and_delay()
    client = lifecycle_env.client
    base_tpl = client.get_block_template()
    base_ts = lifecycle_env.next_linear_ts()
    secp_dep = lifecycle_env.dao_ctx.dev_ctx.secp256k1_dep_group
    sample_tx = _make_simple_tx(lifecycle_env.alloc_cell(), 5_000, secp_dep)

    _assert_header_rejection_cases(client, base_tpl, base_ts)
    _assert_block_verifier_rejections(client, base_tpl, base_ts, sample_tx)
    _assert_uncle_verifier_rejections(
        client, base_tpl, base_ts, lifecycle_env.epoch0_uncle_block
    )
    _assert_contextual_verifier_rejections(client, base_tpl, base_ts, sample_tx)

    for ver_hex in ("0x1", "0xffffffff"):
        _, blk_h = lifecycle_env.mine_linear(
            PureBlockBuildOptions(False, False, False, version=ver_hex)
        )
        assert client.get_header(blk_h, "0x1")["version"] == ver_hex

    # CMM-IN-15(i): already-included uncle in ancestor block (DoubleInclusion)
    tip_n = client.get_tip_block_number()
    side_u = build_side_chain_block(
        client,
        client.get_block_hash(hex(tip_n - 2)),
        SideChainBlockOptions(nonce="0x451"),
    )
    client.submit_block("0x0", side_u)
    lifecycle_env.mine_linear(
        PureBlockBuildOptions(False, False, False, extra_uncles=[side_u])
    )
    _assert_submit_err(
        client,
        build_block_from_template_pure(
            client.get_block_template(),
            PureBlockBuildOptions(
                False,
                False,
                False,
                extra_uncles=[side_u],
                timestamp_ms=lifecycle_env.next_linear_ts(),
            ),
        ),
        r"Block\(Uncles\(DoubleInclusion\(Byte32\(",
    )
    _assert_proposed_window_tx_and_doublespend_rejections(lifecycle_env)


# ---------------------------------------------------------------------------
# Phase 2b Helpers & Test: BlockTemplate, CPFP, FIND-02, calculate_dao_field, 2PC
# ---------------------------------------------------------------------------


def _assert_template_work_id_dedup_and_find02(env: LifecycleEnv) -> None:
    """Verify `CMM-OUT-02`, `CMM-OUT-03(a)`, and `CMM-OUT-04` (`FIND-02`)."""
    client = env.client
    secp_dep = env.dao_ctx.dev_ctx.secp256k1_dep_group
    tpl_a = assert_block_template_schema(_clear_tx_pool_and_wait_empty_template(client))
    assert tpl_a == client.get_block_template() == client.get_block_template()
    assert tpl_a["dao"] == client.calculate_dao_field(tpl_a)

    tx_in_u = _make_simple_tx(env.alloc_cell(), 5_000, secp_dep)
    tx_not_u = _make_simple_tx(env.alloc_cell(), 5_000, secp_dep)
    pid_in_u = proposal_short_id(calc_tx_hash(tx_in_u))
    pid_not_u = proposal_short_id(calc_tx_hash(tx_not_u))
    client.submit_block(
        "0x0",
        build_side_chain_block(
            client,
            client.get_block_hash(hex(client.get_tip_block_number() - 1)),
            SideChainBlockOptions(nonce="0x551", extra_proposals=[pid_in_u]),
        ),
    )
    tpl_u = assert_block_template_schema(_wait_template_uncles(client, 1))
    assert int(tpl_u["work_id"], 16) > int(tpl_a["work_id"], 16)
    assert any(pid_in_u in u["proposals"] for u in tpl_u["uncles"])

    h_in_u = client.send_transaction(tx_in_u, "passthrough")
    h_not_u = client.send_transaction(tx_not_u, "passthrough")
    tpl_dedup = assert_block_template_schema(
        _wait_template_proposals(client, [pid_not_u])
    )
    assert int(tpl_dedup["work_id"], 16) > int(tpl_u["work_id"], 16)
    assert (
        pid_not_u in tpl_dedup["proposals"] and pid_in_u not in tpl_dedup["proposals"]
    )

    assert client.remove_transaction(h_not_u) is True
    tpl_stale = assert_block_template_schema(client.get_block_template())
    assert pid_not_u in tpl_stale["proposals"], "FIND-02 expected stale proposal"
    assert client.remove_transaction(h_in_u) is True
    client.clear_tx_pool()
    tpl_reset = assert_block_template_schema(_wait_template_empty(client))
    assert tpl_reset["proposals"] == [] and tpl_reset["transactions"] == []
    assert int(tpl_reset["work_id"], 16) > int(tpl_stale["work_id"], 16)


def _assert_template_cpfp_ordering(env: LifecycleEnv) -> None:
    """Verify `CMM-OUT-03(b)` CPFP package ordering `[P, C, M, L]` & proposed `FIND-02`."""
    client = env.client
    secp_dep = env.dao_ctx.dev_ctx.secp256k1_dep_group
    tx_low = _make_simple_tx(env.alloc_cell(), 2_000, secp_dep)
    tx_mid = _make_simple_tx(env.alloc_cell(), 20_000, secp_dep)
    tx_parent = _make_simple_tx(env.alloc_cell(), 1_000, secp_dep)
    tx_child = _make_simple_tx(make_output_cell_input(tx_parent, 0), 200_000, secp_dep)
    h_low = client.send_transaction(tx_low, "passthrough")
    h_mid = client.send_transaction(tx_mid, "passthrough")
    h_parent = client.send_transaction(tx_parent, "passthrough")
    h_child = client.send_transaction(tx_child, "passthrough")

    _wait_template_proposals(
        client, [proposal_short_id(h) for h in (h_low, h_mid, h_parent, h_child)]
    )
    env.mine_linear(PureBlockBuildOptions(False, True, False))
    env.mine_linear(PureBlockBuildOptions(False, False, False))
    tpl_cpfp = assert_block_template_schema(
        _wait_template_txs(client, [h_parent, h_child, h_mid, h_low])
    )
    raw_pool = client.get_raw_tx_pool(True)["proposed"]
    assert [e["hash"] for e in tpl_cpfp["transactions"]] == [
        h_parent,
        h_child,
        h_mid,
        h_low,
    ]
    for entry in tpl_cpfp["transactions"]:
        assert entry["cycles"] == raw_pool[entry["hash"]]["cycles"]
        assert entry["required"] is False and entry["depends"] is None

    assert client.remove_transaction(h_low) is True
    assert h_low in {e["hash"] for e in client.get_block_template()["transactions"]}
    client.clear_tx_pool()
    assert _wait_template_empty(client)["transactions"] == []


def _assert_dao_field_deposit_commit(
    env: LifecycleEnv, dao2_pair: Tuple[InputCell, Dict[str, Any], str]
) -> None:
    """Verify `CMM-OUT-15(c)` `calculate_dao_field` on DAO deposit template."""
    client = env.client
    src_dao2, tx_dao2, h_dao2 = dao2_pair
    tpl_dao2 = assert_block_template_schema(_wait_template_txs(client, [h_dao2]))
    d2_delta = (
        _cellbase_occupied_capacity(tpl_dao2)
        + sum(
            occupied_capacity(o, d)
            for o, d in zip(tx_dao2["outputs"], tx_dao2["outputs_data"])
        )
        - occupied_capacity(
            {"capacity": hex(src_dao2.capacity), "lock": src_dao2.lock, "type": None},
            "0x",
        )
    )
    exp_dao2 = _calc_expected_dao_for_block_inputs(
        client, tpl_dao2["parent_hash"], tpl_dao2["epoch"], (d2_delta, 0)
    )
    assert client.calculate_dao_field(tpl_dao2) == exp_dao2 == tpl_dao2["dao"]
    _, h_blk_dao2 = env.mine_linear(PureBlockBuildOptions(True, False, False))
    assert client.get_block(h_blk_dao2, "0x2", False)["header"]["dao"] == exp_dao2


def _assert_dao_field_commit_data_and_deposit(
    env: LifecycleEnv,
    data_pair: Tuple[InputCell, Dict[str, Any], str],
    dao2_pair: Tuple[InputCell, Dict[str, Any], str],
) -> None:
    """Verify `CMM-OUT-16` (`InvalidDAO` -> recalc -> commit) & `CMM-OUT-15(b)(c)`."""
    client = env.client
    src_data, tx_data, h_data = data_pair
    tpl_both = assert_block_template_schema(
        _wait_template_txs(client, [h_data, dao2_pair[2]])
    )
    pre_state = (client.get_tip_block_number(), client.get_raw_tx_pool(False))

    tpl_only_data = deepcopy(tpl_both)
    tpl_only_data["transactions"] = [
        e for e in tpl_both["transactions"] if e["hash"] == h_data
    ]
    stale_blk = build_block_from_template_pure(
        tpl_only_data,
        PureBlockBuildOptions(True, False, False, timestamp_ms=env.next_linear_ts()),
    )
    _assert_submit_err(client, stale_blk, r"Block\(InvalidDAO\(")

    calc_dao_data = assert_wire_h256(
        client.calculate_dao_field(tpl_only_data), "dao_data"
    )
    assert (client.get_tip_block_number(), client.get_raw_tx_pool(False)) == pre_state
    assert client.get_block_template()["work_id"] == tpl_both["work_id"]

    data_u_delta = (
        _cellbase_occupied_capacity(tpl_both)
        + occupied_capacity(tx_data["outputs"][0], tx_data["outputs_data"][0])
        - occupied_capacity(
            {"capacity": hex(src_data.capacity), "lock": src_data.lock, "type": None},
            "0x",
        )
    )
    assert calc_dao_data == _calc_expected_dao_for_block_inputs(
        client, tpl_only_data["parent_hash"], tpl_only_data["epoch"], (data_u_delta, 0)
    )

    good_blk = deepcopy(stale_blk)
    good_blk["header"]["dao"] = calc_dao_data
    h_comm = client.submit_block(tpl_only_data["work_id"], good_blk)
    env.timestamps[_wait_tip_and_pool(client, pre_state[0] + 1)] = int(
        good_blk["header"]["timestamp"], 16
    )
    _wait_block_filter_ready(client, h_comm)
    assert client.get_block(h_comm, "0x2", False)["header"]["dao"] == calc_dao_data
    _assert_dao_field_deposit_commit(env, dao2_pair)


def _assert_calculate_dao_field_and_invalid_dao_loop(env: LifecycleEnv) -> None:
    """Verify `CMM-OUT-15(a)(b)(c)` & `CMM-OUT-16` (`InvalidDAO` + read-only)."""
    client = env.client
    tpl_empty = assert_block_template_schema(client.get_block_template())
    exp_empty = _calc_expected_dao_for_block_inputs(
        client,
        tpl_empty["parent_hash"],
        tpl_empty["epoch"],
        (_cellbase_occupied_capacity(tpl_empty), 0),
    )
    assert client.calculate_dao_field(tpl_empty) == exp_empty == tpl_empty["dao"]

    src_data = env.alloc_cell()
    tx_data = build_transfer_tx(
        TxBuildParams(
            inputs=[src_data],
            fee=5_000,
            outputs=[
                OutputSpec(
                    src_data.capacity - 5_000, src_data.lock, data="0x" + "ab" * 64
                )
            ],
            cell_deps=[env.dao_ctx.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    src_dao2 = env.alloc_cell()
    tx_dao2 = build_dao_deposit_tx(
        dao_ctx=env.dao_ctx,
        source_cell=src_dao2,
        deposit_capacity=50_000 * SHANNON_PER_CKB,
        fee=5_000,
        private_key=ACCOUNT_PRIVATE_1,
    )
    h_data = client.send_transaction(tx_data, "passthrough")
    h_dao2 = client.send_transaction(tx_dao2, "passthrough")
    _wait_template_proposals(
        client, [proposal_short_id(h_data), proposal_short_id(h_dao2)]
    )
    env.mine_linear(PureBlockBuildOptions(False, True, False))
    env.mine_linear(PureBlockBuildOptions(False, False, False))
    _assert_dao_field_commit_data_and_deposit(
        env, (src_data, tx_data, h_data), (src_dao2, tx_dao2, h_dao2)
    )


def _assert_two_phase_commit_lifecycle(env: LifecycleEnv) -> None:
    """Verify `CMM-ST-08`: T1 commits while uncommitted T2 expires back to pending."""
    client = env.client
    secp_dep = env.dao_ctx.dev_ctx.secp256k1_dep_group
    t1_2pc = _make_simple_tx(env.alloc_cell(), 5_000, secp_dep)
    t2_2pc = _make_simple_tx(env.alloc_cell(), 5_000, secp_dep)
    h_t1 = client.send_transaction(t1_2pc, "passthrough")
    h_t2 = client.send_transaction(t2_2pc, "passthrough")
    pid_t1, pid_t2 = proposal_short_id(h_t1), proposal_short_id(h_t2)
    _wait_template_proposals(client, [pid_t1, pid_t2])

    h_p, _ = env.mine_linear(PureBlockBuildOptions(False, True, False))
    assert client.get_pool_tx_detail_info(h_t1)["entry_status"] == "gap"
    assert client.get_pool_tx_detail_info(h_t2)["entry_status"] == "gap"

    env.mine_linear(PureBlockBuildOptions(False, False, False))
    assert (
        client.get_transaction(h_t1, "0x2", False)["tx_status"]["status"] == "proposed"
    )
    assert (
        client.get_transaction(h_t2, "0x2", False)["tx_status"]["status"] == "proposed"
    )
    _wait_template_txs(client, [h_t1, h_t2])

    env.mine_linear(
        PureBlockBuildOptions(False, False, False, extra_transactions=[t1_2pc])
    )
    assert (
        client.get_transaction(h_t1, "0x2", False)["tx_status"]["status"] == "committed"
    )
    assert (
        client.get_transaction(h_t2, "0x2", False)["tx_status"]["status"] == "proposed"
    )

    while client.get_tip_block_number() < h_p + PROPOSAL_WINDOW_FARTHEST:
        env.mine_linear(PureBlockBuildOptions(False, False, False))
    assert (
        client.get_transaction(h_t2, "0x2", False)["tx_status"]["status"] == "pending"
    )
    _wait_template_proposals(client, [pid_t2])
    client.clear_tx_pool()
    _wait_template_empty(client)


# TEST-MAP: CMM-OUT-02
# TEST-MAP: CMM-OUT-03
# TEST-MAP: CMM-OUT-04
# TEST-MAP: CMM-OUT-15
# TEST-MAP: CMM-OUT-16
# TEST-MAP: CMM-ST-08
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-02")
@pytest.mark.atomic_ids(
    "CMM-OUT-02",
    "CMM-OUT-03",
    "CMM-OUT-04",
    "CMM-OUT-15",
    "CMM-OUT-16",
    "CMM-ST-08",
)
def test_l0_phase2_template_cpfp_find02_dao_field_and_two_phase_commit(
    lifecycle_env: LifecycleEnv,
) -> None:
    """Verify `get_block_template` work_id/CPFP/`FIND-02`, `calculate_dao_field` & 2PC.

    Locks upstream behavior:
    - `FIND-02` (`tx-pool/src/process.rs:445-460`): `remove_transaction` does not
      notify `block_assembler`, leaving stale entries in `get_block_template()`
      until the next pool mutation or `clear_tx_pool()` reset.
    """
    lifecycle_env.ensure_phase2_epoch1_and_delay()
    _assert_template_work_id_dedup_and_find02(lifecycle_env)
    _assert_template_cpfp_ordering(lifecycle_env)
    _assert_calculate_dao_field_and_invalid_dao_loop(lifecycle_env)
    _assert_two_phase_commit_lifecycle(lifecycle_env)


# ---------------------------------------------------------------------------
# Phase 2c Helpers & Test: Economic State & DAO Phase 1
# ---------------------------------------------------------------------------


def _assert_economic_state_oracles(env: LifecycleEnv) -> None:
    """Verify `CPD-OUT-19`, `CPD-OUT-20` (`FIND-CH-14`) & `CPD-OUT-21`."""
    client = env.client
    asserter = env.asserter
    while client.get_tip_block_number() < 10 + FINALIZATION_DELAY:
        env.mine_linear()

    init_prim = int(client.get_consensus()["initial_primary_epoch_reward"], 16)
    assert init_prim % 10 == 8, "Expected Epoch 0 remainder=8"
    econ_head = asserter.assert_inv_chain_08_economic_state(
        client.get_block_hash("0x1")
    )
    econ_tail = asserter.assert_inv_chain_08_economic_state(
        client.get_block_hash("0x8")
    )
    assert econ_head is not None and econ_tail is not None
    assert (
        int(econ_head["issuance"]["primary"], 16)
        - int(econ_tail["issuance"]["primary"], 16)
        == 1
    )
    assert econ_head["txs_fee"] == "0x0"
    assert econ_head["miner_reward"]["committed"] == "0x0"
    assert econ_head["miner_reward"]["proposal"] == "0x0"

    econ_h5 = asserter.assert_inv_chain_08_economic_state(env.h5_hash)
    econ_h6 = asserter.assert_inv_chain_08_economic_state(env.h6_hash)
    econ_h7 = asserter.assert_inv_chain_08_economic_state(env.h7_hash)
    assert econ_h5 is not None and econ_h6 is not None and econ_h7 is not None
    fees_h7 = (1001, 1002, 1003, 1004, 5_000, 5_000, 6_000)
    exp_committed = sum(f - (f * 4) // 10 for f in fees_h7)
    assert exp_committed != (sum(fees_h7) * 6) // 10
    assert int(econ_h7["txs_fee"], 16) == sum(fees_h7)
    assert int(econ_h7["miner_reward"]["committed"], 16) == exp_committed
    assert int(econ_h5["miner_reward"]["proposal"], 16) == sum(
        (f * 4) // 10 for f in fees_h7
    )
    assert int(econ_h6["miner_reward"]["proposal"], 16) == 0

    econ_h9 = asserter.assert_inv_chain_08_economic_state(client.get_block_hash("0x9"))
    econ_h10 = asserter.assert_inv_chain_08_economic_state(client.get_block_hash("0xa"))
    assert econ_h9 is not None and econ_h10 is not None
    assert (
        int(econ_h10["issuance"]["primary"], 16)
        - int(econ_h9["issuance"]["primary"], 16)
        == 1
    )


def _assert_dao_diff_occupied_and_non_dao_cells(
    env: LifecycleEnv, dep2_tx: Dict[str, Any], h_dep2: str, dep2_blk: Tuple[int, str]
) -> None:
    """Verify `CPD-OUT-23` (different occupied capacity) & `CPD-OUT-25` (non-DAO/dead)."""
    client = env.client
    asserter = env.asserter
    dep2_cell = make_output_cell_input(dep2_tx, 0)
    p1_diff_tx = build_dao_withdraw_p1_tx(
        DaoWithdrawP1Params(
            dao_ctx=env.dao_ctx,
            deposit_cell=dep2_cell,
            deposit_block_hash=dep2_blk[1],
            deposit_block_number=dep2_blk[0],
            fee=5_000,
            extra_inputs=[env.alloc_cell()],
            private_key=ACCOUNT_PRIVATE_1,
            output_lock={**dep2_cell.lock, "args": "0x" + "22" * 32},
        )
    )
    h_p1_diff = client.send_transaction(p1_diff_tx, "passthrough")
    _wait_template_proposals(client, [proposal_short_id(h_p1_diff)])
    env.mine_linear(PureBlockBuildOptions(False, True, False))
    env.mine_linear(PureBlockBuildOptions(False, False, False))
    _wait_template_txs(client, [h_p1_diff])
    _, h_p1_diff_blk = env.mine_linear(PureBlockBuildOptions(True, False, False))
    dep2_op = {"tx_hash": h_dep2, "index": "0x0"}
    assert asserter.assert_inv_chain_09_dao_withdraw(
        dep2_op, {"tx_hash": h_p1_diff, "index": "0x0"}
    ) < asserter.assert_inv_chain_09_dao_withdraw(dep2_op, h_p1_diff_blk)

    tip_h = client.get_tip_header("0x1")["hash"]
    gen_cb_h = client.get_block_by_number("0x0", "0x2", False)["transactions"][0][
        "hash"
    ]
    assert (
        client.get_live_cell_with_include_tx_pool(
            "0x0", env.dao_dep1_hash, False, True
        )["status"]
        == "unknown"
    )
    for sample_op in (
        {"tx_hash": env.split_tx_hash, "index": "0x0"},
        {"tx_hash": env.dao_dep1_hash, "index": "0x0"},
        {"tx_hash": gen_cb_h, "index": "0x1"},
    ):
        asserter.assert_inv_chain_09_dao_withdraw(sample_op, tip_h)


def _commit_and_assert_dao_phase1(env: LifecycleEnv) -> None:
    """Verify `CPD-OUT-22`, `CPD-OUT-23`, and `CPD-OUT-25`."""
    client = env.client
    assert env.dao_dep1_cell is not None
    p1_same_tx = build_dao_withdraw_p1_tx(
        DaoWithdrawP1Params(
            dao_ctx=env.dao_ctx,
            deposit_cell=env.dao_dep1_cell,
            deposit_block_hash=env.dao_dep1_block_hash,
            deposit_block_number=env.dao_dep1_block_num,
            fee=5_000,
            extra_inputs=[env.alloc_cell()],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    dep2_tx = build_dao_deposit_tx(
        dao_ctx=env.dao_ctx,
        source_cell=env.alloc_cell(),
        deposit_capacity=50_000 * SHANNON_PER_CKB,
        fee=5_000,
        private_key=ACCOUNT_PRIVATE_1,
    )
    h_p1_same = client.send_transaction(p1_same_tx, "passthrough")
    h_dep2 = client.send_transaction(dep2_tx, "passthrough")
    _wait_template_proposals(
        client, [proposal_short_id(h_p1_same), proposal_short_id(h_dep2)]
    )
    env.mine_linear(PureBlockBuildOptions(False, True, False))
    env.mine_linear(PureBlockBuildOptions(False, False, False))
    _wait_template_txs(client, [h_p1_same, h_dep2])
    h_p1_num, h_p1_blk = env.mine_linear(PureBlockBuildOptions(True, False, False))
    env.dao_p1_same_tx = p1_same_tx
    env.dao_p1_same_hash = h_p1_same
    env.dao_p1_same_block_hash = h_p1_blk
    env.dao_p1_same_cell = make_output_cell_input(p1_same_tx, 0)

    dep1_op = {"tx_hash": env.dao_dep1_hash, "index": "0x0"}
    val_hdr = env.asserter.assert_inv_chain_09_dao_withdraw(dep1_op, h_p1_blk)
    val_op = env.asserter.assert_inv_chain_09_dao_withdraw(
        dep1_op, {"tx_hash": h_p1_same, "index": "0x0"}
    )
    assert val_hdr == val_op and val_hdr > env.dao_dep1_cell.capacity
    _assert_dao_diff_occupied_and_non_dao_cells(
        env, dep2_tx, h_dep2, (h_p1_num, h_p1_blk)
    )


# TEST-MAP: CPD-OUT-19
# TEST-MAP: CPD-OUT-20
# TEST-MAP: CPD-OUT-21
# TEST-MAP: CPD-OUT-22
# TEST-MAP: CPD-OUT-23
# TEST-MAP: CPD-OUT-25
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-CH-14")
@pytest.mark.atomic_ids(
    "CPD-OUT-19",
    "CPD-OUT-20",
    "CPD-OUT-21",
    "CPD-OUT-22",
    "CPD-OUT-23",
    "CPD-OUT-25",
)
def test_l0_phase2_economic_state_and_dao_phase1_withdraw(
    lifecycle_env: LifecycleEnv,
) -> None:
    """Verify economic state conservation/40-60 rounding & DAO Phase 1 AR oracles.

    Locks upstream behavior:
    - `FIND-CH-14` (`util/reward-calculator/src/lib.rs:135-156`): 40/60 fee split
      subtracts `floor(fee * 4 / 10)` per transaction rather than taking 60% of
      the fee sum (`1001+1002+1003` yields `601+602+602 = 1805`, not `1803`).
    """
    lifecycle_env.ensure_phase2_epoch1_and_delay()
    _assert_economic_state_oracles(lifecycle_env)
    _commit_and_assert_dao_phase1(lifecycle_env)


# ---------------------------------------------------------------------------
# Phase 3 (H..39+): 37-Block Median Window, Epoch Continuity, Tip Wire & Reconciler
# ---------------------------------------------------------------------------


def _assert_median_window_oracle(client: RPCClient, ts_map: Dict[int, int]) -> None:
    """Verify `CES-OUT-14` (`k=2..36`, `FIND-CH-14`) & `CES-OUT-15` (`H=36..39`)."""
    assert ts_map[0] == 0 and all(ts_map[i] < ts_map[i + 1] for i in range(0, 39))
    for height in range(1, 36):
        blk_h = client.get_block_hash(hex(height))
        got_med = assert_wire_hex_uint(
            client.get_block_median_time(blk_h), f"median[{height}]"
        )
        window_ts = [ts_map[i] for i in range(0, height + 1)]
        assert got_med == calc_median_timestamp(window_ts) == ts_map[(height + 1) >> 1]

    checks = (
        ("0x0", ts_map[0]),
        ("0x1", ts_map[1]),
        ("0x2", ts_map[1]),
        ("0x3", ts_map[2]),
        ("0x23", ts_map[18]),
        ("0x24", ts_map[18]),
        ("0x25", ts_map[19]),
        ("0x26", ts_map[20]),
        ("0x27", ts_map[21]),
    )
    for num_hex, expected_ts in checks:
        assert (
            int(client.get_block_median_time(client.get_block_hash(num_hex)), 16)
            == expected_ts
        )


# TEST-MAP: CES-OUT-04
# TEST-MAP: CES-OUT-06
# TEST-MAP: CES-OUT-14
# TEST-MAP: CES-OUT-15
# TEST-MAP: CBH-OUT-12
# TEST-MAP: CBH-OUT-13
# TEST-MAP: CES-ST-08
# TEST-MAP: CPD-OUT-17
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-CH-14")
@pytest.mark.atomic_ids(
    "CES-OUT-04",
    "CES-OUT-06",
    "CES-OUT-14",
    "CES-OUT-15",
    "CBH-OUT-12",
    "CBH-OUT-13",
    "CES-ST-08",
    "CPD-OUT-17",
)
def test_l0_phase3_median_window_epochs_and_reconciler(
    lifecycle_env: LifecycleEnv,
) -> None:
    """1. 推进至高度 39，按区块时间序列重算中位数。
    2. 核对各纪元与历史快照，确认创世块仍无经济状态。

    Locks upstream behavior:
    - `FIND-CH-14` (`traits/src/header_provider.rs:47-49`): even-length median
      windows pick `T[k >> 1]` (strict upper middle, never the average).
    """
    # 1. 推进至高度 39，按区块时间序列重算中位数。
    lifecycle_env.ensure_phase2_epoch1_and_delay()
    client = lifecycle_env.client
    asserter = lifecycle_env.asserter
    while client.get_tip_block_number() < 39:
        lifecycle_env.mine_linear()

    _assert_median_window_oracle(client, lifecycle_env.timestamps)

    # 2. 核对各纪元与历史快照，确认创世块仍无经济状态。
    cur_num = int(assert_epoch_view_schema(client.get_current_epoch())["number"], 16)
    assert cur_num >= 3
    assert client.get_block_economic_state(lifecycle_env.genesis_hash) is None
    gen_tgt = client.get_header(lifecycle_env.genesis_hash, "0x1")["compact_target"]
    for ep_i in range(0, cur_num + 1):
        ep_v = assert_epoch_view_schema(client.get_epoch_by_number(hex(ep_i)))
        assert int(ep_v["start_number"], 16) == ep_i * 10
        assert int(ep_v["length"], 16) == 10 and ep_v["compact_target"] == gen_tgt
    for future_e in (cur_num + 1, cur_num + 100, U64_MAX):
        assert client.get_epoch_by_number(hex(future_e)) is None

    raw_tip = assert_jsonrpc_result(client.call_full("get_tip_block_number", []))
    tip_num = assert_wire_hex_uint(raw_tip, "get_tip_block_number")
    assert raw_tip == hex(tip_num) == client.get_tip_header("0x1")["number"]
    assert (
        client.get_block_hash("0x0") == lifecycle_env.genesis_consensus["genesis_hash"]
    )
    for height in (0, 1, 9, 10, 16, 36, 37, tip_num):
        h_val = assert_wire_h256(client.get_block_hash(hex(height)), f"hash[{height}]")
        assert h_val == client.get_header_by_number(hex(height), "0x1")["hash"]
    assert client.get_block_hash(hex(tip_num + 1)) is None
    assert client.get_block_hash(hex(U64_MAX)) is None

    assert "h37" in lifecycle_env.state_snaps
    for key, snap in lifecycle_env.state_snaps.items():
        if key == "h0":
            continue
        asserter.assert_inv_chain_10_epochs(snap, linear_only=False)
        asserter.assert_inv_chain_11_blockchain_info(snap)
        asserter.assert_inv_chain_13_consensus_and_deployments(snap)
    asserter.assert_all(
        asserter.capture(),
        ChainReconcileOptions(sample_heights=(0, 1, 9, 10, 36, 37, tip_num)),
    )
    assert client.get_consensus() == lifecycle_env.genesis_consensus


# ---------------------------------------------------------------------------
# Phase 4 Helpers & Test: generate_block_with_template, generate_epochs & DAO P2
# ---------------------------------------------------------------------------


def _assert_generate_block_with_template_behaviors(env: LifecycleEnv) -> None:
    """Verify `CMM-OUT-13` (auto-recalc DAO) & `CMM-OUT-14` (skip HeaderVerifier / -1)."""
    client = env.client
    secp_dep = env.dao_ctx.dev_ctx.secp256k1_dep_group
    h_tx_tpl = client.send_transaction(
        _make_simple_tx(env.alloc_cell(), 5_000, secp_dep), "passthrough"
    )
    _wait_template_proposals(client, [proposal_short_id(h_tx_tpl)])
    env.mine_linear(PureBlockBuildOptions(False, True, False))
    env.mine_linear(PureBlockBuildOptions(False, False, False))

    tpl_zero_dao = deepcopy(_wait_template_txs(client, [h_tx_tpl]))
    exp_dao = client.calculate_dao_field(tpl_zero_dao)
    tpl_zero_dao["dao"] = ZERO_H256
    h_gbt = assert_wire_h256(
        generate_block_with_template_pure(client, tpl_zero_dao), "gbt_hash"
    )
    env.asserter.assert_inv_chain_02_cycles_and_dao(h_gbt, expected_dao=exp_dao)

    for extreme_ts in ("0x0", hex(int(time.time() * 1000) + 120_000)):
        tpl_ts = deepcopy(client.get_block_template())
        tpl_ts["current_time"] = extreme_ts
        h_ext = assert_wire_h256(
            generate_block_with_template_pure(client, tpl_ts), "gbt_ts_hash"
        )
        assert client.get_header(h_ext, "0x1")["timestamp"] == extreme_ts

    unprop_tx = _make_simple_tx(env.alloc_cell(), 5_000, secp_dep)
    tpl_bad = deepcopy(client.get_block_template())
    tpl_bad["transactions"].append(
        {
            "hash": calc_tx_hash(unprop_tx),
            "required": False,
            "cycles": "0x0",
            "depends": None,
            "data": unprop_tx,
        }
    )
    assert_jsonrpc_error(
        client.call_full("generate_block_with_template", [tpl_bad]), -1, "Commit"
    )


def _assert_generate_epochs_fractions(client: RPCClient) -> None:
    """Verify `CMM-OUT-12`: zero, integer & fractional `generate_epochs` bounds."""
    tip_before_0 = client.get_tip_block_number()
    ep_before_0 = client.get_tip_header("0x1")["epoch"]
    ret_0 = assert_wire_hex_uint(client.generate_epochs("0x0"), "generate_epochs(0x0)")
    assert hex(ret_0) == ep_before_0 and client.get_tip_block_number() == tip_before_0

    for delta_hex in ("0x1", "0x2", "0x20001000000", "0x40001000001"):
        old_ep = unpack_epoch_number_with_fraction(
            int(client.get_tip_header("0x1")["epoch"], 16)
        )
        d_num, d_idx, d_len = unpack_epoch_number_with_fraction(int(delta_hex, 16))
        ret_ep_hex = client.generate_epochs(delta_hex)
        new_tip = client.get_tip_header("0x1")
        assert ret_ep_hex == new_tip["epoch"]
        new_ep = unpack_epoch_number_with_fraction(int(new_tip["epoch"], 16))
        cur_ep = client.get_current_epoch()
        assert new_ep[0] == int(cur_ep["number"], 16)
        assert new_ep[2] == int(cur_ep["length"], 16)
        prev_ep = unpack_epoch_number_with_fraction(
            int(client.get_header(new_tip["parent_hash"], "0x1")["epoch"], 16)
        )
        target_r = old_ep[0] + old_ep[1] / old_ep[2] + d_num + d_idx / (d_len or 1)
        assert new_ep[0] + new_ep[1] / new_ep[2] + 1e-12 >= target_r
        assert prev_ep[0] + prev_ep[1] / prev_ep[2] < target_r + 1e-12


def _assert_dao_phase2_and_dao_field_interest(env: LifecycleEnv) -> None:
    """Verify `CPD-OUT-24` (`M - fee` vs `M + 1`) & `CMM-OUT-15(d)` (`S_i` delta)."""
    client = env.client
    assert env.dao_p1_same_cell is not None
    client.generate_epochs("0xb6")
    dep_hdr = client.get_header(env.dao_dep1_block_hash, "0x1")
    p1_hdr = client.get_header(env.dao_p1_same_block_hash, "0x1")
    max_withdraw = env.asserter.assert_inv_chain_09_dao_withdraw(
        {"tx_hash": env.dao_dep1_hash, "index": "0x0"},
        {"tx_hash": env.dao_p1_same_hash, "index": "0x0"},
    )
    assert max_withdraw > env.dao_p1_same_cell.capacity

    p2_over = build_dao_withdraw_p2_tx(
        DaoWithdrawP2Params(
            dao_ctx=env.dao_ctx,
            phase1_cell=env.dao_p1_same_cell,
            deposit_block_hash=env.dao_dep1_block_hash,
            withdraw_block_hash=env.dao_p1_same_block_hash,
            deposit_epoch=int(dep_hdr["epoch"], 16),
            withdraw_epoch=int(p1_hdr["epoch"], 16),
            withdraw_capacity=max_withdraw + 1,
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    assert "error" in client.call_full("send_transaction", [p2_over, "passthrough"])

    p2_valid = build_dao_withdraw_p2_tx(
        DaoWithdrawP2Params(
            dao_ctx=env.dao_ctx,
            phase1_cell=env.dao_p1_same_cell,
            deposit_block_hash=env.dao_dep1_block_hash,
            withdraw_block_hash=env.dao_p1_same_block_hash,
            deposit_epoch=int(dep_hdr["epoch"], 16),
            withdraw_epoch=int(p1_hdr["epoch"], 16),
            withdraw_capacity=max_withdraw - 5_000,
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    h_p2 = client.send_transaction(p2_valid, "passthrough")
    _wait_template_proposals(client, [proposal_short_id(h_p2)])
    for _ in range(PROPOSAL_WINDOW_CLOSEST):
        next_n = client.get_tip_block_number() + 1
        client.generate_block()
        _wait_tip_and_pool(client, next_n)

    tpl_p2 = assert_block_template_schema(_wait_template_txs(client, [h_p2]))
    p2_in_out = env.dao_p1_same_tx["outputs"][0]
    p2_u_delta = (
        _cellbase_occupied_capacity(tpl_p2)
        + occupied_capacity(p2_valid["outputs"][0], p2_valid["outputs_data"][0])
        - occupied_capacity(p2_in_out, env.dao_p1_same_tx["outputs_data"][0])
    )
    interest_paid = max_withdraw - int(p2_in_out["capacity"], 16)
    assert interest_paid > 0
    exp_dao_p2 = _calc_expected_dao_for_block_inputs(
        client, tpl_p2["parent_hash"], tpl_p2["epoch"], (p2_u_delta, interest_paid)
    )
    assert client.calculate_dao_field(tpl_p2) == exp_dao_p2 == tpl_p2["dao"]

    h_p2_blk = client.generate_block()
    wait_tx_pool_synced(client)
    env.asserter.assert_inv_chain_02_cycles_and_dao(h_p2_blk, expected_dao=exp_dao_p2)
    assert (
        client.get_transaction(h_p2, "0x2", False)["tx_status"]["status"] == "committed"
    )


# TEST-MAP: CMM-OUT-12
# TEST-MAP: CMM-OUT-13
# TEST-MAP: CMM-OUT-14
# TEST-MAP: CPD-OUT-24
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids(
    "CMM-OUT-12",
    "CMM-OUT-13",
    "CMM-OUT-14",
    "CPD-OUT-24",
)
def test_l0_phase4_mutators_and_dao_phase2_withdrawal(
    lifecycle_env: LifecycleEnv,
) -> None:
    """Verify `generate_block_with_template`, `generate_epochs` & DAO Phase 2 `M`/`M+1`."""
    lifecycle_env.ensure_phase2_epoch1_and_delay()
    if lifecycle_env.dao_p1_same_cell is None:
        _commit_and_assert_dao_phase1(lifecycle_env)
    _assert_generate_block_with_template_behaviors(lifecycle_env)
    _assert_generate_epochs_fractions(lifecycle_env.client)
    _assert_dao_phase2_and_dao_field_interest(lifecycle_env)


# ---------------------------------------------------------------------------
# Aux Isolated L0 Node 1: IBD Latch, Out-of-Order Median, ceil(81/8), CBH-ST-11, Reorg
# ---------------------------------------------------------------------------


def _assert_aux_single_node_reorg(
    r_client: RPCClient, nv_hash: str, nv_num: int
) -> None:
    """Verify `CES-ST-08` State #6: single-node Reorg & full `ChainAsserter`."""
    fork_b1 = build_side_chain_block(
        r_client,
        r_client.get_block_hash(hex(nv_num - 1)),
        SideChainBlockOptions(nonce="0x901"),
    )
    b1_hash = assert_wire_h256(r_client.submit_block("0x0", fork_b1), "b1_hash")
    fork_b2 = deepcopy(fork_b1)
    ep_n, ep_i, ep_l = unpack_epoch_number_with_fraction(
        int(fork_b1["header"]["epoch"], 16)
    )
    fork_b2["header"].update(
        {
            "parent_hash": b1_hash,
            "number": hex(nv_num + 1),
            "timestamp": hex(int(fork_b1["header"]["timestamp"], 16) + 1000),
            "nonce": "0x902",
            "epoch": hex(pack_epoch_number_with_fraction(ep_n, ep_i + 1, ep_l)),
        }
    )
    fork_b2["transactions"][0]["inputs"][0]["since"] = fork_b2["header"]["number"]
    b2_tpl = {
        **deepcopy(r_client.get_block_template()),
        "number": fork_b2["header"]["number"],
        "epoch": fork_b2["header"]["epoch"],
        "parent_hash": b1_hash,
        "current_time": fork_b2["header"]["timestamp"],
        "transactions": [],
        "proposals": [],
        "uncles": [],
        "cellbase": {
            "hash": calc_tx_hash(fork_b2["transactions"][0]),
            "cycles": None,
            "data": fork_b2["transactions"][0],
        },
    }
    fork_b2["header"]["dao"] = r_client.calculate_dao_field(b2_tpl)
    b2_hash = assert_wire_h256(
        submit_block_without_verify(r_client, fork_b2, broadcast=False), "b2_hash"
    )
    _wait_tip_and_pool(r_client, nv_num + 1)
    _wait_block_filter_ready(r_client, b2_hash)
    assert r_client.get_tip_header("0x1")["hash"] == b2_hash
    r_asserter = ChainAsserter(r_client)
    r_asserter.assert_all(
        r_asserter.capture(),
        ChainReconcileOptions(
            check_filter_chain=True,
            check_epoch_linear=False,
            sample_heights=(0, nv_num, nv_num + 1),
        ),
    )
    r_asserter.assert_inv_chain_03_fork_isolation(nv_hash)


def _assert_aux_post_restart_checks(r_client: RPCClient, gen_hash: str) -> None:
    """Verify `CES-OUT-16`, `CES-OUT-04(81)`, `CBH-ST-11`, and `CES-ST-08` State #6."""
    assert r_client.get_tip_block_number() == 0
    assert r_client.get_blockchain_info()["is_initial_block_download"] is True

    for raw_ts in (1000, 5000, 3000, 4000, 3500):
        tpl_oo = deepcopy(r_client.get_block_template())
        tpl_oo["current_time"] = hex(raw_ts)
        generate_block_with_template_pure(r_client, tpl_oo)
    assert (
        int(r_client.get_block_median_time(r_client.get_block_hash("0x4")), 16) == 3000
    )
    assert (
        int(r_client.get_block_median_time(r_client.get_block_hash("0x5")), 16) == 3500
    )

    r_client.generate_epochs("0x1")
    assert (
        int(assert_epoch_view_schema(r_client.get_epoch_by_number("0x1"))["length"], 16)
        == 11
    )

    tpl_nv = r_client.get_block_template()
    nv_blk = build_block_from_template_pure(
        tpl_nv,
        PureBlockBuildOptions(
            False,
            False,
            False,
            timestamp_ms=int(r_client.get_tip_header("0x1")["timestamp"], 16) + 1000,
        ),
    )
    nv_hash = assert_wire_h256(
        submit_block_without_verify(r_client, nv_blk, broadcast=False), "nv_hash"
    )
    nv_num = int(tpl_nv["number"], 16)
    _wait_tip_and_pool(r_client, nv_num)
    _wait_block_filter_ready(r_client, nv_hash)
    _assert_block_cartesian_matrix(r_client, gen_hash, 0, expect_no_verify=False)
    _assert_block_cartesian_matrix(r_client, nv_hash, nv_num, expect_no_verify=True)
    _assert_aux_single_node_reorg(r_client, nv_hash, nv_num)


# TEST-MAP: CES-OUT-16
# TEST-MAP: CES-OUT-21
# TEST-MAP: CBH-ST-11
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-CH-13")
@pytest.mark.atomic_ids(
    "CES-OUT-16",
    "CES-OUT-21",
    "CBH-ST-11",
)
def test_l0_aux_ibd_latch_out_of_order_median_cartesian_and_reorg(
    chain_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """Verify IBD 24h/latch/restart, out-of-order median, ceil(81/8), CBH-ST-11 & Reorg.

    Locks upstream behavior:
    - `FIND-CH-13` (`shared/src/shared.rs:384-393`): `is_initial_block_download`
      latches to `false` in an in-process `AtomicBool`; `truncate(genesis)` keeps
      it `false` until the node process restarts.
    """
    node = chain_custom_node_factory(
        CustomNodeSpec(
            name="chain_v2_aux_ibd",
            premine_blocks=0,
            spec_overrides={
                "params.genesis_epoch_length": 10,
                "params.epoch_duration_target": 81,
                "params.permanent_difficulty_in_dummy": True,
                "params.cellbase_maturity": (1 << 40) | 4,
            },
            wait_indexer=True,
        )
    )
    client = node.getClient()
    gen_hash = client.get_block_hash("0x0")

    assert client.get_consensus()["cellbase_maturity"] == "0x10000000004"
    assert client.get_blockchain_info()["is_initial_block_download"] is True

    # Step 2: now - 25h (> 24h MAX_TIP_AGE) -> IBD stays True
    tpl1 = deepcopy(client.get_block_template())
    tpl1["current_time"] = hex(int(time.time() * 1000) - 25 * 3600 * 1000)
    generate_block_with_template_pure(client, tpl1)
    assert client.get_blockchain_info()["is_initial_block_download"] is True

    # Step 3: now -> IBD flips to False & latches
    tpl2 = deepcopy(client.get_block_template())
    tpl2["current_time"] = hex(int(time.time() * 1000))
    generate_block_with_template_pure(client, tpl2)
    assert client.get_blockchain_info()["is_initial_block_download"] is False

    # Step 4: truncate(genesis) -> same process stays False (one-way latch)
    client.truncate(gen_hash)
    wait_tx_pool_synced(client)
    assert client.get_tip_block_number() == 0
    assert client.get_blockchain_info()["is_initial_block_download"] is False

    # Step 5: graceful restart resets latch -> returns True at genesis
    with _graceful_restart_light_node(node) as restarted:
        _assert_aux_post_restart_checks(restarted.getClient(), gen_hash)


# ---------------------------------------------------------------------------
# Aux Isolated L0 Node 2: Eaglesong PoW (`CMM-IN-12(a)` & `CMM-IN-17(b)`)
# ---------------------------------------------------------------------------


_POW_INVALID_NONCE_RE = re.compile(r"Pow\(InvalidNonce(?::|\))")


def _assert_eaglesong_invalid_nonce_err(resp: Dict[str, Any]) -> Dict[str, Any]:
    """Assert `-3` JSON-RPC error for exact `Pow(InvalidNonce)` (rejects prefix collisions)."""
    err = assert_jsonrpc_error(resp, -3)
    text = f"{err.get('message', '')} {err.get('data', '')}"
    assert _POW_INVALID_NONCE_RE.search(
        text
    ), f"Expected exact Pow(InvalidNonce) error, got: {err!r}"
    return err


def _assert_eaglesong_clean_pow_reject(client: RPCClient, prop_id: str) -> None:
    """Assert valid-root block with invalid Eaglesong nonce rejects with `Pow(InvalidNonce)`."""
    tpl = assert_block_template_schema(client.get_block_template())
    for probe in range(64):
        clean_blk = build_block_from_template_pure(
            tpl,
            PureBlockBuildOptions(
                include_transactions=False,
                include_proposals=False,
                include_uncles=False,
                extra_proposals=[prop_id],
                nonce=hex(probe),
            ),
        )
        resp = client.call_full("submit_block", [tpl["work_id"], clean_blk])
        if "error" in resp:
            _assert_eaglesong_invalid_nonce_err(resp)
            return
    raise AssertionError("Expected at least one invalid Eaglesong nonce")


def _assert_eaglesong_tampered_roots_into_view(client: RPCClient, prop_id: str) -> None:
    """Assert all 3 tampered roots reject `InvalidNonce` & commit bound header on valid nonce."""
    tpl = assert_block_template_schema(client.get_block_template())
    tampered_base = build_block_from_template_pure(
        tpl,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_proposals=[prop_id],
            use_zero_roots=True,
        ),
    )

    saw_pow_reject = False
    accepted_pair: Optional[Tuple[str, Dict[str, Any]]] = None
    for probe in range(1, 65):
        cand = deepcopy(tampered_base)
        cand["header"]["nonce"] = hex(probe)
        resp = client.call_full("submit_block", [tpl["work_id"], cand])
        if "error" in resp:
            err = _assert_eaglesong_invalid_nonce_err(resp)
            assert "merkle" not in json.dumps(err).lower()
            saw_pow_reject = True
        elif accepted_pair is None:
            blk_hash = assert_wire_h256(
                assert_jsonrpc_result(resp), "eaglesong_into_view_hash"
            )
            accepted_pair = (blk_hash, cand)
        if saw_pow_reject and accepted_pair is not None:
            break
    assert saw_pow_reject, "Expected invalid Eaglesong nonce on tampered block"
    assert accepted_pair is not None, "Expected valid Eaglesong nonce on tampered block"
    accepted_hash, accepted_blk = accepted_pair
    onchain_blk = assert_block_view_schema(
        client.get_block(accepted_hash, "0x2", False), accepted_hash
    )
    _assert_into_view_rewrote_only_three_roots(accepted_blk, accepted_hash, onchain_blk)


# TEST-MAP: CMM-IN-12
# TEST-MAP: CMM-IN-17
@pytest.mark.atomic_ids("CMM-IN-12", "CMM-IN-17")
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-CH-08")
def test_l0_aux_eaglesong_pow_and_into_view_sentinel(
    chain_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """1. 在独立 Eaglesong 链上用正确三根与错误 nonce 验证拒收。
    2. 改写三根，分别验证无效 nonce 被拒、有效 nonce 按重算的头上链。

    Locks upstream behavior:
    - `FIND-CH-08` (`rpc/src/module/miner.rs:260-262`): even with all 3 roots
      tampered on Eaglesong PoW, `into_view()` overwrites them before verification,
      rejecting invalid nonces with `-3 Pow` and accepting valid nonces on-chain
      with the 3 recomputed roots.
    """
    # 1. CMM-IN-12(a)：正确三根，锁定 Pow(InvalidNonce)。
    node = chain_custom_node_factory(
        CustomNodeSpec(
            name="chain_v2_eaglesong",
            premine_blocks=0,
            # Difficulty=2 (target=2^255): ~50% of nonces fail Eaglesong PoW and
            # ~50% pass, allowing deterministic distinction of invalid vs valid nonce.
            spec_overrides={
                "pow.func": "Eaglesong",
                "genesis.compact_target": 0x20800000,
            },
            ckb_config_overrides={
                "ckb_rpc_modules": [
                    "Net",
                    "Pool",
                    "Miner",
                    "Chain",
                    "Stats",
                    "Experiment",
                ]
            },
            wait_indexer=False,
        )
    )
    client = node.getClient()
    prop_id = "0x112233445566778899aa"
    _assert_eaglesong_clean_pow_reject(client, prop_id)

    # 2. CMM-IN-17(b)：头根覆写与 nonce 判定分别对账。
    _assert_eaglesong_tampered_roots_into_view(client, prop_id)


# ---------------------------------------------------------------------------
# L1 Core (4 points): Peer Broadcast, Concurrent generate_block & Timestamp Drift
# ---------------------------------------------------------------------------


def _submit_and_verify_ws_tip(
    client_a: RPCClient,
    ws_port: int,
    pre_tpl: Dict[str, Any],
    tx_a_hash: str,
) -> str:
    """Subscribe to `new_tip_block`, submit block, verify WS & `INV-CHAIN-14`."""
    ws_conn = create_connection(f"ws://127.0.0.1:{ws_port}", timeout=10)
    try:
        ws_conn.send(
            json.dumps(
                {
                    "id": 1,
                    "jsonrpc": "2.0",
                    "method": "subscribe",
                    "params": ["new_tip_block"],
                }
            )
        )
        assert "result" in json.loads(ws_conn.recv())
        blk_payload = build_block_from_template_pure(
            pre_tpl, PureBlockBuildOptions(True, True, False)
        )
        blk_hash = assert_wire_h256(
            client_a.submit_block(pre_tpl["work_id"], blk_payload), "l1_submit_hash"
        )
        _wait_tip_and_pool(client_a, int(pre_tpl["number"], 16))
        ChainAsserter(client_a).assert_inv_chain_14_template_and_post_commit(
            blk_hash, committed_tx_hashes=[tx_a_hash], pre_template=pre_tpl
        )
        ws_blk = json.loads(json.loads(ws_conn.recv())["params"]["result"])
        assert ws_blk["header"]["hash"] == blk_hash
        return blk_hash
    finally:
        ws_conn.close()


# TEST-MAP: CMM-OUT-06
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CMM-OUT-06")
def test_l1_submit_block_broadcast_and_side_effects(
    chain_dual_nodes: Callable[..., Tuple[CkbNode, CkbNode]],
) -> None:
    """Verify `submit_block` full side-effects, WS `new_tip_block` & RelayV3 sync."""
    ws_port = find_free_port("127.0.0.1")
    node_a, node_b = chain_dual_nodes(
        CustomNodeSpec(
            name="chain_v2_l1_submit",
            premine_blocks=12,
            spec_overrides=SHORT_EPOCH_SPEC,
            ckb_config_overrides={
                "ckb_ws_listen_address": f"127.0.0.1:{ws_port}",
                "ckb_rpc_modules": [
                    "Net",
                    "Pool",
                    "Miner",
                    "Chain",
                    "Stats",
                    "Subscription",
                    "Experiment",
                    "IntegrationTest",
                    "Indexer",
                ],
            },
            wait_indexer=True,
        ),
        connect=True,
    )
    client_a, client_b = node_a.getClient(), node_b.getClient()
    dao_ctx = discover_dao_context(client_a)
    tx_a = _make_simple_tx(
        dao_ctx.dev_ctx.account1_cell, 5_000, dao_ctx.dev_ctx.secp256k1_dep_group
    )
    tx_a_hash = client_a.send_transaction(tx_a, "passthrough")
    _wait_template_proposals(client_a, [proposal_short_id(tx_a_hash)])
    mine_block_pure(client_a, PureBlockBuildOptions(False, True, False))
    mine_block_pure(client_a, PureBlockBuildOptions(False, False, False))
    _wait_node_synced(client_a, client_b)

    pre_tpl = assert_block_template_schema(_wait_template_txs(client_a, [tx_a_hash]))
    blk_hash = _submit_and_verify_ws_tip(client_a, ws_port, pre_tpl, tx_a_hash)
    _wait_node_synced(client_a, client_b)
    assert client_b.get_tip_header("0x1")["hash"] == blk_hash
    assert (
        client_b.get_transaction(tx_a_hash, "0x2", False)["tx_status"]["status"]
        == "committed"
    )


def _generate_blocks_synced(client: RPCClient, count: int) -> None:
    """Call `generate_block()` `count` times, waiting for tip & pool sync each step."""
    for _ in range(count):
        next_n = client.get_tip_block_number() + 1
        client.generate_block()
        _wait_tip_and_pool(client, next_n)


def _assert_concurrent_generate_block(node_a: CkbNode) -> None:
    """Verify `CMM-OUT-11`: 8 concurrent `generate_block()` calls succeed cleanly."""
    client_a = node_a.getClient()
    tip_pre = client_a.get_tip_block_number()
    rpc_url = node_a.rpcUrl

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(
                lambda _: RPCClient(rpc_url).call_full("generate_block", []), range(8)
            )
        )
    hashes = [assert_wire_h256(assert_jsonrpc_result(r), "conc_gen") for r in results]
    assert len(hashes) == 8
    tip_post = client_a.get_tip_block_number()
    assert tip_pre < tip_post <= tip_pre + 8
    _wait_block_filter_ready(client_a, client_a.get_tip_header("0x1")["hash"])
    asserter = ChainAsserter(client_a)
    asserter.assert_all(
        asserter.capture(), ChainReconcileOptions(sample_heights=(0, tip_post))
    )


# TEST-MAP: CMM-OUT-10
# TEST-MAP: CMM-OUT-11
# TEST-MAP: CES-OUT-22
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CMM-OUT-10", "CMM-OUT-11", "CES-OUT-22")
def test_l1_generate_block_broadcast_and_concurrent_dedup(
    chain_dual_nodes: Callable[..., Tuple[CkbNode, CkbNode]],
) -> None:
    """1. 互联双节点，拆分输入并同步已确认的交易。
    2. 出块跨过提案窗口，核对交易状态、对端链尖和两端空警报。
    3. 并发请求出块，检查去重效果。
    """
    # 1. 互联双节点，拆分输入并同步已确认的交易。
    node_a, node_b = chain_dual_nodes(
        CustomNodeSpec(
            name="chain_v2_l1_gen",
            premine_blocks=12,
            spec_overrides=SHORT_EPOCH_SPEC,
            wait_indexer=True,
        ),
        connect=True,
    )
    client_a, client_b = node_a.getClient(), node_b.getClient()
    dao_ctx = discover_dao_context(client_a)
    secp_dep = dao_ctx.dev_ctx.secp256k1_dep_group
    acct = dao_ctx.dev_ctx.account1_cell
    chunk = 100_000 * SHANNON_PER_CKB
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[acct],
            fee=5_000,
            outputs=[
                OutputSpec(chunk, acct.lock),
                OutputSpec(acct.capacity - chunk - 5_000, acct.lock),
            ],
            cell_deps=[secp_dep],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    split_h = client_a.send_transaction(split_tx, "passthrough")
    _wait_template_proposals(client_a, [proposal_short_id(split_h)])
    _generate_blocks_synced(client_a, PROPOSAL_WINDOW_CLOSEST)
    _wait_template_txs(client_a, [split_h])
    _generate_blocks_synced(client_a, 1)
    _wait_node_synced(client_a, client_b)

    # 2. 出块跨过提案窗口，核对交易状态、对端链尖和两端空警报。
    tx1_h = client_a.send_transaction(
        _make_simple_tx(make_output_cell_input(split_tx, 0), 5_000, secp_dep),
        "passthrough",
    )
    _wait_template_proposals(client_a, [proposal_short_id(tx1_h)])
    _generate_blocks_synced(client_a, PROPOSAL_WINDOW_CLOSEST)
    _wait_template_txs(client_a, [tx1_h])
    assert (
        client_a.get_transaction(tx1_h, "0x2", False)["tx_status"]["status"]
        == "proposed"
    )

    tx2_h = client_a.send_transaction(
        _make_simple_tx(make_output_cell_input(split_tx, 1), 5_000, secp_dep),
        "passthrough",
    )
    _wait_template_proposals(client_a, [proposal_short_id(tx2_h)])
    tip_before = client_a.get_tip_block_number()
    blk_h = assert_wire_h256(client_a.generate_block(), "gen_block_hash")
    _wait_tip_and_pool(client_a, tip_before + 1)
    assert (
        client_a.get_transaction(tx1_h, "0x2", False)["tx_status"]["status"]
        == "committed"
    )
    assert client_a.get_pool_tx_detail_info(tx2_h)["entry_status"] == "gap"
    ChainAsserter(client_a).assert_inv_chain_02_cycles_and_dao(blk_h)
    _wait_node_synced(client_a, client_b)
    assert client_a.get_blockchain_info()["alerts"] == []
    assert client_b.get_blockchain_info()["alerts"] == []
    assert client_b.get_tip_header("0x1")["hash"] == blk_h

    # 3. 并发请求出块，检查去重效果。
    _assert_concurrent_generate_block(node_a)


# TEST-MAP: CMM-ST-07
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CMM-ST-07")
def test_l1_generate_epochs_timestamp_drift_peer_sync(
    chain_dual_nodes: Callable[..., Tuple[CkbNode, CkbNode]],
    chain_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """Verify `generate_epochs` peer sync within +15s vs `BlockTimeTooNew` rejection."""
    tiny_epoch_spec: Dict[str, Any] = {
        "params.genesis_epoch_length": 1,
        "params.epoch_duration_target": 8,
        "params.permanent_difficulty_in_dummy": True,
    }
    node_a, node_b = chain_dual_nodes(
        CustomNodeSpec(
            name="chain_v2_l1_drift",
            premine_blocks=2,
            spec_overrides=tiny_epoch_spec,
            wait_indexer=False,
        ),
        connect=True,
    )
    client_a, client_b = node_a.getClient(), node_b.getClient()

    client_a.generate_epochs("0x1")
    tip_a_ok = client_a.get_tip_header("0x1")
    assert int(tip_a_ok["timestamp"], 16) <= int(time.time() * 1000) + 15_000
    _wait_node_synced(client_a, client_b)
    assert client_b.get_tip_header("0x1")["hash"] == tip_a_ok["hash"]

    tpl_future = deepcopy(client_a.get_block_template())
    tpl_future["current_time"] = hex(int(time.time() * 1000) + 60_000)
    generate_block_with_template_pure(client_a, tpl_future)
    client_a.generate_epochs("0x2")
    tip_a_future = client_a.get_tip_header("0x1")
    assert int(tip_a_future["timestamp"], 16) > int(time.time() * 1000) + 20_000

    node_c = chain_custom_node_factory(
        CustomNodeSpec(
            name="chain_v2_l1_drift_c",
            premine_blocks=0,
            spec_overrides=tiny_epoch_spec,
            ckb_config_overrides={"ckb_logger_filter": "info,ckb_sync=debug"},
            wait_indexer=False,
        )
    )
    connect_nodes(node_a, node_c, wait_sync=False)
    log_path_c = Path(node_c.ckb_dir) / "node.log"

    def _c_rejected_future_time() -> bool:
        if not log_path_c.is_file():
            return False
        log_text = log_path_c.read_text(encoding="utf-8", errors="ignore")
        return "BlockTimeTooNew" in log_text or "HeadersIsInvalid" in log_text

    wait_until(
        _c_rejected_future_time,
        timeout=15.0,
        interval=0.1,
        desc="node C logs BlockTimeTooNew/HeadersIsInvalid",
    )
    assert node_c.getClient().get_tip_block_number() < int(tip_a_future["number"], 16)
