"""Decoupled PR #5248 `estimate_fee_rate` user-behavior regression on `light_dev_node`."""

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


class TestFeeEstimatorUserBehavior(CkbTest):
    MAX_BUCKET_FEE_RATE = 2_000_000
    HIGH_FEE = 10_000_000_000_000

    @classmethod
    def setup_class(cls):
        cls._managed = LightDevNode(
            LightNodeOptions(
                name="pr5248_fee_estimator_user_behavior",
                premine_blocks=DEFAULT_PREMINE_BLOCKS,
                wait_indexer=False,
                ckb_config_overrides={"ckb_fee_estimator_algorithm": "WeightUnitsFlow"},
            )
        )
        cls.node = cls._managed.start(keep_logs_on_error=True)
        client = cls.node.getClient()
        cls._dev_ctx = discover_dev_context(client)
        lock = dict(cls._dev_ctx.account1_cell.lock)
        slice_cap = 360_000 * SHANNON_PER_CKB
        split_fee = 10_000
        outputs = [OutputSpec(slice_cap, lock) for _ in range(2)] + [
            OutputSpec(
                cls._dev_ctx.account1_cell.capacity - 2 * slice_cap - split_fee, lock
            )
        ]
        split_tx = build_transfer_tx(
            TxBuildParams(
                inputs=[cls._dev_ctx.account1_cell],
                fee=split_fee,
                outputs=outputs,
                cell_deps=[cls._dev_ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )
        split_hash = client.send_transaction(split_tx, "passthrough")
        mine_tx_to_state(client, split_hash, "committed")
        cls._funding_cells = [make_output_cell_input(split_tx, idx) for idx in range(2)]

    @classmethod
    def teardown_class(cls):
        cls._managed.stop(clean=True)

    def setup_method(self, method):
        self.did_pass = None
        self.node.getClient().clear_tx_pool()

    def _submit_high_fee_transaction(self):
        """Fund and submit a valid transaction whose fee rate exceeds the cap."""
        client = self.node.getClient()
        input_cell = self._funding_cells.pop(0)
        tx = build_transfer_tx(
            TxBuildParams(
                inputs=[input_cell],
                fee=self.HIGH_FEE,
                outputs=[
                    OutputSpec(
                        input_cell.capacity - self.HIGH_FEE,
                        dict(input_cell.lock),
                    )
                ],
                cell_deps=[self._dev_ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )
        tx_hash = client.send_transaction(tx, "passthrough")
        self.Node.wait_get_transaction(self.node, tx_hash, "pending")

        tx_pool = client.get_raw_tx_pool(True)
        assert tx_hash in tx_pool["pending"]
        entry = tx_pool["pending"][tx_hash]
        assert int(entry["fee"], 16) == self.HIGH_FEE

        # CKB weight is max(serialized size, cycles * 0.0001705714), so it is
        # no greater than max(size, cycles). This conservative lower bound is
        # enough to prove that the transaction reaches the capped code path.
        weight_upper_bound = max(int(entry["size"], 16), int(entry["cycles"], 16))
        fee_rate_lower_bound = self.HIGH_FEE * 1000 // weight_upper_bound
        assert fee_rate_lower_bound > self.MAX_BUCKET_FEE_RATE
        return tx_hash

    def _assert_bounded_estimate(self, estimate_mode):
        fee_rate = self.node.getClient().estimate_fee_rate(estimate_mode, False)
        fee_rate_value = int(fee_rate, 16)
        assert 1000 <= fee_rate_value <= self.MAX_BUCKET_FEE_RATE
        return fee_rate_value

    def test_high_fee_transaction_keeps_fee_estimator_available(self):
        """
        TP-INT-TXPOOL-FEE-5248-001 [P0]

        PR #5248 user behavior: a high fee-rate transaction should not break
        WeightUnitsFlow fee estimation or normal tx-pool lifecycle.
        """
        tx_hash = self._submit_high_fee_transaction()
        self._assert_bounded_estimate("high_priority")
        assert self.node.getClient().tx_pool_info()["verify_queue_size"] == "0x0"

        tx_response = mine_tx_to_state(self.node.getClient(), tx_hash, "committed")
        assert tx_response["tx_status"]["status"] == "committed"
        tx_pool = self.node.getClient().get_raw_tx_pool(True)
        assert tx_hash not in tx_pool["pending"]
        assert tx_hash not in tx_pool["proposed"]
        self.did_pass = True

    def test_repeated_high_priority_estimates_remain_bounded_and_read_only(self):
        """
        TP-INT-TXPOOL-FEE-5248-002 [P1]

        Repeated estimator calls must stay bounded and deterministic without
        changing the chain or evicting the high-fee transaction.
        """
        tx_hash = self._submit_high_fee_transaction()
        tip_hash = self.node.getClient().get_tip_header()["hash"]

        estimates = [self._assert_bounded_estimate("high_priority") for _ in range(3)]
        assert len(set(estimates)) == 1

        assert self.node.getClient().get_tip_header()["hash"] == tip_hash
        tx_pool = self.node.getClient().get_raw_tx_pool(True)
        assert tx_hash in tx_pool["pending"]
        assert self.node.getClient().tx_pool_info()["verify_queue_size"] == "0x0"
        self.did_pass = True
