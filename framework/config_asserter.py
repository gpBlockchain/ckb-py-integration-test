"""Reusable black-box oracles & reconcilers for Layer 1 config, CLI, and lifecycle tests.

Covers Prometheus metrics HTTP & exposition reconciliation (`INV-CFG-03`), CLI metadata
& output schema verification (`INV-CFG-04`), JSONL export/import full-block verification
(`INV-CFG-05`), and full-state chain snapshots (`INV-CFG-05..07`).
Strictly adheres to `.pylintrc` (`max-args=5`, `max-line-length=100`).
"""

from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

_VERSION_LINE_RE = re.compile(r"^ckb\s+(\d+\.\d+\.\d+.*)$")
_H256_RE = re.compile(r"^0x[0-9a-f]{64}$")
_PROM_SAMPLE_RE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*(?:\{[^}]*\})?)\s+(\S+)$")
_EXACT_INT_RE = re.compile(r"^-?\d+$")
_UNCLE_RATE_RE = re.compile(r"^uncle_rate:\s*(\d+)/(\d+)\(([^)]+)\)$")
_MINER_SCRIPT_ROW_RE = re.compile(
    r"^(\d+\.\d+)%\s*\|\s*(\d+)\s*\|\s*([0-9a-fA-F]+)\s*\|\s*([0-9a-fA-F]{64})\s*\|\s*(\w+)\s*$"
)
_MINER_MSG_ROW_RE = re.compile(r"^(\d+\.\d+)%\s*\|\s*(\d+)\s*\|\s*(.+?)\s*$")
_EXPORT_BLOCK_BASE_KEYS = frozenset({"header", "uncles", "transactions", "proposals"})
_LIST_HASHES_KEYS = frozenset(
    {"spec_hash", "genesis", "cellbase", "system_cells", "dep_groups"}
)
_PROM_CONTENT_TYPE = "text/plain; version=0.0.4"
_RPC_TIMEOUT = 5.0


@dataclass(frozen=True)
class StatsExpectation:
    """Expected `ckb stats --from X --to Y` parameters and miner script attributes."""

    from_block: int
    to_block: int
    expected_args: str
    expected_code_hash: str
    expected_hash_type: str = "Type"


@dataclass(frozen=True)
class ExportExpectation:
    """Expected `ckb export` filename prefix and inclusive block range."""

    chain_name: str
    start_block: int
    end_block: int


@dataclass(frozen=True)
class ChainSnapshot:
    """Full canonical chain & tracked UTXO/tx snapshot for strict cross-node parity."""

    tip_number: int
    tip_hash: str
    block_hashes: Dict[int, str]
    tx_records: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    live_cells: Dict[Tuple[str, str], Dict[str, Any]] = field(default_factory=dict)


def assert_h256(value: Any, label: str) -> str:
    """Assert `value` is a canonical 0x-prefixed 64-hex-char H256 string."""
    assert isinstance(value, str) and _H256_RE.match(
        value
    ), f"Expected H256 hex string for {label}, got {value!r}"
    return value


def assert_version_matches_rpc(cli_version_stdout: str, rpc_version: str) -> str:
    """Verify `ckb --version` matches semver format and `local_node_info().version`."""
    stripped = cli_version_stdout.strip()
    match = _VERSION_LINE_RE.match(stripped)
    assert match is not None, f"Unexpected `ckb --version` output: {stripped!r}"
    parsed_version = match.group(1).strip()
    assert parsed_version == rpc_version, (
        f"CLI version {parsed_version!r} != RPC local_node_info().version "
        f"{rpc_version!r}"
    )
    return parsed_version


def parse_prometheus_metrics(text: str) -> Dict[str, Tuple[str, float]]:
    """Parse Prometheus exposition lines strictly; reject duplicates & non-finite values."""
    samples: Dict[str, Tuple[str, float]] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _PROM_SAMPLE_RE.match(line)
        assert match is not None, f"Malformed Prometheus sample line: {line!r}"
        name, raw_val = match.group(1), match.group(2)
        assert name not in samples, f"Duplicate Prometheus metric sample: {name!r}"
        try:
            numeric = float(raw_val)
        except ValueError as exc:
            raise AssertionError(
                f"Non-numeric Prometheus value for {name!r}: {raw_val!r}"
            ) from exc
        assert math.isfinite(
            numeric
        ), f"Non-finite Prometheus value for {name!r}: {raw_val!r}"
        samples[name] = (raw_val, numeric)
    return samples


def _assert_exact_int_metric(
    samples: Dict[str, Tuple[str, float]],
    metric_key: str,
    expected_int: int,
) -> None:
    assert metric_key in samples, (
        f"Missing `{metric_key}` in Prometheus metrics; "
        f"sample keys={sorted(samples)[:15]}"
    )
    raw_val, numeric = samples[metric_key]
    assert _EXACT_INT_RE.match(raw_val) and numeric == float(expected_int), (
        f"Prometheus {metric_key}={raw_val!r} (parsed {numeric}) "
        f"!= exact integer {expected_int}"
    )


def assert_prometheus_http_matches_node(
    response: Any,
    expected_tip: int,
    expected_pending: int,
) -> Dict[str, Tuple[str, float]]:
    """Assert HTTP 200, exact Prometheus Content-Type, and live tip/pending parity."""
    assert response.status_code == 200, (
        f"Expected HTTP 200 from Prometheus exporter, got {response.status_code}: "
        f"{response.text[:200]!r}"
    )
    content_type = response.headers.get("content-type", "").strip()
    assert (
        content_type == _PROM_CONTENT_TYPE
    ), f"Expected Content-Type {_PROM_CONTENT_TYPE!r}, got {content_type!r}"
    samples = parse_prometheus_metrics(response.text)
    assert samples, f"No Prometheus samples parsed from body: {response.text[:300]!r}"
    _assert_exact_int_metric(samples, "ckb_chain_tip", expected_tip)
    _assert_exact_int_metric(
        samples, 'ckb_tx_pool_entry{type="pending"}', expected_pending
    )
    return samples


def assert_list_hashes_schema(
    payload: Dict[str, Any],
    chain_name: str,
    expected_genesis: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate `ckb list-hashes` JSON/TOML structure strictly (rejects null entries)."""
    assert isinstance(payload, dict), f"Expected dict payload, got {type(payload)}"
    assert chain_name in payload, (
        f"Missing chain entry {chain_name!r} in list-hashes "
        f"keys={list(payload.keys())}"
    )
    entry = payload[chain_name]
    assert isinstance(entry, dict), f"Expected dict for {chain_name}, got {type(entry)}"
    missing = _LIST_HASHES_KEYS - set(entry.keys())
    assert (
        not missing
    ), f"Missing keys in list-hashes[{chain_name!r}]: {sorted(missing)}"

    assert_h256(entry["spec_hash"], f"{chain_name}.spec_hash")
    genesis = assert_h256(entry["genesis"], f"{chain_name}.genesis")
    assert_h256(entry["cellbase"], f"{chain_name}.cellbase")

    sys_cells = entry["system_cells"]
    dep_groups = entry["dep_groups"]
    assert isinstance(sys_cells, list) and len(sys_cells) >= 1
    assert isinstance(dep_groups, list) and len(dep_groups) >= 1

    for idx, cell in enumerate(sys_cells):
        assert isinstance(cell, dict), f"{chain_name}.system_cells[{idx}] must be dict"
        assert isinstance(cell.get("path"), str) and cell["path"]
        assert_h256(cell.get("tx_hash"), f"{chain_name}.system_cells[{idx}].tx_hash")
        assert_h256(
            cell.get("data_hash"), f"{chain_name}.system_cells[{idx}].data_hash"
        )
        assert isinstance(cell.get("index"), int) and cell["index"] >= 1

    for idx, group in enumerate(dep_groups):
        assert isinstance(group, dict), f"{chain_name}.dep_groups[{idx}] must be dict"
        assert_h256(group.get("tx_hash"), f"{chain_name}.dep_groups[{idx}].tx_hash")
        assert isinstance(group.get("index"), int) and group["index"] >= 0
        included = group.get("included_cells")
        assert isinstance(included, list) and included
        assert all(isinstance(item, str) and item for item in included)

    if expected_genesis is not None:
        assert genesis == expected_genesis, (
            f"list-hashes genesis {genesis} != node get_block_hash(0x0) "
            f"{expected_genesis}"
        )
    # Normalize TOML vs JSON representation of optional `type_hash: None` in `system_cells`.
    normalized_cells = [
        {k: v for k, v in cell.items() if not (k == "type_hash" and v is None)}
        for cell in sys_cells
    ]
    return {**entry, "system_cells": normalized_cells}


def _parse_stats_rows(
    lines: Sequence[str],
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    section = ""
    script_row: Optional[Dict[str, Any]] = None
    msg_row: Optional[Dict[str, Any]] = None
    for line in lines:
        if line == "by_miner_script:":
            section = "script"
            continue
        if line == "by_miner_message:":
            section = "message"
            continue
        if section == "script" and script_row is None:
            match = _MINER_SCRIPT_ROW_RE.match(line)
            if match:
                script_row = {
                    "percentage": float(match.group(1)),
                    "total": int(match.group(2)),
                    "args": match.group(3).lower(),
                    "code_hash": match.group(4).lower(),
                    "hash_type": match.group(5),
                }
        elif section == "message" and msg_row is None:
            match = _MINER_MSG_ROW_RE.match(line)
            if match:
                msg_row = {
                    "percentage": float(match.group(1)),
                    "total": int(match.group(2)),
                    "message": match.group(3),
                }
    return script_row, msg_row


def assert_stats_output(stdout: str, spec: StatsExpectation) -> Dict[str, Any]:
    """Assert `ckb stats` uncle_rate, miner script row, message row & `FIND-CFG-02`."""
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    assert lines, "Empty `ckb stats` stdout"

    uncle_match = _UNCLE_RATE_RE.match(lines[0])
    assert uncle_match is not None, f"Unexpected uncle_rate line: {lines[0]!r}"
    uncle_count = int(uncle_match.group(1))
    span_blocks = int(uncle_match.group(2))
    reported_ratio = float(uncle_match.group(3))
    expected_span = spec.to_block - spec.from_block
    assert (
        span_blocks == expected_span
    ), f"uncle_rate denominator {span_blocks} != expected (to - from)={expected_span}"
    assert (
        math.isfinite(reported_ratio)
        and abs(reported_ratio - (uncle_count / span_blocks)) < 1e-9
    ), f"uncle_rate ratio {reported_ratio} != {uncle_count}/{span_blocks}"

    assert (
        "by_miner_script:" in lines
    ), f"Missing `by_miner_script:` in stats:\n{stdout}"
    assert (
        "by_miner_message:" in lines
    ), f"Missing `by_miner_message:` in stats:\n{stdout}"

    script_row, msg_row = _parse_stats_rows(lines)
    assert script_row is not None, f"No miner script row parsed from stats:\n{stdout}"
    assert msg_row is not None, f"No miner message row parsed from stats:\n{stdout}"

    inclusive_blocks = spec.to_block - spec.from_block + 1
    expected_bug_pct = round(100.0 * inclusive_blocks / expected_span, 1)
    assert script_row["total"] == inclusive_blocks
    assert script_row["args"] == spec.expected_args.removeprefix("0x").lower()
    assert script_row["code_hash"] == spec.expected_code_hash.removeprefix("0x").lower()
    assert script_row["hash_type"] == spec.expected_hash_type
    assert script_row["percentage"] == expected_bug_pct, (
        f"FIND-CFG-02 sentinel mismatch: got {script_row['percentage']}%, "
        f"expected {expected_bug_pct}%"
    )
    assert msg_row["total"] == inclusive_blocks
    assert msg_row["percentage"] == expected_bug_pct
    assert msg_row["message"], "Expected non-empty miner message payload"
    return {
        "uncle_count": uncle_count,
        "span_blocks": span_blocks,
        "miner_row": script_row,
        "message_row": msg_row,
    }


def assert_replay_profile_output(
    stdout: str,
    expected_from: int,
    expected_to: int,
    expected_txs: int,
) -> None:
    """Validate `ckb replay --profile` output using strict word-boundary matching."""
    range_pat = re.compile(
        rf"\bStart profiling,\s+re-process blocks {expected_from}\.\.{expected_to}:"
    )
    assert range_pat.search(
        stdout
    ), f"Missing exact replay range {expected_from}..{expected_to} in stdout:\n{stdout}"
    end_pat = re.compile(
        rf"\bEnd profiling,\s+duration:[^,\n]+,\s+txs:{expected_txs},\s+tps:\d+\b"
    )
    assert end_pat.search(
        stdout
    ), f"Missing exact `txs:{expected_txs}` summary line in replay stdout:\n{stdout}"


def _assert_hash_pair(exp_val: Any, src_val: Any, label: str) -> None:
    """Validate that exported and source H256 hashes are both present and identical."""
    exp_h = assert_h256(exp_val, f"export {label}")
    src_h = assert_h256(src_val, f"source {label}")
    assert exp_h == src_h, f"Export {label} {exp_h} != source {src_h}"


def _assert_exported_block_parity(
    exp_block: Dict[str, Any],
    src_block: Dict[str, Any],
    expected_num: int,
) -> None:
    """Verify exported `header.hash`, every tx/uncle `hash`, and full block equality."""
    _assert_hash_pair(
        exp_block["header"].get("hash"),
        src_block["header"].get("hash"),
        f"block {expected_num} header.hash",
    )

    assert len(exp_block["transactions"]) == len(src_block["transactions"]), (
        f"Export block {expected_num} tx count {len(exp_block['transactions'])} != "
        f"source {len(src_block['transactions'])}"
    )
    for idx, (exp_tx, src_tx) in enumerate(
        zip(exp_block["transactions"], src_block["transactions"])
    ):
        _assert_hash_pair(
            exp_tx.get("hash"),
            src_tx.get("hash"),
            f"block {expected_num} tx[{idx}].hash",
        )

    assert len(exp_block["uncles"]) == len(src_block["uncles"])
    for idx, (exp_u, src_u) in enumerate(zip(exp_block["uncles"], src_block["uncles"])):
        _assert_hash_pair(
            exp_u["header"].get("hash"),
            src_u["header"].get("hash"),
            f"block {expected_num} uncle[{idx}].header.hash",
        )

    keys = ("header", "uncles", "transactions", "proposals", "extension")
    canonical_exp = {key: exp_block.get(key) for key in keys}
    canonical_src = {key: src_block.get(key) for key in keys}
    assert (
        canonical_exp == canonical_src
    ), f"Export block {expected_num} diverged from source RPC block"


def assert_export_jsonl_matches_source(
    jsonl_path: Path,
    source_blocks: Dict[int, Dict[str, Any]],
    expectation: ExportExpectation,
) -> List[Dict[str, Any]]:
    """Verify exact export filename, physical line count (no blanks), & full block parity."""
    assert jsonl_path.is_file(), f"Export file missing: {jsonl_path}"
    expected_name = (
        f"{expectation.chain_name}-"
        f"{expectation.start_block}-{expectation.end_block}.jsonl"
    )
    assert (
        jsonl_path.name == expected_name
    ), f"Export filename {jsonl_path.name!r} != expected {expected_name!r}"

    raw_lines = jsonl_path.read_text(encoding="utf-8").splitlines()
    expected_count = expectation.end_block - expectation.start_block + 1
    assert len(raw_lines) == expected_count, (
        f"Exported physical line count {len(raw_lines)} != expected {expected_count} "
        f"for range [{expectation.start_block}, {expectation.end_block}]"
    )

    parsed_blocks: List[Dict[str, Any]] = []
    for offset, raw_line in enumerate(raw_lines):
        assert raw_line.strip(), f"Unexpected blank line at export line {offset}"
        block = json.loads(raw_line)
        assert isinstance(block, dict)
        expected_num = expectation.start_block + offset
        src_block = source_blocks[expected_num]
        expected_keys = _EXPORT_BLOCK_BASE_KEYS | (
            {"extension"} if src_block.get("extension") is not None else set()
        )
        assert (
            set(block.keys()) == expected_keys
        ), f"Export line {offset} keys {set(block.keys())} != {expected_keys}"
        actual_num = int(block["header"]["number"], 16)
        assert (
            actual_num == expected_num
        ), f"Export line {offset} block number {actual_num} != expected {expected_num}"

        _assert_exported_block_parity(block, src_block, expected_num)
        parsed_blocks.append(block)
    return parsed_blocks


def _call_with_timeout(client: Any, method: str, params: Sequence[Any] = ()) -> Any:
    return client.call(
        method, list(params), try_count=1, timeout=_RPC_TIMEOUT, verbose=False
    )


def _capture_tracked_records(
    client: Any,
    tracked_tx_hashes: Iterable[str],
    tracked_outpoints: Sequence[Tuple[str, str]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[Tuple[str, str], Dict[str, Any]]]:
    tx_records: Dict[str, Dict[str, Any]] = {}
    for tx_hash in tracked_tx_hashes:
        record = _call_with_timeout(client, "get_transaction", [tx_hash])
        tx_records[tx_hash] = {
            "status": record["tx_status"]["status"],
            "block_hash": record["tx_status"].get("block_hash"),
            "tx_index": record["tx_status"].get("tx_index"),
            "transaction": record["transaction"],
        }

    live_cells: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for tx_hash, index_hex in tracked_outpoints:
        outpoint = {"tx_hash": tx_hash, "index": index_hex}
        live_cells[(tx_hash, index_hex)] = _call_with_timeout(
            client, "get_live_cell", [outpoint, True]
        )
    return tx_records, live_cells


def capture_chain_snapshot(
    client: Any,
    tracked_tx_hashes: Iterable[str] = (),
    tracked_outpoints: Sequence[Tuple[str, str]] = (),
) -> ChainSnapshot:
    """Capture canonical tip, all block hashes `0..=tip`, tracked txs, and live cells."""
    tip_num = int(_call_with_timeout(client, "get_tip_block_number"), 16)
    tip_header = _call_with_timeout(client, "get_tip_header")
    tip_hash = assert_h256(tip_header["hash"], "tip_header.hash")
    assert int(tip_header["number"], 16) == tip_num

    block_hashes = {
        height: assert_h256(
            _call_with_timeout(client, "get_block_hash", [hex(height)]),
            f"block_hash[{height}]",
        )
        for height in range(tip_num + 1)
    }
    assert block_hashes[tip_num] == tip_hash
    tx_records, live_cells = _capture_tracked_records(
        client, tracked_tx_hashes, tracked_outpoints
    )
    return ChainSnapshot(
        tip_number=tip_num,
        tip_hash=tip_hash,
        block_hashes=block_hashes,
        tx_records=tx_records,
        live_cells=live_cells,
    )


def assert_chain_snapshots_equal(
    expected: ChainSnapshot,
    actual: ChainSnapshot,
    label: str = "chain snapshot",
) -> None:
    """Assert two `ChainSnapshot` instances match 100% byte-for-byte across all fields."""
    assert (
        actual.tip_number == expected.tip_number
    ), f"{label}: tip_number {actual.tip_number} != {expected.tip_number}"
    assert (
        actual.tip_hash == expected.tip_hash
    ), f"{label}: tip_hash {actual.tip_hash} != {expected.tip_hash}"
    diverged = [
        height
        for height, expected_hash in expected.block_hashes.items()
        if actual.block_hashes.get(height) != expected_hash
    ]
    assert (
        not diverged and actual.block_hashes == expected.block_hashes
    ), f"{label}: block_hashes diverged at heights {diverged}"
    assert actual.tx_records == expected.tx_records, f"{label}: tx_records mismatch"
    assert actual.live_cells == expected.live_cells, f"{label}: live_cells mismatch"
