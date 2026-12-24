"""Legacy transaction proof indices regression tests on `light_dev_node`."""

import copy
from typing import Any, Dict, Iterator, List, Tuple

import pytest

from framework.config import ACCOUNT_PRIVATE_1
from framework.helper.tx_pool_builder import (
    DevGenesisContext,
    InputCell,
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
    LightNodeOptions,
    assert_jsonrpc_error,
    light_dev_node,
)
from framework.rpc import RPCClient
from framework.test_node import CkbNode

ProofEnv = Tuple[CkbNode, DevGenesisContext, List[InputCell]]


@pytest.fixture(scope="module", name="proof_node")
def fixture_proof_node(request: pytest.FixtureRequest) -> Iterator[ProofEnv]:
    """Lightweight dev node with pre-split UTXOs (replaces 1,100-block + ckb-cli)."""
    options = LightNodeOptions(
        name="rpc_transaction_proof_indices",
        premine_blocks=DEFAULT_PREMINE_BLOCKS,
        wait_indexer=False,
    )
    with light_dev_node(
        options=options, keep_logs_on_error=True, request=request
    ) as node:
        client = node.getClient()
        ctx = discover_dev_context(client)
        fee = 10_000
        slice_cap = 1_000 * SHANNON_PER_CKB
        slice_count = 4
        change_cap = ctx.account1_cell.capacity - slice_cap * slice_count - fee
        split_outputs = [
            OutputSpec(slice_cap, dict(ctx.account1_cell.lock))
            for _ in range(slice_count)
        ] + [OutputSpec(change_cap, dict(ctx.account1_cell.lock))]
        split_tx = build_transfer_tx(
            TxBuildParams(
                inputs=[ctx.account1_cell],
                fee=fee,
                outputs=split_outputs,
                cell_deps=[ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )
        split_hash = client.send_transaction(split_tx, "passthrough")
        mine_tx_to_state(client, split_hash, "committed")
        funding_cells = [
            make_output_cell_input(split_tx, idx) for idx in range(slice_count)
        ]
        yield (node, ctx, funding_cells)


class TestTransactionProofIndices:
    """Legacy `verify_transaction*_proof` indices validation on `light_dev_node`."""

    def test_verify_transaction_proof_rejects_empty_duplicate_and_oversized_indices(
        self, proof_node: ProofEnv
    ) -> None:
        """TP-INTEGRATION-RPC-PROOF-INDICES-001."""
        client, tx_hash, block = self._committed_transfer_context(proof_node)
        proof = client.get_transaction_proof([tx_hash], block["header"]["hash"])
        tx_count = len(block["transactions"])
        tx_index = proof["proof"]["indices"][0]

        assert client.verify_transaction_proof(copy.deepcopy(proof)) == [tx_hash]

        self._assert_invalid_params(
            client,
            "verify_transaction_proof",
            self._with_indices(proof, ["proof"], []),
        )
        self._assert_invalid_params(
            client,
            "verify_transaction_proof",
            self._with_indices(proof, ["proof"], [tx_index, tx_index]),
        )
        self._assert_invalid_params(
            client,
            "verify_transaction_proof",
            self._with_indices(
                proof,
                ["proof"],
                [hex(index) for index in range(tx_count + 1)],
            ),
        )

    def test_verify_transaction_and_witness_proof_rejects_empty_duplicate_and_oversized_indices(
        self, proof_node: ProofEnv
    ) -> None:
        """TP-INTEGRATION-RPC-PROOF-INDICES-002."""
        client, tx_hash, block = self._committed_transfer_context(proof_node)
        proof = client.get_transaction_and_witness_proof(
            [tx_hash], block["header"]["hash"]
        )
        tx_count = len(block["transactions"])
        tx_index = proof["transactions_proof"]["indices"][0]
        witness_index = proof["witnesses_proof"]["indices"][0]

        assert client.verify_transaction_and_witness_proof(copy.deepcopy(proof)) == [
            tx_hash
        ]

        for proof_key in ["transactions_proof", "witnesses_proof"]:
            self._assert_invalid_params(
                client,
                "verify_transaction_and_witness_proof",
                self._with_indices(proof, [proof_key], []),
            )

        self._assert_invalid_params(
            client,
            "verify_transaction_and_witness_proof",
            self._with_indices(proof, ["transactions_proof"], [tx_index, tx_index]),
        )
        self._assert_invalid_params(
            client,
            "verify_transaction_and_witness_proof",
            self._with_indices(
                proof, ["witnesses_proof"], [witness_index, witness_index]
            ),
        )

        oversized_indices = [hex(index) for index in range(tx_count + 1)]
        self._assert_invalid_params(
            client,
            "verify_transaction_and_witness_proof",
            self._with_indices(proof, ["transactions_proof"], oversized_indices),
        )
        self._assert_invalid_params(
            client,
            "verify_transaction_and_witness_proof",
            self._with_indices(proof, ["witnesses_proof"], oversized_indices),
        )

        mismatched_witness_index = hex((int(tx_index, 16) + 1) % tx_count)
        assert mismatched_witness_index != tx_index
        self._assert_invalid_params(
            client,
            "verify_transaction_and_witness_proof",
            self._with_indices(proof, ["witnesses_proof"], [mismatched_witness_index]),
        )

    @staticmethod
    def _committed_transfer_context(
        proof_env: ProofEnv,
    ) -> Tuple[RPCClient, str, Dict[str, Any]]:
        node, ctx, funding_cells = proof_env
        client = node.getClient()
        input_cell = funding_cells.pop(0)
        fee = 10_000
        transfer_cap = 140 * SHANNON_PER_CKB
        change_cap = input_cell.capacity - transfer_cap - fee
        tx = build_transfer_tx(
            TxBuildParams(
                inputs=[input_cell],
                fee=fee,
                outputs=[
                    OutputSpec(transfer_cap, dict(input_cell.lock)),
                    OutputSpec(change_cap, dict(input_cell.lock)),
                ],
                cell_deps=[ctx.secp256k1_dep_group],
                private_key=ACCOUNT_PRIVATE_1,
            )
        )
        tx_hash = client.send_transaction(tx, "passthrough")
        tx_resp = mine_tx_to_state(client, tx_hash, "committed")
        block = client.get_block(tx_resp["tx_status"]["block_hash"])

        assert len(block["transactions"]) > 1
        return client, tx_hash, block

    @staticmethod
    def _with_indices(
        proof: Dict[str, Any], proof_path: List[str], indices: List[str]
    ) -> Dict[str, Any]:
        modified = copy.deepcopy(proof)
        target = modified
        for key in proof_path:
            target = target[key]
        target["indices"] = indices
        return modified

    @staticmethod
    def _assert_invalid_params(
        client: RPCClient, method: str, proof_payload: Dict[str, Any]
    ) -> None:
        resp = client.call_full(method, [proof_payload])
        assert_jsonrpc_error(resp, -32602)
