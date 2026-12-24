# pylint: disable=too-many-lines
"""Phase Final F.1 (`FG-CFG-02`): CLI lifecycle, crash recovery & cross-version compat suite.

Covers all 25 atomic test points assigned to `FG-CFG-02` in
`docs/test-design/domains/config_and_cli.md` and
`docs/test-design/rpc/config_and_cli_lifecycle.md`:
- L0 Smoke (5): `CFG-IN-06`, `CFG-OUT-01`..`CFG-OUT-05`
- L1 Core (17): `CFG-IN-07`..`CFG-IN-10`, `CFG-OUT-06`..`CFG-OUT-09`,
                `CFG-ST-01`..`CFG-ST-08`
- L2 Full  (3): `CFG-SC-03`, `CFG-SC-04`, `CFG-ST-09`

Locks upstream findings `FIND-CFG-01` (`init --import-spec -`), `FIND-CFG-02`
(`stats` divisor), `FIND-CFG-03` (`--overwrite-spec` log), and `FIND-CFG-06`
(spec/genesis mismatch tokio exit deadlock) with zero bare `time.sleep()` and
strict process/directory cleanup.
"""

import base64
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import toml

from framework.config_asserter import (
    ChainSnapshot,
    StatsExpectation,
    assert_chain_snapshots_equal,
    assert_export_jsonl_matches_source,
    assert_list_hashes_schema,
    assert_stats_output,
    assert_version_matches_rpc,
    capture_chain_snapshot,
)
from framework.helper.tx_pool_builder import (
    discover_dev_context,
    mine_tx_to_state,
    wait_tx_pool_synced,
)
from test_cases.config_v2.conftest import (
    DEFAULT_BA_ARGS,
    ConfigNodeFactory,
    InitNodeOptions,
    ManagedConfigNode,
    allocate_port_pair,
    run_ckb_cli,
    send_and_optionally_commit_transfer,
    wait_until,
)

EXIT_CLAP = 2
EXIT_CLI = 64
EXIT_CONFIG = 65
EXIT_IO = 66
EXIT_FAILURE = 113
ZERO_H256 = "0x" + "0" * 64


@dataclass(frozen=True)
class SeededSourceChain:  # pylint: disable=too-many-instance-attributes
    """Stopped 12+ block dev chain with real committed transfers for read-only CLI tests."""

    root_dir: Path
    spec_path: Path
    snapshot: ChainSnapshot
    blocks: Dict[int, Dict[str, Any]]
    tracked_tx_hashes: Tuple[str, ...]
    tracked_outpoints: Tuple[Tuple[str, str], ...]
    ba_code_hash: str
    ba_args: str
    full_export_jsonl: Path


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_toml(path: Path) -> Dict[str, Any]:
    return toml.loads(path.read_text(encoding="utf-8"))


def _connect_and_sync_pair(
    dialer: ManagedConfigNode,
    listener: ManagedConfigNode,
    expected_tip: int,
    expected_hash: str,
) -> None:
    """Connect `dialer` -> `listener` over loopback P2P and wait for tip parity."""
    listener_info = listener.client.call("local_node_info", [], verbose=False)
    listener_id = listener_info["node_id"]
    dial_addr = f"/ip4/127.0.0.1/tcp/{listener.p2p_port}"
    dialer.client.call("add_node", [listener_id, dial_addr], verbose=False)

    wait_until(
        lambda: any(
            peer.get("node_id") == listener_id
            for peer in dialer.client.call("get_peers", [], verbose=False)
        ),
        timeout=15.0,
        desc="dialer connected to listener",
    )
    wait_until(
        lambda: (
            int(dialer.client.call("get_tip_block_number", [], verbose=False), 16)
            == expected_tip
            and dialer.client.call("get_block_hash", [hex(expected_tip)], verbose=False)
            == expected_hash
        ),
        timeout=20.0,
        desc=f"dialer synced to tip {expected_tip}",
    )


def _mine_three_transfers_and_snapshot(
    node: ManagedConfigNode,
) -> Tuple[
    ChainSnapshot,
    Dict[int, Dict[str, Any]],
    Tuple[str, ...],
    Tuple[Tuple[str, str], ...],
]:
    ctx = discover_dev_context(node.client)
    current_cell = ctx.account1_cell
    tx_hashes: List[str] = []
    outpoints: List[Tuple[str, str]] = [(current_cell.tx_hash, hex(current_cell.index))]
    for amount_ckb in (200, 150, 100):
        tx_hash, recipient, current_cell = send_and_optionally_commit_transfer(
            node, current_cell, amount_ckb=amount_ckb, commit=True
        )
        tx_hashes.append(tx_hash)
        outpoints.append((recipient.tx_hash, hex(recipient.index)))
        outpoints.append((current_cell.tx_hash, hex(current_cell.index)))

    tip_now = int(node.client.call("get_tip_block_number", [], verbose=False), 16)
    if tip_now < 12:
        node.mine_blocks(12 - tip_now)

    tracked_txs = tuple(tx_hashes)
    tracked_outpoints = tuple(outpoints)
    snapshot = capture_chain_snapshot(node.client, tracked_txs, tracked_outpoints)
    assert snapshot.tip_number >= 12
    assert snapshot.live_cells[tracked_outpoints[0]]["status"] == "unknown"
    assert snapshot.live_cells[tracked_outpoints[1]]["status"] == "live"
    assert snapshot.live_cells[tracked_outpoints[-1]]["status"] == "live"

    blocks = {
        height: node.client.call("get_block_by_number", [hex(height)], verbose=False)
        for height in range(snapshot.tip_number + 1)
    }
    return snapshot, blocks, tracked_txs, tracked_outpoints


@pytest.fixture(scope="module", name="seeded_source_chain")
def fixture_seeded_source_chain() -> Iterator[SeededSourceChain]:
    """Build one clean 12+ block chain with 3 real committed transfers, then stop it."""
    tmp_root = Path(tempfile.mkdtemp(prefix="cfg_seeded_src_"))
    try:
        with ExitStack() as stack:
            factory = ConfigNodeFactory(stack=stack, base_dir=tmp_root)
            node = factory.init_node(
                name="seeded_src",
                options=InitNodeOptions(genesis_message="cfg-v2-seeded-source"),
            )
            ba_cfg = _load_toml(node.ckb_toml)["block_assembler"]

            node.start()
            snapshot, blocks, tracked_txs, tracked_outpoints = (
                _mine_three_transfers_and_snapshot(node)
            )
            assert node.stop_graceful() == 0

            export_dir = tmp_root / "exported_full"
            exp_res = run_ckb_cli(
                ["export", "-C", str(node.root_dir), "--target", str(export_dir)]
            )
            assert exp_res.returncode == 0, f"Seed export failed: {exp_res.combined}"
            exported_files = sorted(export_dir.glob("*.jsonl"))
            assert (
                len(exported_files) == 1
            ), f"Expected 1 jsonl file, got {exported_files}"

            yield SeededSourceChain(
                root_dir=node.root_dir,
                spec_path=node.dev_spec_toml,
                snapshot=snapshot,
                blocks=blocks,
                tracked_tx_hashes=tracked_txs,
                tracked_outpoints=tracked_outpoints,
                ba_code_hash=ba_cfg["code_hash"],
                ba_args=ba_cfg["args"],
                full_export_jsonl=exported_files[0],
            )
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


# ---------------------------------------------------------------------------
# L0 Smoke: CLI version, init matrix, list-hashes, overwrite protection
# ---------------------------------------------------------------------------


@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-OUT-01", "INV-CFG-04")
def test_cfg_out_01_ckb_version_matches_rpc_local_node_info(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """`ckb --version` matches strict semver format and live `local_node_info().version`."""
    ver_res = run_ckb_cli(["--version"])
    assert ver_res.returncode == 0, f"--version failed: {ver_res.combined}"

    node = cfg_node_factory.init_node(name="ver_check")
    node.start()
    rpc_version = node.client.call("local_node_info", [], verbose=False)["version"]
    assert_version_matches_rpc(ver_res.stdout, rpc_version)
    assert node.stop_graceful() == 0


@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-OUT-02", "INV-CFG-04")
def test_cfg_out_02_init_list_chains_exact_inventory() -> None:
    """`ckb init --list-chains` outputs the exact 5 built-in chain identifiers."""
    res = run_ckb_cli(["init", "--list-chains"])
    assert res.returncode == 0, f"--list-chains failed: {res.combined}"
    chains = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    assert chains == ["mainnet", "testnet", "preview", "staging", "dev"]


@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-OUT-03", "INV-CFG-04")
def test_cfg_out_03_init_chains_dev_testnet_mainnet_and_flags(tmp_path: Path) -> None:
    """`ckb init` for dev/testnet/mainnet generates valid config files honoring CLI flags."""
    for chain_name in ("dev", "testnet", "mainnet"):
        target_dir = tmp_path / f"init_{chain_name}"
        target_dir.mkdir()
        rpc_port, p2p_port = allocate_port_pair()
        args = [
            "init",
            "-C",
            str(target_dir),
            "--chain",
            chain_name,
            "--rpc-port",
            str(rpc_port),
            "--p2p-port",
            str(p2p_port),
            "--ba-arg",
            DEFAULT_BA_ARGS,
            "--log-to",
            "file",
        ]
        res = run_ckb_cli(args)
        assert res.returncode == 0, f"init {chain_name} failed: {res.combined}"

        assert (target_dir / "ckb.toml").is_file()
        assert (target_dir / "ckb-miner.toml").is_file()
        assert (target_dir / "default.db-options").is_file()

        cfg = _load_toml(target_dir / "ckb.toml")
        assert cfg["rpc"]["listen_address"] == f"127.0.0.1:{rpc_port}"
        assert any(
            f"/tcp/{p2p_port}" in addr for addr in cfg["network"]["listen_addresses"]
        )
        assert cfg["block_assembler"]["args"] == DEFAULT_BA_ARGS
        assert cfg["logger"]["log_to_file"] is True
        assert cfg["logger"]["log_to_stdout"] is False

        if chain_name == "dev":
            assert (target_dir / "specs" / "dev.toml").is_file()
            assert cfg["chain"]["spec"] == {"file": "specs/dev.toml"}
        else:
            assert cfg["chain"]["spec"] == {"bundled": f"specs/{chain_name}.toml"}


@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-OUT-04", "INV-CFG-04")
def test_cfg_out_04_list_hashes_json_toml_bundled_and_live_genesis_parity(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """`ckb list-hashes` JSON/TOML/bundled schemas match live node `get_block_hash(0x0)`."""
    node = cfg_node_factory.init_node(
        name="list_hashes",
        options=InitNodeOptions(genesis_message="cfg-out-04-genesis"),
    )
    res_json = run_ckb_cli(["list-hashes", "-C", str(node.root_dir), "-f", "json"])
    assert res_json.returncode == 0, f"list-hashes json failed: {res_json.combined}"
    json_payload = json.loads(res_json.stdout)

    res_toml = run_ckb_cli(["list-hashes", "-C", str(node.root_dir), "-f", "toml"])
    assert res_toml.returncode == 0, f"list-hashes toml failed: {res_toml.combined}"
    toml_payload = toml.loads(res_toml.stdout)

    node.start()
    live_genesis = node.client.call("get_block_hash", ["0x0"], verbose=False)
    assert node.stop_graceful() == 0

    json_entry = assert_list_hashes_schema(
        json_payload, "ckb_dev", expected_genesis=live_genesis
    )
    toml_entry = assert_list_hashes_schema(
        toml_payload, "ckb_dev", expected_genesis=live_genesis
    )
    assert json_entry["spec_hash"] == toml_entry["spec_hash"]
    assert json_entry["cellbase"] == toml_entry["cellbase"]

    # Bundled mode lists all 5 official specs.
    res_bundled = run_ckb_cli(["list-hashes", "--bundled", "-f", "json"])
    assert res_bundled.returncode == 0, f"list-hashes -b failed: {res_bundled.combined}"
    bundled_payload = json.loads(res_bundled.stdout)
    for expected_key in ("ckb", "ckb_testnet", "ckb_dev"):
        assert_list_hashes_schema(bundled_payload, expected_key)


def _verify_import_spec_file(
    cfg_node_factory: ConfigNodeFactory, tmp_path: Path, base_spec: Path
) -> None:
    custom_spec_src = tmp_path / "external_custom_dev.toml"
    spec_data = _load_toml(base_spec)
    spec_data["genesis"]["genesis_cell"]["message"] = "imported-external-spec-v1"
    custom_spec_src.write_text(toml.dumps(spec_data), encoding="utf-8")

    imported_node = cfg_node_factory.init_node(
        name="imported_spec",
        options=InitNodeOptions(import_spec=custom_spec_src),
    )
    lh_res = run_ckb_cli(
        ["list-hashes", "-C", str(imported_node.root_dir), "-f", "json"]
    )
    assert lh_res.returncode == 0
    expected_genesis = json.loads(lh_res.stdout)["ckb_dev"]["genesis"]

    imported_node.start()
    live_genesis = imported_node.client.call("get_block_hash", ["0x0"], verbose=False)
    assert live_genesis == expected_genesis
    assert imported_node.stop_graceful() == 0


@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-OUT-05", "INV-CFG-04")
def test_cfg_out_05_init_overwrite_protection_force_and_import_spec_file(
    cfg_node_factory: ConfigNodeFactory, tmp_path: Path
) -> None:
    """`ckb init` protects existing files without `--force`, overwrites with `--force`,
    and imports external chain spec files via `--import-spec <file>`.
    """
    node_dir = tmp_path / "init_protect"
    node_dir.mkdir()
    port_a, p2p_a = allocate_port_pair()
    port_b, p2p_b = allocate_port_pair()
    while port_b in (port_a, p2p_a) or p2p_b in (port_a, p2p_a):
        port_b, p2p_b = allocate_port_pair()

    res1 = run_ckb_cli(
        [
            "init",
            "-C",
            str(node_dir),
            "--chain",
            "dev",
            "--rpc-port",
            str(port_a),
            "--p2p-port",
            str(p2p_a),
        ]
    )
    assert res1.returncode == 0
    ckb_toml_path = node_dir / "ckb.toml"
    original_sha = _sha256_file(ckb_toml_path)

    # Re-init without `--force` MUST fail (113) and preserve original file bytes identically.
    res_reject = run_ckb_cli(
        [
            "init",
            "-C",
            str(node_dir),
            "--chain",
            "dev",
            "--rpc-port",
            str(port_b),
            "--p2p-port",
            str(p2p_b),
        ]
    )
    assert res_reject.returncode == EXIT_FAILURE
    assert "already exist" in res_reject.stderr
    assert _sha256_file(ckb_toml_path) == original_sha

    # Re-init WITH `--force` overwrites cleanly with new ports.
    res_force = run_ckb_cli(
        [
            "init",
            "-C",
            str(node_dir),
            "--chain",
            "dev",
            "--force",
            "--rpc-port",
            str(port_b),
            "--p2p-port",
            str(p2p_b),
        ]
    )
    assert res_force.returncode == 0
    assert _sha256_file(ckb_toml_path) != original_sha
    assert _load_toml(ckb_toml_path)["rpc"]["listen_address"] == f"127.0.0.1:{port_b}"

    _verify_import_spec_file(
        cfg_node_factory, tmp_path, node_dir / "specs" / "dev.toml"
    )


@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-IN-06", "INV-CFG-04")
def test_cfg_in_06_init_invalid_chain_and_non_dev_genesis_message_fail_fast(
    tmp_path: Path,
) -> None:
    """Invalid `--chain` name exits 2; `--genesis-message` on non-dev chain exits 113."""
    bad_chain_dir = tmp_path / "bad_chain"
    bad_chain_dir.mkdir()
    res_chain = run_ckb_cli(
        ["init", "-C", str(bad_chain_dir), "--chain", "nonexistent_net"]
    )
    assert res_chain.returncode == EXIT_CLAP
    assert not any(bad_chain_dir.iterdir()), "Invalid init must not create any files"

    testnet_dir = tmp_path / "testnet_genesis_msg"
    testnet_dir.mkdir()
    res_msg = run_ckb_cli(
        [
            "init",
            "-C",
            str(testnet_dir),
            "--chain",
            "testnet",
            "--genesis-message",
            "should-be-rejected",
        ]
    )
    assert res_msg.returncode == EXIT_FAILURE
    assert "only works for dev chains" in res_msg.stderr


# ---------------------------------------------------------------------------
# L1 Core: Export / Import, Offline Maintenance CLI, SIGTERM / SIGKILL, Spec Gates
# ---------------------------------------------------------------------------


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-CFG-01")
@pytest.mark.atomic_ids("CFG-IN-10", "INV-CFG-04")
def test_cfg_in_10_init_import_spec_stdin_base64_bug_sentinel(tmp_path: Path) -> None:
    """Lock `FIND-CFG-01`: `ckb init --import-spec -` calls `encode` instead of `decode`.

    Upstream bug in `ckb-bin/src/subcommand/init.rs:540`: base64 stdin input is
    re-encoded instead of decoded, corrupting `specs/dev.toml` and failing with exit 65.
    """
    ref_dir = tmp_path / "ref_dev"
    ref_dir.mkdir()
    assert run_ckb_cli(["init", "-C", str(ref_dir), "--chain", "dev"]).returncode == 0
    raw_spec = (ref_dir / "specs" / "dev.toml").read_bytes()
    b64_spec = base64.b64encode(raw_spec).decode("ascii")

    stdin_dir = tmp_path / "stdin_import"
    stdin_dir.mkdir()
    res = run_ckb_cli(
        ["init", "-C", str(stdin_dir), "--chain", "dev", "--import-spec", "-"],
        stdin_text=b64_spec,
    )
    assert res.returncode == EXIT_CONFIG, (
        f"FIND-CFG-01: expected exit {EXIT_CONFIG} (double-encoded spec), "
        f"got {res.returncode}: {res.combined}"
    )
    written = (stdin_dir / "specs" / "dev.toml").read_text(encoding="utf-8")
    assert written == base64.b64encode(b64_spec.encode("ascii")).decode("ascii")


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-OUT-06", "INV-CFG-05")
def test_cfg_out_06_export_full_and_range_jsonl_verification(
    seeded_source_chain: SeededSourceChain, tmp_path: Path
) -> None:
    """Verify full and `--from`/`--to` ranged `ckb export` JSONL parity with source blocks."""
    # 1. Full export already generated from seeded chain.
    assert_export_jsonl_matches_source(
        seeded_source_chain.full_export_jsonl,
        seeded_source_chain.blocks,
        expected_range=(0, seeded_source_chain.snapshot.tip_number),
    )

    # 2. Ranged export `--from 2 --to 8`.
    range_dir = tmp_path / "export_range_2_8"
    res = run_ckb_cli(
        [
            "export",
            "-C",
            str(seeded_source_chain.root_dir),
            "--target",
            str(range_dir),
            "--from",
            "2",
            "--to",
            "8",
        ]
    )
    assert res.returncode == 0, f"ranged export failed: {res.combined}"
    files = sorted(range_dir.glob("*.jsonl"))
    assert len(files) == 1
    assert_export_jsonl_matches_source(
        files[0],
        seeded_source_chain.blocks,
        expected_range=(2, 8),
    )


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-ST-01", "INV-CFG-05")
def test_cfg_st_01_export_import_full_state_roundtrip(
    seeded_source_chain: SeededSourceChain, cfg_node_factory: ConfigNodeFactory
) -> None:
    """Import exported JSONL into a fresh node and reconcile 100% of blocks, txs, and cells."""
    target = cfg_node_factory.init_node(
        name="import_target",
        options=InitNodeOptions(import_spec=seeded_source_chain.spec_path),
    )
    imp_res = run_ckb_cli(
        [
            "import",
            "-C",
            str(target.root_dir),
            str(seeded_source_chain.full_export_jsonl),
        ]
    )
    assert imp_res.returncode == 0, f"ckb import failed: {imp_res.combined}"

    assert target.start() == seeded_source_chain.snapshot.tip_number
    target_snap = capture_chain_snapshot(
        target.client,
        seeded_source_chain.tracked_tx_hashes,
        seeded_source_chain.tracked_outpoints,
    )
    assert_chain_snapshots_equal(
        seeded_source_chain.snapshot,
        target_snap,
        label="export->import target vs source",
    )
    assert target.stop_graceful() == 0


def _assert_wrong_spec_import_rejected(
    seeded_source_chain: SeededSourceChain,
    cfg_node_factory: ConfigNodeFactory,
    tmp_path: Path,
) -> None:
    """Export non-genesis range 1..3 and verify different-genesis target rejects it."""
    wrong_range_dir = tmp_path / "wrong_range_exp"
    exp_range = run_ckb_cli(
        [
            "export",
            "-C",
            str(seeded_source_chain.root_dir),
            "--target",
            str(wrong_range_dir),
            "--from",
            "1",
            "--to",
            "3",
        ]
    )
    assert exp_range.returncode == 0
    range_jsonl = sorted(wrong_range_dir.glob("*.jsonl"))[0]

    wrong_spec_target = cfg_node_factory.init_node(
        name="imp_wrong_spec",
        options=InitNodeOptions(genesis_message="different-chain-genesis-xyz"),
    )
    res_wrong = run_ckb_cli(
        ["import", "-C", str(wrong_spec_target.root_dir), str(range_jsonl)]
    )
    assert res_wrong.returncode == EXIT_FAILURE
    assert "was not found in the database" in res_wrong.stderr
    assert wrong_spec_target.start() == 0, "Wrong-spec import polluted blank DB!"
    assert wrong_spec_target.stop_graceful() == 0


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-IN-08", "INV-CFG-05")
def test_cfg_in_08_import_corrupted_truncated_and_wrong_spec_unpolluted(
    seeded_source_chain: SeededSourceChain,
    cfg_node_factory: ConfigNodeFactory,
    tmp_path: Path,
) -> None:
    """Corrupted JSONL, truncated JSONL, and wrong-spec export must fail without polluting DB."""
    first_line = seeded_source_chain.full_export_jsonl.read_text(
        encoding="utf-8"
    ).splitlines()[0]
    corrupted_file = tmp_path / "corrupted.jsonl"
    corrupted_file.write_text('{"not_a_block": 1}\n{broken json\n', encoding="utf-8")
    truncated_file = tmp_path / "truncated.jsonl"
    truncated_file.write_text(first_line[:64], encoding="utf-8")
    empty_file = tmp_path / "empty.jsonl"
    empty_file.write_text("", encoding="utf-8")

    # 1. Corrupted/truncated first line (`import.rs:94` panics 101) & empty file (113).
    bad_cases = (
        ("corrupted", corrupted_file, 101, "parse first block from json"),
        ("truncated", truncated_file, 101, "parse first block from json"),
        ("empty", empty_file, EXIT_FAILURE, "empty or malformed"),
    )
    for label, bad_path, expected_code, expected_hint in bad_cases:
        target = cfg_node_factory.init_node(
            name=f"imp_bad_{label}",
            options=InitNodeOptions(import_spec=seeded_source_chain.spec_path),
        )
        res = run_ckb_cli(["import", "-C", str(target.root_dir), str(bad_path)])
        assert (
            res.returncode == expected_code
        ), f"[{label}] expected exit {expected_code}, got {res.returncode}: {res.combined}"
        assert (
            expected_hint in res.stderr.lower()
        ), f"[{label}] expected {expected_hint!r} in stderr, got: {res.stderr}"
        assert target.start() == 0, f"[{label}] polluted blank target DB!"
        assert target.stop_graceful() == 0

    # 2. Wrong-genesis range export must fail fast and leave target DB unpolluted.
    _assert_wrong_spec_import_rejected(seeded_source_chain, cfg_node_factory, tmp_path)


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-CFG-02")
@pytest.mark.atomic_ids("CFG-OUT-07", "INV-CFG-04")
def test_cfg_out_07_stats_output_and_miner_script_parity(
    seeded_source_chain: SeededSourceChain,
) -> None:
    """`ckb stats` reports exact uncle_rate, miner script, and locks `FIND-CFG-02` divisor."""
    to_block = seeded_source_chain.snapshot.tip_number
    res = run_ckb_cli(
        [
            "stats",
            "-C",
            str(seeded_source_chain.root_dir),
            "--from",
            "1",
            "--to",
            str(to_block),
        ]
    )
    assert res.returncode == 0, f"ckb stats failed: {res.combined}"
    parsed = assert_stats_output(
        res.stdout,
        StatsExpectation(
            from_block=1,
            to_block=to_block,
            expected_args=seeded_source_chain.ba_args,
            expected_code_hash=seeded_source_chain.ba_code_hash,
        ),
    )
    assert parsed["uncle_count"] == 0


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-OUT-08", "INV-CFG-04")
def test_cfg_out_08_replay_profile_and_sanity_check(
    seeded_source_chain: SeededSourceChain, tmp_path: Path
) -> None:
    """`ckb replay --profile` and `--sanity-check` replay all blocks & txs cleanly."""
    replay_tmp = tmp_path / "replay_scratch"
    replay_tmp.mkdir()
    tip_num = seeded_source_chain.snapshot.tip_number

    res_prof = run_ckb_cli(
        [
            "replay",
            "-C",
            str(seeded_source_chain.root_dir),
            "--tmp-target",
            str(replay_tmp),
            "--profile",
            "1",
            str(tip_num),
        ]
    )
    assert res_prof.returncode == 0, f"replay --profile failed: {res_prof.combined}"
    assert f"re-process blocks 1..{tip_num}" in res_prof.stdout
    expected_txs = len(seeded_source_chain.tracked_tx_hashes)
    assert (
        f"txs:{expected_txs}" in res_prof.stdout
    ), f"Expected `txs:{expected_txs}` in replay output:\n{res_prof.stdout}"

    res_sanity = run_ckb_cli(
        [
            "replay",
            "-C",
            str(seeded_source_chain.root_dir),
            "--tmp-target",
            str(replay_tmp),
            "--sanity-check",
        ]
    )
    assert (
        res_sanity.returncode == 0
    ), f"replay --sanity-check failed: {res_sanity.combined}"


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-IN-07", "INV-CFG-04")
def test_cfg_in_07_stats_and_replay_invalid_range_and_args_fail_fast(
    seeded_source_chain: SeededSourceChain, tmp_path: Path
) -> None:
    """Verify exact non-zero exit codes for invalid `stats` ranges & `replay` arguments."""
    src_dir = str(seeded_source_chain.root_dir)
    tip_num = seeded_source_chain.snapshot.tip_number

    # `stats`: `from >= to` -> ExitCode::Cli (64); `to > tip` -> ExitCode::IO (66).
    res_eq = run_ckb_cli(["stats", "-C", src_dir, "--from", "5", "--to", "5"])
    assert res_eq.returncode == EXIT_CLI
    res_rev = run_ckb_cli(["stats", "-C", src_dir, "--from", "8", "--to", "3"])
    assert res_rev.returncode == EXIT_CLI
    res_oob = run_ckb_cli(
        ["stats", "-C", src_dir, "--from", "1", "--to", str(tip_num + 50)]
    )
    assert res_oob.returncode == EXIT_IO

    # `replay`: nonexistent `--tmp-target` -> ExitCode::Failure (113); missing flag -> clap (2).
    missing_tmp = tmp_path / "does_not_exist_dir"
    res_bad_tmp = run_ckb_cli(
        [
            "replay",
            "-C",
            src_dir,
            "--tmp-target",
            str(missing_tmp),
            "--profile",
            "1",
            "5",
        ]
    )
    assert res_bad_tmp.returncode == EXIT_FAILURE
    assert "does not exist or not directory" in res_bad_tmp.stderr

    res_no_tmp = run_ckb_cli(["replay", "-C", src_dir, "--profile", "1", "5"])
    assert res_no_tmp.returncode == EXIT_CLAP


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-OUT-09", "INV-CFG-04")
def test_cfg_out_09_migrate_check_and_force_on_initialized_db(
    seeded_source_chain: SeededSourceChain,
    cfg_node_factory: ConfigNodeFactory,
    tmp_path: Path,
) -> None:
    """`ckb migrate --check` returns 64 on up-to-date DB; `--force` returns 0 preserving data."""
    clone_dir = tmp_path / "migrate_clone"
    shutil.copytree(seeded_source_chain.root_dir, clone_dir)
    rpc_port, p2p_port = allocate_port_pair()
    cfg = _load_toml(clone_dir / "ckb.toml")
    cfg["rpc"]["listen_address"] = f"127.0.0.1:{rpc_port}"
    cfg["network"]["listen_addresses"] = [f"/ip4/127.0.0.1/tcp/{p2p_port}"]
    (clone_dir / "ckb.toml").write_text(toml.dumps(cfg), encoding="utf-8")

    # On an up-to-date DB, `migrate --check` MUST return ExitCode::Cli (64).
    res_check = run_ckb_cli(["migrate", "-C", str(clone_dir), "--check"])
    assert res_check.returncode == EXIT_CLI, (
        f"Expected ExitCode::Cli ({EXIT_CLI}) when no migration needed, "
        f"got {res_check.returncode}: {res_check.combined}"
    )

    # `migrate --force` is an idempotent no-op returning 0 without mutating chain data.
    res_force = run_ckb_cli(["migrate", "-C", str(clone_dir), "--force"])
    assert res_force.returncode == 0, f"migrate --force failed: {res_force.combined}"

    node = cfg_node_factory.register(
        ManagedConfigNode(root_dir=clone_dir, rpc_port=rpc_port, p2p_port=p2p_port)
    )
    assert node.start() == seeded_source_chain.snapshot.tip_number
    post_snap = capture_chain_snapshot(
        node.client,
        seeded_source_chain.tracked_tx_hashes,
        seeded_source_chain.tracked_outpoints,
    )
    assert_chain_snapshots_equal(
        seeded_source_chain.snapshot, post_snap, label="post-migrate"
    )
    assert node.stop_graceful() == 0


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-IN-09", "INV-CFG-04")
def test_cfg_in_09_run_assume_valid_target_valid_and_invalid_cli(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """`ckb run --assume-valid-target` rejects malformed hex (exit 2) and reflects valid H256."""
    node = cfg_node_factory.init_node(name="assume_valid")

    # Malformed hash fails clap argument parsing immediately with exit 2.
    res_bad = run_ckb_cli(
        ["run", "-C", str(node.root_dir), "--assume-valid-target", "0x1234notvalid"]
    )
    assert res_bad.returncode == EXIT_CLAP

    # Explicit zero hash disables assume-valid and reflects in `sync_state()`.
    node.start(extra_args=("--assume-valid-target", ZERO_H256))
    state_zero = node.client.call("sync_state", [], verbose=False)
    assert state_zero["assume_valid_target"] == ZERO_H256
    assert state_zero["assume_valid_target_reached"] is True
    node.mine_blocks(2)
    target_block_hash = node.client.call("get_block_hash", ["0x2"], verbose=False)
    assert node.stop_graceful() == 0

    # Specific 32-byte block hash reflects verbatim in `sync_state().assume_valid_target`.
    node.start(extra_args=("--assume-valid-target", target_block_hash))
    state_target = node.client.call("sync_state", [], verbose=False)
    assert state_target["assume_valid_target"] == target_block_hash
    assert node.stop_graceful() == 0


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-ST-02", "INV-CFG-06")
def test_cfg_st_02_graceful_sigterm_preserves_chain_and_pending_tx_pool(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """`SIGTERM` exits cleanly (0) and preserves both canonical chain and pending tx_pool."""
    node = cfg_node_factory.init_node(name="sigterm_recovery")
    node.start()
    ctx = discover_dev_context(node.client)

    committed_tx, rcpt1, chg1 = send_and_optionally_commit_transfer(
        node, ctx.account1_cell, amount_ckb=200, commit=True
    )
    pending_tx, rcpt2, _ = send_and_optionally_commit_transfer(
        node, chg1, amount_ckb=120, commit=False
    )
    wait_until(
        lambda: pending_tx
        in node.client.call("get_raw_tx_pool", [], verbose=False)["pending"],
        timeout=10.0,
        desc="pending_tx present before SIGTERM",
    )

    tracked_outpoints = [
        (ctx.account1_cell.tx_hash, hex(ctx.account1_cell.index)),
        (rcpt1.tx_hash, hex(rcpt1.index)),
        (chg1.tx_hash, hex(chg1.index)),
    ]
    before_snap = capture_chain_snapshot(node.client, [committed_tx], tracked_outpoints)

    # Graceful SIGTERM MUST exit 0 and write `data/tx_pool/persisted_data*` (`.v1`).
    assert node.stop_graceful() == 0
    persisted_files = list((node.root_dir / "data" / "tx_pool").glob("persisted_data*"))
    assert persisted_files and any(
        item.stat().st_size > 0 for item in persisted_files
    ), f"Expected non-empty persisted tx_pool file under data/tx_pool: {persisted_files}"

    # Restart in-place: chain snapshot AND pending tx must be 100% restored.
    assert node.start() == before_snap.tip_number
    after_snap = capture_chain_snapshot(node.client, [committed_tx], tracked_outpoints)
    assert_chain_snapshots_equal(before_snap, after_snap, label="SIGTERM restart")

    wait_until(
        lambda: pending_tx
        in node.client.call("get_raw_tx_pool", [], verbose=False)["pending"],
        timeout=10.0,
        desc="pending_tx restored after SIGTERM restart",
    )
    mine_tx_to_state(node.client, pending_tx, "committed")
    live_rcpt2 = node.client.call(
        "get_live_cell",
        [{"tx_hash": rcpt2.tx_hash, "index": hex(rcpt2.index)}, True],
        verbose=False,
    )
    assert live_rcpt2["status"] == "live"
    assert node.stop_graceful() == 0


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-ST-03", "INV-CFG-06")
def test_cfg_st_03_hard_sigkill_crash_recovery_and_continued_mining(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """`SIGKILL` during active mining recovers RocksDB cleanly with zero chain rollback."""
    node = cfg_node_factory.init_node(name="sigkill_recovery")
    node.start()
    ctx = discover_dev_context(node.client)

    tx1, rcpt1, chg1 = send_and_optionally_commit_transfer(
        node, ctx.account1_cell, amount_ckb=200, commit=True
    )
    node.mine_blocks(4)
    tracked_outpoints = [
        (ctx.account1_cell.tx_hash, hex(ctx.account1_cell.index)),
        (rcpt1.tx_hash, hex(rcpt1.index)),
        (chg1.tx_hash, hex(chg1.index)),
    ]
    before_kill = capture_chain_snapshot(node.client, [tx1], tracked_outpoints)

    # Hard kill (-9) without graceful shutdown or manual LOCK removal.
    kill_rc = node.kill_hard()
    assert kill_rc == -9, f"Expected SIGKILL exit code -9, got {kill_rc}"

    # In-place restart must self-heal RocksDB with zero rollback/corruption.
    recovered_tip = node.start()
    assert recovered_tip == before_kill.tip_number
    after_kill = capture_chain_snapshot(node.client, [tx1], tracked_outpoints)
    assert_chain_snapshots_equal(before_kill, after_kill, label="SIGKILL recovery")

    # Node must continue mining new blocks and confirming new transactions cleanly.
    tx2, rcpt2, _ = send_and_optionally_commit_transfer(
        node, chg1, amount_ckb=100, commit=True
    )
    assert (
        int(node.client.call("get_tip_block_number", [], verbose=False), 16)
        > recovered_tip
    )
    tx2_status = node.client.call("get_transaction", [tx2], verbose=False)["tx_status"][
        "status"
    ]
    assert tx2_status == "committed"
    rcpt2_cell = node.client.call(
        "get_live_cell",
        [{"tx_hash": rcpt2.tx_hash, "index": hex(rcpt2.index)}, True],
        verbose=False,
    )
    assert rcpt2_cell["status"] == "live"
    assert node.stop_graceful() == 0


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-ST-04", "INV-CFG-06")
def test_cfg_st_04_reset_data_granular_flag_isolation_matrix(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """`ckb reset-data --force` deletes ONLY the requested subdir/file and preserves others."""
    node = cfg_node_factory.init_node(name="reset_data_base")
    node.start(extra_args=("--indexer",))
    node.mine_blocks(3)
    # Wait for indexer store and peer store / secret_key / logs to materialize on disk.
    wait_until(
        lambda: (node.root_dir / "data" / "indexer" / "store" / "CURRENT").is_file()
        and (node.root_dir / "data" / "network" / "secret_key").is_file()
        and (node.root_dir / "data" / "logs" / "run.log").is_file(),
        timeout=15.0,
        desc="all data subdirs populated",
    )
    assert node.stop_graceful() == 0

    data_dir = node.root_dir / "data"
    # Seed sentinel files in `network/peer_store` and `tx_pool` to prove preservation.
    peer_store_dir = data_dir / "network" / "peer_store"
    peer_store_dir.mkdir(parents=True, exist_ok=True)
    (peer_store_dir / "sentinel.dat").write_text("peer_store_marker", encoding="utf-8")
    tx_pool_sentinel = data_dir / "tx_pool" / "sentinel.dat"
    tx_pool_sentinel.write_text("tx_pool_marker", encoding="utf-8")

    # Verify each granular flag on an isolated copy of `node.root_dir`.
    # Note: CKB 0.210.0 has no `--tx-pool` flag; `--all` deletes `data/tx_pool`, while
    # every granular flag must preserve `data/tx_pool` untouched.
    cases: List[Tuple[str, Path, List[Path]]] = [
        (
            "--database",
            Path("data/db"),
            [
                Path("data/network/secret_key"),
                Path("data/network/peer_store/sentinel.dat"),
                Path("data/indexer/store/CURRENT"),
                Path("data/logs/run.log"),
                Path("data/tx_pool/sentinel.dat"),
            ],
        ),
        (
            "--indexer",
            Path("data/indexer/store"),
            [
                Path("data/db/CURRENT"),
                Path("data/network/secret_key"),
                Path("data/logs/run.log"),
                Path("data/tx_pool/sentinel.dat"),
            ],
        ),
        (
            "--network-peer-store",
            Path("data/network/peer_store"),
            [
                Path("data/db/CURRENT"),
                Path("data/network/secret_key"),
                Path("data/indexer/store/CURRENT"),
                Path("data/logs/run.log"),
                Path("data/tx_pool/sentinel.dat"),
            ],
        ),
        (
            "--network-secret-key",
            Path("data/network/secret_key"),
            [
                Path("data/db/CURRENT"),
                Path("data/network/peer_store/sentinel.dat"),
                Path("data/indexer/store/CURRENT"),
                Path("data/logs/run.log"),
                Path("data/tx_pool/sentinel.dat"),
            ],
        ),
        (
            "--network",
            Path("data/network"),
            [
                Path("data/db/CURRENT"),
                Path("data/indexer/store/CURRENT"),
                Path("data/logs/run.log"),
                Path("data/tx_pool/sentinel.dat"),
            ],
        ),
        (
            "--logs",
            Path("data/logs"),
            [
                Path("data/db/CURRENT"),
                Path("data/network/secret_key"),
                Path("data/indexer/store/CURRENT"),
                Path("data/tx_pool/sentinel.dat"),
            ],
        ),
        (
            "--all",
            Path("data"),
            [Path("ckb.toml"), Path("specs/dev.toml")],
        ),
    ]

    for flag, deleted_rel, preserved_rels in cases:
        clone = (
            node.root_dir.parent / f"reset_clone_{flag.lstrip('-').replace('-', '_')}"
        )
        shutil.copytree(node.root_dir, clone)
        res = run_ckb_cli(["reset-data", "-C", str(clone), "--force", flag])
        assert res.returncode == 0, f"reset-data {flag} failed: {res.combined}"
        assert not (
            clone / deleted_rel
        ).exists(), f"reset-data {flag} failed to delete {deleted_rel}"
        for keep_rel in preserved_rels:
            assert (
                clone / keep_rel
            ).exists(), f"reset-data {flag} unexpectedly deleted {keep_rel}"


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-CFG-06")
@pytest.mark.atomic_ids("CFG-ST-05", "CFG-ST-06", "CFG-ST-07", "INV-CFG-07")
def test_cfg_st_05_06_07_non_genesis_spec_drift_gate_skip_and_overwrite(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify non-genesis spec drift: default rejects (`FIND-CFG-06`), `--skip-spec-check`
    allows temporarily without persisting, and `--overwrite-spec` persists (`FIND-CFG-03`).
    """
    node = cfg_node_factory.init_node(name="spec_drift")
    node.start()
    node.mine_blocks(3)
    expected_tip_hash = node.client.call("get_block_hash", ["0x3"], verbose=False)
    assert node.stop_graceful() == 0

    # Mutate a non-genesis consensus parameter (`max_block_bytes`) so `spec_hash` changes
    # while genesis hash remains identical.
    orig_spec = node.dev_spec_toml.read_text(encoding="utf-8")
    mutated_spec = orig_spec.replace(
        "[params]\n", "[params]\nmax_block_bytes = 600000\n", 1
    )
    assert mutated_spec != orig_spec
    node.dev_spec_toml.write_text(mutated_spec, encoding="utf-8")

    # 1. `CFG-ST-05`: Plain `ckb run` refuses startup with `chain_spec_hash mismatch`
    #    (locks `FIND-CFG-06`: prints mismatch & blocks on tokio task exit until reaped).
    probe_default = node.probe_startup_failure(
        expected_markers=("chain_spec_hash mismatch",),
        timeout=8.0,
    )
    assert not probe_default.rpc_reachable, "Node must refuse startup on spec drift!"
    assert "chain_spec_hash mismatch" in probe_default.output
    assert probe_default.hung_on_tokio_exit or probe_default.returncode == EXIT_CONFIG

    # 2. `CFG-ST-06`: `--skip-spec-check` boots cleanly preserving tip, WITHOUT overwriting DB.
    assert node.start(extra_args=("--skip-spec-check",)) == 3
    assert (
        node.client.call("get_block_hash", ["0x3"], verbose=False) == expected_tip_hash
    )
    assert node.stop_graceful() == 0

    # Dropping `--skip-spec-check` must STILL trigger `chain_spec_hash mismatch`.
    probe_still_mismatch = node.probe_startup_failure(
        expected_markers=("chain_spec_hash mismatch",),
        timeout=8.0,
    )
    assert not probe_still_mismatch.rpc_reachable
    assert "chain_spec_hash mismatch" in probe_still_mismatch.output

    # 3. `CFG-ST-07`: `--overwrite-spec` boots cleanly, persists new spec hash, and
    #    subsequent plain `ckb run` succeeds without any CLI flags.
    #    (Note `FIND-CFG-03`: `launcher.build_shared()` runs before `ckb_logger_service::init()`
    #    in `run.rs:260-261`, so `Overwrite chain spec hash from ... to true` is dropped.)
    assert node.start(extra_args=("--overwrite-spec",)) == 3
    assert (
        node.client.call("get_block_hash", ["0x3"], verbose=False) == expected_tip_hash
    )
    assert node.stop_graceful() == 0

    # Plain `ckb run` without flags now succeeds and preserves full chain state.
    assert node.start() == 3
    assert (
        node.client.call("get_block_hash", ["0x3"], verbose=False) == expected_tip_hash
    )
    assert node.stop_graceful() == 0


@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-CFG-06")
@pytest.mark.atomic_ids("CFG-ST-08", "INV-CFG-07")
def test_cfg_st_08_genesis_mismatch_rejected_even_with_skip_or_overwrite(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Changing genesis parameters is rejected even with `--skip-spec-check`/`--overwrite-spec`."""
    node = cfg_node_factory.init_node(
        name="genesis_drift",
        options=InitNodeOptions(genesis_message="original-genesis-msg"),
    )
    node.start()
    node.mine_blocks(2)
    assert node.stop_graceful() == 0

    # Mutate genesis cell message -> changes genesis block hash!
    spec_data = _load_toml(node.dev_spec_toml)
    spec_data["genesis"]["genesis_cell"]["message"] = "mutated-genesis-msg-incompatible"
    node.dev_spec_toml.write_text(toml.dumps(spec_data), encoding="utf-8")

    for flag in ("--skip-spec-check", "--overwrite-spec"):
        probe = node.probe_startup_failure(
            extra_args=(flag,),
            expected_markers=("GenesisMismatch",),
            timeout=8.0,
        )
        assert (
            not probe.rpc_reachable
        ), f"Genesis mismatch must never start with {flag}!"
        assert (
            "GenesisMismatch" in probe.output
        ), f"Expected GenesisMismatch with {flag}, got:\n{probe.output}"


# ---------------------------------------------------------------------------
# L2 Full: Multi-threaded import parity, 2-round SIGKILL, v200 <-> v210 compat
# ---------------------------------------------------------------------------


@pytest.mark.domain_config
@pytest.mark.l2_full
@pytest.mark.atomic_ids("CFG-SC-03", "INV-CFG-05")
def test_cfg_sc_03_multithreaded_export_import_full_utxo_reconciliation(
    seeded_source_chain: SeededSourceChain, cfg_node_factory: ConfigNodeFactory
) -> None:
    """Multi-threaded `ckb import --num-threads 2` reconciles all >=12 blocks & UTXOs."""
    target = cfg_node_factory.init_node(
        name="import_mt",
        options=InitNodeOptions(import_spec=seeded_source_chain.spec_path),
    )
    res = run_ckb_cli(
        [
            "import",
            "-C",
            str(target.root_dir),
            "--num-threads",
            "2",
            str(seeded_source_chain.full_export_jsonl),
        ]
    )
    assert res.returncode == 0, f"import --num-threads 2 failed: {res.combined}"

    assert target.start() == seeded_source_chain.snapshot.tip_number
    target_snap = capture_chain_snapshot(
        target.client,
        seeded_source_chain.tracked_tx_hashes,
        seeded_source_chain.tracked_outpoints,
    )
    assert_chain_snapshots_equal(
        seeded_source_chain.snapshot,
        target_snap,
        label="multithreaded import parity",
    )
    assert target.stop_graceful() == 0


@pytest.mark.domain_config
@pytest.mark.l2_full
@pytest.mark.atomic_ids("CFG-SC-04", "INV-CFG-06")
def test_cfg_sc_04_repeated_sigkill_crash_recovery_stability(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Two consecutive `SIGKILL` crashes during active writes self-heal without rollback."""
    node = cfg_node_factory.init_node(name="sigkill_2rounds")
    node.start()
    ctx = discover_dev_context(node.client)

    # Round 1: commit tx1 + mine -> SIGKILL -> restart & reconcile
    tx1, rcpt1, chg1 = send_and_optionally_commit_transfer(
        node, ctx.account1_cell, amount_ckb=200, commit=True
    )
    node.mine_blocks(3)
    outpoints_r1 = [
        (ctx.account1_cell.tx_hash, hex(ctx.account1_cell.index)),
        (rcpt1.tx_hash, hex(rcpt1.index)),
        (chg1.tx_hash, hex(chg1.index)),
    ]
    snap_r1 = capture_chain_snapshot(node.client, [tx1], outpoints_r1)
    assert node.kill_hard() == -9

    assert node.start() == snap_r1.tip_number
    assert_chain_snapshots_equal(
        snap_r1,
        capture_chain_snapshot(node.client, [tx1], outpoints_r1),
        label="SIGKILL round 1",
    )

    # Round 2: commit tx2 + mine -> SIGKILL -> restart & reconcile
    tx2, rcpt2, chg2 = send_and_optionally_commit_transfer(
        node, chg1, amount_ckb=120, commit=True
    )
    node.mine_blocks(3)
    outpoints_r2 = outpoints_r1 + [
        (rcpt2.tx_hash, hex(rcpt2.index)),
        (chg2.tx_hash, hex(chg2.index)),
    ]
    snap_r2 = capture_chain_snapshot(node.client, [tx1, tx2], outpoints_r2)
    assert node.kill_hard() == -9

    assert node.start() == snap_r2.tip_number
    assert_chain_snapshots_equal(
        snap_r2,
        capture_chain_snapshot(node.client, [tx1, tx2], outpoints_r2),
        label="SIGKILL round 2",
    )
    assert node.stop_graceful() == 0


@pytest.mark.domain_config
@pytest.mark.l2_full
@pytest.mark.atomic_ids("CFG-ST-09", "INV-CFG-07")
def test_cfg_st_09_cross_version_v200_and_v210_templates_bidirectional_sync(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """`v200/ckb.toml.j2` and `v210/ckb.toml.j2` both boot cleanly and sync bidirectionally."""
    node_v200 = cfg_node_factory.create_from_template("v200", name="compat_v200")
    node_v210 = cfg_node_factory.create_from_template("v210", name="compat_v210")

    node_v200.start()
    node_v210.start()

    # Mine 2 blocks + real transfer on v200 (exits IBD cleanly before P2P dial).
    ctx = discover_dev_context(node_v200.client)
    tx1, rcpt1, chg1 = send_and_optionally_commit_transfer(
        node_v200, ctx.account1_cell, amount_ckb=180, commit=True
    )
    node_v200.mine_blocks(2)
    outpoints = [
        (ctx.account1_cell.tx_hash, hex(ctx.account1_cell.index)),
        (rcpt1.tx_hash, hex(rcpt1.index)),
        (chg1.tx_hash, hex(chg1.index)),
    ]
    snap_a = capture_chain_snapshot(node_v200.client, [tx1], outpoints)

    # Connect v210 -> v200 and verify 100% state parity.
    _connect_and_sync_pair(node_v210, node_v200, snap_a.tip_number, snap_a.tip_hash)
    wait_tx_pool_synced(node_v210.client)
    snap_b = capture_chain_snapshot(node_v210.client, [tx1], outpoints)
    assert_chain_snapshots_equal(snap_a, snap_b, label="v200 -> v210 sync")

    # Mine 2 blocks on v210 and verify v200 syncs back to identical tip & hash.
    node_v210.mine_blocks(2)
    new_tip = int(node_v210.client.call("get_tip_block_number", [], verbose=False), 16)
    new_hash = node_v210.client.call("get_block_hash", [hex(new_tip)], verbose=False)
    wait_until(
        lambda: (
            int(node_v200.client.call("get_tip_block_number", [], verbose=False), 16)
            == new_tip
            and node_v200.client.call("get_block_hash", [hex(new_tip)], verbose=False)
            == new_hash
        ),
        timeout=20.0,
        desc="v200 synced back to v210 tip",
    )
    assert_chain_snapshots_equal(
        capture_chain_snapshot(node_v210.client, [tx1], outpoints),
        capture_chain_snapshot(node_v200.client, [tx1], outpoints),
        label="v210 -> v200 reverse sync",
    )
    assert node_v210.stop_graceful() == 0
    assert node_v200.stop_graceful() == 0
