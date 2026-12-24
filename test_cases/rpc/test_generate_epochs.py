"""Legacy `generate_epochs` smoke test decoupled onto `light_dev_node`."""

from typing import Iterator

import pytest

from framework.helper.chain_builder import unpack_epoch_number_with_fraction
from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    LightNodeOptions,
    light_dev_node,
)
from framework.test_node import CkbNode
from framework.tx_pool_asserter import assert_wire_hex_uint


@pytest.fixture(scope="module", name="generate_epochs_node")
def fixture_generate_epochs_node(request: pytest.FixtureRequest) -> Iterator[CkbNode]:
    """Single lightweight dev node (replaces 4-node 1,100-block `node_fixture`)."""
    options = LightNodeOptions(
        name="rpc_generate_epochs",
        premine_blocks=DEFAULT_PREMINE_BLOCKS,
        wait_indexer=False,
    )
    with light_dev_node(
        options=options, keep_logs_on_error=True, request=request
    ) as node:
        yield node


class TestGenerateEpochs:
    """Legacy `generate_epochs` regression check migrated off heavy `node_fixture`."""

    def test_generate_epochs(self, generate_epochs_node: CkbNode) -> None:
        """Verify `generate_epochs("0x2")` advances tip and increments epoch by 2."""
        client = generate_epochs_node.getClient()
        tip_number = client.get_tip_block_number()
        pre_epoch = client.get_current_epoch()
        pre_epoch_num = assert_wire_hex_uint(pre_epoch["number"], "pre_epoch.number")

        result = client.generate_epochs("0x2")
        result_packed = assert_wire_hex_uint(result, "generate_epochs.result")
        current_tip_number = client.get_tip_block_number()
        tip_header = client.get_tip_header()
        epoch = client.get_current_epoch()
        cur_epoch_num = assert_wire_hex_uint(epoch["number"], "epoch.number")
        tip_epoch_packed = assert_wire_hex_uint(tip_header["epoch"], "tip.epoch")
        res_num, res_idx, res_len = unpack_epoch_number_with_fraction(result_packed)

        assert tip_number < current_tip_number
        assert pre_epoch_num + 2 == cur_epoch_num
        assert result_packed == tip_epoch_packed
        assert res_num == cur_epoch_num
        assert 0 <= res_idx < res_len
