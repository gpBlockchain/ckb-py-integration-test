"""Reusable black-box oracles & reconcilers for Layer 1 config, CLI, and lifecycle tests.

Covers Prometheus metrics text reconciliation (`INV-CFG-03`), CLI metadata & output
schema verification (`INV-CFG-04`), JSONL export/import verification (`INV-CFG-05`),
and full-state chain snapshots across restarts/crashes/sync (`INV-CFG-05..07`).
Strictly adheres to `.pylintrc` (`max-args=5`, `max-line-length=100`).
"""

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

_VERSION_LINE_RE = re.compile(r"^ckb\s+(\d+\.\d+\.\d+.*)$")
_H256_RE = re.compile(r"^0x[0-9a-f]{64}$")
_PROM_SAMPLE_RE = re.compile(
    r"^([a-zA-Z_:][a-zA-Z0-9_:]*(?:\{[^}]*\})?)\s+([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)$"
)
_UNCLE_RATE_RE = re.compile(r"^uncle_rate:\s*(\d+)/(\d+)\(([^)]+)\)$")
_MINER_SCRIPT_ROW_RE = re.compile(
    r"^(\d+\.\d+)%\s*\|\s*(\d+)\s*\|\s*([0-9a-fA-F]+)\s*\|\s*([0-9a-fA-F]{64})\s*\|\s*(\w+)\s*$"
)
_EXPORT_BLOCK_KEYS = frozenset({"header", "uncles", "transactions", "proposals"})
_LIST_HASHES_KEYS = frozenset(
    {"spec_hash", "genesis", "cellbase", "system_cells", "dep_groups"}
)


@dataclass(frozen=True)
class StatsExpectation:
    """Expected `ckb stats --from X --to Y` parameters and miner script attributes."""

    from_block: int
    to_block: int
    expected_args: str
    expected_code_hash: str
    expected_hash_type: str = "Type"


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
    assert (
        parsed_version == rpc_version
    ), f"CLI version {parsed_version!r} != RPC local_node_info().version {rpc_version!r}"
    return parsed_version


def parse_prometheus_metrics(text: str) -> Dict[str, float]:
    """Parse Prometheus exposition format lines into `{metric_with_labels: float_value}`."""
    samples: Dict[str, float] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _PROM_SAMPLE_RE.match(line)
        if match:
            samples[match.group(1)] = float(match.group(2))
    return samples


def assert_prometheus_matches_node(
    metrics_text: str,
    expected_tip: int,
    expected_pending: int,
) -> Dict[str, float]:
    """Assert Prometheus `GET /` samples match live CKB tip and tx-pool state."""
    samples = parse_prometheus_metrics(metrics_text)
    assert (
        samples
    ), f"No Prometheus metric samples parsed from body: {metrics_text[:300]!r}"
    assert (
        "ckb_chain_tip" in samples
    ), f"Missing `ckb_chain_tip` in Prometheus metrics; keys={sorted(samples)[:15]}"
    assert (
        int(samples["ckb_chain_tip"]) == expected_tip
    ), f"Prometheus ckb_chain_tip={samples['ckb_chain_tip']} != RPC tip={expected_tip}"
    pending_key = 'ckb_tx_pool_entry{type="pending"}'
    assert pending_key in samples, f"Missing `{pending_key}` in Prometheus metrics"
    assert (
        int(samples[pending_key]) == expected_pending
    ), f"Prometheus {pending_key}={samples[pending_key]} != RPC pending={expected_pending}"
    return samples


def assert_list_hashes_schema(
    payload: Dict[str, Any],
    chain_name: str,
    expected_genesis: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate `ckb list-hashes` parsed JSON/TOML structure and optional genesis match."""
    assert isinstance(payload, dict), f"Expected dict payload, got {type(payload)}"
    assert (
        chain_name in payload
    ), f"Missing chain entry {chain_name!r} in list-hashes keys={list(payload.keys())}"
    entry = payload[chain_name]
    assert isinstance(entry, dict), f"Expected dict for {chain_name}, got {type(entry)}"
    missing = _LIST_HASHES_KEYS - set(entry.keys())
    assert (
        not missing
    ), f"Missing keys in list-hashes[{chain_name!r}]: {sorted(missing)}"

    assert_h256(entry["spec_hash"], f"{chain_name}.spec_hash")
    genesis = assert_h256(entry["genesis"], f"{chain_name}.genesis")
    assert_h256(entry["cellbase"], f"{chain_name}.cellbase")
    assert isinstance(entry["system_cells"], list) and len(entry["system_cells"]) >= 1
    assert isinstance(entry["dep_groups"], list) and len(entry["dep_groups"]) >= 1

    for idx, cell in enumerate(entry["system_cells"]):
        assert_h256(cell["tx_hash"], f"{chain_name}.system_cells[{idx}].tx_hash")
        assert_h256(cell["data_hash"], f"{chain_name}.system_cells[{idx}].data_hash")
        assert isinstance(cell["index"], int) and cell["index"] >= 1

    if expected_genesis is not None:
        assert (
            genesis == expected_genesis
        ), f"list-hashes genesis {genesis} != node get_block_hash(0x0) {expected_genesis}"
    return entry


def assert_stats_output(stdout: str, spec: StatsExpectation) -> Dict[str, Any]:
    """Assert `ckb stats` output matches chain range and locks `FIND-CFG-02` divisor formula."""
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    assert lines, "Empty `ckb stats` stdout"

    uncle_match = _UNCLE_RATE_RE.match(lines[0])
    assert uncle_match is not None, f"Unexpected uncle_rate line: {lines[0]!r}"
    uncle_count = int(uncle_match.group(1))
    span_blocks = int(uncle_match.group(2))
    expected_span = spec.to_block - spec.from_block
    assert (
        span_blocks == expected_span
    ), f"uncle_rate denominator {span_blocks} != expected (to - from)={expected_span}"

    assert (
        "by_miner_script:" in lines
    ), f"Missing `by_miner_script:` in stats:\n{stdout}"
    assert (
        "by_miner_message:" in lines
    ), f"Missing `by_miner_message:` in stats:\n{stdout}"

    expected_args = spec.expected_args.removeprefix("0x").lower()
    expected_code = spec.expected_code_hash.removeprefix("0x").lower()
    inclusive_blocks = spec.to_block - spec.from_block + 1
    expected_bug_pct = round(100.0 * inclusive_blocks / expected_span, 1)

    matched_row: Optional[Dict[str, Any]] = None
    for line in lines:
        row_match = _MINER_SCRIPT_ROW_RE.match(line)
        if row_match:
            matched_row = {
                "percentage": float(row_match.group(1)),
                "total": int(row_match.group(2)),
                "args": row_match.group(3).lower(),
                "code_hash": row_match.group(4).lower(),
                "hash_type": row_match.group(5),
            }
            break

    assert matched_row is not None, f"No miner script row parsed from stats:\n{stdout}"
    assert (
        matched_row["total"] == inclusive_blocks
    ), f"stats total={matched_row['total']} != inclusive count {inclusive_blocks}"
    assert (
        matched_row["args"] == expected_args
    ), f"stats miner args={matched_row['args']} != {expected_args}"
    assert (
        matched_row["code_hash"] == expected_code
    ), f"stats code_hash={matched_row['code_hash']} != {expected_code}"
    assert (
        matched_row["hash_type"] == spec.expected_hash_type
    ), f"stats hash_type={matched_row['hash_type']} != {spec.expected_hash_type}"
    # Lock FIND-CFG-02: `stats.rs:772,791` loops `from..=to` (inclusive) but divides by `to - from`.
    assert matched_row["percentage"] == expected_bug_pct, (
        f"FIND-CFG-02 sentinel mismatch: got {matched_row['percentage']}%, "
        f"expected {expected_bug_pct}% (upstream may have fixed stats.rs divisor)"
    )
    return {
        "uncle_count": uncle_count,
        "span_blocks": span_blocks,
        "miner_row": matched_row,
    }


def assert_export_jsonl_matches_source(
    jsonl_path: Path,
    source_blocks: Dict[int, Dict[str, Any]],
    expected_range: Tuple[int, int],
) -> List[Dict[str, Any]]:
    """Verify exported JSONL file schema, line count, and block-by-block parity with source."""
    assert jsonl_path.is_file(), f"Export file missing: {jsonl_path}"
    raw_lines = [
        line
        for line in jsonl_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    start_num, end_num = expected_range
    expected_count = end_num - start_num + 1
    assert len(raw_lines) == expected_count, (
        f"Exported line count {len(raw_lines)} != expected {expected_count} "
        f"for range [{start_num}, {end_num}]"
    )

    parsed_blocks: List[Dict[str, Any]] = []
    for offset, raw_line in enumerate(raw_lines):
        block = json.loads(raw_line)
        assert isinstance(block, dict)
        assert _EXPORT_BLOCK_KEYS.issubset(
            block.keys()
        ), f"Export line {offset} missing keys: {_EXPORT_BLOCK_KEYS - set(block.keys())}"
        expected_num = start_num + offset
        actual_num = int(block["header"]["number"], 16)
        assert (
            actual_num == expected_num
        ), f"Export line {offset} block number {actual_num} != expected {expected_num}"
        src = source_blocks[expected_num]
        assert block["header"]["parent_hash"] == src["header"]["parent_hash"]
        assert (
            block["header"]["transactions_root"] == src["header"]["transactions_root"]
        )
        assert len(block["transactions"]) == len(src["transactions"])
        parsed_blocks.append(block)
    return parsed_blocks


def _capture_tracked_records(
    client: Any,
    tracked_tx_hashes: Iterable[str],
    tracked_outpoints: Sequence[Tuple[str, str]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[Tuple[str, str], Dict[str, Any]]]:
    tx_records: Dict[str, Dict[str, Any]] = {}
    for tx_hash in tracked_tx_hashes:
        record = client.call("get_transaction", [tx_hash], verbose=False)
        tx_records[tx_hash] = {
            "status": record["tx_status"]["status"],
            "block_hash": record["tx_status"].get("block_hash"),
            "transaction": record["transaction"],
        }

    live_cells: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for tx_hash, index_hex in tracked_outpoints:
        outpoint = {"tx_hash": tx_hash, "index": index_hex}
        live_cells[(tx_hash, index_hex)] = client.call(
            "get_live_cell", [outpoint, True], verbose=False
        )
    return tx_records, live_cells


def capture_chain_snapshot(
    client: Any,
    tracked_tx_hashes: Iterable[str] = (),
    tracked_outpoints: Sequence[Tuple[str, str]] = (),
) -> ChainSnapshot:
    """Capture canonical tip, all block hashes `0..=tip`, tracked txs, and live cell states."""
    tip_num = int(client.call("get_tip_block_number", [], verbose=False), 16)
    tip_header = client.call("get_tip_header", [], verbose=False)
    tip_hash = assert_h256(tip_header["hash"], "tip_header.hash")
    assert int(tip_header["number"], 16) == tip_num

    block_hashes = {
        height: assert_h256(
            client.call("get_block_hash", [hex(height)], verbose=False),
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
