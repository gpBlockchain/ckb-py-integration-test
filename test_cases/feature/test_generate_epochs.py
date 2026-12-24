"""Feature `generate_epochs` dual-node sync test decoupled onto `light_dev_node`."""

from contextlib import ExitStack
from typing import Any, Dict, Iterator, Optional, Tuple

import pytest

from framework.helper.chain_builder import connect_nodes, wait_until
from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    LightNodeOptions,
    light_dev_node,
)
from framework.test_node import CkbNode
from framework.tx_pool_asserter import assert_wire_hex_uint
from framework.util import get_project_root, read_toml_file

EpochSyncEnv = Tuple[CkbNode, CkbNode, Dict[str, Any]]


@pytest.fixture(scope="module", name="epoch_sync_env")
def fixture_epoch_sync_env(request: pytest.FixtureRequest) -> Iterator[EpochSyncEnv]:
    """Two connected lightweight dev nodes (replaces hardcoded 100-block cluster)."""
    with ExitStack() as stack:
        node_a = stack.enter_context(
            light_dev_node(
                options=LightNodeOptions(
                    name="feature_generate_epochs_a",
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
                    name="feature_generate_epochs_b",
                    premine_blocks=0,
                    wait_indexer=False,
                ),
                keep_logs_on_error=True,
                request=request,
            )
        )
        connect_nodes(node_a, node_b, wait_sync=True, timeout=30.0)
        spec_dict = read_toml_file(
            f"{get_project_root()}/{node_a.ckb_config_path.ckb_spec_path}"
        )
        yield (node_a, node_b, spec_dict)


class TestGenerateEpochs:
    """Feature check for `generate_epochs("0x2")` encoding and peer synchronization."""

    def test_01_generate_epochs_0x2(self, epoch_sync_env: EpochSyncEnv) -> None:
        """Verify `generate_epochs("0x2")` advances 2 epochs and syncs same tip hash to peer."""
        node_a, node_b, spec_dict = epoch_sync_env
        client_a = node_a.getClient()
        client_b = node_b.getClient()

        tip_number = client_a.get_tip_block_number()
        pre_epoch = client_a.get_current_epoch()
        pre_epoch_num = assert_wire_hex_uint(pre_epoch["number"], "pre_epoch.number")

        result = client_a.generate_epochs("0x2")
        result_packed = assert_wire_hex_uint(result, "generate_epochs.result")
        epoch_info = parse_hex_string(result)
        assert epoch_info is not None
        assert epoch_info.number() == 2
        assert 0 <= epoch_info.index() < epoch_info.length()
        assert (
            epoch_info.length()
            == spec_dict.get("params", {}).get("epoch_duration_target") // 8
        )

        current_tip_number = client_a.get_tip_block_number()
        tip_header_a = client_a.get_tip_header()
        epoch = client_a.get_current_epoch()
        cur_epoch_num = assert_wire_hex_uint(epoch["number"], "epoch.number")
        assert tip_number < current_tip_number
        assert pre_epoch_num + 2 == cur_epoch_num
        assert result_packed == assert_wire_hex_uint(
            tip_header_a["epoch"], "tip_a.epoch"
        )

        wait_until(
            lambda: (
                client_b.get_tip_block_number() == current_tip_number
                and client_b.get_tip_header()["hash"] == tip_header_a["hash"]
            ),
            timeout=60.0,
            interval=0.1,
            desc=(
                f"peer node sync to height {current_tip_number} "
                f"and hash {tip_header_a['hash']}"
            ),
        )


class EpochNumberWithFraction:
    """Bitfield unpacker for packed CKB EpochNumberWithFraction."""

    def __init__(self, value: int) -> None:
        self.value = value

    def number(self) -> int:
        """Return the 24-bit epoch number."""
        return (self.value >> 0) & ((1 << 24) - 1)

    def index(self) -> int:
        """Return the 16-bit block index within the epoch."""
        return (self.value >> 24) & ((1 << 16) - 1)

    def length(self) -> int:
        """Return the 16-bit epoch length."""
        return (self.value >> 40) & ((1 << 16) - 1)


def parse_hex_string(hex_string: str) -> Optional[EpochNumberWithFraction]:
    """Parse a `0x`-prefixed EpochNumberWithFraction hex string."""
    trimmed = hex_string[2:]
    if len(trimmed) < 12:
        return None
    return EpochNumberWithFraction(int(trimmed, 16))
