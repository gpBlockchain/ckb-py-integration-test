"""Regression tests for https://github.com/nervosnetwork/ckb/pull/5166.

PR 5166 fixes two bugs in rich-indexer's `get_binary_upper_boundary()`:

1. Leading-zero bug: When `script.args` starts with 0x00, `BigUint::to_bytes_be()`
   strips the leading zero, producing an incorrectly large upper bound in
   lexicographic (bytea) comparison. The `args >= $prefix AND args < $upper`
   range ends up matching far more rows than intended.

2. All-0xFF overflow: When args is all 0xFF, `BigUint + 1` becomes
   `[0x01, 0x00, ...]`, which is lexicographically smaller than `[0xFF, ...]`,
   causing the range query to match nothing.

Decoupled onto a single 15-block lightweight `rich_indexer` node with pure-Python
transaction construction (replacing 2-node 1,100-block `get_cluster_indexer` and
`ckb-cli`).
"""

from typing import Iterator, List

import pytest

from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.indexer_builder import (
    DEFAULT_TX_FEE,
    deploy_always_success,
    make_script,
)
from framework.helper.tx_pool_builder import (
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_transfer_tx,
    discover_dev_context,
    mine_tx_to_state,
)
from framework.light_fixture import DEFAULT_PREMINE_BLOCKS
from framework.test_node import CkbNode
from test_cases.indexer_v2.conftest import (
    IndexerNodeSpec,
    indexer_light_node,
    wait_for_indexer_tip,
)


@pytest.fixture(scope="module", name="rich_prefix_node")
def fixture_rich_prefix_node(
    request: pytest.FixtureRequest,
) -> Iterator[CkbNode]:
    """Single lightweight SQLite RichIndexer node pre-mined to 15 blocks."""
    spec = IndexerNodeSpec(
        backend="rich_indexer",
        name="rpc_rich_prefix_boundary",
        premine_blocks=DEFAULT_PREMINE_BLOCKS,
    )
    with indexer_light_node(
        spec=spec, keep_logs_on_error=True, request=request
    ) as node:
        yield node


def _seed_boundary_args_cells(rich_prefix_node: CkbNode) -> str:
    """Deploy `always_success` and seed leading-zero / all-0xFF boundary type-arg cells."""
    client = rich_prefix_node.getClient()
    ctx = discover_dev_context(client)
    contract = deploy_always_success(
        client, ctx.account1_cell, ctx, private_key=ACCOUNT_PRIVATE_1
    )
    codehash = contract.type_hash

    # args grouped so each group shares a common prefix we'll later query by:
    # - "0x00aabb" / "0x00aacc": two real matches for prefix "0x00aa"
    # - "0x01aabb": poison cell (over-matched before PR 5166)
    # - "0xffff" / "0xffffcc": two real matches for prefix "0xffff"
    #   (empty before PR 5166 due to all-0xFF upper-bound overflow)
    # - "0xabcd": unrelated control cell
    args_list = [
        "0x00aabb",
        "0x00aacc",
        "0x01aabb",
        "0xffff",
        "0xffffcc",
        "0xabcd",
    ]
    cell_cap = 200 * SHANNON_PER_CKB
    outputs = [
        OutputSpec(
            cell_cap,
            dict(ctx.account1_cell.lock),
            make_script(codehash, "type", arg),
            "0x",
        )
        for arg in args_list
    ]
    change_cap = (
        contract.change_cell.capacity - cell_cap * len(outputs) - DEFAULT_TX_FEE
    )
    outputs.append(OutputSpec(change_cap, dict(ctx.account1_cell.lock)))
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[contract.change_cell],
            fee=DEFAULT_TX_FEE,
            outputs=outputs,
            cell_deps=[ctx.secp256k1_dep_group, contract.cell_dep],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx_hash = client.send_transaction(tx_dict, "passthrough")
    mine_tx_to_state(client, tx_hash, "committed")
    tip_header = client.get_tip_header()
    wait_for_indexer_tip(client, int(tip_header["number"], 16), tip_header["hash"])
    return codehash


class TestRichIndexerPrefixBoundary:  # pylint: disable=too-few-public-methods
    """Regression checks for RichIndexer prefix upper-boundary handling (PR #5166)."""

    def test_prefix_upper_boundary(self, rich_prefix_node: CkbNode) -> None:
        client = rich_prefix_node.getClient()
        codehash = _seed_boundary_args_cells(rich_prefix_node)

        def query_prefix(prefix: str) -> List[str]:
            ret = client.get_cells(
                {
                    "script": {
                        "code_hash": codehash,
                        "hash_type": "type",
                        "args": prefix,
                    },
                    "script_type": "type",
                    "script_search_mode": "prefix",
                },
                "asc",
                "0xff",
                None,
            )
            return sorted(obj["output"]["type"]["args"] for obj in ret["objects"])

        # Case 1: leading-zero prefix
        got_00aa = query_prefix("0x00aa")
        assert got_00aa == ["0x00aabb", "0x00aacc"], (
            f"leading-zero prefix over/under-match. "
            f"expected=['0x00aabb', '0x00aacc'] got={got_00aa}"
        )
        got_01 = query_prefix("0x01")
        assert got_01 == [
            "0x01aabb"
        ], f"0x01 prefix: expected ['0x01aabb'] got={got_01}"

        # Case 2: all-0xFF prefix (overflow)
        got_ffff = query_prefix("0xffff")
        assert got_ffff == ["0xffff", "0xffffcc"], (
            f"all-0xFF prefix returned wrong set. "
            f"expected=['0xffff', '0xffffcc'] got={got_ffff}"
        )

        # Sanity: exact-mode queries still work for edge cases
        def query_exact(arg: str) -> List[str]:
            ret = client.get_cells(
                {
                    "script": {
                        "code_hash": codehash,
                        "hash_type": "type",
                        "args": arg,
                    },
                    "script_type": "type",
                    "script_search_mode": "exact",
                },
                "asc",
                "0xff",
                None,
            )
            return [obj["output"]["type"]["args"] for obj in ret["objects"]]

        assert query_exact("0x00aabb") == ["0x00aabb"]
        assert query_exact("0xffff") == ["0xffff"]
