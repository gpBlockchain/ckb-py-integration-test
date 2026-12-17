"""Cross-version compatibility tests between CKB v0.209.0, v0.210.0, and current.

Covers:
1. Default-config three-version mesh peering (v0.209.0, v0.210.0, current),
   Sync/RelayV3 protocol negotiation, bidirectional block sync, and tx relay.
2. Outbound connections from current to v0.209.0 and v0.210.0.
3. Asymmetric support_protocols regression (older peers with more protocols
   dialing a trimmed-protocol current node must keep Sync and RelayV3 without
   yamux max_stream_count RST drops).
4. In-place data-directory & config upgrade from v0.209.0 / v0.210.0 to current.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from copy import deepcopy
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest

from parameterized import parameterized
import toml

from framework.basic import CkbTest
from framework.rpc import RPCClient
from framework.util import get_project_root

ROOT = Path(get_project_root())
SYNC_ID = 100
RELAY_ID = 101
ALERT_ID = 110
WAIT_SECONDS = 30

ACCOUNT_1_LOCK_ARGS = "0xc8328aabcd9b9e8e64fbc566c4385c3bdeb219d7"
BA_ARGS = "0x8883a512ee2383c01574a328f60eeccbb4d78240"

BINARY_ENV_MAP = {
    "0.209.0": ("CKB_TEST_V209_BINARY", "download/0.209.0/ckb"),
    "0.210.0": ("CKB_TEST_V210_BINARY", "download/0.210.0/ckb"),
    "current": ("CKB_TEST_BINARY", "download/current/ckb"),
}


@lru_cache(maxsize=8)
def binary_identity(path):
    binary = Path(path)
    assert binary.is_file() and os.access(
        binary, os.X_OK
    ), f"CKB binary missing: {binary}"
    version = subprocess.check_output(
        [str(binary), "--version"], text=True, timeout=15
    ).strip()
    return version, hashlib.sha256(binary.read_bytes()).hexdigest()


def resolve_binary(version_key):
    env_name, fallback = BINARY_ENV_MAP[version_key]
    return Path(os.environ.get(env_name, ROOT / fallback)).resolve()


@unittest.skipIf(CkbTest.skip_docker(), "Requires native CKB processes; unset DOCKER")
class TestV209V210CurrentCompatible(CkbTest):
    def setup_method(self, method):
        self.did_pass = False
        self.resources = ExitStack()
        parent = ROOT / "tmp/v209_v210_current_compat"
        parent.mkdir(parents=True, exist_ok=True)
        self.case_dir = Path(tempfile.mkdtemp(prefix="case_", dir=parent))
        self.nodes = []
        self.processes = {}

    def teardown_method(self, method):
        cleaned = False
        try:
            self.resources.close()
            cleaned = True
        finally:
            if self.did_pass and cleaned:
                shutil.rmtree(self.case_dir)
            else:
                report = ROOT / "report/v209_v210_current_compat" / self.case_dir.name
                shutil.copytree(self.case_dir, report)
                print(f"Saved compatibility test data and logs: {report}")

    def test_default_config_three_version_mesh_sync_and_tx_relay(self):
        v209 = self._node("0.209.0")
        v210 = self._node("0.210.0")
        current = self._node("current")
        nodes = [v209, v210, current]
        self._prime(nodes)

        self._connect(v209, current)
        self._connect(v210, current)
        self._connect(v209, v210)

        for peer in (v209, v210):
            assert ALERT_ID not in self._peer_protocols(current, peer)

        # Bidirectional block propagation across all three versions.
        self._advance(v209, [v210, current])
        self._advance(v210, [v209, current])
        self._advance(current, [v209, v210])

        # Cross-version tx relay and mining across all three versions.
        tx_hash, idx_hex = self._genesis_account1_outpoint(v209)
        tx_hash, idx_hex = self._relay_and_commit_tx(
            v209, current, [v210], tx_hash, idx_hex
        )
        tx_hash, idx_hex = self._relay_and_commit_tx(
            v210, v209, [current], tx_hash, idx_hex
        )
        self._relay_and_commit_tx(current, v210, [v209], tx_hash, idx_hex)
        self.did_pass = True

    def test_current_outbound_to_v209_and_v210_protocols_and_sync(self):
        v209 = self._node("0.209.0")
        v210 = self._node("0.210.0")
        current = self._node("current")
        self._prime([v209, v210, current])

        self._connect(current, v209)
        self._connect(current, v210)

        for peer in (v209, v210):
            conn = self._peer(current, peer)
            assert conn is not None and conn["is_outbound"] is True, conn
            assert ALERT_ID not in self._peer_protocols(current, peer)

        self._advance(current, [v209, v210])
        self._advance(v209, [current, v210])
        self._advance(v210, [current, v209])

        tx_hash, idx_hex = self._genesis_account1_outpoint(current)
        self._relay_and_commit_tx(current, v209, [v210], tx_hash, idx_hex)
        self.did_pass = True

    @parameterized.expand([("0.209.0",), ("0.210.0",)])
    def test_asymmetric_support_protocols_old_dial_current_keeps_sync_and_relay(
        self, old_version
    ):
        """Older peer opening more protocols than current's support_protocols
        must still establish Sync and RelayV3 without yamux max_stream_count RST.
        """
        current = self._node(
            "current",
            drop_protocols=("Discovery", "Feeler", "LightClient", "Filter"),
        )
        old_peers = [self._node(old_version) for _ in range(3)]
        self._prime([current, *old_peers])

        for peer in old_peers:
            self._connect(peer, current)
            assert ALERT_ID not in self._peer_protocols(current, peer)

        self._advance(old_peers[0], [current, *old_peers[1:]])
        self._advance(current, old_peers)

        tx_hash, idx_hex = self._genesis_account1_outpoint(old_peers[0])
        self._relay_and_commit_tx(
            old_peers[0], current, old_peers[1:], tx_hash, idx_hex
        )
        self.did_pass = True

    @parameterized.expand([("0.209.0",), ("0.210.0",)])
    def test_inplace_data_dir_upgrade_to_current(self, old_version):
        node = self._node(old_version)
        peer = self._node(old_version)
        self._prime([node, peer])
        self._connect(node, peer)

        tx_hash, idx_hex = self._genesis_account1_outpoint(node)
        committed_tx, _ = self._relay_and_commit_tx(
            node, node, [peer], tx_hash, idx_hex
        )
        before_tip = node.client.get_tip_header()
        old_config = Path(node.ckb_toml_path).read_bytes()

        # Stop old node cleanly and restart the exact same data dir & ckb.toml
        # with the current CKB binary.
        self._stop(node)
        current_binary = resolve_binary("current")
        version, digest = binary_identity(str(current_binary))
        print(
            f"Upgrading {old_version} dir -> {current_binary}; {version}; sha256={digest}"
        )
        node.ckb_bin_path = str(current_binary)
        self._start(node)

        assert Path(node.ckb_toml_path).read_bytes() == old_config
        assert node.client.get_tip_header()["hash"] == before_tip["hash"]
        assert (
            node.client.get_transaction(committed_tx)["tx_status"]["status"]
            == "committed"
        )
        assert ALERT_ID not in {
            int(p["id"], 16) for p in node.client.local_node_info()["protocols"]
        }

        self._connect(peer, node)
        self._advance(node, [peer])
        self._advance(peer, [node])
        self.did_pass = True

    def test_three_version_light_stress_tx_relay_and_sync(self):
        """Light-load stress across v0.209.0, v0.210.0, and current:
        fan out 18 independent UTXOs, submit 2 concurrent waves of 18 cross-version
        transactions (36 total) simultaneously to all three versions, verify RelayV3
        fan-out to every node's tx pool, and rotate miners across all three versions
        until every transaction is committed with consistent tips and empty pools.
        """
        v209 = self._node("0.209.0")
        v210 = self._node("0.210.0")
        current = self._node("current")
        nodes = [v209, v210, current]
        self._prime(nodes)

        self._connect(v209, current)
        self._connect(v210, current)
        self._connect(v209, v210)

        batch_size = 18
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
        self._mine_until_all_committed([fanout_tx], [current, v209, v210], nodes)

        utxos = [(fanout_tx, hex(i)) for i in range(batch_size)]
        committed_all = []
        miner_rotations = [
            [current, v209, v210],
            [v209, v210, current],
        ]

        for wave_idx, miners in enumerate(miner_rotations):
            # Spread each wave evenly across all 3 versions (6 txs per node),
            # rotating sender assignment between waves.
            # Pre-build and sign sequentially because framework/helper/ckb_cli.py
            # uses shared /tmp key files and ckb-cli state, then burst-submit
            # all signed transactions concurrently via pure JSON-RPC.
            senders = [nodes[(i + wave_idx) % len(nodes)] for i in range(batch_size)]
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

            def submit_one(args):
                sender_node, signed_tx = args
                return RPCClient(sender_node.rpcUrl).send_transaction(
                    signed_tx, "passthrough"
                )

            with ThreadPoolExecutor(max_workers=6) as executor:
                submitted = list(executor.map(submit_one, prepared))

            assert len(submitted) == batch_size and len(set(submitted)) == batch_size

            # Verify every node across all three versions receives all 18 txs via RelayV3.
            for tx_hash in submitted:
                self._wait_tx_in_pools(tx_hash, nodes)

            self._mine_until_all_committed(submitted, miners, nodes)
            committed_all.extend(submitted)
            utxos = [(tx_hash, "0x0") for tx_hash in submitted]

        # Final consistency checks: identical tip, empty pools, intact Sync+Relay links.
        tips = [n.client.get_tip_header()["hash"] for n in nodes]
        assert len(set(tips)) == 1, f"Tips diverged after stress test: {tips}"
        for n in nodes:
            pool = n.client.tx_pool_info()
            assert pool["pending"] == "0x0", (n.version_key, pool)
            assert pool["proposed"] == "0x0", (n.version_key, pool)
            assert pool["orphan"] == "0x0", (n.version_key, pool)
        for a, b in ((v209, current), (v210, current), (v209, v210)):
            assert {SYNC_ID, RELAY_ID}.issubset(self._peer_protocols(a, b))
            assert {SYNC_ID, RELAY_ID}.issubset(self._peer_protocols(b, a))
        assert len(committed_all) == batch_size * len(miner_rotations)
        self.did_pass = True

    def _node(self, version_key, drop_protocols=()):
        binary = resolve_binary(version_key)
        version, digest = binary_identity(str(binary))
        print(f"[{version_key}] {binary}; {version}; sha256={digest}")

        reservations = [socket.socket() for _ in range(2)]
        for reservation in reservations:
            self.resources.callback(reservation.close)
            reservation.bind(("127.0.0.1", 0))
        rpc_port, p2p_port = [sock.getsockname()[1] for sock in reservations]

        relative_dir = (
            self.case_dir / f"node{len(self.nodes)}_{version_key}"
        ).relative_to(ROOT / "tmp")
        node = self.CkbNode.init_dev_by_port(
            self.CkbNodeConfigPath.CURRENT_TEST, str(relative_dir), rpc_port, p2p_port
        )
        Path(node.ckb_dir).mkdir(parents=True)
        node.ckb_bin_path = str(binary)
        node.p2p_port = p2p_port
        node.version_key = version_key
        node.client = RPCClient(node.rpcUrl)
        self.nodes.append(node)
        self.resources.callback(self._stop, node)

        subprocess.run(
            [
                str(binary),
                "init",
                "--chain",
                "dev",
                "--rpc-port",
                str(rpc_port),
                "--p2p-port",
                str(p2p_port),
                "--log-to",
                "stdout",
                "--import-spec",
                str(ROOT / self.CkbNodeConfigPath.CURRENT_TEST.ckb_spec_path),
                "--ba-arg",
                BA_ARGS,
            ],
            cwd=node.ckb_dir,
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
        )

        config = deepcopy(toml.loads(Path(node.ckb_toml_path).read_text()))
        if "IntegrationTest" not in config["rpc"]["modules"]:
            config["rpc"]["modules"].append("IntegrationTest")
        config["rpc"]["listen_address"] = f"127.0.0.1:{rpc_port}"
        network = config["network"]
        network["listen_addresses"] = [f"/ip4/127.0.0.1/tcp/{p2p_port}"]
        network["bootnodes"] = []
        network["dns_seeds"] = []
        network["connect_outbound_interval_secs"] = 0
        if drop_protocols:
            network["support_protocols"] = [
                p for p in network["support_protocols"] if p not in drop_protocols
            ]
        with open(node.ckb_toml_path, "w") as stream:
            toml.dump(config, stream)

        for reservation in reservations:
            reservation.close()
        self._start(node)
        return node

    def _start(self, node):
        with open(Path(node.ckb_dir) / "node.log", "ab") as log:
            self.processes[node] = subprocess.Popen(
                [node.ckb_bin_path, "run"],
                cwd=node.ckb_dir,
                stdout=log,
                stderr=subprocess.STDOUT,
            )

        def ready():
            assert (
                self.processes[node].poll() is None
            ), f"CKB exited: {node.ckb_dir}/node.log"
            try:
                return node.client.get_tip_header()
            except Exception:
                return None

        self._wait(ready, f"RPC startup ({node.version_key}): {node.rpcUrl}")
        self._wait(
            lambda: node.client.tx_pool_ready() is True,
            f"tx-pool startup ({node.version_key}): {node.rpcUrl}",
        )

    def _stop(self, node):
        process = self.processes.pop(node, None)
        if process is None or process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
            raise AssertionError(f"CKB did not stop gracefully: {node.ckb_dir}")

    @staticmethod
    def _wait(predicate, description, timeout=WAIT_SECONDS):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = predicate()
            if result:
                return result
            time.sleep(0.1)
        desc = description() if callable(description) else description
        raise AssertionError(f"Timed out after {timeout}s: {desc}")

    def _prime(self, nodes):
        genesis = nodes[0].client.get_block_hash("0x0")
        assert all(node.client.get_block_hash("0x0") == genesis for node in nodes)
        block_hash = nodes[0].client.generate_block()
        block = nodes[0].client.get_block(block_hash)
        block["header"].pop("hash", None)
        for tx in block["transactions"]:
            tx.pop("hash", None)
        for node in nodes[1:]:
            assert node.client.submit_block("0x0", block) == block_hash
        for node in nodes:
            assert node.client.get_tip_header()["hash"] == block_hash
            assert (
                node.client.get_blockchain_info()["is_initial_block_download"] is False
            )

    @staticmethod
    def _peer(node, other):
        other_id = other.get_peer_id()
        matches = [
            peer for peer in node.client.get_peers() if peer["node_id"] == other_id
        ]
        assert len(matches) <= 1, f"Duplicate peer sessions: {matches}"
        return matches[0] if matches else None

    def _peer_protocols(self, node, other):
        peer = self._peer(node, other)
        return (
            {int(protocol["id"], 16) for protocol in peer["protocols"]}
            if peer
            else set()
        )

    def _connect(self, dialer, receiver):
        dialer.client.add_node(
            receiver.get_peer_id(), f"/ip4/127.0.0.1/tcp/{receiver.p2p_port}"
        )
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

    def _advance(self, source, receivers):
        parent = source.client.get_tip_header()["hash"]
        self._wait(
            lambda: source.client.get_block_template()["parent_hash"] == parent,
            f"block template catch-up on {source.version_key}",
        )
        block_hash = source.client.generate_block()
        assert source.client.get_tip_header()["hash"] == block_hash
        for receiver in receivers:
            self._wait(
                lambda r=receiver: r.client.get_tip_header()["hash"] == block_hash,
                f"P2P block sync {source.version_key}->{receiver.version_key}: {block_hash}",
            )
        return block_hash

    @staticmethod
    def _genesis_account1_outpoint(node):
        genesis = node.client.get_block_by_number("0x0")
        cellbase = genesis["transactions"][0]
        for idx, output in enumerate(cellbase["outputs"]):
            if output["lock"]["args"] == ACCOUNT_1_LOCK_ARGS:
                return cellbase["hash"], hex(idx)
        raise AssertionError("Genesis output for ACCOUNT_PRIVATE_1 not found")

    def _wait_tx_in_pools(self, tx_hash, nodes):
        for node in nodes:
            self._wait(
                lambda n=node: (
                    (tx := n.client.get_transaction(tx_hash)) is not None
                    and tx["tx_status"]["status"]
                    in ("pending", "proposed", "committed")
                ),
                f"tx {tx_hash} visible on {node.version_key}",
            )

    def _mine_until_all_committed(self, tx_hashes, miners, all_nodes, max_blocks=16):
        for step in range(max_blocks):
            miner = miners[step % len(miners)]
            other_nodes = [n for n in all_nodes if n is not miner]
            self._advance(miner, other_nodes)
            if all(
                all(
                    (tx := n.client.get_transaction(tx_hash)) is not None
                    and tx["tx_status"]["status"] == "committed"
                    for tx_hash in tx_hashes
                )
                for n in all_nodes
            ):
                return
        raise AssertionError(
            f"Not all {len(tx_hashes)} transactions committed across all nodes after {max_blocks} blocks"
        )

    def _relay_and_commit_tx(
        self, sender, miner, observers, input_tx_hash, input_index_hex
    ):
        tx_hash = self.Tx.send_transfer_self_tx_with_input(
            [input_tx_hash],
            [input_index_hex],
            self.Config.ACCOUNT_PRIVATE_1,
            fee=5000,
            api_url=sender.rpcUrl,
        )
        all_receivers = [n for n in [miner, *observers] if n is not sender]
        for receiver in all_receivers:
            self._wait(
                lambda r=receiver: (
                    (tx := r.client.get_transaction(tx_hash)) is not None
                    and tx["tx_status"]["status"]
                    in ("pending", "proposed", "committed")
                ),
                f"tx relay {sender.version_key}->{receiver.version_key}: {tx_hash}",
            )

        all_nodes = list(dict.fromkeys([sender, miner, *observers]))
        for _ in range(8):
            other_nodes = [n for n in all_nodes if n is not miner]
            self._advance(miner, other_nodes)
            if all(
                (tx := n.client.get_transaction(tx_hash)) is not None
                and tx["tx_status"]["status"] == "committed"
                for n in all_nodes
            ):
                return tx_hash, "0x0"
        raise AssertionError(
            f"Transaction {tx_hash} not committed on all nodes after 8 blocks"
        )
