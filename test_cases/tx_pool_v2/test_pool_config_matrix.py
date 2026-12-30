# pylint: disable=too-many-lines
"""Domain 2 (FG-POOL-05 / 2.B.5): TxPool Fee, RBF, Full-Pool, Expiry & recent_reject Matrix.

Covers all 25 FG-POOL-05 atomic test points (4 L1 + 21 L2) across lightweight
15-block dev node config clusters with zero bare `time.sleep` calls:
- GT (8): GT-CFG-04 .. GT-CFG-11
- STX (6): STX-OUT-07, STX-SC-06, STX-CFG-06 .. STX-CFG-08, STX-CFG-10
- TPQ (7): TPQ-OUT-15, TPQ-ST-08, TPQ-CFG-04 .. TPQ-CFG-07, TPQ-CFG-09
- TPO (4): TPO-OUT-06, TPO-CFG-07 .. TPO-CFG-09
"""

from contextlib import contextmanager
from dataclasses import dataclass, field
import json
from pathlib import Path
import subprocess
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest

from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.miner import wait_for_indexer
from framework.helper.tx_pool_builder import (
    BlockBuildOptions,
    DevGenesisContext,
    InputCell,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_sized_tx,
    build_transfer_tx,
    calc_tx_hash,
    ckb_blake2b_hex,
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
from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    LightDevNode,
    LightNodeOptions,
    assert_jsonrpc_error,
    assert_jsonrpc_result,
    wait_rpc_ready,
)
from framework.test_node import CkbNode
from framework.tx_pool_asserter import (
    ExpectedTxState,
    TX_SIZE_LIMIT,
    TxPoolAsserter,
    assert_pool_snapshot_consistent,
    assert_pool_tx_detail_schema,
    assert_raw_tx_pool_schema,
    assert_tx_pool_info_schema,
    assert_tx_schema,
    assert_tx_verbosity_triplet,
    assert_tx_views_reconciled,
    calc_min_fee,
    calc_min_replace_fee,
)
from framework.util import get_project_root

pytestmark = [pytest.mark.domain_tx_pool]

_UTXO_CAPACITY = 2_000 * SHANNON_PER_CKB
_SPLIT_FEE = 1_000_000
_PADDED_TX_SIZE = 450
_SMALL_POOL_LIMIT = 2_000
_SHRINK_COUNT_LIMIT = 12
_SHRINK_INITIAL_PROBES = 12
_SHRINK_REJECT_COUNT = 60
_VERIFY_QUEUE_BURST = 16


@dataclass(frozen=True)
class TxPoolTomlParams:  # pylint: disable=too-many-instance-attributes
    """Structured `[tx_pool]` overrides rendered cleanly into `ckb.toml`."""

    max_tx_pool_size: int = 180_000_000
    min_fee_rate: int = 1_000
    min_rbf_rate: int = 1_500
    max_tx_verify_cycles: int = 70_000_000
    max_ancestors_count: int = 25
    max_tx_verify_workers: Optional[int] = None
    expiry_hours: Optional[int] = None
    keep_rejected_tx_hashes_days: Optional[int] = None
    keep_rejected_tx_hashes_count: Optional[int] = None
    recent_reject: Optional[str] = None

    def to_overrides(self) -> Dict[str, Any]:
        """Build `ckb_config_overrides` dict compatible with `v210/ckb.toml.j2`."""
        extra_lines: List[str] = []
        if self.expiry_hours is not None:
            extra_lines.append(f"expiry_hours = {self.expiry_hours}")
        if self.keep_rejected_tx_hashes_days is not None:
            extra_lines.append(
                f"keep_rejected_tx_hashes_days = {self.keep_rejected_tx_hashes_days}"
            )
        if self.keep_rejected_tx_hashes_count is not None:
            extra_lines.append(
                f"keep_rejected_tx_hashes_count = {self.keep_rejected_tx_hashes_count}"
            )
        if self.recent_reject is not None:
            extra_lines.append(f"recent_reject = {json.dumps(self.recent_reject)}")

        rbf_value = str(self.min_rbf_rate)
        if extra_lines:
            rbf_value = "\n".join([rbf_value, *extra_lines])

        overrides: Dict[str, Any] = {
            "ckb_tx_pool_max_tx_pool_size": str(self.max_tx_pool_size),
            "ckb_tx_pool_min_fee_rate": str(self.min_fee_rate),
            "ckb_tx_pool_max_tx_verify_cycles": str(self.max_tx_verify_cycles),
            "ckb_tx_pool_max_ancestors_count": str(self.max_ancestors_count),
            "ckb_tx_pool_min_rbf_rate": rbf_value,
        }
        if self.max_tx_verify_workers is not None:
            overrides["ckb_tx_pool_max_tx_verify_workers"] = str(
                self.max_tx_verify_workers
            )
        return overrides


@dataclass(frozen=True)
class TxBundle:
    """Constructed transaction paired with its hash, fee, and block size."""

    tx_dict: Dict[str, Any]
    tx_hash: str
    fee: int
    size_in_block: int


@dataclass(frozen=True)
class ContractDeps:
    """Deployed test contracts on a node for high-cycle and verify-queue tests."""

    spawn_loop_dep: Dict[str, Any]
    spawn_loop_code_hash: str
    expensive_dep: Dict[str, Any]
    expensive_code_hash: str


@dataclass
class ConfigNodeSession:  # pylint: disable=too-many-instance-attributes
    """Managed single dev node supporting graceful in-place config restarts."""

    managed: LightDevNode
    node: CkbNode
    dev_ctx: DevGenesisContext
    active_params: TxPoolTomlParams
    utxos: List[InputCell] = field(default_factory=list)
    contracts: Optional[ContractDeps] = None
    _utxo_cursor: int = 0
    _restarted_proc: Optional[subprocess.Popen] = None
    _restarted_log: Any = None

    @property
    def client(self) -> Any:
        """Return RPCClient bound to this node."""
        return self.node.getClient()

    @property
    def asserter(self) -> TxPoolAsserter:
        """Return a Domain 2 reconciler bound to this node."""
        return TxPoolAsserter(self.client)

    def next_utxo(self) -> InputCell:
        """Pop the next unused pre-funded UTXO cell."""
        if self._utxo_cursor >= len(self.utxos):
            raise RuntimeError(
                f"Exhausted pre-funded UTXO pool ({len(self.utxos)} cells)"
            )
        cell = self.utxos[self._utxo_cursor]
        self._utxo_cursor += 1
        return cell

    def _stop_active_process(self) -> None:
        if self._restarted_proc is not None:
            if self._restarted_proc.poll() is None:
                self._restarted_proc.terminate()
                try:
                    self._restarted_proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    self._restarted_proc.kill()
                    self._restarted_proc.wait(timeout=5)
            self._restarted_proc = None
            if self._restarted_log is not None:
                self._restarted_log.close()
                self._restarted_log = None
            self.node.ckb_pid = -1
        else:
            self.managed.stop(save_logs=False, clean=False)

    def restart_with(self, params: TxPoolTomlParams) -> None:
        """Gracefully stop (SIGTERM), re-render `ckb.toml`, and wait for RPC/pool sync."""
        self._stop_active_process()
        self.node.prepare(other_ckb_config=params.to_overrides())
        log_path = Path(self.node.ckb_dir) / "node.log"
        # pylint: disable=consider-using-with
        self._restarted_log = open(log_path, "ab")
        self._restarted_proc = subprocess.Popen(
            ["./ckb", "run", "--indexer", "--skip-spec-check"],
            cwd=self.node.ckb_dir,
            stdout=self._restarted_log,
            stderr=subprocess.STDOUT,
        )
        self.node.ckb_pid = self._restarted_proc.pid
        tip_num = wait_rpc_ready(
            self.node,
            timeout=20.0,
            process=self._restarted_proc,
            expected_p2p_port=self.managed.p2p_port,
        )
        wait_tx_pool_synced(self.client, timeout=15.0)
        wait_for_indexer(self.node, tip_num, timeout=20.0)
        self.active_params = params

    def ensure_config(self, params: TxPoolTomlParams) -> None:
        """Restart in-place only if `params` differs from the active config."""
        if self.active_params != params:
            self.restart_with(params)

    def close(self, save_logs: bool) -> None:
        """Terminate any active child process, archive logs on failure, and clean dir."""
        self._stop_active_process()
        self.managed.stop(save_logs=save_logs, clean=True)


def _request_failed(request: Any, initial_failed: int) -> bool:
    session = getattr(request, "session", None)
    return session is not None and getattr(session, "testsfailed", 0) > initial_failed


def _load_contract_outputs(
    lock1: Dict[str, str],
) -> Tuple[List[OutputSpec], int, Tuple[str, str]]:
    """Load test contract binaries and return `(outputs, total_cap, code_hashes)`."""
    root = Path(get_project_root()) / "source" / "contract" / "test_cases"
    spawn_bytes = (root / "spawn_loop_times").read_bytes()
    exp_bytes = (root / "spawn_stop_16_spawn_create_17_spawn").read_bytes()
    spawn_cap = (len(spawn_bytes) + 100) * SHANNON_PER_CKB
    exp_cap = (len(exp_bytes) + 100) * SHANNON_PER_CKB
    outputs = [
        OutputSpec(spawn_cap, lock1, data="0x" + spawn_bytes.hex()),
        OutputSpec(exp_cap, lock1, data="0x" + exp_bytes.hex()),
    ]
    code_hashes = (ckb_blake2b_hex(spawn_bytes), ckb_blake2b_hex(exp_bytes))
    return outputs, spawn_cap + exp_cap, code_hashes


def _fund_utxos_and_contracts(
    client: Any,
    dev_ctx: DevGenesisContext,
    utxo_count: int,
    deploy_contracts: bool,
) -> Tuple[List[InputCell], Optional[ContractDeps]]:
    """Split `account1_cell` into UTXOs (and optional test contracts) in one block."""
    lock1 = dev_ctx.account1_cell.lock
    outputs: List[OutputSpec] = []
    code_hashes: Optional[Tuple[str, str]] = None
    used_cap = _SPLIT_FEE

    if deploy_contracts:
        c_outs, c_cap, code_hashes = _load_contract_outputs(lock1)
        outputs.extend(c_outs)
        used_cap += c_cap

    utxo_start = len(outputs)
    outputs.extend(OutputSpec(_UTXO_CAPACITY, lock1) for _ in range(utxo_count))
    used_cap += utxo_count * _UTXO_CAPACITY
    outputs.append(OutputSpec(dev_ctx.account1_cell.capacity - used_cap, lock1))

    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            fee=_SPLIT_FEE,
            outputs=outputs,
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    split_hash = calc_tx_hash(split_tx)
    mine_block(
        client,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[proposal_short_id(split_hash)],
        ),
    )
    mine_empty_blocks(client, 1)
    mine_block(
        client,
        BlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_transactions=[split_tx],
        ),
    )
    wait_tx_pool_synced(client, timeout=15.0)
    utxos = [
        make_output_cell_input(split_tx, utxo_start + idx) for idx in range(utxo_count)
    ]
    if code_hashes is None:
        return utxos, None
    contracts = ContractDeps(
        spawn_loop_dep={
            "out_point": {"tx_hash": split_hash, "index": "0x0"},
            "dep_type": "code",
        },
        spawn_loop_code_hash=code_hashes[0],
        expensive_dep={
            "out_point": {"tx_hash": split_hash, "index": "0x1"},
            "dep_type": "code",
        },
        expensive_code_hash=code_hashes[1],
    )
    return utxos, contracts


@contextmanager
def _managed_config_node(
    request: pytest.FixtureRequest,
    name: str,
    params: TxPoolTomlParams,
    utxo_count: int = 12,
    deploy_contracts: bool = False,
) -> Iterator[ConfigNodeSession]:
    """Launch a 15-block dev node with custom `[tx_pool]` config and safe teardown."""
    managed = LightDevNode(
        options=LightNodeOptions(
            name=name,
            premine_blocks=DEFAULT_PREMINE_BLOCKS,
            ckb_config_overrides=params.to_overrides(),
            wait_indexer=True,
        )
    )
    initial_failed = getattr(getattr(request, "session", None), "testsfailed", 0)
    failed = False
    session: Optional[ConfigNodeSession] = None
    try:
        node = managed.start(keep_logs_on_error=True)
        client = node.getClient()
        dev_ctx = discover_dev_context(client)
        utxos, contracts = _fund_utxos_and_contracts(
            client, dev_ctx, utxo_count, deploy_contracts
        )
        session = ConfigNodeSession(
            managed=managed,
            node=node,
            dev_ctx=dev_ctx,
            active_params=params,
            utxos=utxos,
            contracts=contracts,
        )
        yield session
    except BaseException:
        failed = True
        raise
    finally:
        save_logs = failed or _request_failed(request, initial_failed)
        if session is not None:
            session.close(save_logs=save_logs)
        else:
            managed.stop(save_logs=save_logs, clean=True)


def _make_tx(
    dev_ctx: DevGenesisContext,
    inp: InputCell,
    fee: int,
    target_size: Optional[int] = None,
    data: str = "0x",
) -> TxBundle:
    """Build and sign a single-input secp256k1 tx (optionally padded to exact size)."""
    params = TxBuildParams(
        inputs=[inp],
        fee=fee,
        outputs=[OutputSpec(inp.capacity - fee, dict(inp.lock), data=data)],
        cell_deps=[dev_ctx.secp256k1_dep_group],
        private_key=ACCOUNT_PRIVATE_1,
    )
    tx_dict = (
        build_sized_tx(params, target_size, pad_via="outputs_data")
        if target_size is not None
        else build_transfer_tx(params)
    )
    return TxBundle(
        tx_dict=tx_dict,
        tx_hash=calc_tx_hash(tx_dict),
        fee=fee,
        size_in_block=serialized_size_in_block(tx_dict),
    )


def _make_contract_tx(
    dev_ctx: DevGenesisContext,
    inp: InputCell,
    contract_dep: Dict[str, Any],
    code_hash: str,
    fee: int = 1_000_000,
) -> TxBundle:
    """Build a tx invoking a deployed `data2` type script (`contract_dep` at index 0)."""
    type_script = {"code_hash": code_hash, "hash_type": "data2", "args": "0x02"}
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[inp],
            fee=fee,
            outputs=[
                OutputSpec(
                    inp.capacity - fee,
                    dict(inp.lock),
                    type_script=type_script,
                    data="0x1234",
                )
            ],
            cell_deps=[contract_dep, dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    return TxBundle(
        tx_dict=tx_dict,
        tx_hash=calc_tx_hash(tx_dict),
        fee=fee,
        size_in_block=serialized_size_in_block(tx_dict),
    )


def _wait_tx_status(
    client: Any, tx_hash: str, expected_status: str, timeout: float = 20.0
) -> Dict[str, Any]:
    """Wait until `get_transaction(tx_hash)` reaches `expected_status`."""
    holder: Dict[str, Any] = {}

    def _reached() -> bool:
        resp = client.get_transaction(tx_hash, "0x2", False)
        if resp["tx_status"]["status"] == expected_status:
            holder["resp"] = resp
            return True
        return False

    wait_until(
        _reached,
        timeout=timeout,
        interval=0.05,
        desc=f"tx {tx_hash[:10]} -> {expected_status}",
    )
    return holder["resp"]


# ---------------------------------------------------------------------------
# Fixtures: 4 lightweight 15-block config clusters
# ---------------------------------------------------------------------------


@pytest.fixture(scope="class", name="rbf_disabled_env")
def fixture_rbf_disabled_env(
    request: pytest.FixtureRequest,
) -> Iterator[ConfigNodeSession]:
    """Config Group A1: RBF disabled (`min_rbf_rate == min_fee_rate` / `<`)."""
    params = TxPoolTomlParams(min_fee_rate=1_000, min_rbf_rate=1_000)
    with _managed_config_node(
        request, "cfg_a1_rbf_off", params, utxo_count=10
    ) as session:
        yield session


@pytest.fixture(scope="class", name="verify_cycles_env")
def fixture_verify_cycles_env(
    request: pytest.FixtureRequest,
) -> Iterator[ConfigNodeSession]:
    """Config Group A2: `min_fee_rate=0`, `min_rbf_rate=0`, low verify cycles, 1 worker."""
    params = TxPoolTomlParams(
        min_fee_rate=0,
        min_rbf_rate=0,
        max_tx_verify_cycles=100_000,
        max_tx_verify_workers=1,
    )
    with _managed_config_node(
        request,
        "cfg_a2_verify_q",
        params,
        utxo_count=28,
        deploy_contracts=True,
    ) as session:
        yield session


@pytest.fixture(scope="class", name="high_fee_env")
def fixture_high_fee_env(request: pytest.FixtureRequest) -> Iterator[ConfigNodeSession]:
    """Config Group B: High `min_fee_rate=5_000` and `min_rbf_rate=8_000`."""
    params = TxPoolTomlParams(min_fee_rate=5_000, min_rbf_rate=8_000)
    with _managed_config_node(
        request, "cfg_b_high_fee", params, utxo_count=12
    ) as session:
        yield session


@pytest.fixture(scope="class", name="full_pool_and_expiry_env")
def fixture_full_pool_and_expiry_env(
    request: pytest.FixtureRequest,
) -> Iterator[ConfigNodeSession]:
    """Config Group C: Small pool (`2_000 B`), custom `recent_reject` path."""
    params = TxPoolTomlParams(
        max_tx_pool_size=_SMALL_POOL_LIMIT,
        min_fee_rate=1_000,
        min_rbf_rate=1_500,
        keep_rejected_tx_hashes_count=100,
        keep_rejected_tx_hashes_days=0,
        recent_reject="custom_recent_reject",
    )
    with _managed_config_node(
        request, "cfg_c_full_exp", params, utxo_count=24
    ) as session:
        yield session


@pytest.fixture(scope="class", name="recent_reject_degrade_env")
def fixture_recent_reject_degrade_env(
    request: pytest.FixtureRequest,
) -> Iterator[ConfigNodeSession]:
    """Config Group D: `recent_reject = ""` empty-string trap -> regular-file degradation."""
    params = TxPoolTomlParams(
        min_fee_rate=5_000,
        min_rbf_rate=8_000,
        max_tx_verify_cycles=5_000,
        keep_rejected_tx_hashes_days=0,
        recent_reject="",
    )
    with _managed_config_node(
        request, "cfg_d_rr_degrade", params, utxo_count=8
    ) as session:
        yield session


# ---------------------------------------------------------------------------
# Config Group A1: RBF Disabled Boundary (min_rbf_rate == / < min_fee_rate)
# ---------------------------------------------------------------------------


class TestConfigGroupARbfDisabled:
    """RBF-off boundary checks: `min_rbf_rate == min_fee_rate` and `<`."""

    @staticmethod
    def _verify_rbf_disabled_get_tx(
        env: ConfigNodeSession, params: TxPoolTomlParams
    ) -> None:
        env.ensure_config(params)
        client = env.client
        client.clear_tx_pool()
        utxo = env.next_utxo()
        tx1 = _make_tx(env.dev_ctx, utxo, fee=5_000)
        assert client.send_transaction(tx1.tx_dict, "passthrough") == tx1.tx_hash

        triplet = assert_tx_verbosity_triplet(
            client,
            tx1.tx_hash,
            ExpectedTxState(
                status="pending", fee=tx1.fee, size_in_block=tx1.size_in_block
            ),
        )
        assert triplet["0x2"]["fee"] == hex(tx1.fee)
        assert triplet["0x2"]["min_replace_fee"] is None
        assert_tx_views_reconciled(
            client,
            tx1.tx_hash,
            ExpectedTxState(
                status="pending", fee=tx1.fee, size_in_block=tx1.size_in_block
            ),
        )

        tx_ds = _make_tx(env.dev_ctx, utxo, fee=50_000)
        err_resp = client.call_full("send_transaction", [tx_ds.tx_dict, "passthrough"])
        assert_jsonrpc_error(err_resp, -301, "Dead")
        assert (
            client.get_transaction(tx1.tx_hash, "0x2", False)["tx_status"]["status"]
            == "pending"
        )
        env.asserter.assert_inv_pool_05_reject_boundary(
            tx_ds.tx_hash, expect_recorded=True, expect_type="Resolve"
        )

    @staticmethod
    def _verify_rbf_disabled_queries_and_preflight(
        env: ConfigNodeSession,
        params: TxPoolTomlParams,
        expected_rbf_hex: str,
    ) -> None:
        env.ensure_config(params)
        client = env.client
        client.clear_tx_pool()

        info = assert_tx_pool_info_schema(client.tx_pool_info())
        assert info["min_fee_rate"] == hex(params.min_fee_rate)
        assert info["min_rbf_rate"] == expected_rbf_hex
        assert info["min_rbf_rate"] != "0x0"

        utxo = env.next_utxo()
        tx1 = _make_tx(env.dev_ctx, utxo, fee=5_000)
        assert client.send_transaction(tx1.tx_dict, "passthrough") == tx1.tx_hash

        # PATH-06 / FIND-07: test_tx_pool_accept skips enable_rbf/submit_entry
        tx_ds = _make_tx(env.dev_ctx, utxo, fee=50_000)
        accept_resp = client.call_full(
            "test_tx_pool_accept", [tx_ds.tx_dict, "passthrough"]
        )
        accept_res = assert_jsonrpc_result(accept_resp)
        assert int(accept_res["fee"], 16) == tx_ds.fee
        assert (
            client.get_transaction(tx_ds.tx_hash, "0x2", False)["tx_status"]["status"]
            == "unknown"
        )

        # send_transaction rejects -301 Resolve(Dead) & records conflicted cache
        send_resp = client.call_full("send_transaction", [tx_ds.tx_dict, "passthrough"])
        assert_jsonrpc_error(send_resp, -301, "Dead")

        raw_verbose = assert_raw_tx_pool_schema(client.get_raw_tx_pool(True), True)
        assert tx1.tx_hash in raw_verbose["pending"]
        assert tx_ds.tx_hash not in raw_verbose["pending"]
        assert tx_ds.tx_hash in raw_verbose["conflicted"]
        assert_pool_snapshot_consistent(client)

    # TEST-MAP: GT-CFG-04
    @pytest.mark.l1_core
    @pytest.mark.atomic_ids("GT-CFG-04")
    def test_rbf_disabled_equal_and_less_than_min_fee_rate(
        self, rbf_disabled_env: ConfigNodeSession
    ) -> None:
        """GT-CFG-04: `min_rbf_rate ==` and `< min_fee_rate` hide `min_replace_fee`."""
        eq_params = TxPoolTomlParams(min_fee_rate=1_000, min_rbf_rate=1_000)
        lt_params = TxPoolTomlParams(min_fee_rate=1_000, min_rbf_rate=800)
        self._verify_rbf_disabled_get_tx(rbf_disabled_env, eq_params)
        self._verify_rbf_disabled_get_tx(rbf_disabled_env, lt_params)

    # TEST-MAP: TPQ-CFG-04
    # TEST-MAP: STX-CFG-07
    # TEST-MAP: TPO-CFG-07
    @pytest.mark.l2_full
    @pytest.mark.atomic_ids("TPQ-CFG-04", "STX-CFG-07", "TPO-CFG-07")
    def test_rbf_disabled_info_echo_conflicted_and_preflight_divergence(
        self, rbf_disabled_env: ConfigNodeSession
    ) -> None:
        """TPQ-CFG-04 / STX-CFG-07(a) / TPO-CFG-07(b): raw echo, conflicted & PATH-06."""
        eq_params = TxPoolTomlParams(min_fee_rate=1_000, min_rbf_rate=1_000)
        lt_params = TxPoolTomlParams(min_fee_rate=1_000, min_rbf_rate=800)
        order = (
            [(lt_params, "0x320"), (eq_params, "0x3e8")]
            if rbf_disabled_env.active_params == lt_params
            else [(eq_params, "0x3e8"), (lt_params, "0x320")]
        )
        for params, expected_hex in order:
            self._verify_rbf_disabled_queries_and_preflight(
                rbf_disabled_env, params, expected_hex
            )


# ---------------------------------------------------------------------------
# Config Group A2: Zero Fee Rate + Verify Cycles + Single-Worker VerifyQueue
# ---------------------------------------------------------------------------


class TestConfigGroupAVerifyCyclesAndQueue:
    """`min_fee_rate=0`, `max_tx_verify_cycles`, `max_tx_verify_workers=1`, VerifyQueue."""

    # TEST-MAP: GT-CFG-11
    @pytest.mark.l1_core
    @pytest.mark.atomic_ids("GT-CFG-11")
    def test_async_exceeded_maximum_cycles_rejected(
        self, verify_cycles_env: ConfigNodeSession
    ) -> None:
        """GT-CFG-11: async channel records `Verification(ExceededMaximumCycles)`."""
        client = verify_cycles_env.client
        assert verify_cycles_env.contracts is not None
        contracts = verify_cycles_env.contracts

        tx_over = _make_contract_tx(
            verify_cycles_env.dev_ctx,
            verify_cycles_env.next_utxo(),
            contracts.spawn_loop_dep,
            contracts.spawn_loop_code_hash,
            fee=100_000,
        )
        returned_hash = client.send_test_transaction(tx_over.tx_dict, "passthrough")
        assert returned_hash == tx_over.tx_hash

        rejected_view = _wait_tx_status(
            client, tx_over.tx_hash, "rejected", timeout=25.0
        )
        reason_obj = json.loads(rejected_view["tx_status"]["reason"])
        assert reason_obj["type"] == "Verification"
        assert "ExceededMaximumCycles" in reason_obj["description"]
        verify_cycles_env.asserter.assert_inv_pool_05_reject_boundary(
            tx_over.tx_hash, expect_recorded=True, expect_type="Verification"
        )

    # TEST-MAP: STX-CFG-06
    # TEST-MAP: TPO-CFG-09
    @pytest.mark.l2_full
    @pytest.mark.atomic_ids("STX-CFG-06", "TPO-CFG-09")
    def test_zero_fee_rate_and_single_worker_local_cycles_bypass(
        self, verify_cycles_env: ConfigNodeSession
    ) -> None:
        """STX-CFG-06(a) & TPO-CFG-09: zero fee admitted & local async ignores 100k cap."""
        client = verify_cycles_env.client
        client.clear_tx_pool()

        # STX-CFG-06(a): min_fee_rate = 0 allows fee == 0
        tx_zero = _make_tx(verify_cycles_env.dev_ctx, verify_cycles_env.next_utxo(), 0)
        assert (
            client.send_transaction(tx_zero.tx_dict, "passthrough") == tx_zero.tx_hash
        )
        assert_tx_views_reconciled(
            client,
            tx_zero.tx_hash,
            ExpectedTxState(
                status="pending", fee=0, size_in_block=tx_zero.size_in_block
            ),
        )

        # TPO-CFG-09: normal secp256k1 (~1.6M cycles > max_tx_verify_cycles=100_000)
        # passes through single-worker VerifyMgr via send_test_transaction
        tx_async = _make_tx(
            verify_cycles_env.dev_ctx, verify_cycles_env.next_utxo(), fee=5_000
        )
        assert (
            client.send_test_transaction(tx_async.tx_dict, "passthrough")
            == tx_async.tx_hash
        )
        pending_view = _wait_tx_status(
            client, tx_async.tx_hash, "pending", timeout=15.0
        )
        assert int(pending_view["cycles"], 16) > 100_000
        assert_tx_views_reconciled(
            client,
            tx_async.tx_hash,
            ExpectedTxState(
                status="pending",
                fee=tx_async.fee,
                size_in_block=tx_async.size_in_block,
            ),
        )

    @staticmethod
    def _verify_clear_and_remove_verify_queue(
        client: Any,
        tx_in_pool_hash: str,
        queued_hash: str,
        tail_hash: str,
    ) -> None:
        """PATH-04/TPO-OUT-21 & TPO-OUT-18: clear keeps verify_queue; remove deletes 1."""
        # PATH-04 / TPO-OUT-21: clear_tx_pool clears pool_map but keeps verify_queue intact
        # (`tx-pool/src/process.rs:924-938` only clears `tx_pool`, not `self.verify_queue`).
        assert assert_jsonrpc_result(client.call_full("clear_tx_pool", [])) is None
        info_post_clear = assert_tx_pool_info_schema(client.tx_pool_info())
        assert (
            client.get_transaction(tx_in_pool_hash, "0x2", False)["tx_status"]["status"]
            == "unknown"
        )
        assert tx_in_pool_hash not in client.get_raw_tx_pool(False)["pending"]
        assert (
            int(info_post_clear["verify_queue_size"], 16) >= 2
        ), f"clear_tx_pool unexpectedly emptied verify_queue: {info_post_clear}"

        # TPO-OUT-18: remove_transaction hits verify_queue first
        # (`tx-pool/src/process.rs:446-451`) and removes a queued tx directly.
        assert (
            assert_pool_tx_detail_schema(client.get_pool_tx_detail_info(tail_hash))[
                "entry_status"
            ]
            == "unknown"
        )
        before = client.tx_pool_info()
        vq_before_rem = int(before["verify_queue_size"], 16)
        assert vq_before_rem >= 2
        assert (
            assert_jsonrpc_result(client.call_full("remove_transaction", [queued_hash]))
            is True
        )
        # A verifier can admit another queued transaction between the two samples.
        after = client.tx_pool_info()
        remaining = int(after["verify_queue_size"], 16)
        admitted = int(after["pending"], 16) - int(before["pending"], 16)
        assert 1 <= remaining < vq_before_rem
        assert remaining + admitted == vq_before_rem - 1
        assert (
            assert_jsonrpc_result(client.call_full("remove_transaction", [queued_hash]))
            is False
        )
        assert (
            client.get_transaction(queued_hash, "0x2", False)["tx_status"]["status"]
            == "unknown"
        )

    @staticmethod
    def _assert_queued_duplicate_priority(client: Any, bundle: TxBundle) -> None:
        """Size rejection precedes duplicate detection for identical raw hashes."""
        queued = bundle.tx_dict
        probe = {**queued, "witnesses": ["0x"]}
        pad = 512_001 - serialized_size_in_block(probe)
        oversized = {**probe, "witnesses": ["0x" + "ab" * pad]}
        assert serialized_size_in_block(oversized) == 512_001
        assert calc_tx_hash(oversized) == bundle.tx_hash
        for method in ("test_tx_pool_accept", "send_test_transaction"):
            assert_jsonrpc_error(
                client.call_full(method, [oversized, "passthrough"]), -1110
            )
        for method in ("test_tx_pool_accept", "send_transaction"):
            assert_jsonrpc_error(
                client.call_full(method, [queued, "passthrough"]), -1107
            )
            assert (
                client.get_transaction(bundle.tx_hash)["tx_status"]["status"]
                == "unknown"
            )

    # TEST-MAP: TPQ-OUT-15
    # TEST-MAP: TPQ-CFG-09
    # TEST-MAP: TPO-OUT-18
    # TEST-MAP: TPO-OUT-21
    # TEST-MAP: TPO-IN-21
    # TEST-MAP: STX-OUT-08
    # TEST-MAP: TPO-OUT-04
    @pytest.mark.l2_full
    @pytest.mark.atomic_ids(
        "TPO-OUT-04",
        "TPQ-OUT-15",
        "TPQ-CFG-09",
        "TPO-OUT-18",
        "TPO-OUT-21",
        "TPO-IN-21",
        "STX-OUT-08",
    )
    def test_verify_queue_size_observation_and_clear(
        self, verify_cycles_env: ConfigNodeSession
    ) -> None:
        """1. 先放入普通交易，再批量发送高开销交易并确认验证队列积压。
        2. 对同哈希的超限与原始交易分别验证大小和查重错误，再清池并移除队列项。
        3. 清空验证队列并等待屏障交易，核对最终状态。
        """
        # 1. 先放入普通交易，再批量发送高开销交易并确认验证队列积压。
        client = verify_cycles_env.client
        client.clear_tx_pool()
        client.clear_tx_verify_queue()
        assert verify_cycles_env.contracts is not None
        contracts = verify_cycles_env.contracts

        # Stage 1 regular pending tx in pool_map to contrast against verify_queue.
        tx_in_pool = _make_tx(
            verify_cycles_env.dev_ctx, verify_cycles_env.next_utxo(), fee=5_000
        )
        assert (
            client.send_transaction(tx_in_pool.tx_dict, "passthrough")
            == tx_in_pool.tx_hash
        )
        assert int(client.tx_pool_info()["pending"], 16) == 1

        burst_txs = [
            _make_contract_tx(
                verify_cycles_env.dev_ctx,
                verify_cycles_env.next_utxo(),
                contracts.expensive_dep,
                contracts.expensive_code_hash,
                fee=1_000_000,
            )
            for _ in range(_VERIFY_QUEUE_BURST)
        ]
        est = assert_jsonrpc_result(
            client.call_full("estimate_cycles", [burst_txs[0].tx_dict])
        )
        assert (
            int(est["cycles"], 16)
            > verify_cycles_env.active_params.max_tx_verify_cycles
        )

        for bundle in burst_txs:
            resp = client.call_full(
                "send_test_transaction", [bundle.tx_dict, "passthrough"]
            )
            assert assert_jsonrpc_result(resp) == bundle.tx_hash

        info_mid = assert_tx_pool_info_schema(client.tx_pool_info())
        assert (
            int(info_mid["verify_queue_size"], 16) >= 3
        ), f"Expected verify_queue_size >= 3, got {info_mid}"
        assert (
            int(info_mid["pending"], 16) + int(info_mid["verify_queue_size"], 16)
            <= len(burst_txs) + 1
        )

        # TPO-IN-21 / STX-OUT-08：在移除前验证队列中的同哈希交易。

        # 2. 对同哈希的超限与原始交易分别验证大小和查重错误，再清池并移除队列项。
        self._assert_queued_duplicate_priority(client, burst_txs[-2])

        queued_hash, tail_hash = burst_txs[-2].tx_hash, burst_txs[-1].tx_hash
        self._verify_clear_and_remove_verify_queue(
            client, tx_in_pool.tx_hash, queued_hash, tail_hash
        )

        # 3. 清空验证队列并等待屏障交易，核对最终状态。
        assert (
            assert_jsonrpc_result(client.call_full("clear_tx_verify_queue", [])) is None
        )
        wait_until(
            lambda: int(client.tx_pool_info()["verify_queue_size"], 16) == 0,
            timeout=15.0,
            interval=0.05,
            desc="verify_queue_size == 0 after clear_tx_verify_queue",
        )
        # Drain the single in-flight verify worker via a lightweight FIFO barrier tx
        tx_barrier = _make_tx(
            verify_cycles_env.dev_ctx, verify_cycles_env.next_utxo(), fee=5_000
        )
        assert (
            client.send_test_transaction(tx_barrier.tx_dict, "passthrough")
            == tx_barrier.tx_hash
        )
        _wait_tx_status(client, tx_barrier.tx_hash, "pending", timeout=15.0)
        wait_until(
            lambda: int(client.tx_pool_info()["verify_queue_size"], 16) == 0,
            timeout=15.0,
            interval=0.05,
            desc="verify_queue_size == 0 after barrier tx",
        )
        snap = assert_pool_snapshot_consistent(client)
        assert snap.pool_info["verify_queue_size"] == "0x0"
        assert int(snap.pool_info["pending"], 16) < len(burst_txs) + 1
        assert (
            client.get_transaction(tail_hash, "0x2", False)["tx_status"]["status"]
            == "unknown"
        )
        assert (
            client.get_transaction(queued_hash, "0x2", False)["tx_status"]["status"]
            == "unknown"
        )


# ---------------------------------------------------------------------------
# Config Group B: High min_fee_rate (5_000) & High min_rbf_rate (8_000)
# ---------------------------------------------------------------------------


class TestConfigGroupBHighFeeAndRbf:
    """Custom high `min_fee_rate=5_000` and `min_rbf_rate=8_000` boundaries."""

    # TEST-MAP: GT-CFG-06
    @pytest.mark.l1_core
    @pytest.mark.atomic_ids("GT-CFG-06")
    def test_high_min_fee_rate_low_fee_rejected_recorded(
        self, high_fee_env: ConfigNodeSession
    ) -> None:
        """GT-CFG-06: fee below `min_fee_rate=5_000` fails `-1104` and writes `LowFeeRate`."""
        client = high_fee_env.client
        utxo = high_fee_env.next_utxo()
        probe = _make_tx(high_fee_env.dev_ctx, utxo, fee=1_000)
        min_fee = calc_min_fee(probe.size_in_block, 5_000)
        tx_low = _make_tx(
            high_fee_env.dev_ctx,
            utxo,
            fee=min_fee - 1,
            target_size=probe.size_in_block,
        )

        resp = client.call_full("send_transaction", [tx_low.tx_dict, "passthrough"])
        assert_jsonrpc_error(resp, -1104, "LowFeeRate")
        high_fee_env.asserter.assert_inv_pool_05_reject_boundary(
            tx_low.tx_hash, expect_recorded=True, expect_type="LowFeeRate"
        )

    # TEST-MAP: GT-CFG-05
    @pytest.mark.l1_core
    @pytest.mark.atomic_ids("GT-CFG-05")
    def test_high_min_rbf_rate_exact_formula_and_replacement(
        self, high_fee_env: ConfigNodeSession
    ) -> None:
        """GT-CFG-05: `min_rbf_rate=8_000` exact formula, `-1` fails `-1111`, exact succeeds."""
        client = high_fee_env.client
        client.clear_tx_pool()
        utxo = high_fee_env.next_utxo()
        base_size = _PADDED_TX_SIZE
        exact_min_fee = calc_min_fee(base_size, 5_000)

        tx1 = _make_tx(
            high_fee_env.dev_ctx, utxo, fee=exact_min_fee, target_size=base_size
        )
        assert client.send_transaction(tx1.tx_dict, "passthrough") == tx1.tx_hash

        expected_min_rbf = calc_min_replace_fee(tx1.fee, 0, tx1.size_in_block, 8_000)
        tx1_view = assert_tx_schema(client.get_transaction(tx1.tx_hash, "0x2", False))
        assert int(tx1_view["min_replace_fee"], 16) == expected_min_rbf
        assert_tx_views_reconciled(
            client,
            tx1.tx_hash,
            ExpectedTxState(
                status="pending", fee=tx1.fee, size_in_block=tx1.size_in_block
            ),
        )

        # min_replace_fee - 1 fails -1111 PoolRejectedRBF
        tx_short = _make_tx(
            high_fee_env.dev_ctx,
            utxo,
            fee=expected_min_rbf - 1,
            target_size=base_size,
        )
        short_resp = client.call_full(
            "send_transaction", [tx_short.tx_dict, "passthrough"]
        )
        assert_jsonrpc_error(short_resp, -1111, "RBF")
        high_fee_env.asserter.assert_inv_pool_05_reject_boundary(
            tx_short.tx_hash, expect_recorded=True, expect_type="RBFRejected"
        )
        assert (
            client.get_transaction(tx1.tx_hash, "0x2", False)["tx_status"]["status"]
            == "pending"
        )

        # Exact min_replace_fee replaces tx1; tx1 becomes rejected(RBFRejected)
        tx_exact = _make_tx(
            high_fee_env.dev_ctx,
            utxo,
            fee=expected_min_rbf,
            target_size=base_size,
        )
        assert (
            client.send_transaction(tx_exact.tx_dict, "passthrough") == tx_exact.tx_hash
        )
        high_fee_env.asserter.assert_inv_pool_05_reject_boundary(
            tx1.tx_hash, expect_recorded=True, expect_type="RBFRejected"
        )
        assert_tx_views_reconciled(
            client,
            tx_exact.tx_hash,
            ExpectedTxState(
                status="pending", fee=tx_exact.fee, size_in_block=tx_exact.size_in_block
            ),
        )

    # TEST-MAP: STX-CFG-06
    # TEST-MAP: STX-CFG-07
    # TEST-MAP: TPQ-CFG-05
    # TEST-MAP: TPO-CFG-07
    @pytest.mark.l2_full
    @pytest.mark.atomic_ids("STX-CFG-06", "STX-CFG-07", "TPQ-CFG-05", "TPO-CFG-07")
    def test_high_fee_and_rbf_queries_preflight_async_and_estimate(
        self, high_fee_env: ConfigNodeSession
    ) -> None:
        """TPQ-CFG-05 / STX-CFG-06(b) / STX-CFG-07(b) / TPO-CFG-07(a) cross-RPC checks."""
        client = high_fee_env.client
        client.clear_tx_pool()

        # TPQ-CFG-05: exact hex echo in tx_pool_info()
        info = assert_tx_pool_info_schema(client.tx_pool_info())
        assert info["min_fee_rate"] == "0x1388"
        assert info["min_rbf_rate"] == "0x1f40"

        utxo = high_fee_env.next_utxo()
        base_size = _PADDED_TX_SIZE
        exact_min_fee = calc_min_fee(base_size, 5_000)

        # TPO-CFG-07(a) + STX-CFG-06(b): fee = min_fee - 1
        tx_low = _make_tx(
            high_fee_env.dev_ctx,
            utxo,
            fee=exact_min_fee - 1,
            target_size=base_size,
        )
        # test_tx_pool_accept fails sync -1104 without writing recent_reject
        acc_err = client.call_full(
            "test_tx_pool_accept", [tx_low.tx_dict, "passthrough"]
        )
        assert_jsonrpc_error(acc_err, -1104, "LowFeeRate")
        high_fee_env.asserter.assert_inv_pool_05_reject_boundary(
            tx_low.tx_hash, expect_recorded=False
        )

        # estimate_cycles skips fee check and succeeds
        est_res = assert_jsonrpc_result(
            client.call_full("estimate_cycles", [tx_low.tx_dict])
        )
        assert int(est_res["cycles"], 16) > 0

        # send_test_transaction returns hash and asynchronously records LowFeeRate
        assert (
            client.send_test_transaction(tx_low.tx_dict, "passthrough")
            == tx_low.tx_hash
        )
        _wait_tx_status(client, tx_low.tx_hash, "rejected", timeout=15.0)
        high_fee_env.asserter.assert_inv_pool_05_reject_boundary(
            tx_low.tx_hash, expect_recorded=True, expect_type="LowFeeRate"
        )

        # Exact min_fee succeeds; exact high-RBF replacement succeeds
        tx_ok = _make_tx(
            high_fee_env.dev_ctx, utxo, fee=exact_min_fee, target_size=base_size
        )
        assert client.send_transaction(tx_ok.tx_dict, "passthrough") == tx_ok.tx_hash
        min_rbf = calc_min_replace_fee(tx_ok.fee, 0, tx_ok.size_in_block, 8_000)
        tx_bad_rbf = _make_tx(
            high_fee_env.dev_ctx, utxo, fee=min_rbf - 1, target_size=base_size
        )
        assert_jsonrpc_error(
            client.call_full("send_transaction", [tx_bad_rbf.tx_dict, "passthrough"]),
            -1111,
            "RBF",
        )
        tx_good_rbf = _make_tx(
            high_fee_env.dev_ctx, utxo, fee=min_rbf, target_size=base_size
        )
        assert (
            client.send_transaction(tx_good_rbf.tx_dict, "passthrough")
            == tx_good_rbf.tx_hash
        )
        assert_pool_snapshot_consistent(client)


# ---------------------------------------------------------------------------
# Config Group C: Full Pool + 5-Shard Shrink + Custom recent_reject + Expiry=0
# ---------------------------------------------------------------------------


class TestConfigGroupCFullPoolShrinkAndExpiry:
    """Small `max_tx_pool_size`, 5-shard `shrink`, custom path restart, `expiry_hours=0`."""

    @staticmethod
    def _stage_three_bucket_full_pool(
        env: ConfigNodeSession,
    ) -> Tuple[TxBundle, TxBundle, TxBundle, TxBundle]:
        """Stage Proposed (5k) + Gap (6k) + Pending parent->child (8k, 8k) = 1,800 B."""
        client = env.client
        client.clear_tx_pool()

        tx_prop = _make_tx(
            env.dev_ctx, env.next_utxo(), fee=5_000, target_size=_PADDED_TX_SIZE
        )
        assert (
            client.send_transaction(tx_prop.tx_dict, "passthrough") == tx_prop.tx_hash
        )
        mine_tx_to_state(client, tx_prop.tx_hash, "proposed")

        tx_gap = _make_tx(
            env.dev_ctx, env.next_utxo(), fee=6_000, target_size=_PADDED_TX_SIZE
        )
        assert client.send_transaction(tx_gap.tx_dict, "passthrough") == tx_gap.tx_hash
        mine_block(
            client,
            BlockBuildOptions(
                include_transactions=False,
                include_proposals=False,
                extra_proposals=[proposal_short_id(tx_gap.tx_hash)],
            ),
        )
        assert (
            client.get_pool_tx_detail_info(tx_prop.tx_hash)["entry_status"]
            == "proposed"
        )
        assert client.get_pool_tx_detail_info(tx_gap.tx_hash)["entry_status"] == "gap"

        tx_parent = _make_tx(
            env.dev_ctx, env.next_utxo(), fee=8_000, target_size=_PADDED_TX_SIZE
        )
        assert (
            client.send_transaction(tx_parent.tx_dict, "passthrough")
            == tx_parent.tx_hash
        )
        child_input = make_output_cell_input(tx_parent.tx_dict, 0)
        tx_child = _make_tx(
            env.dev_ctx, child_input, fee=8_000, target_size=_PADDED_TX_SIZE
        )
        assert (
            client.send_transaction(tx_child.tx_dict, "passthrough") == tx_child.tx_hash
        )

        snap = assert_pool_snapshot_consistent(client)
        assert int(snap.pool_info["total_tx_size"], 16) == 4 * _PADDED_TX_SIZE
        assert int(snap.pool_info["total_tx_size"], 16) <= _SMALL_POOL_LIMIT
        return tx_prop, tx_gap, tx_parent, tx_child

    @staticmethod
    def _assert_evicted_full(env: ConfigNodeSession, tx_hash: str) -> None:
        client = env.client
        env.asserter.assert_inv_pool_05_reject_boundary(
            tx_hash, expect_recorded=True, expect_type="Full"
        )
        raw_ids = assert_raw_tx_pool_schema(client.get_raw_tx_pool(False), False)
        assert tx_hash not in raw_ids["pending"]
        assert tx_hash not in raw_ids["proposed"]
        snap = assert_pool_snapshot_consistent(client)
        assert int(snap.pool_info["total_tx_size"], 16) <= _SMALL_POOL_LIMIT

    def _verify_low_fee_preflight_and_reject(self, env: ConfigNodeSession) -> None:
        """TPO-OUT-06 / TPO-CFG-08 / STX-OUT-07(a): preflight Ok vs sync/async Full."""
        client = env.client
        tx_low = _make_tx(
            env.dev_ctx, env.next_utxo(), fee=2_500, target_size=_PADDED_TX_SIZE
        )
        # Absorbs previously skipped test_pool_full: preflight skips limit_size -> Ok
        acc_res = assert_jsonrpc_result(
            client.call_full("test_tx_pool_accept", [tx_low.tx_dict, "passthrough"])
        )
        assert int(acc_res["fee"], 16) == tx_low.fee
        env.asserter.assert_inv_pool_05_reject_boundary(
            tx_low.tx_hash, expect_recorded=False
        )

        # Synchronous send_transaction -> -1106 PoolIsFull & recent_reject(Full)
        low_err = client.call_full("send_transaction", [tx_low.tx_dict, "passthrough"])
        assert_jsonrpc_error(low_err, -1106, "PoolIsFull")
        self._assert_evicted_full(env, tx_low.tx_hash)

        # TPO-CFG-08: async send_test_transaction -> recent_reject(Full)
        tx_low_async = _make_tx(
            env.dev_ctx, env.next_utxo(), fee=2_600, target_size=_PADDED_TX_SIZE
        )
        assert (
            client.send_test_transaction(tx_low_async.tx_dict, "passthrough")
            == tx_low_async.tx_hash
        )
        _wait_tx_status(client, tx_low_async.tx_hash, "rejected", timeout=15.0)
        self._assert_evicted_full(env, tx_low_async.tx_hash)

    def _verify_gap_and_proposed_eviction(
        self, env: ConfigNodeSession, tx_prop: TxBundle
    ) -> None:
        """Verify `Gap` evicts before `Proposed`, then `Proposed` evicts when full."""
        client = env.client
        tx_gap2 = _make_tx(
            env.dev_ctx, env.next_utxo(), fee=6_000, target_size=_PADDED_TX_SIZE
        )
        tx_big_gap = _make_tx(
            env.dev_ctx, env.next_utxo(), fee=150_000, target_size=1_200
        )
        mine_block(
            client,
            BlockBuildOptions(
                include_transactions=False,
                include_proposals=False,
                extra_proposals=[
                    proposal_short_id(tx_gap2.tx_hash),
                    proposal_short_id(tx_big_gap.tx_hash),
                ],
            ),
        )
        assert (
            client.send_transaction(tx_gap2.tx_dict, "passthrough") == tx_gap2.tx_hash
        )
        assert client.get_pool_tx_detail_info(tx_gap2.tx_hash)["entry_status"] == "gap"
        assert (
            client.get_pool_tx_detail_info(tx_prop.tx_hash)["entry_status"]
            == "proposed"
        )

        # With Pending empty, Gap tx_big_gap pushes size > 2_000 -> evicts Gap tx_gap2
        assert (
            client.send_transaction(tx_big_gap.tx_dict, "passthrough")
            == tx_big_gap.tx_hash
        )
        self._assert_evicted_full(env, tx_gap2.tx_hash)
        assert (
            client.get_pool_tx_detail_info(tx_prop.tx_hash)["entry_status"]
            == "proposed"
        )

        # Clear Gap tx_big_gap; pre-propose large tx_big_prop directly into Proposed
        assert client.remove_transaction(tx_big_gap.tx_hash) is True
        tx_big_prop = _make_tx(
            env.dev_ctx, env.next_utxo(), fee=200_000, target_size=1_600
        )
        mine_block(
            client,
            BlockBuildOptions(
                include_transactions=False,
                include_proposals=False,
                extra_proposals=[proposal_short_id(tx_big_prop.tx_hash)],
            ),
        )
        mine_empty_blocks(client, 1)
        assert (
            client.get_pool_tx_detail_info(tx_prop.tx_hash)["entry_status"]
            == "proposed"
        )
        assert (
            client.send_transaction(tx_big_prop.tx_dict, "passthrough")
            == tx_big_prop.tx_hash
        )
        self._assert_evicted_full(env, tx_prop.tx_hash)
        assert (
            client.get_pool_tx_detail_info(tx_big_prop.tx_hash)["entry_status"]
            == "proposed"
        )

    # TEST-MAP: GT-CFG-07
    # TEST-MAP: STX-OUT-07
    # TEST-MAP: STX-SC-06
    # TEST-MAP: STX-CFG-08
    # TEST-MAP: TPQ-CFG-06
    # TEST-MAP: TPQ-ST-08
    # TEST-MAP: TPO-OUT-06
    # TEST-MAP: TPO-CFG-08
    # TEST-MAP: STX-OUT-17
    @pytest.mark.l2_full
    @pytest.mark.atomic_ids(
        "GT-CFG-07",
        "STX-OUT-07",
        "STX-SC-06",
        "STX-CFG-08",
        "TPQ-CFG-06",
        "TPQ-ST-08",
        "TPO-OUT-06",
        "TPO-CFG-08",
        "STX-OUT-17",
    )
    def test_full_pool_eviction_priority_and_preflight_divergence(
        self, full_pool_and_expiry_env: ConfigNodeSession
    ) -> None:
        """Full-pool eviction (`Pending -> Gap -> Proposed`), `-1106`, & `PATH-06`."""
        env = full_pool_and_expiry_env
        client = env.client

        # TPQ-CFG-06: max_tx_pool_size == 0x7d0 while tx_size_limit stays 0x7d000
        info = assert_tx_pool_info_schema(client.tx_pool_info())
        assert info["max_tx_pool_size"] == hex(_SMALL_POOL_LIMIT)
        assert int(info["tx_size_limit"], 16) == TX_SIZE_LIMIT

        tx_prop, tx_gap, tx_parent, tx_child = self._stage_three_bucket_full_pool(env)
        self._verify_low_fee_preflight_and_reject(env)

        # STX-OUT-07(b) / STX-SC-06: Pending evicts before Gap and Proposed
        tx_h1 = _make_tx(
            env.dev_ctx, env.next_utxo(), fee=100_000, target_size=_PADDED_TX_SIZE
        )
        assert client.send_transaction(tx_h1.tx_dict, "passthrough") == tx_h1.tx_hash
        self._assert_evicted_full(env, tx_child.tx_hash)
        assert client.get_pool_tx_detail_info(tx_gap.tx_hash)["entry_status"] == "gap"

        tx_h2 = _make_tx(
            env.dev_ctx, env.next_utxo(), fee=120_000, target_size=_PADDED_TX_SIZE
        )
        assert client.send_transaction(tx_h2.tx_dict, "passthrough") == tx_h2.tx_hash
        self._assert_evicted_full(env, tx_parent.tx_hash)

        # Even high-fee Pending tx_h1 (100k) is evicted before Gap (6k) / Proposed (5k)
        tx_h3 = _make_tx(
            env.dev_ctx, env.next_utxo(), fee=150_000, target_size=_PADDED_TX_SIZE
        )
        assert client.send_transaction(tx_h3.tx_dict, "passthrough") == tx_h3.tx_hash
        self._assert_evicted_full(env, tx_h1.tx_hash)
        assert client.get_pool_tx_detail_info(tx_gap.tx_hash)["entry_status"] == "gap"
        assert (
            client.get_pool_tx_detail_info(tx_prop.tx_hash)["entry_status"]
            == "proposed"
        )

        # Clear remaining Pending & Gap txs, then prove Gap -> Proposed eviction order
        assert client.remove_transaction(tx_h2.tx_hash) is True
        assert client.remove_transaction(tx_h3.tx_hash) is True
        assert client.remove_transaction(tx_gap.tx_hash) is True
        self._verify_gap_and_proposed_eviction(env, tx_prop)

    # TEST-MAP: GT-CFG-08
    # TEST-MAP: GT-CFG-10
    # TEST-MAP: TPQ-CFG-07
    # TEST-MAP: TPQ-ST-08
    @pytest.mark.l2_full
    @pytest.mark.atomic_ids("GT-CFG-08", "GT-CFG-10", "TPQ-CFG-07", "TPQ-ST-08")
    def test_custom_recent_reject_restart_and_expiry_hours_zero(
        self, full_pool_and_expiry_env: ConfigNodeSession
    ) -> None:
        """GT-CFG-10(a,c) custom path persistence + GT-CFG-08/TPQ-CFG-07 `expiry_hours=0`."""
        env = full_pool_and_expiry_env
        client = env.client
        client.clear_tx_pool()

        # Record 1 fresh rejected tx on the custom path before graceful restart
        tx_persist = _make_tx(env.dev_ctx, env.next_utxo(), fee=100, data="0xdeadbeef")
        assert_jsonrpc_error(
            client.call_full("send_transaction", [tx_persist.tx_dict, "passthrough"]),
            -1104,
            "LowFeeRate",
        )
        env.asserter.assert_inv_pool_05_reject_boundary(
            tx_persist.tx_hash, expect_recorded=True, expect_type="LowFeeRate"
        )
        custom_dir = Path(env.node.ckb_dir) / "custom_recent_reject"
        assert custom_dir.is_dir(), f"Custom recent_reject dir missing: {custom_dir}"

        # Restart with expiry_hours=0 keeping the same custom_recent_reject path
        env.restart_with(
            TxPoolTomlParams(
                max_tx_pool_size=_SMALL_POOL_LIMIT,
                min_fee_rate=1_000,
                min_rbf_rate=1_500,
                expiry_hours=0,
                keep_rejected_tx_hashes_count=100,
                keep_rejected_tx_hashes_days=0,
                recent_reject="custom_recent_reject",
            )
        )
        # GT-CFG-10(a): rejected record survives graceful restart on custom path
        env.asserter.assert_inv_pool_05_reject_boundary(
            tx_persist.tx_hash, expect_recorded=True, expect_type="LowFeeRate"
        )

        # GT-CFG-08 / TPQ-CFG-07 / TPQ-ST-08: expiry_hours=0 evicts after >15ms + 1 block
        tx_exp = _make_tx(env.dev_ctx, env.next_utxo(), fee=5_000)
        assert client.send_transaction(tx_exp.tx_dict, "passthrough") == tx_exp.tx_hash
        pre_snap = assert_tx_views_reconciled(
            client,
            tx_exp.tx_hash,
            ExpectedTxState(
                status="pending", fee=tx_exp.fee, size_in_block=tx_exp.size_in_block
            ),
        )
        added_ms = int(pre_snap.tx_views[tx_exp.tx_hash]["time_added_to_pool"], 16)

        wait_until(
            lambda: int(time.time() * 1000) > added_ms + 20,
            timeout=2.0,
            interval=0.005,
            desc="wall clock advance > 20ms past tx time_added_to_pool",
        )
        mine_empty_blocks(client, 1)

        env.asserter.assert_inv_pool_05_reject_boundary(
            tx_exp.tx_hash, expect_recorded=True, expect_type="Expiry"
        )
        post_snap = assert_pool_snapshot_consistent(client)
        for zero_field in (
            "pending",
            "proposed",
            "total_tx_size",
            "total_tx_cycles",
            "last_txs_updated_at",
        ):
            assert post_snap.pool_info[zero_field] == "0x0"
        assert not post_snap.raw_ids["pending"]
        assert not post_snap.raw_ids["proposed"]

    # TEST-MAP: GT-CFG-09
    @pytest.mark.l2_full
    @pytest.mark.atomic_ids("GT-CFG-09")
    def test_recent_reject_five_shard_shrink(
        self, full_pool_and_expiry_env: ConfigNodeSession
    ) -> None:
        """GT-CFG-09: `keep_rejected_tx_hashes_count=12` triggers 5-shard random shrink."""
        env = full_pool_and_expiry_env
        env.restart_with(
            TxPoolTomlParams(
                max_tx_pool_size=_SMALL_POOL_LIMIT,
                min_fee_rate=1_000,
                min_rbf_rate=1_500,
                keep_rejected_tx_hashes_count=_SHRINK_COUNT_LIMIT,
                keep_rejected_tx_hashes_days=0,
                recent_reject="shrink_recent_reject",
            )
        )
        client = env.client
        client.clear_tx_pool()
        utxo = env.next_utxo()

        # Phase 1: submit 12 probes (<= count_limit) into a fresh DB to span shards and
        # prove every initial rejection is genuinely recorded before shrink fires.
        rejected_hashes: List[str] = []
        for idx in range(_SHRINK_INITIAL_PROBES):
            tx_rej = _make_tx(env.dev_ctx, utxo, fee=100, data=f"0x{idx:04x}")
            err_resp = client.call_full(
                "send_transaction", [tx_rej.tx_dict, "passthrough"]
            )
            assert_jsonrpc_error(err_resp, -1104, "LowFeeRate")
            rejected_hashes.append(tx_rej.tx_hash)

        initial_statuses = [
            client.get_transaction(tx_h, "0x2", False)["tx_status"]["status"]
            for tx_h in rejected_hashes
        ]
        assert all(st == "rejected" for st in initial_statuses), (
            f"recent_reject DB did not record initial rejections before shrink: "
            f"{initial_statuses}"
        )

        # Phase 2: submit remaining rejections to trigger repeated 5-shard random shrink.
        for idx in range(_SHRINK_INITIAL_PROBES, _SHRINK_REJECT_COUNT):
            tx_rej = _make_tx(env.dev_ctx, utxo, fee=100, data=f"0x{idx:04x}")
            err_resp = client.call_full(
                "send_transaction", [tx_rej.tx_dict, "passthrough"]
            )
            assert_jsonrpc_error(err_resp, -1104, "LowFeeRate")
            rejected_hashes.append(tx_rej.tx_hash)

        statuses = [
            client.get_transaction(tx_h, "0x2", False)["tx_status"]["status"]
            for tx_h in rejected_hashes
        ]
        initial_evicted = statuses[:_SHRINK_INITIAL_PROBES].count("unknown")
        unknown_count = statuses.count("unknown")
        retained_count = statuses.count("rejected")
        assert initial_evicted >= 1, (
            f"Expected at least one confirmed-rejected initial seed tx to degrade to "
            f"'unknown' after 5-shard shrink, got initial={statuses[:_SHRINK_INITIAL_PROBES]}"
        )
        assert unknown_count >= 1
        assert retained_count >= 1, (
            f"Expected at least one retained 'rejected' entry after 5-shard shrink "
            f"(must not be all 'unknown'), got {statuses}"
        )
        assert retained_count < _SHRINK_REJECT_COUNT
        assert unknown_count + retained_count == _SHRINK_REJECT_COUNT


# ---------------------------------------------------------------------------
# Config Group D: recent_reject Empty-String Trap & Regular-File Degradation
# ---------------------------------------------------------------------------


class TestConfigGroupDRecentRejectDegradation:
    """`recent_reject = ""` adjust trap, regular-file degradation, sync cycles bypass."""

    # TEST-MAP: GT-CFG-10
    # TEST-MAP: STX-CFG-10
    @pytest.mark.l2_full
    @pytest.mark.atomic_ids("GT-CFG-10", "STX-CFG-10")
    def test_recent_reject_empty_string_trap_and_sync_cycles_bypass(
        self, recent_reject_degrade_env: ConfigNodeSession
    ) -> None:
        """FIND-11 `recent_reject=""` fallback & STX-CFG-10(a) sync cycles bypass."""
        env = recent_reject_degrade_env
        client = env.client

        # STX-CFG-10(a): max_tx_verify_cycles = 5_000 does NOT block sync send_transaction
        tx_sync_ok = _make_tx(env.dev_ctx, env.next_utxo(), fee=50_000)
        assert (
            client.send_transaction(tx_sync_ok.tx_dict, "passthrough")
            == tx_sync_ok.tx_hash
        )
        sync_view = assert_tx_schema(
            client.get_transaction(tx_sync_ok.tx_hash, "0x2", False)
        )
        assert sync_view["tx_status"]["status"] == "pending"
        assert int(sync_view["cycles"], 16) > 5_000
        assert_pool_snapshot_consistent(client)

        # FIND-11: recent_reject = "" is rewritten by TxPoolConfig::adjust to default path
        tx_empty_rej = _make_tx(env.dev_ctx, env.next_utxo(), fee=100)
        assert_jsonrpc_error(
            client.call_full("send_transaction", [tx_empty_rej.tx_dict, "passthrough"]),
            -1104,
            "LowFeeRate",
        )
        env.asserter.assert_inv_pool_05_reject_boundary(
            tx_empty_rej.tx_hash, expect_recorded=True, expect_type="LowFeeRate"
        )
        default_rr = Path(env.node.ckb_dir) / "data" / "tx_pool" / "recent_reject"
        assert default_rr.is_dir(), f"Default recent_reject dir missing: {default_rr}"

    # TEST-MAP: GT-CFG-10
    # TEST-MAP: STX-CFG-10
    @pytest.mark.l2_full
    @pytest.mark.atomic_ids("GT-CFG-10", "STX-CFG-10")
    def test_recent_reject_regular_file_degradation(
        self, recent_reject_degrade_env: ConfigNodeSession
    ) -> None:
        """GT-CFG-10(b) & STX-CFG-10(b): regular-file path degrades cleanly to `None`."""
        env = recent_reject_degrade_env
        client = env.client

        blocker_file = Path(env.node.ckb_dir) / "recent_reject_blocker_file.txt"
        blocker_file.write_text("regular file blocking RocksDB dir", encoding="utf-8")
        env.restart_with(
            TxPoolTomlParams(
                min_fee_rate=5_000,
                min_rbf_rate=8_000,
                max_tx_verify_cycles=5_000,
                keep_rejected_tx_hashes_days=0,
                recent_reject=str(blocker_file),
            )
        )

        # LowFeeRate (-1104) error code unchanged, but get_transaction returns "unknown"
        tx_deg_low = _make_tx(env.dev_ctx, env.next_utxo(), fee=100)
        assert_jsonrpc_error(
            client.call_full("send_transaction", [tx_deg_low.tx_dict, "passthrough"]),
            -1104,
            "LowFeeRate",
        )
        env.asserter.assert_inv_pool_05_reject_boundary(
            tx_deg_low.tx_hash, expect_recorded=False
        )

        # Resolve(Unknown) (-301) error code unchanged, get_transaction returns "unknown"
        fake_input = InputCell(
            tx_hash="0x" + "ab" * 32,
            index=0,
            capacity=_UTXO_CAPACITY,
            lock=dict(env.dev_ctx.account1_cell.lock),
        )
        tx_deg_resolve = _make_tx(env.dev_ctx, fake_input, fee=50_000)
        assert_jsonrpc_error(
            client.call_full(
                "send_transaction", [tx_deg_resolve.tx_dict, "passthrough"]
            ),
            -301,
            "Resolve",
        )
        env.asserter.assert_inv_pool_05_reject_boundary(
            tx_deg_resolve.tx_hash, expect_recorded=False
        )

        node_log = (Path(env.node.ckb_dir) / "node.log").read_text(
            encoding="utf-8", errors="ignore"
        )
        assert "Failed to open the recent reject database" in node_log
        assert_pool_snapshot_consistent(client)
