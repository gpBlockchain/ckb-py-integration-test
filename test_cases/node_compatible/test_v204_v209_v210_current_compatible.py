"""Cross-version compatibility tests across CKB v0.204.0, v0.209.0, v0.210.0, and current."""

from concurrent.futures import ThreadPoolExecutor
from itertools import combinations
from pathlib import Path
import shutil
import time

from parameterized import parameterized
import toml

from framework.basic import CkbTest
from framework.rpc import RPCClient
from framework.test_node import CkbNodeConfigPath
from framework.util import get_project_root

SYNC_ID = 100
RELAY_ID = 101
ALERT_ID = 110
WAIT_SECONDS = 30
ACCOUNT_1_LOCK_ARGS = "0xc8328aabcd9b9e8e64fbc566c4385c3bdeb219d7"
OLD_VERSIONS = ("0.204.0", "0.209.0", "0.210.0")
VERSION_CONFIGS = {
    "0.204.0": CkbNodeConfigPath.v204,
    "0.209.0": CkbNodeConfigPath.v209,
    "0.210.0": CkbNodeConfigPath.v210,
    "current": CkbNodeConfigPath.CURRENT_TEST,
}


class TestV204V209V210CurrentCompatible(CkbTest):
    """Compatibility suite across CKB v0.204.0, v0.209.0, v0.210.0, and current."""

    def setup_method(self, method):
        super().setup_method(method)
        self.case_name = method.__name__
        self.nodes = []

    def teardown_method(self, method):
        for node in reversed(self.nodes):
            node.stop()
        try:
            super().teardown_method(method)
        finally:
            for node in reversed(self.nodes):
                node.clean()

    def test_default_config_four_version_mesh_sync_and_tx_relay(self):
        """
        1. Start v0.204.0, v0.209.0, v0.210.0, and current nodes with default configs.
        2. Form a full mesh and verify Sync(100) and RelayV3(101) negotiation.
        3. Verify bidirectional block sync across all four versions.
        4. Relay and commit transactions across 0.204.0, 0.209.0, 0.210.0, and current.
        """
        v204 = self._create_node("0.204.0")
        v209 = self._create_node("0.209.0")
        v210 = self._create_node("0.210.0")
        current = self._create_node("current")
        nodes = [v204, v209, v210, current]
        self._prime_nodes(nodes)

        for peer_a, peer_b in combinations(nodes, 2):
            self._connect_and_verify(peer_a, peer_b)

        for miner in nodes:
            others = [node for node in nodes if node is not miner]
            self._advance_and_sync(miner, others)

        outpoint = self._genesis_account1_outpoint(v204)
        outpoint = self._relay_and_commit_tx(v204, current, [v209, v210], outpoint)
        outpoint = self._relay_and_commit_tx(v209, current, [v204, v210], outpoint)
        outpoint = self._relay_and_commit_tx(v210, current, [v204, v209], outpoint)
        self._relay_and_commit_tx(current, v204, [v209, v210], outpoint)
        self.did_pass = True

    def test_current_outbound_to_older_versions_protocols_and_sync(self):
        """
        1. Start current, v0.204.0, v0.209.0, and v0.210.0 nodes.
        2. Dial v0.204.0, v0.209.0, and v0.210.0 outbound from current.
        3. Verify Sync/RelayV3 negotiation, block sync, and tx relay.
        """
        v204 = self._create_node("0.204.0")
        v209 = self._create_node("0.209.0")
        v210 = self._create_node("0.210.0")
        current = self._create_node("current")
        nodes = [current, v204, v209, v210]
        self._prime_nodes(nodes)

        for old_node in (v204, v209, v210):
            self._connect_and_verify(current, old_node)

        for miner in nodes:
            others = [node for node in nodes if node is not miner]
            self._advance_and_sync(miner, others)

        outpoint = self._genesis_account1_outpoint(current)
        self._relay_and_commit_tx(current, v204, [v209, v210], outpoint)
        self.did_pass = True

    @parameterized.expand([(ver,) for ver in OLD_VERSIONS])
    def test_asymmetric_support_protocols_old_dial_current_keeps_sync_and_relay(
        self, old_version
    ):
        """
        1. Start current with optional protocols trimmed and an older default node.
        2. Dial current from the older peer with more supported protocols.
        3. Verify Sync and RelayV3 survive without yamux max_stream_count drops.
        """
        old = self._create_node(old_version)
        current = self._create_node(
            "current",
            drop_protocols=("Feeler", "Discovery", "LightClient", "Filter"),
        )
        self._prime_nodes([old, current])

        self._connect_and_verify(old, current)
        self._advance_and_sync(old, [current])
        self._advance_and_sync(current, [old])

        outpoint = self._genesis_account1_outpoint(old)
        self._relay_and_commit_tx(old, current, [], outpoint)
        self.did_pass = True

    @parameterized.expand([(ver,) for ver in OLD_VERSIONS])
    def test_inplace_data_dir_upgrade_to_current(self, old_version):
        """
        1. Start an older node and peer, mine blocks, and commit a transaction.
        2. Stop the older node, swap only the CKB binary to current, and restart.
        3. Verify config/tip/tx preservation, Alert(110) absence, and peer sync.
        """
        node = self._create_node(old_version)
        peer = self._create_node(old_version)
        self._prime_nodes([node, peer])

        self._connect_and_verify(node, peer)
        outpoint = self._genesis_account1_outpoint(node)
        committed_tx, _ = self._relay_and_commit_tx(node, peer, [], outpoint)
        before_tip = node.getClient().get_tip_header()
        old_config = Path(node.ckb_toml_path).read_bytes()

        node.stop()
        node.rmLockFile()
        current_bin = (
            Path(get_project_root())
            / CkbNodeConfigPath.CURRENT_TEST.ckb_bin_path
            / "ckb"
        )
        shutil.copy(current_bin, node.ckb_bin_path)
        node.start()
        self._wait_rpc_ready(node)

        assert Path(node.ckb_toml_path).read_bytes() == old_config
        assert node.getClient().get_tip_header()["hash"] == before_tip["hash"]
        tx_info = node.getClient().get_transaction(committed_tx)
        assert tx_info["tx_status"]["status"] == "committed"
        protocols = {
            int(proto["id"], 16)
            for proto in node.getClient().local_node_info()["protocols"]
        }
        assert ALERT_ID not in protocols

        self._connect_and_verify(peer, node)
        self._advance_and_sync(node, [peer])
        self._advance_and_sync(peer, [node])
        self.did_pass = True

    def test_four_version_light_stress_tx_relay_and_sync(self):
        """
        1. Connect v0.204.0, v0.209.0, v0.210.0, and current in a full mesh.
        2. Split genesis UTXO into 20 independent outputs and commit the fan-out tx.
        3. Submit 2 concurrent waves of 20 cross-version txs (40 total) via RPC.
        4. Verify RelayV3 propagation, rotating-miner commits, and empty pools.
        """
        v204 = self._create_node("0.204.0")
        v209 = self._create_node("0.209.0")
        v210 = self._create_node("0.210.0")
        current = self._create_node("current")
        nodes = [v204, v209, v210, current]
        self._prime_nodes(nodes)

        for peer_a, peer_b in combinations(nodes, 2):
            self._connect_and_verify(peer_a, peer_b)

        batch_size = 20
        genesis_tx, genesis_idx = self._genesis_account1_outpoint(current)
        fanout_tx = self.Tx.send_transfer_self_tx_with_input(
            [genesis_tx],
            [genesis_idx],
            self.Config.ACCOUNT_PRIVATE_1,
            fee=5000,
            output_count=batch_size,
            api_url=current.rpcUrl,
        )
        self._wait_tx_in_pools(fanout_tx, nodes)
        self._mine_until_committed([fanout_tx], [current, v204, v209, v210], nodes)

        utxos = [(fanout_tx, hex(i)) for i in range(batch_size)]
        committed_all = []
        miner_rotations = [
            [current, v204, v209, v210],
            [v204, v209, v210, current],
        ]

        for wave_idx, miners in enumerate(miner_rotations):
            senders = [nodes[(i + wave_idx) % len(nodes)] for i in range(batch_size)]
            # Pre-sign sequentially because framework/helper/ckb_cli.py shares
            # fixed /tmp key files, then burst-submit concurrently via JSON-RPC.
            prepared = [
                (
                    senders[i],
                    self.Tx.build_send_transfer_self_tx_with_input(
                        [utxos[i][0]],
                        [utxos[i][1]],
                        self.Config.ACCOUNT_PRIVATE_1,
                        fee=5000,
                        output_count=1,
                        api_url=senders[i].rpcUrl,
                    ),
                )
                for i in range(batch_size)
            ]

            def submit_one(item):
                sender_node, signed_tx = item
                return RPCClient(sender_node.rpcUrl).send_transaction(
                    signed_tx, "passthrough"
                )

            with ThreadPoolExecutor(max_workers=8) as executor:
                submitted = list(executor.map(submit_one, prepared))

            assert len(submitted) == batch_size and len(set(submitted)) == batch_size

            for tx_hash in submitted:
                self._wait_tx_in_pools(tx_hash, nodes)

            self._mine_until_committed(submitted, miners, nodes)
            committed_all.extend(submitted)
            utxos = [(tx_hash, "0x0") for tx_hash in submitted]

        tips = [node.getClient().get_tip_header()["hash"] for node in nodes]
        assert len(set(tips)) == 1, f"Tips diverged after stress test: {tips}"
        for node in nodes:
            pool = node.getClient().tx_pool_info()
            assert pool["pending"] == "0x0", (node.version_key, pool)
            assert pool["proposed"] == "0x0", (node.version_key, pool)
            assert pool["orphan"] == "0x0", (node.version_key, pool)
        for peer_a, peer_b in combinations(nodes, 2):
            assert {SYNC_ID, RELAY_ID}.issubset(self._peer_protocols(peer_a, peer_b))
            assert {SYNC_ID, RELAY_ID}.issubset(self._peer_protocols(peer_b, peer_a))
        assert len(committed_all) == batch_size * len(miner_rotations)
        self.did_pass = True

    def test_v204_ibd_batch_sync_bidirectional_with_current(self):
        """
        1. Mine 25 blocks (including a committed tx) on current, then connect a fresh
           height-0 v0.204.0 node to verify IBD batch Sync (current -> v0.204.0).
        2. Mine 25 blocks (including a committed tx) on v0.204.0, then connect a fresh
           height-0 current node to verify IBD batch Sync and strict SendBlock
           decoding (v0.204.0 -> current).
        """
        target_height = 25

        # Direction 1: current -> fresh v0.204.0 IBD catch-up.
        current_src = self._create_node("current")
        v204_ibd = self._create_node("0.204.0")
        assert current_src.getClient().get_block_hash(
            "0x0"
        ) == v204_ibd.getClient().get_block_hash("0x0")
        self.Miner.make_tip_height_number(current_src, 1)
        tx_from_current, _ = self._relay_and_commit_tx(
            current_src,
            current_src,
            [],
            self._genesis_account1_outpoint(current_src),
        )
        self.Miner.make_tip_height_number(current_src, target_height)
        src_tip = current_src.getClient().get_tip_header()["hash"]

        self._connect_and_verify(v204_ibd, current_src)
        self._wait(
            lambda: v204_ibd.getClient().get_tip_header()["hash"] == src_tip
            and v204_ibd.getClient().get_blockchain_info()["is_initial_block_download"]
            is False,
            f"v0.204.0 IBD catch-up from current to height {target_height}",
        )
        assert (
            v204_ibd.getClient().get_transaction(tx_from_current)["tx_status"]["status"]
            == "committed"
        )

        # Direction 2: v0.204.0 -> fresh current IBD catch-up.
        v204_src = self._create_node("0.204.0")
        current_ibd = self._create_node("current")
        assert v204_src.getClient().get_block_hash(
            "0x0"
        ) == current_ibd.getClient().get_block_hash("0x0")
        self.Miner.make_tip_height_number(v204_src, 1)
        tx_from_v204, _ = self._relay_and_commit_tx(
            v204_src,
            v204_src,
            [],
            self._genesis_account1_outpoint(v204_src),
        )
        self.Miner.make_tip_height_number(v204_src, target_height)
        v204_tip = v204_src.getClient().get_tip_header()["hash"]

        self._connect_and_verify(current_ibd, v204_src)
        self._wait(
            lambda: current_ibd.getClient().get_tip_header()["hash"] == v204_tip
            and current_ibd.getClient().get_blockchain_info()[
                "is_initial_block_download"
            ]
            is False,
            f"current IBD catch-up from v0.204.0 to height {target_height}",
        )
        assert (
            current_ibd.getClient().get_transaction(tx_from_v204)["tx_status"]["status"]
            == "committed"
        )
        self.did_pass = True

    def test_v204_tx_relay_compressed_and_chained_commit_on_current(self):
        """
        1. Connect v0.204.0 and current and verify Sync/RelayV3 negotiation.
        2. Submit a 16 KiB compressible transaction on v0.204.0 (> 1024 B Snappy
           threshold), verify RelayV3 delivery to current, commit on current, and
           verify block sync back to v0.204.0.
        3. Submit chained unconfirmed parent -> child transactions on v0.204.0,
           verify both relay to current, commit on current, and sync to v0.204.0.
        """
        v204 = self._create_node("0.204.0")
        current = self._create_node("current")
        nodes = [v204, current]
        self._prime_nodes(nodes)
        self._connect_and_verify(current, v204)

        large_data = "0x" + ("00" * 16384)
        gen_tx, gen_idx = self._genesis_account1_outpoint(v204)
        large_tx = self.Tx.send_transfer_self_tx_with_input(
            [gen_tx],
            [gen_idx],
            self.Config.ACCOUNT_PRIVATE_1,
            data=large_data,
            fee=50000,
            api_url=v204.rpcUrl,
        )
        self._wait_tx_in_pools(large_tx, nodes)
        self._mine_until_committed([large_tx], [current], nodes, max_blocks=8)
        assert (
            current.getClient().get_transaction(large_tx)["transaction"][
                "outputs_data"
            ][0]
            == large_data
        )

        parent_tx = self.Tx.send_transfer_self_tx_with_input(
            [large_tx],
            ["0x0"],
            self.Config.ACCOUNT_PRIVATE_1,
            fee=5000,
            api_url=v204.rpcUrl,
        )
        child_tx = self.Tx.send_transfer_self_tx_with_input(
            [parent_tx],
            ["0x0"],
            self.Config.ACCOUNT_PRIVATE_1,
            fee=5000,
            api_url=v204.rpcUrl,
        )
        self._wait_tx_in_pools(parent_tx, nodes)
        self._wait_tx_in_pools(child_tx, nodes)
        self._mine_until_committed(
            [parent_tx, child_tx], [current], nodes, max_blocks=10
        )

        assert (
            v204.getClient().get_tip_header()["hash"]
            == current.getClient().get_tip_header()["hash"]
        )
        for node in nodes:
            pool = node.getClient().tx_pool_info()
            assert pool["pending"] == "0x0", (node.version_key, pool)
            assert pool["proposed"] == "0x0", (node.version_key, pool)
            assert pool["orphan"] == "0x0", (node.version_key, pool)
        assert {SYNC_ID, RELAY_ID}.issubset(self._peer_protocols(v204, current))
        assert {SYNC_ID, RELAY_ID}.issubset(self._peer_protocols(current, v204))
        self.did_pass = True

    def test_v204_real_default_12_protocols_dial_current_keeps_sync_and_relay(self):
        """
        1. Start default-config v0.204.0 (12 protocols incl. Alert + HolePunching)
           and default-config current (11 protocols without Alert).
        2. Repeat fresh v0.204.0 -> current inbound dials across 3 pairs to expose
           default-config yamux max_stream_count protocol drops.
        3. Verify Sync/RelayV3 negotiation, block sync, and v0.204.0 tx relay commit.
        """
        for round_idx in range(3):
            v204 = self._create_node("0.204.0")
            current = self._create_node("current")
            v204_protos = v204.getClient().local_node_info()["protocols"]
            assert (
                len(v204_protos) == 12
            ), f"Expected 12 v0.204.0 protocols: {v204_protos}"
            self._prime_nodes([v204, current])
            self._connect_and_verify(v204, current)
            if round_idx == 2:
                self._advance_and_sync(v204, [current])
                self._advance_and_sync(current, [v204])
                outpoint = self._genesis_account1_outpoint(v204)
                self._relay_and_commit_tx(v204, current, [], outpoint)
        self.did_pass = True

    def _create_node(self, version_key, drop_protocols=()):
        idx = len(self.nodes)
        rpc_port = 21114 + idx
        p2p_port = 21125 + idx
        rel_dir = (
            f"node_compatible/{self.case_name}/"
            f"node{idx}_{version_key.replace('.', '_')}"
        )
        node = self.CkbNode.init_dev_by_port(
            VERSION_CONFIGS[version_key], rel_dir, rpc_port, p2p_port
        )
        node.version_key = version_key
        node.prepare()
        if drop_protocols:
            with open(node.ckb_toml_path, "r", encoding="utf-8") as stream:
                config = toml.load(stream)
            config["network"]["support_protocols"] = [
                proto
                for proto in config["network"]["support_protocols"]
                if proto not in drop_protocols
            ]
            with open(node.ckb_toml_path, "w", encoding="utf-8") as stream:
                toml.dump(config, stream)
        node.start()
        self._wait_rpc_ready(node)
        self.nodes.append(node)
        return node

    @staticmethod
    def _wait(predicate, description, timeout=WAIT_SECONDS):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = predicate()
            if result:
                return result
            time.sleep(0.2)
        desc = description() if callable(description) else description
        raise AssertionError(f"Timed out after {timeout}s: {desc}")

    def _wait_rpc_ready(self, node):
        def ready():
            try:
                return bool(node.getClient().local_node_info().get("node_id"))
            except Exception:
                return False

        self._wait(ready, f"RPC startup on {node.version_key}")

    @staticmethod
    def _prime_nodes(nodes):
        genesis = nodes[0].getClient().get_block_hash("0x0")
        assert all(node.getClient().get_block_hash("0x0") == genesis for node in nodes)
        block_hash = nodes[0].getClient().generate_block()
        block = nodes[0].getClient().get_block(block_hash)
        block["header"].pop("hash", None)
        for tx in block["transactions"]:
            tx.pop("hash", None)
        for node in nodes[1:]:
            assert node.getClient().submit_block("0x0", block) == block_hash
        for node in nodes:
            assert node.getClient().get_tip_header()["hash"] == block_hash
            assert (
                node.getClient().get_blockchain_info()["is_initial_block_download"]
                is False
            )

    @staticmethod
    def _peer_protocols(node, other):
        other_id = other.get_peer_id()
        matches = [
            peer for peer in node.getClient().get_peers() if peer["node_id"] == other_id
        ]
        assert len(matches) <= 1, f"Duplicate peer sessions: {matches}"
        if not matches:
            return set()
        return {int(proto["id"], 16) for proto in matches[0]["protocols"]}

    def _connect_and_verify(self, dialer, receiver):
        dialer.connected(receiver)
        required = {SYNC_ID, RELAY_ID}
        self._wait(
            lambda: required.issubset(self._peer_protocols(dialer, receiver))
            and required.issubset(self._peer_protocols(receiver, dialer)),
            lambda: (
                f"Sync/Relay negotiation {dialer.version_key}->{receiver.version_key}: "
                f"dialer={sorted(self._peer_protocols(dialer, receiver))}, "
                f"receiver={sorted(self._peer_protocols(receiver, dialer))}"
            ),
        )

    def _advance_and_sync(self, source, receivers):
        parent = source.getClient().get_tip_header()["hash"]
        self._wait(
            lambda: source.getClient().get_block_template()["parent_hash"] == parent,
            f"block template catch-up on {source.version_key}",
        )
        block_hash = source.getClient().generate_block()
        assert source.getClient().get_tip_header()["hash"] == block_hash
        for receiver in receivers:
            self._wait(
                lambda r=receiver: r.getClient().get_tip_header()["hash"] == block_hash,
                f"P2P block sync {source.version_key}->{receiver.version_key}: {block_hash}",
            )
        return block_hash

    @staticmethod
    def _genesis_account1_outpoint(node):
        genesis = node.getClient().get_block_by_number("0x0")
        cellbase = genesis["transactions"][0]
        for idx, output in enumerate(cellbase["outputs"]):
            if output["lock"]["args"] == ACCOUNT_1_LOCK_ARGS:
                return cellbase["hash"], hex(idx)
        raise AssertionError("Genesis output for ACCOUNT_PRIVATE_1 not found")

    @staticmethod
    def _tx_has_status(node, tx_hash, statuses):
        tx_info = node.getClient().get_transaction(tx_hash)
        return tx_info is not None and tx_info["tx_status"]["status"] in statuses

    def _wait_tx_in_pools(self, tx_hash, nodes):
        active_statuses = ("pending", "proposed", "committed")
        for node in nodes:
            self._wait(
                lambda n=node: self._tx_has_status(n, tx_hash, active_statuses),
                f"tx {tx_hash} visible on {node.version_key}",
            )

    def _mine_until_committed(self, tx_hashes, miners, all_nodes, max_blocks=16):
        for step in range(max_blocks):
            miner = miners[step % len(miners)]
            other_nodes = [node for node in all_nodes if node is not miner]
            self._advance_and_sync(miner, other_nodes)
            if all(
                self._tx_has_status(node, tx_hash, ("committed",))
                for node in all_nodes
                for tx_hash in tx_hashes
            ):
                return
        raise AssertionError(
            f"Not all {len(tx_hashes)} transactions committed after {max_blocks} blocks"
        )

    def _relay_and_commit_tx(self, sender, miner, observers, outpoint):
        input_tx_hash, input_index_hex = outpoint
        tx_hash = self.Tx.send_transfer_self_tx_with_input(
            [input_tx_hash],
            [input_index_hex],
            self.Config.ACCOUNT_PRIVATE_1,
            fee=5000,
            api_url=sender.rpcUrl,
        )
        all_nodes = list(dict.fromkeys([sender, miner, *observers]))
        receivers = [node for node in all_nodes if node is not sender]
        self._wait_tx_in_pools(tx_hash, receivers)
        self._mine_until_committed([tx_hash], [miner], all_nodes, max_blocks=8)
        return tx_hash, "0x0"
