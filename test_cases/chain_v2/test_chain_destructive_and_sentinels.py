# pylint: disable=too-many-lines
"""Domain 1 (FG-CHAIN-06 / 1.B.6) destructive ops, panic/hang & Freezer 6-in-1 suite.

Covers the exact 18 atomic test points assigned to `FG-CHAIN-06` (`1.B.6`) in
`docs/test-design/domains/chain.md`:
- `CBH-*` (6): `CBH-OUT-06`, `CBH-ST-06`, `CBH-ST-10`, `CBH-CFG-04`, `CBH-CFG-05`,
  `CBH-CFG-06`
- `CPD-*` (2): `CPD-ST-09`, `CPD-CFG-06`
- `CES-*` (3): `CES-ST-04`, `CES-ST-07`, `CES-CFG-10`
- `CMM-*` (7): `CMM-IN-24`, `CMM-OUT-19`, `CMM-OUT-20`, `CMM-OUT-21`, `CMM-ST-09`,
  `CMM-ST-10`, `CMM-CFG-11`

Layering & physical crash/hang isolation rules:
- L1 Core (12 points): run across physically isolated single/dual nodes (never sharing
  processes with `FG-CHAIN-01..05`). Panic/hang sentinels (`FIND-CH-06` `CMM-IN-24`,
  `FIND-CH-07` `CMM-ST-09`) own dedicated processes with bounded timeouts and guaranteed
  zero-leak teardown.
- L2 Full (6 points): all 6 Freezer points (`CBH-CFG-04..06`, `CPD-CFG-06`,
  `CES-CFG-10`, `CMM-CFG-11`) share a single isolated short-epoch Freezer node
  (`genesis_epoch_length=1`, custom `ancient`), waiting for ONLY ONE 60s physical
  Freezer tick via `wait_until` (zero bare `time.sleep()`), running all non-panic
  checks first and triggering the `FIND-CH-02` `CPD-CFG-06` panic as the final step.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil
import subprocess
import threading
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
import re
import uuid

import pytest
import requests

from framework.chain_asserter import (
    ChainAsserter,
    ChainReconcileOptions,
    assert_block_filter_schema,
    assert_block_view_schema,
    assert_block_with_cycles_schema,
    assert_blockchain_info_schema,
    assert_consensus_schema,
    assert_deployments_info_schema,
    assert_economic_state_schema,
    assert_epoch_view_schema,
    assert_header_view_schema,
    assert_live_cell_schema,
    assert_transaction_proof_schema,
    assert_tx_and_witness_proof_schema,
    assert_wire_h256,
    assert_wire_hex_uint,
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
    build_dao_deposit_tx,
    build_side_chain_block,
    build_transfer_tx,
    build_uncle_from_block,
    calc_extra_hash,
    calc_header_hash,
    calc_proposals_hash,
    calc_transactions_root,
    calc_tx_hash,
    connect_nodes,
    discover_dao_context,
    make_output_cell_input,
    mine_block_pure,
    mine_tx_to_state,
    pack_epoch_number_with_fraction,
    serialized_size_without_uncle_proposals,
    unpack_block,
    unpack_epoch_number_with_fraction,
    wait_tx_pool_synced,
    wait_until,
    write_custom_chain_spec,
)
from framework.light_fixture import (
    LightDevNode,
    LightNodeOptions,
    assert_jsonrpc_error,
    assert_jsonrpc_result,
    wait_rpc_ready,
)
from framework.rpc import RPCClient
from framework.test_node import CkbNode, CkbNodeConfigPath
from framework.util import get_project_root

UNKNOWN_H256 = "0x" + "5a" * 32
MAX_BLOCK_BYTES = 597_000
CUSTOM_ANCIENT_REL = "custom_ancient"


# ---------------------------------------------------------------------------
# Isolated Lifecycle Wrapper (Graceful Restart, SIGKILL, Custom `ancient`)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SentinelNodeSpec:  # pylint: disable=too-many-instance-attributes
    """Configuration bundle for isolated `ManagedSentinelNode` instances."""

    name: str
    premine_blocks: int = 5
    ckb_config_overrides: Optional[Dict[str, Any]] = None
    spec_overrides: Optional[Dict[str, Any]] = None
    ancient_rel_path: Optional[str] = None
    wait_indexer: bool = False
    ready_timeout: float = 25.0


class _PatchableLightNode(LightDevNode):
    """`LightDevNode` subclass supporting top-level `ancient` TOML injection."""

    def __init__(
        self,
        options: LightNodeOptions,
        ancient_rel_path: Optional[str] = None,
    ) -> None:
        self._ancient_rel_path = ancient_rel_path
        super().__init__(options=options)

    def _start_once(self) -> CkbNode:
        if not self._ancient_rel_path:
            return super()._start_once()
        assert self.node is not None
        self._assert_ports_available()
        os.makedirs(self.node.ckb_dir, exist_ok=False)
        self._owns_node_dir = True
        self.node.prepare(other_ckb_config=dict(self._overrides))
        _inject_ancient_setting(Path(self.node.ckb_toml_path), self._ancient_rel_path)
        return self._launch_prepared_process()

    def _launch_prepared_process(self) -> CkbNode:
        assert self.node is not None
        log_path = Path(self.node.ckb_dir) / "node.log"
        # pylint: disable=consider-using-with
        self._log_file = open(log_path, "wb")
        self._process = subprocess.Popen(
            ["./ckb", "run", "--indexer", "--skip-spec-check"],
            cwd=self.node.ckb_dir,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
        )
        self.node.ckb_pid = self._process.pid
        wait_rpc_ready(
            self.node,
            timeout=self.options.ready_timeout,
            process=self._process,
            expected_p2p_port=self.p2p_port,
        )
        if self.options.premine_blocks > 0:
            _mine_blocks_pure(self.node.getClient(), self.options.premine_blocks)
        return self.node


def _inject_ancient_setting(toml_path: Path, ancient_rel: str) -> None:
    """Insert top-level `ancient = "<rel>"` right after `data_dir` in `ckb.toml`."""
    content = toml_path.read_text(encoding="utf-8")
    anchor = 'data_dir = "data"'
    if anchor in content:
        updated = content.replace(
            anchor,
            f'{anchor}\nancient = "{ancient_rel}"',
            1,
        )
    else:
        updated = f'ancient = "{ancient_rel}"\n{content}'
    toml_path.write_text(updated, encoding="utf-8")


def _mine_blocks_pure(client: RPCClient, target_height: int) -> None:
    """Advance node to `target_height` via `mine_block_pure`."""
    while client.get_tip_block_number() < target_height:
        mine_block_pure(client)


class ManagedSentinelNode:
    """Process-isolated CKB node supporting graceful restart, SIGKILL, and log reads."""

    def __init__(self, managed: LightDevNode, node: CkbNode) -> None:
        self._managed = managed
        self.node = node

    @property
    def client(self) -> RPCClient:
        return self.node.getClient()

    @property
    def ckb_dir(self) -> Path:
        return Path(self.node.ckb_dir)

    @property
    def log_path(self) -> Path:
        return self.ckb_dir / "node.log"

    def read_log(self) -> str:
        if not self.log_path.is_file():
            return ""
        return self.log_path.read_text(encoding="utf-8", errors="ignore")

    def process_poll(self) -> Optional[int]:
        # pylint: disable=protected-access
        proc = self._managed._process
        return None if proc is None else proc.poll()

    def graceful_stop(self) -> None:
        """Stop via SIGTERM preserving `ckb_dir` and on-disk data."""
        self._managed.stop(save_logs=False, clean=False)

    def hard_kill(self) -> None:
        """Send SIGKILL immediately preserving `ckb_dir` and on-disk data."""
        # pylint: disable=protected-access
        proc = self._managed._process
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        self._managed.stop(save_logs=False, clean=False)

    def start_again(self, timeout: float = 25.0) -> CkbNode:
        """Restart CKB in the same `ckb_dir` with existing chain DB & ancient store."""
        # pylint: disable=protected-access
        assert self._managed._process is None, "Node process is already running"
        # pylint: disable=consider-using-with
        log_handle = open(self.log_path, "ab")
        proc = subprocess.Popen(
            ["./ckb", "run", "--indexer", "--skip-spec-check"],
            cwd=str(self.ckb_dir),
            stdout=log_handle,
            stderr=subprocess.STDOUT,
        )
        self._managed._log_file = log_handle
        self._managed._process = proc
        self.node.ckb_pid = proc.pid
        wait_rpc_ready(
            self.node,
            timeout=timeout,
            process=proc,
            expected_p2p_port=self._managed.p2p_port,
        )
        return self.node

    def graceful_restart(self, timeout: float = 25.0) -> CkbNode:
        """Stop gracefully via SIGTERM and restart in the same directory."""
        self.graceful_stop()
        return self.start_again(timeout=timeout)

    def kill_and_restart(self, timeout: float = 25.0) -> CkbNode:
        """Hard-kill via SIGKILL and restart in the same directory."""
        self.hard_kill()
        return self.start_again(timeout=timeout)

    def cleanup(self, save_logs: bool = False) -> None:
        """Force-stop process and remove owned temporary directory."""
        self._managed.stop(save_logs=save_logs, clean=True)


def _build_spec_config_path(
    stack: ExitStack,
    spec_overrides: Optional[Dict[str, Any]],
) -> CkbNodeConfigPath:
    base = CkbNodeConfigPath.CURRENT_TEST
    if not spec_overrides:
        return base
    root = Path(get_project_root())
    rel_dir = Path("tmp") / "light_dev_specs" / f"spec_{uuid.uuid4().hex[:10]}"
    abs_dir = root / rel_dir
    dest_file = abs_dir / "dev.toml"
    stack.callback(shutil.rmtree, abs_dir, True)
    write_custom_chain_spec(root / base.ckb_spec_path, spec_overrides, dest_file)
    return CkbNodeConfigPath(
        base.ckb_config_path,
        base.ckb_miner_config_path,
        str(rel_dir / "dev.toml"),
        base.ckb_bin_path,
    )


@contextmanager
def _managed_sentinel_node(
    spec: SentinelNodeSpec,
) -> Iterator[ManagedSentinelNode]:
    """Spawn a physically isolated `ManagedSentinelNode` with guaranteed cleanup."""
    with ExitStack() as stack:
        cfg_path = _build_spec_config_path(stack, spec.spec_overrides)
        options = LightNodeOptions(
            name=spec.name,
            premine_blocks=spec.premine_blocks,
            ckb_config_overrides=spec.ckb_config_overrides,
            wait_indexer=spec.wait_indexer,
            ready_timeout=spec.ready_timeout,
            config_path=cfg_path,
        )
        managed = _PatchableLightNode(options, ancient_rel_path=spec.ancient_rel_path)
        node = managed.start(keep_logs_on_error=True)
        wrapper = ManagedSentinelNode(managed, node)
        failed = False
        try:
            yield wrapper
        except BaseException:
            failed = True
            raise
        finally:
            wrapper.cleanup(save_logs=failed)


def _wait_block_filter_tip(client: RPCClient, timeout: float = 15.0) -> None:
    """Wait until `get_block_filter(tip)` is populated for the current canonical tip."""

    def _ready() -> bool:
        tip_hash = client.get_tip_header()["hash"]
        return client.get_block_filter(tip_hash) is not None

    wait_until(_ready, timeout=timeout, interval=0.05, desc="block filter tip catchup")


def _seed_wallet_cells(
    client: RPCClient,
    dev_ctx: DevGenesisContext,
    split_count: int = 8,
) -> Tuple[str, Dict[str, Any], Tuple[InputCell, ...]]:
    """Split genesis account-1 cell into reusable live UTXOs and commit on-chain."""
    lock = dev_ctx.account1_cell.lock
    chunk_cap = 500_000 * SHANNON_PER_CKB
    fee = 10_000
    change_cap = dev_ctx.account1_cell.capacity - split_count * chunk_cap - fee
    outputs = [OutputSpec(chunk_cap, lock) for _ in range(split_count)]
    outputs.append(OutputSpec(change_cap, lock))
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            fee=fee,
            outputs=outputs,
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx_hash = client.send_transaction(split_tx, "passthrough")
    assert tx_hash == calc_tx_hash(split_tx)
    tx_resp = mine_tx_to_state(client, tx_hash, "committed")
    cells = tuple(make_output_cell_input(split_tx, idx) for idx in range(split_count))
    return tx_hash, tx_resp, cells


def _make_simple_transfer(
    dev_ctx: DevGenesisContext,
    cell: InputCell,
    fee: int = 5_000,
) -> Dict[str, Any]:
    """Build a valid signed self-transfer spending `cell`."""
    return build_transfer_tx(
        TxBuildParams(
            inputs=[cell],
            fee=fee,
            outputs=[OutputSpec(cell.capacity - fee, cell.lock)],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )


def _derive_child_block(
    parent_block: Dict[str, Any],
    nonce: str,
) -> Dict[str, Any]:
    """Construct a valid-header child block building directly on `parent_block`."""
    parent_hash = calc_header_hash(parent_block["header"])
    child = deepcopy(parent_block)
    ep_num, ep_idx, ep_len = unpack_epoch_number_with_fraction(
        int(parent_block["header"]["epoch"], 16)
    )
    next_idx = ep_idx + 1
    next_ep_num = ep_num
    if next_idx >= ep_len:
        next_ep_num += 1
        next_idx = 0
    child["header"]["epoch"] = hex(
        pack_epoch_number_with_fraction(next_ep_num, next_idx, ep_len)
    )
    child["header"]["number"] = hex(int(parent_block["header"]["number"], 16) + 1)
    child["header"]["parent_hash"] = parent_hash
    child["header"]["timestamp"] = hex(int(parent_block["header"]["timestamp"], 16) + 1)
    child["header"]["nonce"] = nonce
    child["uncles"] = []
    child["proposals"] = []
    cellbase = deepcopy(parent_block["transactions"][0])
    cellbase["inputs"][0]["since"] = child["header"]["number"]
    child["transactions"] = [cellbase]
    child["header"]["transactions_root"] = calc_transactions_root(child["transactions"])
    child["header"]["proposals_hash"] = calc_proposals_hash(child["proposals"])
    child["header"]["extra_hash"] = calc_extra_hash(
        child["uncles"], child.get("extension")
    )
    return child


def _wrap_tx_for_template(tx_obj: Dict[str, Any]) -> Dict[str, Any]:
    """Wrap a raw transaction dict into a `TransactionTemplate` entry."""
    return {
        "hash": calc_tx_hash(tx_obj),
        "required": False,
        "cycles": "0x0",
        "depends": None,
        "data": deepcopy(tx_obj),
    }


def _build_oversized_block(
    template: Dict[str, Any],
    base_tx: Dict[str, Any],
    nonce: str,
) -> Dict[str, Any]:
    """Construct a block exceeding `MAX_BLOCK_BYTES` (597,000 B) yet < 2 MiB JSON."""
    big_tx = deepcopy(base_tx)
    # 598,000 raw bytes => ~1.20 MB JSON payload (< 2 MiB HTTP limit) and > 597,000 B block.
    big_tx["outputs_data"] = ["0x" + ("ab" * 598_000)]
    big_tx["outputs"] = [dict(big_tx["outputs"][0])]
    blk = build_block_from_template_pure(
        template,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_transactions=(big_tx,),
            nonce=nonce,
        ),
    )
    assert serialized_size_without_uncle_proposals(blk) > MAX_BLOCK_BYTES
    return blk


def _assert_cycles_null_across_views(
    client: RPCClient,
    block_hash: str,
    block_num_hex: str,
) -> None:
    """Assert `CBH-OUT-06`: exact 2-key `{block, cycles: None}` for v0 & v2 views."""
    for method, key in (
        ("get_block", block_hash),
        ("get_block_by_number", block_num_hex),
    ):
        for verbosity in ("0x2", "0x0"):
            resp = assert_jsonrpc_result(
                client.call_full(method, [key, verbosity, True])
            )
            assert_block_with_cycles_schema(resp)
            assert set(resp.keys()) == {"block", "cycles"}
            assert resp["cycles"] is None, (
                f"{method}({key}, {verbosity}, with_cycles=True) expected cycles=None, "
                f"got {resp['cycles']!r}"
            )


def _build_noverify_fault_blocks(
    tpl: Dict[str, Any],
    dev_ctx: DevGenesisContext,
    wallet_cell: InputCell,
) -> List[Tuple[str, Dict[str, Any]]]:
    """Build all 6 single-fault blocks skipped by `Switch::DISABLE_ALL` (`CMM-OUT-19`)."""
    bad_dao_blk = build_block_from_template_pure(
        tpl,
        PureBlockBuildOptions(dao="0x" + "de" * 32, nonce="0x1001"),
    )

    bad_cb_blk = build_block_from_template_pure(
        tpl,
        PureBlockBuildOptions(nonce="0x1002"),
    )
    bad_cb_blk["transactions"][0]["outputs"] = [
        {
            "capacity": hex(10**18),
            "lock": dict(dev_ctx.account1_cell.lock),
            "type": None,
        }
    ]
    bad_cb_blk["transactions"][0]["outputs_data"] = ["0x"]
    bad_cb_blk["header"]["transactions_root"] = calc_transactions_root(
        bad_cb_blk["transactions"]
    )

    unproposed_tx = _make_simple_transfer(dev_ctx, wallet_cell, fee=5_000)
    unproposed_blk = build_block_from_template_pure(
        tpl,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_transactions=(unproposed_tx,),
            nonce="0x1003",
        ),
    )

    bad_sig_tx = deepcopy(unproposed_tx)
    bad_sig_tx["witnesses"] = ["0x" + "00" * 85]
    bad_sig_blk = build_block_from_template_pure(
        tpl,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_transactions=(bad_sig_tx,),
            nonce="0x1004",
        ),
    )

    zero_ts_blk = build_block_from_template_pure(
        tpl,
        PureBlockBuildOptions(timestamp_ms=0, nonce="0x1005"),
    )

    oversized_blk = _build_oversized_block(tpl, unproposed_tx, nonce="0x1006")
    return [
        ("invalid_dao", bad_dao_blk),
        ("invalid_cellbase_reward", bad_cb_blk),
        ("unproposed_tx", unproposed_blk),
        ("failing_script_sig", bad_sig_blk),
        ("zero_timestamp", zero_ts_blk),
        ("oversized_gt_597kb", oversized_blk),
    ]


def _build_three_uncles(
    client: RPCClient, nonce_base: int
) -> Tuple[Dict[str, Any], ...]:
    """Build 3 valid distinct side-chain uncle candidate blocks at height 3."""
    height2_hash = client.get_block_hash("0x2")
    return tuple(
        build_side_chain_block(
            client, height2_hash, SideChainBlockOptions(nonce=hex(nonce_base + idx))
        )
        for idx in range(3)
    )


def _build_uncles_body_violation_cases(
    client: RPCClient,
    tpl: Dict[str, Any],
) -> List[Tuple[str, Dict[str, Any]]]:
    """Construct the 3 `UnclesBodyVerifier` violation blocks for `CMM-OUT-20`."""
    uncle_1, uncle_2, uncle_3 = _build_three_uncles(client, 0x2101)
    blk_three = build_block_from_template_pure(
        tpl,
        PureBlockBuildOptions(
            extra_uncles=(uncle_1, uncle_2, uncle_3),
            nonce="0x2201",
        ),
    )

    bad_uncle = build_uncle_from_block(uncle_1)
    bad_uncle["header"]["proposals_hash"] = "0x" + "ab" * 32
    blk_bad_prop = build_block_from_template_pure(
        tpl, PureBlockBuildOptions(nonce="0x2202")
    )
    blk_bad_prop["uncles"] = [bad_uncle]
    blk_bad_prop["header"]["extra_hash"] = calc_extra_hash(
        blk_bad_prop["uncles"], blk_bad_prop["extension"]
    )

    dup_uncle = build_uncle_from_block(uncle_1)
    dup_uncle["proposals"] = ["0x" + "11" * 10, "0x" + "11" * 10]
    dup_uncle["header"]["proposals_hash"] = calc_proposals_hash(dup_uncle["proposals"])
    blk_dup_prop = build_block_from_template_pure(
        tpl, PureBlockBuildOptions(nonce="0x2203")
    )
    blk_dup_prop["uncles"] = [dup_uncle]
    blk_dup_prop["header"]["extra_hash"] = calc_extra_hash(
        blk_dup_prop["uncles"], blk_dup_prop["extension"]
    )
    return [
        ("three_uncles", blk_three),
        ("tampered_uncle_proposals_hash", blk_bad_prop),
        ("duplicate_uncle_proposals", blk_dup_prop),
    ]


# ---------------------------------------------------------------------------
# 1. Node-A (L1): `process_block_without_verify` — CBH-OUT-06, CMM-OUT-19..21, CMM-ST-09
# ---------------------------------------------------------------------------


def _run_noverify_fault_matrix(
    client: RPCClient,
    base_tpl: Dict[str, Any],
    dev_ctx: DevGenesisContext,
    wallet_cell: InputCell,
) -> None:
    """Submit all 6 single-fault blocks, assert `cycles=None`, and reset via truncate."""
    clean_tip_hash = client.get_tip_header()["hash"]
    for fault_name, fault_blk in _build_noverify_fault_blocks(
        base_tpl, dev_ctx, wallet_cell
    ):
        expected_hash = calc_header_hash(fault_blk["header"])
        resp = client.call_full("process_block_without_verify", [fault_blk, False])
        actual_hash = assert_jsonrpc_result(resp)
        assert actual_hash == expected_hash, (
            f"DISABLE_ALL failed to accept {fault_name}: "
            f"actual={actual_hash!r}, expected={expected_hash!r}"
        )
        assert client.get_tip_header()["hash"] == expected_hash
        _assert_cycles_null_across_views(
            client, expected_hash, fault_blk["header"]["number"]
        )
        assert_jsonrpc_result(client.call_full("truncate", [clean_tip_hash]))
        assert client.get_tip_header()["hash"] == clean_tip_hash


# TEST-MAP: CBH-OUT-06
# TEST-MAP: CMM-OUT-19
@pytest.mark.l1_core
@pytest.mark.domain_chain
@pytest.mark.atomic_ids("CBH-OUT-06", "CMM-OUT-19")
@pytest.mark.known_ckb_bug("FIND-CH-07")
def test_noverify_disable_all_skip_matrix_and_null_cycles() -> None:
    """`process_block_without_verify` skips all 6 consensus faults & writes `cycles=None`.

    Source: `chain/src/verify.rs:723` (`Switch::DISABLE_ALL` sets `BlockExt.cycles = None`),
    `rpc/src/module/test.rs:606-630`.
    Locked sentinel (`FIND-CH-07`): `process_block_without_verify` accepts JSON `Block`
    (despite docs claiming binary), bypasses DAO/cellbase/proposal/script/timestamp/597KB
    verifiers, leaves `BlockExt.cycles = None` on canonical blocks, and is safely skipped
    by `get_fee_rate_statistics("0x1")`.
    """
    spec = SentinelNodeSpec(name="fg06_nv_skip", premine_blocks=15)
    with _managed_sentinel_node(spec) as sentinel:
        client = sentinel.client
        dao_ctx = discover_dao_context(client)
        _, _, wallet_cells = _seed_wallet_cells(client, dao_ctx.dev_ctx, split_count=2)
        base_tpl = client.get_block_template()
        _run_noverify_fault_matrix(client, base_tpl, dao_ctx.dev_ctx, wallet_cells[0])

        valid_nv_blk = build_block_from_template_pure(
            base_tpl, PureBlockBuildOptions(nonce="0x1099")
        )
        nv_hash = assert_jsonrpc_result(
            client.call_full("process_block_without_verify", [valid_nv_blk, False])
        )
        assert nv_hash == calc_header_hash(valid_nv_blk["header"])
        _assert_cycles_null_across_views(
            client, nv_hash, valid_nv_blk["header"]["number"]
        )
        ChainAsserter(client).assert_inv_chain_02_cycles_and_dao(
            nv_hash, expect_no_verify=True
        )
        fee_stats = assert_jsonrpc_result(
            client.call_full("get_fee_rate_statistics", ["0x1"])
        )
        assert fee_stats is None


# TEST-MAP: CMM-OUT-20
@pytest.mark.l1_core
@pytest.mark.domain_chain
@pytest.mark.atomic_ids("CMM-OUT-20")
@pytest.mark.known_ckb_bug("FIND-CH-07")
def test_noverify_retained_verifiers_return_null() -> None:
    """`process_block_without_verify` retains number<1, UnclesBody & BLOCK_INVALID checks.

    Source: `chain/src/chain_service.rs:105-139`, `rpc/src/module/test.rs:612-626`.
    Even under `Switch::DISABLE_ALL`, forged genesis (`number=0`), `UnclesBodyVerifier`
    violations (3 uncles, tampered uncle `proposals_hash`, duplicate uncle proposals),
    and children of a `BLOCK_INVALID` parent all return JSON `null` (never a JSON-RPC
    `error` object) while leaving canonical tip unchanged.
    """
    spec = SentinelNodeSpec(name="fg06_nv_retained", premine_blocks=5)
    with _managed_sentinel_node(spec) as sentinel:
        client = sentinel.client
        tip_before = client.get_tip_header()["hash"]
        tpl = client.get_block_template()

        # (a) Forged number == 0 block returns null (note: dev genesis JSON is > 2 MiB).
        forged_gen = build_block_from_template_pure(
            tpl, PureBlockBuildOptions(nonce="0x2001")
        )
        forged_gen["header"]["number"] = "0x0"
        forged_gen["header"]["parent_hash"] = ZERO_H256
        forged_gen["header"]["epoch"] = "0x0"
        assert (
            assert_jsonrpc_result(
                client.call_full("process_block_without_verify", [forged_gen, False])
            )
            is None
        )
        assert client.get_tip_header()["hash"] == tip_before

        # (b) UnclesBodyVerifier violations: 3 uncles, tampered proposals_hash, dup proposals.
        for label, bad_blk in _build_uncles_body_violation_cases(client, tpl):
            resp = client.call_full("process_block_without_verify", [bad_blk, False])
            assert (
                "error" not in resp
            ), f"{label} returned error instead of null: {resp}"
            assert assert_jsonrpc_result(resp) is None, f"{label} expected null"
            assert client.get_tip_header()["hash"] == tip_before

        # (c) Parent previously marked BLOCK_INVALID via submit_block rejection.
        bad_parent = build_block_from_template_pure(
            tpl, PureBlockBuildOptions(dao="0x" + "ff" * 32, nonce="0x2301")
        )
        submit_err = client.call_full("submit_block", [tpl["work_id"], bad_parent])
        assert_jsonrpc_error(submit_err, -3, "InvalidDAO")

        child_of_invalid = _derive_child_block(bad_parent, nonce="0x2302")
        inv_resp = client.call_full(
            "process_block_without_verify", [child_of_invalid, False]
        )
        assert "error" not in inv_resp
        assert assert_jsonrpc_result(inv_resp) is None
        assert client.get_tip_header()["hash"] == tip_before


def _assert_noverify_valid_broadcast_pair(
    node_a: ManagedSentinelNode,
    node_b: ManagedSentinelNode,
) -> str:
    """Verify valid `broadcast=False` stays local and `broadcast=True` syncs peer B."""
    client_a, client_b = node_a.client, node_b.client
    synced_height = client_a.get_tip_block_number()

    log_offset = len(node_b.read_log())
    blk_local = build_block_from_template_pure(
        client_a.get_block_template(), PureBlockBuildOptions(nonce="0x3001")
    )
    hash_local = assert_jsonrpc_result(
        client_a.call_full("process_block_without_verify", [blk_local, False])
    )
    assert client_a.get_tip_header()["hash"] == hash_local
    assert client_a.get_tip_block_number() == synced_height + 1
    assert client_b.get_tip_block_number() == synced_height
    assert "received msg CompactBlock" not in node_b.read_log()[log_offset:]

    wait_tx_pool_synced(client_a, timeout=10.0)
    blk_relay = build_block_from_template_pure(
        client_a.get_block_template(), PureBlockBuildOptions(nonce="0x3002")
    )
    hash_relay = assert_jsonrpc_result(
        client_a.call_full("process_block_without_verify", [blk_relay, True])
    )
    assert client_a.get_tip_header()["hash"] == hash_relay
    wait_until(
        lambda: client_b.get_tip_header()["hash"] == hash_relay,
        timeout=10.0,
        interval=0.05,
        desc="peer B syncs valid broadcast=True block",
    )
    return hash_relay


# TEST-MAP: CMM-OUT-21
@pytest.mark.l1_core
@pytest.mark.domain_chain
@pytest.mark.atomic_ids("CMM-OUT-21")
@pytest.mark.known_ckb_bug("FIND-CH-07")
def test_noverify_broadcast_switch_and_fail_still_broadcasts_trap() -> None:
    """`process_block_without_verify` `broadcast` switch & fail-yet-broadcasts trap.

    Source: `rpc/src/module/test.rs:612-626` broadcasts `CompactBlock` unconditionally
    BEFORE checking `ret.is_ok()`.
    Locked sentinel (`FIND-CH-07`):
    (a) Valid block with `broadcast=False` advances A without relaying `CompactBlock`;
    (b) Valid block with `broadcast=True` advances A and syncs B;
    (d) 3-uncle failing block with `broadcast=True` returns `null` on A yet STILL
        broadcasts malformed `CompactBlock` to B, causing B to ban A (300s);
    (c) `InvalidDAO` block with `broadcast=True` advances A while B rejects it.
    Flip on upstream fix: in (d), B should receive zero malformed `CompactBlock` and
    `get_banned_addresses()` on B should stay empty.
    """
    spec_a = SentinelNodeSpec(name="fg06_bcast_a", premine_blocks=5)
    spec_b = SentinelNodeSpec(
        name="fg06_bcast_b",
        premine_blocks=0,
        ckb_config_overrides={
            "ckb_logger_filter": "ckb_relay=debug,ckb_sync=debug,info"
        },
    )
    with _managed_sentinel_node(spec_a) as node_a, _managed_sentinel_node(
        spec_b
    ) as node_b:
        connect_nodes(node_a.node, node_b.node, wait_sync=True, timeout=15.0)
        client_a, client_b = node_a.client, node_b.client
        synced_hash = _assert_noverify_valid_broadcast_pair(node_a, node_b)

        # (d) FIND-CH-07 trap: 3-uncle failing block + broadcast=True returns null on A
        # yet STILL broadcasts malformed CompactBlock -> peer B bans A!
        uncles = _build_three_uncles(client_a, 0x3101)
        blk_3u = build_block_from_template_pure(
            client_a.get_block_template(),
            PureBlockBuildOptions(extra_uncles=uncles, nonce="0x3104"),
        )
        resp_3u = client_a.call_full("process_block_without_verify", [blk_3u, True])
        assert "error" not in resp_3u
        assert assert_jsonrpc_result(resp_3u) is None
        assert client_a.get_tip_header()["hash"] == synced_hash

        wait_until(
            lambda: len(client_b.get_banned_addresses()) > 0,
            timeout=10.0,
            interval=0.05,
            desc="peer B bans A upon receiving failed 3-uncle CompactBlock",
        )
        bans = client_b.get_banned_addresses()
        assert any(
            "uncles count" in str(entry.get("ban_reason", "")).lower()
            or "malformed" in str(entry.get("ban_reason", "")).lower()
            for entry in bans
        ), f"Unexpected ban reason on peer B: {bans!r}"

        client_b.clear_banned_addresses()
        client_a.clear_banned_addresses()
        connect_nodes(node_a.node, node_b.node, wait_sync=True, timeout=15.0)

        # (c) InvalidDAO block with broadcast=True: A accepts & broadcasts, B rejects!
        log_offset = len(node_b.read_log())
        blk_bad_dao = build_block_from_template_pure(
            client_a.get_block_template(),
            PureBlockBuildOptions(dao="0x" + "ee" * 32, nonce="0x3201"),
        )
        hash_bad_dao = assert_jsonrpc_result(
            client_a.call_full("process_block_without_verify", [blk_bad_dao, True])
        )
        assert client_a.get_tip_header()["hash"] == hash_bad_dao
        wait_until(
            lambda: (
                "invaliddao" in node_b.read_log()[log_offset:].lower()
                or len(client_b.get_banned_addresses()) > 0
            ),
            timeout=10.0,
            interval=0.05,
            desc="peer B receives and rejects broadcast InvalidDAO block",
        )
        assert client_b.get_tip_header()["hash"] == synced_hash


# TEST-MAP: CMM-ST-09
@pytest.mark.l1_core
@pytest.mark.domain_chain
@pytest.mark.atomic_ids("CMM-ST-09")
@pytest.mark.known_ckb_bug("FIND-CH-07")
def test_noverify_orphan_block_hang_and_parent_wakeup() -> None:
    """`process_block_without_verify` orphan hangs RPC until parent arrives via P2P.

    Source: `chain/src/chain_controller.rs:104`, `chain/src/orphan_broker.rs:122-125`,
    `rpc/src/module/test.rs:612-626`.
    Locked sentinel (`FIND-CH-07`): sending orphan `B2` (missing parent `B1`) blocks the
    `process_block_without_verify` call indefinitely because `verify_callback` is never
    invoked for orphans. Delivering `B1` via connected peer B triggers `orphan_broker`
    `search_orphan_leaders`, deterministically waking `B2`, unblocking the worker thread
    with `Some(B2.hash)`, and advancing Node A's tip to `B2`.
    """
    spec_a = SentinelNodeSpec(
        name="fg06_orphan_a",
        premine_blocks=4,
        ckb_config_overrides={"ckb_logger_filter": "ckb_chain=trace,info"},
    )
    spec_b = SentinelNodeSpec(name="fg06_orphan_b", premine_blocks=0)
    with _managed_sentinel_node(spec_a) as node_a, _managed_sentinel_node(
        spec_b
    ) as node_b:
        connect_nodes(node_a.node, node_b.node, wait_sync=True, timeout=15.0)
        client_a, client_b = node_a.client, node_b.client

        blk_b1 = build_block_from_template_pure(
            client_a.get_block_template(), PureBlockBuildOptions(nonce="0x4001")
        )
        b1_hash = calc_header_hash(blk_b1["header"])
        blk_b2 = _derive_child_block(blk_b1, nonce="0x4002")
        b2_hash = calc_header_hash(blk_b2["header"])

        worker_result: Dict[str, Any] = {}

        def _call_orphan() -> None:
            try:
                worker_result["resp"] = client_a.call_full(
                    "process_block_without_verify",
                    [blk_b2, False],
                    timeout=15.0,
                )
            except Exception as exc:  # pylint: disable=broad-exception-caught
                worker_result["exc"] = exc

        worker = threading.Thread(target=_call_orphan, daemon=True)
        worker.start()
        try:
            wait_until(
                lambda: f"orphan leader: byte32({b1_hash})"
                in node_a.read_log().lower(),
                timeout=8.0,
                interval=0.05,
                desc="Node A records B2 in orphan pool",
            )
            assert worker.is_alive(), "Orphan process_block_without_verify exited early"
            assert not worker_result, f"Unexpected early return: {worker_result!r}"

            submitted_b1 = assert_jsonrpc_result(
                client_b.call_full("submit_block", ["0x0", blk_b1], timeout=10.0)
            )
            assert submitted_b1 == b1_hash

            worker.join(timeout=12.0)
            assert not worker.is_alive(), "Worker remained hung after parent B1 arrived"
            assert (
                "exc" not in worker_result
            ), f"Worker failed: {worker_result['exc']!r}"
            assert assert_jsonrpc_result(worker_result["resp"]) == b2_hash

            wait_until(
                lambda: client_a.get_tip_header()["hash"] == b2_hash,
                timeout=10.0,
                interval=0.05,
                desc="Node A tip advances to woken orphan B2",
            )
            assert int(client_a.sync_state()["orphan_blocks_count"], 16) == 0
        finally:
            if worker.is_alive():
                node_a.hard_kill()
                worker.join(timeout=5.0)


# ---------------------------------------------------------------------------
# 2. Node-B (L1): `calculate_dao_field` Panic Sentinel — CMM-IN-24 (FIND-CH-06)
# ---------------------------------------------------------------------------


def _build_invalid_dao_templates(
    base_tpl: Dict[str, Any],
    dev_ctx: DevGenesisContext,
    wallet_cell: InputCell,
) -> List[Tuple[str, Dict[str, Any]]]:
    """Build 3 `-32602` invalid templates (unknown input, double-spend, bad header_dep)."""
    unknown_cell = InputCell(
        tx_hash=UNKNOWN_H256,
        index=0,
        capacity=wallet_cell.capacity,
        lock=wallet_cell.lock,
    )
    tx_unknown_in = _make_simple_transfer(dev_ctx, unknown_cell, fee=5_000)
    tx_ds_1 = _make_simple_transfer(dev_ctx, wallet_cell, fee=5_000)
    tx_ds_2 = _make_simple_transfer(dev_ctx, wallet_cell, fee=6_000)
    tx_bad_hdep = build_transfer_tx(
        TxBuildParams(
            inputs=[wallet_cell],
            fee=5_000,
            outputs=[OutputSpec(wallet_cell.capacity - 5_000, wallet_cell.lock)],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            header_deps=[UNKNOWN_H256],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    cases: List[Tuple[str, Dict[str, Any]]] = []
    for label, tx_list in (
        ("unknown_input_cell", [tx_unknown_in]),
        ("intra_block_double_spend", [tx_ds_1, tx_ds_2]),
        ("unknown_header_dep", [tx_bad_hdep]),
    ):
        tpl_copy = deepcopy(base_tpl)
        tpl_copy["transactions"] = [_wrap_tx_for_template(t) for t in tx_list]
        cases.append((label, tpl_copy))
    return cases


def _assert_dao_expect_panic(
    sentinel: ManagedSentinelNode,
    method: str,
    panic_tpl: Dict[str, Any],
) -> None:
    """Assert `FIND-CH-06` `.expect()` task panic leaves node alive for health probe."""
    client = sentinel.client
    log_offset = len(sentinel.read_log())
    panicked_transport = False
    try:
        raw_resp = client.call_raw(
            {"id": 1, "jsonrpc": "2.0", "method": method, "params": [panic_tpl]},
            timeout=5.0,
        )
        assert raw_resp.status_code >= 500, (
            f"{method} expected transport panic/5xx for FIND-CH-06, "
            f"got HTTP {raw_resp.status_code}: {raw_resp.text[:200]}"
        )
        panicked_transport = True
    except requests.exceptions.RequestException:
        panicked_transport = True
    assert panicked_transport
    wait_until(
        lambda: (
            "panicked at" in sentinel.read_log()[log_offset:].lower()
            and "parent header should be stored"
            in sentinel.read_log()[log_offset:].lower()
        ),
        timeout=5.0,
        interval=0.05,
        desc=f"{method} panic logged",
    )
    assert sentinel.process_poll() is None
    tip_probe = assert_jsonrpc_result(
        client.call_full("get_tip_block_number", [], timeout=5.0)
    )
    assert int(tip_probe, 16) == int(client.get_tip_header()["number"], 16)


# TEST-MAP: CMM-IN-24
@pytest.mark.l1_core
@pytest.mark.domain_chain
@pytest.mark.atomic_ids("CMM-IN-24")
@pytest.mark.known_ckb_bug("FIND-CH-06")
def test_calculate_dao_field_invalid_params_vs_expect_panic() -> None:
    """`calculate_dao_field` & `generate_block_with_template` `-32602` vs `.expect()` panic.

    Source: `rpc/src/module/test.rs:722-724,750-760`.
    (a) Unknown input cell, intra-block double-spend, and unknown `header_dep` all return
        graceful JSON-RPC `-32602` (`InvalidParams`) on both RPCs.
    (b) Locked sentinel (`FIND-CH-06`): missing `parent_hash` hits
        `.expect("parent header should be stored")` at `test.rs:724`, panicking the RPC
        tokio task (connection closed without response / non-JSON-RPC 500) while leaving
        the isolated CKB process alive and healthy for subsequent RPCs.
    Flip on upstream fix: missing `parent_hash` should return JSON-RPC `-32602` cleanly
    with zero panic backtrace in `node.log`.
    """
    spec = SentinelNodeSpec(name="fg06_dao_panic", premine_blocks=15)
    with _managed_sentinel_node(spec) as sentinel:
        client = sentinel.client
        dao_ctx = discover_dao_context(client)
        _, _, wallet_cells = _seed_wallet_cells(client, dao_ctx.dev_ctx, split_count=2)
        base_tpl = client.get_block_template()
        tip_before = client.get_tip_header()["hash"]

        for label, bad_tpl in _build_invalid_dao_templates(
            base_tpl, dao_ctx.dev_ctx, wallet_cells[0]
        ):
            for method in ("calculate_dao_field", "generate_block_with_template"):
                resp = client.call_full(method, [bad_tpl])
                assert_jsonrpc_error(resp, -32602)
                assert client.get_tip_header()["hash"] == tip_before, label

        panic_tpl = deepcopy(base_tpl)
        panic_tpl["parent_hash"] = UNKNOWN_H256
        for method in ("calculate_dao_field", "generate_block_with_template"):
            _assert_dao_expect_panic(sentinel, method, panic_tpl)


# ---------------------------------------------------------------------------
# 3. Node-C (L1): SIGKILL Recovery & High-Concurrency Races —
#    CBH-ST-06, CES-ST-04, CBH-ST-10, CPD-ST-09, CES-ST-07, CMM-ST-10
# ---------------------------------------------------------------------------


def _sample_all_ces_rpcs(client: RPCClient) -> Dict[str, Any]:
    """Capture all 6 CES RPC responses for byte-for-byte restart persistence checks."""
    tip_hdr = assert_header_view_schema(client.get_tip_header("0x1"))
    genesis_hash = assert_wire_h256(client.get_block_hash("0x0"), "genesis_hash")
    cur_epoch = assert_epoch_view_schema(client.get_current_epoch())
    cur_ep_num = int(cur_epoch["number"], 16)
    epochs = [
        assert_epoch_view_schema(client.get_epoch_by_number(hex(ep)))
        for ep in range(cur_ep_num + 1)
    ]
    bc_info = assert_blockchain_info_schema(client.get_blockchain_info())
    bc_stable = {k: v for k, v in bc_info.items() if k != "is_initial_block_download"}
    return {
        "current_epoch": cur_epoch,
        "epochs": epochs,
        "consensus": assert_consensus_schema(client.get_consensus()),
        "median_genesis": client.get_block_median_time(genesis_hash),
        "median_tip": client.get_block_median_time(tip_hdr["hash"]),
        "deployments_info": assert_deployments_info_schema(
            client.get_deployments_info()
        ),
        "blockchain_info_stable": bc_stable,
        "ibd": bc_info["is_initial_block_download"],
    }


def _sigkill_during_active_mining_and_reads(sentinel: ManagedSentinelNode) -> None:
    """Deliver SIGKILL while background mining and concurrent Chain reads are active."""
    client = sentinel.client
    mining_active = threading.Event()
    reading_active = threading.Event()
    stop_flag = threading.Event()

    def _mine_worker() -> None:
        mined = 0
        while not stop_flag.is_set():
            try:
                client.call(
                    "generate_block", [], try_count=1, timeout=1.0, verbose=False
                )
                mined += 1
                if mined >= 2:
                    mining_active.set()
            except Exception:  # pylint: disable=broad-exception-caught
                return

    def _read_worker() -> None:
        reads = 0
        while not stop_flag.is_set():
            try:
                client.call_full("get_tip_header", ["0x1"], timeout=1.0)
                client.call_full("get_blockchain_info", [], timeout=1.0)
                reads += 1
                if reads >= 3:
                    reading_active.set()
            except Exception:  # pylint: disable=broad-exception-caught
                return

    miner_t = threading.Thread(target=_mine_worker, daemon=True)
    reader_t = threading.Thread(target=_read_worker, daemon=True)
    miner_t.start()
    reader_t.start()
    try:
        assert mining_active.wait(timeout=10.0), "Background mining failed to start"
        assert reading_active.wait(timeout=10.0), "Background reads failed to start"
        sentinel.hard_kill()
    finally:
        stop_flag.set()
        miner_t.join(timeout=5.0)
        reader_t.join(timeout=5.0)


# TEST-MAP: CBH-ST-06
# TEST-MAP: CES-ST-04
# TEST-MAP: CES-OUT-22
@pytest.mark.l1_core
@pytest.mark.domain_chain
@pytest.mark.atomic_ids("CBH-ST-06", "CES-ST-04", "CES-OUT-22")
def test_graceful_and_sigkill_restart_persistence_and_crash_recovery() -> None:
    """1. 准备持久化链数据，对比正常重启前后的六个统计接口和空警报。
    2. 空闲时强制停机，核对恢复后的持久状态。
    3. 并发读写时停机，按恢复后的链尖检查各接口一致性。
    4. 回到创世高度后重启，验证初始同步标志重置。

    Verifies:
    - `CES-ST-04`: Across multiple epochs (`>= 4`) and beyond the 37-block median window
      (`tip >= 38`), all 6 CES RPCs match byte-for-byte across graceful restart and
      quiescent `SIGKILL` restart; `is_initial_block_download` resets its in-memory
      `AtomicBool` on restart and re-evaluates against wall clock (`truncate(genesis)`
      latches `false` in-process, then flips back to `true` after restart).
    - `CBH-ST-06`: `SIGKILL` delivered mid-flight during concurrent mining & reading
      recovers with zero `-201`/`-202` errors and passes `ChainAsserter` (`INV-CHAIN-01..05`,
      `10..13`) across every height `0..=tip`.
    """
    # 1. 准备持久化链数据，对比正常重启前后的六个统计接口和空警报。
    spec = SentinelNodeSpec(
        name="fg06_sigkill_persist",
        premine_blocks=0,
        spec_overrides={
            "params.genesis_epoch_length": 10,
            "params.epoch_duration_target": 80,
            "params.permanent_difficulty_in_dummy": True,
        },
    )
    with _managed_sentinel_node(spec) as sentinel:
        client = sentinel.client
        _mine_blocks_pure(client, 15)
        dao_ctx = discover_dao_context(client)
        _seed_wallet_cells(client, dao_ctx.dev_ctx, split_count=2)
        while client.get_tip_block_number() < 39:
            client.generate_block()
        wait_tx_pool_synced(client, timeout=15.0)
        _wait_block_filter_tip(client)
        assert int(client.get_current_epoch()["number"], 16) >= 3

        # CES-ST-04：六个接口的持久化字段按字节对账。
        before_graceful = _sample_all_ces_rpcs(client)
        assert before_graceful["ibd"] is False
        sentinel.graceful_restart()
        after_graceful = _sample_all_ces_rpcs(client)
        assert after_graceful == before_graceful
        assert client.get_blockchain_info()["alerts"] == []

        # 2. 空闲时强制停机，核对恢复后的持久状态。
        sentinel.kill_and_restart()
        after_quiescent_kill = _sample_all_ces_rpcs(client)
        assert after_quiescent_kill == before_graceful

        # 3. 并发读写时停机，按恢复后的链尖检查各接口一致性。
        _sigkill_during_active_mining_and_reads(sentinel)
        sentinel.start_again()
        wait_tx_pool_synced(client, timeout=15.0)
        _wait_block_filter_tip(client)
        recovered_tip = client.get_tip_block_number()
        assert recovered_tip >= 39
        asserter = ChainAsserter(client)
        snap = asserter.capture()
        asserter.assert_all(
            snap,
            ChainReconcileOptions(
                check_filter_chain=True,
                check_molecule_v0=True,
                check_epoch_linear=True,
                check_median_window=True,
                sample_heights=tuple(range(recovered_tip + 1)),
            ),
        )

        # 4. 回到创世高度后重启，验证初始同步标志重置。
        genesis_hash = client.get_block_hash("0x0")
        assert_jsonrpc_result(client.call_full("truncate", [genesis_hash]))
        assert client.get_blockchain_info()["is_initial_block_download"] is False
        sentinel.graceful_restart()
        assert client.get_blockchain_info()["is_initial_block_download"] is True


def _verify_cbh_race_iteration(
    client: RPCClient,
    known_fork_hashes: List[str],
    errors: List[str],
) -> None:
    """Execute one concurrent reader pass across all 9 CBH RPCs (`CBH-ST-10`)."""
    tip_num_hex = assert_jsonrpc_result(
        client.call_full("get_tip_block_number", [], timeout=5.0)
    )
    tip_num = assert_wire_hex_uint(tip_num_hex, "tip_num")
    tip_hdr = assert_jsonrpc_result(
        client.call_full("get_tip_header", ["0x1"], timeout=5.0)
    )
    assert_header_view_schema(tip_hdr)

    tip_hash = tip_hdr["hash"]
    # High-frequency direct-ChainDB get_block_filter probe (`FIND-CH-12`).
    flt = assert_jsonrpc_result(
        client.call_full("get_block_filter", [tip_hash], timeout=5.0)
    )
    if flt is not None:
        assert_block_filter_schema(flt)

    blk = assert_jsonrpc_result(
        client.call_full("get_block", [tip_hash, "0x2", False], timeout=5.0)
    )
    if blk is not None:
        assert_block_view_schema(blk, tip_hash)
        recalc_root = calc_transactions_root(blk["transactions"])
        if blk["header"]["transactions_root"] != recalc_root:
            errors.append(
                f"Torn get_block({tip_hash}): root mismatch "
                f"{blk['header']['transactions_root']} != {recalc_root}"
            )

    assert_jsonrpc_result(
        client.call_full("get_header", [tip_hash, "0x1"], timeout=5.0)
    )
    assert_jsonrpc_result(
        client.call_full("get_header_by_number", [hex(tip_num), "0x1"], timeout=5.0)
    )
    assert_jsonrpc_result(
        client.call_full(
            "get_block_by_number", [hex(tip_num), "0x2", False], timeout=5.0
        )
    )
    assert_jsonrpc_result(
        client.call_full("get_block_hash", [hex(tip_num)], timeout=5.0)
    )
    if known_fork_hashes:
        assert_jsonrpc_result(
            client.call_full(
                "get_fork_block", [known_fork_hashes[-1], "0x2"], timeout=5.0
            )
        )


def _verify_ces_race_iteration(client: RPCClient) -> None:
    """Execute one concurrent reader pass across all 6 CES RPCs (`CES-ST-07`)."""
    cur_ep = assert_epoch_view_schema(
        assert_jsonrpc_result(client.call_full("get_current_epoch", [], timeout=5.0))
    )
    assert_epoch_view_schema(
        assert_jsonrpc_result(
            client.call_full("get_epoch_by_number", [cur_ep["number"]], timeout=5.0)
        )
    )
    assert_consensus_schema(
        assert_jsonrpc_result(client.call_full("get_consensus", [], timeout=5.0))
    )
    bc_info = assert_blockchain_info_schema(
        assert_jsonrpc_result(client.call_full("get_blockchain_info", [], timeout=5.0))
    )
    # Single-snapshot self-consistency inside get_blockchain_info (`stats.rs:102-119`).
    ep_num, ep_idx, ep_len = unpack_epoch_number_with_fraction(
        int(bc_info["epoch"], 16)
    )
    assert 0 <= ep_idx < ep_len and ep_num >= 0
    assert int(bc_info["difficulty"], 16) > 0
    assert bc_info["alerts"] == []

    dep_info = assert_deployments_info_schema(
        assert_jsonrpc_result(client.call_full("get_deployments_info", [], timeout=5.0))
    )
    assert int(dep_info["epoch"], 16) >= 0
    tip_hash = dep_info["hash"]
    med = assert_jsonrpc_result(
        client.call_full("get_block_median_time", [tip_hash], timeout=5.0)
    )
    if med is not None:
        assert_wire_hex_uint(med, "median_time")


def _trigger_single_node_reorg(
    client: RPCClient,
    nonce_base: int,
    known_fork_hashes: List[str],
) -> None:
    """Build a heavier 2-block side chain off `tip - 1` to force a real Reorg."""
    tip_num = client.get_tip_block_number()
    if tip_num < 3:
        return
    old_tip_hash = client.get_block_hash(hex(tip_num))
    ancestor_hash = client.get_block_hash(hex(tip_num - 1))
    side_1 = build_side_chain_block(
        client,
        ancestor_hash,
        SideChainBlockOptions(nonce=hex(nonce_base)),
    )
    resp_1 = client.call_full("submit_block", ["0x0", side_1], timeout=5.0)
    if "error" in resp_1:
        return
    side_2 = _derive_child_block(side_1, nonce=hex(nonce_base + 1))
    side_2["header"]["dao"] = side_1["header"]["dao"]
    resp_2 = client.call_full("submit_block", ["0x0", side_2], timeout=5.0)
    if "result" in resp_2 and old_tip_hash:
        known_fork_hashes.append(old_tip_hash)
    elif "result" in resp_1 and resp_1["result"]:
        known_fork_hashes.append(resp_1["result"])


# TEST-MAP: CBH-ST-10
# TEST-MAP: CES-ST-07
@pytest.mark.l1_core
@pytest.mark.domain_chain
@pytest.mark.atomic_ids("CBH-ST-10", "CES-ST-07")
def test_concurrent_chain_and_stats_reads_under_mining_and_reorg() -> None:
    """High-concurrency CBH (9 RPCs) & CES (6 RPCs) reads under mining + Reorg races.

    Explicitly stresses direct-ChainDB `get_block_filter` (`FIND-CH-12`), verifies zero
    `-1`/`-201`/panic errors, zero torn `get_block` views, and single-snapshot atomicity
    of `get_blockchain_info` & `get_deployments_info`.
    """
    spec = SentinelNodeSpec(
        name="fg06_race_cbh_ces",
        premine_blocks=0,
        spec_overrides={
            "params.genesis_epoch_length": 5,
            "params.epoch_duration_target": 40,
            "params.permanent_difficulty_in_dummy": True,
        },
    )
    with _managed_sentinel_node(spec) as sentinel:
        client = sentinel.client
        _mine_blocks_pure(client, 10)
        _wait_block_filter_tip(client)

        stop_event = threading.Event()
        errors: List[str] = []
        known_forks: List[str] = []
        counters = {"cbh": 0, "ces": 0, "writes": 0}
        lock = threading.Lock()

        def _writer() -> None:
            try:
                for step in range(18):
                    if stop_event.is_set():
                        break
                    if step % 4 == 2:
                        _trigger_single_node_reorg(
                            client, 0x7000 + step * 10, known_forks
                        )
                    else:
                        assert_jsonrpc_result(
                            client.call_full("generate_block", [], timeout=5.0)
                        )
                    with lock:
                        counters["writes"] += 1
            except Exception as exc:  # pylint: disable=broad-exception-caught
                with lock:
                    errors.append(f"writer error: {exc!r}")
            finally:
                stop_event.set()

        def _cbh_reader() -> None:
            while not stop_event.is_set() or counters["cbh"] < 20:
                try:
                    _verify_cbh_race_iteration(client, known_forks, errors)
                    with lock:
                        counters["cbh"] += 1
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    with lock:
                        errors.append(f"cbh reader error: {exc!r}")
                    return

        def _ces_reader() -> None:
            while not stop_event.is_set() or counters["ces"] < 20:
                try:
                    _verify_ces_race_iteration(client)
                    with lock:
                        counters["ces"] += 1
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    with lock:
                        errors.append(f"ces reader error: {exc!r}")
                    return

        with ThreadPoolExecutor(max_workers=5) as pool:
            futs = [
                pool.submit(_writer),
                pool.submit(_cbh_reader),
                pool.submit(_cbh_reader),
                pool.submit(_ces_reader),
                pool.submit(_ces_reader),
            ]
            for fut in futs:
                fut.result(timeout=30.0)

        assert not errors, f"Concurrency errors observed: {errors[:5]}"
        assert counters["writes"] >= 10
        assert counters["cbh"] >= 20
        assert counters["ces"] >= 20
        assert "panicked at" not in sentinel.read_log().lower()
        assert int(client.get_current_epoch()["number"], 16) >= 4


@dataclass(frozen=True)
class _CpdRaceContext:
    """Immutable references shared by concurrent CPD reader threads (`CPD-ST-09`)."""

    tx_hash: str
    tx_block_hash: str
    live_out_point: Dict[str, Any]
    dao_out_point: Dict[str, Any]
    finalized_block_hash: str
    expected_finalized_cellbase_cap: int


def _verify_cpd_race_iteration(
    client: RPCClient,
    ctx: _CpdRaceContext,
    toggle: bool,
) -> None:
    """Execute one concurrent reader pass across all 7 CPD RPCs (`CPD-ST-09`)."""
    live_resp = assert_live_cell_schema(
        assert_jsonrpc_result(
            client.call_full(
                "get_live_cell",
                [ctx.live_out_point, True, toggle],
                timeout=5.0,
            )
        )
    )
    if live_resp["status"] == "live":
        assert live_resp["cell"] is not None
    else:
        assert live_resp["cell"] is None

    tx_proof = assert_transaction_proof_schema(
        assert_jsonrpc_result(
            client.call_full(
                "get_transaction_proof",
                [[ctx.tx_hash], ctx.tx_block_hash],
                timeout=5.0,
            )
        )
    )
    verified_txs = assert_jsonrpc_result(
        client.call_full("verify_transaction_proof", [tx_proof], timeout=5.0)
    )
    assert verified_txs == [ctx.tx_hash]

    tx_w_proof = assert_tx_and_witness_proof_schema(
        assert_jsonrpc_result(
            client.call_full(
                "get_transaction_and_witness_proof",
                [[ctx.tx_hash], ctx.tx_block_hash],
                timeout=5.0,
            )
        )
    )
    verified_w_txs = assert_jsonrpc_result(
        client.call_full(
            "verify_transaction_and_witness_proof", [tx_w_proof], timeout=5.0
        )
    )
    assert verified_w_txs == [ctx.tx_hash]

    econ = assert_economic_state_schema(
        assert_jsonrpc_result(
            client.call_full(
                "get_block_economic_state", [ctx.finalized_block_hash], timeout=5.0
            )
        )
    )
    reward = econ["miner_reward"]
    total_reward = (
        int(reward["primary"], 16)
        + int(reward["secondary"], 16)
        + int(reward["committed"], 16)
        + int(reward["proposal"], 16)
    )
    assert total_reward == ctx.expected_finalized_cellbase_cap

    tip_hash = client.get_tip_header()["hash"]
    max_withdraw = assert_jsonrpc_result(
        client.call_full(
            "calculate_dao_maximum_withdraw", [ctx.dao_out_point, tip_hash], timeout=5.0
        )
    )
    assert assert_wire_hex_uint(max_withdraw, "max_withdraw") > 0


def _seed_cpd_race_context(
    client: RPCClient,
) -> Tuple[DevGenesisContext, Tuple[InputCell, ...], _CpdRaceContext]:
    """Seed wallet UTXOs, DAO deposit, and finalized block for `CPD-ST-09`."""
    dao_ctx = discover_dao_context(client)
    split_tx_hash, split_resp, wallet_cells = _seed_wallet_cells(
        client, dao_ctx.dev_ctx, split_count=8
    )
    dao_tx = build_dao_deposit_tx(
        dao_ctx=dao_ctx,
        source_cell=wallet_cells[0],
        deposit_capacity=200_000 * SHANNON_PER_CKB,
        fee=5_000,
        private_key=ACCOUNT_PRIVATE_1,
    )
    dao_tx_hash = client.send_transaction(dao_tx, "passthrough")
    mine_tx_to_state(client, dao_tx_hash, "committed")

    finalized_hash = client.get_block_hash("0x1")
    while client.get_block_economic_state(finalized_hash) is None:
        client.generate_block()
    econ_base = assert_economic_state_schema(
        client.get_block_economic_state(finalized_hash)
    )
    fin_blk = client.get_block(econ_base["finalized_at"], "0x2", False)
    expected_cb_cap = int(fin_blk["transactions"][0]["outputs"][0]["capacity"], 16)
    ctx = _CpdRaceContext(
        tx_hash=split_tx_hash,
        tx_block_hash=split_resp["tx_status"]["block_hash"],
        live_out_point={"tx_hash": split_tx_hash, "index": "0x1"},
        dao_out_point={"tx_hash": dao_tx_hash, "index": "0x0"},
        finalized_block_hash=finalized_hash,
        expected_finalized_cellbase_cap=expected_cb_cap,
    )
    return dao_ctx.dev_ctx, wallet_cells, ctx


# TEST-MAP: CPD-ST-09
@pytest.mark.l1_core
@pytest.mark.domain_chain
@pytest.mark.atomic_ids("CPD-ST-09")
def test_concurrent_proofs_cells_dao_under_tx_and_block_burst() -> None:
    """Concurrent 7-RPC CPD polling during active tx submission & block production.

    Verifies zero `-1` internal errors, zero panics, and per-response self-consistency
    across `get_live_cell` (alternating `include_tx_pool=True/False`), dual Merkle proof
    generation & verification, `get_block_economic_state` cellbase reward conservation,
    and `calculate_dao_maximum_withdraw`.
    """
    spec = SentinelNodeSpec(name="fg06_race_cpd", premine_blocks=15)
    with _managed_sentinel_node(spec) as sentinel:
        client = sentinel.client
        dev_ctx, wallet_cells, ctx = _seed_cpd_race_context(client)
        stop_event = threading.Event()
        errors: List[str] = []
        reads_done = {"count": 0}
        lock = threading.Lock()

        def _tx_and_block_writer() -> None:
            try:
                for cell in wallet_cells[2:7]:
                    tx_obj = _make_simple_transfer(dev_ctx, cell, fee=5_000)
                    client.call_full("send_transaction", [tx_obj, "passthrough"])
                    for _ in range(3):
                        assert_jsonrpc_result(
                            client.call_full("generate_block", [], timeout=5.0)
                        )
            except Exception as exc:  # pylint: disable=broad-exception-caught
                with lock:
                    errors.append(f"cpd writer error: {exc!r}")
            finally:
                stop_event.set()

        def _cpd_reader(worker_idx: int) -> None:
            step = 0
            while not stop_event.is_set() or reads_done["count"] < 16:
                try:
                    _verify_cpd_race_iteration(
                        client, ctx, toggle=((step + worker_idx) % 2 == 0)
                    )
                    step += 1
                    with lock:
                        reads_done["count"] += 1
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    with lock:
                        errors.append(f"cpd reader {worker_idx} error: {exc!r}")
                    return

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(_tx_and_block_writer),
                pool.submit(_cpd_reader, 0),
                pool.submit(_cpd_reader, 1),
                pool.submit(_cpd_reader, 2),
            ]
            for fut in futs:
                fut.result(timeout=30.0)

        assert not errors, f"CPD concurrency errors: {errors[:5]}"
        assert reads_done["count"] >= 16
        assert "panicked at" not in sentinel.read_log().lower()


def _execute_cmm_race_barrier(
    client: RPCClient,
    base_tpl: Dict[str, Any],
    blk_left: Dict[str, Any],
    blk_right: Dict[str, Any],
) -> Dict[str, Any]:
    """Run 5 synchronized CMM RPC calls behind a barrier and return outcomes."""
    barrier = threading.Barrier(5)
    outcomes: Dict[str, Any] = {}
    errors: List[str] = []
    lock = threading.Lock()

    def _run_call(tag: str, rpc_fn: Callable[[], Dict[str, Any]]) -> None:
        try:
            barrier.wait(timeout=5.0)
            resp = rpc_fn()
            with lock:
                outcomes[tag] = resp
        except Exception as exc:  # pylint: disable=broad-exception-caught
            with lock:
                errors.append(f"{tag}: {exc!r}")

    calls: Tuple[Tuple[str, Callable[[], Dict[str, Any]]], ...] = (
        (
            "submit_left",
            lambda: client.call_full(
                "submit_block", [base_tpl["work_id"], blk_left], timeout=10.0
            ),
        ),
        (
            "submit_right",
            lambda: client.call_full(
                "submit_block", [base_tpl["work_id"], blk_right], timeout=10.0
            ),
        ),
        ("template", lambda: client.call_full("get_block_template", [], timeout=10.0)),
        (
            "dao_field",
            lambda: client.call_full(
                "calculate_dao_field", [deepcopy(base_tpl)], timeout=10.0
            ),
        ),
        (
            "generate_block",
            lambda: client.call_full("generate_block", [], timeout=10.0),
        ),
    )
    with ThreadPoolExecutor(max_workers=5) as pool:
        futs = [pool.submit(_run_call, tag, rpc_fn) for tag, rpc_fn in calls]
        for fut in futs:
            fut.result(timeout=20.0)
    assert not errors, f"CMM race exceptions: {errors}"
    return outcomes


# TEST-MAP: CMM-ST-10
@pytest.mark.l1_core
@pytest.mark.domain_chain
@pytest.mark.atomic_ids("CMM-ST-10")
def test_concurrent_template_dao_and_competing_same_height_submit() -> None:
    """Concurrent template/DAO/generate_block & competing same-height `submit_block` race.

    Launches synchronized threads calling `get_block_template`, `calculate_dao_field`,
    `generate_block`, and two competing same-height `submit_block` payloads (distinct
    nonces & cellbase messages). Asserts zero deadlocks/panics, 1 canonical winner +
    1 side-chain loser entering `CandidateUncles` (`get_fork_block != None`), and
    `INV-CHAIN-01` consistency.
    """
    spec = SentinelNodeSpec(name="fg06_race_cmm", premine_blocks=10)
    with _managed_sentinel_node(spec) as sentinel:
        client = sentinel.client
        base_tpl = client.get_block_template()
        target_height = int(base_tpl["number"], 16)

        blk_left = build_block_from_template_pure(
            base_tpl,
            PureBlockBuildOptions(nonce="0x5001", cellbase_witness_message=b"left-win"),
        )
        blk_right = build_block_from_template_pure(
            base_tpl,
            PureBlockBuildOptions(
                nonce="0x5002", cellbase_witness_message=b"right-win"
            ),
        )
        left_hash = calc_header_hash(blk_left["header"])
        right_hash = calc_header_hash(blk_right["header"])
        assert left_hash != right_hash

        outcomes = _execute_cmm_race_barrier(client, base_tpl, blk_left, blk_right)
        for tag, resp in outcomes.items():
            if "error" in resp:
                assert resp["error"]["code"] != -1, f"{tag} hit internal error: {resp}"
            else:
                assert "result" in resp

        assert assert_jsonrpc_result(outcomes["submit_left"]) == left_hash
        assert assert_jsonrpc_result(outcomes["submit_right"]) == right_hash
        assert_wire_h256(assert_jsonrpc_result(outcomes["dao_field"]), "dao_field")
        assert isinstance(assert_jsonrpc_result(outcomes["template"]), dict)

        wait_tx_pool_synced(client, timeout=10.0)
        canonical_at_h = client.get_block_hash(hex(target_height))
        non_canonical = [h for h in (left_hash, right_hash) if h != canonical_at_h]
        assert non_canonical
        for loser_hash in non_canonical:
            assert_block_view_schema(
                client.get_fork_block(loser_hash, "0x2"), loser_hash
            )

        wait_until(
            lambda: len(client.get_block_template().get("uncles", [])) >= 1,
            timeout=10.0,
            interval=0.05,
            desc="CandidateUncles includes competing same-height side-chain block",
        )
        assert any(
            u["hash"] in non_canonical for u in client.get_block_template()["uncles"]
        )

        _wait_block_filter_tip(client)
        ChainAsserter(client).assert_inv_chain_01_05_headers_and_blocks(
            ChainAsserter(client).capture(),
            heights=(0, target_height, client.get_tip_block_number()),
        )
        assert "panicked at" not in sentinel.read_log().lower()


# ---------------------------------------------------------------------------
# 4. Node-D (L2): Freezer 6-in-1 Isolated Short-Epoch Sentinel Node —
#    CBH-CFG-04, CBH-CFG-05 (FIND-CH-01), CBH-CFG-06, CES-CFG-10,
#    CMM-CFG-11, CPD-CFG-06 (FIND-CH-02, MUST RUN LAST!)
# ---------------------------------------------------------------------------


@dataclass
class _FreezerBaseline:  # pylint: disable=too-many-instance-attributes
    """Pre-freeze & live-warm-cache artifacts captured on the 6-in-1 Freezer node."""

    sentinel: ManagedSentinelNode
    genesis_hash: str
    tx_hash: str
    tx_block_hash: str
    tx_block_number: int
    dao_tx_hash: str
    dao_block_hash: str
    dao_block_number: int
    fork_block_hash: str
    fork_block_number: int
    custom_ancient_dir: Path
    pre_freeze_tx_block_v2: Dict[str, Any]
    pre_freeze_tx_block_cycles: Dict[str, Any]
    pre_freeze_tx_header_v1: Dict[str, Any]
    pre_freeze_tx_header_v0: str
    pre_freeze_tx_filter: Dict[str, Any]
    pre_freeze_genesis_v2: Dict[str, Any]
    pre_freeze_epoch_0: Dict[str, Any]
    pre_freeze_median_genesis: str
    pre_freeze_median_tx: str
    warm_cache_v0_response: Dict[str, Any] = field(default_factory=dict)


_WIPE_RE = re.compile(r"freezer wipe_out_frozen_data\s+(\d+)")


@dataclass(frozen=True)
class _FreezerSeeds:  # pylint: disable=too-many-instance-attributes
    """Seeded multi-tx, DAO deposit, and side-chain metadata prior to freezing."""

    tx_hash: str
    tx_block_hash: str
    tx_block_number: int
    dao_tx_hash: str
    dao_block_hash: str
    dao_block_number: int
    fork_block_hash: str
    fork_block_number: int


def _wait_freezer_archives_target(
    sentinel: ManagedSentinelNode,
    target_block_num: int,
    ancient_dir: Path,
    timeout: float = 110.0,
) -> None:
    """Poll via `wait_until` (zero bare sleep) until Freezer archives `target_block_num`."""
    completed_marker = "Freezer completed"

    def _frozen() -> bool:
        log_text = sentinel.read_log()
        if "Freezer error" in log_text:
            raise AssertionError(f"Freezer reported error in {sentinel.log_path}")
        if completed_marker not in log_text:
            return False
        wiped_heights = [int(m.group(1)) for m in _WIPE_RE.finditer(log_text)]
        if not wiped_heights or max(wiped_heights) < target_block_num:
            return False
        if not ancient_dir.is_dir():
            return False
        return any(
            entry.is_file() and entry.stat().st_size > 0
            for entry in ancient_dir.iterdir()
        )

    wait_until(
        _frozen,
        timeout=timeout,
        interval=0.5,
        desc=f"Freezer single 60s tick archives block #{target_block_num}",
    )


def _seed_freezer_chain(client: RPCClient) -> _FreezerSeeds:
    """Seed transfer tx, DAO deposit, and competing side-chain block, then advance tip."""
    # Genesis account-1 UTXO is spendable immediately; seed tx/DAO/fork inside Epoch 0
    # (heights < 20) while advancing to Epoch 4 (tip=45) so Freezer freezes blocks 1..19
    # and keeps blocks 20..45 unfrozen (avoiding BlockAssembler cold-restart FIND-CH-02).
    _mine_blocks_pure(client, 3)
    dao_ctx = discover_dao_context(client)
    tx_hash, tx_resp, wallet_cells = _seed_wallet_cells(
        client, dao_ctx.dev_ctx, split_count=4
    )
    tx_block_hash = tx_resp["tx_status"]["block_hash"]
    tx_block_number = int(tx_resp["tx_status"]["block_number"], 16)

    dao_tx = build_dao_deposit_tx(
        dao_ctx=dao_ctx,
        source_cell=wallet_cells[0],
        deposit_capacity=200_000 * SHANNON_PER_CKB,
        fee=5_000,
        private_key=ACCOUNT_PRIVATE_1,
    )
    dao_tx_hash = client.send_transaction(dao_tx, "passthrough")
    dao_resp = mine_tx_to_state(client, dao_tx_hash, "committed")
    dao_block_hash = dao_resp["tx_status"]["block_hash"]
    dao_block_number = int(dao_resp["tx_status"]["block_number"], 16)

    fork_blk = build_side_chain_block(
        client,
        client.get_block_hash(hex(tx_block_number)),
        SideChainBlockOptions(nonce="0x9101"),
    )
    fork_block_hash = assert_jsonrpc_result(
        client.call_full("submit_block", ["0x0", fork_blk])
    )
    assert client.get_fork_block(fork_block_hash, "0x2") is not None

    target_tip = max(dao_block_number + 32, 45)
    while client.get_tip_block_number() < target_tip:
        client.generate_block()
    wait_tx_pool_synced(client, timeout=15.0)
    _wait_block_filter_tip(client)
    assert client.get_block_economic_state(tx_block_hash) is not None
    return _FreezerSeeds(
        tx_hash=tx_hash,
        tx_block_hash=tx_block_hash,
        tx_block_number=tx_block_number,
        dao_tx_hash=dao_tx_hash,
        dao_block_hash=dao_block_hash,
        dao_block_number=dao_block_number,
        fork_block_hash=fork_block_hash,
        fork_block_number=tx_block_number + 1,
    )


def _prepare_freezer_six_in_one_node(
    sentinel: ManagedSentinelNode,
) -> _FreezerBaseline:
    """Seed blocks, warm LRU cache, wait 1x Freezer tick, capture warm v=0, cold restart."""
    client = sentinel.client
    seeds = _seed_freezer_chain(client)
    h_tx = seeds.tx_block_hash

    pre_v2 = assert_block_view_schema(client.get_block(h_tx, "0x2", False), h_tx)
    assert len(pre_v2["transactions"]) >= 2
    assert client.get_block(h_tx, "0x0", False) is not None
    genesis_hash = assert_wire_h256(client.get_block_hash("0x0"), "genesis_hash")

    custom_ancient_dir = sentinel.ckb_dir / CUSTOM_ANCIENT_REL
    baseline = _FreezerBaseline(
        sentinel=sentinel,
        genesis_hash=genesis_hash,
        tx_hash=seeds.tx_hash,
        tx_block_hash=h_tx,
        tx_block_number=seeds.tx_block_number,
        dao_tx_hash=seeds.dao_tx_hash,
        dao_block_hash=seeds.dao_block_hash,
        dao_block_number=seeds.dao_block_number,
        fork_block_hash=seeds.fork_block_hash,
        fork_block_number=seeds.fork_block_number,
        custom_ancient_dir=custom_ancient_dir,
        pre_freeze_tx_block_v2=pre_v2,
        pre_freeze_tx_block_cycles=assert_block_with_cycles_schema(
            client.get_block(h_tx, "0x2", True)
        ),
        pre_freeze_tx_header_v1=assert_header_view_schema(
            client.get_header(h_tx, "0x1"), h_tx
        ),
        pre_freeze_tx_header_v0=client.get_header(h_tx, "0x0"),
        pre_freeze_tx_filter=assert_block_filter_schema(client.get_block_filter(h_tx)),
        pre_freeze_genesis_v2=assert_block_view_schema(
            client.get_block_by_number("0x0", "0x2", False), genesis_hash
        ),
        pre_freeze_epoch_0=assert_epoch_view_schema(client.get_epoch_by_number("0x0")),
        pre_freeze_median_genesis=client.get_block_median_time(genesis_hash),
        pre_freeze_median_tx=client.get_block_median_time(h_tx),
    )

    _wait_freezer_archives_target(
        sentinel,
        target_block_num=max(seeds.dao_block_number, seeds.fork_block_number),
        ancient_dir=custom_ancient_dir,
    )
    # Refresh Shared's RocksDB snapshot so wiped COLUMN_BLOCK_BODY is visible while
    # StoreCache LRU still retains h_tx's uncles/proposals (FIND-CH-01 warm-cache bug).
    assert_jsonrpc_result(client.call_full("generate_block", []))
    wait_tx_pool_synced(client, timeout=10.0)
    baseline.warm_cache_v0_response = client.call_full(
        "get_block", [h_tx, "0x0", False]
    )

    sentinel.graceful_restart()
    wait_tx_pool_synced(client, timeout=15.0)
    _wait_block_filter_tip(client)
    return baseline


_FIND_CH_02_EXACT_MSG = "target cellbase exist"
_FIND_CH_02_CKB_LOGGER_RE = re.compile(
    r"thread '[^'\n]+' panicked at '([^'\n]+)': ([^\n]*reward-calculator[^\n]*:\d+)"
)
_FIND_CH_02_RUST_STD_RE = re.compile(
    r"thread '[^'\n]+' panicked at ([^\n]*reward-calculator[^\n]*:\d+:\d+):\r?\n([^\r\n]+)"
)


def _has_exact_find_ch_02_panic(log_delta: str) -> bool:
    """Return True iff `log_delta` contains one panic event with exact FIND-CH-02 message.

    Matches both CKB `ckb_logger_service` single-line format
    (`thread '...' panicked at 'target cellbase exist': ...reward-calculator...:94`)
    and Rust 1.75+ two-line stderr format
    (`thread '...' panicked at ...reward-calculator...:94:14:\ntarget cellbase exist`),
    comparing whitespace-normalized payload strictly equal to `"target cellbase exist"`.
    """
    for match in _FIND_CH_02_CKB_LOGGER_RE.finditer(log_delta):
        normalized = " ".join(match.group(1).split())
        if normalized == _FIND_CH_02_EXACT_MSG:
            return True
    for match in _FIND_CH_02_RUST_STD_RE.finditer(log_delta):
        normalized = " ".join(match.group(2).split())
        if normalized == _FIND_CH_02_EXACT_MSG:
            return True
    return False


@pytest.mark.l2_full
@pytest.mark.domain_chain
class TestFreezerSixInOneSentinels:
    """6-in-1 isolated short-epoch Freezer suite waiting for ONLY 1x 60s tick."""

    @pytest.fixture(scope="class", name="freezer_env")
    def fixture_freezer_env(self) -> Iterator[_FreezerBaseline]:
        """Single isolated Freezer node shared across all 6 Freezer tests."""
        spec = SentinelNodeSpec(
            name="fg06_freezer_6in1",
            premine_blocks=0,
            ckb_config_overrides={
                "ckb_logger_filter": "ckb_shared=trace,ckb_store=debug,info",
                "ckb_store_freezer_enable": "true",
                "ckb_store_block_uncles_cache_size": "30",
                "ckb_store_block_proposals_cache_size": "30",
                "ckb_store_block_extensions_cache_size": "30",
            },
            spec_overrides={
                "params.genesis_epoch_length": 10,
                "params.epoch_duration_target": 80,
                "params.permanent_difficulty_in_dummy": True,
            },
            ancient_rel_path=CUSTOM_ANCIENT_REL,
        )
        with _managed_sentinel_node(spec) as sentinel:
            yield _prepare_freezer_six_in_one_node(sentinel)

    # TEST-MAP: CBH-CFG-04
    @pytest.mark.atomic_ids("CBH-CFG-04")
    def test_01_freezer_canonical_read_after_cold_restart(
        self, freezer_env: _FreezerBaseline
    ) -> None:
        """Frozen canonical block v=2/header/hash/filter & genesis match pre-freeze."""
        client = freezer_env.sentinel.client
        h_tx = freezer_env.tx_block_hash
        n_tx_hex = hex(freezer_env.tx_block_number)

        assert (
            client.get_block(h_tx, "0x2", False) == freezer_env.pre_freeze_tx_block_v2
        )
        assert (
            client.get_block_by_number(n_tx_hex, "0x2", False)
            == freezer_env.pre_freeze_tx_block_v2
        )
        assert (
            client.get_block(h_tx, "0x2", True)
            == freezer_env.pre_freeze_tx_block_cycles
        )
        assert (
            client.get_block_by_number(n_tx_hex, "0x2", True)
            == freezer_env.pre_freeze_tx_block_cycles
        )
        assert client.get_header(h_tx, "0x1") == freezer_env.pre_freeze_tx_header_v1
        assert (
            client.get_header_by_number(n_tx_hex, "0x1")
            == freezer_env.pre_freeze_tx_header_v1
        )
        assert client.get_header(h_tx, "0x0") == freezer_env.pre_freeze_tx_header_v0
        assert (
            client.get_header_by_number(n_tx_hex, "0x0")
            == freezer_env.pre_freeze_tx_header_v0
        )
        assert client.get_block_hash(n_tx_hex) == h_tx
        assert client.get_block_filter(h_tx) == freezer_env.pre_freeze_tx_filter
        # Genesis block (n=0) remains in RocksDB and matches byte-for-byte.
        assert (
            client.get_block_by_number("0x0", "0x2", False)
            == freezer_env.pre_freeze_genesis_v2
        )

    # TEST-MAP: CBH-CFG-05
    @pytest.mark.atomic_ids("CBH-CFG-05")
    @pytest.mark.known_ckb_bug("FIND-CH-01")
    def test_02_freezer_get_packed_block_warm_and_cold_cache_bug(
        self, freezer_env: _FreezerBaseline
    ) -> None:
        """`get_packed_block` omits Freezer fallback: warm corrupt block, cold null/-201.

        Source: `store/src/store.rs:498-543`, `shared/src/shared.rs:220-257`,
        `rpc/src/module/chain.rs:1658-1667`.
        Locked sentinel (`FIND-CH-01`):
        (a) Warm LRU cache (before restart): `get_block(h, "0x0")` silently returns a
            corrupted Molecule `Block` with `transactions == []` (missing all block txs!).
        (b) Cold cache (after restart): `get_block(h, "0x0")` returns `null` (contradicting
            `v="0x2"`) and `get_block_by_number(n, "0x0")` fails with
            `-201 ChainIndexIsInconsistent`.
        Flip on upstream fix: both warm and cold `v="0x0"` must unpack identically to
        `pre_freeze_tx_block_v2` with all transactions intact.
        """
        client = freezer_env.sentinel.client
        h_tx = freezer_env.tx_block_hash
        n_tx_hex = hex(freezer_env.tx_block_number)

        # (a) Warm-cache FIND-CH-01: silently corrupted block with transactions == [],
        # while unpacked header and recomputed header hash match pre-freeze block identically.
        warm_hex = assert_jsonrpc_result(freezer_env.warm_cache_v0_response)
        assert isinstance(warm_hex, str) and warm_hex.startswith("0x")
        warm_unpacked = unpack_block(bytes.fromhex(warm_hex[2:]))
        assert not warm_unpacked["transactions"], (
            f"Expected FIND-CH-01 warm-cache empty transactions, "
            f"got {len(warm_unpacked['transactions'])} txs"
        )
        assert warm_unpacked["header"] == freezer_env.pre_freeze_tx_block_v2["header"]
        assert calc_header_hash(warm_unpacked["header"]) == h_tx

        # (b) Cold-cache FIND-CH-01: get_block(v=0) -> null; get_block_by_number(v=0) -> -201.
        cold_by_hash = client.call_full("get_block", [h_tx, "0x0", False])
        assert assert_jsonrpc_result(cold_by_hash) is None
        cold_by_num = client.call_full("get_block_by_number", [n_tx_hex, "0x0", False])
        assert_jsonrpc_error(cold_by_num, -201)

    # TEST-MAP: CBH-CFG-06
    @pytest.mark.atomic_ids("CBH-CFG-06")
    def test_03_freezer_side_chain_purge_and_custom_ancient_path(
        self, freezer_env: _FreezerBaseline
    ) -> None:
        """Freezer purges side-chain blocks at frozen heights & writes custom `ancient`."""
        client = freezer_env.sentinel.client
        # (a) Side-chain block at frozen height was purged by wipe_out_frozen_data.
        assert client.get_fork_block(freezer_env.fork_block_hash, "0x2") is None
        assert client.get_fork_block(freezer_env.fork_block_hash, "0x0") is None

        # (b) Custom top-level `ancient` path holds non-empty archive files; default unused.
        assert freezer_env.custom_ancient_dir.is_dir()
        non_empty = [
            p
            for p in freezer_env.custom_ancient_dir.iterdir()
            if p.is_file() and p.stat().st_size > 0
        ]
        assert len(non_empty) >= 1, "Custom ancient directory has no archived files"
        default_ancient = freezer_env.sentinel.ckb_dir / "data" / "ancient"
        assert not default_ancient.exists() or not any(default_ancient.iterdir())
        assert (
            client.get_block(freezer_env.tx_block_hash, "0x2", False)
            == freezer_env.pre_freeze_tx_block_v2
        )

    # TEST-MAP: CES-CFG-10
    @pytest.mark.atomic_ids("CES-CFG-10")
    def test_04_freezer_epoch_and_median_time_compat(
        self, freezer_env: _FreezerBaseline
    ) -> None:
        """Frozen historical epochs & block median timestamps match pre-freeze truth."""
        client = freezer_env.sentinel.client
        assert int(client.get_current_epoch()["number"], 16) >= 4
        assert client.get_epoch_by_number("0x0") == freezer_env.pre_freeze_epoch_0
        assert (
            client.get_block_median_time(freezer_env.genesis_hash)
            == freezer_env.pre_freeze_median_genesis
        )
        assert (
            client.get_block_median_time(freezer_env.tx_block_hash)
            == freezer_env.pre_freeze_median_tx
        )

    # TEST-MAP: CMM-CFG-11
    @pytest.mark.atomic_ids("CMM-CFG-11")
    def test_05_freezer_truncate_compatibility(
        self, freezer_env: _FreezerBaseline
    ) -> None:
        """`truncate` on Freezer-enabled node preserves frozen reads & new block mining."""
        client = freezer_env.sentinel.client
        tip_before = client.get_tip_block_number()
        # Truncate back several unfrozen blocks while keeping tx_block frozen & finalized
        # and keeping (target_num - delay) above frozen threshold for post-truncate mining.
        target_num = tip_before - 4
        assert target_num > freezer_env.tx_block_number + 13
        target_hash = client.get_block_hash(hex(target_num))
        assert_jsonrpc_result(client.call_full("truncate", [target_hash]))
        assert client.get_tip_block_number() == target_num
        assert client.get_tip_header()["hash"] == target_hash

        # Frozen block still reads cleanly after truncate.
        assert (
            client.get_block(freezer_env.tx_block_hash, "0x2", False)
            == freezer_env.pre_freeze_tx_block_v2
        )
        # Mine fresh blocks on top of truncated tip to verify post-truncate liveness.
        for _ in range(3):
            new_hash = assert_jsonrpc_result(client.call_full("generate_block", []))
            assert client.get_tip_header()["hash"] == new_hash
        assert client.get_tip_block_number() == target_num + 3
        wait_tx_pool_synced(client, timeout=10.0)

    # TEST-MAP: CPD-CFG-06
    @pytest.mark.atomic_ids("CPD-CFG-06")
    @pytest.mark.known_ckb_bug("FIND-CH-02")
    def test_06_freezer_proofs_cells_dao_ok_then_economic_state_panic(
        self, freezer_env: _FreezerBaseline
    ) -> None:
        """Frozen live_cell/proofs/DAO succeed, then `get_block_economic_state` panics.

        Source: `store/src/store.rs:469-477` (`ChainStore::get_cellbase` lacks Freezer
        fallback) + `util/reward-calculator/src/lib.rs:90-101`
        (`.get_cellbase(&target.hash()).expect("target cellbase exist")`).
        MUST run as the final test on the isolated Freezer node!
        Locked sentinel (`FIND-CH-02`):
        1. `get_live_cell`, `get/verify_transaction_proof`,
           `get/verify_transaction_and_witness_proof`, and `calculate_dao_maximum_withdraw`
           all succeed normally on frozen blocks.
        2. `get_block_economic_state(frozen_block_hash)` panics the RPC task (connection
           reset / 5xx) and logs `target cellbase exist` in `node.log`.
        Flip on upstream fix: `get_block_economic_state(frozen_block_hash)` should return
        the exact same `BlockEconomicState` schema as before freezing with zero panic.
        """
        client = freezer_env.sentinel.client
        h_tx = freezer_env.tx_block_hash

        # 1. All non-panic CPD read paths succeed on frozen blocks.
        live = assert_live_cell_schema(
            client.get_live_cell("0x1", freezer_env.tx_hash, True)
        )
        assert live["status"] == "live" and live["cell"] is not None

        tx_proof = assert_transaction_proof_schema(
            client.get_transaction_proof([freezer_env.tx_hash], h_tx)
        )
        assert client.verify_transaction_proof(tx_proof) == [freezer_env.tx_hash]

        tx_w_proof = assert_tx_and_witness_proof_schema(
            client.get_transaction_and_witness_proof([freezer_env.tx_hash], h_tx)
        )
        assert client.verify_transaction_and_witness_proof(tx_w_proof) == [
            freezer_env.tx_hash
        ]

        tip_hash = client.get_tip_header()["hash"]
        dao_max_int = ChainAsserter(client).assert_inv_chain_09_dao_withdraw(
            {"tx_hash": freezer_env.dao_tx_hash, "index": "0x0"}, tip_hash
        )
        assert dao_max_int > 0

        # 2. FINAL STEP: trigger FIND-CH-02 panic on get_block_economic_state(frozen).
        log_offset = len(freezer_env.sentinel.read_log())
        panicked = False
        try:
            raw_resp = client.call_raw(
                {
                    "id": 99,
                    "jsonrpc": "2.0",
                    "method": "get_block_economic_state",
                    "params": [h_tx],
                },
                timeout=10.0,
            )
            assert raw_resp.status_code >= 500, (
                f"Expected FIND-CH-02 panic/5xx for frozen get_block_economic_state, "
                f"got HTTP {raw_resp.status_code}: {raw_resp.text[:200]}"
            )
            panicked = True
        except requests.exceptions.RequestException:
            panicked = True
        assert panicked
        wait_until(
            lambda: _has_exact_find_ch_02_panic(
                freezer_env.sentinel.read_log()[log_offset:]
            ),
            timeout=5.0,
            interval=0.05,
            desc="FIND-CH-02 exact single-event get_cellbase panic logged in node.log",
        )
