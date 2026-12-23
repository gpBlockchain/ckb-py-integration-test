# pylint: disable=too-many-lines
"""Domain 1 (CHAIN) multi-view reconciler & independent math/crypto oracles.

Implements cross-RPC black-box reconciliation for `INV-CHAIN-01` .. `INV-CHAIN-14`
with zero circular self-verification. Reuses wire validators from
`framework.tx_pool_asserter` and crypto/Molecule primitives from
`framework.helper.chain_builder` & `framework.helper.tx_pool_builder`.
Adheres strictly to `.pylintrc` (`max-args=5`, `max-line-length=100`).
"""

from dataclasses import dataclass
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from framework.helper.chain_builder import (
    DAO_AR_SCALE,
    DaoFieldStats,
    HEADER_MOLECULE_BYTES,
    SHANNON_PER_CKB,
    ZERO_H256,
    calc_block_filter_hash,
    calc_cbmt_root,
    calc_dao_maximum_withdraw_oracle,
    calc_extra_hash,
    calc_header_hash,
    calc_proposals_hash,
    calc_transactions_root,
    calc_witness_hash,
    ckb_blake2b_hex,
    collect_block_filter_script_hashes,
    decode_gcs_filter,
    gcs_contains,
    occupied_capacity,
    pack_block,
    pack_header,
    reconstruct_cbmt_root,
    unpack_block,
    unpack_dao_field,
    unpack_epoch_number_with_fraction,
    unpack_header_208b,
)
from framework.tx_pool_asserter import (
    assert_raw_tx_pool_schema,
    assert_transaction_view_schema,
    assert_tx_schema,
    assert_wire_h256,
    assert_wire_hex_bytes,
    assert_wire_hex_uint,
)

U32_MAX = (1 << 32) - 1
U64_MAX = (1 << 64) - 1
U256_MAX = (1 << 256) - 1
SHANNONS_PER_BYTE = SHANNON_PER_CKB

_WIRE_PROPOSAL_SHORT_ID_RE = re.compile(r"\A0x[0-9a-f]{20}\Z")

HEADER_VIEW_KEYS = frozenset(
    (
        "version",
        "compact_target",
        "timestamp",
        "number",
        "epoch",
        "parent_hash",
        "transactions_root",
        "proposals_hash",
        "extra_hash",
        "dao",
        "nonce",
        "hash",
    )
)
UNCLE_BLOCK_VIEW_KEYS = frozenset(("header", "proposals"))
BLOCK_VIEW_BASE_KEYS = frozenset(("header", "uncles", "transactions", "proposals"))
BLOCK_VIEW_V1_KEYS = BLOCK_VIEW_BASE_KEYS | {"extension"}
BLOCK_WITH_CYCLES_KEYS = frozenset(("block", "cycles"))
BLOCK_FILTER_KEYS = frozenset(("data", "hash"))
LIVE_CELL_KEYS = frozenset(("status", "cell", "block_hash"))
VALID_LIVE_CELL_STATUSES = frozenset(("live", "unknown"))
CELL_INFO_KEYS = frozenset(("output", "data"))
CELL_OUTPUT_KEYS = frozenset(("capacity", "lock", "type"))
CELL_DATA_KEYS = frozenset(("content", "hash"))
SCRIPT_KEYS = frozenset(("code_hash", "hash_type", "args"))
MERKLE_PROOF_KEYS = frozenset(("indices", "lemmas"))
TX_PROOF_KEYS = frozenset(("block_hash", "witnesses_root", "proof"))
TX_AND_WITNESS_PROOF_KEYS = frozenset(
    ("block_hash", "transactions_proof", "witnesses_proof")
)
ECONOMIC_STATE_KEYS = frozenset(("issuance", "miner_reward", "txs_fee", "finalized_at"))
BLOCK_ISSUANCE_KEYS = frozenset(("primary", "secondary"))
MINER_REWARD_KEYS = frozenset(("primary", "secondary", "committed", "proposal"))
EPOCH_VIEW_KEYS = frozenset(("number", "start_number", "length", "compact_target"))
BLOCKCHAIN_INFO_KEYS = frozenset(
    (
        "chain",
        "median_time",
        "epoch",
        "difficulty",
        "is_initial_block_download",
        "alerts",
    )
)
CONSENSUS_KEYS = frozenset(
    (
        "id",
        "genesis_hash",
        "dao_type_hash",
        "secp256k1_blake160_sighash_all_type_hash",
        "secp256k1_blake160_multisig_all_type_hash",
        "initial_primary_epoch_reward",
        "secondary_epoch_reward",
        "max_uncles_num",
        "orphan_rate_target",
        "epoch_duration_target",
        "tx_proposal_window",
        "proposer_reward_ratio",
        "cellbase_maturity",
        "median_time_block_count",
        "max_block_cycles",
        "max_block_bytes",
        "block_version",
        "tx_version",
        "type_id_code_hash",
        "max_block_proposals_limit",
        "primary_epoch_reward_halving_interval",
        "permanent_difficulty_in_dummy",
        "hardfork_features",
        "softforks",
    )
)
DEPLOYMENTS_INFO_KEYS = frozenset(("hash", "epoch", "deployments"))
DEPLOYMENT_ENTRY_KEYS = frozenset(
    (
        "bit",
        "start",
        "timeout",
        "min_activation_epoch",
        "period",
        "threshold",
        "since",
        "state",
    )
)
VALID_DEPLOYMENT_STATES = frozenset(
    ("defined", "started", "locked_in", "active", "failed")
)
RFC0043_FIELDS = frozenset(
    ("bit", "start", "timeout", "min_activation_epoch", "period", "threshold")
)
BLOCK_TEMPLATE_KEYS = frozenset(
    (
        "version",
        "compact_target",
        "current_time",
        "number",
        "epoch",
        "parent_hash",
        "cycles_limit",
        "bytes_limit",
        "uncles_count_limit",
        "uncles",
        "transactions",
        "proposals",
        "cellbase",
        "work_id",
        "dao",
        "extension",
    )
)

__all__ = [
    "BLOCKCHAIN_INFO_KEYS",
    "BLOCK_FILTER_KEYS",
    "BLOCK_TEMPLATE_KEYS",
    "BLOCK_VIEW_BASE_KEYS",
    "BLOCK_VIEW_V1_KEYS",
    "BLOCK_WITH_CYCLES_KEYS",
    "CONSENSUS_KEYS",
    "ChainAsserter",
    "ChainReconcileOptions",
    "ChainSnapshot",
    "DAO_AR_SCALE",
    "DEPLOYMENTS_INFO_KEYS",
    "DEPLOYMENT_ENTRY_KEYS",
    "DaoFieldStats",
    "ECONOMIC_STATE_KEYS",
    "EPOCH_VIEW_KEYS",
    "EconomicOracleInputs",
    "HEADER_MOLECULE_BYTES",
    "HEADER_VIEW_KEYS",
    "LIVE_CELL_KEYS",
    "MERKLE_PROOF_KEYS",
    "SHANNONS_PER_BYTE",
    "TX_AND_WITNESS_PROOF_KEYS",
    "TX_PROOF_KEYS",
    "VALID_DEPLOYMENT_STATES",
    "VALID_LIVE_CELL_STATUSES",
    "assert_block_filter_schema",
    "assert_block_template_schema",
    "assert_block_view_schema",
    "assert_block_with_cycles_schema",
    "assert_blockchain_info_schema",
    "assert_consensus_schema",
    "assert_deployments_info_schema",
    "assert_economic_state_schema",
    "assert_epoch_view_schema",
    "assert_header_view_schema",
    "assert_live_cell_schema",
    "assert_merkle_proof_schema",
    "assert_transaction_proof_schema",
    "assert_tx_and_witness_proof_schema",
    "assert_uncle_block_view_schema",
    "assert_wire_bool",
    "assert_wire_h256",
    "assert_wire_hex_bytes",
    "assert_wire_hex_uint",
    "assert_wire_int",
    "assert_wire_proposal_short_id",
    "assert_wire_u256",
    "assert_wire_uint128",
    "calc_block_filter_hash",
    "calc_cbmt_root",
    "calc_dao_maximum_withdraw_oracle",
    "calc_economic_state_oracle",
    "calc_epoch_block_primary_reward",
    "calc_epoch_block_secondary_issuance",
    "calc_median_timestamp",
    "compact_to_difficulty",
    "difficulty_to_compact",
    "reconstruct_cbmt_root",
    "unpack_dao_field",
    "unpack_epoch_number_with_fraction",
]


# ---------------------------------------------------------------------------
# 1. Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChainSnapshot:  # pylint: disable=too-many-instance-attributes
    """Point-in-time multi-RPC snapshot of canonical chain state."""

    tip_number: int
    tip_header: Dict[str, Any]
    tip_hash_by_num: str
    current_epoch: Dict[str, Any]
    blockchain_info: Dict[str, Any]
    deployments_info: Dict[str, Any]
    consensus: Dict[str, Any]
    tip_median_time: Optional[int]
    tip_filter: Optional[Dict[str, Any]] = None


@dataclass(frozen=True)
class ChainReconcileOptions:
    """Controls optional checks in `ChainAsserter.assert_all` (keeps <= 5 args)."""

    check_filter_chain: bool = True
    check_molecule_v0: bool = True
    check_epoch_linear: bool = True
    check_median_window: bool = True
    sample_heights: Tuple[int, ...] = ()


@dataclass(frozen=True)
class EconomicOracleInputs:
    """Independent inputs to recompute `INV-CHAIN-08` `get_block_economic_state`."""

    block_number: int
    block_tx_fees: Tuple[int, ...]
    earliest_proposed_tx_fees: Tuple[int, ...]
    parent_dao: DaoFieldStats
    epoch_primary_reward: int
    epoch_secondary_issuance: int
    proposer_ratio: Tuple[int, int] = (4, 10)


# ---------------------------------------------------------------------------
# 2. Pure Wire Validators & Math Oracles
# ---------------------------------------------------------------------------


def assert_wire_uint128(value: Any, field_name: str) -> int:
    """Validate strict CKB `Uint128` wire encoding."""
    return assert_wire_hex_uint(value, field_name, max_bits=128)


def assert_wire_u256(value: Any, field_name: str) -> int:
    """Validate strict CKB `U256` wire encoding."""
    return assert_wire_hex_uint(value, field_name, max_bits=256)


def assert_wire_proposal_short_id(value: Any, field_name: str) -> str:
    """Validate strict 10-byte lowercase `ProposalShortId` (`\\A0x[0-9a-f]{20}\\Z`)."""
    assert isinstance(value, str) and _WIRE_PROPOSAL_SHORT_ID_RE.fullmatch(
        value
    ), f"{field_name}: invalid ProposalShortId: {value!r}"
    return value


def assert_wire_bool(value: Any, field_name: str) -> bool:
    """Validate strict JSON boolean."""
    assert isinstance(value, bool), f"{field_name}: expected bool, got {value!r}"
    return value


def assert_wire_int(
    value: Any, field_name: str, min_val: int = 0, max_val: Optional[int] = None
) -> int:
    """Validate strict bare JSON integer (rejecting `bool`)."""
    assert isinstance(value, int) and not isinstance(
        value, bool
    ), f"{field_name}: expected int, got {value!r}"
    assert value >= min_val, f"{field_name}: {value} < {min_val}"
    if max_val is not None:
        assert value <= max_val, f"{field_name}: {value} > {max_val}"
    return value


def compact_to_difficulty(compact_target: int) -> int:
    """Independent CKB `compact_to_difficulty` (`INV-CHAIN-11`)."""
    exponent = compact_target >> 24
    mantissa = compact_target & 0x00FFFFFF
    if exponent <= 3:
        target = mantissa >> (8 * (3 - exponent))
    else:
        target = mantissa << (8 * (exponent - 3))
    if target <= 1:
        return U256_MAX
    return (1 << 256) // target


def difficulty_to_compact(difficulty: int) -> int:
    """Independent CKB `difficulty_to_compact` inverse oracle."""
    if difficulty <= 0:
        raise ValueError(f"difficulty must be > 0, got {difficulty}")
    target = (1 << 256) // difficulty
    if target == 0:
        return 0
    bits = target.bit_length()
    exponent = (bits + 7) // 8
    if exponent <= 3:
        mantissa = target << (8 * (3 - exponent))
    else:
        mantissa = target >> (8 * (exponent - 3))
    return (exponent << 24) | (mantissa & 0x00FFFFFF)


def calc_median_timestamp(timestamps: Sequence[int]) -> int:
    """Independent `INV-CHAIN-12` median = `sorted(ts)[len >> 1]` (upper-middle)."""
    assert timestamps, "timestamps must be non-empty"
    ordered = sorted(timestamps)
    return ordered[len(ordered) >> 1]


def calc_epoch_block_primary_reward(
    initial_primary_epoch_reward: int,
    halving_interval: int,
    epoch_info: Tuple[int, int, int],
) -> int:
    """Compute exact `epoch_ext.block_reward(N)` (`epoch_num, length, idx_in_epoch`)."""
    epoch_num, epoch_len, idx_in_epoch = epoch_info
    halvings = epoch_num // halving_interval if halving_interval > 0 else 0
    epoch_reward = 0 if halvings >= 64 else (initial_primary_epoch_reward >> halvings)
    base, rem = divmod(epoch_reward, epoch_len)
    return base + (1 if idx_in_epoch < rem else 0)


def calc_epoch_block_secondary_issuance(
    secondary_epoch_reward: int, epoch_len: int, idx_in_epoch: int
) -> int:
    """Compute exact `epoch_ext.secondary_block_issuance(N, secondary_epoch_reward)`."""
    base, rem = divmod(secondary_epoch_reward, epoch_len)
    return base + (1 if idx_in_epoch < rem else 0)


def calc_economic_state_oracle(inp: EconomicOracleInputs) -> Dict[str, int]:
    """Independent `INV-CHAIN-08` per-tx 40/60 rounding & secondary reward oracle."""
    numer, denom = inp.proposer_ratio
    committed = sum(fee - (fee * numer) // denom for fee in inp.block_tx_fees)
    proposal = sum((fee * numer) // denom for fee in inp.earliest_proposed_tx_fees)
    secondary_miner = (
        inp.epoch_secondary_issuance * inp.parent_dao.u_occupied
    ) // inp.parent_dao.c_total
    return {
        "primary": inp.epoch_primary_reward,
        "secondary": secondary_miner,
        "committed": committed,
        "proposal": proposal,
        "txs_fee": sum(inp.block_tx_fees),
        "total_cellbase": (
            inp.epoch_primary_reward + secondary_miner + committed + proposal
        ),
    }


# ---------------------------------------------------------------------------
# 3. Strict Schema Validators (All errors raise AssertionError)
# ---------------------------------------------------------------------------


def _assert_script_schema(script: Any, label: str) -> Dict[str, str]:
    assert isinstance(script, dict), f"{label} must be dict: {script!r}"
    assert (
        set(script.keys()) == SCRIPT_KEYS
    ), f"{label} keys mismatch: {sorted(script.keys())}"
    assert_wire_h256(script["code_hash"], f"{label}.code_hash")
    hash_type = script["hash_type"]
    assert isinstance(hash_type, str) and hash_type in (
        "data",
        "type",
        "data1",
        "data2",
    ), f"{label}.hash_type invalid: {hash_type!r}"
    assert_wire_hex_bytes(script["args"], f"{label}.args")
    return script


def _assert_rational_schema(obj: Any, label: str) -> Tuple[int, int]:
    assert isinstance(obj, dict) and set(obj.keys()) == {
        "numer",
        "denom",
    }, f"{label} must be Rational {{numer, denom}}: {obj!r}"
    numer = assert_wire_u256(obj["numer"], f"{label}.numer")
    denom = assert_wire_u256(obj["denom"], f"{label}.denom")
    assert denom > 0, f"{label}.denom must be > 0"
    return numer, denom


def assert_header_view_schema(
    header: Any, expected_hash: Optional[str] = None
) -> Dict[str, Any]:
    """Validate CKB `HeaderView` exact 12 keys and strict wire encodings."""
    assert isinstance(header, dict), f"HeaderView must be dict: {header!r}"
    assert (
        set(header.keys()) == HEADER_VIEW_KEYS
    ), f"HeaderView keys mismatch: {sorted(header.keys())}"
    assert_wire_hex_uint(header["version"], "header.version", max_bits=32)
    assert_wire_hex_uint(header["compact_target"], "header.compact_target", max_bits=32)
    assert_wire_hex_uint(header["timestamp"], "header.timestamp")
    assert_wire_hex_uint(header["number"], "header.number")
    assert_wire_hex_uint(header["epoch"], "header.epoch")
    for h_field in (
        "parent_hash",
        "transactions_root",
        "proposals_hash",
        "extra_hash",
        "dao",
        "hash",
    ):
        assert_wire_h256(header[h_field], f"header.{h_field}")
    assert_wire_uint128(header["nonce"], "header.nonce")
    if expected_hash is not None:
        assert (
            header["hash"] == expected_hash.lower()
        ), f"HeaderView hash mismatch: {header['hash']} != {expected_hash.lower()}"
    return header


def assert_uncle_block_view_schema(uncle: Any) -> Dict[str, Any]:
    """Validate `UncleBlockView` exact 2 keys (`header`, `proposals`)."""
    assert isinstance(uncle, dict), f"UncleBlockView must be dict: {uncle!r}"
    assert (
        set(uncle.keys()) == UNCLE_BLOCK_VIEW_KEYS
    ), f"UncleBlockView keys mismatch: {sorted(uncle.keys())}"
    assert_header_view_schema(uncle["header"])
    props = uncle["proposals"]
    assert isinstance(props, list), f"uncle.proposals must be list: {props!r}"
    for pid in props:
        assert_wire_proposal_short_id(pid, "uncle.proposals[]")
    return uncle


def assert_block_view_schema(
    block: Any, expected_hash: Optional[str] = None
) -> Dict[str, Any]:
    """Validate `BlockView` (4 keys without extension, or 5 keys with extension)."""
    assert isinstance(block, dict), f"BlockView must be dict: {block!r}"
    keys = set(block.keys())
    assert keys in (
        BLOCK_VIEW_BASE_KEYS,
        BLOCK_VIEW_V1_KEYS,
    ), f"BlockView keys mismatch: {sorted(keys)}"
    assert_header_view_schema(block["header"], expected_hash=expected_hash)
    assert isinstance(block["uncles"], list), "block.uncles must be list"
    for uncle in block["uncles"]:
        assert_uncle_block_view_schema(uncle)
    txs = block["transactions"]
    assert isinstance(txs, list) and txs, "block.transactions must be non-empty list"
    for tx_obj in txs:
        assert_transaction_view_schema(tx_obj)
    props = block["proposals"]
    assert isinstance(props, list), "block.proposals must be list"
    for pid in props:
        assert_wire_proposal_short_id(pid, "block.proposals[]")
    if "extension" in block:
        assert_wire_hex_bytes(block["extension"], "block.extension")
    return block


def assert_block_with_cycles_schema(resp: Any) -> Dict[str, Any]:
    """Validate `BlockWithCyclesResponse` exact 2 keys (`block`, `cycles`)."""
    assert isinstance(resp, dict), f"BlockWithCycles must be dict: {resp!r}"
    assert (
        set(resp.keys()) == BLOCK_WITH_CYCLES_KEYS
    ), f"BlockWithCycles keys mismatch: {sorted(resp.keys())}"
    blk = resp["block"]
    if isinstance(blk, dict):
        assert_block_view_schema(blk)
    elif isinstance(blk, str):
        assert_wire_hex_bytes(blk, "block_with_cycles.block")
    else:
        raise AssertionError(f"Invalid block_with_cycles.block type: {blk!r}")
    cycles = resp["cycles"]
    if cycles is not None:
        assert isinstance(cycles, list), f"cycles must be list or None: {cycles!r}"
        for cyc in cycles:
            assert_wire_hex_uint(cyc, "block_with_cycles.cycles[]")
    return resp


def assert_block_filter_schema(flt: Any) -> Dict[str, Any]:
    """Validate `BlockFilter` exact 2 keys (`data`, `hash`)."""
    assert isinstance(flt, dict), f"BlockFilter must be dict: {flt!r}"
    assert (
        set(flt.keys()) == BLOCK_FILTER_KEYS
    ), f"BlockFilter keys mismatch: {sorted(flt.keys())}"
    assert_wire_hex_bytes(flt["data"], "block_filter.data")
    assert_wire_h256(flt["hash"], "block_filter.hash")
    return flt


def assert_live_cell_schema(resp: Any) -> Dict[str, Any]:
    """Validate `CellWithStatus` exact 3 keys (`status`, `cell`, `block_hash`)."""
    assert isinstance(resp, dict), f"CellWithStatus must be dict: {resp!r}"
    assert (
        set(resp.keys()) == LIVE_CELL_KEYS
    ), f"CellWithStatus keys mismatch: {sorted(resp.keys())}"
    status = resp["status"]
    assert (
        isinstance(status, str) and status in VALID_LIVE_CELL_STATUSES
    ), f"Invalid CellWithStatus.status (must be live/unknown): {status!r}"
    if status == "unknown":
        assert resp["cell"] is None, f"unknown cell must be None: {resp!r}"
        assert resp["block_hash"] is None, f"unknown block_hash must be None: {resp!r}"
        return resp
    if resp["block_hash"] is not None:
        assert_wire_h256(resp["block_hash"], "live_cell.block_hash")
    cell = resp["cell"]
    assert (
        isinstance(cell, dict) and set(cell.keys()) == CELL_INFO_KEYS
    ), f"live_cell.cell invalid: {cell!r}"
    output = cell["output"]
    assert (
        isinstance(output, dict) and set(output.keys()) == CELL_OUTPUT_KEYS
    ), f"live_cell.cell.output invalid: {output!r}"
    assert_wire_hex_uint(output["capacity"], "live_cell.output.capacity")
    _assert_script_schema(output["lock"], "live_cell.output.lock")
    if output["type"] is not None:
        _assert_script_schema(output["type"], "live_cell.output.type")
    data = cell["data"]
    if data is not None:
        assert (
            isinstance(data, dict) and set(data.keys()) == CELL_DATA_KEYS
        ), f"live_cell.cell.data invalid: {data!r}"
        assert_wire_hex_bytes(data["content"], "live_cell.data.content")
        assert_wire_h256(data["hash"], "live_cell.data.hash")
    return resp


def assert_merkle_proof_schema(proof: Any, label: str = "proof") -> Dict[str, Any]:
    """Validate `MerkleProof` exact 2 keys (`indices`, `lemmas`)."""
    assert isinstance(proof, dict), f"{label} must be dict: {proof!r}"
    assert (
        set(proof.keys()) == MERKLE_PROOF_KEYS
    ), f"{label} keys mismatch: {sorted(proof.keys())}"
    assert isinstance(proof["indices"], list), f"{label}.indices must be list"
    assert isinstance(proof["lemmas"], list), f"{label}.lemmas must be list"
    for idx in proof["indices"]:
        assert_wire_hex_uint(idx, f"{label}.indices[]", max_bits=32)
    for lemma in proof["lemmas"]:
        assert_wire_h256(lemma, f"{label}.lemmas[]")
    return proof


def assert_transaction_proof_schema(resp: Any) -> Dict[str, Any]:
    """Validate `TransactionProof` exact 3 keys (`block_hash`, `witnesses_root`, `proof`)."""
    assert isinstance(resp, dict), f"TransactionProof must be dict: {resp!r}"
    assert (
        set(resp.keys()) == TX_PROOF_KEYS
    ), f"TransactionProof keys mismatch: {sorted(resp.keys())}"
    assert_wire_h256(resp["block_hash"], "tx_proof.block_hash")
    assert_wire_h256(resp["witnesses_root"], "tx_proof.witnesses_root")
    assert_merkle_proof_schema(resp["proof"], "tx_proof.proof")
    return resp


def assert_tx_and_witness_proof_schema(resp: Any) -> Dict[str, Any]:
    """Validate `TransactionAndWitnessProof` exact 3 keys."""
    assert isinstance(resp, dict), f"TransactionAndWitnessProof must be dict: {resp!r}"
    assert (
        set(resp.keys()) == TX_AND_WITNESS_PROOF_KEYS
    ), f"TransactionAndWitnessProof keys mismatch: {sorted(resp.keys())}"
    assert_wire_h256(resp["block_hash"], "tx_w_proof.block_hash")
    assert_merkle_proof_schema(
        resp["transactions_proof"], "tx_w_proof.transactions_proof"
    )
    assert_merkle_proof_schema(resp["witnesses_proof"], "tx_w_proof.witnesses_proof")
    return resp


def assert_economic_state_schema(resp: Any) -> Dict[str, Any]:
    """Validate `BlockEconomicState` exact 4 top keys and nested objects."""
    assert isinstance(resp, dict), f"BlockEconomicState must be dict: {resp!r}"
    assert (
        set(resp.keys()) == ECONOMIC_STATE_KEYS
    ), f"BlockEconomicState keys mismatch: {sorted(resp.keys())}"
    issuance = resp["issuance"]
    assert (
        isinstance(issuance, dict) and set(issuance.keys()) == BLOCK_ISSUANCE_KEYS
    ), f"economic_state.issuance invalid: {issuance!r}"
    for key in BLOCK_ISSUANCE_KEYS:
        assert_wire_hex_uint(issuance[key], f"issuance.{key}")
    reward = resp["miner_reward"]
    assert (
        isinstance(reward, dict) and set(reward.keys()) == MINER_REWARD_KEYS
    ), f"economic_state.miner_reward invalid: {reward!r}"
    for key in MINER_REWARD_KEYS:
        assert_wire_hex_uint(reward[key], f"miner_reward.{key}")
    assert_wire_hex_uint(resp["txs_fee"], "economic_state.txs_fee")
    assert_wire_h256(resp["finalized_at"], "economic_state.finalized_at")
    return resp


def assert_epoch_view_schema(resp: Any) -> Dict[str, Any]:
    """Validate `EpochView` exact 4 keys."""
    assert isinstance(resp, dict), f"EpochView must be dict: {resp!r}"
    assert (
        set(resp.keys()) == EPOCH_VIEW_KEYS
    ), f"EpochView keys mismatch: {sorted(resp.keys())}"
    assert_wire_hex_uint(resp["number"], "epoch.number")
    assert_wire_hex_uint(resp["start_number"], "epoch.start_number")
    assert_wire_hex_uint(resp["length"], "epoch.length")
    assert_wire_hex_uint(resp["compact_target"], "epoch.compact_target", max_bits=32)
    return resp


def assert_blockchain_info_schema(resp: Any) -> Dict[str, Any]:
    """Validate `ChainInfo` (`get_blockchain_info`) exact 6 keys."""
    assert isinstance(resp, dict), f"ChainInfo must be dict: {resp!r}"
    assert (
        set(resp.keys()) == BLOCKCHAIN_INFO_KEYS
    ), f"ChainInfo keys mismatch: {sorted(resp.keys())}"
    assert (
        isinstance(resp["chain"], str) and resp["chain"]
    ), "chain must be non-empty str"
    assert_wire_hex_uint(resp["median_time"], "blockchain_info.median_time")
    assert_wire_hex_uint(resp["epoch"], "blockchain_info.epoch")
    assert_wire_u256(resp["difficulty"], "blockchain_info.difficulty")
    assert_wire_bool(
        resp["is_initial_block_download"], "blockchain_info.is_initial_block_download"
    )
    assert isinstance(resp["alerts"], list), "blockchain_info.alerts must be list"
    return resp


def _assert_softfork_entry(name: str, entry: Any) -> None:
    assert isinstance(entry, dict), f"softforks[{name}] must be dict: {entry!r}"
    status = entry.get("status")
    assert isinstance(status, str) and status in (
        "buried",
        "rfc0043",
    ), f"softforks[{name}].status invalid: {status!r}"
    if status == "buried":
        assert set(entry.keys()) == {"status", "active", "epoch"}
        assert_wire_bool(entry["active"], f"softforks[{name}].active")
        assert_wire_hex_uint(entry["epoch"], f"softforks[{name}].epoch")
        return
    assert set(entry.keys()) == {"status", "rfc0043"}
    rfc = entry["rfc0043"]
    assert (
        isinstance(rfc, dict) and set(rfc.keys()) == RFC0043_FIELDS
    ), f"softforks[{name}].rfc0043 invalid: {rfc!r}"
    assert_wire_int(rfc["bit"], f"softforks[{name}].bit", 0, 28)
    for k in ("start", "timeout", "min_activation_epoch", "period"):
        assert_wire_hex_uint(rfc[k], f"softforks[{name}].{k}")
    _assert_rational_schema(rfc["threshold"], f"softforks[{name}].threshold")


def assert_consensus_schema(resp: Any) -> Dict[str, Any]:
    """Validate `Consensus` (`get_consensus`) exact 24 keys and nested types."""
    assert isinstance(resp, dict), f"Consensus must be dict: {resp!r}"
    assert (
        set(resp.keys()) == CONSENSUS_KEYS
    ), f"Consensus keys mismatch: {sorted(resp.keys())}"
    assert isinstance(resp["id"], str) and resp["id"], "consensus.id must be non-empty"
    for h_key in ("genesis_hash", "dao_type_hash", "type_id_code_hash"):
        assert_wire_h256(resp[h_key], f"consensus.{h_key}")
    for opt_h in (
        "secp256k1_blake160_sighash_all_type_hash",
        "secp256k1_blake160_multisig_all_type_hash",
    ):
        if resp[opt_h] is not None:
            assert_wire_h256(resp[opt_h], f"consensus.{opt_h}")
    for u64_key in (
        "initial_primary_epoch_reward",
        "secondary_epoch_reward",
        "max_uncles_num",
        "epoch_duration_target",
        "cellbase_maturity",
        "median_time_block_count",
        "max_block_cycles",
        "max_block_bytes",
        "max_block_proposals_limit",
        "primary_epoch_reward_halving_interval",
    ):
        assert_wire_hex_uint(resp[u64_key], f"consensus.{u64_key}")
    assert_wire_hex_uint(resp["block_version"], "consensus.block_version", max_bits=32)
    assert_wire_hex_uint(resp["tx_version"], "consensus.tx_version", max_bits=32)
    _assert_rational_schema(resp["orphan_rate_target"], "consensus.orphan_rate_target")
    _assert_rational_schema(
        resp["proposer_reward_ratio"], "consensus.proposer_reward_ratio"
    )
    win = resp["tx_proposal_window"]
    assert isinstance(win, dict) and set(win.keys()) == {
        "closest",
        "farthest",
    }, f"tx_proposal_window invalid: {win!r}"
    assert_wire_hex_uint(win["closest"], "tx_proposal_window.closest")
    assert_wire_hex_uint(win["farthest"], "tx_proposal_window.farthest")
    assert_wire_bool(
        resp["permanent_difficulty_in_dummy"], "consensus.permanent_difficulty_in_dummy"
    )
    hfs = resp["hardfork_features"]
    assert (
        isinstance(hfs, list) and len(hfs) == 9
    ), f"hardfork_features must be 9-item list: {hfs!r}"
    for item in hfs:
        assert isinstance(item, dict) and set(item.keys()) == {"rfc", "epoch_number"}
        assert isinstance(item["rfc"], str) and item["rfc"]
        if item["epoch_number"] is not None:
            assert_wire_hex_uint(item["epoch_number"], "hardfork.epoch_number")
    softforks = resp["softforks"]
    assert isinstance(softforks, dict), f"softforks must be dict: {softforks!r}"
    for name, entry in softforks.items():
        assert isinstance(name, str)
        _assert_softfork_entry(name, entry)
    return resp


def assert_deployments_info_schema(resp: Any) -> Dict[str, Any]:
    """Validate `DeploymentsInfo` exact 3 keys and each 8-key `DeploymentInfo`."""
    assert isinstance(resp, dict), f"DeploymentsInfo must be dict: {resp!r}"
    assert (
        set(resp.keys()) == DEPLOYMENTS_INFO_KEYS
    ), f"DeploymentsInfo keys mismatch: {sorted(resp.keys())}"
    assert_wire_h256(resp["hash"], "deployments_info.hash")
    assert_wire_hex_uint(resp["epoch"], "deployments_info.epoch")
    depls = resp["deployments"]
    assert isinstance(depls, dict), f"deployments must be dict: {depls!r}"
    for name, item in depls.items():
        assert isinstance(name, str)
        assert (
            isinstance(item, dict) and set(item.keys()) == DEPLOYMENT_ENTRY_KEYS
        ), f"deployments[{name}] keys mismatch: {item!r}"
        assert_wire_int(item["bit"], f"deployments[{name}].bit", 0, 28)
        for u_key in ("start", "timeout", "min_activation_epoch", "period", "since"):
            assert_wire_hex_uint(item[u_key], f"deployments[{name}].{u_key}")
        _assert_rational_schema(item["threshold"], f"deployments[{name}].threshold")
        state = item["state"]
        assert (
            isinstance(state, str) and state in VALID_DEPLOYMENT_STATES
        ), f"deployments[{name}].state invalid: {state!r}"
    return resp


def assert_block_template_schema(resp: Any) -> Dict[str, Any]:
    """Validate `BlockTemplate` exact 16 keys and core field wire encodings."""
    assert isinstance(resp, dict), f"BlockTemplate must be dict: {resp!r}"
    assert (
        set(resp.keys()) == BLOCK_TEMPLATE_KEYS
    ), f"BlockTemplate keys mismatch: {sorted(resp.keys())}"
    assert_wire_hex_uint(resp["version"], "template.version", max_bits=32)
    assert_wire_hex_uint(resp["compact_target"], "template.compact_target", max_bits=32)
    for key in (
        "current_time",
        "number",
        "epoch",
        "cycles_limit",
        "bytes_limit",
        "uncles_count_limit",
        "work_id",
    ):
        assert_wire_hex_uint(resp[key], f"template.{key}")
    assert_wire_h256(resp["parent_hash"], "template.parent_hash")
    assert_wire_h256(resp["dao"], "template.dao")
    if resp["extension"] is not None:
        assert_wire_hex_bytes(resp["extension"], "template.extension")
    for list_key in ("uncles", "transactions", "proposals"):
        assert isinstance(resp[list_key], list), f"template.{list_key} must be list"
    for pid in resp["proposals"]:
        assert_wire_proposal_short_id(pid, "template.proposals[]")
    assert isinstance(resp["cellbase"], dict), "template.cellbase must be dict"
    assert_wire_h256(resp["cellbase"].get("hash"), "template.cellbase.hash")
    return resp


# ---------------------------------------------------------------------------
# 4. Molecule Cross-Check Helpers
# ---------------------------------------------------------------------------


def _assert_header_v0_matches_v1(
    v0_hex: Any, v1_header: Dict[str, Any], label: str
) -> bytes:
    raw = assert_wire_hex_bytes(v0_hex, f"{label}.v0")
    assert (
        len(raw) == HEADER_MOLECULE_BYTES
    ), f"{label}: expected 208B struct Header, got {len(raw)}B"
    try:
        decoded = unpack_header_208b(raw, include_hash=True)
        repacked = pack_header(decoded)
    except (ValueError, KeyError, TypeError) as exc:
        raise AssertionError(f"{label}: invalid 208B Header molecule: {exc}") from exc
    assert repacked == raw, f"{label}: 208B Header round-trip mismatch"
    assert decoded == v1_header, f"{label}: decoded 208B Header != v1 HeaderView"
    assert (
        ckb_blake2b_hex(raw) == v1_header["hash"]
    ), f"{label}: blake2b_256(208B) != header.hash"
    return raw


def _assert_block_v0_matches_v2(
    v0_hex: Any, v2_block: Dict[str, Any], label: str
) -> bytes:
    raw = assert_wire_hex_bytes(v0_hex, f"{label}.v0")
    assert raw, f"{label}: empty Block v=0 bytes"
    try:
        decoded = unpack_block(raw, include_hashes=True)
        repacked = pack_block(decoded)
    except (ValueError, KeyError, TypeError) as exc:
        raise AssertionError(f"{label}: invalid Block/BlockV1 molecule: {exc}") from exc
    assert repacked == raw, f"{label}: Block/BlockV1 round-trip mismatch"
    assert decoded == v2_block, f"{label}: decoded Block v=0 != v=2 BlockView"
    return raw


def _assert_block_header_commitments(block_v2: Dict[str, Any], label: str) -> None:
    hdr = block_v2["header"]
    try:
        calc_hash = calc_header_hash(hdr)
        calc_tx_root = calc_transactions_root(block_v2["transactions"])
        calc_prop_hash = calc_proposals_hash(block_v2["proposals"])
        calc_ext_hash = calc_extra_hash(block_v2["uncles"], block_v2.get("extension"))
    except (ValueError, KeyError, TypeError) as exc:
        raise AssertionError(
            f"{label}: failed computing independent header commitments: {exc}"
        ) from exc
    assert calc_hash == hdr["hash"], f"{label}: header.hash mismatch"
    assert (
        calc_tx_root == hdr["transactions_root"]
    ), f"{label}: header.transactions_root mismatch"
    assert (
        calc_prop_hash == hdr["proposals_hash"]
    ), f"{label}: header.proposals_hash mismatch"
    assert calc_ext_hash == hdr["extra_hash"], f"{label}: header.extra_hash mismatch"


# ---------------------------------------------------------------------------
# 5. Domain 1 Multi-View Reconciler (`ChainAsserter`)
# ---------------------------------------------------------------------------


class ChainAsserter:  # pylint: disable=too-many-public-methods
    """Domain 1 multi-view reconciler verifying `INV-CHAIN-01` .. `INV-CHAIN-14`."""

    def __init__(self, rpc_client: Any) -> None:
        self.rpc = rpc_client

    def capture(self) -> ChainSnapshot:
        """Capture canonical chain snapshot across Chain & Stats RPCs."""
        tip_num = self.rpc.get_tip_block_number()
        assert (
            isinstance(tip_num, int) and tip_num >= 0
        ), f"Invalid get_tip_block_number: {tip_num!r}"
        tip_header = assert_header_view_schema(self.rpc.get_tip_header("0x1"))
        tip_hash_by_num = assert_wire_h256(
            self.rpc.get_block_hash(hex(tip_num)), "tip_hash_by_num"
        )
        current_epoch = assert_epoch_view_schema(self.rpc.get_current_epoch())
        blockchain_info = assert_blockchain_info_schema(self.rpc.get_blockchain_info())
        deployments_info = assert_deployments_info_schema(
            self.rpc.get_deployments_info()
        )
        consensus = assert_consensus_schema(self.rpc.get_consensus())
        raw_median = self.rpc.get_block_median_time(tip_header["hash"])
        tip_median = (
            assert_wire_hex_uint(raw_median, "tip_median_time")
            if raw_median is not None
            else None
        )
        tip_filter = self.rpc.get_block_filter(tip_header["hash"])
        if tip_filter is not None:
            assert_block_filter_schema(tip_filter)
        return ChainSnapshot(
            tip_number=tip_num,
            tip_header=tip_header,
            tip_hash_by_num=tip_hash_by_num,
            current_epoch=current_epoch,
            blockchain_info=blockchain_info,
            deployments_info=deployments_info,
            consensus=consensus,
            tip_median_time=tip_median,
            tip_filter=tip_filter,
        )

    def assert_all(
        self,
        snap: ChainSnapshot,
        options: Optional[ChainReconcileOptions] = None,
    ) -> None:
        """Verify `INV-CHAIN-01`, `04`, `05`, `10`, `11`, `12`, `13` at quiescent state."""
        opts = options or ChainReconcileOptions()
        heights = (
            list(opts.sample_heights)
            if opts.sample_heights
            else sorted({0, snap.tip_number})
        )
        self.assert_inv_chain_01_05_headers_and_blocks(
            snap, heights, check_molecule_v0=opts.check_molecule_v0
        )
        if opts.check_filter_chain and snap.tip_filter is not None:
            self.assert_inv_chain_04_filter_chain(heights)
        self.assert_inv_chain_10_epochs(snap, linear_only=opts.check_epoch_linear)
        self.assert_inv_chain_11_blockchain_info(snap)
        if opts.check_median_window:
            self.assert_inv_chain_12_median_time(snap.tip_header["hash"])
        self.assert_inv_chain_13_consensus_and_deployments(snap)

    def _assert_height_headers_and_blocks(
        self,
        height: int,
        tip_info: Tuple[int, Dict[str, Any], Optional[str]],
        check_molecule_v0: bool,
    ) -> None:
        tip_num, tip_hdr, tip_v0 = tip_info
        h_hex = hex(height)
        blk_hash = assert_wire_h256(
            self.rpc.get_block_hash(h_hex), f"block_hash[{height}]"
        )
        hdr_by_hash = assert_header_view_schema(
            self.rpc.get_header(blk_hash, "0x1"), blk_hash
        )
        hdr_by_num = assert_header_view_schema(
            self.rpc.get_header_by_number(h_hex, "0x1"), blk_hash
        )
        blk_by_hash = assert_block_view_schema(
            self.rpc.get_block(blk_hash, "0x2", False), blk_hash
        )
        blk_by_num = assert_block_view_schema(
            self.rpc.get_block_by_number(h_hex, "0x2", False), blk_hash
        )
        assert hdr_by_hash == hdr_by_num == blk_by_hash["header"]
        assert blk_by_hash == blk_by_num
        if height == tip_num:
            assert hdr_by_hash == tip_hdr
        _assert_block_header_commitments(blk_by_hash, f"block[{height}]")
        if not check_molecule_v0:
            return
        hdr_v0 = self.rpc.get_header(blk_hash, "0x0")
        assert hdr_v0 == self.rpc.get_header_by_number(h_hex, "0x0")
        if height == tip_num:
            assert hdr_v0 == tip_v0
        _assert_header_v0_matches_v1(hdr_v0, hdr_by_hash, f"hdr[{height}]")
        blk_v0 = self.rpc.get_block(blk_hash, "0x0", False)
        assert blk_v0 == self.rpc.get_block_by_number(h_hex, "0x0", False)
        _assert_block_v0_matches_v2(blk_v0, blk_by_hash, f"blk[{height}]")

    def assert_inv_chain_01_05_headers_and_blocks(
        self,
        snap: ChainSnapshot,
        heights: Sequence[int],
        check_molecule_v0: bool = True,
    ) -> None:
        """Verify `INV-CHAIN-01` & `INV-CHAIN-05` across headers, blocks & `v=0`."""
        tip_hdr = assert_header_view_schema(snap.tip_header)
        assert int(tip_hdr["number"], 16) == snap.tip_number
        assert tip_hdr["hash"] == snap.tip_hash_by_num
        assert (
            self.rpc.get_block_hash(hex(snap.tip_number + 1)) is None
        ), "get_block_hash(tip + 1) must be None"
        gen_hash = assert_wire_h256(self.rpc.get_block_hash("0x0"), "genesis_hash")
        assert gen_hash == snap.consensus["genesis_hash"]

        tip_v0 = self.rpc.get_tip_header("0x0") if check_molecule_v0 else None
        if tip_v0 is not None:
            _assert_header_v0_matches_v1(tip_v0, tip_hdr, "tip_header")
        tip_info = (snap.tip_number, tip_hdr, tip_v0)
        for height in heights:
            self._assert_height_headers_and_blocks(height, tip_info, check_molecule_v0)

    def assert_inv_chain_02_cycles_and_dao(
        self, block_hash: str, expect_no_verify: bool = False
    ) -> None:
        """Verify `INV-CHAIN-02`: `with_cycles=True` <-> `get_transaction.cycles`."""
        bwc = assert_block_with_cycles_schema(
            self.rpc.get_block(block_hash, "0x2", True)
        )
        block = assert_block_view_schema(bwc["block"], block_hash)
        blk_num_hex = block["header"]["number"]
        blk_num = int(blk_num_hex, 16)
        bwc_by_num = assert_block_with_cycles_schema(
            self.rpc.get_block_by_number(blk_num_hex, "0x2", True)
        )
        assert (
            bwc_by_num == bwc
        ), "get_block vs get_block_by_number with_cycles mismatch"
        bwc_v0 = assert_block_with_cycles_schema(
            self.rpc.get_block(block_hash, "0x0", True)
        )
        assert bwc_v0["cycles"] == bwc["cycles"], "v=0 vs v=2 cycles mismatch"
        _assert_block_v0_matches_v2(bwc_v0["block"], block, f"blk_cycles[{blk_num}]")

        txs = block["transactions"]
        cycles = bwc["cycles"]
        if expect_no_verify:
            assert cycles is None, f"no-verify block must have cycles=None: {cycles!r}"
        elif blk_num == 0:
            assert cycles == [], f"genesis block cycles must be []: {cycles!r}"
        else:
            assert (
                isinstance(cycles, list) and len(cycles) == len(txs) - 1
            ), f"cycles length mismatch: {cycles!r} vs {len(txs) - 1}"
        for tx_idx, tx_obj in enumerate(txs):
            tx_h = tx_obj["hash"]
            resp = assert_tx_schema(self.rpc.get_transaction(tx_h, "0x2", False))
            assert resp["tx_status"]["status"] == "committed"
            assert resp["tx_status"]["block_hash"] == block_hash
            assert resp["tx_status"]["block_number"] == blk_num_hex
            assert int(resp["tx_status"]["tx_index"], 16) == tx_idx
            assert resp["transaction"] == tx_obj
            if expect_no_verify or tx_idx == 0 or blk_num == 0:
                assert resp["cycles"] is None, f"tx[{tx_idx}] cycles must be None"
            else:
                assert cycles is not None and resp["cycles"] == cycles[tx_idx - 1]

    def assert_inv_chain_03_fork_isolation(
        self, fork_hash: str, fork_only_txs: Sequence[str] = ()
    ) -> Dict[str, Any]:
        """Verify `INV-CHAIN-03`: fork block isolated from all canonical RPCs."""
        fork_v2 = assert_block_view_schema(
            self.rpc.get_fork_block(fork_hash, "0x2"), fork_hash
        )
        fork_v0 = self.rpc.get_fork_block(fork_hash, "0x0")
        _assert_block_v0_matches_v2(fork_v0, fork_v2, f"fork_block[{fork_hash}]")
        assert self.rpc.get_block(fork_hash, "0x2", False) is None
        assert self.rpc.get_header(fork_hash, "0x1") is None
        assert self.rpc.get_block_filter(fork_hash) is None
        assert self.rpc.get_block_median_time(fork_hash) is None

        tx_by_hash = {tx["hash"]: tx for tx in fork_v2["transactions"]}
        for tx_h in fork_only_txs:
            resp = assert_tx_schema(self.rpc.get_transaction(tx_h, "0x2", False))
            assert (
                resp["tx_status"]["status"] == "unknown"
            ), f"fork-only tx {tx_h} leaked into canonical/pool: {resp['tx_status']}"
            if tx_h in tx_by_hash:
                for out_idx in range(len(tx_by_hash[tx_h]["outputs"])):
                    live = assert_live_cell_schema(
                        self.rpc.get_live_cell_with_include_tx_pool(
                            hex(out_idx), tx_h, True, True
                        )
                    )
                    assert live["status"] == "unknown"
        return fork_v2

    def assert_inv_chain_04_filter_chain(
        self, heights: Sequence[int], check_gcs_members: bool = True
    ) -> None:
        """Verify `INV-CHAIN-04`: chained `filter_hash` & GCS zero false-negatives."""
        for height in heights:
            blk_hash = assert_wire_h256(
                self.rpc.get_block_hash(hex(height)), f"block_hash[{height}]"
            )
            flt = assert_block_filter_schema(self.rpc.get_block_filter(blk_hash))
            if height == 0:
                parent_flt_hash = ZERO_H256
            else:
                parent_blk_h = assert_wire_h256(
                    self.rpc.get_block_hash(hex(height - 1)),
                    f"block_hash[{height - 1}]",
                )
                parent_flt = assert_block_filter_schema(
                    self.rpc.get_block_filter(parent_blk_h)
                )
                parent_flt_hash = parent_flt["hash"]
            expected_hash = calc_block_filter_hash(parent_flt_hash, flt["data"])
            assert flt["hash"] == expected_hash, (
                f"BlockFilter hash mismatch at height {height}: "
                f"{flt['hash']} != {expected_hash}"
            )
            try:
                decode_gcs_filter(flt["data"])
            except ValueError as exc:
                raise AssertionError(
                    f"Malformed GCS BlockFilter data at height {height}: {exc}"
                ) from exc
            if check_gcs_members:
                block = assert_block_view_schema(
                    self.rpc.get_block(blk_hash, "0x2", False), blk_hash
                )
                expected_items = collect_block_filter_script_hashes(self.rpc, block)
                for script_hash in expected_items:
                    assert gcs_contains(
                        flt["data"], script_hash
                    ), f"GCS false negative at height {height}: missing {script_hash}"

    def _assert_live_cell_matches_tx(
        self,
        cell_pair: Tuple[Dict[str, Any], Dict[str, Any]],
        tx_ref: Tuple[str, int],
        expected_in_pool: bool,
    ) -> None:
        with_data_resp, no_data_resp = cell_pair
        tx_h, idx = tx_ref
        tx_resp = assert_tx_schema(self.rpc.get_transaction(tx_h, "0x2", False))
        tx_obj = assert_transaction_view_schema(tx_resp["transaction"], tx_h)
        exp_out = tx_obj["outputs"][idx]
        exp_content = tx_obj["outputs_data"][idx]
        exp_data_hash = (
            ZERO_H256
            if exp_content == "0x"
            else ckb_blake2b_hex(bytes.fromhex(exp_content[2:]))
        )
        assert with_data_resp["cell"]["output"] == exp_out
        assert no_data_resp["cell"]["output"] == exp_out
        assert with_data_resp["cell"]["data"] == {
            "content": exp_content,
            "hash": exp_data_hash,
        }
        if expected_in_pool:
            assert with_data_resp["block_hash"] is None
            assert no_data_resp["block_hash"] is None
            # FIND-CH-09: in-pool cell ignores with_data=false and returns full data
            assert no_data_resp["cell"]["data"] == with_data_resp["cell"]["data"]
            without_pool = assert_live_cell_schema(
                self.rpc.get_live_cell_with_include_tx_pool(hex(idx), tx_h, True, False)
            )
            assert without_pool["status"] == "unknown"
        else:
            exp_blk = tx_resp["tx_status"]["block_hash"]
            assert with_data_resp["block_hash"] == exp_blk
            assert no_data_resp["block_hash"] == exp_blk
            assert no_data_resp["cell"]["data"] is None

    def assert_inv_chain_06_live_cell(
        self,
        out_point: Dict[str, Any],
        expect_live: bool,
        include_tx_pool: bool = False,
        expected_in_pool: bool = False,
    ) -> Dict[str, Any]:
        """Verify `INV-CHAIN-06`: LiveCell four-view & pool `with_data` boundary."""
        assert isinstance(out_point, dict), f"out_point must be dict: {out_point!r}"
        tx_h = assert_wire_h256(out_point.get("tx_hash"), "out_point.tx_hash")
        idx = assert_wire_hex_uint(
            out_point.get("index"), "out_point.index", max_bits=32
        )
        with_data_resp = assert_live_cell_schema(
            self.rpc.get_live_cell_with_include_tx_pool(
                hex(idx), tx_h, True, include_tx_pool
            )
        )
        no_data_resp = assert_live_cell_schema(
            self.rpc.get_live_cell_with_include_tx_pool(
                hex(idx), tx_h, False, include_tx_pool
            )
        )
        if not expect_live:
            assert with_data_resp["status"] == "unknown"
            assert no_data_resp["status"] == "unknown"
            return with_data_resp
        assert with_data_resp["status"] == "live"
        assert no_data_resp["status"] == "live"
        self._assert_live_cell_matches_tx(
            (with_data_resp, no_data_resp), (tx_h, idx), expected_in_pool
        )
        return with_data_resp

    def assert_tx_live_cells_full(
        self, tx_obj: Dict[str, Any], committed: bool = True
    ) -> None:
        """Verify ALL inputs & outputs of `tx_obj` via `get_live_cell` (no truncation)."""
        valid_tx = assert_transaction_view_schema(tx_obj)
        tx_h = valid_tx["hash"]
        for inp in valid_tx["inputs"]:
            prev = inp["previous_output"]
            if prev["tx_hash"] == ZERO_H256 and int(prev["index"], 16) == U32_MAX:
                continue
            self.assert_inv_chain_06_live_cell(
                prev, expect_live=False, include_tx_pool=True
            )
            if committed:
                self.assert_inv_chain_06_live_cell(
                    prev, expect_live=False, include_tx_pool=False
                )
        for idx in range(len(valid_tx["outputs"])):
            out_point = {"tx_hash": tx_h, "index": hex(idx)}
            self.assert_inv_chain_06_live_cell(
                out_point,
                expect_live=True,
                include_tx_pool=not committed,
                expected_in_pool=not committed,
            )

    @staticmethod
    def _assert_cbmt_proof_rebuild(
        block: Dict[str, Any],
        norm_targets: List[str],
        tx_proof: Dict[str, Any],
        tx_w_proof: Dict[str, Any],
    ) -> List[str]:
        txs = block["transactions"]
        num_txs = len(txs)
        tx_pos = {tx["hash"]: i for i, tx in enumerate(txs)}
        exp_wit_root = (
            "0x"
            + calc_cbmt_root(
                [bytes.fromhex(calc_witness_hash(tx)[2:]) for tx in txs]
            ).hex()
        )
        assert tx_proof["witnesses_root"] == exp_wit_root

        sorted_txs = sorted(norm_targets)
        got_tx_idx = [int(i, 16) for i in tx_proof["proof"]["indices"]]
        assert got_tx_idx == [num_txs - 1 + tx_pos[h] for h in sorted_txs]

        wit_pairs = sorted(
            (calc_witness_hash(txs[tx_pos[h]]), num_txs - 1 + tx_pos[h])
            for h in norm_targets
        )
        got_wit_idx = [int(i, 16) for i in tx_w_proof["witnesses_proof"]["indices"]]
        assert got_wit_idx == [pair[1] for pair in wit_pairs]

        try:
            tx_root = reconstruct_cbmt_root(
                got_tx_idx,
                [bytes.fromhex(h[2:]) for h in sorted_txs],
                [bytes.fromhex(l[2:]) for l in tx_proof["proof"]["lemmas"]],
            )
            wit_root = reconstruct_cbmt_root(
                got_wit_idx,
                [bytes.fromhex(p[0][2:]) for p in wit_pairs],
                [bytes.fromhex(l[2:]) for l in tx_w_proof["witnesses_proof"]["lemmas"]],
            )
        except ValueError as exc:
            raise AssertionError(f"Offline CBMT reconstruction failed: {exc}") from exc
        assert "0x" + wit_root.hex() == exp_wit_root
        assert (
            ckb_blake2b_hex(tx_root + wit_root) == block["header"]["transactions_root"]
        ), "Reconstructed transactions_root != header.transactions_root"
        return sorted_txs

    def assert_inv_chain_07_merkle_proofs(
        self, block_hash: str, tx_hashes: Sequence[str]
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Verify `INV-CHAIN-07`: offline CBMT rebuild, lex order & dual verify."""
        assert tx_hashes, "tx_hashes must be non-empty"
        block = assert_block_view_schema(
            self.rpc.get_block(block_hash, "0x2", False), block_hash
        )
        norm_targets = [assert_wire_h256(h, "tx_hashes[]") for h in tx_hashes]
        tx_proof = assert_transaction_proof_schema(
            self.rpc.get_transaction_proof(norm_targets, block_hash)
        )
        assert tx_proof == assert_transaction_proof_schema(
            self.rpc.get_transaction_proof(norm_targets, None)
        )
        tx_w_proof = assert_tx_and_witness_proof_schema(
            self.rpc.get_transaction_and_witness_proof(norm_targets, block_hash)
        )
        assert tx_w_proof == assert_tx_and_witness_proof_schema(
            self.rpc.get_transaction_and_witness_proof(norm_targets, None)
        )
        assert tx_proof["block_hash"] == block_hash == tx_w_proof["block_hash"]
        assert tx_proof["proof"] == tx_w_proof["transactions_proof"]

        sorted_txs = self._assert_cbmt_proof_rebuild(
            block, norm_targets, tx_proof, tx_w_proof
        )
        assert self.rpc.verify_transaction_proof(tx_proof) == sorted_txs
        assert self.rpc.verify_transaction_and_witness_proof(tx_w_proof) == sorted_txs
        return tx_proof, tx_w_proof

    def _calc_tx_fee(self, tx_obj: Dict[str, Any]) -> int:
        in_cap = 0
        for inp in tx_obj["inputs"]:
            prev = inp["previous_output"]
            prev_resp = assert_tx_schema(
                self.rpc.get_transaction(prev["tx_hash"], "0x2", False)
            )
            prev_tx = assert_transaction_view_schema(prev_resp["transaction"])
            in_cap += assert_wire_hex_uint(
                prev_tx["outputs"][int(prev["index"], 16)]["capacity"],
                "prev_output.capacity",
            )
        out_cap = sum(
            assert_wire_hex_uint(out["capacity"], "output.capacity")
            for out in tx_obj["outputs"]
        )
        return in_cap - out_cap

    def _assert_econ_issuance_and_fees(
        self,
        consensus: Dict[str, Any],
        block: Dict[str, Any],
        econ: Dict[str, Any],
        econ_inputs: Optional[EconomicOracleInputs],
    ) -> None:
        ep_num = unpack_epoch_number_with_fraction(int(block["header"]["epoch"], 16))[0]
        epoch = assert_epoch_view_schema(self.rpc.get_epoch_by_number(hex(ep_num)))
        ep_len = int(epoch["length"], 16)
        idx_in_ep = int(block["header"]["number"], 16) - int(epoch["start_number"], 16)
        exp_prim = calc_epoch_block_primary_reward(
            int(consensus["initial_primary_epoch_reward"], 16),
            int(consensus["primary_epoch_reward_halving_interval"], 16),
            (ep_num, ep_len, idx_in_ep),
        )
        exp_sec = calc_epoch_block_secondary_issuance(
            int(consensus["secondary_epoch_reward"], 16), ep_len, idx_in_ep
        )
        assert int(econ["issuance"]["primary"], 16) == exp_prim
        assert int(econ["issuance"]["secondary"], 16) == exp_sec

        parent_dao = unpack_dao_field(
            assert_header_view_schema(
                self.rpc.get_header(block["header"]["parent_hash"], "0x1")
            )["dao"]
        )
        assert (
            int(econ["miner_reward"]["secondary"], 16)
            == (exp_sec * parent_dao.u_occupied) // parent_dao.c_total
        )
        if econ_inputs is not None:
            oracle = calc_economic_state_oracle(econ_inputs)
            assert int(econ["miner_reward"]["committed"], 16) == oracle["committed"]
            assert int(econ["miner_reward"]["proposal"], 16) == oracle["proposal"]
            assert int(econ["txs_fee"], 16) == oracle["txs_fee"]
        else:
            ratio = consensus["proposer_reward_ratio"]
            fees = [self._calc_tx_fee(tx) for tx in block["transactions"][1:]]
            assert int(econ["txs_fee"], 16) == sum(fees)
            assert int(econ["miner_reward"]["committed"], 16) == sum(
                fee - (fee * int(ratio["numer"], 16)) // int(ratio["denom"], 16)
                for fee in fees
            )

    def assert_inv_chain_08_economic_state(
        self,
        block_hash: str,
        econ_inputs: Optional[EconomicOracleInputs] = None,
    ) -> Optional[Dict[str, Any]]:
        """Verify `INV-CHAIN-08`: economic state & cellbase per-Shannon conservation."""
        consensus = assert_consensus_schema(self.rpc.get_consensus())
        tip_num = self.rpc.get_tip_block_number()
        block = assert_block_view_schema(
            self.rpc.get_block(block_hash, "0x2", False), block_hash
        )
        blk_num = int(block["header"]["number"], 16)
        delay = int(consensus["tx_proposal_window"]["farthest"], 16) + 1
        raw_econ = self.rpc.get_block_economic_state(block_hash)
        if blk_num == 0 or tip_num < blk_num + delay:
            assert (
                raw_econ is None
            ), f"Expected None economic state at N={blk_num}, tip={tip_num}: {raw_econ!r}"
            return None

        econ = assert_economic_state_schema(raw_econ)
        exp_finalized = assert_wire_h256(
            self.rpc.get_block_hash(hex(blk_num + delay)), "finalized_at"
        )
        assert econ["finalized_at"] == exp_finalized
        assert econ["miner_reward"]["primary"] == econ["issuance"]["primary"]
        self._assert_econ_issuance_and_fees(consensus, block, econ, econ_inputs)

        fin_block = assert_block_view_schema(
            self.rpc.get_block(exp_finalized, "0x2", False), exp_finalized
        )
        cb_outs = fin_block["transactions"][0]["outputs"]
        assert len(cb_outs) == 1, f"Expected 1 finalized cellbase output: {cb_outs!r}"
        total_reward = sum(int(econ["miner_reward"][k], 16) for k in MINER_REWARD_KEYS)
        assert int(cb_outs[0]["capacity"], 16) == total_reward
        return econ

    def _resolve_dao_withdraw_target(
        self,
        deposit_out_point: Dict[str, Any],
        dep_tx_resp: Dict[str, Any],
        kind: Any,
    ) -> Tuple[Dict[str, Any], Dict[str, Any], str]:
        if isinstance(kind, str):
            w_hdr = self.rpc.get_header(kind, "0x1")
            if w_hdr is None:
                w_hdr = assert_block_view_schema(
                    self.rpc.get_fork_block(kind, "0x2"), kind
                )["header"]
            else:
                assert_header_view_schema(w_hdr, kind)
            target_tx = assert_transaction_view_schema(dep_tx_resp["transaction"])
            idx = int(deposit_out_point["index"], 16)
            return w_hdr, target_tx["outputs"][idx], target_tx["outputs_data"][idx]
        if isinstance(kind, dict):
            w_tx_resp = assert_tx_schema(
                self.rpc.get_transaction(kind["tx_hash"], "0x2", False)
            )
            w_hdr = assert_header_view_schema(
                self.rpc.get_header(w_tx_resp["tx_status"]["block_hash"], "0x1")
            )
            target_tx = assert_transaction_view_schema(w_tx_resp["transaction"])
            idx = int(kind["index"], 16)
            return w_hdr, target_tx["outputs"][idx], target_tx["outputs_data"][idx]
        raise AssertionError(f"Unsupported DAO kind: {kind!r}")

    def assert_inv_chain_09_dao_withdraw(
        self,
        deposit_out_point: Dict[str, Any],
        kind: Any,
        expected_withdraw: Optional[int] = None,
    ) -> int:
        """Verify `INV-CHAIN-09`: `calculate_dao_maximum_withdraw` independent AR oracle."""
        actual = assert_wire_hex_uint(
            self.rpc.calculate_dao_maximum_withdraw(deposit_out_point, kind),
            "calculate_dao_maximum_withdraw",
        )
        dep_tx_resp = assert_tx_schema(
            self.rpc.get_transaction(deposit_out_point["tx_hash"], "0x2", False)
        )
        dep_hdr = assert_header_view_schema(
            self.rpc.get_header(dep_tx_resp["tx_status"]["block_hash"], "0x1")
        )
        w_hdr, target_out, target_data = self._resolve_dao_withdraw_target(
            deposit_out_point, dep_tx_resp, kind
        )
        oracle_val = calc_dao_maximum_withdraw_oracle(
            int(target_out["capacity"], 16),
            occupied_capacity(target_out, target_data),
            unpack_dao_field(dep_hdr["dao"]).ar_accumulated,
            unpack_dao_field(w_hdr["dao"]).ar_accumulated,
        )
        assert (
            actual == oracle_val
        ), f"DAO max withdraw mismatch: rpc={actual} != oracle={oracle_val}"
        if expected_withdraw is not None:
            assert actual == expected_withdraw
        return actual

    def _assert_epoch_history(self, cur: Dict[str, Any], cur_num: int) -> None:
        prev_end = 0
        check_nums = (
            list(range(cur_num + 1)) if cur_num <= 20 else [0, 1, cur_num - 1, cur_num]
        )
        for ep_idx in check_nums:
            epoch_view = assert_epoch_view_schema(
                self.rpc.get_epoch_by_number(hex(ep_idx))
            )
            assert int(epoch_view["number"], 16) == ep_idx
            start_v = int(epoch_view["start_number"], 16)
            len_v = int(epoch_view["length"], 16)
            assert len_v > 0
            if ep_idx == 0:
                assert start_v == 0
            elif cur_num <= 20:
                assert start_v == prev_end
            prev_end = start_v + len_v
            if ep_idx == cur_num:
                assert epoch_view == cur

    def assert_inv_chain_10_epochs(
        self, snap: ChainSnapshot, linear_only: bool = True
    ) -> None:
        """Verify `INV-CHAIN-10`: epoch continuity, tip bitfield & future boundary."""
        cur = assert_epoch_view_schema(snap.current_epoch)
        cur_num = int(cur["number"], 16)
        cur_start = int(cur["start_number"], 16)
        cur_len = int(cur["length"], 16)
        tip = assert_header_view_schema(snap.tip_header)
        tip_num = int(tip["number"], 16)

        assert cur_start <= tip_num < cur_start + cur_len
        assert tip["compact_target"] == cur["compact_target"]
        if tip_num > 0:
            ep_tuple = unpack_epoch_number_with_fraction(int(tip["epoch"], 16))
            assert ep_tuple == (cur_num, tip_num - cur_start, cur_len)

        self._assert_epoch_history(cur, cur_num)
        if linear_only:
            assert (
                self.rpc.get_epoch_by_number(hex(cur_num + 1)) is None
            ), f"Future epoch {cur_num + 1} must be None on linear chain"

    def assert_inv_chain_11_blockchain_info(self, snap: ChainSnapshot) -> None:
        """Verify `INV-CHAIN-11`: `get_blockchain_info` 6-field reconciliation."""
        info = assert_blockchain_info_schema(snap.blockchain_info)
        consensus = assert_consensus_schema(snap.consensus)
        tip = assert_header_view_schema(snap.tip_header)
        cur = assert_epoch_view_schema(snap.current_epoch)
        assert info["chain"] == consensus["id"]
        assert info["alerts"] == []
        exp_epoch = (
            int(cur["length"], 16) << 40
            if snap.tip_number == 0
            else int(tip["epoch"], 16)
        )
        assert (
            int(info["epoch"], 16) == exp_epoch
        ), f"blockchain_info.epoch mismatch: {info['epoch']} != {hex(exp_epoch)}"
        exp_diff = compact_to_difficulty(int(tip["compact_target"], 16))
        assert int(info["difficulty"], 16) == exp_diff
        assert snap.tip_median_time is not None
        assert int(info["median_time"], 16) == snap.tip_median_time

    def assert_inv_chain_12_median_time(self, block_hash: str) -> int:
        """Verify `INV-CHAIN-12`: sliding-window upper-middle median timestamp."""
        consensus = assert_consensus_schema(self.rpc.get_consensus())
        window = int(consensus["median_time_block_count"], 16)
        raw_med = self.rpc.get_block_median_time(block_hash)
        actual = assert_wire_hex_uint(raw_med, "get_block_median_time")

        timestamps: List[int] = []
        cursor = block_hash
        for _ in range(window):
            hdr = assert_header_view_schema(self.rpc.get_header(cursor, "0x1"), cursor)
            timestamps.append(int(hdr["timestamp"], 16))
            if int(hdr["number"], 16) == 0:
                break
            cursor = hdr["parent_hash"]
        expected = calc_median_timestamp(timestamps)
        assert actual == expected, f"median_time mismatch: {actual} != {expected}"
        return actual

    def assert_inv_chain_13_consensus_and_deployments(
        self, snap: ChainSnapshot
    ) -> None:
        """Verify `INV-CHAIN-13`: consensus & deployments_info cross-consistency."""
        consensus = assert_consensus_schema(snap.consensus)
        depl_info = assert_deployments_info_schema(snap.deployments_info)
        tip = assert_header_view_schema(snap.tip_header)
        cur = assert_epoch_view_schema(snap.current_epoch)

        assert consensus["genesis_hash"] == self.rpc.get_block_hash("0x0")
        assert depl_info["hash"] == tip["hash"]
        assert depl_info["epoch"] == cur["number"]

        chain_id = consensus["id"]
        if chain_id in ("ckb", "ckb_testnet"):
            lc_sf = consensus["softforks"].get("light_client")
            assert lc_sf is not None and lc_sf["status"] == "buried"
            assert depl_info["deployments"] == {}
        elif "light_client" in consensus["softforks"]:
            lc_sf = consensus["softforks"]["light_client"]
            if lc_sf["status"] == "rfc0043":
                assert "light_client" in depl_info["deployments"]
                lc_dep = depl_info["deployments"]["light_client"]
                for key in RFC0043_FIELDS:
                    assert (
                        lc_dep[key] == lc_sf["rfc0043"][key]
                    ), f"light_client.{key} mismatch between consensus & deployments"

    def assert_inv_chain_14_template_and_post_commit(
        self, block_hash: str, committed_tx_hashes: Sequence[str] = ()
    ) -> Dict[str, Any]:
        """Verify `INV-CHAIN-14`: post-commit block/pool/template reconciliation."""
        self.assert_inv_chain_02_cycles_and_dao(block_hash)
        tip = assert_header_view_schema(self.rpc.get_tip_header("0x1"))
        tpl = assert_block_template_schema(self.rpc.get_block_template())
        assert tpl["parent_hash"] == tip["hash"]
        assert int(tpl["number"], 16) == int(tip["number"], 16) + 1
        raw_ids = assert_raw_tx_pool_schema(
            self.rpc.get_raw_tx_pool(False), verbose=False
        )
        in_pool: Set[str] = set(raw_ids["pending"]) | set(raw_ids["proposed"])
        for tx_h in committed_tx_hashes:
            assert tx_h not in in_pool, f"committed tx {tx_h} still in raw_tx_pool"
            resp = assert_tx_schema(self.rpc.get_transaction(tx_h, "0x2", False))
            assert resp["tx_status"]["status"] == "committed"
            assert resp["tx_status"]["block_hash"] == block_hash
        return tpl
