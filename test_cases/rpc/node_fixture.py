"""Legacy multi-node 1,100-block RPC fixtures.

Domain 2 (TxPool) legacy RPC suites (`test_get_transaction.py`,
`test_tx_pool_info.py`, `test_get_pool_tx_detail_info.py`) have been decoupled
onto `framework.light_fixture.light_dev_node` (1 node, 15 blocks).

Domain 3 (Indexer / RichIndexer) legacy RPC suites (`test_get_cells.py`,
`test_get_cells_capacity.py`, `test_get_transactions.py`,
`test_rich_indexer_prefix_boundary.py`) have been decoupled onto lightweight
15-block `indexer_light_node` fixtures, and the unreferenced
`get_cluster_indexer` dead fixture has been removed.

`get_cluster` is preserved intact for remaining Domain 1 legacy RPC suites
(`test_generate_epochs.py`, `test_get_consensus.py`,
`test_get_deployments_info.py`) until `1.B.7` decouples them.
"""

import pytest

from framework.helper.miner import make_tip_height_number
from framework.helper.node import wait_cluster_height
from framework.test_cluster import Cluster
from framework.test_node import CkbNode, CkbNodeConfigPath


@pytest.fixture(scope="module")
def get_cluster():
    nodes = [
        CkbNode.init_dev_by_port(
            CkbNodeConfigPath.CURRENT_TEST,
            f"cluster/hardfork/node{i}",
            8114 + i,
            8225 + i,
        )
        for i in range(1, 5)
    ]

    cluster = Cluster(nodes)
    cluster.prepare_all_nodes()
    cluster.start_all_nodes()
    cluster.connected_all_nodes()
    # cluster.ckb_nodes[0].start_miner()
    make_tip_height_number(cluster.ckb_nodes[0], 1100)
    wait_cluster_height(cluster, 1100, 100)

    yield cluster
    print("\nTeardown TestClass1")
    cluster.stop_all_nodes()
    cluster.clean_all_nodes()
