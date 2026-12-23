"""Pure-Python Golden Cell Matrix builder and independent Chain Oracle for Domain 3.

Reuses transaction, Molecule, secp256k1, and block primitives from
`framework.helper.tx_pool_builder` with zero `ckb-cli` subprocess dependencies.
"""

from dataclasses import dataclass
from pathlib import Path
import re
import struct
from typing import Any, Dict, List, Optional, Sequence, Tuple

from framework.config import ACCOUNT_PRIVATE_1, ALWAYS_SUCCESS_CONTRACT_PATH
from framework.helper.tx_pool_builder import (
    DevGenesisContext,
    InputCell,
    OutputSpec,
    SHANNON_PER_CKB,
    TxBuildParams,
    build_transfer_tx,
    calc_script_hash,
    calc_tx_hash,
    ckb_blake2b_hex,
    discover_dev_context,
    make_output_cell_input,
    mine_tx_to_state,
    occupied_capacity,
    pack_cell_input,
    wait_until,
)

OutPointKey = Tuple[str, int]

TYPE_ID_CODE_HASH = "0x00000000000000000000000000000000000000000000000000545950455f4944"
DEFAULT_TX_FEE = 10_000
_HEX_UINT_RE = re.compile(r"\A0x(?:0|[1-9a-f][0-9a-f]*)\Z")
_HEX_BYTES_RE = re.compile(r"\A0x(?:[0-9a-f]{2})*\Z")
_H256_RE = re.compile(r"\A0x[0-9a-f]{64}\Z")
_DATA_HASH_TYPE_RE = re.compile(r"\Adata(?:[1-9]|[1-9][0-9]|1[01][0-9]|12[0-7])\Z")
_VALID_HASH_TYPES = frozenset(("data", "type", "data1", "data2"))
_SCRIPT_KEYS = frozenset(("code_hash", "hash_type", "args"))
_CELL_OUTPUT_KEYS = frozenset(("capacity", "lock", "type"))

__all__ = [
    "OutPointKey",
    "TYPE_ID_CODE_HASH",
    "DEFAULT_TX_FEE",
    "DeployedContract",
    "TxHistoryRecord",
    "ChainOracleState",
    "MatrixCellRecord",
    "GoldenCellMatrix",
    "calc_type_id_args",
    "make_script",
    "deploy_always_success",
    "seed_golden_cell_matrix",
    "seed_all_ff_boundary_cells",
    "build_oracle_from_blocks",
    "scan_chain_oracle",
    "wait_until",
]


@dataclass(frozen=True)
class DeployedContract:
    """On-chain `always_success` contract deployed with `TYPE_ID`."""

    tx_hash: str
    out_point: Dict[str, str]
    cell_dep: Dict[str, Any]
    data_hash: str
    type_hash: str
    change_cell: InputCell


@dataclass(frozen=True)
class TxHistoryRecord:  # pylint: disable=too-many-instance-attributes
    """Single input/output event observed directly from canonical chain blocks."""

    tx_hash: str
    block_number: int
    tx_index: int
    io_type: str
    io_index: int
    output: Dict[str, Any]
    output_data: str


@dataclass(frozen=True)
class ChainOracleState:
    """Independent ground truth derived purely from Chain RPC `get_block_by_number`."""

    tip_number: int
    tip_hash: str
    live_cells: Dict[OutPointKey, Dict[str, Any]]
    tx_history: Tuple[TxHistoryRecord, ...]
    pool_consumed: Tuple[OutPointKey, ...] = ()


@dataclass(frozen=True)
class MatrixCellRecord:  # pylint: disable=too-many-instance-attributes
    """Metadata for a single labeled cell seeded in `GoldenCellMatrix`."""

    label: str
    out_point: Dict[str, str]
    output: Dict[str, Any]
    output_data: str
    block_number: int
    tx_index: int
    spent: bool = False


@dataclass(frozen=True)
class GoldenCellMatrix:  # pylint: disable=too-many-instance-attributes
    """Deterministic on-chain cell & tx matrix covering Domain 3 Pairwise filters."""

    contract: DeployedContract
    dev_ctx: DevGenesisContext
    wave_heights: Dict[str, int]
    tx_hashes: Tuple[str, ...]
    locks: Dict[str, Dict[str, str]]
    types: Dict[str, Dict[str, str]]
    live_records: Tuple[MatrixCellRecord, ...]
    spent_records: Tuple[MatrixCellRecord, ...]
    change_cell: InputCell


def make_script(code_hash: str, hash_type: str, args: str = "0x") -> Dict[str, str]:
    """Construct a canonical lowercase CKB `Script` dict."""
    return {
        "code_hash": code_hash.lower(),
        "hash_type": hash_type,
        "args": args.lower(),
    }


def calc_type_id_args(first_input: Dict[str, Any], output_index: int) -> str:
    """Compute CKB built-in `TYPE_ID` args: `blake2b(first_input || u64_le(index))`."""
    raw = pack_cell_input(first_input) + struct.pack("<Q", output_index)
    return ckb_blake2b_hex(raw)


def _submit_and_commit(rpc: Any, tx_dict: Dict[str, Any]) -> Tuple[str, int, int]:
    """Send a transaction and mine it deterministically to `committed`."""
    tx_hash = rpc.send_transaction(tx_dict, "passthrough")
    expected_hash = calc_tx_hash(tx_dict)
    assert (
        tx_hash == expected_hash
    ), f"send_transaction hash mismatch: {tx_hash} != {expected_hash}"
    tx_resp = mine_tx_to_state(rpc, tx_hash, "committed")
    status = tx_resp["tx_status"]
    return (
        tx_hash,
        int(status["block_number"], 16),
        int(status["tx_index"], 16),
    )


def deploy_always_success(
    rpc: Any,
    funding_cell: InputCell,
    dev_ctx: DevGenesisContext,
    private_key: str = ACCOUNT_PRIVATE_1,
) -> DeployedContract:
    """Deploy `source/contract/always_success` with `TYPE_ID` in pure Python."""
    contract_bytes = Path(ALWAYS_SUCCESS_CONTRACT_PATH).read_bytes()
    contract_hex = "0x" + contract_bytes.hex()
    data_hash = ckb_blake2b_hex(contract_bytes)

    first_input = {
        "previous_output": {
            "tx_hash": funding_cell.tx_hash,
            "index": hex(funding_cell.index),
        },
        "since": hex(funding_cell.since),
    }
    type_id_script = make_script(
        TYPE_ID_CODE_HASH, "type", calc_type_id_args(first_input, 0)
    )
    type_hash = calc_script_hash(type_id_script)

    contract_cap = occupied_capacity(
        {"lock": funding_cell.lock, "type": type_id_script}, contract_bytes
    ) + (100 * SHANNON_PER_CKB)
    change_cap = funding_cell.capacity - contract_cap - DEFAULT_TX_FEE
    tx_dict = build_transfer_tx(
        TxBuildParams(
            inputs=[funding_cell],
            fee=DEFAULT_TX_FEE,
            outputs=[
                OutputSpec(
                    capacity=contract_cap,
                    lock=funding_cell.lock,
                    type_script=type_id_script,
                    data=contract_hex,
                ),
                OutputSpec(capacity=change_cap, lock=funding_cell.lock),
            ],
            cell_deps=[dev_ctx.secp256k1_dep_group],
            private_key=private_key,
        )
    )
    tx_hash, _, _ = _submit_and_commit(rpc, tx_dict)
    out_point = {"tx_hash": tx_hash, "index": "0x0"}
    return DeployedContract(
        tx_hash=tx_hash,
        out_point=out_point,
        cell_dep={"out_point": out_point, "dep_type": "code"},
        data_hash=data_hash,
        type_hash=type_hash,
        change_cell=make_output_cell_input(tx_dict, 1),
    )


def _build_matrix_scripts(
    contract: DeployedContract,
) -> Tuple[Dict[str, Dict[str, str]], Dict[str, Dict[str, str]]]:
    """Define deterministic lock & type scripts spanning Domain 3 filter dimensions."""
    type_code = contract.type_hash
    data_code = contract.data_hash
    locks = {
        "empty": make_script(type_code, "type", "0x"),
        "prefix_1": make_script(type_code, "type", "0xaa"),
        "prefix_2": make_script(type_code, "type", "0xaabb"),
        "prefix_3": make_script(type_code, "type", "0xaabbcc"),
        "order_high": make_script(type_code, "type", "0xaa02"),
        "order_low": make_script(type_code, "type", "0xaa01"),
        "len_20": make_script(type_code, "type", "0x" + "12" * 20),
        "len_32": make_script(type_code, "type", "0x" + "34" * 32),
        "zero_prefix_a": make_script(type_code, "type", "0x00aa01"),
        "zero_prefix_b": make_script(type_code, "type", "0x00aa02"),
        "one_prefix": make_script(type_code, "type", "0x01aa01"),
        "ff_2": make_script(type_code, "type", "0xffff"),
        "ff_3_cc": make_script(type_code, "type", "0xffffcc"),
        "nul_mid": make_script(type_code, "type", "0xaa00bb"),
        "sql_wild": make_script(type_code, "type", "0x255c5f"),
        "history_lock": make_script(type_code, "type", "0xcafe01"),
        "page_lock": make_script(type_code, "type", "0xbe01"),
        "alt_data1": make_script(data_code, "data1", "0xaabb"),
        "alt_data2": make_script(data_code, "data2", "0xaabb"),
    }
    types = {
        "type_empty": make_script(type_code, "type", "0x"),
        "type_prefix": make_script(type_code, "type", "0x55aa"),
        "type_prefix_ext": make_script(type_code, "type", "0x55aabb"),
        "type_20b": make_script(type_code, "type", "0x" + "ab" * 20),
        "type_data1": make_script(data_code, "data1", "0x55aa"),
    }
    return locks, types


def _wave1_specs(
    locks: Dict[str, Dict[str, str]],
    types: Dict[str, Dict[str, str]],
) -> List[Tuple[str, OutputSpec]]:
    """Build Wave 1 labeled outputs covering lock/type/data/capacity dimensions."""
    ckb = SHANNON_PER_CKB
    return [
        ("empty_no_type", OutputSpec(150 * ckb, locks["empty"], None, "0x")),
        ("prefix_1_basic", OutputSpec(200 * ckb, locks["prefix_1"], None, "0x0102")),
        (
            "prefix_2_typed",
            OutputSpec(250 * ckb, locks["prefix_2"], types["type_prefix"], "0x0102"),
        ),
        (
            "prefix_3_typed_ext",
            OutputSpec(
                300 * ckb, locks["prefix_3"], types["type_prefix_ext"], "0x01020304"
            ),
        ),
        ("order_high_w1", OutputSpec(200 * ckb, locks["order_high"], None, "0x")),
        (
            "len_20_type_20b",
            OutputSpec(400 * ckb, locks["len_20"], types["type_20b"], "0xff000102ff"),
        ),
        (
            "len_32_type_empty",
            OutputSpec(500 * ckb, locks["len_32"], types["type_empty"], "0x255c5f"),
        ),
        ("zero_prefix_a", OutputSpec(150 * ckb, locks["zero_prefix_a"], None, "0x")),
        ("zero_prefix_b", OutputSpec(200 * ckb, locks["zero_prefix_b"], None, "0x")),
        ("one_prefix", OutputSpec(250 * ckb, locks["one_prefix"], None, "0x")),
        ("ff_2", OutputSpec(150 * ckb, locks["ff_2"], None, "0x")),
        ("ff_3_cc", OutputSpec(200 * ckb, locks["ff_3_cc"], None, "0x00aa00")),
        ("nul_mid", OutputSpec(250 * ckb, locks["nul_mid"], None, "0x000100")),
        ("sql_wild", OutputSpec(300 * ckb, locks["sql_wild"], None, "0x255c5f")),
        (
            "alt_data1_typed",
            OutputSpec(
                750 * ckb,
                locks["alt_data1"],
                types["type_data1"],
                "0xdeadbeef001122334455",
            ),
        ),
        ("alt_data2_plain", OutputSpec(1_000 * ckb, locks["alt_data2"], None, "0x")),
        (
            "hist_spend_1",
            OutputSpec(
                300 * ckb, locks["history_lock"], types["type_prefix"], "0x0102"
            ),
        ),
        ("hist_spend_2", OutputSpec(300 * ckb, locks["history_lock"], None, "0x")),
        (
            "hist_keep",
            OutputSpec(
                350 * ckb, locks["history_lock"], types["type_empty"], "0x010203"
            ),
        ),
    ]


def _make_records(
    tx_dict: Dict[str, Any],
    labels: Sequence[str],
    tx_meta: Tuple[str, int, int],
    spent_labels: Sequence[str] = (),
) -> List[MatrixCellRecord]:
    """Create `MatrixCellRecord` objects for the labeled outputs of a committed tx."""
    tx_hash, block_num, tx_idx = tx_meta
    spent_set = set(spent_labels)
    records: List[MatrixCellRecord] = []
    for out_idx, label in enumerate(labels):
        records.append(
            MatrixCellRecord(
                label=label,
                out_point={"tx_hash": tx_hash, "index": hex(out_idx)},
                output=dict(tx_dict["outputs"][out_idx]),
                output_data=tx_dict["outputs_data"][out_idx],
                block_number=block_num,
                tx_index=tx_idx,
                spent=label in spent_set,
            )
        )
    return records


def _build_funded_tx(
    funding_cell: InputCell,
    labeled_specs: Sequence[Tuple[str, OutputSpec]],
    deps: Sequence[Dict[str, Any]],
    private_key: str,
) -> Dict[str, Any]:
    """Build a signed tx emitting `labeled_specs` outputs plus a trailing change cell."""
    out_specs = [spec for _, spec in labeled_specs]
    total_out = sum(spec.capacity for spec in out_specs)
    change_cap = funding_cell.capacity - total_out - DEFAULT_TX_FEE
    out_specs.append(OutputSpec(capacity=change_cap, lock=funding_cell.lock))
    return build_transfer_tx(
        TxBuildParams(
            inputs=[funding_cell],
            fee=DEFAULT_TX_FEE,
            outputs=out_specs,
            cell_deps=deps,
            private_key=private_key,
        )
    )


@dataclass(frozen=True)
class _WaveSeedContext:
    rpc: Any
    contract: DeployedContract
    locks: Dict[str, Dict[str, str]]
    types: Dict[str, Dict[str, str]]
    deps: List[Dict[str, Any]]
    private_key: str


def _seed_wave2b_spend(
    seed_ctx: _WaveSeedContext, w1_tx: Dict[str, Any], w1_item_count: int
) -> Tuple[int, str, List[MatrixCellRecord]]:
    """Spend `hist_spend_1` & `hist_spend_2` in a 2-in/2-out multi-io tx."""
    ckb = SHANNON_PER_CKB
    spend_in_1 = make_output_cell_input(w1_tx, w1_item_count - 3)
    spend_in_2 = make_output_cell_input(w1_tx, w1_item_count - 2)
    rem_cap = spend_in_1.capacity + spend_in_2.capacity - 300 * ckb - DEFAULT_TX_FEE
    w2b_items = [
        (
            "hist_out_0",
            OutputSpec(
                300 * ckb,
                seed_ctx.locks["history_lock"],
                seed_ctx.types["type_prefix"],
                "0x01020304",
            ),
        ),
        ("hist_out_1", OutputSpec(rem_cap, seed_ctx.locks["history_lock"], None, "0x")),
    ]
    w2b_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[spend_in_1, spend_in_2],
            fee=DEFAULT_TX_FEE,
            outputs=[spec for _, spec in w2b_items],
            cell_deps=[seed_ctx.contract.cell_dep],
            sign=False,
        )
    )
    meta = _submit_and_commit(seed_ctx.rpc, w2b_tx)
    return meta[1], meta[0], _make_records(w2b_tx, [lbl for lbl, _ in w2b_items], meta)


def _seed_later_waves(
    seed_ctx: _WaveSeedContext,
    w1_tx: Dict[str, Any],
    w1_item_count: int,
) -> Tuple[Dict[str, int], List[str], List[MatrixCellRecord], InputCell]:
    """Commit Wave 2a (order_low + page_0..1), Wave 2b (multi-io spend), and Wave 3."""
    ckb = SHANNON_PER_CKB
    w2a_items = [
        (
            "order_low_w2",
            OutputSpec(200 * ckb, seed_ctx.locks["order_low"], None, "0x"),
        ),
        ("page_0", OutputSpec(150 * ckb, seed_ctx.locks["page_lock"], None, "0x00")),
        (
            "page_1",
            OutputSpec(
                200 * ckb,
                seed_ctx.locks["page_lock"],
                seed_ctx.types["type_empty"],
                "0x01",
            ),
        ),
    ]
    w2a_tx = _build_funded_tx(
        make_output_cell_input(w1_tx, w1_item_count),
        w2a_items,
        seed_ctx.deps,
        seed_ctx.private_key,
    )
    w2a_meta = _submit_and_commit(seed_ctx.rpc, w2a_tx)
    w2b_info = _seed_wave2b_spend(seed_ctx, w1_tx, w1_item_count)
    w3_items = [
        (
            f"page_{idx}",
            OutputSpec(
                (150 + idx * 25) * ckb,
                seed_ctx.locks["page_lock"],
                None,
                f"0x{idx:02x}",
            ),
        )
        for idx in range(2, 7)
    ]
    w3_tx = _build_funded_tx(
        make_output_cell_input(w2a_tx, len(w2a_items)),
        w3_items,
        seed_ctx.deps,
        seed_ctx.private_key,
    )
    w3_meta = _submit_and_commit(seed_ctx.rpc, w3_tx)
    return (
        {"wave2a": w2a_meta[1], "wave2b": w2b_info[0], "wave3": w3_meta[1]},
        [w2a_meta[0], w2b_info[1], w3_meta[0]],
        (
            _make_records(w2a_tx, [lbl for lbl, _ in w2a_items], w2a_meta)
            + w2b_info[2]
            + _make_records(w3_tx, [lbl for lbl, _ in w3_items], w3_meta)
        ),
        make_output_cell_input(w3_tx, len(w3_items)),
    )


def seed_golden_cell_matrix(
    rpc: Any,
    dev_ctx: Optional[DevGenesisContext] = None,
    funding_cell: Optional[InputCell] = None,
    private_key: str = ACCOUNT_PRIVATE_1,
) -> GoldenCellMatrix:
    """Seed a deterministic multi-block Golden Cell Matrix covering all Domain 3 filters."""
    ctx = dev_ctx or discover_dev_context(rpc)
    contract = deploy_always_success(
        rpc, funding_cell or ctx.account1_cell, ctx, private_key=private_key
    )
    deploy_height = rpc.get_tip_block_number()
    locks, types = _build_matrix_scripts(contract)
    seed_ctx = _WaveSeedContext(
        rpc,
        contract,
        locks,
        types,
        [ctx.secp256k1_dep_group, contract.cell_dep],
        private_key,
    )

    w1_items = _wave1_specs(locks, types)
    w1_tx = _build_funded_tx(contract.change_cell, w1_items, seed_ctx.deps, private_key)
    w1_meta = _submit_and_commit(rpc, w1_tx)
    later = _seed_later_waves(seed_ctx, w1_tx, len(w1_items))
    all_records = (
        _make_records(
            w1_tx,
            [lbl for lbl, _ in w1_items],
            w1_meta,
            spent_labels=("hist_spend_1", "hist_spend_2"),
        )
        + later[2]
    )
    return GoldenCellMatrix(
        contract=contract,
        dev_ctx=ctx,
        wave_heights={"deploy": deploy_height, "wave1": w1_meta[1], **later[0]},
        tx_hashes=(contract.tx_hash, w1_meta[0], *later[1]),
        locks=locks,
        types=types,
        live_records=tuple(rec for rec in all_records if not rec.spent),
        spent_records=tuple(rec for rec in all_records if rec.spent),
        change_cell=later[3],
    )


def seed_all_ff_boundary_cells(
    rpc: Any,
    matrix: GoldenCellMatrix,
    private_key: str = ACCOUNT_PRIVATE_1,
) -> Tuple[Tuple[MatrixCellRecord, ...], InputCell]:
    """Optional `FIND-IDX-05` helper seeding 3B/32B/33B all-`0xff` lock-arg cells."""
    ckb = SHANNON_PER_CKB
    type_code = matrix.contract.type_hash
    specs = [
        (
            "ff_3",
            OutputSpec(150 * ckb, make_script(type_code, "type", "0x" + "ff" * 3)),
        ),
        (
            "ff_32",
            OutputSpec(200 * ckb, make_script(type_code, "type", "0x" + "ff" * 32)),
        ),
        (
            "ff_33",
            OutputSpec(200 * ckb, make_script(type_code, "type", "0x" + "ff" * 33)),
        ),
    ]
    deps = [matrix.dev_ctx.secp256k1_dep_group, matrix.contract.cell_dep]
    tx_dict = _build_funded_tx(matrix.change_cell, specs, deps, private_key)
    meta = _submit_and_commit(rpc, tx_dict)
    records = tuple(_make_records(tx_dict, [lbl for lbl, _ in specs], meta))
    return records, make_output_cell_input(tx_dict, len(specs))


def _assert_oracle_uint(value: Any, label: str, max_bits: int = 64) -> int:
    assert isinstance(value, str) and _HEX_UINT_RE.fullmatch(
        value
    ), f"{label}: invalid hex uint: {value!r}"
    parsed = int(value, 16)
    assert parsed <= (1 << max_bits) - 1, f"{label}: {value!r} exceeds u{max_bits}::MAX"
    return parsed


def _assert_oracle_h256(value: Any, label: str) -> str:
    assert isinstance(value, str) and _H256_RE.fullmatch(
        value
    ), f"{label}: invalid H256: {value!r}"
    return value


def _assert_oracle_hex_bytes(value: Any, label: str) -> str:
    assert isinstance(value, str) and _HEX_BYTES_RE.fullmatch(
        value
    ), f"{label}: invalid hex bytes: {value!r}"
    return value


def _assert_oracle_script(script: Any, label: str) -> Dict[str, Any]:
    assert isinstance(
        script, dict
    ), f"{label}: expected Script dict, got {type(script).__name__}: {script!r}"
    actual_keys = set(script.keys())
    assert actual_keys == _SCRIPT_KEYS, (
        f"{label}: Script keys mismatch: actual={sorted(actual_keys, key=repr)}, "
        f"expected={sorted(_SCRIPT_KEYS, key=repr)}"
    )
    _assert_oracle_h256(script["code_hash"], f"{label}.code_hash")
    hash_type = script["hash_type"]
    assert isinstance(hash_type, str) and (
        hash_type in _VALID_HASH_TYPES or _DATA_HASH_TYPE_RE.fullmatch(hash_type)
    ), f"{label}.hash_type: invalid ScriptHashType: {hash_type!r}"
    _assert_oracle_hex_bytes(script["args"], f"{label}.args")
    return script


def _assert_oracle_cell_output(output: Any, label: str) -> Dict[str, Any]:
    assert isinstance(
        output, dict
    ), f"{label}: expected CellOutput dict, got {type(output).__name__}: {output!r}"
    actual_keys = set(output.keys())
    assert actual_keys == _CELL_OUTPUT_KEYS, (
        f"{label}: CellOutput keys mismatch: actual={sorted(actual_keys, key=repr)}, "
        f"expected={sorted(_CELL_OUTPUT_KEYS, key=repr)}"
    )
    _assert_oracle_uint(output["capacity"], f"{label}.capacity", 64)
    _assert_oracle_script(output["lock"], f"{label}.lock")
    if output["type"] is not None:
        _assert_oracle_script(output["type"], f"{label}.type")
    return output


def _apply_tx_inputs_to_oracle(
    inputs: List[Any],
    tx_ctx: Tuple[str, int, int],
    all_outputs: Dict[OutPointKey, Tuple[Dict[str, Any], str]],
    live_cells: Dict[OutPointKey, Dict[str, Any]],
) -> List[TxHistoryRecord]:
    tx_hash, block_num, tx_idx = tx_ctx
    prefix = f"block[{block_num}].transactions[{tx_idx}]"
    events: List[TxHistoryRecord] = []
    for in_idx, cell_input in enumerate(inputs):
        in_lbl = f"{prefix}.inputs[{in_idx}]"
        assert isinstance(cell_input, dict), f"{in_lbl}: must be dict"
        prev = cell_input.get("previous_output")
        assert isinstance(prev, dict), f"{in_lbl}.previous_output: must be dict"
        op_key = (
            _assert_oracle_h256(
                prev.get("tx_hash"), f"{in_lbl}.previous_output.tx_hash"
            ),
            _assert_oracle_uint(
                prev.get("index"), f"{in_lbl}.previous_output.index", 32
            ),
        )
        assert (
            op_key in all_outputs
        ), f"{in_lbl}: unknown previous_output {op_key} spent in tx {tx_hash}"
        assert (
            op_key in live_cells
        ), f"{in_lbl}: double-spend of already consumed out_point {op_key} in tx {tx_hash}"
        live_cells.pop(op_key)
        events.append(
            TxHistoryRecord(
                tx_hash,
                block_num,
                tx_idx,
                "input",
                in_idx,
                all_outputs[op_key][0],
                all_outputs[op_key][1],
            )
        )
    return events


def _apply_tx_to_oracle(
    tx_obj: Dict[str, Any],
    block_tx_pos: Tuple[int, int],
    all_outputs: Dict[OutPointKey, Tuple[Dict[str, Any], str]],
    live_cells: Dict[OutPointKey, Dict[str, Any]],
) -> List[TxHistoryRecord]:
    prefix = f"block[{block_tx_pos[0]}].transactions[{block_tx_pos[1]}]"
    assert isinstance(tx_obj, dict), f"{prefix}: expected dict, got {tx_obj!r}"
    tx_hash = _assert_oracle_h256(tx_obj.get("hash"), f"{prefix}.hash")
    inputs = tx_obj.get("inputs")
    outputs = tx_obj.get("outputs")
    outputs_data = tx_obj.get("outputs_data")
    assert isinstance(inputs, list), f"{prefix}.inputs must be list: {inputs!r}"
    assert isinstance(outputs, list), f"{prefix}.outputs must be list: {outputs!r}"
    assert isinstance(
        outputs_data, list
    ), f"{prefix}.outputs_data must be list: {outputs_data!r}"
    assert len(outputs) == len(outputs_data), (
        f"{prefix}: outputs len ({len(outputs)}) != "
        f"outputs_data len ({len(outputs_data)})"
    )

    events: List[TxHistoryRecord] = []
    if block_tx_pos[1] > 0:
        events.extend(
            _apply_tx_inputs_to_oracle(
                inputs,
                (tx_hash, block_tx_pos[0], block_tx_pos[1]),
                all_outputs,
                live_cells,
            )
        )
    for out_idx, (out, data) in enumerate(zip(outputs, outputs_data)):
        _assert_oracle_cell_output(out, f"{prefix}.outputs[{out_idx}]")
        _assert_oracle_hex_bytes(data, f"{prefix}.outputs_data[{out_idx}]")
        op_key = (tx_hash, out_idx)
        all_outputs[op_key] = (out, data)
        live_cells[op_key] = {
            "output": out,
            "output_data": data,
            "out_point": {"tx_hash": tx_hash, "index": hex(out_idx)},
            "block_number": hex(block_tx_pos[0]),
            "tx_index": hex(block_tx_pos[1]),
        }
        events.append(
            TxHistoryRecord(
                tx_hash, block_tx_pos[0], block_tx_pos[1], "output", out_idx, out, data
            )
        )
    return events


def _validate_block_header(
    block: Any, expected_height: int, prev_hash: Optional[str]
) -> Tuple[int, str, List[Any]]:
    assert isinstance(
        block, dict
    ), f"blocks[{expected_height}]: expected dict, got {block!r}"
    header = block.get("header")
    assert isinstance(
        header, dict
    ), f"blocks[{expected_height}].header: expected dict, got {header!r}"
    block_num = _assert_oracle_uint(
        header.get("number"), f"blocks[{expected_height}].header.number", 64
    )
    assert block_num == expected_height, (
        f"blocks[{expected_height}].header.number mismatch: "
        f"got {block_num}, expected {expected_height}"
    )
    block_hash = _assert_oracle_h256(
        header.get("hash"), f"blocks[{expected_height}].header.hash"
    )
    if prev_hash is not None:
        parent_hash = _assert_oracle_h256(
            header.get("parent_hash"), f"blocks[{expected_height}].header.parent_hash"
        )
        assert parent_hash == prev_hash, (
            f"Broken chain link at height {expected_height}: "
            f"parent_hash={parent_hash} != prev_hash={prev_hash}"
        )
    txs = block.get("transactions")
    assert isinstance(
        txs, list
    ), f"blocks[{expected_height}].transactions: expected list, got {txs!r}"
    return block_num, block_hash, txs


def build_oracle_from_blocks(
    blocks: Sequence[Dict[str, Any]],
    pool_consumed: Sequence[OutPointKey] = (),
) -> ChainOracleState:
    """Reconstruct complete live UTXOs and tx history purely from block dicts."""
    assert (
        isinstance(blocks, (list, tuple)) and len(blocks) > 0
    ), f"blocks must be a non-empty list/tuple, got {blocks!r}"
    all_outputs: Dict[OutPointKey, Tuple[Dict[str, Any], str]] = {}
    live_cells: Dict[OutPointKey, Dict[str, Any]] = {}
    tx_history: List[TxHistoryRecord] = []
    tip_number, tip_hash = 0, ""
    prev_hash: Optional[str] = None
    for height, block in enumerate(blocks):
        tip_number, tip_hash, txs = _validate_block_header(block, height, prev_hash)
        prev_hash = tip_hash
        for tx_idx, tx_obj in enumerate(txs):
            tx_history.extend(
                _apply_tx_to_oracle(
                    tx_obj, (tip_number, tx_idx), all_outputs, live_cells
                )
            )
    return ChainOracleState(
        tip_number=tip_number,
        tip_hash=tip_hash,
        live_cells=live_cells,
        tx_history=tuple(tx_history),
        pool_consumed=tuple(pool_consumed),
    )


def _collect_pool_consumed_inputs(rpc: Any) -> Tuple[OutPointKey, ...]:
    """Collect all input OutPoints currently consumed by pending/proposed pool txs."""
    raw_pool = rpc.get_raw_tx_pool(False)
    assert isinstance(
        raw_pool, dict
    ), f"get_raw_tx_pool(False) returned non-dict: {raw_pool!r}"
    consumed: List[OutPointKey] = []
    for bucket in ("pending", "proposed"):
        hashes = raw_pool.get(bucket, [])
        assert isinstance(hashes, list), f"raw_pool.{bucket} must be list: {hashes!r}"
        for tx_hash in hashes:
            tx_resp = rpc.get_transaction(tx_hash, "0x2", False)
            assert isinstance(
                tx_resp, dict
            ), f"get_transaction({tx_hash}) returned non-dict: {tx_resp!r}"
            tx_obj = tx_resp.get("transaction")
            if not isinstance(tx_obj, dict):
                continue
            inputs = tx_obj.get("inputs", [])
            assert isinstance(inputs, list), f"pool tx {tx_hash} inputs must be list"
            for in_idx, cell_input in enumerate(inputs):
                assert isinstance(
                    cell_input, dict
                ), f"pool tx {tx_hash} inputs[{in_idx}] must be dict"
                prev = cell_input.get("previous_output")
                assert isinstance(
                    prev, dict
                ), f"pool tx {tx_hash} inputs[{in_idx}].previous_output must be dict"
                consumed.append(
                    (
                        _assert_oracle_h256(
                            prev.get("tx_hash"), f"pool_in[{in_idx}].tx_hash"
                        ),
                        _assert_oracle_uint(
                            prev.get("index"), f"pool_in[{in_idx}].index", 32
                        ),
                    )
                )
    return tuple(consumed)


def scan_chain_oracle(
    rpc: Any,
    max_height: Optional[int] = None,
    include_tx_pool: bool = False,
) -> ChainOracleState:
    """Scan blocks `0..=tip` via Chain RPC only (zero circular indexer self-proof)."""
    expected_tip_hash: Optional[str] = None
    if max_height is None:
        tip_header = rpc.get_tip_header()
        assert isinstance(
            tip_header, dict
        ), f"get_tip_header returned non-dict: {tip_header!r}"
        target_height = _assert_oracle_uint(
            tip_header.get("number"), "tip_header.number", 64
        )
        expected_tip_hash = _assert_oracle_h256(
            tip_header.get("hash"), "tip_header.hash"
        )
    else:
        assert (
            not isinstance(max_height, bool)
            and isinstance(max_height, int)
            and max_height >= 0
        ), f"max_height must be non-negative int, got {max_height!r}"
        target_height = max_height
    blocks: List[Dict[str, Any]] = []
    for height in range(target_height + 1):
        block = rpc.get_block_by_number(hex(height))
        assert isinstance(
            block, dict
        ), f"get_block_by_number({hex(height)}) returned invalid block: {block!r}"
        blocks.append(block)
    pool_consumed = _collect_pool_consumed_inputs(rpc) if include_tx_pool else ()
    oracle = build_oracle_from_blocks(blocks, pool_consumed=pool_consumed)
    if expected_tip_hash is not None:
        assert oracle.tip_hash == expected_tip_hash, (
            f"Scanned tip block hash {oracle.tip_hash} != "
            f"get_tip_header().hash {expected_tip_hash}"
        )
    return oracle
