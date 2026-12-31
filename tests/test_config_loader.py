import os
import subprocess
import sys
from pathlib import Path

import config_loader
import main
import pytest
import utils

SCRIPTS = str(Path(__file__).resolve().parent.parent / "scripts")
BASE = (
    "network:\n"
    "  timeout_seconds: 15\n"
    "  max_retries: 2\n"
    "  max_source_bytes: 67108864\n"
    "paths:\n"
    '  sources_file: "sources.urls"\n'
    "behavior:\n"
    "  allow_partial: false\n"
)


def use_config(work_dir, monkeypatch, content=None):
    monkeypatch.setattr(config_loader, "_CONFIG", None)
    path = work_dir / "config.yaml"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    monkeypatch.setattr(config_loader, "_CONFIG_FILE", path)
    return path


class TestLoadConfig:
    def test_missing_file_uses_defaults(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch)
        cfg = config_loader.load_config()
        assert cfg["network"]["timeout_seconds"] == 15
        assert cfg["network"]["max_concurrency"] == 6
        assert cfg["network"]["max_per_host"] == 2
        assert cfg["network"]["max_retry_after_seconds"] == 60
        assert cfg["paths"]["merged_output_dir"] == "merged-rules"
        assert cfg["paths"]["mrs_output_dir"] == "merged-rules-mrs"
        assert cfg["behavior"]["conflict_policy"] == "warn"
        assert cfg["behavior"]["unrecognized_warn_ratio"] == 0.10
        assert cfg["mihomo"]["kernel_asset_digest"] == ""
        assert cfg["merges"] == []

    def test_result_is_cached(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch)
        assert config_loader.load_config() is config_loader.load_config()

    def test_user_file_overrides_only_given_keys(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch, "behavior:\n  conflict_policy: fail\n")
        cfg = config_loader.load_config()
        assert cfg["behavior"]["conflict_policy"] == "fail"
        assert cfg["behavior"]["release_keep_days"] == 3
        assert cfg["behavior"]["release_change_detection"] is True

    def test_nested_merge_keeps_sibling_defaults(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch, "network:\n  timeout_seconds: 30\n")
        cfg = config_loader.load_config()
        assert cfg["network"]["timeout_seconds"] == 30
        assert cfg["network"]["max_retries"] == 2
        assert cfg["network"]["max_concurrency"] == 6

    def test_empty_file_falls_back_to_defaults(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch, "")
        assert config_loader.load_config()["behavior"]["conflict_policy"] == "warn"

    def test_malformed_yaml_is_rejected(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch, "a: [1, 2\n")
        with pytest.raises(config_loader.ConfigError):
            config_loader.load_config()

    def test_https_repo_api_is_accepted(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch, BASE + 'mihomo:\n  repo_api: "https://api.github.com/repos/X/Y/releases"\n')
        assert config_loader.get("mihomo", "repo_api").startswith("https://")

    def test_valid_kernel_pin_formats_are_accepted(self, work_dir, monkeypatch):
        use_config(
            work_dir,
            monkeypatch,
            BASE
            + (
                "mihomo:\n"
                '  pinned_version: "v1.19.32-rc1"\n'
                f'  kernel_asset_digest: "sha256:{"a" * 64}"\n'
            ),
        )
        cfg = config_loader.load_config()
        assert cfg["mihomo"]["pinned_version"] == "v1.19.32-rc1"
        assert cfg["mihomo"]["kernel_asset_digest"] == "sha256:" + "a" * 64

    @pytest.mark.parametrize(
        "repo_api",
        [
            "http://api.github.com/repos/X/Y/releases",
            "https://",
            "not-a-url",
        ],
    )
    def test_non_https_repo_api_is_rejected(self, work_dir, monkeypatch, repo_api):
        use_config(work_dir, monkeypatch, BASE + f'mihomo:\n  repo_api: "{repo_api}"\n')
        with pytest.raises(config_loader.ConfigError):
            config_loader.load_config()


class TestMergeFilename:
    def test_non_txt_filename_rejected_at_load_time(self):
        with pytest.raises(config_loader.ConfigError, match=r"\.txt"):
            config_loader._validate_merges([{
                "strategy": "block", "type": "domain", "owner": "o",
                "filename": "all.rules", "inputs": ["block/domain/o/x.txt"],
            }])

    def test_current_config_merges_remain_valid(self):
        config_loader._validate_merges(config_loader.load_config()["merges"])


class TestGet:
    def test_single_key(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch)
        assert config_loader.get("behavior")["conflict_policy"] == "warn"

    def test_nested_keys(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch)
        assert config_loader.get("network", "timeout_seconds") == 15

    def test_missing_returns_default(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch)
        assert config_loader.get("nope") is None
        assert config_loader.get("nope", default=7) == 7
        assert config_loader.get("network", "nope", default="x") == "x"

    def test_traversing_through_scalar_returns_default(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch)
        assert config_loader.get("network", "timeout_seconds", "deeper", default=9) == 9

    def test_zero_release_keep_days_is_rejected(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch, "behavior:\n  release_keep_days: 0\n")
        with pytest.raises(config_loader.ConfigError):
            config_loader.load_config()

    def test_release_keep_days_over_list_capacity_is_rejected(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch, "behavior:\n  release_keep_days: 91\n")
        with pytest.raises(config_loader.ConfigError):
            config_loader.load_config()

    def test_zero_unrecognized_ratio_is_not_treated_as_missing(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch, "behavior:\n  unrecognized_warn_ratio: 0\n")
        assert config_loader.get("behavior", "unrecognized_warn_ratio", default=99) == 0

    def test_false_is_not_treated_as_missing(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch, "behavior:\n  allow_partial: false\n")
        assert config_loader.get("behavior", "allow_partial", default=True) is False


class TestWindowsPathValues:
    @pytest.mark.parametrize("value", ["foo:bar", "NUL", "NUL.txt", "CON", "COM1.txt"])
    def test_windows_unsafe_path_values_are_rejected(self, work_dir, monkeypatch, value):
        use_config(work_dir, monkeypatch, f'paths:\n  rulesets_dir: "{value}"\n')
        with pytest.raises(config_loader.ConfigError):
            config_loader.load_config()


class TestPathValidationHardening:
    @pytest.mark.parametrize(
        "value",
        ["./.", ".//.", "scripts", "Scripts", ".git/config", "docs", "tests/../scripts"],
    )
    def test_dot_and_protected_paths_are_rejected(self, work_dir, monkeypatch, value):
        use_config(work_dir, monkeypatch, f'paths:\n  merged_output_dir: "{value}"\n')
        with pytest.raises(config_loader.ConfigError):
            config_loader.load_config()

    @pytest.mark.parametrize("value", ["data.", "out/data.", "data /x", "out/data /x"])
    def test_trailing_dot_or_space_segments_are_rejected(self, work_dir, monkeypatch, value):
        use_config(work_dir, monkeypatch, f'paths:\n  merged_output_dir: "{value}"\n')
        with pytest.raises(config_loader.ConfigError, match="点或空格"):
            config_loader.load_config()

    def test_path_value_is_stripped(self):
        assert config_loader._validate_path_value("x", "  rulesets  ") == "rulesets"

    def test_stripped_path_is_written_back(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch, 'paths:\n  merged_output_dir: "  merged-rules  "\n')
        cfg = config_loader.load_config()
        assert cfg["paths"]["merged_output_dir"] == "merged-rules"

    def test_merge_input_is_stripped_and_written_back(self, work_dir, monkeypatch):
        body = (
            "merges:\n"
            "  - strategy: block\n"
            "    type: domain\n"
            "    owner: o\n"
            "    filename: a.txt\n"
            '    inputs: ["  block/domain/A/a.txt  "]\n'
        )
        use_config(work_dir, monkeypatch, body)
        cfg = config_loader.load_config()
        assert cfg["merges"][0]["inputs"][0] == "block/domain/A/a.txt"


def path_config(paths=None, mihomo=None):
    def yaml_value(value):
        return value.replace("\\", "\\\\")

    lines = []
    if paths:
        lines.append("paths:")
        lines.extend(f'  {key}: "{yaml_value(value)}"' for key, value in paths.items())
    if mihomo:
        lines.append("mihomo:")
        lines.extend(f'  {key}: "{yaml_value(value)}"' for key, value in mihomo.items())
    return "\n".join(lines) + "\n"


class TestPathRelationshipValidation:
    @pytest.mark.parametrize(
        "body",
        [
            path_config({"rulesets_dir": "shared", "merged_output_dir": "shared"}),
            path_config({"rulesets_dir": "Shared", "merged_output_dir": "shared/txt"}),
            path_config({"merged_output_dir": "shared/logs", "log_dir": "shared"}),
            path_config({"rulesets_dir": "shared", "mrs_output_dir": "shared\\mrs"}),
            path_config({"log_dir": "shared"}, {"kernel_cache_path": "shared"}),
            path_config({"rulesets_dir": "shared/rulesets", "sources_file": "shared/rulesets/sources.urls"}),
            path_config({"merged_output_dir": "shared/merged", "sources_file": "shared/merged/sources.urls"}),
            path_config({"mrs_output_dir": "shared/mrs", "sources_file": "shared/mrs/sources.urls"}),
            path_config({"log_dir": "shared/logs", "sources_file": "shared/logs/sources.urls"}),
            path_config({"sources_file": "shared/kernel/sources.urls"}, {"kernel_cache_path": "shared/kernel"}),
            path_config({"rulesets_dir": "shared/rulesets", "sources_file": "shared/rulesets"}),
            path_config({"sources_file": "shared/kernel"}, {"kernel_cache_path": "shared/kernel"}),
        ],
        ids=[
            "equal-output-directories", "nested-case-insensitive", "nested-under-logs",
            "nested-with-backslash", "logs-equal-kernel-cache",
            "sources-inside-rulesets", "sources-inside-merged-txt", "sources-inside-mrs",
            "sources-inside-logs", "sources-inside-kernel-cache",
            "sources-equal-rulesets", "sources-equal-kernel-cache",
        ],
    )
    def test_overlapping_configured_paths_are_rejected(self, work_dir, monkeypatch, body):
        use_config(work_dir, monkeypatch, body)
        with pytest.raises(config_loader.ConfigError, match="路径冲突"):
            config_loader.load_config()

    def test_repo_default_config_paths_are_accepted(self, work_dir, monkeypatch):
        monkeypatch.setattr(config_loader, "_CONFIG", None)
        monkeypatch.setattr(config_loader, "_CONFIG_FILE", config_loader._REPO_CONFIG_FILE)
        cfg = config_loader.load_config()
        assert cfg["paths"]["rulesets_dir"] == "rulesets"
        assert cfg["paths"]["merged_output_dir"] == "merged-rules"
        assert cfg["paths"]["mrs_output_dir"] == "merged-rules-mrs"


class TestDistributionPathReservation:
    @pytest.mark.parametrize(
        "body",
        [
            path_config({"sources_file": "LICENSE"}),
            path_config({"sources_file": "licenses//gpl-3.0.txt"}),
            path_config({"merged_output_dir": "LICENSES"}),
            path_config({"rulesets_dir": "LICENSE"}),
            path_config({"merged_output_dir": "distribution"}),
        ],
        ids=[
            "sources-over-license", "sources-normalized-case-and-separator",
            "output-contains-license-dir", "output-is-license-file",
            "output-is-manifest-key",
        ],
    )
    def test_paths_colliding_with_distribution_files_are_rejected(self, work_dir, monkeypatch, body):
        use_config(work_dir, monkeypatch, body)
        with pytest.raises(config_loader.ConfigError, match="分发文件"):
            config_loader.load_config()

    def test_sources_snapshot_may_share_directory_with_license_text(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch, path_config({"sources_file": "LICENSES/sources.urls"}))
        cfg = config_loader.load_config()
        assert cfg["paths"]["sources_file"] == "LICENSES/sources.urls"

    @pytest.mark.parametrize(
        "body",
        [
            path_config({"sources_file": "README.md"}),
            path_config({"sources_file": ".gitignore"}),
            path_config({"sources_file": ".product-sha256"}),
            path_config({"sources_file": "sha256sums"}),
            path_config({"merged_output_dir": "SHA256SUMS"}),
        ],
        ids=[
            "sources-over-inventory", "sources-over-gitignore", "sources-over-marker",
            "sources-over-checksums", "output-contains-checksums",
        ],
    )
    def test_paths_colliding_with_publish_control_files_are_rejected(self, work_dir, monkeypatch, body):
        use_config(work_dir, monkeypatch, body)
        with pytest.raises(config_loader.ConfigError, match="分发文件"):
            config_loader.load_config()

    @pytest.mark.parametrize(
        "body",
        [
            path_config({"sources_file": "-sources.urls"}),
            path_config({"merged_output_dir": "-merged"}),
            path_config({"log_dir": "nested/-logs"}),
        ],
        ids=["sources-leading-dash", "output-leading-dash", "nested-segment-leading-dash"],
    )
    def test_leading_dash_paths_are_rejected_before_reaching_shell_and_argparse(
        self, work_dir, monkeypatch, body,
    ):
        use_config(work_dir, monkeypatch, body)
        with pytest.raises(config_loader.ConfigError, match="'-'"):
            config_loader.load_config()


class TestResolvedConfigPaths:
    def prepare(self, work_dir, monkeypatch):
        root = work_dir / "repo"
        root.mkdir()
        outside = work_dir / "outside"
        outside.mkdir()
        monkeypatch.setattr(utils, "REPO_ROOT", root)
        return root, outside

    @pytest.mark.parametrize(
        ("section", "key", "value"),
        [
            ("paths", "log_dir", "alias"),
            ("paths", "sources_file", "alias/sources.urls"),
            ("mihomo", "kernel_cache_path", "alias"),
        ],
    )
    def test_symlink_escape_is_rejected_before_consumers_run(self, work_dir, monkeypatch, section, key, value):
        root, outside = self.prepare(work_dir, monkeypatch)
        (root / "alias").symlink_to(outside, target_is_directory=True)
        body = path_config(**{section: {key: value}})
        use_config(root, monkeypatch, body)

        with pytest.raises(config_loader.ConfigError, match="真实目标必须位于仓库内"):
            config_loader.load_config()

        assert list(outside.iterdir()) == []

    @pytest.mark.parametrize("target", ["docs", "scripts"])
    def test_symlink_to_protected_directory_is_rejected(self, work_dir, monkeypatch, target):
        root, _outside = self.prepare(work_dir, monkeypatch)
        (root / target).mkdir()
        (root / "alias").symlink_to(root / target, target_is_directory=True)
        use_config(root, monkeypatch, path_config({"log_dir": "alias"}))

        with pytest.raises(config_loader.ConfigError, match="真实目标必须位于仓库内"):
            config_loader.load_config()

        assert list((root / target).iterdir()) == []

    def test_symlink_loop_is_reported_as_configuration_error(self, work_dir, monkeypatch):
        root, _outside = self.prepare(work_dir, monkeypatch)
        (root / "loop").symlink_to("loop")
        use_config(root, monkeypatch, path_config({"log_dir": "loop/logs"}))

        with pytest.raises(config_loader.ConfigError, match="真实路径解析失败"):
            config_loader.load_config()

    @pytest.mark.parametrize("conflict", ["directories", "source"])
    def test_distinct_aliases_cannot_hide_real_path_overlap(self, work_dir, monkeypatch, conflict):
        root, _outside = self.prepare(work_dir, monkeypatch)
        (root / "shared").mkdir()
        (root / "alias").symlink_to(root / "shared", target_is_directory=True)
        if conflict == "directories":
            paths = {"rulesets_dir": "shared", "merged_output_dir": "alias/txt"}
        else:
            paths = {"rulesets_dir": "shared", "sources_file": "alias/sources.urls"}
        use_config(root, monkeypatch, path_config(paths))

        with pytest.raises(config_loader.ConfigError, match="路径冲突"):
            config_loader.load_config()

    def test_nonoverlapping_internal_symlink_is_accepted(self, work_dir, monkeypatch):
        root, _outside = self.prepare(work_dir, monkeypatch)
        (root / "data").mkdir()
        (root / "alias").symlink_to(root / "data", target_is_directory=True)
        use_config(root, monkeypatch, path_config({"log_dir": "alias/logs"}))

        assert config_loader.load_config()["paths"]["log_dir"] == "alias/logs"
        assert not (root / "data" / "logs").exists()

    def test_windows_separator_path_is_consumed_as_normalized_repo_relative_path(self, work_dir, monkeypatch):
        root, _outside = self.prepare(work_dir, monkeypatch)
        sources = root / "nested" / "sources.urls"
        sources.parent.mkdir()
        sources.write_text("https://example.com/ads.txt\n", encoding="utf-8")
        use_config(root, monkeypatch, path_config({"sources_file": "nested\\sources.urls"}))
        monkeypatch.chdir(root)

        configured_path = config_loader.load_config()["paths"]["sources_file"]
        monkeypatch.setattr(main, "SOURCES_FILE", configured_path)
        tasks = main.parse_sources()

        assert configured_path == "nested/sources.urls"
        assert [task["url"] for task in tasks] == ["https://example.com/ads.txt"]


class TestQuickstartReferences:
    def config_body(self, references):
        body = (
            "merges:\n"
            "  - strategy: block\n"
            "    type: domain\n"
            "    owner: rksk102\n"
            "    filename: all-adblock.txt\n"
            "    inputs: ['block/domain/rksk102/ads.txt']\n"
            "  - strategy: direct\n"
            "    type: ipcidr\n"
            "    owner: rksk102\n"
            "    filename: all-cnip.txt\n"
            "    inputs: ['direct/ipcidr/rksk102/cn.txt']\n"
            "  - strategy: policy\n"
            "    type: domain\n"
            "    owner: rksk102\n"
            "    filename: all-proxy.txt\n"
            "    inputs: ['policy/domain/rksk102/proxy.txt']\n"
            "quickstart:\n"
        )
        return body + "".join(f"  {strategy}: {reference}\n" for strategy, reference in references.items())

    def test_unknown_task_reference_is_rejected_during_config_load(self, work_dir, monkeypatch):
        body = self.config_body({
            "block": "block/domain/rksk102/other.txt",
            "direct": "direct/ipcidr/rksk102/all-cnip.txt",
            "policy": "policy/domain/rksk102/all-proxy.txt",
        })
        use_config(work_dir, monkeypatch, body)

        with pytest.raises(config_loader.ConfigError, match=r"quickstart\.block.*未匹配"):
            config_loader.load_config()

    def test_partial_quickstart_references_are_rejected_during_config_load(self, work_dir, monkeypatch):
        body = self.config_body({
            "block": "block/domain/rksk102/all-adblock.txt",
            "direct": "direct/ipcidr/rksk102/all-cnip.txt",
        })
        use_config(work_dir, monkeypatch, body)

        with pytest.raises(config_loader.ConfigError, match=r"quickstart.*policy"):
            config_loader.load_config()


class TestMergeFieldWhitelist:
    def merge_body(self, extra):
        return (
            "merges:\n"
            "  - strategy: block\n"
            "    type: domain\n"
            "    owner: o\n"
            "    filename: a.txt\n"
            "    inputs: ['block/domain/o/x.txt']\n" + extra
        )

    @pytest.mark.parametrize(
        ("extra", "pattern"),
        [
            ("    descripton: 拼写错误\n", "未知字段"),
            ("    unexpected: 1\n", "未知字段"),
            ("    description: 123\n", "description 期望 str"),
            ("    description: [a, b]\n", "description 期望 str"),
        ],
    )
    def test_invalid_merge_fields_are_rejected(self, work_dir, monkeypatch, extra, pattern):
        use_config(work_dir, monkeypatch, self.merge_body(extra))
        with pytest.raises(config_loader.ConfigError, match=pattern):
            config_loader.load_config()

    def test_valid_description_is_accepted(self, work_dir, monkeypatch):
        use_config(work_dir, monkeypatch, self.merge_body("    description: 合并广告列表\n"))
        cfg = config_loader.load_config()
        assert cfg["merges"][0]["description"] == "合并广告列表"

    @pytest.mark.parametrize("escaped_newline", [r"\n", r"\r", r"\r\n"])
    def test_multiline_description_is_rejected(self, work_dir, monkeypatch, escaped_newline):
        extra = f'    description: "第一行{escaped_newline}第二行"\n'
        use_config(work_dir, monkeypatch, self.merge_body(extra))
        with pytest.raises(config_loader.ConfigError, match="换行"):
            config_loader.load_config()


class TestMergeInputType:
    @pytest.mark.parametrize(("task_type", "input_type"), [("domain", "ipcidr"), ("ipcidr", "domain")])
    def test_input_type_must_match_task_type(self, work_dir, monkeypatch, task_type, input_type):
        body = (
            "merges:\n"
            "  - strategy: block\n"
            f"    type: {task_type}\n"
            "    owner: o\n"
            "    filename: a.txt\n"
            f"    inputs: ['block/{input_type}/o/x.txt']\n"
        )
        use_config(work_dir, monkeypatch, body)
        with pytest.raises(config_loader.ConfigError, match="输入类型"):
            config_loader.load_config()


class TestMergeOutputReservedNames:
    @pytest.mark.parametrize(
        ("field", "value"),
        [("strategy", "CON"), ("owner", "NUL.txt"), ("filename", "con.rules.txt")],
    )
    def test_windows_reserved_output_stem_is_rejected(self, work_dir, monkeypatch, field, value):
        fields = {"strategy": "block", "type": "domain", "owner": "o", "filename": "a.txt"}
        fields[field] = value
        body = (
            "merges:\n"
            f"  - strategy: {fields['strategy']}\n"
            f"    type: {fields['type']}\n"
            f"    owner: {fields['owner']}\n"
            f"    filename: {fields['filename']}\n"
            "    inputs: ['block/domain/o/x.txt']\n"
        )
        use_config(work_dir, monkeypatch, body)
        with pytest.raises(config_loader.ConfigError, match="保留设备名"):
            config_loader.load_config()


class TestMergeOutputUniqueness:
    def test_duplicate_output_is_rejected(self, work_dir, monkeypatch):
        body = (
            "merges:\n"
            "  - strategy: block\n"
            "    type: domain\n"
            "    owner: o\n"
            "    filename: a.txt\n"
            "    inputs: ['block/domain/o/x.txt']\n"
            "  - strategy: block\n"
            "    type: domain\n"
            "    owner: o\n"
            "    filename: a.txt\n"
            "    inputs: ['y.txt']\n"
        )
        use_config(work_dir, monkeypatch, body)
        with pytest.raises(config_loader.ConfigError, match="输出同一路径"):
            config_loader.load_config()

    def test_duplicate_output_case_insensitive_is_rejected(self, work_dir, monkeypatch):
        body = (
            "merges:\n"
            "  - strategy: block\n"
            "    type: domain\n"
            "    owner: o\n"
            "    filename: a.txt\n"
            "    inputs: ['block/domain/o/x.txt']\n"
            "  - strategy: block\n"
            "    type: domain\n"
            "    owner: O\n"
            "    filename: a.txt\n"
            "    inputs: ['y.txt']\n"
        )
        use_config(work_dir, monkeypatch, body)
        with pytest.raises(config_loader.ConfigError, match="输出同一路径"):
            config_loader.load_config()

    def test_trailing_dot_output_is_rejected(self, work_dir, monkeypatch):
        body = (
            "merges:\n"
            "  - strategy: block\n"
            "    type: domain\n"
            "    owner: o\n"
            "    filename: a.txt.\n"
            "    inputs: ['block/domain/o/x.txt']\n"
        )
        use_config(work_dir, monkeypatch, body)
        with pytest.raises(config_loader.ConfigError, match="不能以点结尾"):
            config_loader.load_config()


class TestValidationMatrix:
    @pytest.mark.parametrize(
        "body",
        [
            BASE.replace("max_source_bytes: 67108864", 'max_source_bytes: "67108864"'),
            BASE.replace("allow_partial: false", 'allow_partial: "false"'),
            BASE.replace("timeout_seconds: 15", "timeout_seconds: -1"),
            BASE.replace("max_source_bytes: 67108864", "max_source_bytes: 0"),
            BASE + 'merges: "oops"\n',
            BASE + "merges:\n  - strategy: block\n    filename: a.txt\n",
            BASE + "merges:\n  - strategy: block\n    type: domain\n    owner: o\n"
            "    filename: a.txt\n    inputs: []\n",
            BASE + '  conflict_policy: "explode"\n',
            "merges\n  - strategy: block\n",
            BASE.replace('sources_file: "sources.urls"', 'sources_file: "sources.urls"\n  rulesets_dir: ""'),
            BASE.replace('sources_file: "sources.urls"', 'sources_file: "  "'),
            BASE + "  unrecognized_warn_ratio: 5\n",
            BASE + "  min_source_success_ratio: -1\n",
            BASE + "  unrecognized_warn_ratio: 1" + "0" * 400 + "\n",
            BASE + "behaviour:\n  release_keep_days: 3\n",
            BASE + "  allow_particals: true\n",
            BASE + "foo: {}\n",
            BASE + "merges:\n  - strategy: '../../outside'\n    type: domain\n"
            "    owner: o\n    filename: a.txt\n    inputs: ['block/domain/o/x.txt']\n",
            BASE + "merges:\n  - strategy: block\n    type: domain\n    owner: o\n"
            "    filename: '../PWNED.txt'\n    inputs: ['block/domain/o/x.txt']\n",
            BASE + "merges:\n  - strategy: block\n    type: domain\n    owner: o\n"
            "    filename: a.txt\n    inputs: ['/etc/hosts']\n",
            BASE + "merges:\n  - strategy: block\n    type: domain\n    owner: o\n"
            "    filename: a.txt\n    inputs: ['../../../../etc/passwd']\n",
            BASE + "merges:\n  - strategy: block\n    type: domain\n    owner: o\n"
            "    filename: a.txt\n    inputs: [123]\n",
            BASE + "merges:\n  - strategy: block\n    type: classical\n    owner: o\n"
            "    filename: a.txt\n    inputs: ['block/domain/o/x.txt']\n",
            BASE + 'mihomo:\n  kernel_asset_digest: "sha256:00"\n',
            BASE + f'mihomo:\n  kernel_asset_digest: "sha256:{"A" * 64}"\n',
            BASE + f'mihomo:\n  kernel_asset_digest: "{"a" * 64}"\n',
            BASE + 'mihomo:\n  pinned_version: "../v1"\n',
        ],
    )
    def test_invalid_config_is_rejected(self, work_dir, monkeypatch, body):
        use_config(work_dir, monkeypatch, body)
        with pytest.raises(config_loader.ConfigError):
            config_loader.load_config()

    @pytest.mark.parametrize(
        "body",
        [
            BASE,
            BASE + "merges: []\n",
            BASE + "merges:\n  - strategy: block\n    type: domain\n    owner: o\n"
            "    filename: a.txt\n    inputs: ['block/domain/o/x.txt']\n",
        ],
    )
    def test_supported_config_variants_load(self, work_dir, monkeypatch, body):
        use_config(work_dir, monkeypatch, body)
        cfg = config_loader.load_config()
        assert cfg["behavior"]["allow_partial"] is False
        assert cfg["network"]["max_source_bytes"] == 67108864
        assert cfg["paths"]["rulesets_dir"] == "rulesets"
        assert cfg["paths"]["merged_output_dir"] == "merged-rules"
        assert cfg["paths"]["mrs_output_dir"] == "merged-rules-mrs"
        if "inputs:" in body:
            assert cfg["merges"][0]["inputs"] == ["block/domain/o/x.txt"]
        else:
            assert cfg["merges"] == []


class TestResolveConfigFile:
    def test_cwd_config_wins_over_repo_root(self, work_dir, monkeypatch):
        (work_dir / "config.yaml").write_text("behavior:\n  conflict_policy: fail\n", encoding="utf-8")
        monkeypatch.chdir(work_dir)
        monkeypatch.setattr(config_loader, "_CONFIG_FILE", Path("config.yaml"))
        assert Path(config_loader.resolve_config_file()) == Path("config.yaml")

    def test_falls_back_to_repo_root_config(self, work_dir, monkeypatch):
        monkeypatch.chdir(work_dir)
        monkeypatch.setattr(config_loader, "_CONFIG_FILE", Path("config.yaml"))
        resolved = Path(config_loader.resolve_config_file())
        assert resolved == config_loader._REPO_CONFIG_FILE
        assert resolved.exists()


class TestEntryPointConfigErrors:
    @pytest.mark.parametrize(
        "module",
        [
            "merger",
            "convert_mrs",
            "release_handler",
            "gen_readme",
        ],
    )
    def test_entry_scripts_report_config_error(self, work_dir, module):
        (work_dir / "config.yaml").write_text("behavior: [broken\n", encoding="utf-8")
        env = dict(os.environ, PYTHONPATH=SCRIPTS, PYTHONIOENCODING="utf-8")
        proc = subprocess.run(
            [sys.executable, "-c", f"import {module}"],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            env=env,
        )
        assert proc.returncode == 1, proc.stderr
        assert "::error::配置校验失败" in proc.stdout


class TestPyYamlMissing:
    def test_missing_pyyaml_is_hard_error(self, work_dir, monkeypatch):
        (work_dir / "config.yaml").write_text(BASE, encoding="utf-8")
        monkeypatch.delenv("PYTHONPATH", raising=False)
        child = (
            "import config_loader as C\n"
            "C._HAS_YAML = False\n"
            "try:\n"
            "    C.load_config()\n"
            "    print('NO_ERROR')\n"
            "except C.ConfigError as e:\n"
            "    print('CONFIG_ERROR', str(e)[:80])\n"
        )
        env = dict(os.environ, PYTHONPATH=SCRIPTS, PYTHONIOENCODING="utf-8")
        proc = subprocess.run(
            [sys.executable, "-c", child],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            env=env,
        )
        assert proc.stdout.strip().startswith("CONFIG_ERROR")
