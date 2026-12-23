"""Shared lightweight golden fixtures for Domain 2 (TxPool) v2 tests.

All fixtures build on `framework.light_fixture.light_dev_node`, bind pytest's
`request` fixture for automatic failure log archiving (`report/light_dev_failures/`),
use deadline polling (`wait_until`) with zero bare `time.sleep`, and guarantee
zero-leak child process cleanup.
"""

from contextlib import ExitStack
from typing import Any, Callable, Dict, Iterator, Optional, Tuple

import pytest

from framework.helper.tx_pool_builder import (
    DevGenesisContext,
    discover_dev_context,
    wait_until,
)
from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    LightNodeOptions,
    light_dev_node,
)
from framework.test_node import CkbNode
from framework.tx_pool_asserter import TxPoolAsserter


def _connect_and_sync_pair(
    source_node: CkbNode,
    target_node: CkbNode,
    wait_indexer: bool = True,
    timeout: float = 20.0,
) -> None:
    """Connect `target_node` to `source_node` and wait until chain/pool tips match."""
    src_client = source_node.getClient()
    dst_client = target_node.getClient()
    target_height = src_client.get_tip_block_number()
    target_hash = src_client.get_tip_header()["hash"]

    peer_id = source_node.get_peer_id()
    peer_addr = source_node.get_peer_address()
    dst_client.add_node(peer_id, peer_addr)

    def _is_synced() -> bool:
        if dst_client.get_tip_block_number() != target_height:
            return False
        if dst_client.get_tip_header()["hash"] != target_hash:
            return False
        pool_info = dst_client.tx_pool_info()
        if (
            int(pool_info["tip_number"], 16) != target_height
            or pool_info["tip_hash"] != target_hash
        ):
            return False
        if wait_indexer:
            idx_tip = dst_client.get_indexer_tip()
            if idx_tip is None or int(idx_tip["block_number"], 16) < target_height:
                return False
        return True

    wait_until(
        _is_synced,
        timeout=timeout,
        interval=0.1,
        desc=f"peer sync to height {target_height}",
    )


@pytest.fixture(name="pool_node_factory")
def fixture_pool_node_factory(
    request: pytest.FixtureRequest,
) -> Iterator[Callable[..., CkbNode]]:
    """Factory fixture spawning custom-configured isolated dev nodes with auto cleanup."""
    with ExitStack() as stack:

        def _make_node(
            name: str = "pool_custom",
            premine_blocks: int = DEFAULT_PREMINE_BLOCKS,
            ckb_config_overrides: Optional[Dict[str, Any]] = None,
            wait_indexer: bool = True,
        ) -> CkbNode:
            options = LightNodeOptions(
                name=name,
                premine_blocks=premine_blocks,
                ckb_config_overrides=ckb_config_overrides,
                wait_indexer=wait_indexer,
            )
            return stack.enter_context(
                light_dev_node(
                    options=options,
                    keep_logs_on_error=True,
                    request=request,
                )
            )

        yield _make_node


@pytest.fixture(scope="module", name="pool_single_node")
def fixture_pool_single_node(request: pytest.FixtureRequest) -> Iterator[CkbNode]:
    """Module-scoped single dev node pre-mined to 15 blocks with default config."""
    options = LightNodeOptions(
        name="pool_v2_single",
        premine_blocks=DEFAULT_PREMINE_BLOCKS,
        wait_indexer=True,
    )
    with light_dev_node(
        options=options,
        keep_logs_on_error=True,
        request=request,
    ) as node:
        yield node


@pytest.fixture(scope="module", name="pool_node_pair")
def fixture_pool_node_pair(
    request: pytest.FixtureRequest,
) -> Iterator[Tuple[CkbNode, CkbNode]]:
    """Module-scoped pair of connected dev nodes synced to 15 blocks."""
    with ExitStack() as stack:
        node_a = stack.enter_context(
            light_dev_node(
                options=LightNodeOptions(
                    name="pool_v2_pair_a",
                    premine_blocks=DEFAULT_PREMINE_BLOCKS,
                    wait_indexer=True,
                ),
                keep_logs_on_error=True,
                request=request,
            )
        )
        node_b = stack.enter_context(
            light_dev_node(
                options=LightNodeOptions(
                    name="pool_v2_pair_b",
                    premine_blocks=0,
                    wait_indexer=True,
                ),
                keep_logs_on_error=True,
                request=request,
            )
        )
        _connect_and_sync_pair(node_a, node_b, wait_indexer=True)
        yield (node_a, node_b)


@pytest.fixture(scope="module", name="pool_dev_context")
def fixture_pool_dev_context(pool_single_node: CkbNode) -> DevGenesisContext:
    """Discovered dev-chain genesis deps and pre-funded cells for `pool_single_node`."""
    return discover_dev_context(pool_single_node.getClient())


@pytest.fixture(scope="module", name="pool_asserter")
def fixture_pool_asserter(pool_single_node: CkbNode) -> TxPoolAsserter:
    """Domain 2 multi-view reconciler bound to `pool_single_node`."""
    return TxPoolAsserter(pool_single_node.getClient())
