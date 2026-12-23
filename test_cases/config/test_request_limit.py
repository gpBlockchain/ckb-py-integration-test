"""Legacy `indexer_v2.request_limit` smoke test slimmed onto lightweight `indexer_light_node`."""

from typing import Iterator

import pytest

from framework.test_node import CkbNode
from test_cases.indexer_v2.conftest import IndexerNodeSpec, indexer_light_node

# Dev genesis carries 2 secp256k1 cells and cellbase rewards begin at block #12,
# so 20 blocks yield 11 live secp256k1 cells (enough to verify `limit = 10`
# without pre-mining 100 blocks).
_REQUEST_LIMIT_PREMINE_BLOCKS = 20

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
        2. `get_cells(limit="0xff")` => `Invalid params limit must be less than 10`
        3. `get_cells(limit="0xa")` => `len(objects) == 10`
        """
        client = request_limit_node.getClient()

        with pytest.raises(Exception) as exc_info:
            client.get_cells(_SECP256K1_SEARCH_KEY, "asc", "0xff", None)
        expected_error_message = "Invalid params limit must be less than 10"
        assert expected_error_message in exc_info.value.args[0], (
            f"Expected substring '{expected_error_message}' not found in "
            f"actual string '{exc_info.value.args[0]}'"
        )

        cells = client.get_cells(_SECP256K1_SEARCH_KEY, "asc", "0xa", None)
        assert len(cells["objects"]) == 10
