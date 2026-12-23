"""Shared lightweight golden fixtures for Domain 1 (CHAIN) v2 tests.

Provides three core fixtures built on `framework.light_fixture.light_dev_node`:
1. `chain_golden_node` (+ `chain_golden_state`, `chain_asserter`): module-scoped
   warm 15+ block dev node pre-seeded with real committed transfer & NervosDAO
   deposit transactions and reusable wallet cells.
2. `chain_dual_nodes`: isolated dual-node factory with automatic peer sync,
   custom config/spec support, and guaranteed zero-leak teardown.
3. `chain_custom_node_factory`: isolated single-node factory supporting custom
   `ckb.toml` overrides, custom `dev.toml` spec overrides, and `dev`/`mainnet`/
   `testnet` chain specs for config matrices and Panic/Freezer isolation.
"""

from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
import shutil
from typing import Any, Callable, Dict, Iterator, Optional, Tuple
import uuid

import pytest

from framework.chain_asserter import ChainAsserter
from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.chain_builder import (
    DaoGenesisContext,
    DevGenesisContext,
    InputCell,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_dao_deposit_tx,
    build_transfer_tx,
    calc_tx_hash,
    connect_nodes,
    discover_dao_context,
    make_output_cell_input,
    mine_tx_to_state,
    wait_until,
    write_custom_chain_spec,
)
from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    LightNodeOptions,
    light_dev_node,
)
from framework.test_node import CkbNode, CkbNodeConfigPath
from framework.util import get_project_root


@dataclass(frozen=True)
class ChainGoldenState:  # pylint: disable=too-many-instance-attributes
    """Pre-seeded transactions, blocks, and wallet cells on `chain_golden_node`."""

    dev_ctx: DevGenesisContext
    dao_ctx: DaoGenesisContext
    wallet_cells: Tuple[InputCell, ...]
    transfer_tx_hash: str
    transfer_block_hash: str
    transfer_block_number: int
    dao_deposit_tx_hash: str
    dao_deposit_block_hash: str
    dao_deposit_block_number: int
    dao_deposit_cell: InputCell


@dataclass(frozen=True)
class CustomNodeSpec:  # pylint: disable=too-many-instance-attributes
    """Configuration bundle for `chain_custom_node_factory` & `chain_dual_nodes`."""

    name: str = "chain_custom"
    premine_blocks: int = DEFAULT_PREMINE_BLOCKS
    ckb_config_overrides: Optional[Dict[str, Any]] = None
    spec_overrides: Optional[Dict[str, Any]] = None
    chain_spec: str = "dev"
    wait_indexer: bool = True
    ready_timeout: float = 25.0


def _resolve_chain_config_path(
    stack: ExitStack,
    chain_spec: str,
    spec_overrides: Optional[Dict[str, Any]],
) -> CkbNodeConfigPath:
    if chain_spec == "mainnet":
        base = CkbNodeConfigPath.CURRENT_MAIN
    elif chain_spec == "testnet":
        base = CkbNodeConfigPath.TESTNET
    elif chain_spec == "dev":
        base = CkbNodeConfigPath.CURRENT_TEST
    else:
        raise ValueError(f"Unsupported chain_spec: {chain_spec!r}")

    if not spec_overrides:
        return base
    if chain_spec != "dev":
        raise ValueError("spec_overrides is only supported for chain_spec='dev'")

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


def _wait_block_filter_tip(client: Any, timeout: float = 15.0) -> None:
    """Poll `get_block_filter(tip)` until the background filter service catches up."""

    def _ready() -> bool:
        tip_hash = client.get_tip_header()["hash"]
        return client.get_block_filter(tip_hash) is not None

    wait_until(_ready, timeout=timeout, interval=0.05, desc="block filter tip catchup")


def _seed_split_transfer(
    client: Any, dev_ctx: DevGenesisContext
) -> Tuple[str, Dict[str, Any], Tuple[InputCell, ...]]:
    lock = dev_ctx.account1_cell.lock
    split_count = 8
    chunk_cap = 1_000_000 * SHANNON_PER_CKB
    transfer_fee = 10_000
    change_cap = dev_ctx.account1_cell.capacity - split_count * chunk_cap - transfer_fee
    outputs = [OutputSpec(chunk_cap, lock) for _ in range(split_count)]
    outputs.append(OutputSpec(change_cap, lock))
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dev_ctx.account1_cell],
            fee=transfer_fee,
            outputs=outputs,
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    transfer_hash = client.send_transaction(split_tx, "passthrough")
    assert transfer_hash == calc_tx_hash(split_tx)
    transfer_resp = mine_tx_to_state(client, transfer_hash, "committed")
    cells = tuple(make_output_cell_input(split_tx, idx) for idx in range(split_count))
    return transfer_hash, transfer_resp, cells


def _seed_golden_node(node: CkbNode) -> ChainGoldenState:
    """Seed `chain_golden_node` with a real transfer tx and a real DAO deposit tx."""
    client = node.getClient()
    dao_ctx = discover_dao_context(client)
    transfer_hash, transfer_resp, wallet_cells = _seed_split_transfer(
        client, dao_ctx.dev_ctx
    )
    dao_deposit_tx = build_dao_deposit_tx(
        dao_ctx=dao_ctx,
        source_cell=wallet_cells[0],
        deposit_capacity=500_000 * SHANNON_PER_CKB,
        fee=5_000,
        private_key=ACCOUNT_PRIVATE_1,
    )
    dao_tx_hash = client.send_transaction(dao_deposit_tx, "passthrough")
    assert dao_tx_hash == calc_tx_hash(dao_deposit_tx)
    dao_resp = mine_tx_to_state(client, dao_tx_hash, "committed")
    _wait_block_filter_tip(client)
    return ChainGoldenState(
        dev_ctx=dao_ctx.dev_ctx,
        dao_ctx=dao_ctx,
        wallet_cells=wallet_cells[1:],
        transfer_tx_hash=transfer_hash,
        transfer_block_hash=transfer_resp["tx_status"]["block_hash"],
        transfer_block_number=int(transfer_resp["tx_status"]["block_number"], 16),
        dao_deposit_tx_hash=dao_tx_hash,
        dao_deposit_block_hash=dao_resp["tx_status"]["block_hash"],
        dao_deposit_block_number=int(dao_resp["tx_status"]["block_number"], 16),
        dao_deposit_cell=make_output_cell_input(dao_deposit_tx, 0),
    )


@pytest.fixture(scope="module", name="_chain_golden_bundle")
def fixture_chain_golden_bundle(
    request: pytest.FixtureRequest,
) -> Iterator[Tuple[CkbNode, ChainGoldenState]]:
    """Module-scoped warm 15+ block node paired with its pre-seeded chain state."""
    options = LightNodeOptions(
        name="chain_v2_golden",
        premine_blocks=DEFAULT_PREMINE_BLOCKS,
        wait_indexer=True,
    )
    with light_dev_node(
        options=options,
        keep_logs_on_error=True,
        request=request,
    ) as node:
        state = _seed_golden_node(node)
        yield node, state


@pytest.fixture(scope="module", name="chain_golden_node")
def fixture_chain_golden_node(
    _chain_golden_bundle: Tuple[CkbNode, ChainGoldenState],
) -> CkbNode:
    """Module-scoped warm 15+ block dev node with committed transfer & DAO txs."""
    return _chain_golden_bundle[0]


@pytest.fixture(scope="module", name="chain_golden_state")
def fixture_chain_golden_state(
    _chain_golden_bundle: Tuple[CkbNode, ChainGoldenState],
) -> ChainGoldenState:
    """Pre-seeded wallet cells, transfer tx, and DAO deposit metadata."""
    return _chain_golden_bundle[1]


@pytest.fixture(scope="module", name="chain_asserter")
def fixture_chain_asserter(chain_golden_node: CkbNode) -> ChainAsserter:
    """Domain 1 multi-view reconciler bound to `chain_golden_node`."""
    return ChainAsserter(chain_golden_node.getClient())


@pytest.fixture(name="chain_custom_node_factory")
def fixture_chain_custom_node_factory(
    request: pytest.FixtureRequest,
) -> Iterator[Callable[..., CkbNode]]:
    """Isolated single-node factory supporting custom ckb.toml / dev.toml / 3 specs."""
    with ExitStack() as stack:

        def _make_node(
            spec: Optional[CustomNodeSpec] = None,
            **kwargs: Any,
        ) -> CkbNode:
            cfg = spec or CustomNodeSpec(**kwargs)
            config_path = _resolve_chain_config_path(
                stack, cfg.chain_spec, cfg.spec_overrides
            )
            options = LightNodeOptions(
                name=cfg.name,
                premine_blocks=cfg.premine_blocks,
                ckb_config_overrides=cfg.ckb_config_overrides,
                wait_indexer=cfg.wait_indexer,
                ready_timeout=cfg.ready_timeout,
                config_path=config_path,
            )
            return stack.enter_context(
                light_dev_node(
                    options=options,
                    keep_logs_on_error=True,
                    request=request,
                )
            )

        yield _make_node


@pytest.fixture(name="chain_dual_nodes")
def fixture_chain_dual_nodes(
    request: pytest.FixtureRequest,
) -> Iterator[Callable[..., Tuple[CkbNode, CkbNode]]]:
    """Isolated dual-node factory with automatic connection/sync and clean teardown."""
    with ExitStack() as stack:

        def _make_pair(
            spec: Optional[CustomNodeSpec] = None,
            connect: bool = True,
            **kwargs: Any,
        ) -> Tuple[CkbNode, CkbNode]:
            cfg = spec or CustomNodeSpec(**kwargs)
            config_path = _resolve_chain_config_path(
                stack, cfg.chain_spec, cfg.spec_overrides
            )
            node_a = stack.enter_context(
                light_dev_node(
                    options=LightNodeOptions(
                        name=f"{cfg.name}_a",
                        premine_blocks=cfg.premine_blocks,
                        ckb_config_overrides=cfg.ckb_config_overrides,
                        wait_indexer=cfg.wait_indexer,
                        ready_timeout=cfg.ready_timeout,
                        config_path=config_path,
                    ),
                    keep_logs_on_error=True,
                    request=request,
                )
            )
            node_b = stack.enter_context(
                light_dev_node(
                    options=LightNodeOptions(
                        name=f"{cfg.name}_b",
                        premine_blocks=0,
                        ckb_config_overrides=cfg.ckb_config_overrides,
                        wait_indexer=cfg.wait_indexer,
                        ready_timeout=cfg.ready_timeout,
                        config_path=config_path,
                    ),
                    keep_logs_on_error=True,
                    request=request,
                )
            )
            if connect:
                connect_nodes(node_a, node_b, wait_sync=True, timeout=cfg.ready_timeout)
            return node_a, node_b

        yield _make_pair
