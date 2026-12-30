# pylint: disable=too-many-lines
"""Phase Final F.1 (`FG-CFG-02`): CLI lifecycle, crash recovery & cross-version compat suite.

Covers all 25 atomic test points assigned to `FG-CFG-02` in
`docs/test-design/domains/config_and_cli.md` and
`docs/test-design/rpc/config_and_cli_lifecycle.md`:
- L0 Smoke (6): `CFG-IN-06`, `CFG-OUT-01`..`CFG-OUT-05`
- L1 Core (16): `CFG-IN-07`..`CFG-IN-10`, `CFG-OUT-06`..`CFG-OUT-09`,
                `CFG-ST-01`..`CFG-ST-08`
- L2 Full  (3): `CFG-SC-03`, `CFG-SC-04`, `CFG-ST-09`

Locks upstream findings `FIND-CFG-01` (`init --import-spec -`), `FIND-CFG-02`
(`stats` divisor), `FIND-CFG-03` (`--overwrite-spec` log), `FIND-CFG-06`
(spec/genesis mismatch tokio exit deadlock), and `FIND-CFG-09` (`import` hang &
mid-file partial commit) with zero bare `time.sleep()` and strict cleanup.
"""

import base64
from contextlib import ExitStack
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, Dict, Iterator, List, Optional, Tuple

import pytest
import toml

from framework.config_asserter import (
    ChainSnapshot,
    ExportExpectation,
    StatsExpectation,
    assert_chain_snapshots_equal,
    assert_export_jsonl_matches_source,
    assert_h256,
    assert_list_hashes_schema,
    assert_replay_profile_output,
    assert_stats_output,
    assert_version_matches_rpc,
    capture_chain_snapshot,
)
from framework.helper.tx_pool_builder import (
    discover_dev_context,
    mine_tx_to_state,
)
from test_cases.config_v2.conftest import (
    DEFAULT_BA_ARGS,
    ConfigNodeFactory,
    InitNodeOptions,
    ManagedConfigNode,
    allocate_port_pair,
    rpc_call,
    run_ckb_cli,
    run_ckb_cli_bounded,
    send_and_optionally_commit_transfer,
    wait_node_tx_pool_synced,
    wait_until,
)

EXIT_CLAP = 2
EXIT_CLI = 64
EXIT_CONFIG = 65
EXIT_IO = 66
EXIT_PANIC = 101
EXIT_FAILURE = 113
ZERO_H256 = "0x" + "0" * 64
BUNDLED_CHAINS = frozenset({"ckb", "ckb_testnet", "ckb_staging", "ckb_dev"})
_SPEC_MISMATCH_RE = re.compile(
    r"chain_spec_hash mismatch:\s*Config\(Byte32\((0x[0-9a-f]{64})\)\),\s*"
    r"storage\(Byte32\((0x[0-9a-f]{64})\)\)"
)
_GENESIS_MISMATCH_RE = re.compile(
    r"GenesisMismatch\(expected:\s*Byte32\((0x[0-9a-f]{64})\),\s*"
    r"actual:\s*Byte32\((0x[0-9a-f]{64})\)\)"
)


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


def _get_spec_and_genesis_hashes(root_dir: Path) -> Tuple[str, str]:
    res = run_ckb_cli(["list-hashes", "-C", str(root_dir), "-f", "json"])
    assert res.returncode == 0, f"list-hashes failed: {res.combined}"
    entry = json.loads(res.stdout)["ckb_dev"]
    return (
        assert_h256(entry["spec_hash"], "spec_hash"),
        assert_h256(entry["genesis"], "genesis"),
    )


def _snapshot_tree(root: Path) -> Dict[str, Tuple[str, Optional[str]]]:
    """Capture `(rel_path -> (kind, digest_or_target))` using `lstat` (distinguishes symlinks)."""
    tree: Dict[str, Tuple[str, Optional[str]]] = {}
    for item in sorted(root.rglob("*")):
        rel = item.relative_to(root).as_posix()
        if rel == "_proc_tmp" or rel.startswith("_proc_tmp/"):
            continue
        if item.is_symlink():
            tree[rel] = ("symlink", os.readlink(item))
        elif item.is_dir():
            tree[rel] = ("dir", None)
        elif item.is_file():
            tree[rel] = ("file", _sha256_file(item))
    return tree


def _connect_and_sync_pair(
    dialer: ManagedConfigNode,
    listener: ManagedConfigNode,
    expected_tip: int,
    expected_hash: str,
) -> None:
    """Connect `dialer` -> `listener` over loopback P2P and wait for tip parity."""
    listener_info = rpc_call(listener.client, "local_node_info")
    listener_id = listener_info["node_id"]
    dial_addr = f"/ip4/127.0.0.1/tcp/{listener.p2p_port}"
    rpc_call(dialer.client, "add_node", [listener_id, dial_addr])

    wait_until(
        lambda: any(
            peer.get("node_id") == listener_id
            for peer in rpc_call(dialer.client, "get_peers", timeout=2.0)
        ),
        timeout=15.0,
        desc="dialer connected to listener",
    )
    wait_until(
        lambda: (
            int(rpc_call(dialer.client, "get_tip_block_number", timeout=2.0), 16)
            == expected_tip
            and rpc_call(
                dialer.client, "get_block_hash", [hex(expected_tip)], timeout=2.0
            )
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

    tip_now = int(rpc_call(node.client, "get_tip_block_number"), 16)
    if tip_now < 12:
        node.mine_blocks(12 - tip_now)

    tracked_txs = tuple(tx_hashes)
    tracked_outpoints = tuple(outpoints)
    snapshot = capture_chain_snapshot(node.client, tracked_txs, tracked_outpoints)
    assert snapshot.tip_number >= 12
    # Spent genesis cell reports `unknown` in CKB 0.210.0 `get_live_cell`; outputs are `live`.
    assert snapshot.live_cells[tracked_outpoints[0]]["status"] == "unknown"
    assert snapshot.live_cells[tracked_outpoints[1]]["status"] == "live"
    assert snapshot.live_cells[tracked_outpoints[-1]]["status"] == "live"

    blocks = {
        height: rpc_call(node.client, "get_block_by_number", [hex(height)])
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


# TEST-MAP: CFG-OUT-01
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
    rpc_version = rpc_call(node.client, "local_node_info")["version"]
    assert_version_matches_rpc(ver_res.stdout, rpc_version)
    assert node.stop_graceful() == 0


# TEST-MAP: CFG-OUT-02
@pytest.mark.domain_config
@pytest.mark.l0_smoke
@pytest.mark.atomic_ids("CFG-OUT-02", "INV-CFG-04")
def test_cfg_out_02_init_list_chains_exact_inventory() -> None:
    """`ckb init --list-chains` outputs the exact 4 built-in chain identifiers on CKB 0.211.0."""
    res = run_ckb_cli(["init", "--list-chains"])
    assert res.returncode == 0, f"--list-chains failed: {res.combined}"
    chains = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    assert chains == ["mainnet", "testnet", "staging", "dev"]


# TEST-MAP: CFG-OUT-03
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


# TEST-MAP: CFG-OUT-04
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
    live_genesis = rpc_call(node.client, "get_block_hash", ["0x0"])
    assert node.stop_graceful() == 0

    json_entry = assert_list_hashes_schema(
        json_payload, "ckb_dev", expected_genesis=live_genesis
    )
    toml_entry = assert_list_hashes_schema(
        toml_payload, "ckb_dev", expected_genesis=live_genesis
    )
    assert json_entry == toml_entry

    # On CKB 0.211.0, bundled mode lists the exact 4 built-in chains identically in JSON and TOML.
    res_b_json = run_ckb_cli(["list-hashes", "--bundled", "-f", "json"])
    res_b_toml = run_ckb_cli(["list-hashes", "--bundled", "-f", "toml"])
    assert (
        res_b_json.returncode == 0
    ), f"list-hashes -b json failed: {res_b_json.combined}"
    assert (
        res_b_toml.returncode == 0
    ), f"list-hashes -b toml failed: {res_b_toml.combined}"

    bundled_json = json.loads(res_b_json.stdout)
    bundled_toml = toml.loads(res_b_toml.stdout)
    assert set(bundled_json.keys()) == BUNDLED_CHAINS
    assert set(bundled_toml.keys()) == BUNDLED_CHAINS
    for chain_key in sorted(BUNDLED_CHAINS):
        assert assert_list_hashes_schema(
            bundled_json, chain_key
        ) == assert_list_hashes_schema(
            bundled_toml, chain_key
        ), f"Bundled JSON vs TOML mismatch for {chain_key}"


def _verify_import_spec_file(
    cfg_node_factory: ConfigNodeFactory, tmp_path: Path, base_spec: Path
) -> None:
    """Import an external spec and independently prove genesis differs from default dev."""
    _, default_dev_genesis = _get_spec_and_genesis_hashes(base_spec.parent.parent)

    custom_message = "imported-external-spec-unique-v1"
    custom_spec_src = tmp_path / "external_custom_dev.toml"
    spec_data = _load_toml(base_spec)
    spec_data["genesis"]["genesis_cell"]["message"] = custom_message
    custom_spec_src.write_text(toml.dumps(spec_data), encoding="utf-8")

    imported_node = cfg_node_factory.init_node(
        name="imported_spec",
        options=InitNodeOptions(import_spec=custom_spec_src),
    )
    # Prove the file was genuinely copied and contains our custom message.
    assert imported_node.dev_spec_toml.read_bytes() == custom_spec_src.read_bytes()
    assert custom_message in imported_node.dev_spec_toml.read_text(encoding="utf-8")

    _, expected_genesis = _get_spec_and_genesis_hashes(imported_node.root_dir)
    assert (
        expected_genesis != default_dev_genesis
    ), "Imported custom spec must produce a genesis hash distinct from default dev"

    imported_node.start()
    live_genesis = rpc_call(imported_node.client, "get_block_hash", ["0x0"])
    assert live_genesis == expected_genesis
    assert live_genesis != default_dev_genesis
    assert imported_node.stop_graceful() == 0


# TEST-MAP: CFG-OUT-05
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
    assert "Config files already exist; use --force to overwrite." in res_reject.stderr
    assert _sha256_file(ckb_toml_path) == original_sha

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


# TEST-MAP: CFG-IN-06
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


# TEST-MAP: CFG-IN-10
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-CFG-01")
@pytest.mark.atomic_ids("CFG-IN-10", "INV-CFG-04")
def test_cfg_in_10_init_import_spec_stdin_base64_bug_sentinel(tmp_path: Path) -> None:
    """Lock `FIND-CFG-01`: `ckb init --import-spec -` calls `encode` instead of `decode`."""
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
    assert (
        "expected an equals, found eof" in res.stderr
    ), f"FIND-CFG-01: expected TOML parse error in stderr, got: {res.stderr}"
    written = (stdin_dir / "specs" / "dev.toml").read_text(encoding="utf-8")
    assert written == base64.b64encode(b64_spec.encode("ascii")).decode("ascii")


# TEST-MAP: CFG-OUT-06
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-OUT-06", "INV-CFG-05")
def test_cfg_out_06_export_full_and_range_jsonl_verification(
    seeded_source_chain: SeededSourceChain, tmp_path: Path
) -> None:
    """Verify full and `--from`/`--to` ranged `ckb export` exact filenames & full blocks."""
    assert_export_jsonl_matches_source(
        seeded_source_chain.full_export_jsonl,
        seeded_source_chain.blocks,
        ExportExpectation(
            chain_name="ckb_dev",
            start_block=0,
            end_block=seeded_source_chain.snapshot.tip_number,
        ),
    )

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
        ExportExpectation(chain_name="ckb_dev", start_block=2, end_block=8),
    )


# TEST-MAP: CFG-ST-01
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


def _assert_target_unchanged_at_genesis(
    target: ManagedConfigNode, expected_genesis: str, label: str
) -> None:
    """Start `target` and verify tip == 0 AND exact pre-import genesis identity."""
    assert target.start() == 0, f"[{label}] polluted blank target DB!"
    live_genesis = rpc_call(target.client, "get_block_hash", ["0x0"])
    assert (
        live_genesis == expected_genesis
    ), f"[{label}] genesis identity drifted: {live_genesis} != {expected_genesis}"
    assert target.stop_graceful() == 0


def _assert_wrong_spec_range_import_rejected(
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
        name="imp_wrong_spec_range",
        options=InitNodeOptions(genesis_message="different-chain-genesis-xyz"),
    )
    _, target_genesis = _get_spec_and_genesis_hashes(wrong_spec_target.root_dir)
    assert target_genesis != seeded_source_chain.snapshot.block_hashes[0]

    source_0_hash = seeded_source_chain.snapshot.block_hashes[0]
    source_1_hash = seeded_source_chain.snapshot.block_hashes[1]
    res_wrong = run_ckb_cli(
        ["import", "-C", str(wrong_spec_target.root_dir), str(range_jsonl)]
    )
    assert res_wrong.returncode == EXIT_FAILURE
    assert (
        f"the first block is 1-Byte32({source_1_hash})" in res_wrong.stderr
        and f"parent (hash: Byte32({source_0_hash}))" in res_wrong.stderr
        and "was not found in the database" in res_wrong.stderr
        and f"0-Byte32({target_genesis})" in res_wrong.stderr
    ), f"Unexpected wrong-spec range import stderr: {res_wrong.stderr}"
    _assert_target_unchanged_at_genesis(
        wrong_spec_target, target_genesis, "wrong_spec_range"
    )


def _export_foreign_block_four(
    cfg_node_factory: ConfigNodeFactory,
    tmp_path: Path,
    source_block_3_hash: str,
) -> str:
    """Mine a 4-block foreign-genesis chain and validate its exported block #4 JSONL."""
    foreign = cfg_node_factory.init_node(
        name="foreign_chain_blk4",
        options=InitNodeOptions(genesis_message="foreign-chain-for-midfile-import"),
    )
    foreign.start()
    foreign.mine_blocks(4)
    foreign_block_3_hash = assert_h256(
        rpc_call(foreign.client, "get_block_hash", ["0x3"]),
        "foreign block #3 hash",
    )
    assert foreign.stop_graceful() == 0

    exp_dir = tmp_path / "foreign_exp"
    exp_res = run_ckb_cli(
        [
            "export",
            "-C",
            str(foreign.root_dir),
            "--target",
            str(exp_dir),
            "--from",
            "4",
            "--to",
            "4",
        ]
    )
    assert exp_res.returncode == 0, f"Foreign export failed: {exp_res.combined}"
    export_file = exp_dir / "ckb_dev-4-4.jsonl"
    assert export_file.is_file(), f"Expected foreign export file {export_file}"
    lines = export_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1, f"Expected exactly 1 exported block line, got {len(lines)}"
    blk = json.loads(lines[0])
    assert isinstance(blk, dict) and isinstance(blk.get("header"), dict)
    assert int(blk["header"]["number"], 16) == 4
    parent_hash = assert_h256(
        blk["header"].get("parent_hash"), "foreign block #4 parent_hash"
    )
    assert parent_hash == foreign_block_3_hash, (
        f"Foreign block #4 parent_hash {parent_hash} != "
        f"foreign block #3 {foreign_block_3_hash}"
    )
    assert (
        parent_hash != source_block_3_hash
    ), "Foreign block #4 parent_hash unexpectedly equals source block #3!"
    return lines[0]


def _assert_partial_commit_sentinel(
    seeded_source_chain: SeededSourceChain,
    cfg_node_factory: ConfigNodeFactory,
    jsonl_file: Path,
    name: str,
    mode: str,
) -> None:
    """Lock exact `FIND-CFG-09` mode (`tail_exit_zero`, `mid_panic_hang`, `mid_verify_hang`)."""
    target = cfg_node_factory.init_node(
        name=name,
        options=InitNodeOptions(import_spec=seeded_source_chain.spec_path),
    )
    seeded_genesis = seeded_source_chain.snapshot.block_hashes[0]
    res = run_ckb_cli_bounded(
        [
            "import",
            "-C",
            str(target.root_dir),
            "--num-threads",
            "1",
            str(jsonl_file),
        ],
        timeout=4.0,
    )
    assert f"Before import, current tip is 0-Byte32({seeded_genesis})" in res.stdout
    if mode == "tail_exit_zero":
        # Tail-line corrupt JSON (5 lines): worker panics yet main falsely exits 0 at tip 3.
        assert not res.timed_out and res.returncode == 0
        assert "parse block from json" in res.stderr, f"[{name}] stderr: {res.stderr}"
        assert "After import, Current tip is 3-" in res.stdout
    elif mode == "mid_panic_hang":
        # True mid-file corrupt JSON (13 lines with suffix): worker panics & process hangs.
        assert res.timed_out and res.returncode == -9
        assert "parse block from json" in res.stderr, f"[{name}] stderr: {res.stderr}"
        assert "After import" not in res.stdout
    elif mode == "mid_verify_hang":
        # True mid-file foreign block #4 (13 lines with suffix): silent hang, reaped -9.
        assert res.timed_out and res.returncode == -9
        assert "After import" not in res.stdout
        combined_out = res.stdout + "\n" + res.stderr
        assert "parse block from json" not in combined_out, (
            f"[{name}] unexpected JSON parse panic in foreign-block sentinel:\n"
            f"{combined_out}"
        )
        assert "panicked at" not in combined_out, (
            f"[{name}] unexpected Rust panic in foreign-block sentinel:\n"
            f"{combined_out}"
        )
    else:
        raise ValueError(f"Unsupported sentinel mode: {mode!r}")

    assert target.start() == 3
    for height in range(4):
        assert (
            rpc_call(target.client, "get_block_hash", [hex(height)])
            == seeded_source_chain.snapshot.block_hashes[height]
        )
    assert target.stop_graceful() == 0


def _assert_import_hang_and_partial_commit_sentinels(
    seeded_source_chain: SeededSourceChain,
    cfg_node_factory: ConfigNodeFactory,
    tmp_path: Path,
) -> None:
    """Lock `FIND-CFG-09` across all 4 distinct hang / partial-commit `import` scenarios."""
    src_lines = seeded_source_chain.full_export_jsonl.read_text(
        encoding="utf-8"
    ).splitlines()
    assert len(src_lines) >= 13

    # Sentinel A (13 lines): full `#0..12` imported into different-genesis target hangs
    # silently (no `After import`), reaped `-9`, leaving target unpolluted at tip 0.
    wrong_full_target = cfg_node_factory.init_node(
        name="imp_wrong_full",
        options=InitNodeOptions(genesis_message="different-genesis-full-hang"),
    )
    _, wrong_genesis = _get_spec_and_genesis_hashes(wrong_full_target.root_dir)
    res_full = run_ckb_cli_bounded(
        [
            "import",
            "-C",
            str(wrong_full_target.root_dir),
            str(seeded_source_chain.full_export_jsonl),
        ],
        timeout=4.0,
    )
    assert res_full.timed_out and res_full.returncode == -9
    assert (
        f"Before import, current tip is 0-Byte32({wrong_genesis})" in res_full.stdout
        and "After import" not in res_full.stdout
    )
    _assert_target_unchanged_at_genesis(
        wrong_full_target, wrong_genesis, "wrong_full_hang"
    )

    # Sentinel B1 (5 lines, tail-line corrupt JSON): worker panics, main exits 0 at tip 3.
    tail_syntax_file = tmp_path / "tail_syntax_corrupt.jsonl"
    tail_syntax_file.write_text(
        "\n".join(src_lines[:4] + ["{corrupt_block_4_json"]) + "\n",
        encoding="utf-8",
    )
    _assert_partial_commit_sentinel(
        seeded_source_chain,
        cfg_node_factory,
        tail_syntax_file,
        "imp_tail_syntax",
        mode="tail_exit_zero",
    )

    # Sentinel B2 (13 lines, true mid-file corrupt JSON preserving `#5..12` suffix):
    # worker panics (`parse block from json`), process hangs until `-9`, commits tip 3.
    mid_syntax_file = tmp_path / "mid_syntax_corrupt_13.jsonl"
    mid_syntax_file.write_text(
        "\n".join(src_lines[:4] + ["{corrupt_block_4_json"] + src_lines[5:]) + "\n",
        encoding="utf-8",
    )
    _assert_partial_commit_sentinel(
        seeded_source_chain,
        cfg_node_factory,
        mid_syntax_file,
        "imp_mid_syntax_13",
        mode="mid_panic_hang",
    )

    # Sentinel C (13 lines, true mid-file foreign block `#4` preserving `#5..12` suffix):
    # hangs without `After import` or parse panic, reaped `-9`, leaving prefix tip 3 committed.
    foreign_blk4_line = _export_foreign_block_four(
        cfg_node_factory,
        tmp_path,
        seeded_source_chain.snapshot.block_hashes[3],
    )
    mid_foreign_file = tmp_path / "mid_foreign_blk4_13.jsonl"
    mid_foreign_file.write_text(
        "\n".join(src_lines[:4] + [foreign_blk4_line] + src_lines[5:]) + "\n",
        encoding="utf-8",
    )
    _assert_partial_commit_sentinel(
        seeded_source_chain,
        cfg_node_factory,
        mid_foreign_file,
        "imp_mid_foreign_13",
        mode="mid_verify_hang",
    )


# TEST-MAP: CFG-IN-08
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-CFG-09")
@pytest.mark.atomic_ids("CFG-IN-08", "INV-CFG-05")
def test_cfg_in_08_import_corrupted_truncated_wrong_spec_and_hang_sentinels(
    seeded_source_chain: SeededSourceChain,
    cfg_node_factory: ConfigNodeFactory,
    tmp_path: Path,
) -> None:
    """Verify fast-fail negative `import` paths AND bounded `FIND-CFG-09` hang sentinels."""
    first_line = seeded_source_chain.full_export_jsonl.read_text(
        encoding="utf-8"
    ).splitlines()[0]
    corrupted_file = tmp_path / "corrupted.jsonl"
    corrupted_file.write_text('{"not_a_block": 1}\n{broken json\n', encoding="utf-8")
    truncated_file = tmp_path / "truncated.jsonl"
    truncated_file.write_text(first_line[:64], encoding="utf-8")
    empty_file = tmp_path / "empty.jsonl"
    empty_file.write_text("", encoding="utf-8")

    # 1. Fast-fail paths: corrupted/truncated first line (exit 101) & empty file (113).
    bad_cases = (
        ("corrupted", corrupted_file, EXIT_PANIC, "parse first block from json"),
        ("truncated", truncated_file, EXIT_PANIC, "parse first block from json"),
        ("empty", empty_file, EXIT_FAILURE, "empty or malformed"),
    )
    for label, bad_path, expected_code, expected_hint in bad_cases:
        target = cfg_node_factory.init_node(
            name=f"imp_bad_{label}",
            options=InitNodeOptions(import_spec=seeded_source_chain.spec_path),
        )
        _, expected_genesis = _get_spec_and_genesis_hashes(target.root_dir)
        res = run_ckb_cli(["import", "-C", str(target.root_dir), str(bad_path)])
        assert (
            res.returncode == expected_code
        ), f"[{label}] expected exit {expected_code}, got {res.returncode}: {res.combined}"
        assert (
            expected_hint in res.stderr.lower()
        ), f"[{label}] expected {expected_hint!r} in stderr, got: {res.stderr}"
        _assert_target_unchanged_at_genesis(target, expected_genesis, label)

    # 2. Wrong-genesis non-genesis range export fails fast (113) with exact parent error.
    _assert_wrong_spec_range_import_rejected(
        seeded_source_chain, cfg_node_factory, tmp_path
    )

    # 3. Real `FIND-CFG-09` hang & mid-file partial-commit sentinels (bounded & reaped).
    _assert_import_hang_and_partial_commit_sentinels(
        seeded_source_chain, cfg_node_factory, tmp_path
    )


# TEST-MAP: CFG-OUT-07
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-CFG-02")
@pytest.mark.atomic_ids("CFG-OUT-07", "INV-CFG-04")
def test_cfg_out_07_stats_output_and_miner_script_parity(
    seeded_source_chain: SeededSourceChain,
) -> None:
    """`ckb stats` reports exact uncle_rate, miner script, message row & `FIND-CFG-02`."""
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


# TEST-MAP: CFG-OUT-08
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-OUT-08", "INV-CFG-04")
def test_cfg_out_08_replay_profile_and_sanity_check(
    seeded_source_chain: SeededSourceChain, tmp_path: Path
) -> None:
    """`ckb replay --profile` and `--sanity-check` replay exact block range & tx count."""
    replay_tmp = tmp_path / "replay_scratch"
    replay_tmp.mkdir()
    assert not list(replay_tmp.iterdir())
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
    assert_replay_profile_output(
        res_prof.stdout,
        expected_from=1,
        expected_to=tip_num,
        expected_txs=len(seeded_source_chain.tracked_tx_hashes),
    )
    assert not list(replay_tmp.iterdir()), "replay --profile left temp files behind"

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
    assert not list(
        replay_tmp.iterdir()
    ), "replay --sanity-check left temp files behind"


# TEST-MAP: CFG-IN-07
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-IN-07", "INV-CFG-04")
def test_cfg_in_07_stats_and_replay_invalid_range_and_args_fail_fast(
    seeded_source_chain: SeededSourceChain, tmp_path: Path
) -> None:
    """Verify exact non-zero exit codes for invalid `stats` ranges & `replay` arguments."""
    src_dir = str(seeded_source_chain.root_dir)
    tip_num = seeded_source_chain.snapshot.tip_number

    res_eq = run_ckb_cli(["stats", "-C", src_dir, "--from", "5", "--to", "5"])
    assert res_eq.returncode == EXIT_CLI
    res_rev = run_ckb_cli(["stats", "-C", src_dir, "--from", "8", "--to", "3"])
    assert res_rev.returncode == EXIT_CLI
    res_oob = run_ckb_cli(
        ["stats", "-C", src_dir, "--from", "1", "--to", str(tip_num + 50)]
    )
    assert res_oob.returncode == EXIT_IO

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


# TEST-MAP: CFG-OUT-09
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

    res_check = run_ckb_cli(["migrate", "-C", str(clone_dir), "--check"])
    assert res_check.returncode == EXIT_CLI, (
        f"Expected ExitCode::Cli ({EXIT_CLI}) when no migration needed, "
        f"got {res_check.returncode}: {res_check.combined}"
    )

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


# TEST-MAP: CFG-IN-09
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-IN-09", "INV-CFG-04")
def test_cfg_in_09_run_assume_valid_target_valid_and_invalid_cli(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """`ckb run --assume-valid-target` rejects malformed hex (exit 2) and reflects valid H256."""
    node = cfg_node_factory.init_node(name="assume_valid")

    res_bad = run_ckb_cli(
        ["run", "-C", str(node.root_dir), "--assume-valid-target", "0x1234notvalid"]
    )
    assert res_bad.returncode == EXIT_CLAP

    node.start(extra_args=("--assume-valid-target", ZERO_H256))
    state_zero = rpc_call(node.client, "sync_state")
    assert state_zero["assume_valid_target"] == ZERO_H256
    assert state_zero["assume_valid_target_reached"] is True
    node.mine_blocks(2)
    target_block_hash = rpc_call(node.client, "get_block_hash", ["0x2"])
    assert node.stop_graceful() == 0

    node.start(extra_args=("--assume-valid-target", target_block_hash))
    state_target = rpc_call(node.client, "sync_state")
    assert state_target["assume_valid_target"] == target_block_hash
    assert node.stop_graceful() == 0


# TEST-MAP: CFG-ST-02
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
        lambda: pending_tx in rpc_call(node.client, "get_raw_tx_pool")["pending"],
        timeout=10.0,
        desc="pending_tx present before SIGTERM",
    )

    tracked_outpoints = [
        (ctx.account1_cell.tx_hash, hex(ctx.account1_cell.index)),
        (rcpt1.tx_hash, hex(rcpt1.index)),
        (chg1.tx_hash, hex(chg1.index)),
    ]
    before_snap = capture_chain_snapshot(node.client, [committed_tx], tracked_outpoints)

    assert node.stop_graceful() == 0
    persisted_files = list((node.root_dir / "data" / "tx_pool").glob("persisted_data*"))
    assert persisted_files and any(
        item.stat().st_size > 0 for item in persisted_files
    ), f"Expected non-empty persisted tx_pool file under data/tx_pool: {persisted_files}"

    assert node.start() == before_snap.tip_number
    after_snap = capture_chain_snapshot(node.client, [committed_tx], tracked_outpoints)
    assert_chain_snapshots_equal(before_snap, after_snap, label="SIGTERM restart")

    wait_until(
        lambda: pending_tx in rpc_call(node.client, "get_raw_tx_pool")["pending"],
        timeout=10.0,
        desc="pending_tx restored after SIGTERM restart",
    )
    mine_tx_to_state(node.client, pending_tx, "committed")
    live_rcpt2 = rpc_call(
        node.client,
        "get_live_cell",
        [{"tx_hash": rcpt2.tx_hash, "index": hex(rcpt2.index)}, True],
    )
    assert live_rcpt2["status"] == "live"
    assert node.stop_graceful() == 0


# TEST-MAP: CFG-ST-03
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

    kill_rc = node.kill_hard()
    assert kill_rc == -9, f"Expected SIGKILL exit code -9, got {kill_rc}"

    recovered_tip = node.start()
    assert recovered_tip == before_kill.tip_number
    after_kill = capture_chain_snapshot(node.client, [tx1], tracked_outpoints)
    assert_chain_snapshots_equal(before_kill, after_kill, label="SIGKILL recovery")

    tx2, rcpt2, _ = send_and_optionally_commit_transfer(
        node, chg1, amount_ckb=100, commit=True
    )
    assert int(rpc_call(node.client, "get_tip_block_number"), 16) > recovered_tip
    tx2_status = rpc_call(node.client, "get_transaction", [tx2])["tx_status"]["status"]
    assert tx2_status == "committed"
    rcpt2_cell = rpc_call(
        node.client,
        "get_live_cell",
        [{"tx_hash": rcpt2.tx_hash, "index": hex(rcpt2.index)}, True],
    )
    assert rcpt2_cell["status"] == "live"
    assert node.stop_graceful() == 0


def _prepare_populated_reset_data_node(
    cfg_node_factory: ConfigNodeFactory,
) -> ManagedConfigNode:
    """Populate db, network, tx_pool, indexer/store, indexer/sqlite, and logs on disk."""
    node = cfg_node_factory.init_node(name="reset_data_base")
    node.start(extra_args=("--indexer",))
    node.mine_blocks(3)
    wait_until(
        lambda: (node.root_dir / "data" / "indexer" / "store" / "CURRENT").is_file()
        and (node.root_dir / "data" / "network" / "secret_key").is_file()
        and (node.root_dir / "data" / "logs" / "run.log").is_file(),
        timeout=15.0,
        desc="indexer + network + logs populated",
    )
    assert node.stop_graceful() == 0

    # Briefly start with `--rich-indexer` so `data/indexer/sqlite/sqlite.db` also exists.
    node.start(extra_args=("--rich-indexer",))
    sqlite_db = node.root_dir / "data" / "indexer" / "sqlite" / "sqlite.db"
    wait_until(
        sqlite_db.is_file,
        timeout=15.0,
        desc="rich-indexer sqlite.db populated",
    )
    assert node.stop_graceful() == 0

    peer_store = node.root_dir / "data" / "network" / "peer_store"
    peer_store.mkdir(parents=True, exist_ok=True)
    if not list(peer_store.iterdir()):
        (peer_store / "sentinel.dat").write_text("peer_store_marker", encoding="utf-8")
    return node


# TEST-MAP: CFG-ST-04
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.atomic_ids("CFG-ST-04", "INV-CFG-06")
def test_cfg_st_04_reset_data_full_tree_exact_diff_and_unsupported_tx_pool(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify full-tree exact `(rel_path, kind, sha256)` diff for every `reset-data` flag,
    including `--rich-indexer` isolation and unsupported `--tx-pool` rejection (exit 2).
    """
    node = _prepare_populated_reset_data_node(cfg_node_factory)

    flag_targets: Tuple[Tuple[str, str], ...] = (
        ("--database", "data/db"),
        ("--indexer", "data/indexer/store"),
        ("--rich-indexer", "data/indexer/sqlite"),
        ("--network-peer-store", "data/network/peer_store"),
        ("--network-secret-key", "data/network/secret_key"),
        ("--network", "data/network"),
        ("--logs", "data/logs"),
        ("--all", "data"),
    )
    for flag, target_rel in flag_targets:
        clone = node.root_dir.parent / f"reset_{flag.lstrip('-').replace('-', '_')}"
        shutil.copytree(node.root_dir, clone)
        before_tree = _snapshot_tree(clone)
        assert (
            target_rel in before_tree
        ), f"Precondition missing {target_rel} before {flag}"

        res = run_ckb_cli(["reset-data", "-C", str(clone), "--force", flag])
        assert res.returncode == 0, f"reset-data {flag} failed: {res.combined}"

        expected_tree = {
            rel: meta
            for rel, meta in before_tree.items()
            if rel != target_rel and not rel.startswith(f"{target_rel}/")
        }
        after_tree = _snapshot_tree(clone)
        assert after_tree == expected_tree, (
            f"reset-data {flag} tree diff mismatch!\n"
            f"Unexpectedly deleted: {sorted(set(expected_tree) - set(after_tree))}\n"
            f"Unexpectedly remaining/added: {sorted(set(after_tree) - set(expected_tree))}"
        )

    # Unsupported `--tx-pool` flag MUST fail fast with clap exit 2 and zero tree mutations.
    neg_clone = node.root_dir.parent / "reset_unsupported_tx_pool"
    shutil.copytree(node.root_dir, neg_clone)
    before_neg = _snapshot_tree(neg_clone)
    res_bad = run_ckb_cli(["reset-data", "-C", str(neg_clone), "--force", "--tx-pool"])
    assert res_bad.returncode == EXIT_CLAP
    assert "unexpected argument '--tx-pool'" in res_bad.stderr
    assert _snapshot_tree(neg_clone) == before_neg


def _assert_spec_mismatch_probe(
    node: ManagedConfigNode,
    expected_config_hash: str,
    expected_storage_hash: str,
) -> None:
    probe = node.probe_startup_failure(
        expected_markers=("chain_spec_hash mismatch",),
        timeout=15.0,
    )
    assert not probe.rpc_reachable, "Node must refuse startup on spec drift!"
    assert probe.returncode != 0, "Spec drift must never exit 0!"
    assert probe.hung_on_tokio_exit is True and probe.returncode is None, (
        "Expected FIND-CFG-06 tokio-exit hang sentinel "
        f"(hung_on_tokio_exit=True, returncode=None); got {probe}"
    )
    match = _SPEC_MISMATCH_RE.search(probe.output)
    assert match is not None, f"Missing ordered spec mismatch hashes:\n{probe.output}"
    assert (
        match.group(1) == expected_config_hash
    ), f"Config spec_hash {match.group(1)} != expected {expected_config_hash}"
    assert (
        match.group(2) == expected_storage_hash
    ), f"Storage spec_hash {match.group(2)} != expected {expected_storage_hash}"


# TEST-MAP: CFG-ST-05
# TEST-MAP: CFG-ST-06
# TEST-MAP: CFG-ST-07
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-CFG-06")
@pytest.mark.atomic_ids("CFG-ST-05", "CFG-ST-06", "CFG-ST-07", "INV-CFG-07")
def test_cfg_st_05_06_07_non_genesis_spec_drift_gate_skip_and_overwrite(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Verify non-genesis spec drift: exact ordered mismatch (`FIND-CFG-06`), temporary
    `--skip-spec-check`, and persistent `--overwrite-spec` (`FIND-CFG-03`).
    """
    node = cfg_node_factory.init_node(name="spec_drift")
    old_spec_hash, old_genesis = _get_spec_and_genesis_hashes(node.root_dir)
    node.start()
    node.mine_blocks(3)
    expected_tip_hash = rpc_call(node.client, "get_block_hash", ["0x3"])
    assert node.stop_graceful() == 0

    orig_spec = node.dev_spec_toml.read_text(encoding="utf-8")
    mutated_spec = orig_spec.replace(
        "[params]\n", "[params]\nmax_block_bytes = 600000\n", 1
    )
    assert mutated_spec != orig_spec
    node.dev_spec_toml.write_text(mutated_spec, encoding="utf-8")

    new_spec_hash, new_genesis = _get_spec_and_genesis_hashes(node.root_dir)
    assert new_spec_hash != old_spec_hash
    assert new_genesis == old_genesis

    # 1. `CFG-ST-05`: Default `ckb run` rejects with exact ordered Config vs storage hash.
    _assert_spec_mismatch_probe(node, new_spec_hash, old_spec_hash)

    # 2. `CFG-ST-06`: `--skip-spec-check` boots cleanly preserving tip, WITHOUT overwriting DB.
    assert node.start(extra_args=("--skip-spec-check",)) == 3
    assert rpc_call(node.client, "get_block_hash", ["0x3"]) == expected_tip_hash
    assert node.stop_graceful() == 0

    # Dropping `--skip-spec-check` MUST still reject with exact same ordered mismatch!
    _assert_spec_mismatch_probe(node, new_spec_hash, old_spec_hash)

    # 3. `CFG-ST-07`: `--overwrite-spec` persists new spec hash (`FIND-CFG-03`: log dropped).
    assert node.start(extra_args=("--overwrite-spec",)) == 3
    assert rpc_call(node.client, "get_block_hash", ["0x3"]) == expected_tip_hash
    assert node.stop_graceful() == 0

    # Plain `ckb run` without flags now succeeds cleanly and preserves all blocks.
    assert node.start() == 3
    assert rpc_call(node.client, "get_block_hash", ["0x3"]) == expected_tip_hash
    assert node.stop_graceful() == 0


# TEST-MAP: CFG-ST-08
@pytest.mark.domain_config
@pytest.mark.l1_core
@pytest.mark.known_ckb_bug("FIND-CFG-06")
@pytest.mark.atomic_ids("CFG-ST-08", "INV-CFG-07")
def test_cfg_st_08_genesis_mismatch_rejected_even_with_skip_or_overwrite(
    cfg_node_factory: ConfigNodeFactory,
) -> None:
    """Genesis drift is rejected with exact ordered hashes even with skip/overwrite flags."""
    node = cfg_node_factory.init_node(
        name="genesis_drift",
        options=InitNodeOptions(genesis_message="original-genesis-msg"),
    )
    _, old_genesis = _get_spec_and_genesis_hashes(node.root_dir)
    node.start()
    node.mine_blocks(2)
    assert node.stop_graceful() == 0

    spec_data = _load_toml(node.dev_spec_toml)
    spec_data["genesis"]["genesis_cell"]["message"] = "mutated-genesis-msg-incompatible"
    node.dev_spec_toml.write_text(toml.dumps(spec_data), encoding="utf-8")
    _, new_genesis = _get_spec_and_genesis_hashes(node.root_dir)
    assert new_genesis != old_genesis

    for flag in ("--skip-spec-check", "--overwrite-spec"):
        probe = node.probe_startup_failure(
            extra_args=(flag,),
            expected_markers=("GenesisMismatch",),
            timeout=15.0,
        )
        assert (
            not probe.rpc_reachable
        ), f"Genesis mismatch must never start with {flag}!"
        assert probe.returncode != 0
        assert probe.hung_on_tokio_exit is True and probe.returncode is None, (
            f"Expected FIND-CFG-06 tokio-exit hang sentinel with {flag} "
            f"(hung_on_tokio_exit=True, returncode=None); got {probe}"
        )
        match = _GENESIS_MISMATCH_RE.search(probe.output)
        assert (
            match is not None
        ), f"Missing ordered GenesisMismatch hashes with {flag}:\n{probe.output}"
        assert (
            match.group(1) == new_genesis
        ), f"GenesisMismatch expected={match.group(1)} != configured {new_genesis}"
        assert (
            match.group(2) == old_genesis
        ), f"GenesisMismatch actual={match.group(2)} != stored {old_genesis}"


# ---------------------------------------------------------------------------
# L2 Full: Multi-threaded import parity, 2-round SIGKILL, v200 <-> v210 compat
# ---------------------------------------------------------------------------


# TEST-MAP: CFG-SC-03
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


# TEST-MAP: CFG-SC-04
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


def _assert_reverse_sync_v210_to_v200(
    node_v210: ManagedConfigNode,
    node_v200: ManagedConfigNode,
    old_tip: int,
    old_hash: str,
) -> None:
    """Mine exactly +2 distinct blocks on `v210` and verify `v200` advances identically."""
    mined_hashes = node_v210.mine_blocks(2)
    assert len(mined_hashes) == 2 and all(assert_h256(h, "mined") for h in mined_hashes)

    new_tip = int(rpc_call(node_v210.client, "get_tip_block_number"), 16)
    new_hash = rpc_call(node_v210.client, "get_block_hash", [hex(new_tip)])
    assert new_tip == old_tip + 2, f"Expected tip {old_tip + 2}, got {new_tip}"
    assert new_hash != old_hash

    wait_until(
        lambda: (
            int(rpc_call(node_v200.client, "get_tip_block_number", timeout=2.0), 16)
            == new_tip
            and rpc_call(
                node_v200.client, "get_block_hash", [hex(new_tip)], timeout=2.0
            )
            == new_hash
        ),
        timeout=20.0,
        desc=f"v200 synced back to v210 tip {new_tip}",
    )
    for height in (old_tip + 1, old_tip + 2):
        h_v210 = rpc_call(node_v210.client, "get_block_hash", [hex(height)])
        h_v200 = rpc_call(node_v200.client, "get_block_hash", [hex(height)])
        assert h_v210 == h_v200 and h_v210 != old_hash


# TEST-MAP: CFG-ST-09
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

    # Forward direction: v200 mines blocks + real transfer, v210 syncs identically.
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

    _connect_and_sync_pair(node_v210, node_v200, snap_a.tip_number, snap_a.tip_hash)
    wait_node_tx_pool_synced(node_v210.client)
    assert_chain_snapshots_equal(
        snap_a,
        capture_chain_snapshot(node_v210.client, [tx1], outpoints),
        label="v200 -> v210 sync",
    )

    # Reverse direction: v210 mines exactly +2 distinct blocks; v200 MUST advance +2 identically.
    _assert_reverse_sync_v210_to_v200(
        node_v210, node_v200, snap_a.tip_number, snap_a.tip_hash
    )
    assert_chain_snapshots_equal(
        capture_chain_snapshot(node_v210.client, [tx1], outpoints),
        capture_chain_snapshot(node_v200.client, [tx1], outpoints),
        label="v210 -> v200 reverse sync",
    )
    assert node_v210.stop_graceful() == 0
    assert node_v200.stop_graceful() == 0
