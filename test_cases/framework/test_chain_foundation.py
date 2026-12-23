# pylint: disable=too-many-lines
"""Foundation unit tests & real CKB smoke suite for Domain 1 (1.B.0).

Covers offline unit tests for `framework/helper/chain_builder.py`,
`framework/chain_asserter.py`, and `framework/rpc.py` (`FIND-CH-16`),
adversarial mutation tests proving every `INV-CHAIN-01..14` asserter catches
tampered/malformed payloads with `AssertionError`, and real CKB node smoke
tests exercising `test_cases/chain_v2/conftest.py` and `INV-CHAIN-01..14`.

Note: Intentionally carries ZERO 300-point business atomic ID annotations
(`CBH-*`/`CPD-*`/`CES-*`/`CMM-*`), which belong to `1.B.1`..`1.B.6`.
"""

from contextlib import ExitStack
from copy import deepcopy
import json
import os
from pathlib import Path
import struct
from typing import Any, Dict, Tuple
from unittest.mock import Mock

import pytest

from framework.chain_asserter import (
    ChainAsserter,
    ChainReconcileOptions,
    ChainSnapshot,
    EconomicOracleInputs,
    assert_block_filter_schema,
    assert_block_template_schema,
    assert_block_view_schema,
    assert_block_with_cycles_schema,
    assert_blockchain_info_schema,
    assert_consensus_schema,
    assert_deployments_info_schema,
    assert_economic_state_schema,
    assert_epoch_view_schema,
    assert_header_view_schema,
    assert_live_cell_schema,
    assert_transaction_deep_schema,
    assert_transaction_proof_schema,
    assert_tx_and_witness_proof_schema,
    assert_wire_bool,
    assert_wire_int,
    assert_wire_proposal_short_id,
    assert_wire_u256,
    assert_wire_uint128,
    calc_economic_state_oracle,
    calc_epoch_block_primary_reward,
    calc_epoch_block_secondary_issuance,
    calc_median_timestamp,
    compact_to_difficulty,
    difficulty_to_compact,
)
from framework.config import ACCOUNT_PRIVATE_1, ACCOUNT_PRIVATE_2
from framework.helper.chain_builder import (
    DAO_AR_SCALE,
    DaoFieldStats,
    DaoWithdrawP1Params,
    DaoWithdrawP2Params,
    DualNodeForkSpec,
    HEADER_MOLECULE_BYTES,
    InputCell,
    OutputSpec,
    PureBlockBuildOptions,
    SHANNON_PER_CKB,
    SideChainBlockOptions,
    TxBuildParams,
    ZERO_H256,
    build_block_from_template_pure,
    build_dao_deposit_tx,
    build_dao_withdraw_p1_tx,
    build_dao_withdraw_p2_tx,
    build_side_chain_block,
    build_transfer_tx,
    build_versionbits_message,
    calc_block_filter_hash,
    calc_cbmt_root,
    calc_dao_maximum_withdraw_oracle,
    calc_dao_withdraw_since,
    calc_extra_hash,
    calc_header_hash,
    calc_proposals_hash,
    calc_script_hash,
    calc_transactions_root,
    calc_tx_hash,
    ckb_blake2b,
    create_dual_node_fork,
    decode_gcs_filter,
    discover_dao_context,
    gcs_contains,
    gcs_match_any,
    make_output_cell_input,
    make_secp_lock,
    mine_block_pure,
    mine_empty_blocks,
    mine_tx_to_state,
    pack_block,
    pack_cellbase_witness,
    pack_dao_field,
    pack_epoch_number_with_fraction,
    pack_header,
    pack_uncle_block,
    proposal_short_id,
    reconstruct_cbmt_root,
    serialized_size_without_uncle_proposals,
    siphash24,
    submit_block_without_verify,
    unpack_block,
    unpack_cellbase_witness,
    unpack_dao_field,
    unpack_epoch_number_with_fraction,
    unpack_header_208b,
    unpack_uncle_block,
    wait_until,
    write_custom_chain_spec,
)
from framework.helper.tx_pool_builder import private_key_to_lock_arg
from framework.light_fixture import assert_jsonrpc_error
from framework.rpc import RPCClient
from framework.test_node import CkbNode
from framework.util import get_project_root
from test_cases.chain_v2.conftest import (  # pylint: disable=unused-import
    ChainGoldenState,
    CustomNodeSpec,
    _resolve_chain_config_path,
    fixture_chain_asserter,
    fixture_chain_custom_node_factory,
    fixture_chain_dual_nodes,
    fixture_chain_golden_bundle,
    fixture_chain_golden_node,
    fixture_chain_golden_state,
)

pytestmark = [pytest.mark.foundation, pytest.mark.domain_chain]

_SAMPLE_H256 = "0x" + "11" * 32
_SAMPLE_H256_B = "0x" + "22" * 32
_SAMPLE_PROP = "0x" + "aa" * 10


def _sample_header(nonce: str = "0x0", number: str = "0x1") -> Dict[str, str]:
    return {
        "version": "0x0",
        "compact_target": "0x20010000",
        "timestamp": "0x18e00000000",
        "number": number,
        "epoch": "0x3e80001000000",
        "parent_hash": _SAMPLE_H256,
        "transactions_root": _SAMPLE_H256_B,
        "proposals_hash": ZERO_H256,
        "extra_hash": ZERO_H256,
        "dao": pack_dao_field(DaoFieldStats(10**18, DAO_AR_SCALE, 10**10, 10**17)),
        "nonce": nonce,
    }


def _sample_tx() -> Dict[str, Any]:
    lock = make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_1))
    inp = InputCell(_SAMPLE_H256, 0, 500 * SHANNON_PER_CKB, lock)
    return build_transfer_tx(TxBuildParams(inputs=[inp], fee=5_000, sign=False))


def _sample_block(with_extension: bool = False) -> Dict[str, Any]:
    tx_obj = _sample_tx()
    uncle_hdr = _sample_header(nonce="0x7", number="0x1")
    uncle_hdr["hash"] = calc_header_hash(uncle_hdr)
    uncle = {"header": uncle_hdr, "proposals": [_SAMPLE_PROP]}
    extension = "0x" + "ef" * 32 if with_extension else None
    hdr = _sample_header(nonce="0x2", number="0x2")
    hdr["transactions_root"] = calc_transactions_root([tx_obj])
    hdr["proposals_hash"] = calc_proposals_hash([_SAMPLE_PROP])
    hdr["extra_hash"] = calc_extra_hash([uncle], extension)
    hdr["hash"] = calc_header_hash(hdr)
    block: Dict[str, Any] = {
        "header": hdr,
        "uncles": [uncle],
        "transactions": [{**tx_obj, "hash": calc_tx_hash(tx_obj)}],
        "proposals": [_SAMPLE_PROP],
    }
    if with_extension:
        block["extension"] = extension
    return block


# ---------------------------------------------------------------------------
# 1. Offline Unit Tests (< 1s, zero CKB binary needed)
# ---------------------------------------------------------------------------


def test_unit_rpc_find_ch_16_compat(monkeypatch):
    """Verify `FIND-CH-16` fixes in `framework/rpc.py` preserve 100% compatibility."""
    post = Mock(return_value=Mock(json=lambda: {"result": "ok"}))
    monkeypatch.setattr("framework.rpc.requests.post", post)
    client = RPCClient("http://127.0.0.1:8114")

    client.get_header(_SAMPLE_H256)
    assert json.loads(post.call_args.kwargs["data"])["params"] == [_SAMPLE_H256]

    client.get_header(_SAMPLE_H256, "0x0")
    assert json.loads(post.call_args.kwargs["data"])["params"] == [_SAMPLE_H256, "0x0"]

    client.get_header_by_number("0x0")
    assert json.loads(post.call_args.kwargs["data"])["params"] == ["0x0"]

    client.get_header_by_number("0x0", "0x0")
    assert json.loads(post.call_args.kwargs["data"])["params"] == ["0x0", "0x0"]

    client.get_block_template()
    assert json.loads(post.call_args.kwargs["data"])["params"] == []

    client.get_block_template("0x91c08", "0x5dc", "0x0")
    assert json.loads(post.call_args.kwargs["data"])["params"] == [
        "0x91c08",
        "0x5dc",
        "0x0",
    ]

    client.process_block_without_verify({"header": {}}, True)
    req = json.loads(post.call_args.kwargs["data"])
    assert req["method"] == "process_block_without_verify"
    assert req["params"] == [{"header": {}}, True]


def test_unit_header_208b_and_block_v1_molecule_roundtrip():
    """Verify fixed 208B `struct Header`, `UncleBlock`, `Block` & `BlockV1` codecs."""
    hdr = _sample_header(nonce="0x123456789abcdef0123456789abcdef0")
    packed_hdr = pack_header(hdr)
    assert len(packed_hdr) == HEADER_MOLECULE_BYTES
    assert unpack_header_208b(packed_hdr, include_hash=False) == hdr
    decoded_view = unpack_header_208b(packed_hdr, include_hash=True)
    assert decoded_view["hash"] == calc_header_hash(hdr)
    assert_header_view_schema(decoded_view)

    for bad_len in (207, 209):
        with pytest.raises(ValueError, match="208 bytes"):
            unpack_header_208b(b"\x00" * bad_len)

    for with_ext in (False, True):
        blk = _sample_block(with_extension=with_ext)
        assert_block_view_schema(blk)
        packed_blk = pack_block(blk)
        assert unpack_block(packed_blk, include_hashes=True) == blk
        assert serialized_size_without_uncle_proposals(blk) == len(packed_blk) - 10

    uncle = _sample_block()["uncles"][0]
    assert unpack_uncle_block(pack_uncle_block(uncle), include_hash=True) == uncle


def test_unit_cellbase_witness_and_versionbits():
    lock = make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_1))
    msg = build_versionbits_message([1, 5], b" ckb-test")
    assert struct.unpack_from("<I", msg, 0)[0] == (1 << 1) | (1 << 5)
    assert msg[4:] == b" ckb-test"
    packed = pack_cellbase_witness(lock, msg)
    dec_lock, dec_msg = unpack_cellbase_witness(packed)
    assert dec_lock == lock and dec_msg == msg

    with pytest.raises(ValueError, match="out of range"):
        build_versionbits_message([29])


def test_unit_cbmt_merkle_root_and_proof_reconstruction():
    assert calc_cbmt_root([]) == b"\x00" * 32
    leaves = [ckb_blake2b(f"tx-{i}".encode()) for i in range(5)]
    assert calc_cbmt_root([leaves[0]]) == leaves[0]
    root5 = calc_cbmt_root(leaves)
    # Build full CBMT node array to verify exact proof reconstruction for subsets
    nodes = [b""] * 4 + list(leaves)
    for idx in range(3, -1, -1):
        nodes[idx] = ckb_blake2b(nodes[2 * idx + 1] + nodes[2 * idx + 2])
    assert nodes[0] == root5
    # Single leaf proof for index 4 (leaf 0 -> parent 1, sibling 3; parent 0, sibling 2)
    assert reconstruct_cbmt_root([4], [leaves[0]], [nodes[3], nodes[2]]) == root5
    # Two-leaf proof for leaves 1 & 2 (indices 5 & 6 -> sibling pair under node 2)
    assert reconstruct_cbmt_root([5, 6], [leaves[1], leaves[2]], [nodes[1]]) == root5
    # Negative cases: duplicate index, missing lemma, extra trailing lemma
    with pytest.raises(ValueError, match="Duplicate"):
        reconstruct_cbmt_root([4, 4], [leaves[0], leaves[0]], [nodes[3], nodes[2]])
    with pytest.raises(ValueError, match="Missing"):
        reconstruct_cbmt_root([4], [leaves[0]], [nodes[3]])
    with pytest.raises(ValueError, match="Unused"):
        reconstruct_cbmt_root([4], [leaves[0]], [nodes[3], nodes[2], b"\x00" * 32])


def test_unit_siphash24_gcs_filter_and_inner_hash():
    key0, key1 = struct.unpack("<2Q", bytes(range(16)))
    assert siphash24(bytes(range(15)), key0, key1) == 0xA129CA6149BE45E5

    # Real CKB genesis filter payload from dev.toml
    real_f0 = "0x08000000000000002151287a84cd9ea77de53496038e51a078dd67b334"
    count, vals = decode_gcs_filter(real_f0)
    assert count == 8 and len(vals) == 8 and vals == sorted(vals)
    acct1_sh = calc_script_hash(
        make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_1))
    )
    acct2_sh = calc_script_hash(
        make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_2))
    )
    assert gcs_contains(real_f0, acct1_sh)
    assert gcs_contains(real_f0, acct2_sh)
    assert gcs_match_any(real_f0, [ZERO_H256, acct1_sh])

    # Empty filter (8 zero bytes)
    empty_flt = "0x" + "00" * 8
    assert decode_gcs_filter(empty_flt) == (0, [])
    assert not gcs_contains(empty_flt, acct1_sh)

    # FIND-CH-12 inner hash verification: blake2b(parent || blake2b(data))
    exp_f0_hash = "0x96dd5bb0ad6cbd7841c00c158b56aca748842c56eb835dee4ba4371af9220e63"
    assert calc_block_filter_hash(ZERO_H256, real_f0) == exp_f0_hash

    with pytest.raises(ValueError, match="short"):
        decode_gcs_filter("0x0102")
    with pytest.raises(ValueError, match="Truncated"):
        decode_gcs_filter("0x0500000000000000ff")


def test_unit_dao_economic_median_difficulty_oracles():
    stats = DaoFieldStats(10**18, DAO_AR_SCALE + 12345, 50_000, 3 * 10**17)
    assert unpack_dao_field(pack_dao_field(stats)) == stats

    assert (
        calc_dao_maximum_withdraw_oracle(
            capacity=1_000 * SHANNON_PER_CKB,
            occupied=102 * SHANNON_PER_CKB,
            deposit_ar=DAO_AR_SCALE,
            withdraw_ar=DAO_AR_SCALE + DAO_AR_SCALE // 100,
        )
        == 102 * SHANNON_PER_CKB + (898 * SHANNON_PER_CKB * 101) // 100
    )

    # RFC0023 DAO withdraw since (180-epoch lock cycles)
    dep_ep = pack_epoch_number_with_fraction(1, 2, 10)
    w_ep_same_cycle = pack_epoch_number_with_fraction(181, 2, 10)
    w_ep_next_cycle = pack_epoch_number_with_fraction(181, 3, 10)
    assert unpack_epoch_number_with_fraction(
        calc_dao_withdraw_since(dep_ep, w_ep_same_cycle) & ((1 << 56) - 1)
    ) == (181, 2, 10)
    assert unpack_epoch_number_with_fraction(
        calc_dao_withdraw_since(dep_ep, w_ep_next_cycle) & ((1 << 56) - 1)
    ) == (361, 2, 10)

    # FIND-CH-14: per-tx 40/60 rounding differs from aggregate rounding!
    # For fees=(1, 1, 1) with 4/10 ratio: floor(1*4/10)=0 per tx -> committed=3 (NOT 3-1=2!)
    econ = calc_economic_state_oracle(
        EconomicOracleInputs(
            block_number=5,
            block_tx_fees=(1, 1, 1),
            earliest_proposed_tx_fees=(1, 1, 1, 7),
            parent_dao=stats,
            epoch_primary_reward=1000,
            epoch_secondary_issuance=500,
            proposer_ratio=(4, 10),
        )
    )
    assert econ["committed"] == 3
    assert econ["proposal"] == 2  # only fee=7 contributes floor(7*4/10)=2
    assert econ["secondary"] == (500 * stats.u_occupied) // stats.c_total
    assert econ["total_cellbase"] == 1000 + econ["secondary"] + 3 + 2

    # Primary & secondary block reward remainder distribution
    assert calc_epoch_block_primary_reward(1003, 10, (0, 10, 2)) == 101
    assert calc_epoch_block_primary_reward(1003, 10, (0, 10, 3)) == 100
    assert calc_epoch_block_secondary_issuance(1003, 10, 2) == 101
    assert calc_epoch_block_secondary_issuance(1003, 10, 3) == 100

    # FIND-CH-14: upper-middle median timestamp for even length
    assert calc_median_timestamp([40, 10, 30, 20]) == 30
    assert calc_median_timestamp([40, 10, 30]) == 30

    # Compact target <-> difficulty
    assert compact_to_difficulty(0x20010000) == 0x100
    assert difficulty_to_compact(0x100) == 0x20010000


def _sample_cellbase_tx() -> Dict[str, Any]:
    lock = make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_1))
    return {
        "version": "0x0",
        "cell_deps": [],
        "header_deps": [],
        "inputs": [
            {
                "previous_output": {"tx_hash": ZERO_H256, "index": "0xffffffff"},
                "since": "0x2",
            }
        ],
        "outputs": [],
        "outputs_data": [],
        "witnesses": ["0x" + pack_cellbase_witness(lock, b"test").hex()],
    }


def test_unit_pure_template_builder_and_custom_spec(tmp_path: Path):
    tx_a = _sample_tx()
    tx_a_h = calc_tx_hash(tx_a)
    cb_tx = _sample_cellbase_tx()
    cb_hash = calc_tx_hash(cb_tx)
    uncle_hdr = _sample_header(nonce="0x5", number="0x1")
    uncle_hash = calc_header_hash(uncle_hdr)
    template = {
        "version": "0x0",
        "compact_target": "0x20010000",
        "current_time": "0x18e00000000",
        "number": "0x2",
        "epoch": "0x3e80002000000",
        "parent_hash": _SAMPLE_H256,
        "cycles_limit": "0x2540be400",
        "bytes_limit": "0x91c08",
        "uncles_count_limit": "0x2",
        "uncles": [
            {
                "hash": uncle_hash,
                "required": False,
                "proposals": [_SAMPLE_PROP],
                "header": uncle_hdr,
            }
        ],
        "transactions": [
            {
                "hash": tx_a_h,
                "required": False,
                "cycles": "0x100",
                "depends": None,
                "data": tx_a,
            }
        ],
        "proposals": [_SAMPLE_PROP],
        "cellbase": {"hash": cb_hash, "cycles": None, "data": cb_tx},
        "work_id": "0x1",
        "dao": pack_dao_field(DaoFieldStats(10**18, DAO_AR_SCALE, 0, 10**17)),
        "extension": "0x" + "cd" * 32,
    }
    assert_block_template_schema(template)
    snapshot_before = deepcopy(template)

    # N1: extra_transactions must deduplicate BOTH tx_a AND template cellbase.data!
    blk = build_block_from_template_pure(
        template,
        PureBlockBuildOptions(
            extra_transactions=[cb_tx, tx_a, tx_a],
            extra_proposals=[_SAMPLE_PROP],
        ),
    )
    assert template == snapshot_before, "Input template must NEVER be mutated"
    assert len(blk["transactions"]) == 2
    assert calc_tx_hash(blk["transactions"][0]) == cb_hash
    assert calc_tx_hash(blk["transactions"][1]) == tx_a_h
    assert len(blk["uncles"]) == 1
    assert blk["header"]["transactions_root"] == calc_transactions_root(
        blk["transactions"]
    )
    assert blk["header"]["proposals_hash"] == calc_proposals_hash(blk["proposals"])
    assert blk["header"]["extra_hash"] == calc_extra_hash(
        blk["uncles"], blk["extension"]
    )

    zero_blk = build_block_from_template_pure(
        template, PureBlockBuildOptions(use_zero_roots=True)
    )
    assert zero_blk["header"]["transactions_root"] == ZERO_H256

    # Custom chain spec writer
    base_spec = Path(get_project_root()) / "source/template/ckb/v210/specs/dev.toml"
    dest = tmp_path / "custom_dev.toml"
    write_custom_chain_spec(
        base_spec,
        {
            "params": {
                "genesis_epoch_length": 4,
                "permanent_difficulty_in_dummy": False,
                "max_block_bytes": 597000,
            },
            "params.hardfork": {"ckb2023": 5},
        },
        dest,
    )
    rendered = dest.read_text(encoding="utf-8")
    assert "genesis_epoch_length = 4" in rendered
    assert "permanent_difficulty_in_dummy = false" in rendered
    assert "max_block_bytes = 597000" in rendered
    assert "ckb2023 = 5" in rendered


def test_unit_asserter_strict_wire_and_no_raw_exceptions():
    """Verify strict `\\A...\\Z` checks & AssertionError on all malformed inputs."""
    with pytest.raises(AssertionError):
        assert_wire_uint128("0x1\n", "u128")
    with pytest.raises(AssertionError):
        assert_wire_u256("0x" + "1" + "0" * 64, "u256_ovf")
    with pytest.raises(AssertionError):
        assert_wire_proposal_short_id(_SAMPLE_PROP + "\n", "prop_nl")
    with pytest.raises(AssertionError):
        assert_wire_bool(1, "bool_int")
    with pytest.raises(AssertionError):
        assert_wire_int(True, "int_bool")

    # Every schema validator rejects non-dict, missing keys, bad/unhashable enums
    validators = (
        assert_header_view_schema,
        assert_block_view_schema,
        assert_block_with_cycles_schema,
        assert_block_filter_schema,
        assert_live_cell_schema,
        assert_transaction_proof_schema,
        assert_tx_and_witness_proof_schema,
        assert_economic_state_schema,
        assert_epoch_view_schema,
        assert_blockchain_info_schema,
        assert_consensus_schema,
        assert_deployments_info_schema,
        assert_block_template_schema,
    )
    for validator in validators:
        for bad_val in (None, "str", [], {}):
            with pytest.raises(AssertionError):
                validator(bad_val)

    # Unhashable enum & forbidden "dead" status raise AssertionError (NOT TypeError)
    for bad_status in ("dead", [], {}):
        with pytest.raises(AssertionError):
            assert_live_cell_schema(
                {"status": bad_status, "cell": None, "block_hash": None}
            )
    with pytest.raises(AssertionError):
        assert_deployments_info_schema(
            {
                "hash": _SAMPLE_H256,
                "epoch": "0x0",
                "deployments": {
                    "light_client": {
                        "bit": True,  # bool must be rejected!
                        "start": "0x0",
                        "timeout": "0x0",
                        "min_activation_epoch": "0x0",
                        "period": "0xa",
                        "threshold": {"numer": "0x3", "denom": "0x4"},
                        "since": "0x0",
                        "state": "active",
                    }
                },
            }
        )


def _mock_consensus() -> Dict[str, Any]:
    return {
        "id": "ckb_dev",
        "genesis_hash": _SAMPLE_H256,
        "dao_type_hash": _SAMPLE_H256,
        "secp256k1_blake160_sighash_all_type_hash": _SAMPLE_H256,
        "secp256k1_blake160_multisig_all_type_hash": _SAMPLE_H256,
        "initial_primary_epoch_reward": "0x100",
        "secondary_epoch_reward": "0x100",
        "max_uncles_num": "0x2",
        "orphan_rate_target": {"numer": "0x1", "denom": "0x28"},
        "epoch_duration_target": "0x50",
        "tx_proposal_window": {"closest": "0x2", "farthest": "0xa"},
        "proposer_reward_ratio": {"numer": "0x4", "denom": "0xa"},
        "cellbase_maturity": "0x0",
        "median_time_block_count": "0x25",
        "max_block_cycles": "0x100",
        "max_block_bytes": "0x91c08",
        "block_version": "0x0",
        "tx_version": "0x0",
        "type_id_code_hash": _SAMPLE_H256,
        "max_block_proposals_limit": "0x5dc",
        "primary_epoch_reward_halving_interval": "0x2238",
        "permanent_difficulty_in_dummy": True,
        "hardfork_features": [
            {"rfc": f"00{i}", "epoch_number": "0x0"} for i in range(9)
        ],
        "softforks": {},
    }


def test_unit_asserter_catches_tampered_invariants():
    """Negative mutation tests proving `ChainAsserter` catches subtle tampering."""
    blk = _sample_block(with_extension=True)
    blk_h = blk["header"]["hash"]
    blk_v0 = "0x" + pack_block(blk).hex()
    hdr_v0 = "0x" + pack_header(blk["header"]).hex()
    base_cons = _mock_consensus()
    snap = ChainSnapshot(
        tip_number=2,
        tip_header=blk["header"],
        tip_hash_by_num=blk_h,
        current_epoch={
            "number": "0x0",
            "start_number": "0x0",
            "length": "0x3e8",
            "compact_target": "0x20010000",
        },
        blockchain_info={
            "chain": "ckb_dev",
            "median_time": "0x18e00000000",
            "epoch": "0x3e80001000000",
            "difficulty": "0x101",  # tampered (+1)
            "is_initial_block_download": False,
            "alerts": [],
        },
        deployments_info={"hash": blk_h, "epoch": "0x1", "deployments": {}},
        consensus={**base_cons, "genesis_hash": blk_h},
        tip_median_time=0x18E00000000,
    )

    # 1. INV-CHAIN-01/05: 1-byte tampered v=0 header caught
    rpc = Mock()
    rpc.get_block_hash.side_effect = lambda n: None if n == "0x3" else blk_h
    rpc.get_tip_header.return_value = hdr_v0[:-2] + (
        "ff" if hdr_v0[-2:] != "ff" else "00"
    )
    with pytest.raises(AssertionError):
        ChainAsserter(rpc).assert_inv_chain_01_05_headers_and_blocks(snap, [2])

    # 2. INV-CHAIN-02: extra cycle entry caught (including get_block_by_number v0)
    rpc2 = Mock()
    rpc2.get_block.side_effect = [
        {"block": blk, "cycles": ["0x10"]},
        {"block": blk_v0, "cycles": ["0x10"]},
    ]
    rpc2.get_block_by_number.side_effect = [
        {"block": blk, "cycles": ["0x10"]},
        {"block": blk_v0, "cycles": ["0x10"]},
    ]
    with pytest.raises(AssertionError, match="cycles length"):
        ChainAsserter(rpc2).assert_inv_chain_02_cycles_and_dao(
            blk_h, expected_dao=blk["header"]["dao"]
        )

    # 3. INV-CHAIN-03: fork block leaking into get_block caught
    rpc3 = Mock()
    rpc3.get_fork_block.side_effect = [blk, blk_v0]
    rpc3.get_block.return_value = blk
    with pytest.raises(AssertionError):
        ChainAsserter(rpc3).assert_inv_chain_03_fork_isolation(blk_h)

    # 4. INV-CHAIN-04: tampered filter hash caught
    rpc4 = Mock()
    rpc4.get_block_hash.return_value = blk_h
    rpc4.get_block_filter.return_value = {"data": "0x" + "00" * 8, "hash": _SAMPLE_H256}
    with pytest.raises(AssertionError, match="BlockFilter hash mismatch"):
        ChainAsserter(rpc4).assert_inv_chain_04_filter_chain([0])

    # 5. INV-CHAIN-12: lower-middle instead of upper-middle median timestamp caught
    rpc12 = Mock()
    rpc12.get_consensus.return_value = base_cons
    hdr0 = {**_sample_header(number="0x0"), "timestamp": "0x10", "hash": _SAMPLE_H256}
    hdr1 = {
        **_sample_header(number="0x1"),
        "timestamp": "0x20",
        "parent_hash": _SAMPLE_H256,
        "hash": _SAMPLE_H256_B,
    }
    rpc12.get_header.side_effect = [hdr1, hdr0]
    rpc12.get_block_median_time.return_value = "0x10"
    with pytest.raises(AssertionError, match="median_time mismatch"):
        ChainAsserter(rpc12).assert_inv_chain_12_median_time(_SAMPLE_H256_B)

    # 6. INV-CHAIN-11 & 13: tampered difficulty & deployments_info.epoch caught
    with pytest.raises(AssertionError):
        ChainAsserter(Mock()).assert_inv_chain_11_blockchain_info(snap)
    rpc13 = Mock()
    rpc13.get_block_hash.return_value = blk_h
    with pytest.raises(AssertionError):
        ChainAsserter(rpc13).assert_inv_chain_13_consensus_and_deployments(snap)


def test_unit_regression_b1_b3_deep_validation_and_zero_div():
    """Verify B1 (`INV-CHAIN-02` v0/DAO) & B3 (deep schema, no raw exceptions)."""
    blk = _sample_block(with_extension=True)
    blk_h = blk["header"]["hash"]
    blk_v0 = "0x" + pack_block(blk).hex()

    # B1: INV-CHAIN-02 catches get_block_by_number(v0, with_cycles=True) mismatch
    rpc_b1 = Mock()
    rpc_b1.get_block.side_effect = [
        {"block": blk, "cycles": []},
        {"block": blk_v0, "cycles": []},
    ]
    rpc_b1.get_block_by_number.side_effect = [
        {"block": blk, "cycles": []},
        {"block": blk_v0, "cycles": ["0x1"]},  # mismatched v0 by_number cycles!
    ]
    with pytest.raises(AssertionError, match="v0, with_cycles"):
        ChainAsserter(rpc_b1).assert_inv_chain_02_cycles_and_dao(blk_h)

    # B1: INV-CHAIN-02 catches expected_dao mismatch
    rpc_dao = Mock()
    rpc_dao.get_block.side_effect = [
        {"block": blk, "cycles": []},
        {"block": blk_v0, "cycles": []},
    ]
    rpc_dao.get_block_by_number.side_effect = [
        {"block": blk, "cycles": []},
        {"block": blk_v0, "cycles": []},
    ]
    with pytest.raises(AssertionError, match="header.dao mismatch"):
        ChainAsserter(rpc_dao).assert_inv_chain_02_cycles_and_dao(
            blk_h, expected_dao=_SAMPLE_H256
        )

    # B3: deep nested tx malformations raise AssertionError (not KeyError/TypeError)
    bad_blk = deepcopy(blk)
    bad_blk["transactions"][0]["inputs"][0]["previous_output"] = "not-a-dict"
    with pytest.raises(AssertionError):
        assert_block_view_schema(bad_blk)

    bad_tx = deepcopy(blk["transactions"][0])
    bad_tx["outputs"][0]["lock"]["hash_type"] = "bogus"
    with pytest.raises(AssertionError):
        assert_transaction_deep_schema(bad_tx)

    bad_tx_nl = deepcopy(blk["transactions"][0])
    bad_tx_nl["outputs_data"][0] = "0x00\n"
    with pytest.raises(AssertionError):
        assert_transaction_deep_schema(bad_tx_nl)

    # B3: zero denominators raise AssertionError / ValueError (never ZeroDivisionError)
    with pytest.raises(AssertionError, match="epoch_len"):
        calc_epoch_block_primary_reward(1000, 10, (0, 0, 0))
    with pytest.raises(AssertionError, match="epoch_len"):
        calc_epoch_block_secondary_issuance(1000, 0, 0)
    with pytest.raises(AssertionError, match="c_total"):
        calc_economic_state_oracle(
            EconomicOracleInputs(1, (), (), DaoFieldStats(0, 1, 0, 0), 100, 100)
        )
    with pytest.raises(ValueError, match="deposit_ar"):
        calc_dao_maximum_withdraw_oracle(1000, 100, 0, 100)

    # B3: out-of-range output index in INV-CHAIN-09 raises AssertionError (not IndexError)
    rpc_dao9 = Mock()
    rpc_dao9.calculate_dao_maximum_withdraw.return_value = "0x100"
    rpc_dao9.get_transaction.return_value = {
        "transaction": blk["transactions"][0],
        "cycles": None,
        "time_added_to_pool": None,
        "fee": None,
        "min_replace_fee": None,
        "tx_status": {
            "status": "committed",
            "block_number": "0x2",
            "block_hash": blk_h,
            "tx_index": "0x0",
            "reason": None,
        },
    }
    rpc_dao9.get_header.return_value = blk["header"]
    with pytest.raises(AssertionError, match="out of range"):
        ChainAsserter(rpc_dao9).assert_inv_chain_09_dao_withdraw(
            {"tx_hash": blk["transactions"][0]["hash"], "index": "0x9"}, blk_h
        )


def test_unit_regression_m1_m2_height_binding_raw_tip_and_filter_reconcile():
    """Verify M1 (height binding & raw tip wire hex) & M2 (no silent filter skip)."""
    blk = _sample_block(with_extension=True)
    blk_h = blk["header"]["hash"]
    hdr_v0 = "0x" + pack_header(blk["header"]).hex()
    base_cons = {**_mock_consensus(), "genesis_hash": blk_h}

    # M1: raw get_tip_block_number rejects trailing newline
    rpc_raw = Mock()
    rpc_raw.call_raw.return_value = Mock(json=lambda: {"result": "0x2\n"})
    with pytest.raises(AssertionError, match="get_tip_block_number"):
        ChainAsserter(rpc_raw).capture()

    # M1: get_tip_header("0x0") returning None fails when check_molecule_v0=True
    snap = ChainSnapshot(
        tip_number=2,
        tip_header=blk["header"],
        tip_hash_by_num=blk_h,
        current_epoch={
            "number": "0x0",
            "start_number": "0x0",
            "length": "0x3e8",
            "compact_target": "0x20010000",
        },
        blockchain_info={
            "chain": "ckb_dev",
            "median_time": "0x18e00000000",
            "epoch": blk["header"]["epoch"],
            "difficulty": "0x100",
            "is_initial_block_download": False,
            "alerts": [],
        },
        deployments_info={"hash": blk_h, "epoch": "0x0", "deployments": {}},
        consensus=base_cons,
        tip_median_time=0x18E00000000,
        tip_filter=None,
    )
    rpc_none_v0 = Mock()
    rpc_none_v0.get_block_hash.side_effect = lambda n: None if n == "0x3" else blk_h
    rpc_none_v0.get_tip_header.return_value = None
    with pytest.raises(AssertionError, match="must not be None"):
        ChainAsserter(rpc_none_v0).assert_inv_chain_01_05_headers_and_blocks(snap, [2])

    # M1: get_header_by_number returning block #2 when asked for height #1 is caught!
    rpc_wrong_h = Mock()
    rpc_wrong_h.get_block_hash.side_effect = lambda n: None if n == "0x3" else blk_h
    rpc_wrong_h.get_tip_header.return_value = hdr_v0
    rpc_wrong_h.get_header.return_value = blk["header"]
    rpc_wrong_h.get_header_by_number.return_value = blk["header"]
    rpc_wrong_h.get_block.return_value = blk
    rpc_wrong_h.get_block_by_number.return_value = blk
    with pytest.raises(AssertionError, match="requested height 1"):
        ChainAsserter(rpc_wrong_h).assert_inv_chain_01_05_headers_and_blocks(
            snap, [1], check_molecule_v0=False
        )

    # M2: assert_all with check_filter_chain=True fails when snap.tip_filter is None
    with pytest.raises(AssertionError, match="snap.tip_filter is None"):
        ChainAsserter(rpc_wrong_h).assert_all(
            snap,
            ChainReconcileOptions(
                check_filter_chain=True, check_molecule_v0=False, sample_heights=(2,)
            ),
        )


def test_unit_regression_m3_m4_m5_m6_n2_invariants():
    """Verify M3 (proposal tamper), M4 (high epoch), M5 (IBD/dev), M6 (template), N2."""
    blk = _sample_block(with_extension=True)
    blk_h = blk["header"]["hash"]
    blk_v0 = "0x" + pack_block(blk).hex()
    base_cons = {**_mock_consensus(), "genesis_hash": blk_h}

    # M4: high epoch (>20) full-range default catches broken middle epoch (12),
    # and sample_only=True still catches broken adjacent pair (24->25)
    full_ep_map = {
        hex(i): {
            "number": hex(i),
            "start_number": hex(i * 4 + (1 if i >= 12 else 0)),
            "length": "0x4",
            "compact_target": "0x20010000",
        }
        for i in range(26)
    }
    rpc_ep_mid = Mock()
    rpc_ep_mid.get_epoch_by_number.side_effect = full_ep_map.get
    tip_ep25 = {
        **blk["header"],
        "number": "0x65",
        "epoch": hex(pack_epoch_number_with_fraction(25, 0, 4)),
    }
    snap_ep25 = ChainSnapshot(
        tip_number=0x65,
        tip_header=tip_ep25,
        tip_hash_by_num=blk_h,
        current_epoch=full_ep_map["0x19"],
        blockchain_info={
            "chain": "ckb_dev",
            "median_time": "0x18e00000000",
            "epoch": tip_ep25["epoch"],
            "difficulty": "0x100",
            "is_initial_block_download": False,
            "alerts": [],
        },
        deployments_info={"hash": blk_h, "epoch": "0x19", "deployments": {}},
        consensus=base_cons,
        tip_median_time=0x18E00000000,
    )
    with pytest.raises(AssertionError, match="Epoch 12 start_number"):
        ChainAsserter(rpc_ep_mid).assert_inv_chain_10_epochs(snap_ep25)

    ep_map_sample = {
        **full_ep_map,
        "0x18": {
            "number": "0x18",
            "start_number": "0x60",
            "length": "0x4",
            "compact_target": "0x20010000",
        },
        "0x19": {
            "number": "0x19",
            "start_number": "0x65",
            "length": "0x4",
            "compact_target": "0x20010000",
        },
    }
    rpc_ep = Mock()
    rpc_ep.get_epoch_by_number.side_effect = ep_map_sample.get
    with pytest.raises(AssertionError, match="Epoch 25 start_number"):
        ChainAsserter(rpc_ep).assert_inv_chain_10_epochs(snap_ep25, sample_only=True)

    # M5: IBD one-way latch catches False -> True reversion; reset_ibd_latch allows it
    ibd_asserter = ChainAsserter(Mock())
    ibd_asserter.assert_inv_chain_11_blockchain_info(snap_ep25)
    reverted_snap = ChainSnapshot(
        **{
            **snap_ep25.__dict__,
            "blockchain_info": {
                **snap_ep25.blockchain_info,
                "is_initial_block_download": True,
            },
        }
    )
    with pytest.raises(AssertionError, match="reverted to True"):
        ibd_asserter.assert_inv_chain_11_blockchain_info(reverted_snap)
    ibd_asserter.reset_ibd_latch()
    ibd_asserter.assert_inv_chain_11_blockchain_info(reverted_snap)

    # M5: INV-CHAIN-13 dev chain requires light_client active & since=0x0
    rpc_dev = Mock()
    rpc_dev.get_block_hash.return_value = blk_h
    with pytest.raises(
        AssertionError, match="missing rfc0043 consensus.softforks.light_client"
    ):
        ChainAsserter(rpc_dev).assert_inv_chain_13_consensus_and_deployments(snap_ep25)

    # N2: INV-CHAIN-03 rejects fork_only_tx not belonging to fork block
    rpc_fork = Mock()
    rpc_fork.get_fork_block.side_effect = [blk, blk_v0]
    rpc_fork.get_block.return_value = None
    rpc_fork.get_header.return_value = None
    rpc_fork.get_block_filter.return_value = None
    rpc_fork.get_block_median_time.return_value = None
    with pytest.raises(AssertionError, match="does not belong to fork block"):
        ChainAsserter(rpc_fork).assert_inv_chain_03_fork_isolation(
            blk_h, fork_only_txs=[_SAMPLE_H256_B]
        )


def test_unit_regression_m3_proposal_tamper_and_m6_stale_template():
    """Verify M3 (proposal+1 & cellbase+1 co-tamper) & M6 (stale template work_id)."""
    cb_tx = _sample_cellbase_tx()
    cb_tx["outputs"] = [
        {
            "capacity": hex(
                200
            ),  # prim=100, sec=100, comm=0, prop=0 -> tampered to 201!
            "lock": make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_1)),
            "type": None,
        }
    ]
    cb_tx["outputs_data"] = ["0x"]
    cb_view = {**cb_tx, "hash": calc_tx_hash(cb_tx)}
    hdr = _sample_header(number="0x1")
    hdr["epoch"] = hex(pack_epoch_number_with_fraction(0, 1, 10))
    hdr["transactions_root"] = calc_transactions_root([cb_tx])
    hdr["proposals_hash"] = ZERO_H256
    hdr["extra_hash"] = ZERO_H256
    hdr["hash"] = calc_header_hash(hdr)
    empty_blk = {
        "header": hdr,
        "uncles": [],
        "transactions": [cb_view],
        "proposals": [],
    }
    fin_cb = deepcopy(cb_view)
    fin_cb["outputs"][0]["capacity"] = hex(11 + 1 + 1)  # tampered +1 to match prop+1
    fin_blk = {**empty_blk, "transactions": [fin_cb]}
    cons = {
        **_mock_consensus(),
        "initial_primary_epoch_reward": hex(100),
        "secondary_epoch_reward": hex(100),
    }
    rpc_e8 = Mock()
    rpc_e8.get_consensus.return_value = cons
    rpc_e8.call_raw.return_value = Mock(json=lambda: {"result": "0x14"})
    rpc_e8.get_block.side_effect = [empty_blk, fin_blk]
    rpc_e8.get_block_hash.return_value = hdr["hash"]
    rpc_e8.get_epoch_by_number.return_value = {
        "number": "0x0",
        "start_number": "0x0",
        "length": "0xa",
        "compact_target": "0x20010000",
    }
    rpc_e8.get_header.return_value = hdr
    # Tampered proposal=+1 AND cellbase=+1 simultaneously (block has no proposals -> exp=0)
    rpc_e8.get_block_economic_state.return_value = {
        "issuance": {"primary": "0xa", "secondary": "0xa"},
        "miner_reward": {
            "primary": "0xa",
            "secondary": "0x1",
            "committed": "0x0",
            "proposal": "0x1",  # tampered!
        },
        "txs_fee": "0x0",
        "finalized_at": hdr["hash"],
    }
    with pytest.raises(AssertionError, match="miner_reward.proposal mismatch"):
        ChainAsserter(rpc_e8).assert_inv_chain_08_economic_state(hdr["hash"])

    # M6: stale work_id (<= pre_template.work_id) fails INV-CHAIN-14
    blk_v0 = "0x" + pack_block(empty_blk).hex()
    tpl = {
        "version": "0x0",
        "compact_target": "0x20010000",
        "current_time": "0x18e00000000",
        "number": "0x2",
        "epoch": "0xa0002000000",
        "parent_hash": hdr["hash"],
        "cycles_limit": "0x2540be400",
        "bytes_limit": "0x91c08",
        "uncles_count_limit": "0x2",
        "uncles": [],
        "transactions": [],
        "proposals": [],
        "cellbase": {"hash": cb_view["hash"], "cycles": None, "data": cb_tx},
        "work_id": "0x5",
        "dao": hdr["dao"],
        "extension": None,
    }
    rpc_m6 = Mock()
    rpc_m6.get_block.side_effect = [
        {"block": empty_blk, "cycles": []},
        {"block": blk_v0, "cycles": []},
    ]
    rpc_m6.get_block_by_number.side_effect = [
        {"block": empty_blk, "cycles": []},
        {"block": blk_v0, "cycles": []},
    ]
    rpc_m6.get_transaction.return_value = {
        "transaction": cb_view,
        "cycles": None,
        "time_added_to_pool": None,
        "fee": None,
        "min_replace_fee": None,
        "tx_status": {
            "status": "committed",
            "block_number": "0x1",
            "block_hash": hdr["hash"],
            "tx_index": "0x0",
            "reason": None,
        },
    }
    rpc_m6.get_tip_header.return_value = hdr
    rpc_m6.get_block_template.return_value = tpl
    with pytest.raises(AssertionError, match="work_id did not advance"):
        ChainAsserter(rpc_m6).assert_inv_chain_14_template_and_post_commit(
            hdr["hash"], pre_template=tpl, expected_dao=hdr["dao"]
        )


def test_unit_regression_m7_spec_write_failure_leaves_zero_dirs(
    tmp_path: Path, monkeypatch
):
    """Verify M7: write failure / interrupt cleans up newly created spec directories."""
    base_spec = Path(get_project_root()) / "source/template/ckb/v210/specs/dev.toml"
    nested_dir = tmp_path / "orphan_spec_dir"
    dest_file = nested_dir / "dev.toml"

    def _boom_write(_self, _text, encoding="utf-8"):
        raise OSError("disk full simulated")

    monkeypatch.setattr(Path, "write_text", _boom_write)
    with pytest.raises(OSError, match="disk full"):
        write_custom_chain_spec(
            base_spec, {"params": {"genesis_epoch_length": 4}}, dest_file
        )
    assert not nested_dir.exists(), "write_custom_chain_spec leaked orphan directory!"

    # Also verify conftest._resolve_chain_config_path cleans up via ExitStack on failure
    specs_root = Path(get_project_root()) / "tmp" / "light_dev_specs"
    before = set(specs_root.iterdir()) if specs_root.exists() else set()
    with pytest.raises(OSError, match="disk full"):
        with ExitStack() as stack:
            _resolve_chain_config_path(
                stack, "dev", {"params": {"genesis_epoch_length": 4}}
            )
    after = set(specs_root.iterdir()) if specs_root.exists() else set()
    assert after == before, f"_resolve_chain_config_path leaked dirs: {after - before}"


def test_unit_regression_r2_existing_spec_preserved_on_failure(
    tmp_path: Path, monkeypatch
):
    """Verify R2-1 (M7): failing write NEVER unlinks or corrupts pre-existing dev.toml."""
    base_spec = Path(get_project_root()) / "source/template/ckb/v210/specs/dev.toml"
    existing = tmp_path / "dev.toml"
    original_text = "# original immutable dev spec\n"
    existing.write_text(original_text, encoding="utf-8")

    # 1. Real read-only file -> PermissionError, original intact, 0 temp files
    existing.chmod(0o444)
    try:
        with pytest.raises(PermissionError):
            write_custom_chain_spec(
                base_spec, {"params": {"genesis_epoch_length": 4}}, existing
            )
        assert (
            existing.exists() and existing.read_text(encoding="utf-8") == original_text
        )
        assert list(tmp_path.iterdir()) == [existing]
    finally:
        existing.chmod(0o644)

    # 2. Simulated OSError / KeyboardInterrupt during tmp write & PermissionError on replace
    for exc_cls in (OSError, KeyboardInterrupt):

        def _raise_write(_self, _text, encoding="utf-8", err=exc_cls):
            raise err("simulated failure")

        monkeypatch.setattr(Path, "write_text", _raise_write)
        with pytest.raises(exc_cls):
            write_custom_chain_spec(
                base_spec, {"params": {"genesis_epoch_length": 4}}, existing
            )
        assert (
            existing.exists() and existing.read_text(encoding="utf-8") == original_text
        )
        assert list(tmp_path.iterdir()) == [existing]
    monkeypatch.undo()

    def _raise_replace(_src, _dst):
        raise PermissionError("simulated replace denied")

    monkeypatch.setattr(os, "replace", _raise_replace)
    with pytest.raises(PermissionError, match="replace denied"):
        write_custom_chain_spec(
            base_spec, {"params": {"genesis_epoch_length": 4}}, existing
        )
    assert existing.exists() and existing.read_text(encoding="utf-8") == original_text
    assert list(tmp_path.iterdir()) == [existing]


def test_unit_regression_r2_parent_filter_and_strict_tip():
    """Verify R2-2 (B3 parent tx output deep check) & R2-3 (M1 single strict tip read)."""
    cb_tx = _sample_cellbase_tx()
    user_tx = {
        "version": "0x0",
        "cell_deps": [],
        "header_deps": [],
        "inputs": [
            {
                "previous_output": {"tx_hash": _SAMPLE_H256_B, "index": "0x0"},
                "since": "0x0",
            }
        ],
        "outputs": [
            {
                "capacity": hex(100 * SHANNON_PER_CKB),
                "lock": make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_1)),
                "type": None,
            }
        ],
        "outputs_data": ["0x"],
        "witnesses": ["0x"],
    }
    hdr = _sample_header(number="0x1")
    hdr["transactions_root"] = calc_transactions_root([cb_tx, user_tx])
    hdr["proposals_hash"] = ZERO_H256
    hdr["extra_hash"] = ZERO_H256
    hdr["hash"] = calc_header_hash(hdr)
    blk = {
        "header": hdr,
        "uncles": [],
        "transactions": [
            {**cb_tx, "hash": calc_tx_hash(cb_tx)},
            {**user_tx, "hash": calc_tx_hash(user_tx)},
        ],
        "proposals": [],
    }
    flt0 = {
        "data": "0x" + "00" * 8,
        "hash": calc_block_filter_hash(ZERO_H256, "0x" + "00" * 8),
    }
    flt1 = {
        "data": "0x" + "00" * 8,
        "hash": calc_block_filter_hash(flt0["hash"], "0x" + "00" * 8),
    }
    valid_lock = make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_1))

    bad_parent_outs = [
        {"capacity": "0x64", "lock": valid_lock},  # missing 'type' key
        {"capacity": "0x64\n", "lock": valid_lock, "type": None},  # trailing \n
        {
            "capacity": "0x64",
            "lock": {**valid_lock, "args": "0x0\n"},
            "type": None,
        },  # invalid args
        {
            "capacity": "0x64",
            "lock": {**valid_lock, "hash_type": "bogus"},
            "type": None,
        },  # invalid hash_type
    ]
    for bad_out in bad_parent_outs:
        rpc_f = Mock()
        rpc_f.get_block_hash.side_effect = lambda n: (
            _SAMPLE_H256 if n == "0x0" else hdr["hash"]
        )
        rpc_f.get_block_filter.side_effect = lambda h: (
            flt0 if h == _SAMPLE_H256 else flt1
        )
        rpc_f.get_block.return_value = blk
        rpc_f.get_transaction.return_value = {"transaction": {"outputs": [bad_out]}}
        with pytest.raises(
            AssertionError, match="Failed collecting filter script hashes"
        ):
            ChainAsserter(rpc_f).assert_inv_chain_04_filter_chain([1])

    # R2-3: capture() reads tip ONLY once via call_raw (never calling wrapper);
    # INV-CHAIN-08 also enforces strict call_raw wire hex and rejects trailing newline.
    cons = {**_mock_consensus(), "genesis_hash": hdr["hash"]}
    rpc_cap = Mock()
    rpc_cap.call_raw.return_value = Mock(json=lambda: {"result": "0x1"})
    rpc_cap.get_tip_header.return_value = hdr
    rpc_cap.get_block_hash.return_value = hdr["hash"]
    rpc_cap.get_current_epoch.return_value = {
        "number": "0x0",
        "start_number": "0x0",
        "length": "0x3e8",
        "compact_target": "0x20010000",
    }
    rpc_cap.get_blockchain_info.return_value = {
        "chain": "ckb_dev",
        "median_time": "0x18e00000000",
        "epoch": hdr["epoch"],
        "difficulty": "0x100",
        "is_initial_block_download": False,
        "alerts": [],
    }
    rpc_cap.get_deployments_info.return_value = {
        "hash": hdr["hash"],
        "epoch": "0x0",
        "deployments": {},
    }
    rpc_cap.get_consensus.return_value = cons
    rpc_cap.get_block_median_time.return_value = "0x18e00000000"
    rpc_cap.get_block_filter.return_value = flt1
    snap = ChainAsserter(rpc_cap).capture()
    assert snap.tip_number == 1
    assert rpc_cap.call_raw.call_count == 1
    rpc_cap.get_tip_block_number.assert_not_called()

    rpc_e8_bad = Mock()
    rpc_e8_bad.get_consensus.return_value = cons
    rpc_e8_bad.call_raw.return_value = Mock(json=lambda: {"result": "0x14\n"})
    with pytest.raises(AssertionError, match="get_tip_block_number"):
        ChainAsserter(rpc_e8_bad).assert_inv_chain_08_economic_state(hdr["hash"])


def test_unit_regression_r2_deployments_and_default_dao_oracle():
    """Verify R2-5 (M5 RFC0043 parity) & R2-6a (B1 default-path exact DAO oracle)."""
    # R2-5: expected_deployments MUST NOT bypass RFC0043 consensus parity check
    rfc_base = {
        "bit": 1,
        "start": "0x0",
        "timeout": "0x10",
        "min_activation_epoch": "0x0",
        "period": "0xa",
        "threshold": {"numer": "0x3", "denom": "0x4"},
    }
    hdr = _sample_header(number="0x1")
    hdr["epoch"] = hex(pack_epoch_number_with_fraction(0, 1, 10))
    hdr["hash"] = calc_header_hash(hdr)
    snap_dep = ChainSnapshot(
        tip_number=1,
        tip_header=hdr,
        tip_hash_by_num=hdr["hash"],
        current_epoch={
            "number": "0x0",
            "start_number": "0x0",
            "length": "0xa",
            "compact_target": "0x20010000",
        },
        blockchain_info={
            "chain": "ckb_dev",
            "median_time": "0x18e00000000",
            "epoch": hdr["epoch"],
            "difficulty": "0x100",
            "is_initial_block_download": False,
            "alerts": [],
        },
        deployments_info={
            "hash": hdr["hash"],
            "epoch": "0x0",
            "deployments": {
                "light_client": {
                    **rfc_base,
                    "period": "0xb",  # tampered vs consensus 0xa!
                    "state": "active",
                    "since": "0x0",
                }
            },
        },
        consensus={
            **_mock_consensus(),
            "genesis_hash": hdr["hash"],
            "softforks": {"light_client": {"status": "rfc0043", "rfc0043": rfc_base}},
        },
        tip_median_time=0x18E00000000,
    )
    rpc_dep = Mock()
    rpc_dep.get_block_hash.return_value = hdr["hash"]
    with pytest.raises(AssertionError, match="light_client.period mismatch"):
        ChainAsserter(rpc_dep).assert_inv_chain_13_consensus_and_deployments(
            snap_dep, expected_deployments={"light_client": ("active", "0x0")}
        )

    # R2-6a: INV-CHAIN-02 default path (expected_dao=None) catches header.dao.C + 1!
    parent_dao = DaoFieldStats(10_000, DAO_AR_SCALE, 100, 1_000)
    parent_hdr = {
        **_sample_header(number="0x0"),
        "dao": pack_dao_field(parent_dao),
    }
    parent_hdr["hash"] = calc_header_hash(parent_hdr)
    cb_tx = {**_sample_cellbase_tx(), "outputs": [], "outputs_data": []}
    bad_c_dao = pack_dao_field(
        DaoFieldStats(
            parent_dao.c_total + 10 + 10 + 1,  # tampered C_i + 1!
            parent_dao.ar_accumulated
            + (parent_dao.ar_accumulated * 10) // parent_dao.c_total,
            parent_dao.s_secondary
            + 10
            - (10 * parent_dao.u_occupied) // parent_dao.c_total,
            parent_dao.u_occupied,
        )
    )
    blk_hdr = {
        **_sample_header(number="0x1"),
        "dao": bad_c_dao,
        "parent_hash": parent_hdr["hash"],
        "epoch": hex(pack_epoch_number_with_fraction(0, 1, 10)),
        "transactions_root": calc_transactions_root([cb_tx]),
        "proposals_hash": ZERO_H256,
        "extra_hash": ZERO_H256,
    }
    blk_hdr["hash"] = calc_header_hash(blk_hdr)
    blk_bad = {
        "header": blk_hdr,
        "uncles": [],
        "transactions": [{**cb_tx, "hash": calc_tx_hash(cb_tx)}],
        "proposals": [],
    }
    blk_bad_v0 = "0x" + pack_block(blk_bad).hex()
    rpc_b1 = Mock()
    rpc_b1.get_block.side_effect = [
        {"block": blk_bad, "cycles": []},
        {"block": blk_bad_v0, "cycles": []},
    ]
    rpc_b1.get_block_by_number.side_effect = [
        {"block": blk_bad, "cycles": []},
        {"block": blk_bad_v0, "cycles": []},
    ]
    rpc_b1.get_consensus.return_value = {
        **_mock_consensus(),
        "initial_primary_epoch_reward": hex(100),
        "secondary_epoch_reward": hex(100),
    }
    rpc_b1.get_header.return_value = parent_hdr
    with pytest.raises(AssertionError, match="header.dao oracle mismatch"):
        ChainAsserter(rpc_b1).assert_inv_chain_02_cycles_and_dao(blk_hdr["hash"])


def test_unit_regression_r2_inv14_auto_derive_and_pre_template_dao():
    """Verify R2-6b/c (M6): INV-CHAIN-14 auto-derives committed txs & forwards pre_tpl dao."""
    cb_tx = {**_sample_cellbase_tx(), "outputs": [], "outputs_data": []}
    cb_view = {**cb_tx, "hash": calc_tx_hash(cb_tx)}
    user_tx = {
        "version": "0x0",
        "cell_deps": [],
        "header_deps": [],
        "inputs": [
            {
                "previous_output": {"tx_hash": _SAMPLE_H256_B, "index": "0x0"},
                "since": "0x0",
            }
        ],
        "outputs": [
            {
                "capacity": hex(100 * SHANNON_PER_CKB),
                "lock": make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_1)),
                "type": None,
            }
        ],
        "outputs_data": ["0x"],
        "witnesses": ["0x"],
    }
    user_view = {**user_tx, "hash": calc_tx_hash(user_tx)}
    good_dao = pack_dao_field(DaoFieldStats(10_020, DAO_AR_SCALE + 1, 109, 1_000))
    blk_hdr = {
        **_sample_header(number="0x1"),
        "dao": good_dao,
        "epoch": hex(pack_epoch_number_with_fraction(0, 1, 10)),
        "transactions_root": calc_transactions_root([cb_tx, user_tx]),
        "proposals_hash": ZERO_H256,
        "extra_hash": ZERO_H256,
    }
    blk_hdr["hash"] = calc_header_hash(blk_hdr)
    blk_tx = {
        "header": blk_hdr,
        "uncles": [],
        "transactions": [cb_view, user_view],
        "proposals": [],
    }
    blk_tx_v0 = "0x" + pack_block(blk_tx).hex()
    post_tpl = {
        "version": "0x0",
        "compact_target": "0x20010000",
        "current_time": "0x18e00000000",
        "number": "0x2",
        "epoch": hex(pack_epoch_number_with_fraction(0, 2, 10)),
        "parent_hash": blk_hdr["hash"],
        "cycles_limit": "0x2540be400",
        "bytes_limit": "0x91c08",
        "uncles_count_limit": "0x2",
        "uncles": [],
        "transactions": [
            {
                "hash": user_view["hash"],
                "required": False,
                "cycles": "0x10",
                "depends": [],
                "data": user_tx,
            }
        ],  # committed user_tx STILL in post-commit template!
        "proposals": [],
        "cellbase": {"hash": cb_view["hash"], "cycles": None, "data": cb_tx},
        "work_id": "0x6",
        "dao": good_dao,
        "extension": None,
    }
    tx_resps = [
        {
            "transaction": tx_v,
            "cycles": None if idx == 0 else "0x10",
            "time_added_to_pool": None,
            "fee": None,
            "min_replace_fee": None,
            "tx_status": {
                "status": "committed",
                "block_number": "0x1",
                "block_hash": blk_hdr["hash"],
                "tx_index": hex(idx),
                "reason": None,
            },
        }
        for idx, tx_v in enumerate((cb_view, user_view))
    ]
    rpc_14 = Mock()
    rpc_14.get_block.side_effect = [
        {"block": blk_tx, "cycles": ["0x10"]},
        {"block": blk_tx_v0, "cycles": ["0x10"]},
    ]
    rpc_14.get_block_by_number.side_effect = [
        {"block": blk_tx, "cycles": ["0x10"]},
        {"block": blk_tx_v0, "cycles": ["0x10"]},
    ]
    rpc_14.get_transaction.side_effect = tx_resps
    rpc_14.get_tip_header.return_value = blk_hdr
    rpc_14.get_block_template.return_value = post_tpl
    rpc_14.get_raw_tx_pool.return_value = {"pending": [], "proposed": []}
    with pytest.raises(
        AssertionError, match="still in post-commit template.transactions"
    ):
        ChainAsserter(rpc_14).assert_inv_chain_14_template_and_post_commit(
            blk_hdr["hash"], expected_dao=good_dao
        )

    # Also verify pre_template.dao mismatch is caught alongside expected_dao
    rpc_pre = Mock()
    rpc_pre.get_block.side_effect = [
        {"block": blk_tx, "cycles": ["0x10"]},
        {"block": blk_tx_v0, "cycles": ["0x10"]},
    ]
    rpc_pre.get_block_by_number.side_effect = [
        {"block": blk_tx, "cycles": ["0x10"]},
        {"block": blk_tx_v0, "cycles": ["0x10"]},
    ]
    rpc_pre.get_transaction.side_effect = tx_resps
    bad_pre_tpl = {
        **post_tpl,
        "work_id": "0x5",
        "dao": pack_dao_field(DaoFieldStats(10_021, DAO_AR_SCALE + 1, 109, 1_000)),
    }
    with pytest.raises(AssertionError, match="pre_template.dao"):
        ChainAsserter(rpc_pre).assert_inv_chain_14_template_and_post_commit(
            blk_hdr["hash"], pre_template=bad_pre_tpl, expected_dao=good_dao
        )


def test_unit_regression_r3_inv13_buried_dev_and_dao_u64_overflow():
    """Verify R3-1 (M5 buried dev) & R3-2 (B1 u64 overflow) raise AssertionError."""
    # R3-1: dev chain buried light_client + empty deployments -> AssertionError
    hdr = _sample_header(number="0x1")
    hdr["epoch"] = hex(pack_epoch_number_with_fraction(0, 1, 10))
    hdr["hash"] = calc_header_hash(hdr)
    snap_buried = ChainSnapshot(
        tip_number=1,
        tip_header=hdr,
        tip_hash_by_num=hdr["hash"],
        current_epoch={
            "number": "0x0",
            "start_number": "0x0",
            "length": "0xa",
            "compact_target": "0x20010000",
        },
        blockchain_info={
            "chain": "ckb_dev",
            "median_time": "0x18e00000000",
            "epoch": hdr["epoch"],
            "difficulty": "0x100",
            "is_initial_block_download": False,
            "alerts": [],
        },
        deployments_info={"hash": hdr["hash"], "epoch": "0x0", "deployments": {}},
        consensus={
            **_mock_consensus(),
            "genesis_hash": hdr["hash"],
            "softforks": {
                "light_client": {
                    "status": "buried",
                    "active": True,
                    "epoch": "0x0",
                }
            },
        },
        tip_median_time=0x18E00000000,
    )
    rpc_buried = Mock()
    rpc_buried.get_block_hash.return_value = hdr["hash"]
    with pytest.raises(AssertionError, match="missing rfc0043"):
        ChainAsserter(rpc_buried).assert_inv_chain_13_consensus_and_deployments(
            snap_buried
        )

    # R3-2: u64 overflow in computed header.dao raises AssertionError (not struct.error)
    u64_max = (1 << 64) - 1
    parent_hdr = {
        **_sample_header(number="0x0"),
        "dao": pack_dao_field(DaoFieldStats(u64_max, DAO_AR_SCALE, 100, 1_000)),
    }
    parent_hdr["hash"] = calc_header_hash(parent_hdr)
    cb_tx = {**_sample_cellbase_tx(), "outputs": [], "outputs_data": []}
    blk_hdr = {
        **_sample_header(number="0x1"),
        "dao": parent_hdr["dao"],
        "parent_hash": parent_hdr["hash"],
        "epoch": hex(pack_epoch_number_with_fraction(0, 1, 10)),
        "transactions_root": calc_transactions_root([cb_tx]),
        "proposals_hash": ZERO_H256,
        "extra_hash": ZERO_H256,
    }
    blk_hdr["hash"] = calc_header_hash(blk_hdr)
    blk_ov = {
        "header": blk_hdr,
        "uncles": [],
        "transactions": [{**cb_tx, "hash": calc_tx_hash(cb_tx)}],
        "proposals": [],
    }
    blk_ov_v0 = "0x" + pack_block(blk_ov).hex()
    rpc_ov = Mock()
    rpc_ov.get_block.side_effect = [
        {"block": blk_ov, "cycles": []},
        {"block": blk_ov_v0, "cycles": []},
    ]
    rpc_ov.get_block_by_number.side_effect = [
        {"block": blk_ov, "cycles": []},
        {"block": blk_ov_v0, "cycles": []},
    ]
    rpc_ov.get_consensus.return_value = {
        **_mock_consensus(),
        "initial_primary_epoch_reward": hex(100),
        "secondary_epoch_reward": hex(100),
    }
    rpc_ov.get_header.return_value = parent_hdr
    with pytest.raises(AssertionError, match="out of u64 bounds"):
        ChainAsserter(rpc_ov).assert_inv_chain_02_cycles_and_dao(blk_hdr["hash"])


def test_unit_regression_r3_atomic_write_preserves_concurrent_sibling(
    tmp_path: Path, monkeypatch
):
    """Verify R3-3 (M7): failing write uses rmdir() and never deletes concurrent sibling."""
    base_spec = Path(get_project_root()) / "source/template/ckb/v210/specs/dev.toml"
    shared_dir = tmp_path / "concurrent_spec_dir"
    dest_file = shared_dir / "dev.toml"
    sibling_file = shared_dir / "concurrent_other.toml"

    def _race_then_fail(_self, _text, *_args, **_kwargs):
        with open(sibling_file, "w", encoding="utf-8") as handle:
            handle.write("# written concurrently\n")
        raise OSError("simulated mid-write failure")

    monkeypatch.setattr(Path, "write_text", _race_then_fail)
    with pytest.raises(OSError, match="simulated mid-write failure"):
        write_custom_chain_spec(
            base_spec, {"params": {"genesis_epoch_length": 4}}, dest_file
        )
    assert sibling_file.exists()
    assert sibling_file.read_text(encoding="utf-8") == "# written concurrently\n"
    assert list(shared_dir.iterdir()) == [sibling_file]


def test_unit_regression_r3_inv14_union_and_pre_template_local_dao():
    """Verify R3-4 (M6 union tx check) & R3-5 (B1/M6 pre_tpl runs DAO oracle)."""
    cb_tx = {**_sample_cellbase_tx(), "outputs": [], "outputs_data": []}
    cb_view = {**cb_tx, "hash": calc_tx_hash(cb_tx)}
    user_tx = {
        "version": "0x0",
        "cell_deps": [],
        "header_deps": [],
        "inputs": [
            {
                "previous_output": {"tx_hash": _SAMPLE_H256_B, "index": "0x0"},
                "since": "0x0",
            }
        ],
        "outputs": [
            {
                "capacity": hex(100 * SHANNON_PER_CKB),
                "lock": make_secp_lock(private_key_to_lock_arg(ACCOUNT_PRIVATE_1)),
                "type": None,
            }
        ],
        "outputs_data": ["0x"],
        "witnesses": ["0x"],
    }
    user_view = {**user_tx, "hash": calc_tx_hash(user_tx)}
    parent_dao = DaoFieldStats(10_000, DAO_AR_SCALE, 100, 1_000)
    parent_hdr = {**_sample_header(number="0x0"), "dao": pack_dao_field(parent_dao)}
    parent_hdr["hash"] = calc_header_hash(parent_hdr)
    tampered_dao = pack_dao_field(
        DaoFieldStats(
            parent_dao.c_total + 10 + 10 + 1,  # co-tampered C_i + 1!
            parent_dao.ar_accumulated
            + (parent_dao.ar_accumulated * 10) // parent_dao.c_total,
            parent_dao.s_secondary
            + 10
            - (10 * parent_dao.u_occupied) // parent_dao.c_total,
            parent_dao.u_occupied,
        )
    )
    blk_hdr = {
        **_sample_header(number="0x1"),
        "dao": tampered_dao,
        "parent_hash": parent_hdr["hash"],
        "epoch": hex(pack_epoch_number_with_fraction(0, 1, 10)),
        "transactions_root": calc_transactions_root([cb_tx, user_tx]),
        "proposals_hash": ZERO_H256,
        "extra_hash": ZERO_H256,
    }
    blk_hdr["hash"] = calc_header_hash(blk_hdr)
    blk = {
        "header": blk_hdr,
        "uncles": [],
        "transactions": [cb_view, user_view],
        "proposals": [],
    }
    tpl_base = {
        "version": "0x0",
        "compact_target": "0x20010000",
        "current_time": "0x18e00000000",
        "number": "0x2",
        "epoch": hex(pack_epoch_number_with_fraction(0, 2, 10)),
        "parent_hash": blk_hdr["hash"],
        "cycles_limit": "0x2540be400",
        "bytes_limit": "0x91c08",
        "uncles_count_limit": "0x2",
        "uncles": [],
        "transactions": [],
        "proposals": [],
        "cellbase": {"hash": cb_view["hash"], "cycles": None, "data": cb_tx},
        "work_id": "0x6",
        "dao": tampered_dao,
        "extension": None,
    }

    # R3-4: committed_tx_hashes=() STILL catches block tx lingering in raw_tx_pool
    rpc_union = Mock()
    rpc_union.get_block.side_effect = [
        {"block": blk, "cycles": ["0x10"]},
        {"block": "0x" + pack_block(blk).hex(), "cycles": ["0x10"]},
    ]
    rpc_union.get_block_by_number.side_effect = [
        {"block": blk, "cycles": ["0x10"]},
        {"block": "0x" + pack_block(blk).hex(), "cycles": ["0x10"]},
    ]
    rpc_union.get_transaction.side_effect = [
        {
            "transaction": tx_v,
            "cycles": None if idx == 0 else "0x10",
            "time_added_to_pool": None,
            "fee": None,
            "min_replace_fee": None,
            "tx_status": {
                "status": "committed",
                "block_number": "0x1",
                "block_hash": blk_hdr["hash"],
                "tx_index": hex(idx),
                "reason": None,
            },
        }
        for idx, tx_v in enumerate((cb_view, user_view))
    ]
    rpc_union.get_tip_header.return_value = blk_hdr
    rpc_union.get_block_template.return_value = tpl_base
    rpc_union.get_raw_tx_pool.return_value = {
        "pending": [user_view["hash"]],
        "proposed": [],
    }
    with pytest.raises(AssertionError, match="still in raw_tx_pool"):
        ChainAsserter(rpc_union).assert_inv_chain_14_template_and_post_commit(
            blk_hdr["hash"], committed_tx_hashes=(), expected_dao=tampered_dao
        )

    # R3-5: pre_template w/ co-tampered dao and expected_dao=None still runs DAO oracle!
    blk_empty_hdr = {
        **blk_hdr,
        "transactions_root": calc_transactions_root([cb_tx]),
    }
    blk_empty_hdr["hash"] = calc_header_hash(blk_empty_hdr)
    blk_empty = {
        "header": blk_empty_hdr,
        "uncles": [],
        "transactions": [cb_view],
        "proposals": [],
    }
    rpc_co = Mock()
    rpc_co.get_block.side_effect = [
        {"block": blk_empty, "cycles": []},
        {"block": "0x" + pack_block(blk_empty).hex(), "cycles": []},
    ]
    rpc_co.get_block_by_number.side_effect = [
        {"block": blk_empty, "cycles": []},
        {"block": "0x" + pack_block(blk_empty).hex(), "cycles": []},
    ]
    rpc_co.get_consensus.return_value = {
        **_mock_consensus(),
        "initial_primary_epoch_reward": hex(100),
        "secondary_epoch_reward": hex(100),
    }
    rpc_co.get_header.return_value = parent_hdr
    with pytest.raises(AssertionError, match="header.dao oracle mismatch"):
        ChainAsserter(rpc_co).assert_inv_chain_14_template_and_post_commit(
            blk_empty_hdr["hash"], pre_template={**tpl_base, "work_id": "0x5"}
        )


# ---------------------------------------------------------------------------
# 2. Real CKB 0.210.0 Smoke Tests (exercising INV-CHAIN-01 .. INV-CHAIN-14)
# ---------------------------------------------------------------------------


def test_real_node_inv_chain_01_02_04_05_10_11_12_13_14(
    chain_golden_node: CkbNode,
    chain_golden_state: ChainGoldenState,
    chain_asserter: ChainAsserter,
):
    """Reconcile canonical chain invariants & `FIND-CH-16` RPCs on golden node."""
    client = chain_golden_node.getClient()
    snap = chain_asserter.capture()
    assert snap.tip_number >= 15

    sample_heights = tuple(
        sorted(
            {
                0,
                1,
                chain_golden_state.transfer_block_number,
                chain_golden_state.dao_deposit_block_number,
                snap.tip_number,
            }
        )
    )
    chain_asserter.assert_all(
        snap,
        ChainReconcileOptions(
            check_filter_chain=True,
            check_molecule_v0=True,
            check_epoch_linear=True,
            check_median_window=True,
            sample_heights=sample_heights,
        ),
    )

    # INV-CHAIN-02 on genesis, transfer & DAO deposit blocks (default exact DAO oracle!)
    chain_asserter.assert_inv_chain_02_cycles_and_dao(snap.consensus["genesis_hash"])
    chain_asserter.assert_inv_chain_02_cycles_and_dao(
        chain_golden_state.transfer_block_hash
    )
    chain_asserter.assert_inv_chain_02_cycles_and_dao(
        chain_golden_state.dao_deposit_block_hash
    )
    # INV-CHAIN-14 w/ pre_template + independently calculated expected_dao
    pre_tpl = client.get_block_template()
    exp_dao = client.calculate_dao_field(pre_tpl)
    mined_h = mine_block_pure(client)
    chain_asserter.assert_inv_chain_14_template_and_post_commit(
        mined_h,
        pre_template=pre_tpl,
        expected_dao=exp_dao,
    )

    # FIND-CH-16 real RPC checks
    h0_v0 = client.get_header_by_number("0x0", "0x0")
    assert len(bytes.fromhex(h0_v0[2:])) == HEADER_MOLECULE_BYTES
    assert client.get_header(snap.consensus["genesis_hash"], "0x0") == h0_v0
    tpl_default = client.get_block_template()
    tpl_args = client.get_block_template("0x0", "0x0", "0x0")
    assert tpl_args["work_id"] == tpl_default["work_id"]


def test_real_node_inv_chain_03_sidechain_and_uncle(
    chain_golden_node: CkbNode,
    chain_asserter: ChainAsserter,
):
    """Build single-node side-chain block, verify `INV-CHAIN-03` & uncle inclusion."""
    client = chain_golden_node.getClient()
    tip_num = client.get_tip_block_number()
    parent_hash = client.get_block_hash(hex(tip_num - 1))

    side_block = build_side_chain_block(
        client, parent_hash, SideChainBlockOptions(nonce="0xbeef")
    )
    fork_hash = client.submit_block("0x0", side_block)
    assert client.get_tip_block_number() == tip_num
    assert fork_hash != client.get_block_hash(hex(tip_num))

    fork_view = chain_asserter.assert_inv_chain_03_fork_isolation(fork_hash)
    assert fork_view["header"]["hash"] == fork_hash

    # Wait for side-chain block to appear in template uncles, validate deep schema & mine
    wait_until(
        lambda: any(
            u["hash"] == fork_hash for u in client.get_block_template()["uncles"]
        ),
        timeout=5.0,
        desc="candidate uncle appearance in template",
    )
    assert_block_template_schema(client.get_block_template())
    new_blk_hash = mine_block_pure(client, PureBlockBuildOptions(include_uncles=True))
    new_blk = client.get_block(new_blk_hash, "0x2", False)
    assert any(u["header"]["hash"] == fork_hash for u in new_blk["uncles"])
    # Verify full BlockV1 + Uncle Molecule roundtrip on the uncle-bearing block!
    new_blk_v0 = client.get_block(new_blk_hash, "0x0", False)
    assert unpack_block(bytes.fromhex(new_blk_v0[2:]), include_hashes=True) == new_blk


def test_real_node_inv_chain_06_07_live_cells_and_merkle_proofs(
    chain_golden_node: CkbNode,
    chain_golden_state: ChainGoldenState,
    chain_asserter: ChainAsserter,
):
    """Verify `INV-CHAIN-06` (confirmed & in-pool + FIND-CH-09) & `INV-CHAIN-07`."""
    client = chain_golden_node.getClient()
    dep = [chain_golden_state.dev_ctx.secp256k1_dep_group]

    # Confirmed live cell check on seeded transfer tx
    transfer_tx = client.get_transaction(
        chain_golden_state.transfer_tx_hash, "0x2", False
    )["transaction"]
    chain_asserter.assert_inv_chain_06_live_cell(
        {"tx_hash": transfer_tx["hash"], "index": "0x2"},
        expect_live=True,
        include_tx_pool=False,
    )

    # Submit 2 independent transactions with non-empty outputs_data
    tx1 = build_transfer_tx(
        TxBuildParams(
            inputs=[chain_golden_state.wallet_cells[0]],
            fee=6_000,
            outputs_data=["0xdeadbeef"],
            cell_deps=dep,
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx2 = build_transfer_tx(
        TxBuildParams(
            inputs=[chain_golden_state.wallet_cells[1]],
            fee=7_000,
            outputs_data=["0xcafebabe"],
            cell_deps=dep,
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    tx1_hash = client.send_transaction(tx1, "passthrough")
    tx2_hash = client.send_transaction(tx2, "passthrough")

    # INV-CHAIN-06 in-pool check (including FIND-CH-09 with_data=False returning data)
    tx1_view = client.get_transaction(tx1_hash, "0x2", False)["transaction"]
    chain_asserter.assert_tx_live_cells_full(tx1_view, committed=False)

    # Propose & commit both txs into ONE single block for multi-tx Merkle Proof test
    mine_block_pure(
        client,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_proposals=[proposal_short_id(tx1_hash), proposal_short_id(tx2_hash)],
        ),
    )
    mine_empty_blocks(client, 1)
    multi_blk_hash = mine_block_pure(
        client,
        PureBlockBuildOptions(
            include_transactions=False,
            include_proposals=False,
            extra_transactions=[tx1, tx2],
        ),
    )
    multi_blk = client.get_block(multi_blk_hash, "0x2", False)
    assert len(multi_blk["transactions"]) == 3
    cb_hash = multi_blk["transactions"][0]["hash"]

    # INV-CHAIN-06 confirmed full check
    chain_asserter.assert_tx_live_cells_full(
        multi_blk["transactions"][1], committed=True
    )
    # INV-CHAIN-07 proofs on single tx, pair of non-cellbase txs, and all 3 txs
    chain_asserter.assert_inv_chain_07_merkle_proofs(multi_blk_hash, [tx1_hash])
    chain_asserter.assert_inv_chain_07_merkle_proofs(
        multi_blk_hash, [tx2_hash, tx1_hash]
    )
    chain_asserter.assert_inv_chain_07_merkle_proofs(
        multi_blk_hash, [cb_hash, tx1_hash, tx2_hash]
    )


def test_real_node_inv_chain_08_economic_state_with_fees(
    chain_golden_node: CkbNode,
    chain_golden_state: ChainGoldenState,
    chain_asserter: ChainAsserter,
):
    """Verify `INV-CHAIN-08` on genesis (None), unfinalized tip (None) & finalized tx block."""
    client = chain_golden_node.getClient()
    consensus = client.get_consensus()
    delay = int(consensus["tx_proposal_window"]["farthest"], 16) + 1
    needed_tip = chain_golden_state.transfer_block_number + delay
    cur_tip = client.get_tip_block_number()
    if cur_tip < needed_tip:
        mine_empty_blocks(client, needed_tip - cur_tip)

    # Genesis & current tip must return None
    assert (
        chain_asserter.assert_inv_chain_08_economic_state(consensus["genesis_hash"])
        is None
    )
    assert (
        chain_asserter.assert_inv_chain_08_economic_state(
            client.get_tip_header()["hash"]
        )
        is None
    )

    # Block 1 (empty), transfer block (committed fee), & proposal block (proposal reward!)
    econ1 = chain_asserter.assert_inv_chain_08_economic_state(
        client.get_block_hash("0x1")
    )
    assert econ1 is not None and int(econ1["txs_fee"], 16) == 0
    econ_tx = chain_asserter.assert_inv_chain_08_economic_state(
        chain_golden_state.transfer_block_hash
    )
    assert econ_tx is not None and int(econ_tx["txs_fee"], 16) == 10_000
    # Verify block that proposed transfer_tx has non-zero proposal reward == 4000 (M3)
    prop_blk_hash = client.get_block_hash(
        hex(chain_golden_state.transfer_block_number - 2)
    )
    econ_prop = chain_asserter.assert_inv_chain_08_economic_state(prop_blk_hash)
    assert (
        econ_prop is not None
        and int(econ_prop["miner_reward"]["proposal"], 16) == 4_000
    )


def _prepare_dao_deposit_and_p1(
    client: Any, dao_ctx: Any
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    lock = dao_ctx.dev_ctx.account1_cell.lock
    split_tx = build_transfer_tx(
        TxBuildParams(
            inputs=[dao_ctx.dev_ctx.account1_cell],
            fee=5_000,
            outputs=[
                OutputSpec(1_000 * SHANNON_PER_CKB, lock),
                OutputSpec(1_000 * SHANNON_PER_CKB, lock),
                OutputSpec(
                    dao_ctx.dev_ctx.account1_cell.capacity
                    - 2_000 * SHANNON_PER_CKB
                    - 5_000,
                    lock,
                ),
            ],
            cell_deps=[dao_ctx.dev_ctx.secp256k1_dep_group],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    mine_tx_to_state(
        client, client.send_transaction(split_tx, "passthrough"), "committed"
    )

    dep_tx = build_dao_deposit_tx(
        dao_ctx,
        make_output_cell_input(split_tx, 0),
        500 * SHANNON_PER_CKB,
        5_000,
        ACCOUNT_PRIVATE_1,
    )
    dep_h = client.send_transaction(dep_tx, "passthrough")
    dep_resp = mine_tx_to_state(client, dep_h, "committed")
    dep_blk_h = dep_resp["tx_status"]["block_hash"]
    mine_empty_blocks(client, 3)

    p1_tx = build_dao_withdraw_p1_tx(
        DaoWithdrawP1Params(
            dao_ctx=dao_ctx,
            deposit_cell=make_output_cell_input(dep_tx, 0),
            deposit_block_hash=dep_blk_h,
            deposit_block_number=int(dep_resp["tx_status"]["block_number"], 16),
            fee=5_000,
            extra_inputs=[make_output_cell_input(split_tx, 1)],
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    p1_h = client.send_transaction(p1_tx, "passthrough")
    p1_resp = mine_tx_to_state(client, p1_h, "committed")
    p1_blk_h = p1_resp["tx_status"]["block_hash"]
    dep_info = {
        "tx_hash": dep_h,
        "block_hash": dep_blk_h,
        "epoch": int(client.get_header(dep_blk_h, "0x1")["epoch"], 16),
    }
    p1_info = {
        "tx_hash": p1_h,
        "block_hash": p1_blk_h,
        "epoch": int(client.get_header(p1_blk_h, "0x1")["epoch"], 16),
        "cell": make_output_cell_input(p1_tx, 0),
    }
    return dep_info, p1_info


def test_real_node_inv_chain_09_dao_full_cycle(chain_custom_node_factory):
    """End-to-end NervosDAO Deposit -> Phase 1 -> 180 Epoch -> Phase 2 (`M` vs `M+1`)."""
    node = chain_custom_node_factory(
        CustomNodeSpec(
            name="chain_fnd_dao",
            premine_blocks=4,
            spec_overrides={
                "params": {
                    "genesis_epoch_length": 4,
                    "epoch_duration_target": 8,
                    "permanent_difficulty_in_dummy": True,
                }
            },
            wait_indexer=False,
        )
    )
    client = node.getClient()
    asserter = ChainAsserter(client)
    dao_ctx = discover_dao_context(client)
    dep_info, p1_info = _prepare_dao_deposit_and_p1(client, dao_ctx)

    # Verify INV-CHAIN-09 via BOTH WithdrawingHeaderHash & WithdrawingOutPoint
    dep_op = {"tx_hash": dep_info["tx_hash"], "index": "0x0"}
    max_w_by_hash = asserter.assert_inv_chain_09_dao_withdraw(
        dep_op, p1_info["block_hash"]
    )
    max_w_by_op = asserter.assert_inv_chain_09_dao_withdraw(
        dep_op, {"tx_hash": p1_info["tx_hash"], "index": "0x0"}
    )
    assert max_w_by_hash == max_w_by_op > 500 * SHANNON_PER_CKB

    # Advance 181 epochs (epoch_duration_target=8 => 1 block per epoch)
    client.generate_epochs("0xb5")

    # Phase 2: M + 1 must be rejected (-1108 Overflow), M - fee must succeed & commit!
    assert_jsonrpc_error(
        client.call_full(
            "send_transaction",
            [
                build_dao_withdraw_p2_tx(
                    DaoWithdrawP2Params(
                        dao_ctx=dao_ctx,
                        phase1_cell=p1_info["cell"],
                        deposit_block_hash=dep_info["block_hash"],
                        withdraw_block_hash=p1_info["block_hash"],
                        deposit_epoch=dep_info["epoch"],
                        withdraw_epoch=p1_info["epoch"],
                        withdraw_capacity=max_w_by_op + 1,
                        private_key=ACCOUNT_PRIVATE_1,
                    )
                ),
                "passthrough",
            ],
        ),
        -1108,
    )

    p2_ok = build_dao_withdraw_p2_tx(
        DaoWithdrawP2Params(
            dao_ctx=dao_ctx,
            phase1_cell=p1_info["cell"],
            deposit_block_hash=dep_info["block_hash"],
            withdraw_block_hash=p1_info["block_hash"],
            deposit_epoch=dep_info["epoch"],
            withdraw_epoch=p1_info["epoch"],
            withdraw_capacity=max_w_by_op - 5_000,
            private_key=ACCOUNT_PRIVATE_1,
        )
    )
    p2_hash = client.send_transaction(p2_ok, "passthrough")
    p2_resp = mine_tx_to_state(client, p2_hash, "committed")
    asserter.assert_inv_chain_06_live_cell(
        {"tx_hash": p2_hash, "index": "0x0"}, expect_live=True
    )

    # B1+B2 regression: verify INV-CHAIN-02 default DAO oracle & INV-CHAIN-08 exact fee!
    asserter.assert_inv_chain_02_cycles_and_dao(p2_resp["tx_status"]["block_hash"])
    mine_empty_blocks(
        client, int(client.get_consensus()["tx_proposal_window"]["farthest"], 16) + 1
    )
    econ_p2 = asserter.assert_inv_chain_08_economic_state(
        p2_resp["tx_status"]["block_hash"]
    )
    assert econ_p2 is not None and int(econ_p2["txs_fee"], 16) == 5_000
    assert int(econ_p2["miner_reward"]["committed"], 16) == 3_000


def test_real_node_dual_nodes_fork_and_reorg(chain_dual_nodes):
    """Verify `chain_dual_nodes` + `create_dual_node_fork` triggers real Reorg."""
    node_a, node_b = chain_dual_nodes(
        CustomNodeSpec(name="chain_fnd_pair", premine_blocks=5, wait_indexer=True)
    )
    res = create_dual_node_fork(
        node_a,
        node_b,
        DualNodeForkSpec(blocks_a=1, blocks_b=2, reconnect=True),
    )
    assert res.fork_point_height == 5
    client_a, client_b = node_a.getClient(), node_b.getClient()
    assert client_a.get_tip_header()["hash"] == res.branch_b_hashes[-1]
    assert client_b.get_tip_header()["hash"] == res.branch_b_hashes[-1]
    # Node A's detached branch A block must satisfy INV-CHAIN-03 isolation
    ChainAsserter(client_a).assert_inv_chain_03_fork_isolation(res.branch_a_hashes[0])


def test_real_node_custom_factory_spec_and_no_verify(chain_custom_node_factory):
    """Verify custom `dev.toml` override & isolated `process_block_without_verify`."""
    node = chain_custom_node_factory(
        CustomNodeSpec(
            name="chain_fnd_noverify",
            premine_blocks=2,
            spec_overrides={"params": {"genesis_epoch_length": 4}},
            wait_indexer=False,
        )
    )
    client = node.getClient()
    assert client.get_epoch_by_number("0x0")["length"] == "0x4"

    # Inject a block via process_block_without_verify and verify cycles=None (INV-CHAIN-02)
    tpl = client.get_block_template()
    blk = build_block_from_template_pure(tpl)
    blk_hash = submit_block_without_verify(client, blk, broadcast=False)
    assert blk_hash is not None
    wait_until(
        lambda: client.get_tip_header()["hash"] == blk_hash,
        timeout=5.0,
        desc="no-verify block committed",
    )
    ChainAsserter(client).assert_inv_chain_02_cycles_and_dao(
        blk_hash, expect_no_verify=True
    )
