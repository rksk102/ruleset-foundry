import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
CONFIG = """network:
  timeout_seconds: 15
paths:
  rulesets_dir: rulesets
mihomo:
  kernel_cache_path: ".cache/mihomo-kernel"
  repo_api: https://api.github.com/repos/MetaCubeX/mihomo/releases/latest
  pinned_version: "v1.0.0"
  kernel_asset_digest: "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
behavior:
  allow_partial: false
"""


def kernel_pin():
    return importlib.import_module("kernel_pin")



def test_kernel_bump_passes_only_metadata_and_rebuilds_in_clean_jobs():
    workflow = yaml.safe_load((REPO / ".github/workflows/kernel-bump.yml").read_text(encoding="utf-8"))
    prepare = workflow["jobs"]["prepare"]
    assert prepare["outputs"]["tag"] == "${{ steps.metadata.outputs.tag }}"
    assert prepare["outputs"]["kernel_asset_digest"] == "${{ steps.metadata.outputs.kernel_asset_digest }}"

    for job_name in ("prepare", "validate_amd64", "commit"):
        steps = workflow["jobs"][job_name]["steps"]
        uses = [step.get("uses", "") for step in steps]
        assert not any("upload-artifact" in action or "download-artifact" in action for action in uses)

    for job_name in ("validate_amd64", "commit"):
        runs = "\n".join(step.get("run", "") for step in workflow["jobs"][job_name]["steps"])
        assert "kernel_pin.py --apply" in runs


def test_apply_pin_changes_only_two_fields(work_dir):
    path = work_dir / "config.yaml"
    path.write_text(CONFIG, encoding="utf-8")
    tag = "v1.19.34"
    digest = "sha256:" + "1" * 64

    kernel_pin().apply_pin(path, tag, digest)

    before = yaml.safe_load(CONFIG)
    after = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert after["mihomo"]["pinned_version"] == tag
    assert after["mihomo"]["kernel_asset_digest"] == digest
    for section, values in before.items():
        for key, value in values.items():
            if (section, key) not in {
                ("mihomo", "pinned_version"),
                ("mihomo", "kernel_asset_digest"),
            }:
                assert after[section][key] == value


@pytest.mark.parametrize(
    ("tag", "digest"),
    [
        ("bad/tag", "sha256:" + "1" * 64),
        ("v1.19.34", "not-a-sha"),
        ("v1.19.34", "sha256:" + "2" * 63),
    ],
)
def test_apply_pin_rejects_invalid_metadata_before_writing(work_dir, tag, digest):
    path = work_dir / "config.yaml"
    path.write_text(CONFIG, encoding="utf-8")

    with pytest.raises(ValueError):
        kernel_pin().apply_pin(path, tag, digest)

    assert path.read_text(encoding="utf-8") == CONFIG


@pytest.mark.parametrize("caller_config", [None, CONFIG.replace("v1.0.0", "v9.9.9"), "unknown: true\n"])
def test_cli_emit_and_apply_use_repo_config_from_another_directory(work_dir, caller_config):
    root = work_dir / "repo"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    for filename in ("kernel_pin.py", "utils.py", "config_loader.py", "convert_mrs.py", "logger.py", "mrs_format.py"):
        shutil.copyfile(REPO / "scripts" / filename, scripts / filename)
    config = root / "config.yaml"
    config.write_text(CONFIG, encoding="utf-8")
    caller = work_dir / "caller"
    caller.mkdir()
    if caller_config is not None:
        (caller / "config.yaml").write_text(caller_config, encoding="utf-8")
    output = work_dir / "github-output.txt"
    env = dict(os.environ, GITHUB_OUTPUT=str(output))

    def run(*args):
        return subprocess.run(
            [sys.executable, str(scripts / "kernel_pin.py"), *args],
            cwd=caller, env=env, capture_output=True, text=True, timeout=15,
        )

    emitted = run("--emit")
    assert emitted.returncode == 0, emitted.stdout + emitted.stderr
    assert output.read_text(encoding="utf-8").splitlines() == [
        "tag=v1.0.0", f"kernel_asset_digest=sha256:{'a' * 64}",
    ]

    applied = run("--apply", "--tag", "v2.0.0", "--kernel-asset-digest", "sha256:" + "1" * 64)
    assert applied.returncode == 0, applied.stdout + applied.stderr
    expected = yaml.safe_load(CONFIG)
    expected["mihomo"].update(pinned_version="v2.0.0", kernel_asset_digest="sha256:" + "1" * 64)
    assert yaml.safe_load(config.read_text(encoding="utf-8")) == expected
    if caller_config is None:
        assert not (caller / "config.yaml").exists()
    else:
        assert (caller / "config.yaml").read_text(encoding="utf-8") == caller_config

    emitted = run("--emit")
    assert emitted.returncode == 0, emitted.stdout + emitted.stderr
    assert output.read_text(encoding="utf-8").splitlines()[2:] == [
        "tag=v2.0.0", f"kernel_asset_digest=sha256:{'1' * 64}",
    ]


def test_emit_outputs_only_validated_pin_metadata(work_dir, monkeypatch):
    import config_loader

    (work_dir / "config.yaml").write_text(CONFIG, encoding="utf-8")
    output = work_dir / "github-output.txt"
    monkeypatch.chdir(work_dir)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(config_loader, "_CONFIG", None)
    try:
        kernel_pin().main(["--emit"])
    finally:
        monkeypatch.setattr(config_loader, "_CONFIG", None)

    assert output.read_text(encoding="utf-8").splitlines() == [
        "tag=v1.0.0",
        f"kernel_asset_digest=sha256:{'a' * 64}",
    ]
