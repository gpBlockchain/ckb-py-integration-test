# pylint: disable=too-many-lines
"""Domain 2 (FG-POOL-02 / 2.B.2) single-node lifecycle & multi-view reconciliation suite.

Covers all 108 atomic test points assigned to `FG-POOL-02` (93 `l0_smoke` + 15 `l1_core`)
across `get_transaction`, `send_transaction`, `get_raw_tx_pool`, `tx_pool_info`,
`get_pool_tx_detail_info`, `test_tx_pool_accept`, `estimate_cycles`,
`get_fee_rate_statistics`/`get_fee_rate_statics`, `remove_transaction`,
`clear_tx_pool`, `send_test_transaction`, `notify_transaction`, and `tx_pool_ready`.

Adheres strictly to `.pylintrc` (`max-args=5`, `max-line-length=100`), zero bare
`time.sleep()`, and zero child-process leaks.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
import uuid

import pytest

from framework.config import ACCOUNT_PRIVATE_1, MINER_PRIVATE_1
from framework.helper.tx_pool_builder import (
    AncestorChainSpec,
    BlockBuildOptions,
    DevGenesisContext,
    InputCell,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_ancestor_chain,
    build_block_from_template,
    build_rbf_replacement_tx,
    build_sized_tx,
    build_transfer_tx,
    calc_script_hash,
    calc_tx_hash,
    ckb_blake2b_hex,
    discover_dev_context,
    find_miner_live_cells,
    make_output_cell_input,
    mine_block,
    mine_empty_blocks,
    mine_tx_to_state,
    occupied_capacity,
    pack_out_point,
    pack_transaction,
    sign_secp256k1_tx,
    proposal_short_id,
    serialized_size_in_block,
    wait_tx_pool_synced,
)
from framework.light_fixture import (
    LightDevNode,
    LightNodeOptions,
    assert_jsonrpc_error,
    assert_jsonrpc_result,
    find_free_port,
    light_dev_node,
    resolve_config_path,
    wait_rpc_ready,
)
from framework.test_node import CkbNode
from framework.tx_pool_asserter import (
    ExpectedTxState,
    TX_SIZE_LIMIT,
    TxPoolAsserter,
    assert_block_template_consistent,
    assert_fee_rate_statistics_consistent,
    assert_pool_snapshot_consistent,
    assert_pool_tx_detail_schema,
    assert_preflight_matches_pool,
    assert_raw_tx_pool_schema,
    assert_tx_pool_info_schema,
    assert_tx_schema,
    assert_tx_verbosity_triplet,
    assert_tx_views_reconciled,
    assert_wire_h256,
    assert_wire_hex_uint,
    calc_min_fee,
    calc_min_replace_fee,
    calc_tx_weight,
    wait_until,
)

pytestmark = [pytest.mark.domain_tx_pool]

_ZERO_H256 = "0x" + "00" * 32
_FULL_H256 = "0x" + "ff" * 32
_UNKNOWN_H256 = "0x" + "ab" * 32
_UNKNOWN_H256_PREFLIGHT = "0x" + "cd" * 32
_ZERO_DAO_DATA = "0x0000000000000000"


# ---------------------------------------------------------------------------
# Minimal Pure-Python RISC-V 64-bit ELF Builders (Zero External Binaries)
# ---------------------------------------------------------------------------


def _enc_i(imm: int, rs1: int, funct3: int, rd_reg: int) -> int:
    return ((imm & 0xFFF) << 20) | (rs1 << 15) | (funct3 << 12) | (rd_reg << 7) | 0x13


def _enc_b_bne(imm: int, rs2: int, rs1: int) -> int:
    b12 = (imm >> 12) & 1
    b10_5 = (imm >> 5) & 0x3F
    b4_1 = (imm >> 1) & 0xF
    b11 = (imm >> 11) & 1
    return (
        (b12 << 31)
        | (b10_5 << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (1 << 12)
        | (b4_1 << 8)
        | (b11 << 7)
        | 0x63
    )


def _enc_u(imm20: int, rd_reg: int) -> int:
    return ((imm20 & 0xFFFFF) << 12) | (rd_reg << 7) | 0x37


def _enc_sd(imm: int, rs2: int, rs1: int) -> int:
    return (
        (((imm >> 5) & 0x7F) << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (3 << 12)
        | ((imm & 0x1F) << 7)
        | 0x23
    )


def _enc_jal(imm: int, rd_reg: int) -> int:
    b20 = (imm >> 20) & 1
    b10_1 = (imm >> 1) & 0x3FF
    b11 = (imm >> 11) & 1
    b19_12 = (imm >> 12) & 0xFF
    return (
        (b20 << 31)
        | (b10_1 << 21)
        | (b11 << 20)
        | (b19_12 << 12)
        | (rd_reg << 7)
        | 0x6F
    )


def _pack_riscv_elf(code: bytes, with_rw_segment: bool = False) -> bytes:
    e_ehsize, e_phentsize = 64, 56
    phnum = 2 if with_rw_segment else 1
    code_off = e_ehsize + phnum * e_phentsize
    vaddr = 0x10000
    filesz = code_off + len(code)
    ehdr = struct.pack(
        "<16sHHIQQQIHHHHHH",
        b"\x7fELF\x02\x01\x01" + b"\x00" * 9,
        2,
        243,
        1,
        vaddr + code_off,
        e_ehsize,
        0,
        0,
        e_ehsize,
        e_phentsize,
        phnum,
        0,
        0,
        0,
    )
    phdr_rx = struct.pack("<IIQQQQQQ", 1, 5, 0, vaddr, vaddr, filesz, filesz, 0x1000)
    if not with_rw_segment:
        return ehdr + phdr_rx + code
    phdr_rw = struct.pack("<IIQQQQQQ", 1, 6, 0, 0x18000, 0x18000, 0, 0x20000, 0x1000)
    return ehdr + phdr_rx + phdr_rw + code


def _make_riscv_loop_elf(loops: int, exit_code: int = 0) -> bytes:
    """Build a minimal 64-bit RISC-V ELF that loops `loops` times and exits."""
    insns: List[int] = [_enc_i(0, 0, 0, 10)]
    if loops > 0:
        chunks: List[int] = []
        rem = loops
        while rem > 0:
            chunks.append(rem & 0x7FF)
            rem >>= 11
        for idx, chunk in enumerate(reversed(chunks)):
            if idx > 0:
                insns.append(_enc_i(11, 10, 1, 10))
            if chunk:
                insns.append(_enc_i(chunk, 10, 0, 10))
        insns.append(_enc_i(-1, 10, 0, 10))
        insns.append(_enc_b_bne(-4, 0, 10))
    insns.extend([_enc_i(exit_code, 0, 0, 10), _enc_i(93, 0, 0, 17), 0x00000073])
    code = b"".join(struct.pack("<I", word) for word in insns)
    return _pack_riscv_elf(code, with_rw_segment=False)


def _make_burn_cycles_elf() -> bytes:
    """Build a 228B RISC-V ELF calling `ckb_load_cell_data(64KB)` to exceed max cycles fast."""
    insns = [
        _enc_u(0x20, 18),
        _enc_u(0x18, 19),
        _enc_u(0x10, 20),
        _enc_i(2047, 0, 0, 17),
        _enc_i(45, 17, 0, 17),
        _enc_sd(0, 20, 19),
        _enc_i(0, 18, 0, 10),
        _enc_i(0, 19, 0, 11),
        _enc_i(0, 0, 0, 12),
        _enc_i(0, 0, 0, 13),
        _enc_i(3, 0, 0, 14),
        0x00000073,
        _enc_jal(-28, 0),
    ]
    code = b"".join(struct.pack("<I", word) for word in insns)
    return _pack_riscv_elf(code, with_rw_segment=True)


# ---------------------------------------------------------------------------
# Shared Environment & Reusable Helpers (All <= 5 Args)
# ---------------------------------------------------------------------------


@dataclass
class ColdStartCapture:  # pylint: disable=too-many-instance-attributes
    """Snapshots captured at `tip=0` and `tip=1` before pre-mining."""

    tip0_header: Dict[str, Any]
    tip0_pool_info: Dict[str, Any]
    tip0_raw_ids: Dict[str, Any]
    tip0_raw_verbose: Dict[str, Any]
    tip0_ready: bool
    tip0_ibd_info: Dict[str, Any]
    tip0_sync_state: Dict[str, Any]
    tip0_fee_stats: Dict[str, Any]
    tip0_fee_statics: Dict[str, Any]
    tip1_fee_stats: Dict[str, Any]
    tip1_fee_statics: Dict[str, Any]


@dataclass
class DeployedContracts:  # pylint: disable=too-many-instance-attributes
    """Deployed tiny pure-Python RISC-V contracts + DAO dep on the golden node."""

    always_ok_dep: Dict[str, Any]
    always_ok_lock: Dict[str, str]
    med_loop_dep: Dict[str, Any]
    med_loop_type: Dict[str, str]
    hi_loop_dep: Dict[str, Any]
    hi_loop_type: Dict[str, str]
    burn_dep: Dict[str, Any]
    burn_type: Dict[str, str]
    fail_dep: Dict[str, Any]
    fail_type: Dict[str, str]
    dao_dep: Dict[str, Any]
    dao_type: Dict[str, str]


@dataclass
class LifecycleEnv:  # pylint: disable=too-many-instance-attributes
    """Shared module-scoped single-node environment for FG-POOL-02."""

    node: CkbNode
    dev_ctx: DevGenesisContext
    asserter: TxPoolAsserter
    cold: ColdStartCapture
    contracts: DeployedContracts
    secp_cells: List[InputCell] = field(default_factory=list)
    fast_cells: List[InputCell] = field(default_factory=list)
    dead_cell: Optional[InputCell] = None
    _secp_idx: int = 0
    _fast_idx: int = 0

    @property
    def client(self) -> Any:
        return self.node.getClient()

    def take_secp(self, count: int = 1) -> List[InputCell]:
        end = self._secp_idx + count
        assert end <= len(self.secp_cells), "Exhausted pre-split secp cells"
        chunk = self.secp_cells[self._secp_idx : end]
        self._secp_idx = end
        return chunk

    def take_fast(self, count: int = 1) -> List[InputCell]:
        end = self._fast_idx + count
        assert end <= len(self.fast_cells), "Exhausted pre-split always_ok cells"
        chunk = self.fast_cells[self._fast_idx : end]
        self._fast_idx = end
        return chunk

    def make_secp_tx(
        self,
        cell: InputCell,
        fee: int = 5_000,
        data: str = "0x",
        extra_deps: Sequence[Dict[str, Any]] = (),
    ) -> Dict[str, Any]:
        return build_transfer_tx(
            TxBuildParams(
                inputs=[cell],
                fee=fee,
                outputs_data=[data],
                cell_deps=[self.dev_ctx.secp256k1_dep_group, *extra_deps],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )

    def make_fast_tx(
        self,
        cell: InputCell,
        fee: int = 5_000,
        data: str = "0x",
        extra_deps: Sequence[Dict[str, Any]] = (),
    ) -> Dict[str, Any]:
        return build_transfer_tx(
            TxBuildParams(
                inputs=[cell],
                fee=fee,
                outputs_data=[data],
                cell_deps=[self.contracts.always_ok_dep, *extra_deps],
                sign=False,
            )
        )


def _find_dao_dep_and_type(client: Any) -> Tuple[Dict[str, Any], Dict[str, str]]:
    cons = client.get_consensus()
    dao_code_hash = cons["dao_type_hash"]
    genesis_cb = client.get_block_by_number("0x0")["transactions"][0]
    for idx, out in enumerate(genesis_cb["outputs"]):
        t_script = out.get("type")
        if t_script and calc_script_hash(t_script) == dao_code_hash:
            return (
                {
                    "out_point": {"tx_hash": genesis_cb["hash"], "index": hex(idx)},
                    "dep_type": "code",
                },
                {"code_hash": dao_code_hash, "hash_type": "type", "args": "0x"},
            )
    raise RuntimeError("DAO system cell not found in genesis")


def _capture_cold_start(client: Any) -> ColdStartCapture:
    wait_tx_pool_synced(client, timeout=10.0)
    tip0_header = client.get_tip_header()
    tip0_pool_info = client.tx_pool_info()
    tip0_raw_ids = client.get_raw_tx_pool(False)
    tip0_raw_verbose = client.get_raw_tx_pool(True)
    tip0_ready = client.tx_pool_ready()
    tip0_ibd_info = client.get_blockchain_info()
    tip0_sync_state = client.sync_state()
    tip0_fee_stats = client.call_full("get_fee_rate_statistics", [])
    tip0_fee_statics = client.call_full("get_fee_rate_statics", [])

    mine_empty_blocks(client, 1)
    tip1_fee_stats = client.call_full("get_fee_rate_statistics", [])
    tip1_fee_statics = client.call_full("get_fee_rate_statics", [])
    return ColdStartCapture(
        tip0_header=tip0_header,
        tip0_pool_info=tip0_pool_info,
        tip0_raw_ids=tip0_raw_ids,
        tip0_raw_verbose=tip0_raw_verbose,
        tip0_ready=tip0_ready,
        tip0_ibd_info=tip0_ibd_info,
        tip0_sync_state=tip0_sync_state,
        tip0_fee_stats=tip0_fee_stats,
        tip0_fee_statics=tip0_fee_statics,
        tip1_fee_stats=tip1_fee_stats,
        tip1_fee_statics=tip1_fee_statics,
    )


def _build_contract_catalog(
    deploy_hash: str,
    elfs: Sequence[bytes],
    dao_pair: Tuple[Dict[str, Any], Dict[str, str]],
) -> DeployedContracts:
    def _dep(idx: int) -> Dict[str, Any]:
        return {
            "out_point": {"tx_hash": deploy_hash, "index": hex(idx)},
            "dep_type": "code",
        }

    def _script(elf: bytes) -> Dict[str, str]:
        return {"code_hash": ckb_blake2b_hex(elf), "hash_type": "data2", "args": "0x"}

    return DeployedContracts(
        always_ok_dep=_dep(0),
        always_ok_lock=_script(elfs[0]),
        med_loop_dep=_dep(1),
        med_loop_type=_script(elfs[1]),
        hi_loop_dep=_dep(2),
        hi_loop_type=_script(elfs[2]),
        burn_dep=_dep(3),
        burn_type=_script(elfs[3]),
        fail_dep=_dep(4),
        fail_type=_script(elfs[4]),
        dao_dep=dao_pair[0],
        dao_type=dao_pair[1],
    )


def _deploy_and_split(
    client: Any, dev_ctx: DevGenesisContext
) -> Tuple[DeployedContracts, List[InputCell], List[InputCell], InputCell]:
    lock = dev_ctx.account1_cell.lock
    elfs = (
        _make_riscv_loop_elf(0, 0),
        _make_riscv_loop_elf(2_000_000, 0),
        _make_riscv_loop_elf(20_000_000, 0),
        _make_burn_cycles_elf(),
        _make_riscv_loop_elf(0, 7),
    )
    ok_lock = {
        "code_hash": ckb_blake2b_hex(elfs[0]),
        "hash_type": "data2",
        "args": "0x",
    }
    chunk_cap = 100_000 * SHANNON_PER_CKB
    used_cap = (5 * 500 + 150 * 100_000) * SHANNON_PER_CKB + 60_000
    outputs = (
        [OutputSpec(500 * SHANNON_PER_CKB, lock, data="0x" + elf.hex()) for elf in elfs]
        + [OutputSpec(chunk_cap, lock) for _ in range(30)]
        + [OutputSpec(chunk_cap, ok_lock) for _ in range(120)]
        + [OutputSpec(dev_ctx.account1_cell.capacity - used_cap, lock)]
    )
    deploy_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            fee=60_000,
            outputs=outputs,
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    deploy_hash = client.send_transaction(deploy_tx, "passthrough")
    mine_tx_to_state(client, deploy_hash, "committed")
    contracts = _build_contract_catalog(
        deploy_hash, elfs, _find_dao_dep_and_type(client)
    )
    secp_cells = [make_output_cell_input(deploy_tx, 5 + i) for i in range(30)]
    fast_cells = [make_output_cell_input(deploy_tx, 35 + i) for i in range(120)]
    return contracts, secp_cells, fast_cells, dev_ctx.account1_cell


@pytest.fixture(scope="module", name="lifecycle_env")
def fixture_lifecycle_env(request: pytest.FixtureRequest) -> Iterator[LifecycleEnv]:
    """Single default dev node observed from tip=0, pre-mined to 15 blocks, with UTXO bank."""
    options = LightNodeOptions(
        name="pool_v2_lifecycle",
        premine_blocks=0,
        wait_indexer=False,
    )
    with light_dev_node(
        options=options, keep_logs_on_error=True, request=request
    ) as node:
        client = node.getClient()
        cold = _capture_cold_start(client)
        mine_empty_blocks(client, 14)
        assert client.get_tip_block_number() == 15
        dev_ctx = discover_dev_context(client)
        contracts, secp_cells, fast_cells, dead_cell = _deploy_and_split(
            client, dev_ctx
        )
        yield LifecycleEnv(
            node=node,
            dev_ctx=dev_ctx,
            asserter=TxPoolAsserter(client),
            cold=cold,
            contracts=contracts,
            secp_cells=secp_cells,
            fast_cells=fast_cells,
            dead_cell=dead_cell,
        )


@pytest.fixture(autouse=True)
def _clean_pool_between_tests(lifecycle_env: LifecycleEnv) -> Iterator[None]:
    """Ensure every test starts with a clean tx pool."""
    lifecycle_env.client.clear_tx_pool()
    wait_tx_pool_synced(lifecycle_env.client, timeout=10.0)
    yield
    lifecycle_env.client.clear_tx_pool()


def _commit_via_submit_block(
    client: Any, txs: Sequence[Dict[str, Any]]
) -> Tuple[str, List[str]]:
    """Propose and commit `txs` in one block via `submit_block` without using tx_pool."""
    hashes = [calc_tx_hash(tx) for tx in txs]
    mine_block(
        client,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[proposal_short_id(h) for h in hashes],
        ),
    )
    mine_empty_blocks(client, 1)
    blk_hash = mine_block(
        client,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_transactions=list(txs),
        ),
    )
    return blk_hash, hashes


def _wait_for_template_proposal(client: Any, tx_hash: str) -> Dict[str, Any]:
    short_id = proposal_short_id(tx_hash)
    holder: Dict[str, Any] = {}

    def _has_proposal() -> bool:
        tpl = client.get_block_template()
        if short_id in tpl.get("proposals", []):
            holder["tpl"] = tpl
            return True
        return False

    wait_until(_has_proposal, timeout=5.0, interval=0.05, desc="template proposal")
    return holder["tpl"]


def _wait_tx_status(client: Any, tx_hash: str, expected: str) -> Dict[str, Any]:
    holder: Dict[str, Any] = {}

    def _matched() -> bool:
        resp = client.get_transaction(tx_hash, "0x2", False)
        if resp["tx_status"]["status"] == expected:
            holder["resp"] = resp
            return True
        return False

    wait_until(
        _matched, timeout=10.0, interval=0.05, desc=f"tx {tx_hash} -> {expected}"
    )
    return holder["resp"]


def _create_local_fork_block(client: Any) -> str:
    """Mine a canonical block and submit a sibling block at the same height to create a fork."""
    tpl = client.get_block_template()
    base_ts = max(int(time.time() * 1000), int(tpl["current_time"], 16))
    blk_main = build_block_from_template(
        tpl,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            timestamp_ms=base_ts,
        ),
    )
    blk_fork = build_block_from_template(
        tpl,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            timestamp_ms=base_ts + 1_000,
        ),
    )
    main_hash = client.submit_block(tpl["work_id"], blk_main)
    fork_hash = client.submit_block(tpl["work_id"], blk_fork)
    assert main_hash != fork_hash
    wait_tx_pool_synced(client, timeout=10.0)
    assert client.get_tip_header()["hash"] == main_hash
    assert client.get_fork_block(fork_hash, "0x2") is not None
    return fork_hash


def _assert_recent_reject(
    asserter: TxPoolAsserter,
    tx_hash: str,
    expect_recorded: bool,
    expect_type: Optional[str] = None,
    desc_contains: Optional[str] = None,
) -> None:
    asserter.assert_inv_pool_05_reject_boundary(
        tx_hash, expect_recorded=expect_recorded, expect_type=expect_type
    )
    if expect_recorded and desc_contains is not None:
        resp = asserter.rpc.get_transaction(tx_hash, "0x2", False)
        parsed = json.loads(resp["tx_status"]["reason"])
        assert desc_contains.lower() in parsed["description"].lower(), parsed


@contextmanager
def _custom_spec_dev_node(
    name: str,
    ckb_overrides: Dict[str, Any],
    spec_replacements: Sequence[Tuple[str, str]],
    premine_blocks: int = 12,
) -> Iterator[CkbNode]:
    """Launch an isolated single dev node with patched `dev.toml` and guaranteed cleanup."""
    rpc_port = find_free_port("127.0.0.1")
    p2p_port = find_free_port("127.0.0.1")
    while p2p_port == rpc_port:
        p2p_port = find_free_port("127.0.0.1")
    dec_dir = f"light_dev/{name}_{rpc_port}_{uuid.uuid4().hex[:8]}"
    node = CkbNode.init_dev_by_port(resolve_config_path(), dec_dir, rpc_port, p2p_port)
    proc: Optional[subprocess.Popen] = None
    log_handle = None
    try:
        os.makedirs(node.ckb_dir, exist_ok=False)
        node.prepare(other_ckb_config=dict(ckb_overrides))
        spec_path = Path(node.ckb_specs_config_path)
        spec_text = spec_path.read_text(encoding="utf-8")
        for old_str, new_str in spec_replacements:
            spec_text = spec_text.replace(old_str, new_str)
        spec_path.write_text(spec_text, encoding="utf-8")

        # pylint: disable=consider-using-with
        log_handle = open(Path(node.ckb_dir) / "node.log", "wb")
        proc = subprocess.Popen(
            ["./ckb", "run", "--skip-spec-check"],
            cwd=node.ckb_dir,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        node.ckb_pid = proc.pid
        wait_rpc_ready(node, timeout=20.0, process=proc, expected_p2p_port=p2p_port)
        if premine_blocks > 0:
            mine_empty_blocks(node.getClient(), premine_blocks)
        yield node
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if log_handle is not None:
            log_handle.close()
        if os.path.exists(node.ckb_dir):
            shutil.rmtree(node.ckb_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# L0-1: Cold-Start Genesis, Empty Pool Baseline, and tx_pool_ready (6 IDs)
# ---------------------------------------------------------------------------


# TEST-MAP: GT-OUT-06
# TEST-MAP: GT-OUT-07
# TEST-MAP: GT-OUT-14
# TEST-MAP: TPQ-OUT-01
# TEST-MAP: TPQ-OUT-09
# TEST-MAP: TPO-OUT-24
# TEST-MAP: GT-ST-12
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids(
    "GT-OUT-06",
    "GT-OUT-07",
    "GT-OUT-14",
    "TPQ-OUT-01",
    "TPQ-OUT-09",
    "TPO-OUT-24",
    "GT-ST-12",
)
def test_l0_cold_start_genesis_and_pool_ready(lifecycle_env: LifecycleEnv):
    """Verify tip=0 empty baseline, genesis/cellbase cycles=null, unknown tx, and ready."""
    client = lifecycle_env.client
    cold = lifecycle_env.cold

    info0 = assert_tx_pool_info_schema(cold.tip0_pool_info)
    assert (
        info0["tip_number"] == "0x0" and info0["tip_hash"] == cold.tip0_header["hash"]
    )
    for zero_key in (
        "pending",
        "proposed",
        "orphan",
        "total_tx_size",
        "total_tx_cycles",
        "last_txs_updated_at",
        "verify_queue_size",
    ):
        assert info0[zero_key] == "0x0"
    assert info0["tx_size_limit"] == "0x7d000"
    assert info0["min_fee_rate"] == "0x3e8"
    assert info0["min_rbf_rate"] == "0x5dc"
    assert info0["max_tx_pool_size"] == "0xaba9500"

    assert assert_raw_tx_pool_schema(cold.tip0_raw_ids, verbose=False) == {
        "pending": [],
        "proposed": [],
    }
    assert assert_raw_tx_pool_schema(cold.tip0_raw_verbose, verbose=True) == {
        "pending": {},
        "proposed": {},
        "conflicted": [],
    }

    assert cold.tip0_ibd_info["is_initial_block_download"] is True
    assert cold.tip0_sync_state["ibd"] is True and cold.tip0_ready is True
    client.set_network_active(False)
    try:
        assert client.tx_pool_ready() is True
    finally:
        client.set_network_active(True)
    assert client.clear_tx_pool() is None and client.tx_pool_ready() is True

    genesis = client.get_block_by_number("0x0")
    for idx in (0, 1):
        gen_tx_h = genesis["transactions"][idx]["hash"]
        triplet = assert_tx_verbosity_triplet(
            client,
            gen_tx_h,
            ExpectedTxState("committed", is_genesis=True, check_live_cells=False),
        )
        tx_st = triplet["0x2"]["tx_status"]
        assert tx_st["block_number"] == "0x0" and tx_st["tx_index"] == hex(idx)
        assert tx_st["block_hash"] == genesis["header"]["hash"]
        assert triplet["0x2"]["cycles"] is None

    blk1 = client.get_block_by_number("0x1")
    cb1_triplet = assert_tx_verbosity_triplet(
        client,
        blk1["transactions"][0]["hash"],
        ExpectedTxState("committed", is_cellbase=True, check_live_cells=False),
    )
    assert cb1_triplet["0x2"]["tx_status"]["block_number"] == "0x1"
    assert cb1_triplet["0x2"]["tx_status"]["tx_index"] == "0x0"
    assert cb1_triplet["0x2"]["cycles"] is None

    assert_tx_verbosity_triplet(client, _UNKNOWN_H256, "unknown")
    probe_h = client.send_transaction(
        lifecycle_env.make_fast_tx(lifecycle_env.take_fast()[0], fee=5_000),
        "passthrough",
    )
    assert_raw_tx_pool_schema(client.get_raw_tx_pool(False), verbose=False)
    assert_raw_tx_pool_schema(client.get_raw_tx_pool(True), verbose=True)
    assert client.remove_transaction(probe_h) is True


# ---------------------------------------------------------------------------
# L0-2: Single-Tx Full Lifecycle & Verbosity x only_committed Matrix (14 IDs)
# ---------------------------------------------------------------------------


def _build_rich_secp_tx(lifecycle_env: LifecycleEnv, fee: int) -> Dict[str, Any]:
    cell = lifecycle_env.take_secp()[0]
    lock = lifecycle_env.dev_ctx.account1_cell.lock
    return build_transfer_tx(
        TxBuildParams(
            inputs=[cell],
            witnesses=["0x", "0x", "0x" + "ab" * 65, "0x" + "cd" * 66],
            fee=fee,
            outputs=[
                OutputSpec(
                    1_000 * SHANNON_PER_CKB,
                    lock,
                    type_script=lifecycle_env.contracts.always_ok_lock,
                    data="0x" + "ab" * 65,
                ),
                OutputSpec(
                    1_000 * SHANNON_PER_CKB,
                    {**lock, "args": "0x" + "ab" * 65},
                    data="0x" + "cd" * 66,
                ),
                OutputSpec(
                    cell.capacity - 2_000 * SHANNON_PER_CKB - fee,
                    {**lock, "args": "0x" + "cd" * 66},
                ),
            ],
            cell_deps=[
                lifecycle_env.dev_ctx.secp256k1_dep_group,
                lifecycle_env.contracts.always_ok_dep,
            ],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )


def _assert_sync_admit_deltas(
    info_before: Dict[str, Any],
    info_after: Dict[str, Any],
    expected_size: int,
    expected_cycles: int,
) -> None:
    assert int(info_after["pending"], 16) == int(info_before["pending"], 16) + 1
    assert (
        int(info_after["total_tx_size"], 16)
        == int(info_before["total_tx_size"], 16) + expected_size
    )
    assert (
        int(info_after["total_tx_cycles"], 16)
        == int(info_before["total_tx_cycles"], 16) + expected_cycles
    )
    assert int(info_after["last_txs_updated_at"], 16) >= int(
        info_before["last_txs_updated_at"], 16
    )


def _assert_submitted_tx(client: Any, tx_dict: Dict[str, Any], expected: str) -> None:
    """Compare both wire encodings (including witnesses) to the submitted transaction."""
    tx_hash = calc_tx_hash(tx_dict)
    view = client.get_transaction(tx_hash, "0x2", False)
    assert view["tx_status"]["status"] == expected
    assert view["transaction"] == {**tx_dict, "hash": tx_hash}
    assert (
        client.get_transaction(tx_hash, "0x0", False)["transaction"]
        == "0x" + pack_transaction(tx_dict).hex()
    )
    if expected == "committed":
        status = view["tx_status"]
        block = client.get_block(status["block_hash"])
        assert block["transactions"][int(status["tx_index"], 16)] == view["transaction"]


def _assert_single_tx_stages(
    client: Any,
    tx_dict: Dict[str, Any],
    tx_meta: Tuple[int, int, int],
    ts_pending: int,
) -> None:
    fee, expected_size, est_cycles = tx_meta
    rpc_hash = calc_tx_hash(tx_dict)
    for stage, expect_mrbf_null in (("gap", False), ("proposed", True)):
        mine_tx_to_state(client, rpc_hash, stage)
        _assert_submitted_tx(client, tx_dict, "pending" if stage == "gap" else stage)
        assert_jsonrpc_error(
            client.call_full("send_transaction", [tx_dict, "passthrough"]),
            -1107,
            "already exists",
        )
        snap_s = assert_tx_views_reconciled(
            client,
            rpc_hash,
            ExpectedTxState(
                stage, fee=fee, size_in_block=expected_size, cycles=est_cycles
            ),
        )
        assert (
            snap_s.tx_views[rpc_hash]["min_replace_fee"] is None
        ) is expect_mrbf_null
        assert int(snap_s.tx_views[rpc_hash]["time_added_to_pool"], 16) == ts_pending

    mine_tx_to_state(client, rpc_hash, "committed")
    _assert_submitted_tx(client, tx_dict, "committed")
    assert_tx_views_reconciled(
        client,
        rpc_hash,
        ExpectedTxState("committed", size_in_block=expected_size, cycles=est_cycles),
    )


# TEST-MAP: GT-OUT-01
# TEST-MAP: GT-OUT-02
# TEST-MAP: GT-OUT-03
# TEST-MAP: GT-OUT-04
# TEST-MAP: GT-OUT-05
# TEST-MAP: GT-OUT-08
# TEST-MAP: GT-OUT-09
# TEST-MAP: GT-OUT-10
# TEST-MAP: GT-OUT-12
# TEST-MAP: GT-OUT-21
# TEST-MAP: GT-ST-12
# TEST-MAP: STX-OUT-01
# TEST-MAP: STX-OUT-02
# TEST-MAP: TPQ-OUT-03
# TEST-MAP: STX-OUT-08
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-06")
@pytest.mark.atomic_ids(
    "GT-OUT-01",
    "GT-OUT-02",
    "GT-OUT-03",
    "GT-OUT-04",
    "GT-OUT-05",
    "GT-OUT-08",
    "GT-OUT-09",
    "GT-OUT-10",
    "GT-OUT-12",
    "GT-OUT-21",
    "GT-ST-12",
    "STX-OUT-01",
    "STX-OUT-02",
    "TPQ-OUT-03",
    "STX-OUT-08",
)
def test_l0_single_tx_lifecycle_and_verbosity_matrix(lifecycle_env: LifecycleEnv):
    """1. 构造含多种长度字节字段的签名交易，独立计算哈希、费用和大小。
    2. 从未知到上链逐阶段核对池增量、交易原文、序列化字节与区块内容。
    3. 另发低费率交易，核对错误码与拒绝记录。
    """
    # 1. 构造含多种长度字节字段的签名交易，独立计算哈希、费用和大小。
    client = lifecycle_env.client
    fee = 12_345
    tx_dict = _build_rich_secp_tx(lifecycle_env, fee)
    expected_hash = calc_tx_hash(tx_dict)
    tx_meta = (
        fee,
        serialized_size_in_block(tx_dict),
        int(client.estimate_cycles(tx_dict)["cycles"], 16),
    )

    tx_upper = deepcopy(tx_dict)
    tx_upper["inputs"][0]["previous_output"]["tx_hash"] = (
        "0x" + tx_upper["inputs"][0]["previous_output"]["tx_hash"][2:].upper()
    )
    assert calc_tx_hash(
        {**tx_dict, "witnesses": [*tx_dict["witnesses"], "0xdead"]}
    ) == (expected_hash)

    # 2. 从未知到上链逐阶段核对池增量、交易原文、序列化字节与区块内容。
    info_before = client.tx_pool_info()
    assert_tx_verbosity_triplet(client, expected_hash, "unknown")
    rpc_hash = client.send_transaction(tx_upper, "passthrough")
    assert assert_wire_h256(rpc_hash, "send_transaction") == expected_hash
    info_after = client.tx_pool_info()
    _assert_sync_admit_deltas(info_before, info_after, tx_meta[1], tx_meta[2])

    snap_p = assert_tx_views_reconciled(
        client,
        rpc_hash,
        ExpectedTxState(
            "pending", fee=tx_meta[0], size_in_block=tx_meta[1], cycles=tx_meta[2]
        ),
    )
    entry_p = snap_p.raw_verbose["pending"][rpc_hash]
    assert entry_p["ancestors_count"] == "0x1"
    assert int(
        snap_p.tx_views[rpc_hash]["min_replace_fee"], 16
    ) == calc_min_replace_fee(
        tx_meta[0], 0, tx_meta[1], int(info_after["min_rbf_rate"], 16)
    )
    _assert_submitted_tx(client, tx_dict, "pending")
    _assert_single_tx_stages(client, tx_dict, tx_meta, int(entry_p["timestamp"], 16))

    # 3. 另发低费率交易，核对错误码与拒绝记录。
    low_tx = lifecycle_env.make_fast_tx(lifecycle_env.take_fast()[0], fee=1)
    assert_jsonrpc_error(
        client.call_full("send_transaction", [low_tx, "passthrough"]), -1104
    )
    _assert_recent_reject(
        lifecycle_env.asserter, calc_tx_hash(low_tx), True, "LowFeeRate"
    )


# ---------------------------------------------------------------------------
# L0-3: Pre-Proposed Entry, Gap/Proposed/Expiry, Multi-Tx Block (10 IDs)
# ---------------------------------------------------------------------------


def _verify_preproposed_entries(lifecycle_env: LifecycleEnv) -> None:
    client = lifecycle_env.client
    cell_g, cell_p = lifecycle_env.take_fast(2)
    tx_gap = lifecycle_env.make_fast_tx(cell_g, fee=5_000)
    hash_gap = calc_tx_hash(tx_gap)
    mine_block(
        client,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[proposal_short_id(hash_gap)],
        ),
    )
    assert client.send_transaction(tx_gap, "passthrough") == hash_gap
    assert_tx_views_reconciled(client, hash_gap, ExpectedTxState("gap", fee=5_000))
    assert client.remove_transaction(hash_gap) is True

    tx_prop = lifecycle_env.make_fast_tx(cell_p, fee=5_000)
    hash_prop = calc_tx_hash(tx_prop)
    mine_block(
        client,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[proposal_short_id(hash_prop)],
        ),
    )
    mine_empty_blocks(client, 1)
    assert client.send_transaction(tx_prop, "passthrough") == hash_prop
    assert_tx_views_reconciled(
        client, hash_prop, ExpectedTxState("proposed", fee=5_000)
    )
    assert client.remove_transaction(hash_prop) is True


def _verify_multi_tx_block_commit(
    lifecycle_env: LifecycleEnv, pending_hashes: Sequence[str]
) -> None:
    client = lifecycle_env.client
    mine_block(
        client,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[proposal_short_id(item) for item in pending_hashes],
        ),
    )
    mine_empty_blocks(client, 1)
    blk_hash = mine_block(
        client, BlockBuildOptions(include_transactions=True, include_proposals=False)
    )
    blk = client.get_block(blk_hash, "0x2", False)
    assert len(blk["transactions"]) == 1 + len(pending_hashes)
    tip_h = client.get_tip_header()
    assert tip_h["hash"] == blk_hash and client.tx_pool_info()["tip_hash"] == blk_hash
    for idx, tx_obj in enumerate(blk["transactions"]):
        resp = assert_tx_schema(client.get_transaction(tx_obj["hash"], "0x2", False))
        assert resp["tx_status"]["status"] == "committed"
        assert resp["tx_status"]["block_hash"] == blk_hash
        assert resp["tx_status"]["block_number"] == tip_h["number"]
        assert resp["tx_status"]["tx_index"] == hex(idx)
    lifecycle_env.asserter.assert_inv_chain_02_block_cycles(blk_hash)


# TEST-MAP: GT-OUT-13
# TEST-MAP: GT-ST-01
# TEST-MAP: STX-OUT-03
# TEST-MAP: TPQ-OUT-05
# TEST-MAP: TPQ-OUT-06
# TEST-MAP: TPQ-OUT-10
# TEST-MAP: TPQ-OUT-11
# TEST-MAP: TPQ-OUT-18
# TEST-MAP: TPQ-OUT-23
# TEST-MAP: TPQ-ST-01
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids(
    "GT-OUT-13",
    "GT-ST-01",
    "STX-OUT-03",
    "TPQ-OUT-05",
    "TPQ-OUT-06",
    "TPQ-OUT-10",
    "TPQ-OUT-11",
    "TPQ-OUT-18",
    "TPQ-OUT-23",
    "TPQ-ST-01",
)
def test_l0_preproposed_gap_proposed_expiry_and_multi_tx_block(
    lifecycle_env: LifecycleEnv,
):
    """Cover pre-proposed Gap/Proposed entry, proposal expiry fallback, and multi-tx block."""
    _verify_preproposed_entries(lifecycle_env)
    client = lifecycle_env.client
    cells = lifecycle_env.take_fast(3)

    tx_1 = lifecycle_env.make_fast_tx(cells[0], fee=6_000)
    hash_1 = calc_tx_hash(tx_1)
    assert client.get_pool_tx_detail_info(hash_1)["entry_status"] == "unknown"
    assert client.send_transaction(tx_1, "passthrough") == hash_1
    hash_2 = client.send_transaction(
        lifecycle_env.make_fast_tx(cells[1], fee=5_000), "passthrough"
    )
    ts_1 = int(client.get_pool_tx_detail_info(hash_1)["timestamp"], 16)

    mine_block(
        client,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[proposal_short_id(hash_1)],
        ),
    )
    snap_gap = assert_pool_snapshot_consistent(client)
    assert snap_gap.details[hash_1]["entry_status"] == "gap"
    assert (
        hash_1 in snap_gap.raw_ids["pending"]
        and int(snap_gap.pool_info["pending"], 16) == 2
    )
    assert int(snap_gap.details[hash_1]["timestamp"], 16) == ts_1

    mine_empty_blocks(client, 1)
    snap_p = assert_pool_snapshot_consistent(client)
    assert snap_p.details[hash_1]["entry_status"] == "proposed"
    assert int(snap_p.pool_info["pending"], 16) == 1
    assert int(snap_p.pool_info["proposed"], 16) == 1
    assert int(snap_p.raw_verbose["proposed"][hash_1]["timestamp"], 16) == ts_1

    last_ts = int(snap_p.pool_info["last_txs_updated_at"], 16)
    mine_empty_blocks(client, 10)
    snap_exp = assert_pool_snapshot_consistent(client)
    assert snap_exp.details[hash_1]["entry_status"] == "pending"
    assert int(snap_exp.details[hash_1]["rank_in_pending"], 16) >= 1
    assert snap_exp.tx_views[hash_1]["min_replace_fee"] is not None
    assert int(snap_exp.tx_views[hash_1]["time_added_to_pool"], 16) == ts_1
    assert int(snap_exp.pool_info["last_txs_updated_at"], 16) == last_ts

    hash_3 = client.send_transaction(
        lifecycle_env.make_fast_tx(cells[2], fee=7_000), "passthrough"
    )
    _verify_multi_tx_block_commit(lifecycle_env, (hash_1, hash_2, hash_3))


# ---------------------------------------------------------------------------
# L0-4: Ancestor DAG, Sort Order, 1-Based Rank & Weight Formulas (10 IDs)
# ---------------------------------------------------------------------------


def _verify_sort_and_rank(lifecycle_env: LifecycleEnv) -> None:
    """Verify TPQ-OUT-02, TPQ-OUT-17, TPQ-OUT-19, TPQ-OUT-20."""
    client = lifecycle_env.client
    cells = lifecycle_env.take_fast(4)
    ok_dep = [lifecycle_env.contracts.always_ok_dep]

    txs = [
        lifecycle_env.make_fast_tx(cells[3], fee=2_000),
        build_sized_tx(
            TxBuildParams(inputs=[cells[2]], fee=10_000, cell_deps=ok_dep, sign=False),
            target_size_in_block=1_000,
        ),
        build_sized_tx(
            TxBuildParams(inputs=[cells[1]], fee=20_000, cell_deps=ok_dep, sign=False),
            target_size_in_block=2_000,
        ),
        lifecycle_env.make_fast_tx(cells[0], fee=50_000),
    ]
    hashes = [client.send_transaction(tx_obj, "passthrough") for tx_obj in txs]
    ordered = [hashes[3], hashes[2], hashes[1], hashes[0]]
    snap = assert_pool_snapshot_consistent(client)
    assert snap.raw_ids["pending"] == ordered
    for rank, tx_h in enumerate(ordered, start=1):
        assert (
            int(assert_pool_tx_detail_schema(snap.details[tx_h])["rank_in_pending"], 16)
            == rank
        )

    for prop_h in (ordered[0], ordered[1]):
        mine_block(
            client,
            BlockBuildOptions(
                include_transactions=False,
                include_proposals=False,
                extra_proposals=[proposal_short_id(prop_h)],
            ),
        )
    snap2 = assert_pool_snapshot_consistent(client)
    assert snap2.details[ordered[0]]["entry_status"] == "proposed"
    assert snap2.details[ordered[0]]["rank_in_pending"] == "0x0"
    assert snap2.details[ordered[1]]["entry_status"] == "gap"
    assert snap2.details[ordered[1]]["rank_in_pending"] == "0x1"
    assert snap2.details[ordered[2]]["rank_in_pending"] == "0x2"
    assert snap2.details[ordered[3]]["rank_in_pending"] == "0x3"
    assert snap2.details[ordered[1]]["pending_count"] == "0x3"
    assert snap2.details[ordered[1]]["proposed_count"] == "0x1"

    out_detail = assert_pool_tx_detail_schema(
        client.get_pool_tx_detail_info(_UNKNOWN_H256)
    )
    assert out_detail["entry_status"] == "unknown"
    assert (
        out_detail["pending_count"] == "0x0" and out_detail["proposed_count"] == "0x0"
    )
    client.clear_tx_pool()


def _verify_dag_ancestors(lifecycle_env: LifecycleEnv) -> None:
    """Verify GT-OUT-11, STX-ST-05, TPQ-OUT-04, TPQ-OUT-21."""
    client = lifecycle_env.client
    cells = lifecycle_env.take_fast(5)
    ok_lock = lifecycle_env.contracts.always_ok_lock

    tx_a = build_transfer_tx(
        TxBuildParams(
            inputs=[cells[0]],
            fee=5_000,
            outputs=[
                OutputSpec(50_000 * SHANNON_PER_CKB, ok_lock),
                OutputSpec(50_000 * SHANNON_PER_CKB - 5_000, ok_lock),
            ],
            cell_deps=[lifecycle_env.contracts.always_ok_dep],
            sign=False,
        )
    )
    tx_b = lifecycle_env.make_fast_tx(make_output_cell_input(tx_a, 0), fee=6_000)
    tx_c = lifecycle_env.make_fast_tx(make_output_cell_input(tx_b, 0), fee=7_000)
    tx_d = lifecycle_env.make_fast_tx(
        cells[1],
        fee=8_000,
        extra_deps=[
            {
                "out_point": {"tx_hash": calc_tx_hash(tx_a), "index": "0x1"},
                "dep_type": "code",
            }
        ],
    )
    ref_dep = {
        "out_point": {"tx_hash": cells[3].tx_hash, "index": hex(cells[3].index)},
        "dep_type": "code",
    }
    tx_e = lifecycle_env.make_fast_tx(cells[2], fee=5_000, extra_deps=[ref_dep])
    tx_f = build_transfer_tx(
        TxBuildParams(
            inputs=[cells[3], cells[4]],
            fee=5_000,
            cell_deps=[lifecycle_env.contracts.always_ok_dep],
            sign=False,
        )
    )
    hashes = [
        client.send_transaction(t, "passthrough")
        for t in (tx_a, tx_b, tx_c, tx_d, tx_e, tx_f)
    ]

    snap = assert_pool_snapshot_consistent(client)
    assert snap.details[hashes[0]]["descendants_count"] == "0x3"
    assert snap.details[hashes[2]]["ancestors_count"] == "0x2"
    assert snap.raw_verbose["pending"][hashes[5]]["ancestors_count"] == "0x2"
    assert snap.details[hashes[4]]["descendants_count"] == "0x1"

    rbf_before = int(snap.tx_views[hashes[0]]["min_replace_fee"], 16)
    assert client.remove_transaction(hashes[3]) is True
    assert int(
        assert_pool_snapshot_consistent(client).tx_views[hashes[0]]["min_replace_fee"],
        16,
    ) == (rbf_before - 8_000)

    _commit_via_submit_block(client, [tx_a])
    snap_a = assert_pool_snapshot_consistent(client)
    assert snap_a.raw_verbose["pending"][hashes[1]]["ancestors_count"] == "0x1"
    assert snap_a.details[hashes[1]]["ancestors_count"] == "0x0"
    assert snap_a.details[hashes[2]]["ancestors_count"] == "0x1"

    assert client.remove_transaction(hashes[2]) is True
    assert (
        assert_pool_snapshot_consistent(client).details[hashes[1]]["descendants_count"]
        == "0x0"
    )
    client.clear_tx_pool()


def _verify_dual_weight_non_additivity(lifecycle_env: LifecycleEnv) -> None:
    """Verify TPQ-OUT-12 & TPQ-OUT-22 (size-dominated -> cycles-dominated non-additivity)."""
    client = lifecycle_env.client
    tx_sz = build_sized_tx(
        TxBuildParams(
            inputs=[lifecycle_env.take_fast()[0]],
            fee=10_000,
            cell_deps=[lifecycle_env.contracts.always_ok_dep],
            sign=False,
        ),
        target_size_in_block=2_000,
    )
    child_in = make_output_cell_input(tx_sz, 0)
    tx_cyc = build_transfer_tx(
        TxBuildParams(
            inputs=[child_in],
            fee=12_000,
            outputs=[
                OutputSpec(
                    child_in.capacity - 12_000,
                    lifecycle_env.contracts.always_ok_lock,
                    type_script=lifecycle_env.contracts.med_loop_type,
                )
            ],
            cell_deps=[
                lifecycle_env.contracts.always_ok_dep,
                lifecycle_env.contracts.med_loop_dep,
            ],
            sign=False,
        )
    )
    h_sz = client.send_transaction(tx_sz, "passthrough")
    h_cyc = client.send_transaction(tx_cyc, "passthrough")
    snap_w = assert_pool_snapshot_consistent(client)
    sz_e = snap_w.raw_verbose["pending"][h_sz]
    cyc_e = snap_w.raw_verbose["pending"][h_cyc]
    w_sz = int(snap_w.details[h_sz]["score_sortkey"]["weight"], 16)
    w_cyc = int(snap_w.details[h_cyc]["score_sortkey"]["weight"], 16)
    sum_size = int(sz_e["size"], 16) + int(cyc_e["size"], 16)
    sum_cyc = int(sz_e["cycles"], 16) + int(cyc_e["cycles"], 16)

    assert w_sz == int(sz_e["size"], 16)
    assert w_cyc > int(cyc_e["size"], 16)
    assert w_cyc == calc_tx_weight(int(cyc_e["size"], 16), int(cyc_e["cycles"], 16))
    anc_w = int(snap_w.details[h_cyc]["score_sortkey"]["ancestors_weight"], 16)
    assert anc_w == calc_tx_weight(sum_size, sum_cyc)
    assert anc_w < w_sz + w_cyc
    assert int(snap_w.pool_info["total_tx_size"], 16) == sum_size
    assert int(snap_w.pool_info["total_tx_size"], 16) < w_sz + w_cyc


# TEST-MAP: GT-OUT-11
# TEST-MAP: STX-ST-05
# TEST-MAP: TPQ-OUT-02
# TEST-MAP: TPQ-OUT-04
# TEST-MAP: TPQ-OUT-12
# TEST-MAP: TPQ-OUT-17
# TEST-MAP: TPQ-OUT-19
# TEST-MAP: TPQ-OUT-20
# TEST-MAP: TPQ-OUT-21
# TEST-MAP: TPQ-OUT-22
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-05", "FIND-08", "FIND-09")
@pytest.mark.atomic_ids(
    "GT-OUT-11",
    "STX-ST-05",
    "TPQ-OUT-02",
    "TPQ-OUT-04",
    "TPQ-OUT-12",
    "TPQ-OUT-17",
    "TPQ-OUT-19",
    "TPQ-OUT-20",
    "TPQ-OUT-21",
    "TPQ-OUT-22",
)
def test_l0_ancestor_dag_sort_rank_and_weight_formulas(lifecycle_env: LifecycleEnv):
    """Verify sorting tie-breakers, 1-based ranks, DAG aggregates, and weight math."""
    _verify_sort_and_rank(lifecycle_env)
    _verify_dag_ancestors(lifecycle_env)
    _verify_dual_weight_non_additivity(lifecycle_env)


# ---------------------------------------------------------------------------
# L0-5: Full RBF Lifecycle, 6 Rules, Proposed RBF & Conflicts Cache (7 IDs)
# ---------------------------------------------------------------------------


def _verify_rbf_same_and_larger_size(lifecycle_env: LifecycleEnv) -> None:
    """Verify STX-ST-01(a)(b): same-size & larger-size exact min_replace_fee boundaries."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    min_rbf = int(client.tx_pool_info()["min_rbf_rate"], 16)
    cells = lifecycle_env.take_fast(2)

    p_same = TxBuildParams(
        inputs=[cells[0]],
        fee=5_000,
        cell_deps=[lifecycle_env.contracts.always_ok_dep],
        sign=False,
    )
    h_a = client.send_transaction(build_transfer_tx(p_same), "passthrough")
    mrbf_a = int(client.get_transaction(h_a, "0x2", False)["min_replace_fee"], 16)
    assert_jsonrpc_error(
        client.call_full(
            "send_transaction",
            [build_rbf_replacement_tx(p_same, mrbf_a - 1), "passthrough"],
        ),
        -1111,
    )
    assert h_a in client.get_raw_tx_pool(False)["pending"]
    h_a_ok = client.send_transaction(
        build_rbf_replacement_tx(p_same, mrbf_a), "passthrough"
    )
    _assert_recent_reject(asserter, h_a, True, "RBFRejected", h_a_ok)

    p_big = TxBuildParams(
        inputs=[cells[1]],
        fee=5_000,
        cell_deps=[lifecycle_env.contracts.always_ok_dep],
        sign=False,
    )
    h_old = client.send_transaction(build_transfer_tx(p_big), "passthrough")
    old_mrbf = int(client.get_transaction(h_old, "0x2", False)["min_replace_fee"], 16)
    big_data = "0x" + "cc" * 1_200
    tx_big_low = build_rbf_replacement_tx(p_big, old_mrbf, change_data=big_data)
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_big_low, "passthrough"]), -1111
    )
    req_big = calc_min_replace_fee(
        5_000, 0, serialized_size_in_block(tx_big_low), min_rbf
    )
    assert client.send_transaction(
        build_rbf_replacement_tx(p_big, req_big, change_data=big_data), "passthrough"
    ) == calc_tx_hash(build_rbf_replacement_tx(p_big, req_big, change_data=big_data))


def _verify_rbf_multi_conflict(lifecycle_env: LifecycleEnv) -> None:
    """Verify STX-ST-02(b): single replacement tx conflicts with two independent pool txs."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    min_rbf = int(client.tx_pool_info()["min_rbf_rate"], 16)
    c_m1, c_m2 = lifecycle_env.take_fast(2)
    ok_dep = [lifecycle_env.contracts.always_ok_dep]
    h_m1 = client.send_transaction(
        lifecycle_env.make_fast_tx(c_m1, fee=5_000), "passthrough"
    )
    h_m2 = client.send_transaction(
        lifecycle_env.make_fast_tx(c_m2, fee=6_000), "passthrough"
    )
    m3_probe = build_transfer_tx(
        TxBuildParams(inputs=[c_m1, c_m2], fee=20_000, cell_deps=ok_dep, sign=False)
    )
    req_m3 = calc_min_replace_fee(
        11_000, 0, serialized_size_in_block(m3_probe), min_rbf
    )
    client.send_transaction(
        build_transfer_tx(
            TxBuildParams(inputs=[c_m1, c_m2], fee=req_m3, cell_deps=ok_dep, sign=False)
        ),
        "passthrough",
    )
    _assert_recent_reject(asserter, h_m1, True, "RBFRejected")
    _assert_recent_reject(asserter, h_m2, True, "RBFRejected")


def _verify_rbf_descendants_and_multi_conflict(lifecycle_env: LifecycleEnv) -> None:
    """Verify GT-OUT-17 and STX-ST-02(a)(b): descendants & multi-conflict RBF."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    min_rbf = int(client.tx_pool_info()["min_rbf_rate"], 16)
    cells = lifecycle_env.take_fast(2)
    ok_lock = lifecycle_env.contracts.always_ok_lock

    p_desc = TxBuildParams(
        inputs=[cells[0]],
        fee=5_000,
        outputs=[
            OutputSpec(50_000 * SHANNON_PER_CKB, ok_lock),
            OutputSpec(50_000 * SHANNON_PER_CKB - 5_000, ok_lock),
        ],
        cell_deps=[lifecycle_env.contracts.always_ok_dep],
        sign=False,
    )
    tx_p = build_transfer_tx(p_desc)
    h_p = client.send_transaction(tx_p, "passthrough")
    h_cin = client.send_transaction(
        lifecycle_env.make_fast_tx(make_output_cell_input(tx_p, 0), fee=6_000),
        "passthrough",
    )
    h_cdep = client.send_transaction(
        lifecycle_env.make_fast_tx(
            cells[1],
            fee=7_000,
            extra_deps=[
                {"out_point": {"tx_hash": h_p, "index": "0x1"}, "dep_type": "code"}
            ],
        ),
        "passthrough",
    )
    probe = build_rbf_replacement_tx(p_desc, 30_000, change_data="0x01")
    req_pkg = calc_min_replace_fee(
        5_000, 13_000, serialized_size_in_block(probe), min_rbf
    )
    assert_jsonrpc_error(
        client.call_full(
            "send_transaction",
            [
                build_rbf_replacement_tx(p_desc, req_pkg - 1, change_data="0x01"),
                "passthrough",
            ],
        ),
        -1111,
    )
    h_new = client.send_transaction(
        build_rbf_replacement_tx(p_desc, req_pkg, change_data="0x01"), "passthrough"
    )
    for gone_h in (h_p, h_cin, h_cdep):
        _assert_recent_reject(asserter, gone_h, True, "RBFRejected", h_new)
    _verify_rbf_multi_conflict(lifecycle_env)


def _verify_rbf_gap_and_proposed(lifecycle_env: LifecycleEnv) -> None:
    """Verify STX-ST-03 (FIND-06 / PATH-02): RBF replacing Gap and Proposed txs."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    min_rbf = int(client.tx_pool_info()["min_rbf_rate"], 16)
    p_pr = TxBuildParams(
        inputs=[lifecycle_env.take_fast()[0]],
        fee=5_000,
        cell_deps=[lifecycle_env.contracts.always_ok_dep],
        sign=False,
    )
    tx_gr = build_transfer_tx(p_pr)
    h_gr = client.send_transaction(tx_gr, "passthrough")
    mine_tx_to_state(client, h_gr, "gap")
    req_g = calc_min_replace_fee(5_000, 0, serialized_size_in_block(tx_gr), min_rbf)
    tx_gn = build_rbf_replacement_tx(p_pr, req_g)
    h_gn = client.send_transaction(tx_gn, "passthrough")
    _assert_recent_reject(asserter, h_gr, True, "RBFRejected")

    mine_tx_to_state(client, h_gn, "proposed")
    assert client.get_transaction(h_gn, "0x2", False)["min_replace_fee"] is None
    req_pr = calc_min_replace_fee(req_g, 0, serialized_size_in_block(tx_gn), min_rbf)
    h_pr_new = client.send_transaction(
        build_rbf_replacement_tx(p_pr, req_pr), "passthrough"
    )
    assert h_pr_new in client.get_raw_tx_pool(False)["pending"]
    _assert_recent_reject(asserter, h_gn, True, "RBFRejected")
    # Advance 1 empty block so block_assembler refreshes template after Proposed RBF
    mine_empty_blocks(client, 1)
    assert h_gn not in [
        item["hash"] for item in client.get_block_template()["transactions"]
    ]
    client.clear_tx_pool()


def _verify_rbf_six_rules(lifecycle_env: LifecycleEnv) -> None:
    """Verify STX-OUT-11 (rules 2..6 including 101-tx chain limit)."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    cells = lifecycle_env.take_fast(3)
    ok_dep = lifecycle_env.contracts.always_ok_dep

    tx_u = lifecycle_env.make_fast_tx(cells[0], fee=5_000)
    client.send_transaction(tx_u, "passthrough")
    tx_base = lifecycle_env.make_fast_tx(cells[1], fee=5_000)
    h_base = client.send_transaction(tx_base, "passthrough")
    tx_ch = lifecycle_env.make_fast_tx(make_output_cell_input(tx_base, 0), fee=5_000)
    h_ch = client.send_transaction(tx_ch, "passthrough")

    rule_txs = (
        build_transfer_tx(
            TxBuildParams(
                inputs=[cells[1], make_output_cell_input(tx_u, 0)],
                fee=30_000,
                cell_deps=[ok_dep],
                sign=False,
            )
        ),
        lifecycle_env.make_fast_tx(
            cells[1],
            fee=50_000,
            extra_deps=[
                {"out_point": {"tx_hash": h_ch, "index": "0x0"}, "dep_type": "code"}
            ],
        ),
        build_transfer_tx(
            TxBuildParams(
                inputs=[cells[1], make_output_cell_input(tx_ch, 0)],
                fee=50_000,
                cell_deps=[ok_dep],
                sign=False,
            )
        ),
        lifecycle_env.make_fast_tx(
            cells[1],
            fee=60_000,
            extra_deps=[
                {"out_point": {"tx_hash": h_base, "index": "0x0"}, "dep_type": "code"}
            ],
        ),
    )
    for bad_rbf in rule_txs:
        assert_jsonrpc_error(
            client.call_full("send_transaction", [bad_rbf, "passthrough"]), -1111
        )
        bad_h = calc_tx_hash(bad_rbf)
        _assert_recent_reject(asserter, bad_h, True, "RBFRejected")
        assert bad_h in client.get_raw_tx_pool(True)["conflicted"]
    client.clear_tx_pool()

    for tx_item in build_ancestor_chain(
        cells[2], AncestorChainSpec(length=101, fee_per_tx=1_000, cell_deps=[ok_dep])
    ):
        client.send_transaction(tx_item, "passthrough")
    tx_r3 = lifecycle_env.make_fast_tx(cells[2], fee=500_000)
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_r3, "passthrough"]), -1111, "101"
    )
    _assert_recent_reject(asserter, calc_tx_hash(tx_r3), True, "RBFRejected")
    client.clear_tx_pool()


def _verify_conflicts_cache_recovery(lifecycle_env: LifecycleEnv) -> None:
    """Verify STX-ST-04 (may_recovered_txs) & TPQ-OUT-07 (conflicted lifecycle)."""
    client = lifecycle_env.client
    c_x, c_y = lifecycle_env.take_fast(2)
    tx_t1 = build_transfer_tx(
        TxBuildParams(
            inputs=[c_x, c_y],
            fee=5_000,
            outputs=[
                OutputSpec(
                    c_x.capacity + c_y.capacity - 5_000,
                    lifecycle_env.contracts.always_ok_lock,
                )
            ],
            cell_deps=[lifecycle_env.contracts.always_ok_dep],
            sign=False,
        )
    )
    h_t1 = client.send_transaction(tx_t1, "passthrough")
    tx_t2 = lifecycle_env.make_fast_tx(c_y, fee=3_000)
    h_t2 = calc_tx_hash(tx_t2)
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_t2, "passthrough"]), -1111
    )
    assert h_t2 in client.get_raw_tx_pool(True)["conflicted"]

    h_t3 = client.send_transaction(
        lifecycle_env.make_fast_tx(c_x, fee=20_000), "passthrough"
    )
    _wait_tx_status(client, h_t2, "pending")
    raw_v = client.get_raw_tx_pool(True)
    assert h_t3 in raw_v["pending"] and h_t2 in raw_v["pending"]
    assert h_t1 in raw_v["conflicted"] and h_t2 not in raw_v["conflicted"]

    mine_tx_to_state(client, h_t3, "committed")
    assert h_t1 in client.get_raw_tx_pool(True)["conflicted"]
    client.clear_tx_pool()
    assert client.get_raw_tx_pool(True)["conflicted"] == []


# TEST-MAP: GT-OUT-17
# TEST-MAP: STX-OUT-11
# TEST-MAP: STX-ST-01
# TEST-MAP: STX-ST-02
# TEST-MAP: STX-ST-03
# TEST-MAP: STX-ST-04
# TEST-MAP: TPQ-OUT-07
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-06")
@pytest.mark.atomic_ids(
    "GT-OUT-17",
    "STX-OUT-11",
    "STX-ST-01",
    "STX-ST-02",
    "STX-ST-03",
    "STX-ST-04",
    "TPQ-OUT-07",
)
def test_l0_rbf_lifecycle_rules_proposed_and_conflicts_cache(
    lifecycle_env: LifecycleEnv,
):
    """Verify full RBF formulas, descendants, Proposed RBF, 6 rules, and conflicts_cache."""
    _verify_rbf_same_and_larger_size(lifecycle_env)
    _verify_rbf_descendants_and_multi_conflict(lifecycle_env)
    _verify_rbf_gap_and_proposed(lifecycle_env)
    _verify_rbf_six_rules(lifecycle_env)
    _verify_conflicts_cache_recovery(lifecycle_env)


# ---------------------------------------------------------------------------
# L0-6: Input/Dep/Header/Since/Capacity/Witness/Reject Recording (14 IDs)
# ---------------------------------------------------------------------------


def _assert_preflight_rejection(
    client: Any, tx_dict: Dict[str, Any], code: int, reason: str = ""
) -> Dict[str, Any]:
    """TPO-OUT-04: reject at the expected layer without populating recent_reject."""
    error = assert_jsonrpc_error(
        client.call_full("test_tx_pool_accept", [tx_dict, "passthrough"]), code, reason
    )
    status = client.get_transaction(calc_tx_hash(tx_dict), "0x2", False)["tx_status"]
    assert status["status"] == "unknown" and status["reason"] is None
    return error


def _verify_header_deps_and_fork(
    lifecycle_env: LifecycleEnv, cell_a: InputCell
) -> None:
    """Verify STX-IN-13: unknown and local fork block header_deps reject with -301."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    fork_hash = _create_local_fork_block(client)
    for bad_hdr in (_ZERO_H256, _FULL_H256, fork_hash):
        tx_hdr = build_transfer_tx(
            TxBuildParams(
                inputs=[cell_a],
                fee=5_000,
                cell_deps=[lifecycle_env.contracts.always_ok_dep],
                header_deps=[bad_hdr],
                sign=False,
            )
        )
        _assert_preflight_rejection(client, tx_hdr, -301, "InvalidHeader")
        assert_jsonrpc_error(
            client.call_full("send_transaction", [tx_hdr, "passthrough"]),
            -301,
            "InvalidHeader",
        )
        _assert_recent_reject(asserter, calc_tx_hash(tx_hdr), True, "Resolve")


def _verify_dep_group_and_headers(lifecycle_env: LifecycleEnv) -> None:
    """Verify STX-IN-10 (deps, dep_group, 2049 expansion) & STX-IN-13 (headers/fork)."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    c_a, c_dg = lifecycle_env.take_fast(2)
    ok_dep = lifecycle_env.contracts.always_ok_dep
    ok_lock = lifecycle_env.contracts.always_ok_lock
    assert lifecycle_env.dead_cell is not None

    for dep_op in (
        {"tx_hash": _UNKNOWN_H256, "index": "0x0"},
        {
            "tx_hash": lifecycle_env.dead_cell.tx_hash,
            "index": hex(lifecycle_env.dead_cell.index),
        },
    ):
        tx_dep = lifecycle_env.make_fast_tx(
            c_a, extra_deps=[{"out_point": dep_op, "dep_type": "code"}]
        )
        assert_jsonrpc_error(
            client.call_full("send_transaction", [tx_dep, "passthrough"]), -301
        )
        _assert_recent_reject(asserter, calc_tx_hash(tx_dep), True, "Resolve")

    over_2049 = (
        "0x"
        + (
            struct.pack("<I", 2049)
            + pack_out_point(
                {"tx_hash": ok_dep["out_point"]["tx_hash"], "index": "0x0"}
            )
            * 2049
        ).hex()
    )
    dg_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[c_dg],
            fee=80_000,
            outputs=[
                OutputSpec(100 * SHANNON_PER_CKB, ok_lock, data="0x"),
                OutputSpec(100 * SHANNON_PER_CKB, ok_lock, data="0xdeadbeef"),
                OutputSpec(80_000 * SHANNON_PER_CKB, ok_lock, data=over_2049),
                OutputSpec(c_dg.capacity - 80_200 * SHANNON_PER_CKB - 80_000, ok_lock),
            ],
            cell_deps=[ok_dep],
            sign=False,
        )
    )
    dg_h = client.send_transaction(dg_tx, "passthrough")
    mine_tx_to_state(client, dg_h, "committed")
    for idx, msg in (
        (0, "InvalidDepGroup"),
        (1, "InvalidDepGroup"),
        (2, "OverMaxDepExpansion"),
    ):
        tx_dg = lifecycle_env.make_fast_tx(
            c_a,
            extra_deps=[
                {
                    "out_point": {"tx_hash": dg_h, "index": hex(idx)},
                    "dep_type": "dep_group",
                }
            ],
        )
        assert_jsonrpc_error(
            client.call_full("send_transaction", [tx_dg, "passthrough"]), -301, msg
        )
        _assert_recent_reject(asserter, calc_tx_hash(tx_dg), True, "Resolve")

    _verify_header_deps_and_fork(lifecycle_env, c_a)


def _verify_inputs_and_onchain_double_spend(lifecycle_env: LifecycleEnv) -> None:
    """Verify STX-IN-16, STX-IN-17, STX-OUT-13, GT-OUT-18."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    cells = lifecycle_env.take_fast(4)
    ok_dep = lifecycle_env.contracts.always_ok_dep
    dead_cell = lifecycle_env.dead_cell
    assert dead_cell is not None

    tx_dup = build_transfer_tx(
        TxBuildParams(
            inputs=[cells[0], cells[0]], fee=5_000, cell_deps=[ok_dep], sign=False
        )
    )
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_dup, "passthrough"]), -301, "Dead"
    )
    _assert_recent_reject(asserter, calc_tx_hash(tx_dup), True, "Resolve")

    for bad_in_tx in (
        lifecycle_env.make_secp_tx(dead_cell, fee=5_000),
        lifecycle_env.make_fast_tx(
            InputCell(
                _UNKNOWN_H256,
                0,
                1_000 * SHANNON_PER_CKB,
                lifecycle_env.contracts.always_ok_lock,
            ),
            fee=5_000,
        ),
    ):
        _assert_preflight_rejection(client, bad_in_tx, -301)
        assert_jsonrpc_error(
            client.call_full("send_transaction", [bad_in_tx, "passthrough"]), -301
        )
        _assert_recent_reject(asserter, calc_tx_hash(bad_in_tx), True, "Resolve")

    h_pin = client.send_transaction(
        lifecycle_env.make_fast_tx(cells[1], fee=5_000), "passthrough"
    )
    h_pdep = client.send_transaction(
        lifecycle_env.make_fast_tx(
            cells[3],
            fee=5_000,
            extra_deps=[
                {
                    "out_point": {
                        "tx_hash": cells[2].tx_hash,
                        "index": hex(cells[2].index),
                    },
                    "dep_type": "code",
                }
            ],
        ),
        "passthrough",
    )
    _commit_via_submit_block(
        client,
        [
            lifecycle_env.make_fast_tx(cells[1], fee=5_500, data="0x01"),
            lifecycle_env.make_fast_tx(cells[2], fee=5_500, data="0x02"),
        ],
    )
    _assert_recent_reject(asserter, h_pin, True, "Resolve", "Dead")
    _assert_recent_reject(asserter, h_pdep, True, "Resolve", "Dead")


def _verify_since_boundaries(lifecycle_env: LifecycleEnv) -> None:
    """Verify STX-IN-18: InvalidSince, Immature, unconfirmed relative since, exact abs height."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    c_s = lifecycle_env.take_fast()[0]

    for bad_since in (
        0x0100_0000_0000_0000,  # reserved bit set
        0x6000_0000_0000_0001,  # invalid metric 0b11
        0xA000_0100_0100_0000,  # relative epoch index >= length
        0x40FF_FFFF_FFFF_FFFF,  # timestamp * 1000 u64 overflow
    ):
        tx_bs = lifecycle_env.make_fast_tx(
            InputCell(c_s.tx_hash, c_s.index, c_s.capacity, c_s.lock, since=bad_since)
        )
        resp = client.call_full("send_transaction", [tx_bs, "passthrough"])
        assert_jsonrpc_error(resp, -302, "InvalidSince")
        assert "backtrace" not in str(resp).lower()
        _assert_recent_reject(asserter, calc_tx_hash(tx_bs), True, "Verification")

    tip_num = client.get_tip_block_number()
    future_ts = 0x4000_0000_0000_0000 | (int(time.time()) + 86_400)
    for imm_since in (tip_num + 100, 0x2000_0000_0000_0001, future_ts):
        tx_im = lifecycle_env.make_fast_tx(
            InputCell(c_s.tx_hash, c_s.index, c_s.capacity, c_s.lock, since=imm_since)
        )
        _assert_preflight_rejection(client, tx_im, -302, "Immature")
        assert_jsonrpc_error(
            client.call_full("send_transaction", [tx_im, "passthrough"]),
            -302,
            "Immature",
        )
        _assert_recent_reject(asserter, calc_tx_hash(tx_im), True, "Verification")

    tx_par = lifecycle_env.make_fast_tx(c_s, fee=5_000)
    h_par = client.send_transaction(tx_par, "passthrough")
    par_out = make_output_cell_input(tx_par, 0, since=0x8000_0000_0000_0001)
    assert_jsonrpc_error(
        client.call_full(
            "send_transaction",
            [lifecycle_env.make_fast_tx(par_out, fee=5_000), "passthrough"],
        ),
        -302,
        "Immature",
    )
    assert client.remove_transaction(h_par) is True

    tx_abs_ok = lifecycle_env.make_fast_tx(
        InputCell(c_s.tx_hash, c_s.index, c_s.capacity, c_s.lock, since=tip_num + 1)
    )
    assert (
        client.remove_transaction(client.send_transaction(tx_abs_ok, "passthrough"))
        is True
    )


def _verify_capacity_and_stage_splits(lifecycle_env: LifecycleEnv) -> None:
    """Verify STX-IN-21, STX-OUT-09, STX-OUT-14 (stage-1 unknown vs stage-3 rejected)."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    c_cap, c_ver = lifecycle_env.take_fast(2)
    ok_dep = lifecycle_env.contracts.always_ok_dep
    ok_lock = lifecycle_env.contracts.always_ok_lock

    min_cap = occupied_capacity({"lock": ok_lock, "type": None}, b"")
    tx_insuff = build_transfer_tx(
        TxBuildParams(
            inputs=[c_cap],
            outputs=[
                OutputSpec(min_cap - 1, ok_lock),
                OutputSpec(c_cap.capacity - min_cap - 5_000, ok_lock),
            ],
            cell_deps=[ok_dep],
            sign=False,
            validate_capacity=False,
        )
    )
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_insuff, "passthrough"]),
        -302,
        "InsufficientCellCapacity",
    )
    _assert_recent_reject(asserter, calc_tx_hash(tx_insuff), True, "Verification")

    for bad_mal in (
        build_transfer_tx(
            TxBuildParams(
                inputs=[c_cap],
                outputs=[OutputSpec(c_cap.capacity + 1, ok_lock)],
                cell_deps=[ok_dep],
                sign=False,
            )
        ),
        build_transfer_tx(
            TxBuildParams(
                inputs=[c_cap],
                outputs=[
                    OutputSpec((1 << 64) - 1, ok_lock),
                    OutputSpec((1 << 64) - 1, ok_lock),
                ],
                cell_deps=[ok_dep],
                sign=False,
                validate_capacity=False,
            )
        ),
    ):
        assert_jsonrpc_error(
            client.call_full("send_transaction", [bad_mal, "passthrough"]), -1108
        )
        _assert_recent_reject(asserter, calc_tx_hash(bad_mal), True, "Malformed")

    cb_like = {
        "version": "0x0",
        "cell_deps": [],
        "header_deps": [],
        "inputs": [
            {
                "previous_output": {"tx_hash": _ZERO_H256, "index": "0xffffffff"},
                "since": "0x99999",
            }
        ],
        "outputs": [],
        "outputs_data": [],
        "witnesses": ["0x"],
    }
    _assert_preflight_rejection(client, cb_like, -1108)
    assert_jsonrpc_error(
        client.call_full("send_transaction", [cb_like, "passthrough"]), -1108
    )
    _assert_recent_reject(asserter, calc_tx_hash(cb_like), False)

    tx_bad_ver = deepcopy(lifecycle_env.make_fast_tx(c_ver, fee=5_000))
    tx_bad_ver["version"] = "0x1"
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_bad_ver, "passthrough"]), -302
    )
    _assert_recent_reject(asserter, calc_tx_hash(tx_bad_ver), False)


def _verify_witnesses(lifecycle_env: LifecycleEnv) -> None:
    """STX-IN-25: empty, invalid, and correctly re-signed extra witnesses."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    c_w = lifecycle_env.take_fast()[0]
    c_secp = lifecycle_env.take_secp()[0]

    tx_nw = build_transfer_tx(
        TxBuildParams(
            inputs=[c_w],
            fee=5_000,
            witnesses=[],
            cell_deps=[lifecycle_env.contracts.always_ok_dep],
            sign=False,
        )
    )
    assert (
        client.remove_transaction(client.send_transaction(tx_nw, "passthrough")) is True
    )
    tx_secp_nw = build_transfer_tx(
        TxBuildParams(
            inputs=[c_secp],
            fee=5_000,
            witnesses=[],
            cell_deps=[lifecycle_env.dev_ctx.secp256k1_dep_group],
            sign=False,
        )
    )
    _assert_preflight_rejection(client, tx_secp_nw, -302, "ValidationFailure")
    err_sig = client.call_full("send_transaction", [tx_secp_nw, "passthrough"])
    assert_jsonrpc_error(err_sig, -302, "ValidationFailure")
    assert "stack backtrace" not in str(err_sig).lower()
    _assert_recent_reject(asserter, calc_tx_hash(tx_secp_nw), True, "Verification")
    for invalid in ("0x0", "abcd", 123, None):
        assert_jsonrpc_error(
            client.call_full(
                "send_transaction", [{**tx_nw, "witnesses": [invalid]}, "passthrough"]
            ),
            -32602,
        )

    # The extra bytes do not affect tx_hash but are covered by the signature.
    signed = lifecycle_env.make_secp_tx(c_secp)
    extra = sign_secp256k1_tx(
        {**signed, "witnesses": [*signed["witnesses"], "0xdeadbeef"]},
        [c_secp],
        ACCOUNT_PRIVATE_1,
    )
    assert serialized_size_in_block(extra) > serialized_size_in_block(signed)
    assert client.send_transaction(extra, "passthrough") == calc_tx_hash(signed)
    assert client.remove_transaction(calc_tx_hash(extra)) is True


def _verify_fee_and_committed_resend(lifecycle_env: LifecycleEnv) -> None:
    """Verify STX-OUT-05, STX-OUT-16, GT-OUT-19."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    c_fee, c_res = lifecycle_env.take_fast(2)
    min_rate = int(client.tx_pool_info()["min_fee_rate"], 16)
    exact_min = calc_min_fee(
        serialized_size_in_block(lifecycle_env.make_fast_tx(c_fee)), min_rate
    )
    tx_low = lifecycle_env.make_fast_tx(c_fee, fee=exact_min - 1)
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_low, "passthrough"]), -1104
    )
    _assert_recent_reject(asserter, calc_tx_hash(tx_low), True, "LowFeeRate")
    assert (
        client.remove_transaction(
            client.send_transaction(
                lifecycle_env.make_fast_tx(c_fee, fee=exact_min), "passthrough"
            )
        )
        is True
    )

    tx_commit = lifecycle_env.make_fast_tx(c_res, fee=5_000)
    h_commit = client.send_transaction(tx_commit, "passthrough")
    mine_tx_to_state(client, h_commit, "committed")
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_commit, "passthrough"]), -301
    )
    assert (
        client.get_transaction(h_commit, "0x2", False)["tx_status"]["status"]
        == "committed"
    )


# TEST-MAP: GT-OUT-18
# TEST-MAP: GT-OUT-19
# TEST-MAP: STX-IN-10
# TEST-MAP: STX-IN-13
# TEST-MAP: STX-IN-16
# TEST-MAP: STX-IN-17
# TEST-MAP: STX-IN-18
# TEST-MAP: STX-IN-21
# TEST-MAP: STX-IN-25
# TEST-MAP: STX-OUT-05
# TEST-MAP: STX-OUT-09
# TEST-MAP: STX-OUT-13
# TEST-MAP: STX-OUT-14
# TEST-MAP: STX-OUT-16
# TEST-MAP: TPO-OUT-04
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids(
    "TPO-OUT-04",
    "GT-OUT-18",
    "GT-OUT-19",
    "STX-IN-10",
    "STX-IN-13",
    "STX-IN-16",
    "STX-IN-17",
    "STX-IN-18",
    "STX-IN-21",
    "STX-IN-25",
    "STX-OUT-05",
    "STX-OUT-09",
    "STX-OUT-13",
    "STX-OUT-14",
    "STX-OUT-16",
)
def test_l0_input_validation_resolve_verify_and_reject_recording(
    lifecycle_env: LifecycleEnv,
):
    """1. 逐一改变依赖、输入和时间锁，核对解析或验证错误及拒绝记录。
    2. 区分容量与见证检查阶段，再验证手续费边界及已上链重发。
    """
    # 1. 逐一改变依赖、输入和时间锁，核对解析或验证错误及拒绝记录。
    _verify_dep_group_and_headers(lifecycle_env)
    _verify_inputs_and_onchain_double_spend(lifecycle_env)
    _verify_since_boundaries(lifecycle_env)

    # 2. 区分容量与见证检查阶段，再验证手续费边界及已上链重发。
    _verify_capacity_and_stage_splits(lifecycle_env)
    _verify_witnesses(lifecycle_env)
    _verify_fee_and_committed_resend(lifecycle_env)


# ---------------------------------------------------------------------------
# L0-7: Cellbase Maturity, DAO Pre-Script Check & RBF-Off Boundaries (4 IDs)
# ---------------------------------------------------------------------------


def _verify_aux_cellbase_maturity(
    client: Any, ctx: DevGenesisContext, dep_tx: Dict[str, Any]
) -> None:
    asserter = TxPoolAsserter(client)
    imm_cells = find_miner_live_cells(client, limit=1, min_block=12)
    assert imm_cells, "Expected immature miner cellbase at height >= 12"
    imm_cell = imm_cells[0]

    tx_imm_dep = build_transfer_tx(
        TxBuildParams(
            inputs=[make_output_cell_input(dep_tx, 1)],
            fee=5_000,
            cell_deps=[
                ctx.secp256k1_dep_group,
                {
                    "out_point": {"tx_hash": imm_cell.tx_hash, "index": "0x0"},
                    "dep_type": "code",
                },
            ],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_imm_dep, "passthrough"]),
        -302,
        "CellbaseImmaturity",
    )
    _assert_recent_reject(asserter, calc_tx_hash(tx_imm_dep), True, "Verification")

    tx_imm_in = build_transfer_tx(
        TxBuildParams(
            inputs=[imm_cell],
            fee=5_000,
            cell_deps=[ctx.secp256k1_dep_group],
            private_key=MINER_PRIVATE_1,
        )
    )
    _assert_preflight_rejection(client, tx_imm_in, -302, "CellbaseImmaturity")
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_imm_in, "passthrough"]),
        -302,
        "CellbaseImmaturity",
    )
    _assert_recent_reject(asserter, calc_tx_hash(tx_imm_in), True, "Verification")
    assert_jsonrpc_result(client.call_full("estimate_cycles", [tx_imm_in]))


def _verify_aux_dao_precheck(
    client: Any,
    ctx: DevGenesisContext,
    dep_tx: Dict[str, Any],
    dep_meta: Tuple[str, int],
) -> None:
    asserter = TxPoolAsserter(client)
    dao_dep, dao_type = _find_dao_dep_and_type(client)
    lock = ctx.account1_cell.lock
    dep_blk_hash, dep_blk_num = dep_meta
    num_hex = "0x" + struct.pack("<Q", dep_blk_num).hex()

    tx_dao_lock = build_transfer_tx(
        TxBuildParams(
            inputs=[
                make_output_cell_input(dep_tx, 0),
                make_output_cell_input(dep_tx, 1),
            ],
            fee=10_000,
            outputs=[
                OutputSpec(
                    1_000 * SHANNON_PER_CKB,
                    {**lock, "args": lock["args"] + "00"},
                    dao_type,
                    num_hex,
                ),
                OutputSpec(10_000 * SHANNON_PER_CKB - 10_000, lock),
            ],
            cell_deps=[ctx.secp256k1_dep_group, dao_dep],
            header_deps=[dep_blk_hash],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_dao_lock, "passthrough"]), -302
    )
    _assert_recent_reject(asserter, calc_tx_hash(tx_dao_lock), True, "Verification")

    tx_dao_data = build_transfer_tx(
        TxBuildParams(
            inputs=[make_output_cell_input(dep_tx, 1)],
            fee=10_000,
            outputs=[
                OutputSpec(10_000 * SHANNON_PER_CKB - 10_000, lock, dao_type, num_hex)
            ],
            cell_deps=[ctx.secp256k1_dep_group, dao_dep],
            header_deps=[dep_blk_hash],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    _assert_preflight_rejection(client, tx_dao_data, -302, "DAO output data")
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_dao_data, "passthrough"]),
        -302,
        "DAO output data",
    )
    _assert_recent_reject(asserter, calc_tx_hash(tx_dao_data), True, "Verification")


def _verify_aux_rbf_off_unlock(
    client: Any, ctx: DevGenesisContext, utxo: InputCell
) -> None:
    tx_a = build_transfer_tx(
        TxBuildParams(
            inputs=[utxo],
            fee=5_000,
            cell_deps=[ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx_b = build_transfer_tx(
        TxBuildParams(
            inputs=[utxo],
            fee=20_000,
            cell_deps=[ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    h_a = client.send_transaction(tx_a, "passthrough")
    assert_jsonrpc_result(
        client.call_full("test_tx_pool_accept", [tx_b, "passthrough"])
    )
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_b, "passthrough"]), -301, "Dead"
    )
    assert client.remove_transaction(h_a) is True
    h_b = client.send_transaction(tx_b, "passthrough")
    assert client.get_transaction(h_a, "0x2", False)["tx_status"]["status"] == "unknown"
    assert client.get_transaction(h_b, "0x2", False)["tx_status"]["status"] == "pending"


# TEST-MAP: STX-IN-11
# TEST-MAP: STX-IN-24
# TEST-MAP: TPO-OUT-05
# TEST-MAP: TPO-ST-07
# TEST-MAP: STX-OUT-17
# TEST-MAP: STX-IN-17
# TEST-MAP: TPO-OUT-04
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-07")
@pytest.mark.atomic_ids(
    "TPO-OUT-04",
    "STX-IN-11",
    "STX-IN-24",
    "TPO-OUT-05",
    "TPO-ST-07",
    "STX-OUT-17",
    "STX-IN-17",
)
def test_l0_maturity_dao_precheck_and_rbf_off_boundaries(lifecycle_env: LifecycleEnv):
    """1. 构造替换冲突，区分预检成功与实际入池被拒。
    2. 关闭替换策略，核对未成熟输入、DAO 前置检查和解除冲突后的结果。
    """
    # 1. 构造替换冲突，区分预检成功与实际入池被拒。
    main_c = lifecycle_env.client
    cell_rbf = lifecycle_env.take_fast()[0]
    h_base = main_c.send_transaction(
        lifecycle_env.make_fast_tx(cell_rbf, fee=10_000), "passthrough"
    )
    for diverge_tx in (
        lifecycle_env.make_fast_tx(cell_rbf, fee=10_001, data="0x01"),
        lifecycle_env.make_fast_tx(
            cell_rbf,
            fee=50_000,
            extra_deps=[
                {"out_point": {"tx_hash": h_base, "index": "0x0"}, "dep_type": "code"}
            ],
        ),
    ):
        assert_jsonrpc_result(
            main_c.call_full("test_tx_pool_accept", [diverge_tx, "passthrough"])
        )
        assert_jsonrpc_error(
            main_c.call_full("send_transaction", [diverge_tx, "passthrough"]), -1111
        )
    main_c.clear_tx_pool()

    # 2. 关闭替换策略，核对未成熟输入、DAO 前置检查和解除冲突后的结果。
    overrides = {"ckb_tx_pool_min_fee_rate": 1000, "ckb_tx_pool_min_rbf_rate": 1000}
    with _custom_spec_dev_node(
        "pool_v2_aux_mat_dao",
        overrides,
        (
            ("cellbase_maturity = 0", "cellbase_maturity = 4"),
            (
                "permanent_difficulty_in_dummy = true",
                "permanent_difficulty_in_dummy = true\n"
                "starting_block_limiting_dao_withdrawing_lock = 0",
            ),
        ),
        12,
    ) as aux:
        client = aux.getClient()
        ctx = discover_dev_context(client)
        dao_dep, dao_type = _find_dao_dep_and_type(client)
        lock = ctx.account1_cell.lock
        dep_tx = build_transfer_tx(
            TxBuildParams(
                inputs=[ctx.account1_cell],
                fee=10_000,
                outputs=[
                    OutputSpec(1_000 * SHANNON_PER_CKB, lock, dao_type, _ZERO_DAO_DATA),
                    OutputSpec(10_000 * SHANNON_PER_CKB, lock),
                    OutputSpec(10_000 * SHANNON_PER_CKB, lock),
                    OutputSpec(
                        ctx.account1_cell.capacity - 21_000 * SHANNON_PER_CKB - 10_000,
                        lock,
                    ),
                ],
                cell_deps=[ctx.secp256k1_dep_group, dao_dep],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )
        dep_res = mine_tx_to_state(
            client, client.send_transaction(dep_tx, "passthrough"), "committed"
        )
        dep_meta = (
            dep_res["tx_status"]["block_hash"],
            int(dep_res["tx_status"]["block_number"], 16),
        )
        _verify_aux_cellbase_maturity(client, ctx, dep_tx)
        _verify_aux_dao_precheck(client, ctx, dep_tx, dep_meta)
        _verify_aux_rbf_off_unlock(client, ctx, make_output_cell_input(dep_tx, 2))


# ---------------------------------------------------------------------------
# L0-8a: Preflight, VerifyCacheKey, TOCTOU & Async send_test_transaction (11 IDs)
# ---------------------------------------------------------------------------


def _verify_preflight_rejection_parity(lifecycle_env: LifecycleEnv) -> None:
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    c_ch = lifecycle_env.take_fast()[0]
    ok_dep = lifecycle_env.contracts.always_ok_dep
    ok_lock = lifecycle_env.contracts.always_ok_lock

    bad_cases = (
        (lifecycle_env.make_fast_tx(c_ch, fee=1), -1104),
        (
            lifecycle_env.make_fast_tx(
                InputCell(_UNKNOWN_H256_PREFLIGHT, 0, 1_000 * SHANNON_PER_CKB, ok_lock),
                fee=5_000,
            ),
            -301,
        ),
        (
            build_transfer_tx(
                TxBuildParams(
                    inputs=[c_ch],
                    outputs=[OutputSpec(c_ch.capacity + 1, ok_lock)],
                    cell_deps=[ok_dep],
                    sign=False,
                )
            ),
            -1108,
        ),
        (
            build_transfer_tx(
                TxBuildParams(
                    inputs=[c_ch],
                    fee=5_000,
                    outputs=[
                        OutputSpec(
                            c_ch.capacity - 5_000,
                            ok_lock,
                            type_script=lifecycle_env.contracts.fail_type,
                        )
                    ],
                    cell_deps=[ok_dep, lifecycle_env.contracts.fail_dep],
                    sign=False,
                )
            ),
            -302,
        ),
    )
    for bad_tx, exp_code in bad_cases:
        preflight = _assert_preflight_rejection(client, bad_tx, exp_code)
        _assert_recent_reject(asserter, calc_tx_hash(bad_tx), False)
        sent = assert_jsonrpc_error(
            client.call_full("send_transaction", [bad_tx, "passthrough"]), exp_code
        )
        assert preflight["data"] == sent["data"]


def _verify_preflight_errors_and_toctou(lifecycle_env: LifecycleEnv) -> None:
    _verify_preflight_rejection_parity(lifecycle_env)
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    c_toc = lifecycle_env.take_fast()[0]
    c_secp = lifecycle_env.take_secp()[0]
    tx_secp = lifecycle_env.make_secp_tx(c_secp, fee=5_000)
    h_secp = client.send_transaction(tx_secp, "passthrough")
    assert client.remove_transaction(h_secp) is True
    tampered = deepcopy(tx_secp)
    tampered["witnesses"][0] = "0x00"
    assert calc_tx_hash(tampered) == h_secp
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tampered, "passthrough"]),
        -302,
        "ValidationFailure",
    )

    tx_toc = lifecycle_env.make_fast_tx(c_toc, fee=5_000)
    assert_jsonrpc_result(
        client.call_full("test_tx_pool_accept", [tx_toc, "passthrough"])
    )
    assert_jsonrpc_result(client.call_full("estimate_cycles", [tx_toc]))
    _commit_via_submit_block(
        client, [lifecycle_env.make_fast_tx(c_toc, fee=6_000, data="0x99")]
    )
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_toc, "passthrough"]), -301
    )
    _assert_recent_reject(asserter, calc_tx_hash(tx_toc), True, "Resolve")


def _verify_async_send_test_transaction(lifecycle_env: LifecycleEnv) -> None:
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    cells = lifecycle_env.take_fast(4)
    ok_dep = lifecycle_env.contracts.always_ok_dep
    ok_lock = lifecycle_env.contracts.always_ok_lock

    tx_512k_plus = build_sized_tx(
        TxBuildParams(inputs=[cells[0]], fee=600_000, cell_deps=[ok_dep], sign=False),
        target_size_in_block=TX_SIZE_LIMIT + 1,
        pad_via="witnesses",
    )
    assert_jsonrpc_error(
        client.call_full("send_test_transaction", [tx_512k_plus, "passthrough"]), -1110
    )
    _assert_recent_reject(asserter, calc_tx_hash(tx_512k_plus), False)
    assert_jsonrpc_error(
        client.call_full(
            "send_test_transaction",
            [lifecycle_env.make_fast_tx(cells[0]), "well_known_scripts_only"],
        ),
        -1102,
    )

    tx_asy_ok = lifecycle_env.make_fast_tx(cells[1], fee=5_000)
    h_asy_ok = client.send_test_transaction(tx_asy_ok, "passthrough")
    assert h_asy_ok == calc_tx_hash(tx_asy_ok)
    _wait_tx_status(client, h_asy_ok, "pending")

    async_reject_cases = (
        (lifecycle_env.make_fast_tx(cells[2], fee=1), "LowFeeRate"),
        (
            lifecycle_env.make_fast_tx(
                InputCell(_UNKNOWN_H256_PREFLIGHT, 1, 1_000 * SHANNON_PER_CKB, ok_lock),
                fee=5_000,
            ),
            "Resolve",
        ),
        (
            build_transfer_tx(
                TxBuildParams(
                    inputs=[cells[3]],
                    fee=5_000,
                    outputs=[
                        OutputSpec(
                            cells[3].capacity - 5_000,
                            ok_lock,
                            type_script=lifecycle_env.contracts.fail_type,
                        )
                    ],
                    cell_deps=[ok_dep, lifecycle_env.contracts.fail_dep],
                    sign=False,
                )
            ),
            "Verification",
        ),
        (lifecycle_env.make_fast_tx(cells[1], fee=5_001, data="0x01"), "RBFRejected"),
    )
    for async_tx, exp_rej in async_reject_cases:
        async_hash = client.send_test_transaction(async_tx, "passthrough")
        assert async_hash == calc_tx_hash(async_tx)
        _wait_tx_status(client, async_hash, "rejected")
        _assert_recent_reject(asserter, async_hash, True, exp_rej)


def _wait_verify_queue_empty(client: Any) -> None:
    wait_until(
        lambda: client.tx_pool_info()["verify_queue_size"] == "0x0",
        timeout=10.0,
        interval=0.05,
        desc="verify_queue_size drains to 0",
    )


def _verify_notify_valid_and_duplicate(
    lifecycle_env: LifecycleEnv, cell: InputCell
) -> None:
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    assert_jsonrpc_error(client.call_full("notify_transaction", ["bad_tx"]), -32602)

    tx_ok = lifecycle_env.make_fast_tx(cell, fee=6_666)
    h_ok = assert_jsonrpc_result(client.call_full("notify_transaction", [tx_ok]))
    assert h_ok == calc_tx_hash(tx_ok)
    _wait_tx_status(client, h_ok, "pending")
    _wait_verify_queue_empty(client)
    assert_tx_views_reconciled(
        client,
        h_ok,
        ExpectedTxState(
            "pending",
            fee=6_666,
            size_in_block=serialized_size_in_block(tx_ok),
        ),
    )
    assert_pool_snapshot_consistent(client)

    pending_before = int(client.tx_pool_info()["pending"], 16)
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_ok, "passthrough"]), -1107
    )
    assert client.notify_transaction(tx_ok) == h_ok
    _wait_verify_queue_empty(client)
    assert int(client.tx_pool_info()["pending"], 16) == pending_before
    assert h_ok in client.get_raw_tx_pool(False)["pending"]
    assert client.remove_transaction(h_ok) is True
    _assert_recent_reject(asserter, h_ok, False)


def _verify_async_notify_transaction(lifecycle_env: LifecycleEnv) -> None:
    """Verify `notify_transaction` admission, reconcile, duplicate, and async reject parity."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    cells = lifecycle_env.take_fast(4)
    ok_dep = lifecycle_env.contracts.always_ok_dep
    ok_lock = lifecycle_env.contracts.always_ok_lock

    _verify_notify_valid_and_duplicate(lifecycle_env, cells[0])

    # Oversized 512_001B tx diverges from `send_test_transaction`: `notify_transaction`
    # returns `tx_hash` immediately, then drops it asynchronously without recent_reject.
    tx_512k_plus = build_sized_tx(
        TxBuildParams(inputs=[cells[2]], fee=600_000, cell_deps=[ok_dep], sign=False),
        target_size_in_block=TX_SIZE_LIMIT + 1,
        pad_via="witnesses",
    )
    h_512k_plus = client.notify_transaction(tx_512k_plus)
    assert h_512k_plus == calc_tx_hash(tx_512k_plus)
    _wait_verify_queue_empty(client)
    raw_pool = client.get_raw_tx_pool(False)
    assert h_512k_plus not in raw_pool["pending"]
    assert h_512k_plus not in raw_pool["proposed"]
    _assert_recent_reject(asserter, h_512k_plus, False)

    # Base valid tx via `notify_transaction` (also used as RBF conflict target and committed).
    tx_base = lifecycle_env.make_fast_tx(cells[1], fee=5_000)
    h_base = client.notify_transaction(tx_base)
    assert h_base == calc_tx_hash(tx_base)
    _wait_tx_status(client, h_base, "pending")

    # Async context-rejection parity with `send_test_transaction` -> recorded in recent_reject.
    notify_reject_cases = (
        (lifecycle_env.make_fast_tx(cells[2], fee=1), "LowFeeRate"),
        (
            lifecycle_env.make_fast_tx(
                InputCell("0x" + "ef" * 32, 1, 1_000 * SHANNON_PER_CKB, ok_lock),
                fee=5_000,
            ),
            "Resolve",
        ),
        (
            build_transfer_tx(
                TxBuildParams(
                    inputs=[cells[3]],
                    fee=5_000,
                    outputs=[
                        OutputSpec(
                            cells[3].capacity - 5_000,
                            ok_lock,
                            type_script=lifecycle_env.contracts.fail_type,
                        )
                    ],
                    cell_deps=[ok_dep, lifecycle_env.contracts.fail_dep],
                    sign=False,
                )
            ),
            "Verification",
        ),
        (lifecycle_env.make_fast_tx(cells[1], fee=5_001, data="0x02"), "RBFRejected"),
    )
    for async_tx, exp_rej in notify_reject_cases:
        async_hash = client.notify_transaction(async_tx)
        assert async_hash == calc_tx_hash(async_tx)
        _wait_tx_status(client, async_hash, "rejected")
        _assert_recent_reject(asserter, async_hash, True, exp_rej)

    assert (
        mine_tx_to_state(client, h_base, "committed")["tx_status"]["status"]
        == "committed"
    )
    assert h_base not in client.get_raw_tx_pool(False)["pending"]
    assert_pool_snapshot_consistent(client)


# TEST-MAP: STX-OUT-08
# TEST-MAP: STX-OUT-17
# TEST-MAP: STX-OUT-18
# TEST-MAP: STX-ST-08
# TEST-MAP: TPO-OUT-01
# TEST-MAP: TPO-OUT-02
# TEST-MAP: TPO-OUT-03
# TEST-MAP: TPO-OUT-04
# TEST-MAP: TPO-OUT-22
# TEST-MAP: TPO-OUT-23
# TEST-MAP: TPO-ST-01
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-07")
@pytest.mark.atomic_ids(
    "STX-OUT-08",
    "STX-OUT-17",
    "STX-OUT-18",
    "STX-ST-08",
    "TPO-OUT-01",
    "TPO-OUT-02",
    "TPO-OUT-03",
    "TPO-OUT-04",
    "TPO-OUT-22",
    "TPO-OUT-23",
    "TPO-ST-01",
)
def test_l0_preflight_verify_cache_toctou_and_async_send(
    lifecycle_env: LifecycleEnv,
):
    """1. 提交父交易，对账消费父输出和引用父输出的两种子交易预检与实发开销。
    2. 比较重复交易预检、实发与异步入队，并核对移除后的拒绝记录。
    3. 逐一验证预检错误、验证缓存、状态改变后的重新校验和异步通知。
    """
    # 1. 提交父交易，对账消费父输出和引用父输出的两种子交易预检与实发开销。
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    c_ok, c_dep = lifecycle_env.take_fast(2)

    tx_ok = lifecycle_env.make_fast_tx(c_ok, fee=8_888)
    h_ok, _ = assert_preflight_matches_pool(client, tx_ok)

    for child_tx in (
        lifecycle_env.make_fast_tx(make_output_cell_input(tx_ok, 0), fee=5_000),
        lifecycle_env.make_fast_tx(
            c_dep,
            fee=5_000,
            extra_deps=[
                {"out_point": {"tx_hash": h_ok, "index": "0x0"}, "dep_type": "code"}
            ],
        ),
    ):
        res = assert_jsonrpc_result(
            client.call_full("test_tx_pool_accept", [child_tx, "passthrough"])
        )
        assert int(res["fee"], 16) == 5_000
        assert (
            client.get_transaction(calc_tx_hash(child_tx), "0x2", False)["tx_status"][
                "status"
            ]
            == "unknown"
        )

        # TPO-OUT-03：对账两种派生交易的真实入池开销，逐笔清理避免交叉影响。
        child_hash, admitted = assert_preflight_matches_pool(client, child_tx)
        assert admitted == res
        assert client.remove_transaction(child_hash) is True

    # 2. 比较重复交易预检、实发与异步入队，并核对移除后的拒绝记录。
    assert_jsonrpc_error(
        client.call_full("test_tx_pool_accept", [tx_ok, "passthrough"]), -1107
    )
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_ok, "passthrough"]), -1107
    )
    assert client.send_test_transaction(tx_ok, "passthrough") == h_ok
    assert client.remove_transaction(h_ok) is True
    _assert_recent_reject(asserter, h_ok, False)

    # 3. 逐一验证预检错误、验证缓存、状态改变后的重新校验和异步通知。
    _verify_preflight_errors_and_toctou(lifecycle_env)
    _verify_async_send_test_transaction(lifecycle_env)
    _verify_async_notify_transaction(lifecycle_env)


# ---------------------------------------------------------------------------
# L0-8b: estimate_cycles Matrix, Skip Rules, Zero Cycles & Limits (5 IDs)
# ---------------------------------------------------------------------------


def _verify_estimate_cycles_errors_and_limits(
    lifecycle_env: LifecycleEnv, h_inpool: str, cell_a: InputCell
) -> None:
    client = lifecycle_env.client
    cell_b = lifecycle_env.take_fast()[0]
    ok_dep = lifecycle_env.contracts.always_ok_dep
    ok_lock = lifecycle_env.contracts.always_ok_lock

    tx_pool_child = lifecycle_env.make_fast_tx(
        InputCell(h_inpool, 0, cell_a.capacity - 5_000, ok_lock), fee=5_000
    )
    assert_jsonrpc_error(
        client.call_full("estimate_cycles", [tx_pool_child]), -301, "Unknown"
    )
    assert_jsonrpc_error(
        client.call_full(
            "estimate_cycles", [lifecycle_env.make_secp_tx(lifecycle_env.dead_cell)]
        ),
        -301,
        "Unknown",
    )
    tx_bad_hdr = build_transfer_tx(
        TxBuildParams(
            inputs=[cell_b],
            fee=5_000,
            cell_deps=[ok_dep],
            header_deps=[_UNKNOWN_H256],
            sign=False,
        )
    )
    assert_jsonrpc_error(
        client.call_full("estimate_cycles", [tx_bad_hdr]), -301, "InvalidHeader"
    )
    tx_dup = build_transfer_tx(
        TxBuildParams(
            inputs=[cell_b, cell_b], fee=5_000, cell_deps=[ok_dep], sign=False
        )
    )
    assert_jsonrpc_error(client.call_full("estimate_cycles", [tx_dup]), -301, "Dead")

    def _typed_tx(type_s: Dict[str, str], dep: Dict[str, Any]) -> Dict[str, Any]:
        return build_transfer_tx(
            TxBuildParams(
                inputs=[cell_b],
                fee=5_000,
                outputs=[
                    OutputSpec(cell_b.capacity - 5_000, ok_lock, type_script=type_s)
                ],
                cell_deps=[lifecycle_env.dev_ctx.secp256k1_dep_group, ok_dep, dep],
                sign=False,
            )
        )

    assert_jsonrpc_error(
        client.call_full(
            "estimate_cycles",
            [
                _typed_tx(
                    lifecycle_env.contracts.fail_type, lifecycle_env.contracts.fail_dep
                )
            ],
        ),
        -302,
        "ValidationFailure",
    )
    hi_res = assert_jsonrpc_result(
        client.call_full(
            "estimate_cycles",
            [
                _typed_tx(
                    lifecycle_env.contracts.hi_loop_type,
                    lifecycle_env.contracts.hi_loop_dep,
                )
            ],
        )
    )
    assert int(hi_res["cycles"], 16) > 70_000_000
    assert_jsonrpc_error(
        client.call_full(
            "estimate_cycles",
            [
                _typed_tx(
                    lifecycle_env.contracts.burn_type, lifecycle_env.contracts.burn_dep
                )
            ],
            timeout=15,
        ),
        -302,
        "ExceededMaximumCycles",
    )


def _verify_estimate_cycles_zero_and_skips(
    lifecycle_env: LifecycleEnv, cell_a: InputCell
) -> str:
    client = lifecycle_env.client
    ok_dep = lifecycle_env.contracts.always_ok_dep
    ok_lock = lifecycle_env.contracts.always_ok_lock
    h_inpool = client.send_transaction(
        lifecycle_env.make_fast_tx(cell_a, fee=5_000), "passthrough"
    )
    skip_txs = (
        lifecycle_env.make_fast_tx(cell_a, fee=0),
        build_transfer_tx(
            TxBuildParams(
                inputs=[cell_a],
                outputs=[OutputSpec(cell_a.capacity + 1, ok_lock)],
                cell_deps=[ok_dep],
                sign=False,
            )
        ),
        lifecycle_env.make_fast_tx(
            InputCell(
                cell_a.tx_hash,
                cell_a.index,
                cell_a.capacity,
                cell_a.lock,
                since=client.get_tip_block_number() + 999,
            ),
            fee=5_000,
        ),
        lifecycle_env.make_fast_tx(cell_a, fee=5_000),
    )
    for skip_tx in skip_txs:
        assert_wire_hex_uint(
            assert_jsonrpc_result(client.call_full("estimate_cycles", [skip_tx]))[
                "cycles"
            ],
            "skip.cycles",
        )

    empty_tx = {
        "version": "0x0",
        "cell_deps": [],
        "header_deps": [],
        "inputs": [],
        "outputs": [],
        "outputs_data": [],
        "witnesses": [],
    }
    cb_like = deepcopy(empty_tx)
    cb_like["inputs"] = [
        {
            "previous_output": {"tx_hash": _ZERO_H256, "index": "0xffffffff"},
            "since": "0x1",
        }
    ]
    cb_like["witnesses"] = ["0x"]
    for zero_tx in (empty_tx, cb_like):
        assert client.estimate_cycles(zero_tx) == {"cycles": "0x0"}
    return h_inpool


# TEST-MAP: TPO-OUT-07
# TEST-MAP: TPO-OUT-08
# TEST-MAP: TPO-OUT-09
# TEST-MAP: TPO-OUT-10
# TEST-MAP: TPO-OUT-11
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids(
    "TPO-OUT-07",
    "TPO-OUT-08",
    "TPO-OUT-09",
    "TPO-OUT-10",
    "TPO-OUT-11",
)
def test_l0_estimate_cycles_matrix_and_limits(lifecycle_env: LifecycleEnv):
    """Verify estimate_cycles exact parity, skipped non-script checks, 0-cycle, and errors."""
    client = lifecycle_env.client
    tx_norm = lifecycle_env.make_secp_tx(lifecycle_env.take_secp()[0], fee=6_000)
    est = assert_jsonrpc_result(client.call_full("estimate_cycles", [tx_norm]))
    assert set(est.keys()) == {"cycles"}
    est_val = assert_wire_hex_uint(est["cycles"], "estimate_cycles.cycles")
    h_norm, acc = assert_preflight_matches_pool(client, tx_norm)
    assert int(acc["cycles"], 16) == est_val
    mine_tx_to_state(client, h_norm, "committed")
    assert_tx_views_reconciled(
        client, h_norm, ExpectedTxState("committed", cycles=est_val)
    )

    cell_a = lifecycle_env.take_fast()[0]
    h_inpool = _verify_estimate_cycles_zero_and_skips(lifecycle_env, cell_a)
    _verify_estimate_cycles_errors_and_limits(lifecycle_env, h_inpool, cell_a)


# ---------------------------------------------------------------------------
# L0-9: Remove, Clear, Dirty Template, Revival & 8-Point Reconcile (12 IDs)
# ---------------------------------------------------------------------------


def _verify_remove_states_and_dirty_template(lifecycle_env: LifecycleEnv) -> None:
    """Verify GT-OUT-15, TPO-OUT-16, TPO-OUT-19 (FIND-02 dirty template)."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    c_p, c_g, c_pr = lifecycle_env.take_fast(3)

    client.clear_tx_pool()
    h_p = client.send_transaction(
        lifecycle_env.make_fast_tx(c_p, fee=5_000), "passthrough"
    )
    _wait_for_template_proposal(client, h_p)
    assert (
        client.remove_transaction(h_p) is True
        and client.remove_transaction(h_p) is False
    )
    _assert_recent_reject(asserter, h_p, False)
    # TPO-OUT-19: tx_pool_info & get_raw_tx_pool drop to zero immediately after remove,
    # contrasting directly against the stale block template below (FIND-02).
    info_after_rm = assert_tx_pool_info_schema(client.tx_pool_info())
    assert info_after_rm["pending"] == "0x0" and info_after_rm["proposed"] == "0x0"
    assert (
        info_after_rm["total_tx_size"] == "0x0"
        and info_after_rm["total_tx_cycles"] == "0x0"
    )
    raw_after_rm = assert_raw_tx_pool_schema(client.get_raw_tx_pool(True), verbose=True)
    assert not raw_after_rm["pending"] and not raw_after_rm["proposed"]
    # FIND-02 dirty cache sentinel: template still holds removed proposal until reset
    assert proposal_short_id(h_p) in client.get_block_template()["proposals"]
    client.clear_tx_pool()
    wait_until(
        lambda: not client.get_block_template()["proposals"]
        and not client.get_block_template()["transactions"],
        timeout=10.0,
        interval=0.05,
        desc="block template reset after clear_tx_pool",
    )
    assert_block_template_consistent(client, expected_empty=True)

    for cell, target_state in ((c_g, "gap"), (c_pr, "proposed")):
        tx_h = client.send_transaction(
            lifecycle_env.make_fast_tx(cell, fee=5_000), "passthrough"
        )
        mine_tx_to_state(client, tx_h, target_state)
        assert (
            client.remove_transaction(tx_h) is True
            and client.remove_transaction(tx_h) is False
        )

    gen_cb = client.get_block_by_number("0x0")["transactions"][0]["hash"]
    assert client.remove_transaction(_UNKNOWN_H256) is False
    assert client.remove_transaction(gen_cb) is False

    tx_low = lifecycle_env.make_fast_tx(c_g, fee=1)
    h_low = calc_tx_hash(tx_low)
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_low, "passthrough"]), -1104
    )
    assert client.remove_transaction(h_low) is False
    _assert_recent_reject(asserter, h_low, True, "LowFeeRate")


def _verify_cascade_remove_tree(lifecycle_env: LifecycleEnv) -> None:
    """Verify TPO-OUT-17 (FIND-05): tree cascade removal & min_replace_fee drop."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    c_tree, c_c = lifecycle_env.take_fast(2)
    ok_lock = lifecycle_env.contracts.always_ok_lock

    tx_a = build_transfer_tx(
        TxBuildParams(
            inputs=[c_tree],
            fee=5_000,
            outputs=[
                OutputSpec(50_000 * SHANNON_PER_CKB, ok_lock),
                OutputSpec(50_000 * SHANNON_PER_CKB - 5_000, ok_lock),
            ],
            cell_deps=[lifecycle_env.contracts.always_ok_dep],
            sign=False,
        )
    )
    h_a = client.send_transaction(tx_a, "passthrough")
    tx_b = lifecycle_env.make_fast_tx(make_output_cell_input(tx_a, 0), fee=6_000)
    h_b = client.send_transaction(tx_b, "passthrough")
    h_d = client.send_transaction(
        lifecycle_env.make_fast_tx(make_output_cell_input(tx_b, 0), fee=7_000),
        "passthrough",
    )
    h_c = client.send_transaction(
        lifecycle_env.make_fast_tx(
            c_c,
            fee=8_000,
            extra_deps=[
                {"out_point": {"tx_hash": h_a, "index": "0x1"}, "dep_type": "code"}
            ],
        ),
        "passthrough",
    )

    mrbf_before = int(client.get_transaction(h_a, "0x2", False)["min_replace_fee"], 16)
    assert client.remove_transaction(h_c) is True
    assert int(client.get_transaction(h_a, "0x2", False)["min_replace_fee"], 16) == (
        mrbf_before - 8_000
    )
    assert client.remove_transaction(h_a) is True
    for gone_h in (h_a, h_b, h_d):
        assert client.remove_transaction(gone_h) is False
        _assert_recent_reject(asserter, gone_h, False)
    assert_pool_snapshot_consistent(client)


def _verify_timestamp_rollback(lifecycle_env: LifecycleEnv) -> None:
    """Verify TPQ-OUT-13: last_txs_updated_at rolls back when newest tx is removed."""
    client = lifecycle_env.client
    c_ts1, c_ts2 = lifecycle_env.take_fast(2)
    assert client.tx_pool_info()["last_txs_updated_at"] == "0x0"
    h_t1 = client.send_transaction(
        lifecycle_env.make_fast_tx(c_ts1, fee=5_000), "passthrough"
    )
    ts_1 = int(client.tx_pool_info()["last_txs_updated_at"], 16)
    wait_until(
        lambda: int(time.time() * 1000) > ts_1 + 20,
        timeout=2.0,
        interval=0.01,
        desc="timestamp advance >= 20ms",
    )
    h_t2 = client.send_transaction(
        lifecycle_env.make_fast_tx(c_ts2, fee=5_000), "passthrough"
    )
    assert int(client.tx_pool_info()["last_txs_updated_at"], 16) > ts_1
    assert client.remove_transaction(h_t2) is True
    assert int(client.tx_pool_info()["last_txs_updated_at"], 16) == ts_1
    assert client.remove_transaction(h_t1) is True
    assert client.tx_pool_info()["last_txs_updated_at"] == "0x0"


def _verify_clear_tx_pool_and_resubmit(
    lifecycle_env: LifecycleEnv,
) -> Tuple[str, str, str]:
    """Verify TPQ-OUT-16, TPO-OUT-20, TPO-ST-06 and return `(h_1, h_rej, h_2a)`."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    c_1, c_2 = lifecycle_env.take_fast(2)

    tx_rej = lifecycle_env.make_fast_tx(c_1, fee=1)
    h_rej = calc_tx_hash(tx_rej)
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_rej, "passthrough"]), -1104
    )

    tx_1 = lifecycle_env.make_fast_tx(c_1, fee=5_000)
    h_1 = client.send_transaction(tx_1, "passthrough")
    mine_tx_to_state(client, h_1, "proposed")
    h_2a = client.send_transaction(
        lifecycle_env.make_fast_tx(c_2, fee=5_000), "passthrough"
    )
    tx_2b = lifecycle_env.make_fast_tx(c_2, fee=20_000)
    h_2b = client.send_transaction(tx_2b, "passthrough")
    assert h_2a in client.get_raw_tx_pool(True)["conflicted"]

    assert client.clear_tx_pool() is None
    snap_clr = assert_pool_snapshot_consistent(client)
    assert (
        snap_clr.pool_info["pending"] == "0x0"
        and snap_clr.pool_info["proposed"] == "0x0"
    )
    assert snap_clr.raw_verbose["conflicted"] == []
    wait_until(
        lambda: not client.get_block_template()["proposals"]
        and not client.get_block_template()["transactions"],
        timeout=10.0,
        interval=0.05,
        desc="block template reset after clear_tx_pool",
    )
    assert_block_template_consistent(client, expected_empty=True)
    _assert_recent_reject(asserter, h_rej, True, "LowFeeRate")
    _assert_recent_reject(asserter, h_1, False)

    assert client.send_transaction(tx_1, "passthrough") == h_1
    assert client.send_transaction(tx_2b, "passthrough") == h_2b
    mine_tx_to_state(client, h_1, "committed")
    mine_tx_to_state(client, h_2b, "committed")
    return h_1, h_rej, h_2a


def _verify_revival_and_out_of_pool_detail(
    lifecycle_env: LifecycleEnv, sample_hashes: Tuple[str, str, str]
) -> None:
    """Verify GT-ST-02, STX-ST-07 (PATH-08), and TPQ-OUT-24 out-of-pool zeros."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    tx_parent = lifecycle_env.make_fast_tx(lifecycle_env.take_fast()[0], fee=5_000)
    tx_child = lifecycle_env.make_fast_tx(
        make_output_cell_input(tx_parent, 0), fee=5_000
    )
    h_child = calc_tx_hash(tx_child)
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_child, "passthrough"]), -301, "Unknown"
    )
    _assert_recent_reject(asserter, h_child, True, "Resolve")
    client.send_transaction(tx_parent, "passthrough")
    assert client.send_transaction(tx_child, "passthrough") == h_child
    assert_tx_views_reconciled(client, h_child, ExpectedTxState("pending", fee=5_000))
    mine_tx_to_state(client, h_child, "committed")
    assert_tx_views_reconciled(client, h_child, ExpectedTxState("committed"))

    gen_cb = client.get_block_by_number("0x0")["transactions"][0]["hash"]
    for out_h in (_UNKNOWN_H256, gen_cb, *sample_hashes):
        det = assert_pool_tx_detail_schema(client.get_pool_tx_detail_info(out_h))
        assert det["entry_status"] == "unknown" and det["rank_in_pending"] == "0x0"
        assert det["pending_count"] == "0x0" and det["proposed_count"] == "0x0"


def _verify_8_point_reconcile_sweep(lifecycle_env: LifecycleEnv) -> None:
    """Verify TPQ-ST-09 across all 8 canonical pool states."""
    client = lifecycle_env.client
    cell_8 = lifecycle_env.take_fast()[0]
    client.clear_tx_pool()
    assert_pool_snapshot_consistent(client)  # 1: empty
    tx_p8 = lifecycle_env.make_fast_tx(cell_8, fee=5_000)
    h_p8 = client.send_transaction(tx_p8, "passthrough")
    assert_pool_snapshot_consistent(client)  # 2: single pending
    client.send_transaction(
        lifecycle_env.make_fast_tx(make_output_cell_input(tx_p8, 0), fee=6_000),
        "passthrough",
    )
    assert_pool_snapshot_consistent(client)  # 3: chain
    mine_tx_to_state(client, h_p8, "gap")
    assert_pool_snapshot_consistent(client)  # 4: gap
    mine_tx_to_state(client, h_p8, "proposed")
    assert_pool_snapshot_consistent(client)  # 5: proposed
    h_r8 = client.send_transaction(
        lifecycle_env.make_fast_tx(cell_8, fee=25_000, data="0x01"), "passthrough"
    )
    assert_pool_snapshot_consistent(client)  # 6: post-RBF
    # Move replacement tx into gap first (flushes stale replaced proposed tx from template)
    mine_tx_to_state(client, h_r8, "gap")
    mine_tx_to_state(client, h_r8, "committed")
    assert_pool_snapshot_consistent(client)  # 7: committed
    client.clear_tx_pool()
    assert_pool_snapshot_consistent(client)  # 8: cleared


# TEST-MAP: GT-OUT-15
# TEST-MAP: GT-ST-02
# TEST-MAP: STX-ST-07
# TEST-MAP: TPQ-OUT-13
# TEST-MAP: TPQ-OUT-16
# TEST-MAP: TPQ-OUT-24
# TEST-MAP: TPQ-ST-09
# TEST-MAP: TPO-OUT-16
# TEST-MAP: TPO-OUT-17
# TEST-MAP: TPO-OUT-19
# TEST-MAP: TPO-OUT-20
# TEST-MAP: TPO-ST-06
@pytest.mark.l0_smoke
@pytest.mark.known_ckb_bug("FIND-02", "FIND-05", "FIND-08")
@pytest.mark.atomic_ids(
    "GT-OUT-15",
    "GT-ST-02",
    "STX-ST-07",
    "TPQ-OUT-13",
    "TPQ-OUT-16",
    "TPQ-OUT-24",
    "TPQ-ST-09",
    "TPO-OUT-16",
    "TPO-OUT-17",
    "TPO-OUT-19",
    "TPO-OUT-20",
    "TPO-ST-06",
)
def test_l0_remove_clear_dirty_template_revival_and_8_point_reconcile(
    lifecycle_env: LifecycleEnv,
):
    """Verify remove/clear boundaries, FIND-02 dirty template, revival, and 8-point sweep."""
    _verify_remove_states_and_dirty_template(lifecycle_env)
    _verify_cascade_remove_tree(lifecycle_env)
    _verify_timestamp_rollback(lifecycle_env)
    sample_hashes = _verify_clear_tx_pool_and_resubmit(lifecycle_env)
    _verify_revival_and_out_of_pool_detail(lifecycle_env, sample_hashes)
    _verify_8_point_reconcile_sweep(lifecycle_env)


# ---------------------------------------------------------------------------
# L1-1: Fee-Rate Statistics Window, Exact Math & Alias Parity (4 IDs)
# ---------------------------------------------------------------------------


# TEST-MAP: TPO-OUT-12
# TEST-MAP: TPO-OUT-13
# TEST-MAP: TPO-OUT-14
# TEST-MAP: TPO-OUT-15
@pytest.mark.l1_core
@pytest.mark.atomic_ids("TPO-OUT-12", "TPO-OUT-13", "TPO-OUT-14", "TPO-OUT-15")
def test_l1_fee_rate_statistics_window_math_and_alias_parity(
    lifecycle_env: LifecycleEnv,
):
    """Verify cold-start null, mean/median math (1/2/3/high-cycles), window edge & aliases.

    Note: historical blocks missing `txs_sizes` (TPO-OUT-13(e)) are covered by the
    dedicated regression suite `test_cases/get_fee_rate_statistics/test_5252_missing_tx_sizes.py`.
    """
    client, cold = lifecycle_env.client, lifecycle_env.cold
    assert (
        cold.tip0_fee_stats == cold.tip0_fee_statics
        and cold.tip0_fee_stats["result"] is None
    )
    assert (
        cold.tip1_fee_stats == cold.tip1_fee_statics
        and cold.tip1_fee_stats["result"] is None
    )

    mine_empty_blocks(client, 25)
    assert assert_fee_rate_statistics_consistent(client, target=21) is None

    cell_1, cell_2, cell_3, cell_4 = lifecycle_env.take_fast(4)
    # 1 sample (odd=1)
    _commit_via_submit_block(client, [lifecycle_env.make_fast_tx(cell_1, fee=5_000)])
    assert assert_fee_rate_statistics_consistent(client, target=5) is not None

    # 2 samples (even=2, floor average of 2 rates)
    _commit_via_submit_block(client, [lifecycle_env.make_fast_tx(cell_2, fee=17_000)])
    assert assert_fee_rate_statistics_consistent(client, target=7) is not None

    # 3 samples (odd=3, exact middle sample median)
    _commit_via_submit_block(client, [lifecycle_env.make_fast_tx(cell_3, fee=31_000)])
    stats_3 = assert_fee_rate_statistics_consistent(client, target=9)
    assert stats_3 is not None

    # 4 samples incl. high-cycles script tx (cycles-bound weight)
    tx_cyc = build_transfer_tx(
        TxBuildParams(
            inputs=[cell_4],
            fee=50_000,
            outputs=[
                OutputSpec(
                    cell_4.capacity - 50_000,
                    lifecycle_env.contracts.always_ok_lock,
                    type_script=lifecycle_env.contracts.med_loop_type,
                )
            ],
            cell_deps=[
                lifecycle_env.contracts.always_ok_dep,
                lifecycle_env.contracts.med_loop_dep,
            ],
            sign=False,
        )
    )
    _commit_via_submit_block(client, [tx_cyc])
    assert assert_fee_rate_statistics_consistent(client, target=21) is not None

    for raw_params in ([], [None], ["0x0"], ["0x2"], ["0x66"], ["0x1"], ["bad"]):
        assert client.call_full(
            "get_fee_rate_statistics", raw_params
        ) == client.call_full("get_fee_rate_statics", raw_params)

    last_tx_height = client.get_tip_block_number()
    mine_empty_blocks(client, 4)
    assert client.get_tip_block_number() == last_tx_height + 4
    assert assert_fee_rate_statistics_consistent(client, target=5) is not None
    mine_empty_blocks(client, 1)
    assert client.get_tip_block_number() == last_tx_height + 5
    assert assert_fee_rate_statistics_consistent(client, target=5) is None


# ---------------------------------------------------------------------------
# L1-2: Duplicated Non-Pollution & JSON-RPC Batch Chaining (2 IDs)
# ---------------------------------------------------------------------------


# TEST-MAP: GT-OUT-20
# TEST-MAP: STX-ST-12
@pytest.mark.l1_core
@pytest.mark.atomic_ids("GT-OUT-20", "STX-ST-12")
def test_l1_duplicated_no_recent_reject_and_batch_chain(lifecycle_env: LifecycleEnv):
    """Verify Duplicated (-1107) never pollutes recent_reject and Batch runs sequentially."""
    client, asserter = lifecycle_env.client, lifecycle_env.asserter
    c_dup, c_batch = lifecycle_env.take_fast(2)

    # GT-OUT-20 (PATH-10): Duplicate send -> -1107; pool intact; remove -> unknown.
    # Note: v0.211.0 ExcessiveVerifyTime non-recording applies on CKB >= v0.211.0.
    tx_d = lifecycle_env.make_fast_tx(c_dup, fee=5_000)
    h_d = client.send_transaction(tx_d, "passthrough")
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_d, "passthrough"]), -1107
    )
    assert client.get_transaction(h_d, "0x2", False)["tx_status"]["status"] == "pending"
    assert client.remove_transaction(h_d) is True
    _assert_recent_reject(asserter, h_d, False)

    tx_par = lifecycle_env.make_fast_tx(c_batch, fee=5_000)
    tx_ch = lifecycle_env.make_fast_tx(make_output_cell_input(tx_par, 0), fee=5_000)
    tx_bad = deepcopy(tx_par)
    tx_bad["version"] = "0x1"
    batch_payload = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "send_transaction",
            "params": [tx_par, "passthrough"],
        },
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "send_transaction",
            "params": [tx_ch, "passthrough"],
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "send_transaction",
            "params": [tx_bad, "passthrough"],
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "send_transaction",
            "params": [tx_par, "passthrough"],
        },
    ]
    http_resp = client.call_raw(batch_payload)
    assert http_resp.status_code == 200
    items = http_resp.json()
    assert [it["id"] for it in items] == [1, 2, 3, 4]
    assert items[0]["result"] == calc_tx_hash(tx_par)
    assert items[1]["result"] == calc_tx_hash(tx_ch)
    assert items[2]["error"]["code"] == -302
    assert items[3]["error"]["code"] == -1107
    assert_pool_snapshot_consistent(client)


# ---------------------------------------------------------------------------
# L1-3: Graceful Restart Persistence & tx_pool_ready Monotonicity (4 IDs)
# ---------------------------------------------------------------------------


def _graceful_restart_light_node(managed: LightDevNode) -> List[bool]:
    """Gracefully SIGTERM and relaunch `managed`, recording early `tx_pool_ready` polls."""
    assert managed.node is not None
    managed.stop(save_logs=False, clean=False)
    log_path = Path(managed.node.ckb_dir) / "node.log"
    # pylint: disable=consider-using-with,protected-access
    managed._log_file = open(log_path, "ab")
    managed._process = subprocess.Popen(
        ["./ckb", "run", "--skip-spec-check"],
        cwd=managed.node.ckb_dir,
        stdout=managed._log_file,
        stderr=subprocess.STDOUT,
    )
    managed.node.ckb_pid = managed._process.pid

    observed_ready: List[bool] = []
    client = managed.client

    def _poll_ready() -> bool:
        try:
            resp = client.call_full("tx_pool_ready", [], timeout=0.5)
        except Exception:  # pylint: disable=broad-exception-caught
            return False
        if "result" in resp:
            observed_ready.append(bool(resp["result"]))
            return bool(resp["result"])
        return False

    wait_until(
        _poll_ready, timeout=15.0, interval=0.02, desc="tx_pool_ready after restart"
    )
    wait_rpc_ready(
        managed.node,
        timeout=15.0,
        process=managed._process,
        expected_p2p_port=managed.p2p_port,
    )
    wait_tx_pool_synced(client, timeout=10.0)
    return observed_ready


def _seed_restart_state(client: Any) -> Dict[str, Any]:
    ctx = discover_dev_context(client)
    lock = ctx.account1_cell.lock
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[ctx.account1_cell],
            fee=10_000,
            outputs=[OutputSpec(10_000 * SHANNON_PER_CKB, lock) for _ in range(5)]
            + [
                OutputSpec(
                    ctx.account1_cell.capacity - 50_000 * SHANNON_PER_CKB - 10_000, lock
                )
            ],
            cell_deps=[ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    h_commit = client.send_transaction(split_tx, "passthrough")
    mine_tx_to_state(client, h_commit, "committed")

    def _mk(idx: int, fee: int) -> Dict[str, Any]:
        return build_transfer_tx(
            TxBuildParams(
                inputs=[make_output_cell_input(split_tx, idx)],
                fee=fee,
                cell_deps=[ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )

    h_p1 = client.send_transaction(_mk(0, 5_000), "passthrough")
    h_p2 = client.send_transaction(_mk(1, 5_000), "passthrough")
    h_q = client.send_transaction(_mk(2, 5_000), "passthrough")
    mine_tx_to_state(client, h_q, "proposed")
    tx_r1 = _mk(3, 1)
    h_r1 = calc_tx_hash(tx_r1)
    assert_jsonrpc_error(
        client.call_full("send_transaction", [tx_r1, "passthrough"]), -1104
    )
    r1_reason = client.get_transaction(h_r1, "0x2", False)["tx_status"]["reason"]

    h_x_old = client.send_transaction(_mk(4, 5_000), "passthrough")
    h_x_new = client.send_transaction(_mk(4, 20_000), "passthrough")
    assert h_x_old in client.get_raw_tx_pool(True)["conflicted"]
    assert client.remove_transaction(h_p1) is True
    ts_p2 = int(client.get_transaction(h_p2, "0x2", False)["time_added_to_pool"], 16)
    return {
        "commit": h_commit,
        "p1": h_p1,
        "p2": h_p2,
        "q": h_q,
        "r1": h_r1,
        "r1_reason": r1_reason,
        "x_new": h_x_new,
        "ts_p2": ts_p2,
    }


# TEST-MAP: GT-ST-09
# TEST-MAP: TPQ-ST-04
# TEST-MAP: TPO-ST-02
# TEST-MAP: TPO-ST-03
@pytest.mark.l1_core
@pytest.mark.atomic_ids("GT-ST-09", "TPQ-ST-04", "TPO-ST-02", "TPO-ST-03")
def test_l1_graceful_restart_persistence_and_pool_ready():
    """Verify persisted_data/recent_reject survive graceful restart while conflicted resets."""
    managed = LightDevNode(
        LightNodeOptions(name="pool_v2_restart", premine_blocks=2, wait_indexer=False)
    )
    try:
        node = managed.start(keep_logs_on_error=True)
        client = node.getClient()
        asserter = TxPoolAsserter(client)
        seeded = _seed_restart_state(client)

        wait_until(
            lambda: int(time.time() * 1000) > seeded["ts_p2"] + 20,
            timeout=2.0,
            interval=0.01,
            desc="clock tick before restart",
        )
        ready_seq = _graceful_restart_light_node(managed)
        assert ready_seq and ready_seq[-1] is True
        for _ in range(5):
            assert client.tx_pool_ready() is True

        assert (
            client.get_transaction(seeded["commit"], "0x2", False)["tx_status"][
                "status"
            ]
            == "committed"
        )
        assert (
            client.get_transaction(seeded["p1"], "0x2", False)["tx_status"]["status"]
            == "unknown"
        )
        p2_after = client.get_transaction(seeded["p2"], "0x2", False)
        assert p2_after["tx_status"]["status"] == "pending"
        assert int(p2_after["time_added_to_pool"], 16) > seeded["ts_p2"]
        assert client.get_transaction(seeded["q"], "0x2", False)["tx_status"][
            "status"
        ] in ("pending", "proposed")
        assert (
            client.get_transaction(seeded["x_new"], "0x2", False)["tx_status"]["status"]
            == "pending"
        )
        r1_after = client.get_transaction(seeded["r1"], "0x2", False)
        assert r1_after["tx_status"]["status"] == "rejected"
        assert r1_after["tx_status"]["reason"] == seeded["r1_reason"]
        assert client.get_raw_tx_pool(True)["conflicted"] == []
        assert_pool_snapshot_consistent(client)

        assert client.clear_tx_pool() is None
        _graceful_restart_light_node(managed)
        info2 = assert_tx_pool_info_schema(client.tx_pool_info())
        assert info2["pending"] == "0x0" and info2["proposed"] == "0x0"
        assert (
            client.get_transaction(seeded["p2"], "0x2", False)["tx_status"]["status"]
            == "unknown"
        )
        _assert_recent_reject(asserter, seeded["r1"], True, "LowFeeRate")
    finally:
        managed.stop(save_logs=False, clean=True)


# ---------------------------------------------------------------------------
# L1-4: Concurrent Submit Races & Destructive Churn Stability (5 IDs)
# ---------------------------------------------------------------------------


def _run_concurrent_submits(
    client: Any, txs: Sequence[Dict[str, Any]], workers: int
) -> List[Dict[str, Any]]:
    barrier = threading.Barrier(workers)

    def _submit(tx_obj: Dict[str, Any]) -> Dict[str, Any]:
        barrier.wait(timeout=5.0)
        return client.call_full("send_transaction", [tx_obj, "passthrough"])

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_submit, txs))


def _verify_destructive_churn(lifecycle_env: LifecycleEnv) -> None:
    client = lifecycle_env.client
    churn_txs = [
        lifecycle_env.make_fast_tx(c, fee=6_000) for c in lifecycle_env.take_fast(12)
    ]
    churn_hashes = [calc_tx_hash(t) for t in churn_txs]
    stop_flag = threading.Event()
    errors: List[str] = []

    def _safe_run(worker_fn: Callable[[], None]) -> None:
        try:
            worker_fn()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            errors.append(f"{type(exc).__name__}: {exc}")

    def _miner_loop() -> None:
        for idx in range(6):
            client.generate_block()
            if idx % 2 == 1:
                client.clear_tx_pool()
        stop_flag.set()

    def _writer_loop() -> None:
        for tx_item, tx_h in zip(churn_txs, churn_hashes):
            resp = client.call_full("send_transaction", [tx_item, "passthrough"])
            if "error" in resp and resp["error"]["code"] == -1:
                errors.append(f"Internal error on send_transaction: {resp}")
            rem_resp = client.call_full("remove_transaction", [tx_h])
            if "error" in rem_resp or not isinstance(rem_resp.get("result"), bool):
                errors.append(f"Invalid remove_transaction response: {rem_resp}")

    def _reader_loop() -> None:
        while not stop_flag.is_set():
            info = assert_tx_pool_info_schema(client.tx_pool_info())
            if int(info["pending"], 16) + int(info["proposed"], 16) == 0:
                assert (
                    info["total_tx_size"] == "0x0" and info["total_tx_cycles"] == "0x0"
                )
            assert client.tx_pool_ready() is True
            assert_raw_tx_pool_schema(client.get_raw_tx_pool(True), verbose=True)
            detail = assert_pool_tx_detail_schema(
                client.get_pool_tx_detail_info(churn_hashes[0])
            )
            entry_status = detail["entry_status"]
            rank = int(detail["rank_in_pending"], 16)
            pending_cnt = int(detail["pending_count"], 16)
            if entry_status in ("pending", "gap"):
                assert 1 <= rank <= pending_cnt, (
                    f"Inconsistent rank_in_pending={rank} vs pending_count={pending_cnt} "
                    f"for status={entry_status}: {detail}"
                )
            elif entry_status in ("proposed", "unknown"):
                assert (
                    rank == 0
                ), f"Expected rank_in_pending=0 for {entry_status}: {detail}"
            for method, params in (
                ("estimate_cycles", [churn_txs[0]]),
                ("test_tx_pool_accept", [churn_txs[0], "passthrough"]),
                ("get_fee_rate_statistics", []),
            ):
                resp = client.call_full(method, params)
                if "error" in resp and resp["error"]["code"] == -1:
                    errors.append(f"Internal error on {method}: {resp}")

    threads = [
        threading.Thread(target=_safe_run, args=(target,))
        for target in (_miner_loop, _writer_loop, _reader_loop, _reader_loop)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20.0)
        assert not thread.is_alive(), "Concurrency worker hung"
    assert not errors, f"Concurrency errors: {errors}"
    wait_tx_pool_synced(client, timeout=10.0)
    assert_pool_snapshot_consistent(client)


def _assert_conflict_race(
    client: Any, txs: Sequence[Dict[str, Any]], exact_one_winner: bool
) -> None:
    """Assert concurrent conflicting submissions yield expected winners and conflict codes."""
    conflict_codes = (-301, -1107, -1111, -1108)
    expected_hashes = {calc_tx_hash(tx) for tx in txs}
    responses = _run_concurrent_submits(client, txs, workers=len(txs))
    oks = [resp["result"] for resp in responses if "result" in resp]
    errs = [resp["error"]["code"] for resp in responses if "error" in resp]
    assert len(oks) + len(errs) == len(txs)
    assert all(tx_h in expected_hashes for tx_h in oks)
    assert all(code in conflict_codes for code in errs)
    if exact_one_winner:
        assert len(oks) == 1 and len(errs) == len(txs) - 1
    else:
        assert 1 <= len(oks) <= len(txs)
    assert int(client.tx_pool_info()["pending"], 16) == 1
    assert_pool_snapshot_consistent(client)
    client.clear_tx_pool()


# TEST-MAP: STX-ST-09
# TEST-MAP: STX-ST-10
# TEST-MAP: STX-ST-11
# TEST-MAP: TPQ-ST-07
# TEST-MAP: TPO-ST-08
@pytest.mark.l1_core
@pytest.mark.atomic_ids(
    "STX-ST-09",
    "STX-ST-10",
    "STX-ST-11",
    "TPQ-ST-07",
    "TPO-ST-08",
)
def test_l1_concurrent_submit_races_and_destructive_churn(
    lifecycle_env: LifecycleEnv,
):
    """Verify 16x dup race, 10x conflict race, 20x independent, and mining/clear churn."""
    client = lifecycle_env.client
    c_dup, c_eq, c_esc = lifecycle_env.take_fast(3)

    tx_same = lifecycle_env.make_fast_tx(c_dup, fee=5_000)
    res_dup = _run_concurrent_submits(client, [tx_same] * 16, workers=16)
    oks = [resp for resp in res_dup if "result" in resp]
    errs = [resp["error"]["code"] for resp in res_dup if "error" in resp]
    assert len(oks) == 1 and oks[0]["result"] == calc_tx_hash(tx_same)
    # Threads arriving after insertion hit -1107; threads racing past contains_key
    # concurrently before write-lock acquisition may hit -1111 (same-input RBF conflict).
    assert len(errs) == 15 and all(code in (-1107, -1111) for code in errs)
    assert int(client.tx_pool_info()["pending"], 16) == 1
    assert_pool_snapshot_consistent(client)
    client.clear_tx_pool()

    eq_txs = [
        lifecycle_env.make_fast_tx(c_eq, fee=5_000, data=f"0x{i:02x}")
        for i in range(10)
    ]
    _assert_conflict_race(client, eq_txs, exact_one_winner=True)

    esc_txs = [
        lifecycle_env.make_fast_tx(c_esc, fee=5_000 + i * 3_000, data=f"0x{i:02x}")
        for i in range(10)
    ]
    _assert_conflict_race(client, esc_txs, exact_one_winner=False)

    indep_txs = [
        lifecycle_env.make_fast_tx(cell, fee=5_000)
        for cell in lifecycle_env.take_fast(20)
    ]
    res_indep = _run_concurrent_submits(client, indep_txs, workers=20)
    assert all("result" in resp for resp in res_indep)
    assert int(client.tx_pool_info()["pending"], 16) == 20
    assert_pool_snapshot_consistent(client)
    client.clear_tx_pool()

    _verify_destructive_churn(lifecycle_env)
