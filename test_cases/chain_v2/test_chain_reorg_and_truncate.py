# pylint: disable=too-many-lines
"""Domain 1 (FG-CHAIN-03 / 1.B.3) dual-node fork, Reorg, NC-Max DAA, side-chain & truncate suite.

Covers the exact 34 L1 Core atomic test points assigned to `FG-CHAIN-03` (`1.B.3`) in
`docs/test-design/domains/chain.md`:
- `CBH-*` (10): `CBH-OUT-14`..`16`, `CBH-OUT-20`, `CBH-ST-01`..`05`, `CBH-ST-07`
- `CPD-*` (9): `CPD-OUT-07`, `CPD-OUT-15`, `CPD-OUT-26`, `CPD-ST-01`..`06`
- `CES-*` (5): `CES-OUT-05`, `CES-OUT-17`, `CES-ST-01`..`03`
- `CMM-*` (10): `CMM-OUT-08`, `CMM-OUT-17`, `CMM-OUT-18`, `CMM-OUT-22`, `CMM-ST-01`..`06`

Known CKB upstream bugs explicitly locked with `@pytest.mark.known_ckb_bug(...)`:
- `FIND-CH-03` (`chain/src/verify.rs`, `store/src/transaction.rs`): on CKB 0.211.0, a
  side-chain epoch head does not overwrite the canonical epoch-number index, and a
  cross-epoch Reorg or `truncate` deletes the detached epoch index, so
  `get_epoch_by_number` returns `null` for that detached epoch.
- `FIND-CH-04` (`chain/src/verify.rs:886-888,262-272`; `util/indexer-sync/src/lib.rs:149-182`):
  `truncate` leaves detached blocks & `ext.verified=Some(true)` in RocksDB (blocking
  resubmission with `Ok(false)`) and stalls Indexer/RichIndexer until `old_tip + 1`.
- `FIND-CH-10` (`rpc/src/module/chain.rs`): on CKB 0.211.0, `verify_transaction*_proof`
  checks `is_main_chain` and rejects proofs against detached fork blocks with
  `-32602` / `Cannot find block ... on the main chain`.
- `FIND-CH-11` (`rpc/src/module/experiment.rs:114-130,250-295`; `data_loader_wrapper.rs:131-133`):
  `calculate_dao_maximum_withdraw(WithdrawingHeaderHash)` omits `is_main_chain` check,
  succeeding on detached side-chain/truncated headers while `WithdrawingOutPoint` rejects.
"""

from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass
from fractions import Fraction
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import uuid

import pytest
import requests
import toml

from framework.chain_asserter import (
    ChainAsserter,
    ChainReconcileOptions,
    assert_block_filter_schema,
    assert_block_template_schema,
    assert_block_view_schema,
    assert_blockchain_info_schema,
    assert_deployments_info_schema,
    assert_economic_state_schema,
    assert_epoch_view_schema,
    assert_header_view_schema,
    assert_live_cell_schema,
    assert_wire_h256,
    assert_wire_hex_bytes,
    assert_wire_hex_uint,
    compact_to_difficulty,
)
from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.chain_builder import (
    DaoWithdrawP1Params,
    DevGenesisContext,
    InputCell,
    OutputSpec,
    PureBlockBuildOptions,
    SHANNON_PER_CKB,
    SideChainBlockOptions,
    TxBuildParams,
    build_block_from_template_pure,
    build_dao_deposit_tx,
    build_dao_withdraw_p1_tx,
    build_side_chain_block,
    build_transfer_tx,
    calc_extra_hash,
    calc_header_hash,
    calc_proposals_hash,
    calc_transactions_root,
    calc_tx_hash,
    connect_nodes,
    disconnect_nodes,
    discover_dao_context,
    discover_dev_context,
    generate_block_with_template_pure,
    make_output_cell_input,
    mine_block_pure,
    mine_empty_blocks,
    mine_tx_to_state,
    pack_epoch_number_with_fraction,
    proposal_short_id,
    submit_block_without_verify,
    unpack_block,
    wait_tx_pool_synced,
    wait_until,
    write_custom_chain_spec,
)
from framework.light_fixture import (
    LightDevNode,
    LightNodeOptions,
    PortInUseError,
    assert_jsonrpc_error,
    assert_jsonrpc_result,
    find_free_port,
    wait_rpc_ready,
)
from framework.subscription_client import TcpSubscriptionClient, WsSubscriptionClient
from framework.test_node import CkbNode, CkbNodeConfigPath
from framework.tx_pool_asserter import assert_tx_schema
from framework.util import get_project_root
from test_cases.chain_v2.conftest import CustomNodeSpec

pytestmark = [pytest.mark.l1_core, pytest.mark.domain_chain]

_UNKNOWN_H256 = "0x" + "6c" * 32
_TAU = 2
_MAX_EPOCH_LENGTH = 1800
_MIN_EPOCH_LENGTH = 300
_MS_PER_SEC = 1000
_U256_MAX = (1 << 256) - 1


# ---------------------------------------------------------------------------
# 1. Pure Math Oracles (NC-Max DAA, `spec/src/consensus.rs:855-963`)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DaaEpochInputs:  # pylint: disable=too-many-instance-attributes
    """Inputs to independent NC-Max DAA `next_epoch_ext` oracle."""

    last_epoch_length: int
    last_compact_target: int
    last_uncles_count: int
    epoch_duration_ms: int
    previous_epoch_hash_rate: int
    epoch_duration_target_s: int
    orphan_rate_target: Tuple[int, int] = (1, 40)


def _ckb_difficulty_to_compact(difficulty: int) -> int:
    """Bit-exact port of `util/types/src/utilities/difficulty.rs:83-155`."""
    assert difficulty >= 1, f"difficulty must be >= 1, got {difficulty}"
    target = _U256_MAX if difficulty == 1 else (1 << 256) // difficulty
    bits = target.bit_length()
    exponent = (bits + 7) // 8
    if exponent <= 3:
        mantissa = target << (8 * (3 - exponent))
    else:
        mantissa = target >> (8 * (exponent - 3))
    return (exponent << 24) | (mantissa & 0x00FFFFFF)


def _calc_genesis_hash_rate(
    genesis_compact_target: int,
    genesis_epoch_length: int,
    epoch_duration_target_s: int,
    orphan_rate_target: Tuple[int, int] = (1, 40),
) -> int:
    """Bit-exact port of `build_genesis_epoch_ext` (`spec/src/consensus.rs:215-241`)."""
    o_num, o_den = orphan_rate_target
    genesis_orphan_count = (genesis_epoch_length * o_num) // o_den
    return (
        compact_to_difficulty(genesis_compact_target)
        * (genesis_epoch_length + genesis_orphan_count)
    ) // epoch_duration_target_s


def _bounding_hash_rate(last_hr: int, prev_hr: int) -> int:
    if prev_hr == 0:
        return last_hr
    lower = prev_hr // _TAU
    if last_hr < lower:
        return lower
    upper = prev_hr * _TAU
    if last_hr > upper:
        return upper
    return last_hr


def _bounding_epoch_length(raw_length: int, last_length: int) -> Tuple[int, bool]:
    max_len = min(_MAX_EPOCH_LENGTH, last_length * _TAU)
    min_len = max(_MIN_EPOCH_LENGTH, last_length // _TAU)
    if raw_length > max_len:
        return max_len, True
    if raw_length < min_len:
        return min_len, True
    return raw_length, False


def _calc_daa_next_length(
    inp: DaaEpochInputs, last_duration: int, o_ideal: Fraction, last_orphan: Fraction
) -> Tuple[int, bool]:
    if inp.last_uncles_count == 0:
        return min(_MAX_EPOCH_LENGTH, inp.last_epoch_length * _TAU), True
    num = (
        o_ideal
        * (last_orphan + 1)
        * inp.epoch_duration_target_s
        * inp.last_epoch_length
    )
    den = last_orphan * (o_ideal + 1) * last_duration
    return _bounding_epoch_length(int(num // den), inp.last_epoch_length)


def _calc_daa_diff_denominator(
    inp: DaaEpochInputs,
    last_duration: int,
    next_len: int,
    bound: bool,
) -> Fraction:
    o_ideal = Fraction(inp.orphan_rate_target[0], inp.orphan_rate_target[1])
    last_orphan = Fraction(inp.last_uncles_count, inp.last_epoch_length)
    if not bound:
        return (o_ideal + 1) * next_len
    if last_orphan == 0:
        return Fraction(next_len, 1)
    est_recip_raw = (
        (last_orphan + 1) * inp.epoch_duration_target_s * inp.last_epoch_length
    ) / (last_orphan * last_duration * next_len)
    est_recip = max(Fraction(0, 1), est_recip_raw - 1)
    if est_recip == 0:
        return (o_ideal + 1) * next_len
    return (Fraction(1, 1) / est_recip + 1) * next_len


def _calc_daa_next_epoch_oracle(inp: DaaEpochInputs) -> Tuple[int, int, int]:
    """Independent port of NC-Max DAA (`spec/src/consensus.rs:855-963`).

    Returns `(next_epoch_length, next_compact_target, adjusted_last_epoch_hash_rate)`.
    """
    last_diff = compact_to_difficulty(inp.last_compact_target)
    last_duration = max(inp.epoch_duration_ms // _MS_PER_SEC, 1)
    last_hr = (
        last_diff * (inp.last_epoch_length + inp.last_uncles_count)
    ) // last_duration
    adjusted_hr = max(_bounding_hash_rate(last_hr, inp.previous_epoch_hash_rate), 1)
    o_ideal = Fraction(inp.orphan_rate_target[0], inp.orphan_rate_target[1])
    last_orphan = Fraction(inp.last_uncles_count, inp.last_epoch_length)

    next_len, bound = _calc_daa_next_length(inp, last_duration, o_ideal, last_orphan)
    diff_num = Fraction(adjusted_hr * inp.epoch_duration_target_s, 1)
    diff_den = _calc_daa_diff_denominator(inp, last_duration, next_len, bound)
    next_diff = int(diff_num // diff_den) if diff_num > diff_den else 1
    return next_len, _ckb_difficulty_to_compact(next_diff), adjusted_hr


# ---------------------------------------------------------------------------
# 2. Managed Restartable / Multi-Backend / WS-TCP Node Helper (Zero Bare Sleep)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ManagedNodeSpec:  # pylint: disable=too-many-instance-attributes
    """Launch options for an isolated restartable CKB dev node."""

    name: str = "chain_managed"
    premine_blocks: int = 0
    backend: str = "indexer"
    poll_interval: Optional[int] = None
    enable_ws: bool = False
    enable_tcp: bool = False
    spec_overrides: Optional[Dict[str, Any]] = None
    ckb_config_overrides: Optional[Dict[str, Any]] = None
    wait_indexer: bool = True
    ready_timeout: float = 25.0


def _allocate_distinct_port(used_ports: set) -> int:
    port = find_free_port("127.0.0.1")
    while port in used_ports:
        port = find_free_port("127.0.0.1")
    used_ports.add(port)
    return port


def _probe_ws_ready(host: str, port: int) -> bool:
    try:
        resp = requests.get(f"http://{host}:{port}/ping", timeout=0.5)
        return resp.status_code == 200 and resp.text.strip() == "pong"
    except requests.RequestException:
        return False


def _probe_tcp_ready(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def _wait_indexer_tip(
    rpc: Any,
    target_number: int,
    target_hash: Optional[str] = None,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Poll `get_indexer_tip` until synced to `(target_number, target_hash)`."""
    expected_h = target_hash.lower() if target_hash is not None else None
    matched: Dict[str, Any] = {}

    def _ready() -> bool:
        resp = rpc.call_full("get_indexer_tip", [], timeout=1.0)
        tip = resp.get("result")
        if not isinstance(tip, dict):
            return False
        num = int(tip["block_number"], 16)
        is_match = (
            (num == target_number and tip["block_hash"].lower() == expected_h)
            if expected_h is not None
            else (num >= target_number)
        )
        if is_match:
            matched["tip"] = tip
        return is_match

    wait_until(
        _ready,
        timeout=timeout,
        interval=0.05,
        desc=f"indexer tip ({target_number}, {expected_h})",
    )
    return matched["tip"]


def _diagnose_block_filter_timeout(
    rpc: Any, target_h: str, node: Optional[CkbNode]
) -> str:
    """Collect tip, highest built filter height, and node.log tail on filter timeout."""
    parts: List[str] = [f"target_hash={target_h}"]
    try:
        tip = rpc.get_tip_header("0x1")
        tip_num = int(tip["number"], 16)
        parts.append(f"tip={tip_num} ({tip['hash']})")
        highest = -1
        for h_num in range(tip_num, -1, -1):
            blk_h = rpc.get_block_hash(hex(h_num))
            if blk_h and isinstance(rpc.get_block_filter(blk_h), dict):
                highest = h_num
                break
        parts.append(f"highest_built_filter_height={highest}")
    except Exception as exc:  # pylint: disable=broad-exception-caught
        parts.append(f"rpc_diag_err={exc!r}")
    if node is not None:
        log_path = Path(node.ckb_dir) / "node.log"
        if log_path.is_file():
            tail = [
                line
                for line in log_path.read_text(
                    encoding="utf-8", errors="ignore"
                ).splitlines()
                if "block_filter" in line.lower() or "verify block" in line.lower()
            ][-10:]
            if tail:
                parts.append("log_tail=\n" + "\n".join(tail))
    return "; ".join(parts)


def _wait_block_filter_tip(
    rpc: Any,
    expected_hash: Optional[str] = None,
    timeout: float = 15.0,
    node: Optional[CkbNode] = None,
) -> Dict[str, Any]:
    """Poll `get_block_filter` until background Filter service catches up."""
    found: Dict[str, Any] = {}

    def _ready() -> bool:
        target_h = expected_hash or rpc.get_tip_header()["hash"]
        flt = rpc.get_block_filter(target_h)
        if isinstance(flt, dict):
            found["flt"] = flt
            return True
        return False

    try:
        wait_until(_ready, timeout=timeout, interval=0.05, desc="block filter catchup")
    except TimeoutError as exc:
        target_h = expected_hash or "<tip>"
        diag = _diagnose_block_filter_timeout(rpc, target_h, node)
        raise TimeoutError(f"{exc} [{diag}]") from exc
    return found["flt"]


def _is_port_listening(port: int, host: str = "127.0.0.1") -> bool:
    """Return True only if a socket is actively listening (ignores TCP TIME_WAIT)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex((host, port)) == 0


class ManagedChainNode(LightDevNode):  # pylint: disable=too-many-instance-attributes
    """`LightDevNode` subclass supporting in-place restart, RichIndexer, and WS/TCP."""

    def __init__(self, spec: ManagedNodeSpec, stack: ExitStack) -> None:
        self.spec = spec
        self.ws_port: Optional[int] = None
        self.tcp_port: Optional[int] = None
        config_path = self._build_config_path(stack, spec.spec_overrides)
        options = LightNodeOptions(
            name=spec.name,
            premine_blocks=spec.premine_blocks,
            ckb_config_overrides=spec.ckb_config_overrides,
            wait_indexer=spec.wait_indexer and spec.backend != "none",
            ready_timeout=spec.ready_timeout,
            config_path=config_path,
        )
        super().__init__(options=options)

    @staticmethod
    def _build_config_path(
        stack: ExitStack, spec_overrides: Optional[Dict[str, Any]]
    ) -> CkbNodeConfigPath:
        base = CkbNodeConfigPath.CURRENT_TEST
        if not spec_overrides:
            return base
        root = Path(get_project_root())
        rel_dir = Path("tmp") / "chain_reorg_specs" / f"spec_{uuid.uuid4().hex[:10]}"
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

    def _run_cmd(self) -> List[str]:
        cmd = ["./ckb", "run"]
        if self.spec.backend == "indexer":
            cmd.append("--indexer")
        elif self.spec.backend == "rich_indexer":
            cmd.append("--rich-indexer")
        cmd.append("--skip-spec-check")
        return cmd

    def _patch_toml(self) -> None:
        assert self.node is not None
        cfg = toml.load(self.node.ckb_toml_path)
        rpc_sec = cfg.setdefault("rpc", {})
        mods = [
            mod
            for mod in rpc_sec.get("modules", [])
            if mod not in ("Indexer", "RichIndexer")
        ]
        if (self.spec.enable_ws or self.spec.enable_tcp) and "Subscription" not in mods:
            mods.append("Subscription")
        rpc_sec["modules"] = mods
        self.node.ckb_config["ckb_rpc_modules"] = list(mods)

        used = {self.rpc_port, self.p2p_port}
        if self.spec.enable_ws:
            self.ws_port = _allocate_distinct_port(used)
            rpc_sec["ws_listen_address"] = f"127.0.0.1:{self.ws_port}"
        else:
            rpc_sec.pop("ws_listen_address", None)
        if self.spec.enable_tcp:
            self.tcp_port = _allocate_distinct_port(used)
            rpc_sec["tcp_listen_address"] = f"127.0.0.1:{self.tcp_port}"
        else:
            rpc_sec.pop("tcp_listen_address", None)

        idx_sec: Dict[str, Any] = dict(cfg.get("indexer_v2", {}))
        if self.spec.poll_interval is not None:
            idx_sec["poll_interval"] = self.spec.poll_interval
        if self.spec.backend == "rich_indexer":
            sqlite_path = (
                Path(self.node.ckb_dir)
                / "data"
                / "indexer"
                / "sqlite"
                / f"rich_{uuid.uuid4().hex[:8]}.db"
            )
            sqlite_path.parent.mkdir(parents=True, exist_ok=True)
            idx_sec["rich_indexer"] = {"db_type": "sqlite", "store": str(sqlite_path)}
        if idx_sec:
            cfg["indexer_v2"] = idx_sec
        Path(self.node.ckb_toml_path).write_text(toml.dumps(cfg), encoding="utf-8")

    def _launch_child(self) -> None:
        assert self.node is not None
        for extra_port in (self.ws_port, self.tcp_port):
            if extra_port is not None and _is_port_listening(extra_port):
                raise PortInUseError(f"Port 127.0.0.1:{extra_port} already in use")
        log_path = Path(self.node.ckb_dir) / "node.log"
        # pylint: disable=consider-using-with
        self._log_file = open(log_path, "ab")
        self._process = subprocess.Popen(
            self._run_cmd(),
            cwd=self.node.ckb_dir,
            stdout=self._log_file,
            stderr=subprocess.STDOUT,
        )
        self.node.ckb_pid = self._process.pid

    def _wait_ready_all(self, wait_indexer: bool) -> None:
        assert self.node is not None
        wait_rpc_ready(
            self.node,
            timeout=self.options.ready_timeout,
            process=self._process,
            expected_p2p_port=self.p2p_port,
        )
        if self.ws_port is not None:
            ws_p = self.ws_port
            wait_until(
                lambda: _probe_ws_ready("127.0.0.1", ws_p),
                timeout=self.options.ready_timeout,
                interval=0.05,
                desc=f"WS port {ws_p} ready",
            )
        if self.tcp_port is not None:
            tcp_p = self.tcp_port
            wait_until(
                lambda: _probe_tcp_ready("127.0.0.1", tcp_p),
                timeout=self.options.ready_timeout,
                interval=0.05,
                desc=f"TCP port {tcp_p} ready",
            )
        if wait_indexer and self.spec.backend != "none":
            tip = self.node.getClient().get_tip_header()
            _wait_indexer_tip(
                self.node.getClient(),
                int(tip["number"], 16),
                tip["hash"],
                timeout=self.options.ready_timeout,
            )

    def _start_once(self) -> CkbNode:
        assert self.node is not None
        self._assert_ports_available()
        os.makedirs(self.node.ckb_dir, exist_ok=False)
        self._owns_node_dir = True
        self.node.prepare(other_ckb_config=dict(self._overrides))
        self._patch_toml()
        self._launch_child()
        self._wait_ready_all(wait_indexer=False)
        if self.options.premine_blocks > 0:
            mine_empty_blocks(
                self.node.getClient(),
                self.options.premine_blocks,
                timeout=self.options.ready_timeout,
            )
        if self.options.wait_indexer and self.spec.backend != "none":
            tip = self.node.getClient().get_tip_header()
            _wait_indexer_tip(
                self.node.getClient(),
                int(tip["number"], 16),
                tip["hash"],
                timeout=self.options.ready_timeout,
            )
        return self.node

    def restart_in_place(self, wait_indexer: bool = True) -> None:
        """Gracefully SIGTERM and relaunch the node on its existing data dir & ports."""
        assert self.node is not None
        self._terminate_process()
        self.node.ckb_pid = -1
        self._close_log_file()
        wait_until(
            lambda: not _is_port_listening(self.rpc_port, self.rpc_host)
            and not _is_port_listening(self.p2p_port, "127.0.0.1"),
            timeout=10.0,
            interval=0.05,
            desc="listeners closed after graceful SIGTERM",
        )
        self._launch_child()
        self._wait_ready_all(wait_indexer=wait_indexer)


# ---------------------------------------------------------------------------
# 3. Shared Pure Helpers (<= 5 args per .pylintrc)
# ---------------------------------------------------------------------------


def _split_wallet_cells(
    rpc: Any, dev_ctx: DevGenesisContext, count: int = 8, chunk_ckb: int = 100_000
) -> Tuple[InputCell, ...]:
    """Split genesis account1 cell into `count` reusable secp256k1 UTXOs."""
    lock = dev_ctx.account1_cell.lock
    chunk_cap = chunk_ckb * SHANNON_PER_CKB
    fee = 10_000
    change = dev_ctx.account1_cell.capacity - count * chunk_cap - fee
    outputs = [OutputSpec(chunk_cap, lock) for _ in range(count)]
    outputs.append(OutputSpec(change, lock))
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            fee=fee,
            outputs=outputs,
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx_hash = rpc.send_transaction(split_tx, "passthrough")
    assert tx_hash == calc_tx_hash(split_tx)
    mine_tx_to_state(rpc, tx_hash, "committed")
    return tuple(make_output_cell_input(split_tx, idx) for idx in range(count))


def _make_simple_tx(
    dev_ctx: DevGenesisContext,
    src_cell: InputCell,
    fee: int = 5_000,
    data_hex: str = "0x",
    out_lock: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    lock = dict(out_lock or src_cell.lock)
    return build_transfer_tx(
        TxBuildParams(
            inputs=[src_cell],
            fee=fee,
            outputs=[OutputSpec(src_cell.capacity - fee, lock, None, data_hex)],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )


def _strip_block_for_submit(block_view: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a `BlockView` dict into a `submit_block` payload (no `hash` fields)."""
    return {
        "header": {k: v for k, v in block_view["header"].items() if k != "hash"},
        "uncles": [
            {
                "header": {k: v for k, v in u["header"].items() if k != "hash"},
                "proposals": list(u["proposals"]),
            }
            for u in block_view["uncles"]
        ],
        "transactions": [
            {k: v for k, v in tx.items() if k != "hash"}
            for tx in block_view["transactions"]
        ],
        "proposals": list(block_view["proposals"]),
        "extension": block_view.get("extension"),
    }


def _kick_stalled_peer_sync(src_rpc: Any, dst_rpc: Any) -> None:
    """Reconnect a stalled peer pair so CKB Sync immediately exchanges GetHeaders."""
    src_info = src_rpc.local_node_info()
    dst_info = dst_rpc.local_node_info()
    src_id = src_info["node_id"]
    dst_id = dst_info["node_id"]
    src_addr = src_info["addresses"][0]["address"].replace("0.0.0.0", "127.0.0.1")
    dst_rpc.call_full("remove_node", [src_id], timeout=2.0)
    src_rpc.call_full("remove_node", [dst_id], timeout=2.0)
    wait_until(
        lambda: all(p.get("node_id") != src_id for p in dst_rpc.get_peers())
        and all(p.get("node_id") != dst_id for p in src_rpc.get_peers()),
        timeout=3.0,
        interval=0.05,
        desc="stalled sync peer disconnect",
    )
    dst_rpc.call_full("add_node", [src_id, src_addr], timeout=2.0)


def _wait_synced_to_tip(
    src_rpc: Any, dst_rpc: Any, timeout: float = 20.0
) -> Tuple[int, str]:
    """Wait until `dst_rpc` tip & tx_pool match `src_rpc` tip (reconnecting if stalled)."""
    src_tip = src_rpc.get_tip_header()
    target_num = int(src_tip["number"], 16)
    target_hash = src_tip["hash"]
    stall: Dict[str, Any] = {
        "last_hash": None,
        "last_progress": time.monotonic(),
        "kicks": 0,
    }

    def _ready() -> bool:
        now = time.monotonic()
        dst_tip = dst_rpc.get_tip_header()
        if dst_tip["hash"] != stall["last_hash"]:
            stall["last_hash"] = dst_tip["hash"]
            stall["last_progress"] = now
        if dst_tip["hash"] != target_hash:
            if stall["kicks"] < 2 and now - stall["last_progress"] >= 4.0:
                stall["kicks"] += 1
                stall["last_progress"] = now
                try:
                    _kick_stalled_peer_sync(src_rpc, dst_rpc)
                except (requests.RequestException, TimeoutError, KeyError, IndexError):
                    pass
            return False
        pool = dst_rpc.tx_pool_info()
        return pool["tip_hash"] == target_hash

    wait_until(
        _ready,
        timeout=timeout,
        interval=0.05,
        desc=f"peer sync to #{target_num} ({target_hash[:10]})",
    )
    return target_num, target_hash


def _build_child_block_on_fork(
    parent_blk: Dict[str, Any],
    nonce_hex: str,
    dao_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a minimal valid-shape child block descending from a fork block dict."""
    parent_hdr = parent_blk["header"]
    parent_hash = calc_header_hash(parent_hdr)
    next_num = int(parent_hdr["number"], 16) + 1
    epoch_val = int(parent_hdr["epoch"], 16)
    ep_num = epoch_val & ((1 << 24) - 1)
    ep_idx = (epoch_val >> 24) & ((1 << 16) - 1)
    ep_len = (epoch_val >> 40) & ((1 << 16) - 1)
    next_epoch = pack_epoch_number_with_fraction(ep_num, ep_idx + 1, ep_len)

    cellbase = deepcopy(parent_blk["transactions"][0])
    cellbase.pop("hash", None)
    cellbase["inputs"][0]["since"] = hex(next_num)
    txs = [cellbase]
    ext = parent_blk.get("extension")
    return {
        "header": {
            "version": parent_hdr["version"],
            "compact_target": parent_hdr["compact_target"],
            "timestamp": hex(int(parent_hdr["timestamp"], 16) + 1000),
            "number": hex(next_num),
            "epoch": hex(next_epoch),
            "parent_hash": parent_hash,
            "transactions_root": calc_transactions_root(txs),
            "proposals_hash": calc_proposals_hash([]),
            "extra_hash": calc_extra_hash([], ext),
            "dao": dao_override or parent_hdr["dao"],
            "nonce": nonce_hex,
        },
        "uncles": [],
        "transactions": txs,
        "proposals": [],
        "extension": ext,
    }


def _flip_dao_hex(dao_hex: str) -> str:
    """Return a valid-length 32B hex DAO string guaranteed to differ from `dao_hex`."""
    raw = bytearray(bytes.fromhex(dao_hex[2:]))
    raw[0] ^= 0xFF
    return "0x" + raw.hex()


def _mine_explicit_block(
    rpc: Any,
    extra_txs: Sequence[Dict[str, Any]] = (),
    extra_proposals: Sequence[str] = (),
    nonce: str = "0x0",
) -> str:
    """Mine a single block containing explicit txs & proposals (ignoring pool)."""
    return mine_block_pure(
        rpc,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_transactions=extra_txs,
            extra_proposals=extra_proposals,
            nonce=nonce,
        ),
    )


def _in_pool_hashes(rpc: Any) -> set:
    raw = rpc.get_raw_tx_pool(False)
    return set(raw["pending"]) | set(raw["proposed"])


# ---------------------------------------------------------------------------
# Test 1: Side-Chain Fork Isolation, Median Time, P2P Locality & CMM-OUT-08 (6 IDs)
# ---------------------------------------------------------------------------


def _assert_canonical_8_rpcs_equal(rpc_a: Any, rpc_b: Any, tip_num: int) -> None:
    assert rpc_a.get_tip_block_number() == rpc_b.get_tip_block_number() == tip_num
    assert rpc_a.get_tip_header("0x1") == rpc_b.get_tip_header("0x1")
    assert rpc_a.get_tip_header("0x0") == rpc_b.get_tip_header("0x0")
    for height in range(tip_num + 1):
        h_hex = hex(height)
        blk_hash = rpc_a.get_block_hash(h_hex)
        assert blk_hash == rpc_b.get_block_hash(h_hex)
        assert rpc_a.get_header(blk_hash, "0x1") == rpc_b.get_header(blk_hash, "0x1")
        assert rpc_a.get_header(blk_hash, "0x0") == rpc_b.get_header(blk_hash, "0x0")
        assert rpc_a.get_header_by_number(h_hex, "0x1") == rpc_b.get_header_by_number(
            h_hex, "0x1"
        )
        assert rpc_a.get_block(blk_hash, "0x2", False) == rpc_b.get_block(
            blk_hash, "0x2", False
        )
        assert rpc_a.get_block(blk_hash, "0x0", False) == rpc_b.get_block(
            blk_hash, "0x0", False
        )
        assert rpc_a.get_block_by_number(h_hex, "0x2", False) == (
            rpc_b.get_block_by_number(h_hex, "0x2", False)
        )
        assert rpc_a.get_block_filter(blk_hash) == rpc_b.get_block_filter(blk_hash)


def _assert_fork_block_mutual_exclusion(rpc: Any, tip_num: int, tip_hash: str) -> None:
    """Verify `CBH-OUT-14`: canonical & unknown hashes return None from `get_fork_block`."""
    candidates = (
        rpc.get_block_hash("0x0"),
        rpc.get_block_hash(hex(tip_num // 2)),
        tip_hash,
        _UNKNOWN_H256,
    )
    for blk_h in candidates:
        for verb in ("0x0", "0x2", None):
            assert rpc.get_fork_block(blk_h, verb) is None


def _submit_and_verify_side_chain_pair(
    rpc_a: Any, tip_num: int, tip_hash: str, tx_fork: Dict[str, Any]
) -> Tuple[str, Dict[str, Any], str]:
    """Verify `CBH-OUT-15`, `CBH-OUT-16` & `CMM-OUT-08` on a local side-chain + bad-DAO block."""
    parent_hash = rpc_a.get_block_hash(hex(tip_num - 1))
    side_blk = build_side_chain_block(
        rpc_a,
        parent_hash,
        SideChainBlockOptions(nonce="0xf04c1", extra_transactions=[tx_fork]),
    )
    fork_hash = assert_wire_h256(rpc_a.submit_block("0x0", side_blk), "side_block_hash")
    assert fork_hash != tip_hash and rpc_a.get_tip_header()["hash"] == tip_hash

    fork_default = assert_block_view_schema(
        rpc_a.get_fork_block(fork_hash, None), fork_hash
    )
    fork_v2 = assert_block_view_schema(
        rpc_a.get_fork_block(fork_hash, "0x2"), fork_hash
    )
    assert fork_default == fork_v2
    tx_fork_hash = calc_tx_hash(tx_fork)
    assert any(tx["hash"] == tx_fork_hash for tx in fork_v2["transactions"])

    # CBH-OUT-16: v=0 Molecule binary round-trip matches v=2 field-for-field.
    fork_raw = assert_wire_hex_bytes(
        rpc_a.get_fork_block(fork_hash, "0x0"), "get_fork_block(0x0)"
    )
    decoded_fork = unpack_block(fork_raw, include_hashes=True)
    assert decoded_fork == fork_v2
    assert calc_header_hash(decoded_fork["header"]) == fork_hash
    ChainAsserter(rpc_a).assert_inv_chain_03_fork_isolation(fork_hash, [tx_fork_hash])

    # CMM-OUT-08: side-chain enters CandidateUncles; bad-DAO side block accepted (deferred).
    wait_until(
        lambda: any(
            u["hash"] == fork_hash for u in rpc_a.get_block_template()["uncles"]
        ),
        timeout=10.0,
        interval=0.05,
        desc="side-chain block appeared in get_block_template().uncles",
    )
    bad_dao_side = build_side_chain_block(
        rpc_a,
        parent_hash,
        SideChainBlockOptions(
            nonce="0xbad001",
            dao=_flip_dao_hex(side_blk["header"]["dao"]),
            recalc_dao=False,
        ),
    )
    bad_dao_hash = assert_wire_h256(
        rpc_a.submit_block("0x0", bad_dao_side), "bad_dao_side_hash"
    )
    assert rpc_a.get_tip_header()["hash"] == tip_hash
    assert rpc_a.get_fork_block(bad_dao_hash, "0x2") is not None
    return fork_hash, fork_v2, bad_dao_hash


# TEST-MAP: CBH-OUT-14
# TEST-MAP: CBH-OUT-15
# TEST-MAP: CBH-OUT-16
# TEST-MAP: CBH-ST-07
# TEST-MAP: CES-OUT-17
# TEST-MAP: CMM-OUT-08
@pytest.mark.atomic_ids(
    "CBH-OUT-14",
    "CBH-OUT-15",
    "CBH-OUT-16",
    "CBH-ST-07",
    "CES-OUT-17",
    "CMM-OUT-08",
)
def test_side_chain_fork_isolation_median_and_p2p_locality(
    chain_dual_nodes: Callable[..., Tuple[CkbNode, CkbNode]],
) -> None:
    """Verify `get_fork_block` mutual exclusion, v=0 Molecule, P2P locality & uncle median."""
    # Sync A & B step-by-step up to height `tip-1` before disconnecting so that when B
    # reconnects after A's local fork submission it syncs only 1 canonical block (avoiding
    # CKB upstream `block-filter/src/filter.rs:58-63` where `borrow_and_update()` after
    # `build_filter_data()` can swallow the final `notify_new_block` of a multi-block IBD burst).
    node_a, node_b = chain_dual_nodes(
        spec=CustomNodeSpec(name="side_locality", premine_blocks=6), connect=True
    )
    rpc_a, rpc_b = node_a.getClient(), node_b.getClient()
    dev_ctx = discover_dev_context(rpc_a)
    tx_fork = _make_simple_tx(
        dev_ctx,
        _split_wallet_cells(rpc_a, dev_ctx, count=2)[0],
        fee=5_000,
        data_hex="0xf04c",
    )

    _mine_explicit_block(
        rpc_a, extra_proposals=[proposal_short_id(calc_tx_hash(tx_fork))]
    )
    _wait_synced_to_tip(rpc_a, rpc_b)
    mine_empty_blocks(rpc_a, 1)
    _wait_synced_to_tip(rpc_a, rpc_b)
    _wait_block_filter_tip(rpc_a, rpc_a.get_tip_header("0x1")["hash"], node=node_a)
    _wait_block_filter_tip(rpc_b, rpc_a.get_tip_header("0x1")["hash"], node=node_b)

    # Disconnect before mining canonical tip and submitting local side-chain blocks on A.
    disconnect_nodes(node_a, node_b)
    mine_empty_blocks(rpc_a, 1)
    tip_num = rpc_a.get_tip_block_number()
    tip_hash = rpc_a.get_tip_header("0x1")["hash"]

    _assert_fork_block_mutual_exclusion(rpc_a, tip_num, tip_hash)
    fork_hash, fork_v2, bad_dao_hash = _submit_and_verify_side_chain_pair(
        rpc_a, tip_num, tip_hash, tx_fork
    )

    # CBH-ST-07: reconnect B to A -> B syncs canonical 0..=tip identically, without A's local fork.
    connect_nodes(node_a, node_b, wait_sync=True, timeout=20.0)
    _wait_synced_to_tip(rpc_a, rpc_b)
    _wait_block_filter_tip(rpc_a, tip_hash, node=node_a)
    _wait_block_filter_tip(rpc_b, tip_hash, node=node_b)
    _assert_canonical_8_rpcs_equal(rpc_a, rpc_b, tip_num)
    assert rpc_a.get_fork_block(fork_hash, "0x2") is not None
    assert rpc_b.get_fork_block(fork_hash, "0x2") is None
    assert rpc_b.get_fork_block(bad_dao_hash, "0x2") is None

    # CES-OUT-17: get_block_median_time returns null for unknown, side-chain, and included uncle.
    uncle_blk_h = mine_block_pure(
        rpc_a,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            include_uncles=False,
            extra_uncles=[fork_v2],
            nonce="0x11c1e",
        ),
    )
    assert [
        u["header"]["hash"]
        for u in assert_block_view_schema(
            rpc_a.get_block(uncle_blk_h, "0x2", False), uncle_blk_h
        )["uncles"]
    ] == [fork_hash]
    assert rpc_a.get_block_median_time(_UNKNOWN_H256) is None
    assert rpc_a.get_block_median_time(bad_dao_hash) is None
    assert rpc_a.get_block_median_time(fork_hash) is None


# ---------------------------------------------------------------------------
# Test 2: Orphan Pool Isolation for `get_live_cell` (`CPD-OUT-07`, 1 ID)
# ---------------------------------------------------------------------------


# TEST-MAP: CPD-OUT-07
@pytest.mark.atomic_ids("CPD-OUT-07")
def test_orphan_pool_isolation_for_get_live_cell(
    chain_dual_nodes: Callable[..., Tuple[CkbNode, CkbNode]],
) -> None:
    """CPD-OUT-07: `get_live_cell(include_tx_pool=true)` ignores orphan pool completely."""
    node_a, node_b = chain_dual_nodes(
        spec=CustomNodeSpec(name="orphan_iso", premine_blocks=6), connect=False
    )
    rpc_a, rpc_b = node_a.getClient(), node_b.getClient()
    dev_ctx = discover_dev_context(rpc_a)
    cells = _split_wallet_cells(rpc_a, dev_ctx, count=3)
    connect_nodes(node_a, node_b, wait_sync=True, timeout=20.0)
    _wait_synced_to_tip(rpc_a, rpc_b)

    parent_tx = _make_simple_tx(dev_ctx, cells[0], fee=5_000, data_hex="0x11")
    parent_hash = calc_tx_hash(parent_tx)
    parent_out = make_output_cell_input(parent_tx, 0)
    c_live = cells[1]

    # Orphan tx spends BOTH the unconfirmed parent_out AND confirmed c_live.
    orphan_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[parent_out, c_live],
            fee=8_000,
            outputs=[
                OutputSpec(
                    parent_out.capacity + c_live.capacity - 8_000,
                    c_live.lock,
                    None,
                    "0x0a0b",
                )
            ],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    orphan_hash = calc_tx_hash(orphan_tx)

    assert rpc_a.send_transaction(parent_tx, "passthrough") == parent_hash
    wait_until(
        lambda: parent_hash in set(rpc_b.get_raw_tx_pool(False)["pending"]),
        timeout=15.0,
        interval=0.05,
        desc="parent tx relayed to node B",
    )
    assert rpc_b.remove_transaction(parent_hash) is True
    assert rpc_a.send_transaction(orphan_tx, "passthrough") == orphan_hash
    wait_until(
        lambda: int(rpc_b.tx_pool_info()["orphan"], 16) >= 1,
        timeout=15.0,
        interval=0.05,
        desc="child tx entered node B orphan pool",
    )

    orp_out = assert_live_cell_schema(
        rpc_b.get_live_cell_with_include_tx_pool("0x0", orphan_hash, True, True)
    )
    assert orp_out["status"] == "unknown"
    live_in = assert_live_cell_schema(
        rpc_b.get_live_cell_with_include_tx_pool(
            hex(c_live.index), c_live.tx_hash, True, True
        )
    )
    assert live_in["status"] == "live" and live_in["block_hash"] is not None


# ---------------------------------------------------------------------------
# Test 3: `submit_block` Reorg Cascade & Deferred `InvalidDAO` Rejection (2 IDs)
# ---------------------------------------------------------------------------


def _assert_deferred_invalid_dao_rejection(rpc_a: Any, anchor_hash: str) -> None:
    """Verify `CMM-ST-02`: invalid-DAO side-chain accepted until Reorg rejects `-3`."""
    _mine_explicit_block(rpc_a, nonce="0x101")
    m2_hash = _mine_explicit_block(rpc_a, nonce="0x102")

    bad1 = build_side_chain_block(
        rpc_a,
        anchor_hash,
        SideChainBlockOptions(nonce="0xbad101", recalc_dao=True),
    )
    bad1["header"]["dao"] = _flip_dao_hex(bad1["header"]["dao"])
    bad1_hash = assert_wire_h256(rpc_a.submit_block("0x0", bad1), "bad1_hash")
    assert rpc_a.get_tip_header()["hash"] == m2_hash

    bad2 = _build_child_block_on_fork(bad1, nonce_hex="0xbad102")
    assert rpc_a.submit_block("0x0", bad2) != bad1_hash
    assert rpc_a.get_tip_header()["hash"] == m2_hash

    bad3 = _build_child_block_on_fork(bad2, nonce_hex="0xbad103")
    assert_jsonrpc_error(
        rpc_a.call_full("submit_block", ["0x0", bad3]), -3, "InvalidDAO"
    )
    assert rpc_a.get_tip_header()["hash"] == m2_hash

    # Once marked verified=Some(false), extending bad1 is also rejected.
    bad2_alt = _build_child_block_on_fork(bad1, nonce_hex="0xbad104")
    bad3_alt = _build_child_block_on_fork(bad2_alt, nonce_hex="0xbad105")
    rpc_a.call_full("submit_block", ["0x0", bad2_alt])
    assert_jsonrpc_error(rpc_a.call_full("submit_block", ["0x0", bad3_alt]), -3)
    assert rpc_a.get_tip_header()["hash"] == m2_hash


# TEST-MAP: CMM-ST-01
# TEST-MAP: CMM-ST-02
@pytest.mark.atomic_ids("CMM-ST-01", "CMM-ST-02")
def test_submit_block_reorg_and_deferred_invalid_dao_rejection(
    chain_dual_nodes: Callable[..., Tuple[CkbNode, CkbNode]],
) -> None:
    """Verify `submit_block` Reorg cascade (`CMM-ST-01`) & deferred InvalidDAO (`CMM-ST-02`)."""
    node_a, node_b = chain_dual_nodes(
        spec=CustomNodeSpec(name="submit_reorg", premine_blocks=6), connect=False
    )
    rpc_a, rpc_b = node_a.getClient(), node_b.getClient()
    dev_ctx = discover_dev_context(rpc_a)
    cells = _split_wallet_cells(rpc_a, dev_ctx, count=2)
    tx_a = _make_simple_tx(dev_ctx, cells[0], fee=6_000, data_hex="0xaa01")
    tx_a_hash = calc_tx_hash(tx_a)

    _mine_explicit_block(rpc_a, extra_proposals=[proposal_short_id(tx_a_hash)])
    mine_empty_blocks(rpc_a, 1)
    connect_nodes(node_a, node_b, wait_sync=True, timeout=20.0)
    _wait_synced_to_tip(rpc_a, rpc_b)
    disconnect_nodes(node_a, node_b)

    a1_hash = _mine_explicit_block(rpc_a, nonce="0xa1")
    a2_hash = _mine_explicit_block(rpc_a, extra_txs=[tx_a], nonce="0xa2")
    assert rpc_a.get_transaction(tx_a_hash)["tx_status"]["status"] == "committed"

    b_hashes = [_mine_explicit_block(rpc_b, nonce=f"0xb{i}") for i in range(1, 4)]
    b_payloads = [
        _strip_block_for_submit(rpc_b.get_block(h, "0x2", False)) for h in b_hashes
    ]

    # CMM-ST-01: submit B1 (< A2), B2 (== A2), B3 (> A2) sequentially onto node A.
    assert rpc_a.submit_block("0x0", b_payloads[0]) == b_hashes[0]
    assert rpc_a.get_tip_header()["hash"] == a2_hash
    wait_until(
        lambda: any(
            u["hash"] == b_hashes[0] for u in rpc_a.get_block_template()["uncles"]
        ),
        timeout=10.0,
        interval=0.05,
        desc="B1 appeared in CandidateUncles",
    )

    assert rpc_a.submit_block("0x0", b_payloads[1]) == b_hashes[1]
    assert rpc_a.get_tip_header()["hash"] == a2_hash
    assert rpc_a.submit_block("0x0", b_payloads[2]) == b_hashes[2]
    assert rpc_a.get_tip_header()["hash"] == b_hashes[2]
    assert rpc_a.get_fork_block(a1_hash, "0x2") is not None
    assert rpc_a.get_fork_block(a2_hash, "0x2") is not None

    wait_until(
        lambda: rpc_a.get_block_template()["parent_hash"] == b_hashes[2]
        and tx_a_hash in _in_pool_hashes(rpc_a),
        timeout=15.0,
        interval=0.05,
        desc="template switched to B3 and detached tx_a re-entered pool",
    )
    tpl_after = assert_block_template_schema(rpc_a.get_block_template())
    assert {u["hash"] for u in tpl_after["uncles"]} & {a1_hash, a2_hash}

    _assert_deferred_invalid_dao_rejection(rpc_a, b_hashes[2])


# ---------------------------------------------------------------------------
# Test 4: Dual-Node Reorg Swap, Filter Rebuild, Median Inversion & LiveCell (5 IDs)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ReorgSwapSetup:  # pylint: disable=too-many-instance-attributes
    fork_h: int
    c_old2: InputCell
    origin_block_hash: str
    tx1_h: str
    tx1_alt_h: str
    tx2_h: str
    a_hashes: Tuple[str, str]
    b_hashes: Tuple[str, str, str]


def _setup_reorg_swap_branches(node_a: CkbNode, node_b: CkbNode) -> _ReorgSwapSetup:
    rpc_a, rpc_b = node_a.getClient(), node_b.getClient()
    dev_ctx = discover_dev_context(rpc_a)
    cells = _split_wallet_cells(rpc_a, dev_ctx, count=3)
    origin_blk = rpc_a.get_transaction(cells[1].tx_hash)["tx_status"]["block_hash"]

    txs = (
        _make_simple_tx(dev_ctx, cells[0], fee=5_000, data_hex="0x1111"),
        _make_simple_tx(dev_ctx, cells[0], fee=7_000, data_hex="0x2222"),
        _make_simple_tx(dev_ctx, cells[1], fee=5_000, data_hex="0x3333"),
    )
    tx_hashes = tuple(calc_tx_hash(tx_item) for tx_item in txs)

    _mine_explicit_block(
        rpc_a, extra_proposals=[proposal_short_id(h) for h in tx_hashes]
    )
    mine_empty_blocks(rpc_a, 1)
    connect_nodes(node_a, node_b, wait_sync=True, timeout=20.0)
    fork_h, fork_hash = _wait_synced_to_tip(rpc_a, rpc_b)
    _wait_block_filter_tip(rpc_a, fork_hash)
    disconnect_nodes(node_a, node_b)

    a_hashes = (
        _mine_explicit_block(rpc_a, extra_txs=[txs[0], txs[2]], nonce="0x20a1"),
        _mine_explicit_block(rpc_a, nonce="0x20a2"),
    )
    _wait_block_filter_tip(rpc_a, a_hashes[1])

    b_hashes = (
        _mine_explicit_block(rpc_b, extra_txs=[txs[1]], nonce="0x20b1"),
        _mine_explicit_block(rpc_b, nonce="0x20b2"),
        _mine_explicit_block(rpc_b, nonce="0x20b3"),
    )
    # Pre-submit B1 to A as side-chain before Reorg to verify role & median inversion.
    b1_payload = _strip_block_for_submit(rpc_b.get_block(b_hashes[0], "0x2", False))
    assert rpc_a.submit_block("0x0", b1_payload) == b_hashes[0]
    assert rpc_a.get_fork_block(b_hashes[0], "0x2") is not None
    assert rpc_a.get_block_filter(b_hashes[0]) is None
    assert rpc_a.get_block_median_time(b_hashes[0]) is None
    assert_wire_hex_uint(
        rpc_a.get_block_median_time(a_hashes[0]), "pre_reorg_median_a1"
    )

    return _ReorgSwapSetup(
        fork_h=fork_h,
        c_old2=cells[1],
        origin_block_hash=origin_blk,
        tx1_h=tx_hashes[0],
        tx1_alt_h=tx_hashes[1],
        tx2_h=tx_hashes[2],
        a_hashes=a_hashes,
        b_hashes=b_hashes,
    )


def _assert_post_reorg_live_cells(rpc_a: Any, setup: _ReorgSwapSetup) -> None:
    """Verify `CPD-ST-01`: dead-cell resurrection, re-pool dual state & double-spend drop."""
    wait_until(
        lambda: setup.tx2_h in _in_pool_hashes(rpc_a),
        timeout=10.0,
        interval=0.05,
        desc="detached tx2 re-entered node A tx pool",
    )
    c_old2_chain = assert_live_cell_schema(
        rpc_a.get_live_cell_with_include_tx_pool(
            hex(setup.c_old2.index), setup.c_old2.tx_hash, True, False
        )
    )
    assert c_old2_chain["status"] == "live"
    assert c_old2_chain["block_hash"] == setup.origin_block_hash
    assert (
        assert_live_cell_schema(
            rpc_a.get_live_cell_with_include_tx_pool(
                hex(setup.c_old2.index), setup.c_old2.tx_hash, True, True
            )
        )["status"]
        == "unknown"
    )
    assert (
        assert_live_cell_schema(
            rpc_a.get_live_cell_with_include_tx_pool("0x0", setup.tx2_h, True, False)
        )["status"]
        == "unknown"
    )
    c_new2_pool = assert_live_cell_schema(
        rpc_a.get_live_cell_with_include_tx_pool("0x0", setup.tx2_h, True, True)
    )
    assert c_new2_pool["status"] == "live" and c_new2_pool["block_hash"] is None

    for inc_pool in (False, True):
        assert (
            assert_live_cell_schema(
                rpc_a.get_live_cell_with_include_tx_pool(
                    "0x0", setup.tx1_h, True, inc_pool
                )
            )["status"]
            == "unknown"
        )
    c_alt1 = assert_live_cell_schema(
        rpc_a.get_live_cell_with_include_tx_pool("0x0", setup.tx1_alt_h, True, False)
    )
    assert c_alt1["status"] == "live" and c_alt1["block_hash"] == setup.b_hashes[0]


# TEST-MAP: CBH-OUT-20
# TEST-MAP: CBH-ST-01
# TEST-MAP: CBH-ST-04
# TEST-MAP: CPD-ST-01
# TEST-MAP: CES-ST-03
@pytest.mark.atomic_ids(
    "CBH-OUT-20",
    "CBH-ST-01",
    "CBH-ST-04",
    "CPD-ST-01",
    "CES-ST-03",
)
def test_dual_node_reorg_canonical_swap_filter_median_and_live_cells(
    chain_dual_nodes: Callable[..., Tuple[CkbNode, CkbNode]],
    chain_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """Verify Reorg role swap, Filter rebuild, median inversion, CBH-OUT-20 & LiveCell."""
    # CBH-OUT-20(c): Filter disabled in support_protocols -> get_block_filter returns None.
    nf_node = chain_custom_node_factory(
        spec=CustomNodeSpec(
            name="no_filter_proto",
            premine_blocks=0,
            wait_indexer=False,
            ckb_config_overrides={
                "ckb_network_support_protocols": [
                    "Ping",
                    "Discovery",
                    "Identify",
                    "Sync",
                    "Relay",
                    "Time",
                ]
            },
        )
    )
    assert (
        nf_node.getClient().get_block_filter(nf_node.getClient().get_block_hash("0x0"))
        is None
    )
    assert nf_node.getClient().get_block_filter(_UNKNOWN_H256) is None

    node_a, node_b = chain_dual_nodes(
        spec=CustomNodeSpec(name="reorg_swap_lc", premine_blocks=6), connect=False
    )
    rpc_a, rpc_b = node_a.getClient(), node_b.getClient()
    setup = _setup_reorg_swap_branches(node_a, node_b)

    connect_nodes(node_b, node_a, wait_sync=True, timeout=20.0)
    _wait_synced_to_tip(rpc_b, rpc_a)
    _wait_block_filter_tip(rpc_a, setup.b_hashes[2])

    # CBH-ST-01: canonical <-> fork role swap.
    assert rpc_a.get_tip_block_number() == setup.fork_h + 3
    assert rpc_a.get_tip_header()["hash"] == setup.b_hashes[2]
    for offset, exp_b in enumerate(setup.b_hashes, start=1):
        num_hex = hex(setup.fork_h + offset)
        assert rpc_a.get_block_hash(num_hex) == exp_b
        assert (
            rpc_a.get_block_by_number(num_hex, "0x2", False)["header"]["hash"] == exp_b
        )
        assert rpc_a.get_header_by_number(num_hex, "0x1")["hash"] == exp_b
    assert rpc_a.get_fork_block(setup.b_hashes[0], "0x2") is None
    assert rpc_a.get_block(setup.b_hashes[0], "0x2", False) is not None

    # CBH-OUT-20(a)(b): detached A1/A2 masked to None by is_main_chain guard.
    assert rpc_a.get_block_filter(_UNKNOWN_H256) is None
    for old_a in setup.a_hashes:
        assert rpc_a.get_block(old_a, "0x2", False) is None
        assert rpc_a.get_header(old_a, "0x1") is None
        assert rpc_a.get_block_filter(old_a) is None
        assert rpc_a.get_fork_block(old_a, "0x2") is not None
        assert_wire_hex_bytes(rpc_a.get_fork_block(old_a, "0x0"), "old_a_fork_v0")

    # CBH-ST-04 & CES-ST-03: Filter chains cleanly from fork_h; median_time inverted.
    asserter_a = ChainAsserter(rpc_a)
    asserter_a.assert_inv_chain_04_filter_chain(
        [setup.fork_h, setup.fork_h + 1, setup.fork_h + 2, setup.fork_h + 3],
        check_gcs_members=True,
    )
    assert rpc_a.get_block_median_time(setup.a_hashes[0]) is None
    asserter_a.assert_inv_chain_12_median_time(setup.b_hashes[0])
    _assert_post_reorg_live_cells(rpc_a, setup)


# ---------------------------------------------------------------------------
# Test 5: Reorg Tx Migration, Proofs (`FIND-CH-10`), Econ State & DAO (`FIND-CH-11`) (5 IDs)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _ReorgEconDaoFixture:  # pylint: disable=too-many-instance-attributes
    dep0_hash: str
    dep_a_hash: str
    tx_mig_hash: str
    tx_a_hash: str
    tx_mig: Dict[str, Any]
    tx_a: Dict[str, Any]
    tx_fill: Dict[str, Any]
    tx_prop: Dict[str, Any]
    dep_a_tx: Dict[str, Any]
    pre_fork_h: int
    pre_fork_hash: str


@dataclass(frozen=True)
class _PreReorgProofsAndEcon:
    b_a2: str
    proof_a: Dict[str, Any]
    w_proof_a: Dict[str, Any]
    proof_mig_a: Dict[str, Any]
    w_proof_mig_a: Dict[str, Any]
    econ_pre_a: Dict[str, Any]


def _prepare_reorg_econ_dao_fixture(
    rpc_a: Any, asserter_a: ChainAsserter
) -> _ReorgEconDaoFixture:
    dao_ctx = discover_dao_context(rpc_a)
    dev_ctx = dao_ctx.dev_ctx
    cells = _split_wallet_cells(rpc_a, dev_ctx, count=7)

    # Pre-fork DAO deposit T_dep0 + CPD-OUT-26(a) minimal N -> N+1 check.
    dep0_tx = build_dao_deposit_tx(
        dao_ctx, cells[0], 50_000 * SHANNON_PER_CKB, 5_000, ACCOUNT_PRIVATE_1
    )
    dep0_hash = rpc_a.send_transaction(dep0_tx, "passthrough")
    dep0_num = int(
        mine_tx_to_state(rpc_a, dep0_hash, "committed")["tx_status"]["block_number"], 16
    )
    mine_empty_blocks(rpc_a, 1)
    min_w = asserter_a.assert_inv_chain_09_dao_withdraw(
        {"tx_hash": dep0_hash, "index": "0x0"}, rpc_a.get_block_hash(hex(dep0_num + 1))
    )
    assert min_w >= 50_000 * SHANNON_PER_CKB

    txs = (
        _make_simple_tx(dev_ctx, cells[1], fee=5_003, data_hex="0x4d4947"),
        _make_simple_tx(dev_ctx, cells[2], fee=6_001, data_hex="0xaaaa"),
        _make_simple_tx(dev_ctx, cells[3], fee=5_000, data_hex="0xf111"),
        _make_simple_tx(dev_ctx, cells[4], fee=25_007, data_hex="0x9999"),
        build_dao_deposit_tx(
            dao_ctx, cells[5], 40_000 * SHANNON_PER_CKB, 5_000, ACCOUNT_PRIVATE_1
        ),
    )
    hashes = [calc_tx_hash(t) for t in txs]
    pre_hash = _mine_explicit_block(
        rpc_a, extra_proposals=[proposal_short_id(h) for h in hashes]
    )
    pre_num = int(rpc_a.get_header(pre_hash, "0x1")["number"], 16)
    return _ReorgEconDaoFixture(
        dep0_hash=dep0_hash,
        dep_a_hash=hashes[4],
        tx_mig_hash=hashes[0],
        tx_a_hash=hashes[1],
        tx_mig=txs[0],
        tx_a=txs[1],
        tx_fill=txs[2],
        tx_prop=txs[3],
        dep_a_tx=txs[4],
        pre_fork_h=pre_num,
        pre_fork_hash=pre_hash,
    )


def _mine_econ_dao_branches(
    rpc_a: Any, rpc_b: Any, asserter_a: ChainAsserter, fix: _ReorgEconDaoFixture
) -> Tuple[_PreReorgProofsAndEcon, str]:
    _mine_explicit_block(rpc_a, nonce="0x30a1")
    b_a2 = _mine_explicit_block(
        rpc_a,
        extra_txs=[fix.tx_mig, fix.tx_a, fix.dep_a_tx, fix.tx_prop],
        nonce="0x30a2",
    )
    for step in range(3, 14):
        _mine_explicit_block(rpc_a, nonce=hex(0x30A0 + step))

    proof_a, w_proof_a = asserter_a.assert_inv_chain_07_merkle_proofs(
        b_a2, [fix.tx_a_hash]
    )
    proof_mig_a, w_proof_mig_a = asserter_a.assert_inv_chain_07_merkle_proofs(
        b_a2, [fix.tx_mig_hash]
    )
    econ_pre_a = asserter_a.assert_inv_chain_08_economic_state(fix.pre_fork_hash)
    assert econ_pre_a is not None
    assert asserter_a.assert_inv_chain_08_economic_state(b_a2) is not None
    assert int(econ_pre_a["miner_reward"]["proposal"], 16) > 0

    _mine_explicit_block(rpc_b, nonce="0x30b1")
    _mine_explicit_block(rpc_b, nonce="0x30b2")
    b_b3 = _mine_explicit_block(
        rpc_b, extra_txs=[fix.tx_fill, fix.tx_mig], nonce="0x30b3"
    )
    for step in range(4, 15):
        _mine_explicit_block(rpc_b, nonce=hex(0x30B0 + step))
    pre_snap = _PreReorgProofsAndEcon(
        b_a2, proof_a, w_proof_a, proof_mig_a, w_proof_mig_a, econ_pre_a
    )
    return pre_snap, b_b3


# TEST-MAP: CPD-OUT-15
# TEST-MAP: CPD-OUT-26
# TEST-MAP: CPD-ST-02
# TEST-MAP: CPD-ST-03
# TEST-MAP: CPD-ST-04
@pytest.mark.known_ckb_bug("FIND-CH-11")
@pytest.mark.atomic_ids(
    "CPD-OUT-15",
    "CPD-OUT-26",
    "CPD-ST-02",
    "CPD-ST-03",
    "CPD-ST-04",
)
def test_dual_node_reorg_tx_migration_proofs_econ_state_and_dao_bugs(
    chain_dual_nodes: Callable[..., Tuple[CkbNode, CkbNode]],
) -> None:
    """Verify tx migration, econ recalc, fixed FIND-CH-10 rejection, and lock FIND-CH-11.

    Known upstream bugs locked to current CKB behavior:
    - FIND-CH-10 (`rpc/src/module/chain.rs`): on CKB 0.211.0, `verify_transaction_proof`
      and `verify_transaction_and_witness_proof` reject proofs for detached fork blocks
      with `-32602` / `Cannot find block ... on the main chain`.
    - FIND-CH-11 (`rpc/src/module/experiment.rs:114-130,250-295`): `WithdrawingHeaderHash`
      succeeds on detached side-chain header `b_a2` (`DataLoaderWrapper::get_header` omits
      `is_main_chain`). When fixed upstream, flip to expect `-5 DaoError: InvalidHeader`.
    """
    node_a, node_b = chain_dual_nodes(
        spec=CustomNodeSpec(name="reorg_proof_dao", premine_blocks=6), connect=False
    )
    rpc_a, rpc_b = node_a.getClient(), node_b.getClient()
    asserter_a = ChainAsserter(rpc_a)
    fix = _prepare_reorg_econ_dao_fixture(rpc_a, asserter_a)
    connect_nodes(node_a, node_b, wait_sync=True, timeout=20.0)
    _wait_synced_to_tip(rpc_a, rpc_b)
    disconnect_nodes(node_a, node_b)
    pre, b_b3 = _mine_econ_dao_branches(rpc_a, rpc_b, asserter_a, fix)

    connect_nodes(node_b, node_a, wait_sync=True, timeout=25.0)
    _, new_tip_hash = _wait_synced_to_tip(rpc_b, rpc_a)
    assert rpc_a.get_fork_block(pre.b_a2, "0x2") is not None

    # CPD-ST-02: tx_mig migrated to b_b3 (different block & tx_index=2); proofs updated.
    mig_cell = assert_live_cell_schema(
        rpc_a.get_live_cell_with_include_tx_pool("0x0", fix.tx_mig_hash, True, False)
    )
    assert mig_cell["status"] == "live" and mig_cell["block_hash"] == b_b3
    assert (
        asserter_a.assert_inv_chain_07_merkle_proofs(b_b3, [fix.tx_mig_hash])[0][
            "proof"
        ]["indices"]
        != pre.proof_mig_a["proof"]["indices"]
    )

    # CPD-OUT-15 + CPD-ST-02 (FIND-CH-10): get_*_proof rejects tx_a.
    # On 0.211.0, verify_* also rejects proofs whose block is no longer on the main chain.
    for method in ("get_transaction_proof", "get_transaction_and_witness_proof"):
        assert_jsonrpc_error(
            rpc_a.call_full(method, [[fix.tx_a_hash], None]), -32602, "not yet in block"
        )
    for method, proof in (
        ("verify_transaction_proof", pre.proof_a),
        ("verify_transaction_and_witness_proof", pre.w_proof_a),
        ("verify_transaction_proof", pre.proof_mig_a),
        ("verify_transaction_and_witness_proof", pre.w_proof_mig_a),
    ):
        assert_jsonrpc_error(
            rpc_a.call_full(method, [proof]),
            -32602,
            "on the main chain",
        )

    # CPD-ST-03: detached b_a2 econ state -> None; B_pre finalized_at & proposal updated.
    assert rpc_a.get_block_economic_state(pre.b_a2) is None
    econ_pre_b = asserter_a.assert_inv_chain_08_economic_state(fix.pre_fork_hash)
    assert econ_pre_b is not None
    assert econ_pre_b["finalized_at"] != pre.econ_pre_a["finalized_at"]
    assert econ_pre_b["finalized_at"] == rpc_a.get_block_hash(hex(fix.pre_fork_h + 11))
    assert int(econ_pre_b["miner_reward"]["proposal"], 16) < int(
        pre.econ_pre_a["miner_reward"]["proposal"], 16
    )

    # CPD-ST-04 + CPD-OUT-26(b) (FIND-CH-11): detached deposit rejected, side header accepted.
    assert_jsonrpc_error(
        rpc_a.call_full(
            "calculate_dao_maximum_withdraw",
            [{"tx_hash": fix.dep_a_hash, "index": "0x0"}, new_tip_hash],
        ),
        -32602,
        "invalid out_point",
    )
    assert_jsonrpc_error(
        rpc_a.call_full(
            "calculate_dao_maximum_withdraw",
            [
                {"tx_hash": fix.dep0_hash, "index": "0x0"},
                {"tx_hash": fix.dep_a_hash, "index": "0x0"},
            ],
        ),
        -32602,
        "invalid withdrawing_out_point",
    )
    side_w = asserter_a.assert_inv_chain_09_dao_withdraw(
        {"tx_hash": fix.dep0_hash, "index": "0x0"}, pre.b_a2
    )
    assert side_w >= 50_000 * SHANNON_PER_CKB


# ---------------------------------------------------------------------------
# Test 6: NC-Max DAA Independent Formula Oracle (`CES-OUT-05`, 1 ID)
# ---------------------------------------------------------------------------


def _verify_daa_no_uncle_epochs(
    rpc: Any, gen_ts: int, gen_ct: int, prev_hr: int
) -> None:
    """Verify fast (TAU upper) and slow (TAU lower) zero-uncle epochs bit-for-bit."""
    for idx in range(1, 10):
        mine_block_pure(
            rpc,
            PureBlockBuildOptions(timestamp_ms=gen_ts + idx * 2_200, nonce=hex(idx)),
        )
    h9_ts = int(rpc.get_header_by_number("0x9")["timestamp"], 16)
    mine_block_pure(rpc, PureBlockBuildOptions(timestamp_ms=h9_ts + 2_000, nonce="0xa"))
    ep1 = assert_epoch_view_schema(rpc.get_current_epoch())
    exp_len1, exp_ct1, adj_hr1 = _calc_daa_next_epoch_oracle(
        DaaEpochInputs(10, gen_ct, 0, h9_ts - gen_ts, prev_hr, 80)
    )
    assert int(ep1["number"], 16) == 1
    assert int(ep1["length"], 16) == exp_len1 == 20
    assert int(ep1["compact_target"], 16) == exp_ct1

    for idx in range(11, 30):
        block_ts = h9_ts + 2_000 + (idx - 10) * 16_000
        mine_block_pure(
            rpc, PureBlockBuildOptions(timestamp_ms=block_ts, nonce=hex(idx))
        )
    h29_ts = int(rpc.get_header_by_number("0x1d")["timestamp"], 16)
    mine_block_pure(
        rpc, PureBlockBuildOptions(timestamp_ms=h29_ts + 4_000, nonce="0x1e")
    )
    ep2 = assert_epoch_view_schema(rpc.get_current_epoch())
    exp_len2, exp_ct2, _ = _calc_daa_next_epoch_oracle(
        DaaEpochInputs(exp_len1, exp_ct1, 0, h29_ts - h9_ts, adj_hr1, 80)
    )
    assert int(ep2["number"], 16) == 2
    assert int(ep2["length"], 16) == exp_len2 == 40
    assert int(ep2["compact_target"], 16) == exp_ct2


# TEST-MAP: CES-OUT-05
@pytest.mark.atomic_ids("CES-OUT-05")
def test_nc_max_daa_no_uncle_and_with_uncle_oracle(
    chain_custom_node_factory: Callable[..., CkbNode],
) -> None:
    """CES-OUT-05: Bit-exact NC-Max DAA (`spec/src/consensus.rs:855-963`) w/o and w/ uncles."""
    gen_ts = 1_700_000_000_000
    gen_ct = 0x1E010000
    daa_spec = {
        "genesis.timestamp": gen_ts,
        "genesis.compact_target": gen_ct,
        "params.genesis_epoch_length": 10,
        "params.epoch_duration_target": 80,
        "params.permanent_difficulty_in_dummy": False,
    }
    prev_hr = _calc_genesis_hash_rate(gen_ct, 10, 80)

    node_no_u = chain_custom_node_factory(
        spec=CustomNodeSpec(
            name="daa_no_uncle",
            premine_blocks=0,
            wait_indexer=False,
            spec_overrides=daa_spec,
        )
    )
    assert (
        node_no_u.getClient().get_consensus()["permanent_difficulty_in_dummy"] is False
    )
    _verify_daa_no_uncle_epochs(node_no_u.getClient(), gen_ts, gen_ct, prev_hr)

    # Non-zero uncle epoch: 1 uncle in Epoch 0 with 72s duration -> bounding [300, 1800].
    node_with_u = chain_custom_node_factory(
        spec=CustomNodeSpec(
            name="daa_with_uncle",
            premine_blocks=0,
            wait_indexer=False,
            spec_overrides=daa_spec,
        )
    )
    rpc2 = node_with_u.getClient()
    for idx in range(1, 10):
        extra_u: List[Dict[str, Any]] = []
        if idx == 3:
            side = build_side_chain_block(
                rpc2,
                rpc2.get_block_hash("0x1"),
                SideChainBlockOptions(nonce="0xbe01", timestamp_ms=gen_ts + 16_100),
            )
            rpc2.submit_block("0x0", side)
            extra_u = [side]
        mine_block_pure(
            rpc2,
            PureBlockBuildOptions(
                timestamp_ms=gen_ts + idx * 8_000, nonce=hex(idx), extra_uncles=extra_u
            ),
        )
    h9_u_ts = int(rpc2.get_header_by_number("0x9")["timestamp"], 16)
    mine_block_pure(
        rpc2, PureBlockBuildOptions(timestamp_ms=h9_u_ts + 8_000, nonce="0xa")
    )
    ep1_u = assert_epoch_view_schema(rpc2.get_current_epoch())
    exp_len_u, exp_ct_u, _ = _calc_daa_next_epoch_oracle(
        DaaEpochInputs(10, gen_ct, 1, h9_u_ts - gen_ts, prev_hr, 80)
    )
    assert int(ep1_u["number"], 16) == 1
    assert int(ep1_u["length"], 16) == exp_len_u == _MIN_EPOCH_LENGTH
    assert int(ep1_u["compact_target"], 16) == exp_ct_u


# ---------------------------------------------------------------------------
# Test 7: Shorter Higher-Difficulty & Cross-Epoch Reorg (`CBH-ST-02`, `CES-ST-01`, 2 IDs)
# ---------------------------------------------------------------------------


def _assert_side_chain_does_not_pollute_column_epoch(
    rpc_b: Any, gen_ts: int, gen_ct: int, ep1_b: Dict[str, Any]
) -> None:
    """On 0.211.0, a side-chain Epoch 1 head does not overwrite `COLUMN_EPOCH[1]`."""
    side_b3 = build_side_chain_block(
        rpc_b,
        rpc_b.get_block_hash("0x2"),
        SideChainBlockOptions(nonce="0xc3", timestamp_ms=gen_ts + 200_000),
    )
    assert rpc_b.get_fork_block(rpc_b.submit_block("0x0", side_b3), "0x2") is not None

    prev_hr = _calc_genesis_hash_rate(gen_ct, 4, 32)
    exp_l1, exp_ct1, _ = _calc_daa_next_epoch_oracle(
        DaaEpochInputs(4, gen_ct, 0, 200_000, prev_hr, 32)
    )
    side_b4 = _build_child_block_on_fork(side_b3, nonce_hex="0xc4")
    side_b4["header"]["compact_target"] = hex(exp_ct1)
    side_b4["header"]["epoch"] = hex(pack_epoch_number_with_fraction(1, 0, exp_l1))
    side_b4["header"]["timestamp"] = hex(gen_ts + 205_000)
    assert rpc_b.get_fork_block(rpc_b.submit_block("0x0", side_b4), "0x2") is not None
    assert rpc_b.get_tip_block_number() == 7
    assert rpc_b.get_current_epoch() == ep1_b
    # The side-chain Epoch 1 head has a different compact target from the main chain.
    assert hex(exp_ct1) != ep1_b["compact_target"]
    ep1_by_number = assert_epoch_view_schema(rpc_b.get_epoch_by_number("0x1"))
    assert ep1_by_number == ep1_b
    assert ep1_by_number == rpc_b.get_current_epoch()


def _assert_short_high_diff_reorg_state(
    rpc_a: Any, rpc_b: Any, ep1_b: Dict[str, Any]
) -> None:
    """Assert `CBH-ST-02` height drop 12->7, `CES-ST-01` atomic switch & `FIND-CH-03`."""
    assert rpc_a.get_tip_block_number() == 7
    tip_a = assert_header_view_schema(rpc_a.get_tip_header("0x1"))
    assert int(tip_a["number"], 16) == 7
    assert tip_a["hash"] == rpc_b.get_tip_header("0x1")["hash"]
    for dropped_h in range(8, 13):
        h_hex = hex(dropped_h)
        assert rpc_a.get_block_hash(h_hex) is None
        assert rpc_a.get_block_by_number(h_hex, "0x2", False) is None
        assert rpc_a.get_header_by_number(h_hex, "0x1") is None

    assert assert_epoch_view_schema(rpc_a.get_current_epoch()) == ep1_b
    assert rpc_a.get_epoch_by_number("0x1") == ep1_b
    info_a = assert_blockchain_info_schema(rpc_a.get_blockchain_info())
    depl_a = assert_deployments_info_schema(rpc_a.get_deployments_info())
    assert info_a["epoch"] == tip_a["epoch"]
    assert int(info_a["difficulty"], 16) == compact_to_difficulty(
        int(tip_a["compact_target"], 16)
    )
    assert int(info_a["median_time"], 16) == int(
        rpc_a.get_block_median_time(tip_a["hash"]), 16
    )
    assert depl_a["hash"] == tip_a["hash"] and depl_a["epoch"] == "0x1"

    # On 0.211.0, the cross-epoch reorg deletes COLUMN_EPOCH[2].
    assert rpc_a.get_epoch_by_number("0x2") is None


# TEST-MAP: CBH-ST-02
# TEST-MAP: CES-ST-01
@pytest.mark.atomic_ids("CBH-ST-02", "CES-ST-01")
def test_shorter_higher_difficulty_and_cross_epoch_reorg_dirty_epoch_index(
    chain_dual_nodes: Callable[..., Tuple[CkbNode, CkbNode]],
) -> None:
    """Verify shorter higher-diff Reorg and the fixed FIND-CH-03 epoch index.

    FIND-CH-03 is fixed on CKB 0.211.0:
    - After Reorg from Epoch 2 (height 12) down to Epoch 1 (height 7),
      `get_epoch_by_number("0x2")` returns `None`.
    - Submitting a competing side-chain Epoch 1 head does not overwrite
      `COLUMN_EPOCH[1]`, so `get_epoch_by_number("0x1")` remains equal to
      `get_current_epoch()`.
    """
    # Place genesis 30 min in the past so IBD=False (fast P2P relay) and +600s stays < now.
    gen_ts = int(time.time() * 1000) - 1_800_000
    gen_ct = 0x1E010000
    spec = CustomNodeSpec(
        name="short_high_diff",
        premine_blocks=0,
        wait_indexer=False,
        spec_overrides={
            "genesis.timestamp": gen_ts,
            "genesis.compact_target": gen_ct,
            "params.genesis_epoch_length": 4,
            "params.epoch_duration_target": 32,
            "params.permanent_difficulty_in_dummy": False,
        },
    )
    node_a, node_b = chain_dual_nodes(spec=spec, connect=False)
    rpc_a, rpc_b = node_a.getClient(), node_b.getClient()

    for idx in (1, 2):
        mine_block_pure(
            rpc_a,
            PureBlockBuildOptions(timestamp_ms=gen_ts + idx * 5_000, nonce=hex(idx)),
        )
    connect_nodes(node_a, node_b, wait_sync=True, timeout=20.0)
    _wait_synced_to_tip(rpc_a, rpc_b)
    disconnect_nodes(node_a, node_b)

    # Node A: slow Epoch 0 -> D1=D0/4 -> slow Epoch 1 -> Epoch 2 at height 12 (work ~6.06*D0).
    mine_block_pure(
        rpc_a, PureBlockBuildOptions(timestamp_ms=gen_ts + 160_000, nonce="0xa3")
    )
    for idx in range(4, 13):
        block_ts = gen_ts + 160_000 + (idx - 3) * 40_000
        mine_block_pure(
            rpc_a, PureBlockBuildOptions(timestamp_ms=block_ts, nonce=hex(0xA0 + idx))
        )
    ep2_a = assert_epoch_view_schema(rpc_a.get_current_epoch())
    assert int(ep2_a["number"], 16) == 2 and rpc_a.get_tip_block_number() == 12

    # Node B: fast Epoch 0 -> D1=D0 -> 4 blocks in Epoch 1 at height 7 (work 8*D0 > A).
    mine_block_pure(
        rpc_b, PureBlockBuildOptions(timestamp_ms=gen_ts + 12_000, nonce="0xb3")
    )
    for idx in range(4, 8):
        block_ts = gen_ts + 12_000 + (idx - 3) * 2_000
        mine_block_pure(
            rpc_b, PureBlockBuildOptions(timestamp_ms=block_ts, nonce=hex(0xB0 + idx))
        )
    ep1_b = assert_epoch_view_schema(rpc_b.get_current_epoch())
    assert int(ep1_b["number"], 16) == 1 and rpc_b.get_tip_block_number() == 7

    connect_nodes(node_b, node_a, wait_sync=True, timeout=20.0)
    _wait_synced_to_tip(rpc_b, rpc_a)
    _assert_short_high_diff_reorg_state(rpc_a, rpc_b, ep1_b)

    disconnect_nodes(node_a, node_b)
    _assert_side_chain_does_not_pollute_column_epoch(rpc_b, gen_ts, gen_ct, ep1_b)


# ---------------------------------------------------------------------------
# Test 8: `truncate` Cache Coherence, Cross-Epoch, Pool & Resubmit Bug (6 IDs)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _TruncateRichState:  # pylint: disable=too-many-instance-attributes
    hash_9: str
    old_hashes: Dict[int, str]
    old_blocks_v2: Dict[int, Dict[str, Any]]
    old_block_10_payload: Dict[str, Any]
    c_old: InputCell
    tx_spend_hash: str
    proof_spend: Dict[str, Any]
    w_proof_spend: Dict[str, Any]
    dep_pre_hash: str
    dep_post_hash: str
    expected_dao_pre_15: int
    reject_tx_hash: str
    ep1_before: Dict[str, Any]


def _stage_pool_pending_reject_orphan(
    node_a: CkbNode,
    node_b: CkbNode,
    dev_ctx: DevGenesisContext,
    cells: Sequence[InputCell],
) -> str:
    """Populate node B with 1 pending, 1 recent_reject (-1104) & 1 orphan tx."""
    rpc_a, rpc_b = node_a.getClient(), node_b.getClient()
    rpc_b.send_transaction(
        _make_simple_tx(dev_ctx, cells[3], fee=5_000, data_hex="0x01"), "passthrough"
    )
    low_fee_tx = _make_simple_tx(dev_ctx, cells[4], fee=1, data_hex="0x02")
    reject_hash = calc_tx_hash(low_fee_tx)
    assert_jsonrpc_error(
        rpc_b.call_full("send_transaction", [low_fee_tx, "passthrough"]),
        -1104,
        "LowFeeRate",
    )
    parent_tx = _make_simple_tx(dev_ctx, cells[5], fee=5_000, data_hex="0x03")
    parent_h = calc_tx_hash(parent_tx)
    orphan_tx = _make_simple_tx(
        dev_ctx, make_output_cell_input(parent_tx, 0), fee=6_000, data_hex="0x04"
    )
    rpc_a.send_transaction(parent_tx, "passthrough")
    wait_until(
        lambda: parent_h in set(rpc_b.get_raw_tx_pool(False)["pending"]),
        timeout=15.0,
        interval=0.05,
        desc="parent tx relayed to B for orphan setup",
    )
    assert rpc_b.remove_transaction(parent_h) is True
    rpc_a.send_transaction(orphan_tx, "passthrough")
    wait_until(
        lambda: int(rpc_b.tx_pool_info()["orphan"], 16) >= 1,
        timeout=15.0,
        interval=0.05,
        desc="orphan tx staged on B before truncate",
    )
    disconnect_nodes(node_a, node_b)
    return reject_hash


def _warm_cache_and_collect_pre_truncate(
    rpc_b: Any, tx_spend_hash: str, dep_pre_hash: str
) -> Tuple[
    Dict[int, str],
    Dict[int, Dict[str, Any]],
    Dict[str, Any],
    Dict[str, Any],
    Dict[str, Any],
    Dict[str, Any],
    int,
]:
    old_hashes = {h: rpc_b.get_block_hash(hex(h)) for h in range(10, 21)}
    old_blocks_v2: Dict[int, Dict[str, Any]] = {}
    for h_num, blk_h in old_hashes.items():
        blk_v2 = assert_block_view_schema(rpc_b.get_block(blk_h, "0x2", False), blk_h)
        assert len(blk_v2["transactions"]) >= 1
        old_blocks_v2[h_num] = blk_v2
        assert_header_view_schema(rpc_b.get_header(blk_h, "0x1"), blk_h)
        assert_block_filter_schema(rpc_b.get_block_filter(blk_h))
        assert rpc_b.get_block_by_number(hex(h_num), "0x2", False) is not None
    old_blk10 = _strip_block_for_submit(old_blocks_v2[10])
    asserter_b = ChainAsserter(rpc_b)
    spend_blk_h = rpc_b.get_transaction(tx_spend_hash)["tx_status"]["block_hash"]
    proof_spend, w_proof_spend = asserter_b.assert_inv_chain_07_merkle_proofs(
        spend_blk_h, [tx_spend_hash]
    )
    assert_economic_state_schema(
        rpc_b.get_block_economic_state(rpc_b.get_block_hash("0x1"))
    )
    expected_dao_pre_15 = asserter_b.assert_inv_chain_09_dao_withdraw(
        {"tx_hash": dep_pre_hash, "index": "0x0"}, old_hashes[15]
    )
    ep1_before = assert_epoch_view_schema(rpc_b.get_epoch_by_number("0x1"))
    assert int(ep1_before["number"], 16) == 1
    return (
        old_hashes,
        old_blocks_v2,
        old_blk10,
        proof_spend,
        w_proof_spend,
        ep1_before,
        expected_dao_pre_15,
    )


def _stage_truncate_rich_state(node_a: CkbNode, node_b: CkbNode) -> _TruncateRichState:
    """Build height-20 cross-epoch chain + pending/rejected/orphan pool state on node B."""
    rpc_b = node_b.getClient()
    dao_ctx = discover_dao_context(rpc_b)
    cells = _split_wallet_cells(rpc_b, dao_ctx.dev_ctx, count=8)

    tx_make_old = _make_simple_tx(
        dao_ctx.dev_ctx, cells[0], fee=5_000, data_hex="0xdeadbeef"
    )
    mine_tx_to_state(
        rpc_b, rpc_b.send_transaction(tx_make_old, "passthrough"), "committed"
    )
    c_old = make_output_cell_input(tx_make_old, 0)

    dep_pre_h = rpc_b.send_transaction(
        build_dao_deposit_tx(
            dao_ctx, cells[1], 50_000 * SHANNON_PER_CKB, 5_000, ACCOUNT_PRIVATE_1
        ),
        "passthrough",
    )
    mine_tx_to_state(rpc_b, dep_pre_h, "committed")
    if rpc_b.get_tip_block_number() < 9:
        mine_empty_blocks(rpc_b, 9 - rpc_b.get_tip_block_number())
    hash_9 = rpc_b.get_block_hash("0x9")

    tx_spend_h = rpc_b.send_transaction(
        _make_simple_tx(dao_ctx.dev_ctx, c_old, fee=5_000, data_hex="0xcafebabe"),
        "passthrough",
    )
    mine_tx_to_state(rpc_b, tx_spend_h, "committed")
    dep_post_h = rpc_b.send_transaction(
        build_dao_deposit_tx(
            dao_ctx, cells[2], 40_000 * SHANNON_PER_CKB, 5_000, ACCOUNT_PRIVATE_1
        ),
        "passthrough",
    )
    mine_tx_to_state(rpc_b, dep_post_h, "committed")
    if rpc_b.get_tip_block_number() < 20:
        mine_empty_blocks(rpc_b, 20 - rpc_b.get_tip_block_number())
    assert rpc_b.get_tip_block_number() == 20
    connect_nodes(node_b, node_a, wait_sync=True, timeout=20.0)
    _wait_synced_to_tip(rpc_b, node_a.getClient())
    _wait_block_filter_tip(rpc_b, rpc_b.get_block_hash("0x14"))
    _wait_indexer_tip(rpc_b, 20, rpc_b.get_block_hash("0x14"))

    cached = _warm_cache_and_collect_pre_truncate(rpc_b, tx_spend_h, dep_pre_h)
    reject_h = _stage_pool_pending_reject_orphan(node_a, node_b, dao_ctx.dev_ctx, cells)
    return _TruncateRichState(
        hash_9=hash_9,
        old_hashes=cached[0],
        old_blocks_v2=cached[1],
        old_block_10_payload=cached[2],
        c_old=c_old,
        tx_spend_hash=tx_spend_h,
        proof_spend=cached[3],
        w_proof_spend=cached[4],
        dep_pre_hash=dep_pre_h,
        dep_post_hash=dep_post_h,
        expected_dao_pre_15=cached[6],
        reject_tx_hash=reject_h,
        ep1_before=cached[5],
    )


def _assert_post_truncate_height9(rpc_b: Any, state: _TruncateRichState) -> None:
    """Assert CBH-ST-03, CPD-ST-05, CES-ST-02 & CMM-OUT-18 invariants after truncate(9)."""
    assert rpc_b.get_tip_block_number() == 9
    assert rpc_b.get_tip_header("0x1")["hash"] == state.hash_9

    # CBH-ST-03: canonical RPCs return None; FIND-CH-04 residual blocks remain in get_fork_block.
    for h_num, old_h in state.old_hashes.items():
        h_hex = hex(h_num)
        assert rpc_b.get_block_hash(h_hex) is None
        assert rpc_b.get_block_by_number(h_hex, "0x2", False) is None
        assert rpc_b.get_header_by_number(h_hex, "0x1") is None
        assert rpc_b.get_block(old_h, "0x2", False) is None
        assert rpc_b.get_header(old_h, "0x1") is None
        assert rpc_b.get_block_filter(old_h) is None
        assert rpc_b.get_block_median_time(old_h) is None
        fork_blk = assert_block_view_schema(rpc_b.get_fork_block(old_h, "0x2"), old_h)
        assert fork_blk == state.old_blocks_v2[h_num]
        assert len(fork_blk["transactions"]) >= 1

    # CPD-ST-05: LiveCell resurrection/disappearance, proof/econ/DAO checks.
    assert (
        rpc_b.get_live_cell_with_include_tx_pool(
            "0x0", state.tx_spend_hash, True, False
        )["status"]
        == "unknown"
    )
    c_old_live = assert_live_cell_schema(
        rpc_b.get_live_cell_with_include_tx_pool(
            hex(state.c_old.index), state.c_old.tx_hash, True, False
        )
    )
    assert c_old_live["status"] == "live"
    assert c_old_live["cell"]["data"]["content"] == "0xdeadbeef"
    for method in ("get_transaction_proof", "get_transaction_and_witness_proof"):
        assert_jsonrpc_error(
            rpc_b.call_full(method, [[state.tx_spend_hash], None]),
            -32602,
            "not yet in block",
        )
    # On 0.211.0, verify_* rejects proofs whose block is no longer on the main chain.
    for method, proof in (
        ("verify_transaction_proof", state.proof_spend),
        ("verify_transaction_and_witness_proof", state.w_proof_spend),
    ):
        assert_jsonrpc_error(
            rpc_b.call_full(method, [proof]),
            -32602,
            "on the main chain",
        )
    for h_num in range(1, 10):
        assert rpc_b.get_block_economic_state(rpc_b.get_block_hash(hex(h_num))) is None
    for old_h in state.old_hashes.values():
        assert rpc_b.get_block_economic_state(old_h) is None
    assert_jsonrpc_error(
        rpc_b.call_full(
            "calculate_dao_maximum_withdraw",
            [{"tx_hash": state.dep_post_hash, "index": "0x0"}, state.hash_9],
        ),
        -32602,
        "invalid out_point",
    )
    # FIND-CH-04 + FIND-CH-11 sentinel: truncated header still in DB -> calc_dao passes
    # and matches the exact independent pre-truncate oracle amount (not 0x0 or stale).
    res_trunc_dao = assert_jsonrpc_result(
        rpc_b.call_full(
            "calculate_dao_maximum_withdraw",
            [{"tx_hash": state.dep_pre_hash, "index": "0x0"}, state.old_hashes[15]],
        )
    )
    actual_trunc_dao = assert_wire_hex_uint(
        res_trunc_dao, "truncated_header_dao_withdraw"
    )
    assert actual_trunc_dao == state.expected_dao_pre_15 and actual_trunc_dao > 0

    # CES-ST-02 & CMM-OUT-18: epoch/IBD latch, partial pool reset & Indexer stall at 20.
    assert int(rpc_b.get_current_epoch()["number"], 16) == 0
    assert rpc_b.get_epoch_by_number("0x1") is None
    depl = assert_deployments_info_schema(rpc_b.get_deployments_info())
    assert depl["hash"] == state.hash_9 and depl["epoch"] == "0x0"
    info = assert_blockchain_info_schema(rpc_b.get_blockchain_info())
    assert info["is_initial_block_download"] is False
    assert info["epoch"] == rpc_b.get_tip_header("0x1")["epoch"]

    pool_info = rpc_b.tx_pool_info()
    assert int(pool_info["pending"], 16) == 0 and int(pool_info["proposed"], 16) == 0
    assert int(pool_info["tip_number"], 16) == 9 and int(pool_info["orphan"], 16) >= 1
    assert (
        assert_tx_schema(rpc_b.get_transaction(state.reject_tx_hash))["tx_status"][
            "status"
        ]
        == "rejected"
    )
    tpl = assert_block_template_schema(rpc_b.get_block_template())
    assert tpl["parent_hash"] == state.hash_9 and tpl["transactions"] == []
    assert int(rpc_b.get_indexer_tip()["block_number"], 16) == 20


# TEST-MAP: CBH-ST-03
# TEST-MAP: CPD-ST-05
# TEST-MAP: CES-ST-02
# TEST-MAP: CMM-OUT-17
# TEST-MAP: CMM-OUT-18
# TEST-MAP: CMM-ST-03
@pytest.mark.known_ckb_bug("FIND-CH-04")
@pytest.mark.known_ckb_bug("FIND-CH-11")
@pytest.mark.atomic_ids(
    "CBH-ST-03",
    "CPD-ST-05",
    "CES-ST-02",
    "CMM-OUT-17",
    "CMM-OUT-18",
    "CMM-ST-03",
)
def test_truncate_cache_coherence_cross_epoch_pool_and_resubmit_bug() -> None:
    """Verify full cross-domain `truncate` semantics, fixed FIND-CH-03/10, and lock FIND-CH-04/11.

    On CKB 0.211.0:
    - FIND-CH-03: after cross-epoch `truncate` back to Epoch 0,
      `get_epoch_by_number("0x1")` returns `None`.
    - FIND-CH-10: `verify_transaction*_proof` rejects proofs for truncated blocks with
      `-32602` / `Cannot find block ... on the main chain`.

    Known upstream bugs locked to current CKB behavior:
    - FIND-CH-04 (`verify.rs:886-888,262-272`): `truncate` fails to delete detached blocks,
      leaving them readable via `get_fork_block`, causing `submit_block(old_block_10)` to hit
      `ext.verified==Some(true)` (`Ok(false)`) while tip stays stuck at 9, and leaving
      Indexer stalled at 20. Flip resubmission & residual checks once fixed upstream.
    - FIND-CH-11: `calculate_dao_maximum_withdraw(WithdrawingHeaderHash)` still succeeds
      on a truncated header.
    """
    short_epoch_spec = {
        "params.genesis_epoch_length": 10,
        "params.epoch_duration_target": 80,
        "params.permanent_difficulty_in_dummy": True,
    }
    with ExitStack() as stack:
        managed_a = ManagedChainNode(
            ManagedNodeSpec(
                name="trunc_peer_a",
                premine_blocks=0,
                wait_indexer=False,
                spec_overrides=short_epoch_spec,
            ),
            stack,
        )
        managed_b = ManagedChainNode(
            ManagedNodeSpec(
                name="trunc_main_b",
                premine_blocks=0,
                wait_indexer=True,
                spec_overrides=short_epoch_spec,
            ),
            stack,
        )
        stack.callback(managed_a.stop, False, True)
        stack.callback(managed_b.stop, False, True)
        node_a = managed_a.start(keep_logs_on_error=True)
        node_b = managed_b.start(keep_logs_on_error=True)

        rpc_b = node_b.getClient()
        state = _stage_truncate_rich_state(node_a, node_b)
        assert rpc_b.get_blockchain_info()["is_initial_block_download"] is False

        # CMM-OUT-17(a): truncate(current_tip) is idempotent and returns JSON null.
        assert (
            assert_jsonrpc_result(rpc_b.call_full("truncate", [state.old_hashes[20]]))
            is None
        )
        assert rpc_b.get_tip_block_number() == 20

        # CMM-OUT-17(b) + CBH-ST-03 + CPD-ST-05 + CES-ST-02 + CMM-OUT-18: truncate(hash_9).
        assert (
            assert_jsonrpc_result(rpc_b.call_full("truncate", [state.hash_9])) is None
        )
        _assert_post_truncate_height9(rpc_b, state)

        # CMM-ST-03 (FIND-CH-04): resubmitting old_block_10 hits Ok(false); tip stays at 9!
        resubmit = assert_jsonrpc_result(
            rpc_b.call_full("submit_block", ["0x0", state.old_block_10_payload])
        )
        assert resubmit == state.old_hashes[10]
        assert rpc_b.get_tip_block_number() == 9

        # CMM-ST-03(b) + CBH-ST-03(3): generate_block creates new #10 & rebuilds Filter.
        new_h10 = assert_wire_h256(rpc_b.generate_block(), "new_h10")
        assert new_h10 != state.old_hashes[10] and rpc_b.get_tip_block_number() == 10
        _wait_block_filter_tip(rpc_b, new_h10)
        ChainAsserter(rpc_b).assert_inv_chain_04_filter_chain([9, 10], True)

        # CMM-OUT-17(c) + CES-ST-02: truncate(genesis) keeps IBD latched False until restart.
        genesis_hash = rpc_b.get_block_hash("0x0")
        assert (
            assert_jsonrpc_result(rpc_b.call_full("truncate", [genesis_hash])) is None
        )
        assert rpc_b.get_tip_block_number() == 0
        assert rpc_b.get_tip_header("0x1")["hash"] == genesis_hash
        assert rpc_b.get_block(genesis_hash, "0x2", False) is not None
        assert rpc_b.get_blockchain_info()["is_initial_block_download"] is False

        managed_b.restart_in_place(wait_indexer=False)
        assert rpc_b.get_tip_block_number() == 0
        assert rpc_b.get_blockchain_info()["is_initial_block_download"] is True


# ---------------------------------------------------------------------------
# Test 9: Graceful Restart Persistence (`CBH-ST-05`, `CPD-ST-06`, `CMM-ST-05`, 3 IDs)
# ---------------------------------------------------------------------------


def _capture_cbh_cpd_restart_snapshot(
    rpc: Any, params: Dict[str, Any]
) -> Dict[str, Any]:
    """Capture full 9-CBH + 7-CPD snapshot for byte-for-byte restart verification."""
    tip_h = params["tip_hash"]
    blk_tx_h = params["tx_block_hash"]
    tx_blk_n_hex = hex(params["tx_block_num"])
    return {
        "tip_num": rpc.get_tip_block_number(),
        "tip_hdr_v1": rpc.get_tip_header("0x1"),
        "tip_hdr_v0": rpc.get_tip_header("0x0"),
        "blk_hash": rpc.get_block_hash(hex(params["tip_num"])),
        "hdr_v1": rpc.get_header(blk_tx_h, "0x1"),
        "hdr_by_num": rpc.get_header_by_number(tx_blk_n_hex, "0x1"),
        "blk_cycles_v2": rpc.get_block(blk_tx_h, "0x2", True),
        "blk_by_num_v0": rpc.get_block_by_number(tx_blk_n_hex, "0x0", False),
        "fork_v2": rpc.get_fork_block(params["fork_hash"], "0x2"),
        "fork_v0": rpc.get_fork_block(params["fork_hash"], "0x0"),
        "filter": rpc.get_block_filter(blk_tx_h),
        "live_empty_data": rpc.get_live_cell_with_include_tx_pool(
            "0x0", params["empty_data_tx"], True, False
        ),
        "live_nonempty_data": rpc.get_live_cell_with_include_tx_pool(
            "0x0", params["nonempty_data_tx"], True, False
        ),
        "tx_proof": rpc.get_transaction_proof([params["nonempty_data_tx"]], blk_tx_h),
        "tx_w_proof": rpc.get_transaction_and_witness_proof(
            [params["nonempty_data_tx"]], blk_tx_h
        ),
        "econ_state": rpc.get_block_economic_state(blk_tx_h),
        "dao_by_hdr": rpc.calculate_dao_maximum_withdraw(params["dep_op"], tip_h),
        "dao_by_p1": rpc.calculate_dao_maximum_withdraw(
            params["dep_op"], params["p1_op"]
        ),
    }


def _seed_restart_persistence_state(
    rpc: Any,
) -> Tuple[DevGenesisContext, Tuple[InputCell, ...], Dict[str, Any], str]:
    """Seed multi-tx blocks, DAO deposit/Phase1, side-chain block & in-pool tx."""
    dao_ctx = discover_dao_context(rpc)
    cells = _split_wallet_cells(rpc, dao_ctx.dev_ctx, count=6)

    empty_h = rpc.send_transaction(
        _make_simple_tx(dao_ctx.dev_ctx, cells[0], fee=5_000, data_hex="0x"),
        "passthrough",
    )
    nonempty_h = rpc.send_transaction(
        _make_simple_tx(dao_ctx.dev_ctx, cells[1], fee=5_000, data_hex="0x123456"),
        "passthrough",
    )
    tx_status = mine_tx_to_state(rpc, nonempty_h, "committed")["tx_status"]

    dep_tx = build_dao_deposit_tx(
        dao_ctx, cells[2], 50_000 * SHANNON_PER_CKB, 5_000, ACCOUNT_PRIVATE_1
    )
    dep_h = rpc.send_transaction(dep_tx, "passthrough")
    dep_status = mine_tx_to_state(rpc, dep_h, "committed")["tx_status"]
    p1_h = rpc.send_transaction(
        build_dao_withdraw_p1_tx(
            DaoWithdrawP1Params(
                dao_ctx=dao_ctx,
                deposit_cell=make_output_cell_input(dep_tx, 0),
                deposit_block_hash=dep_status["block_hash"],
                deposit_block_number=int(dep_status["block_number"], 16),
                fee=5_000,
                extra_inputs=[cells[3]],
                private_key=ACCOUNT_PRIVATE_1,
            )
        ),
        "passthrough",
    )
    mine_tx_to_state(rpc, p1_h, "committed")

    tx_blk_num = int(tx_status["block_number"], 16)
    if rpc.get_tip_block_number() < tx_blk_num + 12:
        mine_empty_blocks(rpc, tx_blk_num + 12 - rpc.get_tip_block_number())
    tip_hdr = rpc.get_tip_header("0x1")
    tip_num = int(tip_hdr["number"], 16)

    fork_hash = rpc.submit_block(
        "0x0",
        build_side_chain_block(
            rpc,
            rpc.get_block_hash(hex(tip_num - 1)),
            SideChainBlockOptions(nonce="0x51de99"),
        ),
    )
    _wait_block_filter_tip(rpc, tip_hdr["hash"])
    pool_h = rpc.send_transaction(
        _make_simple_tx(dao_ctx.dev_ctx, cells[4], fee=5_000, data_hex="0x706f6f6c"),
        "passthrough",
    )
    return (
        dao_ctx.dev_ctx,
        cells,
        {
            "tip_num": tip_num,
            "tip_hash": tip_hdr["hash"],
            "tx_block_hash": tx_status["block_hash"],
            "tx_block_num": tx_blk_num,
            "fork_hash": fork_hash,
            "empty_data_tx": empty_h,
            "nonempty_data_tx": nonempty_h,
            "dep_op": {"tx_hash": dep_h, "index": "0x0"},
            "p1_op": {"tx_hash": p1_h, "index": "0x0"},
        },
        pool_h,
    )


def _verify_post_truncate_restart(
    managed: ManagedChainNode,
    dev_ctx: DevGenesisContext,
    spend_cell: InputCell,
) -> None:
    """Verify `CMM-ST-05`: truncate -> graceful restart -> UTXO live & chain usable."""
    rpc = managed.client
    rpc.clear_tx_pool()
    trunc_h = rpc.get_tip_block_number()
    trunc_hash = rpc.get_tip_header("0x1")["hash"]
    spend_h = rpc.send_transaction(
        _make_simple_tx(dev_ctx, spend_cell, fee=5_000, data_hex="0x5555"),
        "passthrough",
    )
    mine_tx_to_state(rpc, spend_h, "committed")
    assert (
        rpc.get_live_cell_with_include_tx_pool(
            hex(spend_cell.index), spend_cell.tx_hash, True, False
        )["status"]
        == "unknown"
    )

    assert assert_jsonrpc_result(rpc.call_full("truncate", [trunc_hash])) is None
    managed.restart_in_place(wait_indexer=False)

    assert rpc.get_tip_block_number() == trunc_h
    assert rpc.get_tip_header("0x1")["hash"] == trunc_hash
    assert (
        assert_live_cell_schema(
            rpc.get_live_cell_with_include_tx_pool(
                hex(spend_cell.index), spend_cell.tx_hash, True, False
            )
        )["status"]
        == "live"
    )
    pool_info = rpc.tx_pool_info()
    assert int(pool_info["pending"], 16) == 0 and int(pool_info["proposed"], 16) == 0
    assert rpc.get_block_template()["parent_hash"] == trunc_hash

    follow_h = rpc.send_transaction(
        _make_simple_tx(dev_ctx, spend_cell, fee=6_000, data_hex="0x6666"),
        "passthrough",
    )
    assert (
        mine_tx_to_state(rpc, follow_h, "committed")["tx_status"]["status"]
        == "committed"
    )


# TEST-MAP: CBH-ST-05
# TEST-MAP: CPD-ST-06
# TEST-MAP: CMM-ST-05
@pytest.mark.atomic_ids("CBH-ST-05", "CPD-ST-06", "CMM-ST-05")
def test_graceful_restart_persistence_cbh_cpd_and_truncate() -> None:
    """Verify graceful SIGTERM restart persistence for 9 CBH, 7 CPD & post-truncate state."""
    with ExitStack() as stack:
        managed = ManagedChainNode(
            ManagedNodeSpec(
                name="restart_persist", premine_blocks=6, wait_indexer=True
            ),
            stack,
        )
        stack.callback(managed.stop, False, True)
        node = managed.start(keep_logs_on_error=True)
        rpc = node.getClient()
        dev_ctx, cells, snap_params, pool_h = _seed_restart_persistence_state(rpc)

        before = _capture_cbh_cpd_restart_snapshot(rpc, snap_params)
        assert before["econ_state"] is not None and before["fork_v2"] is not None

        # CBH-ST-05 & CPD-ST-06: graceful restart preserves all 9 CBH + 7 CPD + pool tx.
        managed.restart_in_place(wait_indexer=True)
        _wait_block_filter_tip(rpc, snap_params["tip_hash"])
        after = _capture_cbh_cpd_restart_snapshot(rpc, snap_params)
        assert after == before
        assert rpc.verify_transaction_proof(after["tx_proof"]) == [
            snap_params["nonempty_data_tx"]
        ]
        assert rpc.verify_transaction_and_witness_proof(after["tx_w_proof"]) == [
            snap_params["nonempty_data_tx"]
        ]
        wait_until(
            lambda: rpc.get_live_cell_with_include_tx_pool("0x0", pool_h, True, True)[
                "status"
            ]
            == "live",
            timeout=15.0,
            interval=0.05,
            desc="in-pool tx restored from persisted_data after graceful restart",
        )
        _verify_post_truncate_restart(managed, dev_ctx, cells[5])


# ---------------------------------------------------------------------------
# Test 10: `truncate` Cascade to Indexer & RichIndexer (`CMM-ST-04`, 1 ID)
# ---------------------------------------------------------------------------


def _seed_indexer_truncate_cell_z(
    rpc: Any,
) -> Tuple[str, Dict[str, Any], str, int, str]:
    dev_ctx = discover_dev_context(rpc)
    mine_empty_blocks(rpc, 4)
    hash_4 = rpc.get_block_hash("0x4")
    tracked_lock = {
        "code_hash": dev_ctx.account1_cell.lock["code_hash"],
        "hash_type": dev_ctx.account1_cell.lock["hash_type"],
        "args": "0x" + "7a" * 20,
    }
    search_key = {
        "script": tracked_lock,
        "script_type": "lock",
        "script_search_mode": "exact",
    }
    tx_z_hash = rpc.send_transaction(
        _make_simple_tx(
            dev_ctx,
            dev_ctx.account1_cell,
            fee=5_000,
            data_hex="0x5a5a",
            out_lock=tracked_lock,
        ),
        "passthrough",
    )
    mine_tx_to_state(rpc, tx_z_hash, "committed")
    old_tip_num = max(8, rpc.get_tip_block_number())
    if rpc.get_tip_block_number() < old_tip_num:
        mine_empty_blocks(rpc, old_tip_num - rpc.get_tip_block_number())
    old_tip_hash = rpc.get_tip_header("0x1")["hash"]
    _wait_indexer_tip(rpc, old_tip_num, old_tip_hash)
    return hash_4, search_key, tx_z_hash, old_tip_num, old_tip_hash


# TEST-MAP: CMM-ST-04
@pytest.mark.known_ckb_bug("FIND-CH-04")
@pytest.mark.atomic_ids("CMM-ST-04")
@pytest.mark.parametrize("backend", ("indexer", "rich_indexer"))
def test_truncate_indexer_and_rich_indexer_stall_and_heal_loop(backend: str) -> None:
    """CMM-ST-04: Lock FIND-CH-04 Indexer/RichIndexer stall on `truncate` -> heal at `old_tip+1`.

    Known upstream bug locked to current CKB behavior (`util/indexer-sync/src/lib.rs:149-182`):
    `truncate` emits no `notify_new_block` and `IndexerSyncService` only queries
    `get_block_by_number(tip + 1)`. After `truncate(hash_4)` from `old_tip=8`, both RocksDB
    Indexer and SQLite RichIndexer remain stalled at `old_hash_8` serving ghost cell `Z` even
    as replacement blocks `5..8` are mined, until block `9 (old_tip + 1)` triggers parent-hash
    mismatch rollback to `4` and replay `5..=9`. When fixed upstream, indexer tip should roll
    back immediately to `4` upon `truncate`.
    """
    with ExitStack() as stack:
        managed = ManagedChainNode(
            ManagedNodeSpec(
                name=f"trunc_idx_{backend}",
                premine_blocks=0,
                backend=backend,
                poll_interval=1,
                wait_indexer=True,
            ),
            stack,
        )
        stack.callback(managed.stop, False, True)
        rpc = managed.start(keep_logs_on_error=True).getClient()
        hash_4, search_key, tx_z_hash, old_tip_num, old_tip_hash = (
            _seed_indexer_truncate_cell_z(rpc)
        )

        def _has_cell_z() -> bool:
            page = rpc.get_cells(search_key, "asc", "0x20", None)
            return any(
                obj["out_point"] == {"tx_hash": tx_z_hash, "index": "0x0"}
                for obj in page["objects"]
            )

        assert _has_cell_z(), f"[{backend}] Cell Z must be indexed before truncate"
        assert assert_jsonrpc_result(rpc.call_full("truncate", [hash_4])) is None
        rpc.clear_tx_pool()
        assert rpc.get_tip_block_number() == 4

        # Confirm stall persists past poll_interval=1s via deadline-driven condition poll.
        stalled_tip = {"block_hash": old_tip_hash, "block_number": hex(old_tip_num)}
        poll_deadline = time.monotonic() + 1.2
        wait_until(
            lambda: time.monotonic() >= poll_deadline
            and rpc.get_indexer_tip() == stalled_tip,
            timeout=5.0,
            interval=0.1,
            desc=f"[{backend}] verify indexer stays stalled past poll_interval=1s",
        )
        assert _has_cell_z(), f"[{backend}] Expected ghost cell Z during stall"

        for _ in range(old_tip_num - 4):
            _mine_explicit_block(rpc, nonce="0x999")
        assert rpc.get_tip_block_number() == old_tip_num
        assert rpc.get_tip_header("0x1")["hash"] != old_tip_hash
        assert rpc.get_indexer_tip() == stalled_tip
        assert _has_cell_z(), f"[{backend}] Ghost cell Z must persist until old_tip+1"

        heal_hash = _mine_explicit_block(rpc, nonce="0x99a")
        _wait_indexer_tip(rpc, old_tip_num + 1, heal_hash, timeout=15.0)
        assert not _has_cell_z(), f"[{backend}] Ghost cell Z must vanish at old_tip+1"


# ---------------------------------------------------------------------------
# Test 11: Write Ops × Subscription (`CMM-ST-06`) & Full-Domain Reconcile (`CMM-OUT-22`) (2 IDs)
# ---------------------------------------------------------------------------


def _assert_push_matches_block(
    client: Any,
    hdr_sub: str,
    blk_sub: str,
    expected_block: Dict[str, Any],
) -> None:
    """Wait for matching `new_tip_header` and `new_tip_block` pushes and verify exact payload."""
    hdr_msg = client.wait_push(sub_id=hdr_sub, timeout=10.0)
    blk_msg = client.wait_push(sub_id=blk_sub, timeout=10.0)
    assert json.loads(hdr_msg["params"]["result"]) == expected_block["header"]
    assert json.loads(blk_msg["params"]["result"]) == expected_block


def _verify_sub_write_ops_matrix(
    rpc: Any,
    ws_cli: WsSubscriptionClient,
    tcp_cli: TcpSubscriptionClient,
) -> None:
    """Verify `CMM-ST-06` across all 7 write operations on both WS and TCP subscriptions."""
    ws_subs = (ws_cli.subscribe("new_tip_header"), ws_cli.subscribe("new_tip_block"))
    tcp_subs = (tcp_cli.subscribe("new_tip_header"), tcp_cli.subscribe("new_tip_block"))
    ws_cli.drain_pushes()
    tcp_cli.drain_pushes()

    # 1. submit_block (main-chain advance) -> pushes header & block.
    blk1_h = mine_block_pure(rpc, PureBlockBuildOptions(nonce="0x5001"))
    blk1 = assert_block_view_schema(rpc.get_block(blk1_h, "0x2", False), blk1_h)
    _assert_push_matches_block(ws_cli, ws_subs[0], ws_subs[1], blk1)
    _assert_push_matches_block(tcp_cli, tcp_subs[0], tcp_subs[1], blk1)

    # 2. submit_block (duplicate) & 3. submit_block (side-chain) -> no push.
    assert rpc.submit_block("0x0", _strip_block_for_submit(blk1)) == blk1_h
    ws_cli.expect_no_push(timeout=0.4)
    tcp_cli.expect_no_push(timeout=0.4)

    side_blk = build_side_chain_block(
        rpc, blk1["header"]["parent_hash"], SideChainBlockOptions(nonce="0x5002")
    )
    assert rpc.submit_block("0x0", side_blk) != blk1_h
    ws_cli.expect_no_push(timeout=0.4)
    tcp_cli.expect_no_push(timeout=0.4)

    # 4. generate_block -> pushes header & block.
    blk2_h = rpc.generate_block()
    blk2 = assert_block_view_schema(rpc.get_block(blk2_h, "0x2", False), blk2_h)
    _assert_push_matches_block(ws_cli, ws_subs[0], ws_subs[1], blk2)
    _assert_push_matches_block(tcp_cli, tcp_subs[0], tcp_subs[1], blk2)

    # 5. generate_block_with_template -> pushes header & block.
    blk3_h = generate_block_with_template_pure(rpc, rpc.get_block_template())
    blk3 = assert_block_view_schema(rpc.get_block(blk3_h, "0x2", False), blk3_h)
    _assert_push_matches_block(ws_cli, ws_subs[0], ws_subs[1], blk3)
    _assert_push_matches_block(tcp_cli, tcp_subs[0], tcp_subs[1], blk3)

    # 6. process_block_without_verify (valid main-chain advance) -> pushes header & block.
    valid_no_ver = build_block_from_template_pure(
        rpc.get_block_template(), PureBlockBuildOptions(nonce="0x5006")
    )
    blk4_h = assert_wire_h256(
        submit_block_without_verify(rpc, valid_no_ver, broadcast=False),
        "no_verify_advance_hash",
    )
    blk4 = assert_block_view_schema(rpc.get_block(blk4_h, "0x2", False), blk4_h)
    _assert_push_matches_block(ws_cli, ws_subs[0], ws_subs[1], blk4)
    _assert_push_matches_block(tcp_cli, tcp_subs[0], tcp_subs[1], blk4)

    # 7. truncate -> pushes NOTHING.
    assert assert_jsonrpc_result(rpc.call_full("truncate", [blk1_h])) is None
    ws_cli.expect_no_push(timeout=0.4)
    tcp_cli.expect_no_push(timeout=0.4)


def _reconcile_synced_checkpoint(
    rpc: Any, peer_rpc: Any, check_epoch_linear: bool = True
) -> Tuple[int, str]:
    tip_num, tip_hash = _wait_synced_to_tip(rpc, peer_rpc)
    _wait_indexer_tip(rpc, tip_num, tip_hash)
    _wait_block_filter_tip(rpc, tip_hash)
    asserter = ChainAsserter(rpc)
    asserter.assert_all(
        asserter.capture(),
        ChainReconcileOptions(
            check_epoch_linear=check_epoch_linear, sample_heights=(0, tip_num)
        ),
    )
    return tip_num, tip_hash


def _run_full_domain_reconcile_lifecycle(
    main_node: CkbNode,
    peer_node: CkbNode,
    ws_cli: WsSubscriptionClient,
) -> None:
    """Verify `CMM-OUT-22` across tx+uncle submit, generate_epochs & truncate+rebuild."""
    rpc, peer_rpc = main_node.getClient(), peer_node.getClient()
    ws_sub_h = ws_cli.subscribe("new_tip_header")
    ws_cli.drain_pushes()

    # Step 1: submit tx + same-epoch uncle block via submit_block & reconcile all domains.
    dev_ctx = discover_dev_context(rpc)
    cells = _split_wallet_cells(rpc, dev_ctx, count=2)
    tx1_h = rpc.send_transaction(
        _make_simple_tx(dev_ctx, cells[0], fee=5_000, data_hex="0x2201"), "passthrough"
    )
    mine_tx_to_state(rpc, tx1_h, "proposed")
    wait_tx_pool_synced(rpc)
    connect_nodes(main_node, peer_node, wait_sync=True)
    _wait_synced_to_tip(rpc, peer_rpc)

    side_u_h = rpc.submit_block(
        "0x0",
        build_side_chain_block(
            rpc,
            rpc.get_tip_header("0x1")["parent_hash"],
            SideChainBlockOptions(nonce="0x22a1"),
        ),
    )
    ws_cli.drain_pushes()
    pre_tpl = rpc.get_block_template()
    blk_tx_u = mine_block_pure(
        rpc,
        PureBlockBuildOptions(
            include_transactions=True,
            include_proposals=True,
            include_uncles=False,
            extra_uncles=[rpc.get_fork_block(side_u_h, "0x2")],
            nonce="0x22b2",
        ),
    )
    pushed_hdr = json.loads(
        ws_cli.wait_push(sub_id=ws_sub_h, timeout=10.0)["params"]["result"]
    )
    assert pushed_hdr["hash"] == blk_tx_u
    ChainAsserter(rpc).assert_inv_chain_14_template_and_post_commit(
        blk_tx_u, committed_tx_hashes=[tx1_h], pre_template=pre_tpl
    )
    _reconcile_synced_checkpoint(rpc, peer_rpc)

    # Step 2: generate_epochs -> sync via P2P Sync protocol, indexer & ChainAsserter reconcile.
    disconnect_nodes(main_node, peer_node)
    rpc.generate_epochs("0x1")
    connect_nodes(main_node, peer_node, wait_sync=True)
    tip_num2, _ = _reconcile_synced_checkpoint(rpc, peer_rpc)

    # Step 3: truncate + rebuild past old_tip + 1 -> Indexer heals & ChainAsserter passes.
    disconnect_nodes(main_node, peer_node)
    assert (
        assert_jsonrpc_result(
            rpc.call_full("truncate", [rpc.get_block_hash(hex(tip_num2 - 2))])
        )
        is None
    )
    for idx in range(3):
        _mine_explicit_block(rpc, nonce=hex(0x22C0 + idx))
    assert rpc.get_tip_block_number() == tip_num2 + 1
    connect_nodes(main_node, peer_node, wait_sync=True)
    _reconcile_synced_checkpoint(rpc, peer_rpc, check_epoch_linear=False)
    ws_cli.unsubscribe(ws_sub_h)


# TEST-MAP: CMM-ST-06
# TEST-MAP: CMM-OUT-22
@pytest.mark.atomic_ids("CMM-ST-06", "CMM-OUT-22")
def test_write_ops_subscription_events_and_full_domain_reconcile() -> None:
    """Verify full-domain multi-view reconcile (`CMM-OUT-22`) & WS/TCP events (`CMM-ST-06`)."""
    # Keep genesis_epoch_length=10 & epoch_duration_target=48 (L1=6) so Step 1 tx+uncle
    # stays in Epoch 0 and Step 2 generate_epochs("0x1") stays within +15s future limit.
    short_spec = {
        "params.genesis_epoch_length": 10,
        "params.epoch_duration_target": 48,
        "params.permanent_difficulty_in_dummy": True,
    }
    with ExitStack() as stack:
        main_m = ManagedChainNode(
            ManagedNodeSpec(
                name="full_reconcile_main",
                premine_blocks=0,
                backend="indexer",
                enable_ws=True,
                enable_tcp=True,
                spec_overrides=short_spec,
            ),
            stack,
        )
        peer_m = ManagedChainNode(
            ManagedNodeSpec(
                name="full_reconcile_peer",
                premine_blocks=0,
                backend="indexer",
                spec_overrides=short_spec,
            ),
            stack,
        )
        stack.callback(main_m.stop, False, True)
        stack.callback(peer_m.stop, False, True)
        main_node = main_m.start(keep_logs_on_error=True)
        peer_node = peer_m.start(keep_logs_on_error=True)
        assert main_m.ws_port is not None and main_m.tcp_port is not None

        with (
            WsSubscriptionClient("127.0.0.1", main_m.ws_port) as ws_cli,
            TcpSubscriptionClient("127.0.0.1", main_m.tcp_port) as tcp_cli,
        ):
            _run_full_domain_reconcile_lifecycle(main_node, peer_node, ws_cli)
            disconnect_nodes(main_node, peer_node)
            _verify_sub_write_ops_matrix(main_node.getClient(), ws_cli, tcp_cli)
