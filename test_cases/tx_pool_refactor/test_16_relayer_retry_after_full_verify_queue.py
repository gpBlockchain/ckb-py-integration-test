"""Decoupled PR #5235 relayer retry after full verify queue regression on `light_dev_node`."""

import json
import time
import urllib.request

from framework.basic import CkbTest
from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.tx_pool_builder import (
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_transfer_tx,
    discover_dev_context,
    make_output_cell_input,
    mine_tx_to_state,
)
from framework.light_fixture import (
    DEFAULT_PREMINE_BLOCKS,
    LightDevNode,
    LightNodeOptions,
)


class TestRelayerRetryAfterFullVerifyQueue(CkbTest):
    LARGE_FILLER_BATCH_SIZE = 10
    LARGE_FILLER_WITNESS_BYTES = 500_000
    MAX_LARGE_FILLER_TXS = 540
    SMALL_FILLER_BATCH_SIZE = 100
    SMALL_FILLER_WITNESS_BYTES = 0
    MAX_SMALL_FILLER_TXS = 5000

    @classmethod
    def setup_class(cls):
        cls._sender_managed = LightDevNode(
            LightNodeOptions(
                name="pr5235_relayer_retry_sender",
                premine_blocks=DEFAULT_PREMINE_BLOCKS,
                wait_indexer=False,
            )
        )
        cls._receiver_managed = LightDevNode(
            LightNodeOptions(
                name="pr5235_relayer_retry_receiver",
                premine_blocks=0,
                wait_indexer=False,
                ckb_config_overrides={"ckb_tx_pool_max_tx_verify_workers": 0},
            )
        )
        try:
            cls.sender = cls._sender_managed.start(keep_logs_on_error=True)
            cls.receiver = cls._receiver_managed.start(keep_logs_on_error=True)
            cls._connect_until_ready(cls.sender, cls.receiver)
            cls.Node.wait_node_height(cls.receiver, DEFAULT_PREMINE_BLOCKS, 60)
        except Exception:
            cls._sender_managed.stop(clean=True)
            cls._receiver_managed.stop(clean=True)
            raise

    @classmethod
    def teardown_class(cls):
        cls._sender_managed.stop(clean=True)
        cls._receiver_managed.stop(clean=True)

    def setup_method(self, method):
        self.did_pass = None
        self.sender.getClient().clear_tx_pool()
        self.receiver.getClient().clear_tx_pool()
        self.receiver.getClient().clear_tx_verify_queue()

    def test_relayer_retries_same_transaction_after_full_verify_queue_reject(self):
        """
        PR #5235: when remote tx enqueue fails because verify queue is full,
        relayer should be notified so the same tx can be requested again later.
        """
        self._wait_connected(self.sender, self.receiver)
        self._wait_connected(self.receiver, self.sender)

        target_tx = self._build_target_transaction()
        full_queue_size = self._fill_receiver_verify_queue()

        target_hash = self.sender.getClient().send_transaction(target_tx, "passthrough")
        self.Node.wait_get_transaction(self.sender, target_hash, "pending")
        time.sleep(5)
        assert self._verify_queue_size(self.receiver) == full_queue_size
        assert (
            self.receiver.getClient().get_transaction(target_hash)["tx_status"][
                "status"
            ]
            == "unknown"
        )

        self.receiver.getClient().clear_tx_verify_queue()
        self._wait_verify_queue_size(self.receiver, 0)

        assert self.sender.getClient().remove_transaction(target_hash)
        assert (
            self.sender.getClient().send_transaction(target_tx, "passthrough")
            == target_hash
        )
        self._wait_verify_queue_size_at_least(self.receiver, 1, timeout=30)
        self.did_pass = True

    def _build_target_transaction(self):
        client = self.sender.getClient()
        dev_ctx = discover_dev_context(client)
        lock = dict(dev_ctx.account1_cell.lock)
        fund_cap = 360_000 * SHANNON_PER_CKB
        fund_fee = 10_000
        fund_tx = build_transfer_tx(
            TxBuildParams(
                inputs=[dev_ctx.account1_cell],
                fee=fund_fee,
                outputs=[
                    OutputSpec(fund_cap, lock),
                    OutputSpec(
                        dev_ctx.account1_cell.capacity - fund_cap - fund_fee, lock
                    ),
                ],
                cell_deps=[dev_ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )
        fund_hash = client.send_transaction(fund_tx, "passthrough")
        mine_tx_to_state(client, fund_hash, "committed")
        self.Node.wait_node_height(self.receiver, client.get_tip_block_number(), 60)
        return build_transfer_tx(
            TxBuildParams(
                inputs=[make_output_cell_input(fund_tx, 0)],
                fee=1_000,
                outputs=[OutputSpec(fund_cap - 1_000, lock)],
                cell_deps=[dev_ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )

    def _fill_receiver_verify_queue(self):
        previous_size = self._verify_queue_size(self.receiver)
        previous_size = self._fill_with_filler_transactions(
            previous_size,
            start_index=0,
            max_txs=self.MAX_LARGE_FILLER_TXS,
            batch_size=self.LARGE_FILLER_BATCH_SIZE,
            witness_bytes=self.LARGE_FILLER_WITNESS_BYTES,
        )
        return self._fill_with_filler_transactions(
            previous_size,
            start_index=self.MAX_LARGE_FILLER_TXS,
            max_txs=self.MAX_SMALL_FILLER_TXS,
            batch_size=self.SMALL_FILLER_BATCH_SIZE,
            witness_bytes=self.SMALL_FILLER_WITNESS_BYTES,
        )

    def _fill_with_filler_transactions(
        self, previous_size, start_index, max_txs, batch_size, witness_bytes
    ):
        for batch_start in range(start_index, start_index + max_txs, batch_size):
            for index in range(batch_start, batch_start + batch_size):
                tx = self._unknown_transaction(index, witness_bytes)
                self._notify_filler_transaction(tx)
            expected_size = previous_size + batch_size
            current_size = self._wait_verify_queue_progress(
                previous_size, expected_size
            )
            if current_size == previous_size:
                assert previous_size > 0
                return previous_size
            previous_size = current_size

        raise AssertionError("verify queue did not become full")

    def _unknown_transaction(self, index, witness_bytes):
        lock_arg = f"0x{index + 1:040x}"
        unknown_input = f"0x{index + 1:064x}"
        return {
            "version": "0x0",
            "cell_deps": [],
            "header_deps": [],
            "inputs": [
                {
                    "previous_output": {"tx_hash": unknown_input, "index": "0x0"},
                    "since": "0x0",
                }
            ],
            "outputs": [
                {
                    "capacity": "0x2540be400",
                    "lock": {
                        "code_hash": (
                            "0x9bd7e06f3ecf4be0f2fcd2188b23f1b9fcc88e5d4b65a8637b17723bbda3cce8"
                        ),
                        "hash_type": "type",
                        "args": lock_arg,
                    },
                    "type": None,
                }
            ],
            "outputs_data": ["0x"],
            "witnesses": ["0x" + "00" * witness_bytes],
        }

    def _notify_filler_transaction(self, tx):
        self._call_rpc_quiet(self.receiver, "notify_transaction", [tx])

    @staticmethod
    def _connect_until_ready(node_a, node_b):
        peer_id = node_a.get_peer_id()
        peer_addr = node_a.get_peer_address()
        node_b.getClient().add_node(peer_id, peer_addr)
        deadline = time.monotonic() + 30.0
        while time.monotonic() < deadline:
            if TestRelayerRetryAfterFullVerifyQueue._has_peer(
                node_a, node_b
            ) and TestRelayerRetryAfterFullVerifyQueue._has_peer(node_b, node_a):
                return
            time.sleep(0.2)
        raise AssertionError("nodes are not connected")

    @staticmethod
    def _has_peer(node, peer):
        peer_id = peer.get_peer_id()
        return any(p["node_id"] == peer_id for p in node.getClient().get_peers())

    @staticmethod
    def _wait_connected(node, peer):
        for _ in range(30):
            if TestRelayerRetryAfterFullVerifyQueue._has_peer(node, peer):
                return
            time.sleep(1)
        raise AssertionError("nodes are not connected")

    def _wait_verify_queue_progress(self, previous_size, expected_size):
        for _ in range(50):
            current_size = self._verify_queue_size(self.receiver)
            if current_size != previous_size or current_size >= expected_size:
                return current_size
            time.sleep(0.2)
        return self._verify_queue_size(self.receiver)

    def _wait_verify_queue_size(self, node, expected_size, timeout=10):
        current_size = -1
        for _ in range(timeout * 5):
            current_size = self._verify_queue_size(node)
            if current_size == expected_size:
                return
            time.sleep(0.2)
        raise AssertionError(
            f"expected verify_queue_size {expected_size}, got {current_size}"
        )

    def _wait_verify_queue_size_at_least(self, node, expected_size, timeout=10):
        current_size = -1
        for _ in range(timeout * 5):
            current_size = self._verify_queue_size(node)
            if current_size >= expected_size:
                return
            time.sleep(0.2)
        raise AssertionError(
            f"expected verify_queue_size >= {expected_size}, got {current_size}"
        )

    def _verify_queue_size(self, node):
        info = self._call_rpc_quiet(node, "tx_pool_info", [])
        return int(info["verify_queue_size"], 16)

    def _call_rpc_quiet(self, node, method, params):
        data = {"id": 42, "jsonrpc": "2.0", "method": method, "params": params}
        request = urllib.request.Request(
            node.getClient().url,
            data=json.dumps(data).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            response = json.loads(response.read().decode("utf-8"))
        if "error" in response:
            raise Exception(response["error"].get("message", "Unknown error"))
        return response.get("result")
