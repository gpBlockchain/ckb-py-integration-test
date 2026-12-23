"""Legacy `indexer_v2.request_limit` smoke test slimmed onto lightweight `indexer_light_node`."""

import re
from typing import Iterator

import pytest

from framework.light_fixture import assert_jsonrpc_error, assert_jsonrpc_result
from framework.test_node import CkbNode
from test_cases.indexer_v2.conftest import IndexerNodeSpec, indexer_light_node

# Dev genesis carries 2 secp256k1 cells and cellbase rewards begin at block #12,
# so 20 blocks yield 11 live secp256k1 cells (enough to verify `limit = 10`
# without pre-mining 100 blocks).
_REQUEST_LIMIT_PREMINE_BLOCKS = 20
_LIMIT_10_MSG_RE = re.compile(r"\bless than 10\b")

_SECP256K1_SEARCH_KEY = {
    "script": {
        "code_hash": (
            "0x9bd7e06f3ecf4be0f2fcd2188b23f1b9fcc88e5d4b65a8637b17723bbda3cce8"
        ),
        "hash_type": "type",
        "args": "0x",
    },
    "script_type": "lock",
    "script_search_mode": "prefix",
}


@pytest.fixture(scope="module", name="request_limit_node")
def fixture_request_limit_node(
    request: pytest.FixtureRequest,
) -> Iterator[CkbNode]:
    """Single lightweight Indexer node (20 blocks) configured with `request_limit = 10`."""
    spec = IndexerNodeSpec(
        backend="indexer",
        name="cfg_request_limit",
        premine_blocks=_REQUEST_LIMIT_PREMINE_BLOCKS,
        request_limit=10,
    )
    with indexer_light_node(
        spec=spec, keep_logs_on_error=True, request=request
    ) as node:
        yield node


class TestRequestLimit:  # pylint: disable=too-few-public-methods
    """Smoke check for `indexer_v2.request_limit = 10` boundary enforcement."""

    def test_request_limit(self, request_limit_node: CkbNode) -> None:
        """
        1. Configure `indexer_v2.request_limit = 10` in ckb.toml
        2. `get_cells(limit="0xb")` & `limit="0xff"` => `-1200` with `\\bless than 10\\b`
        3. `get_cells(limit="0xa")` => succeeds with 10 objects (`<= 10`)
        """
        client = request_limit_node.getClient()

        for rejected_limit in ("0xb", "0xff"):
            resp = client.call_full(
                "get_cells", [_SECP256K1_SEARCH_KEY, "asc", rejected_limit, None]
            )
            error = assert_jsonrpc_error(resp, -1200)
            message = str(error.get("message", ""))
            assert _LIMIT_10_MSG_RE.search(message), (
                f"Expected exact limit-10 message matching {_LIMIT_10_MSG_RE.pattern!r} "
                f"for limit={rejected_limit}, got: {error!r}"
            )

        ok_resp = client.call_full(
            "get_cells", [_SECP256K1_SEARCH_KEY, "asc", "0xa", None]
        )
        cells = assert_jsonrpc_result(ok_resp)
        assert len(cells["objects"]) == 10
