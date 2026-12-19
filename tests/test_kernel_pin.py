import importlib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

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


KERNEL_BRANCH = "renovate/mihomo-kernel"
BASE_TAG = "v1.0.0"
NEW_TAG = "v1.1.0"
NEW_DIGEST = "sha256:" + "b" * 64
UPGRADED = CONFIG.replace("v1.0.0", NEW_TAG).replace("sha256:" + "a" * 64, NEW_DIGEST)
OLD_TIME = "2026-01-01T00:00:00Z"
NEW_TIME = "2026-02-01T00:00:00Z"


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, timeout=30).stdout


@pytest.fixture
def pr_repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    (root / "config.yaml").write_text(CONFIG, encoding="utf-8")
    _git(root, "add", "config.yaml")
    _git(root, "commit", "-qm", "base")
    base = _git(root, "rev-parse", "HEAD").decode().strip()

    def commit(files, message="update"):
        for rel, content in files.items():
            if content is None:
                _git(root, "rm", "-q", "--", rel)
                continue
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                path.write_bytes(content)
            else:
                path.write_text(content, encoding="utf-8")
            _git(root, "add", "--", rel)
        _git(root, "commit", "-qm", message)
        return _git(root, "rev-parse", "HEAD").decode().strip()

    return SimpleNamespace(root=root, base=base, commit=commit)


def kernel_asset(tag, digest=NEW_DIGEST):
    name = f"mihomo-linux-amd64-{tag}.gz"
    return {"name": name, "browser_download_url": f"https://example.com/{name}", "digest": digest}


class FakeReleaseApi:
    """替身按 pinned 参数区分 latest/基线查询；未预期的 tag 查询直接判为契约破坏。"""

    def __init__(
        self,
        *,
        latest_tag=NEW_TAG,
        digest=NEW_DIGEST,
        draft=False,
        prerelease=False,
        assets=None,
        latest_time=NEW_TIME,
        base_time=OLD_TIME,
    ):
        self.calls = []
        self.latest = {
            "tag_name": latest_tag,
            "draft": draft,
            "prerelease": prerelease,
            "published_at": latest_time,
            "assets": assets if assets is not None else [kernel_asset(latest_tag, digest)],
        }
        self.base_time = base_time

    def fetch(self, max_retries=3, pinned=None, repo_api=None):
        assert repo_api == "https://api.github.com/repos/MetaCubeX/mihomo/releases/latest"
        self.calls.append(pinned)
        if not pinned:
            return self.latest
        if pinned == BASE_TAG:
            return {"tag_name": BASE_TAG, "published_at": self.base_time, "assets": []}
        raise AssertionError(f"未预期的 Release 查询: {pinned!r}")


def run_verify(monkeypatch, repo, head, *, base=None, branch=KERNEL_BRANCH, api="forbidden"):
    import convert_mrs

    monkeypatch.chdir(repo.root)
    if api == "forbidden":
        def no_network(*args, **kwargs):
            raise AssertionError("该场景不允许触发任何网络查询")
        fetch = no_network
    else:
        fetch = api.fetch
    monkeypatch.setattr(convert_mrs, "_fetch_latest_release_info", fetch)
    return kernel_pin().main([
        "--verify-pr",
        "--base-sha", base or repo.base,
        "--head-sha", head,
        "--head-branch", branch,
    ])


def output_file(repo, monkeypatch):
    output = repo.root.parent / "github-output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    return output


def verify_failure(monkeypatch, capsys, repo, head, *, match, base=None, branch=KERNEL_BRANCH, api="forbidden"):
    output = output_file(repo, monkeypatch)
    with pytest.raises(SystemExit) as exc:
        run_verify(monkeypatch, repo, head, base=base, branch=branch, api=api)
    assert exc.value.code == 1
    assert not output.exists()
    out = capsys.readouterr().out
    assert "::error::" in out
    assert match in out
    return out


def test_verify_pr_accepts_kernel_upgrade_and_outputs_changed_true(pr_repo, monkeypatch, tmp_path):
    api = FakeReleaseApi()
    head = pr_repo.commit({"config.yaml": UPGRADED})
    output = output_file(pr_repo, monkeypatch)

    run_verify(monkeypatch, pr_repo, head, api=api)

    assert output.read_text(encoding="utf-8").splitlines() == ["kernel_changed=true"]
    assert api.calls == ["", "v1.0.0"]
    assert _git(pr_repo.root, "status", "--porcelain") == b""
    assert _git(pr_repo.root, "rev-parse", "HEAD").decode().strip() == head


@pytest.mark.parametrize("branch", ["renovate/python-dependencies", "renovate/mihomo-kernelx"])
def test_verify_pr_ignores_ordinary_dependency_pr_without_network(pr_repo, monkeypatch, branch):
    head = pr_repo.commit({"uv.lock": "lock\n"})
    output = output_file(pr_repo, monkeypatch)

    run_verify(monkeypatch, pr_repo, head, branch=branch)

    assert output.read_text(encoding="utf-8").splitlines() == ["kernel_changed=false"]


def test_verify_pr_passes_without_github_output(pr_repo, monkeypatch, capsys):
    head = pr_repo.commit({"uv.lock": "lock\n"})
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    run_verify(monkeypatch, pr_repo, head, branch="renovate/python-dependencies")

    out = capsys.readouterr().out
    assert "kernel_changed=false" in out
    assert "::error::" not in out
    assert not (pr_repo.root.parent / "github-output.txt").exists()


def test_verify_pr_rejects_comment_only_config_change(pr_repo, monkeypatch, capsys):
    head = pr_repo.commit({"config.yaml": CONFIG + "# comment\n"})
    verify_failure(
        monkeypatch, capsys, pr_repo, head, branch="renovate/python-dependencies", match="文本变化",
    )


@pytest.mark.parametrize("branch", [KERNEL_BRANCH, KERNEL_BRANCH + "-2"])
def test_kernel_branch_without_config_change_is_rejected(pr_repo, monkeypatch, capsys, branch):
    head = pr_repo.commit({"uv.lock": "lock\n"})
    verify_failure(monkeypatch, capsys, pr_repo, head, branch=branch, match="必须修改 config.yaml")


def test_verify_pr_rejects_rename_source_and_target(pr_repo, monkeypatch, capsys):
    head = pr_repo.commit({"config.yaml": None, "renamed.yaml": UPGRADED})
    out = verify_failure(monkeypatch, capsys, pr_repo, head, match="只允许修改 config.yaml")
    assert "renamed.yaml" in out
    assert "config.yaml" in out


@pytest.mark.parametrize(
    ("case", "text"),
    [
        ("repo_api", UPGRADED.replace("MetaCubeX/mihomo", "evil/mihomo")),
        ("cache_path", UPGRADED.replace(".cache/mihomo-kernel", ".cache/other")),
        ("network_field", UPGRADED.replace("timeout_seconds: 15", "timeout_seconds: 20")),
        ("added_field", UPGRADED.replace("mihomo:\n", "mihomo:\n  extra: true\n")),
        (
            "removed_field",
            UPGRADED.replace("  repo_api: https://api.github.com/repos/MetaCubeX/mihomo/releases/latest\n", ""),
        ),
    ],
)
def test_verify_pr_rejects_changes_beyond_two_pin_fields(pr_repo, monkeypatch, capsys, case, text):
    head = pr_repo.commit({"config.yaml": text})
    verify_failure(monkeypatch, capsys, pr_repo, head, match="文本变化")


@pytest.mark.parametrize(
    ("case", "text", "match"),
    [
        ("digest_only_same_tag", UPGRADED.replace(NEW_TAG, "v1.0.0"), "严格递增"),
        ("version_rollback", UPGRADED.replace(NEW_TAG, "v0.9.9"), "严格递增"),
        ("malformed_version", UPGRADED.replace(NEW_TAG, "v1.1"), "pinned_version 必须为"),
        ("uppercase_digest", UPGRADED.replace(NEW_DIGEST, "sha256:" + "B" * 64), "sha256:"),
    ],
)
def test_verify_pr_rejects_non_increasing_or_invalid_pin(pr_repo, monkeypatch, capsys, case, text, match):
    head = pr_repo.commit({"config.yaml": text})
    verify_failure(monkeypatch, capsys, pr_repo, head, match=match)


def test_verify_pr_rejects_out_of_scope_repo_api_even_if_unchanged(pr_repo, monkeypatch, capsys):
    drifted_base = pr_repo.commit({"config.yaml": CONFIG.replace("MetaCubeX/mihomo", "evil/mihomo")})
    head = pr_repo.commit({"config.yaml": UPGRADED.replace("MetaCubeX/mihomo", "evil/mihomo")})
    api = FakeReleaseApi()

    verify_failure(monkeypatch, capsys, pr_repo, head, base=drifted_base, api=api, match="不在自动升级允许范围")

    assert api.calls == []


@pytest.mark.parametrize(
    ("case", "api_kwargs", "match"),
    [
        ("not_latest", {"latest_tag": "v9.9.9"}, "不是实时正式 latest"),
        ("prerelease", {"prerelease": True}, "不是正式发布"),
        ("draft", {"draft": True}, "不是正式发布"),
        ("digest_mismatch", {"digest": "sha256:" + "c" * 64}, "上游唯一 AMD64 资产不一致"),
        ("duplicate_asset", {"assets": [kernel_asset(NEW_TAG), kernel_asset(NEW_TAG)]}, "未找到唯一内核资产"),
        (
            "arm64_only_asset",
            {"assets": [{
                "name": f"mihomo-linux-arm64-{NEW_TAG}.gz",
                "browser_download_url": "https://example.com/arm64.gz",
                "digest": NEW_DIGEST,
            }]},
            "未找到唯一内核资产",
        ),
        ("time_regression", {"latest_time": "2025-12-01T00:00:00Z"}, "发布时间倒退"),
        ("missing_timestamp", {"latest_time": None}, "published_at"),
    ],
)
def test_verify_pr_rejects_invalid_upstream_candidate(pr_repo, monkeypatch, capsys, case, api_kwargs, match):
    head = pr_repo.commit({"config.yaml": UPGRADED})
    api = FakeReleaseApi(**api_kwargs)
    verify_failure(monkeypatch, capsys, pr_repo, head, api=api, match=match)


@pytest.mark.parametrize(
    ("case", "content", "match"),
    [
        ("broken_yaml", "mihomo: [broken\n", "内核钉扎元数据处理失败"),
        ("nul_bytes", b"mihomo:\n  pinned_version: \"v1.1.0\"\n\x00", "NUL"),
    ],
)
def test_verify_pr_fails_on_unparsable_head_config(pr_repo, monkeypatch, capsys, case, content, match):
    head = pr_repo.commit({"config.yaml": content})
    verify_failure(monkeypatch, capsys, pr_repo, head, match=match)


def test_verify_pr_accepts_new_version_with_same_digest(pr_repo, monkeypatch):
    same_digest_upgrade = CONFIG.replace("v1.0.0", NEW_TAG)
    head = pr_repo.commit({"config.yaml": same_digest_upgrade})
    api = FakeReleaseApi(digest="sha256:" + "a" * 64)
    output = output_file(pr_repo, monkeypatch)

    run_verify(monkeypatch, pr_repo, head, api=api)

    assert output.read_text(encoding="utf-8").splitlines() == ["kernel_changed=true"]


def test_verify_pr_rejects_unchanged_pins_on_config_touch(pr_repo, monkeypatch, capsys):
    reordered = CONFIG.replace(
        '  pinned_version: "v1.0.0"\n', "",
    ).replace("mihomo:\n", 'mihomo:\n  pinned_version: "v1.0.0"\n')
    assert reordered != CONFIG
    head = pr_repo.commit({"config.yaml": reordered})
    verify_failure(monkeypatch, capsys, pr_repo, head, branch="renovate/python-dependencies", match="文本变化")


@pytest.mark.parametrize(
    ("case", "text", "match"),
    [
        (
            "duplicate_effective_key",
            UPGRADED.replace("mihomo:\n", f'mihomo:\n  pinned_version: "{NEW_TAG}"\n'),
            "命中 2 次",
        ),
        (
            "commented_decoy_key",
            UPGRADED.replace("behavior:\n", "behavior:\n  # pinned_version: decoy\n"),
            "文本变化",
        ),
        (
            "pin_fields_at_different_levels",
            UPGRADED.replace(
                f'  kernel_asset_digest: "{NEW_DIGEST}"\n', "",
            ).replace("behavior:\n", f'behavior:\n  kernel_asset_digest: "{NEW_DIGEST}"\n'),
            "文本变化",
        ),
        (
            "digest_alias_bypass",
            UPGRADED.replace("mihomo:\n", f'mihomo:\n  fake: &digest "{NEW_DIGEST}"\n').replace(
                f'  kernel_asset_digest: "{NEW_DIGEST}"', "  kernel_asset_digest: *digest",
            ),
            "文本变化",
        ),
    ],
)
def test_verify_pr_rejects_yaml_structure_bypasses(pr_repo, monkeypatch, capsys, case, text, match):
    head = pr_repo.commit({"config.yaml": text})
    verify_failure(monkeypatch, capsys, pr_repo, head, match=match)


def test_verify_pr_rejects_executable_mode_change(pr_repo, monkeypatch, capsys):
    pr_repo.commit({"config.yaml": UPGRADED})
    _git(pr_repo.root, "update-index", "--chmod=+x", "config.yaml")
    _git(pr_repo.root, "commit", "-qm", "mode change")
    head = _git(pr_repo.root, "rev-parse", "HEAD").decode().strip()

    verify_failure(monkeypatch, capsys, pr_repo, head, match="100644")


def test_verify_pr_rejects_symlink_type_change(pr_repo, monkeypatch, capsys):
    (pr_repo.root / "target.yaml").write_text(CONFIG, encoding="utf-8")
    _git(pr_repo.root, "add", "target.yaml")
    _git(pr_repo.root, "commit", "-qm", "link target")
    base = _git(pr_repo.root, "rev-parse", "HEAD").decode().strip()
    (pr_repo.root / "config.yaml").unlink()
    (pr_repo.root / "config.yaml").symlink_to("target.yaml")
    _git(pr_repo.root, "add", "config.yaml")
    _git(pr_repo.root, "commit", "-qm", "symlink")
    head = _git(pr_repo.root, "rev-parse", "HEAD").decode().strip()

    verify_failure(monkeypatch, capsys, pr_repo, head, base=base, match="100644")


def test_verify_pr_ignores_dependency_pr_after_main_kernel_upgrade(pr_repo, monkeypatch):
    _git(pr_repo.root, "switch", "-qc", "renovate/python-dependencies")
    head = pr_repo.commit({"uv.lock": "lock\n"})
    _git(pr_repo.root, "switch", "-q", "main")
    moved_base = pr_repo.commit({"config.yaml": UPGRADED})
    output = output_file(pr_repo, monkeypatch)

    run_verify(monkeypatch, pr_repo, head, base=moved_base, branch="renovate/python-dependencies")

    assert output.read_text(encoding="utf-8").splitlines() == ["kernel_changed=false"]


def test_verify_pr_rejects_swapped_pin_lines(pr_repo, monkeypatch, capsys):
    version_line = next(line for line in UPGRADED.splitlines() if line.strip().startswith("pinned_version:"))
    digest_line = next(line for line in UPGRADED.splitlines() if line.strip().startswith("kernel_asset_digest:"))
    swapped = UPGRADED.replace(
        version_line + "\n" + digest_line, digest_line + "\n" + version_line
    )
    head = pr_repo.commit({"config.yaml": swapped})
    verify_failure(monkeypatch, capsys, pr_repo, head, match="文本变化")


@pytest.mark.parametrize("bad_sha", ["z" * 40, "a" * 39, "A" * 40, None])
def test_verify_pr_rejects_invalid_sha_arguments(monkeypatch, capsys, bad_sha):
    with pytest.raises(SystemExit) as exc:
        kernel_pin().main([
            "--verify-pr", "--base-sha", bad_sha, "--head-sha", "b" * 40, "--head-branch", KERNEL_BRANCH,
        ])
    assert exc.value.code == 1
    assert "40 位小写十六进制" in capsys.readouterr().out


def test_verify_pr_rejects_identical_base_and_head(pr_repo, monkeypatch, capsys):
    verify_failure(monkeypatch, capsys, pr_repo, pr_repo.base, match="提交相同")


def test_verify_pr_fails_when_commit_is_missing(pr_repo, monkeypatch, capsys):
    verify_failure(monkeypatch, capsys, pr_repo, "f" * 40, match="returned non-zero")


def test_verify_pr_cli_uses_caller_checkout_not_script_repo(tmp_path):
    # 真实 CI 从 PR 检出目录以仓库根脚本运行；若入口锚定脚本所在仓库，精确提交会查错仓库。
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.com")
    (root / "config.yaml").write_text(CONFIG, encoding="utf-8")
    _git(root, "add", "config.yaml")
    _git(root, "commit", "-qm", "base")
    base = _git(root, "rev-parse", "HEAD").decode().strip()
    (root / "uv.lock").write_text("lock\n", encoding="utf-8")
    _git(root, "add", "uv.lock")
    _git(root, "commit", "-qm", "dep")
    head = _git(root, "rev-parse", "HEAD").decode().strip()
    output = tmp_path / "github-output.txt"

    result = subprocess.run(
        [
            sys.executable, str(REPO / "scripts" / "kernel_pin.py"), "--verify-pr",
            "--base-sha", base, "--head-sha", head, "--head-branch", "renovate/python-dependencies",
        ],
        cwd=root, capture_output=True, text=True, timeout=30,
        env={**os.environ, "GITHUB_OUTPUT": str(output)},
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert output.read_text(encoding="utf-8").splitlines() == ["kernel_changed=false"]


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
