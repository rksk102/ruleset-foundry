"""托管 Renovate 配置的自动合并边界与内核原子升级契约。

regex 提取与 autoReplace 在本地按 Renovate 源码语义模拟；JSONata 表达式、
真实托管引擎与 GitHub 合并行为不在本测试证明范围内。
"""

import json
import re
from fnmatch import fnmatchcase
from pathlib import Path

import yaml
from config_loader import KERNEL_DIGEST_RE

REPO = Path(__file__).resolve().parent.parent
RENOVATE = json.loads((REPO / "renovate.json").read_text(encoding="utf-8"))
CONFIG_TEXT = (REPO / "config.yaml").read_text(encoding="utf-8")
KERNEL_MANAGER = next(m for m in RENOVATE["customManagers"] if m.get("datasourceTemplate") == "custom.mihomo")
KERNEL_RULES = [r for r in RENOVATE["packageRules"] if "custom.mihomo" in r.get("matchDatasources", [])]


def kernel_rule(update_types=None):
    return next(
        r for r in KERNEL_RULES if ("matchUpdateTypes" in r) == (update_types is not None)
    )


def js_regex(pattern):
    """JS 命名组 (?<name>…) 转 Python (?P<name>…)；本配置不含其他 JS 专属语法。"""
    return re.compile(re.sub(r"\(\?<([A-Za-z]\w*)>", r"(?P<\1>", pattern))


def extract_kernel(content):
    return list(js_regex(KERNEL_MANAGER["matchStrings"][0]).finditer(content))


def render_auto_replace(match, new_value, new_digest):
    """按 doAutoReplace 的 noEscape 语义渲染；仅支持无条件模板。"""
    template = KERNEL_MANAGER["autoReplaceStringTemplate"]
    assert "{{#if" not in template and "{{#unless" not in template, "本求值器只支持无条件模板"
    fields = {**match.groupdict(), "newValue": new_value, "newDigest": new_digest}
    return re.sub(r"\{\{\{(\w+)\}\}\}", lambda m: fields[m.group(1)], template)


def docker_image_names():
    """docker:// 依赖的 packageName 保留 registry 前缀，去掉 tag 与 digest。"""
    names = set()
    for path in sorted((REPO / ".github").rglob("*.yml")):
        names.update(re.findall(r"docker://([^\s:@]+)", path.read_text(encoding="utf-8")))
    return names


def matches_package_name(name, patterns):
    return any(fnmatchcase(name.lower(), pattern.lower()) for pattern in patterns)


class TestAutomergePolicy:
    def test_only_explicit_dependency_and_kernel_groups_automerge(self):
        assert RENOVATE["automerge"] is False
        assert RENOVATE["platformAutomerge"] is True
        assert RENOVATE["automergeType"] == "pr"
        assert RENOVATE["automergeStrategy"] == "merge-commit"
        assert RENOVATE["rebaseWhen"] == "behind-base-branch"
        automerge_rules = [r for r in RENOVATE["packageRules"] if r.get("automerge")]
        assert {r.get("groupName") for r in automerge_rules} == {
            "python-dependencies", "python-dependencies-major", "github-actions",
            "github-actions-major", "mihomo-kernel",
        }
        # 兜底 automerge 规则会扩大到未授权依赖，必须有 manager/datasource 限定。
        assert all(r.get("matchManagers") or r.get("matchDatasources") for r in automerge_rules)

    def test_updates_disable_dashboard_without_approval_gate(self):
        dashboard = RENOVATE["dependencyDashboard"]
        enabled = dashboard["enabled"] if isinstance(dashboard, dict) else dashboard
        assert enabled is False
        assert RENOVATE["dependencyDashboardApproval"] is False
        assert "suppressNotifications" not in RENOVATE

    def test_vulnerability_updates_are_enabled_for_manual_merge(self):
        assert RENOVATE["vulnerabilityAlerts"] == {"enabled": True, "automerge": False}
        ordinary_rules = [
            r for r in RENOVATE["packageRules"]
            if r.get("automerge") and "custom.mihomo" not in r.get("matchDatasources", [])
        ]
        assert len(ordinary_rules) == 4
        assert all(r.get("matchManagers") for r in ordinary_rules)
        assert all(r["matchJsonata"] == ["$not(isVulnerabilityAlert = true)"] for r in ordinary_rules)

    def test_lock_file_maintenance_disabled(self):
        assert RENOVATE["lockFileMaintenance"]["enabled"] is False

    def test_branch_creation_is_not_held_by_a_schedule_window(self):
        assert RENOVATE["schedule"] == ["at any time"], "cron 窗口会把满龄更新压到窗口内才发 PR"


class TestDependencyScope:
    def test_enabled_managers_cover_pyproject_actions_and_kernel_only(self):
        assert RENOVATE["enabledManagers"] == ["pep621", "github-actions", "custom.regex"]
        assert RENOVATE["branchPrefix"] == "renovate/"

    def test_four_dependency_groups_preserved(self):
        # 整键比较：额外限制性选择器会缩小自动合并覆盖。
        group_rules = {
            r["groupName"]: r for r in RENOVATE["packageRules"]
            if "groupName" in r and "matchUpdateTypes" in r
        }
        assert group_rules == {
            "python-dependencies": {
                "matchManagers": ["pep621"],
                "matchDepTypes": ["project.dependencies", "dependency-groups"],
                "matchUpdateTypes": ["minor", "patch"],
                "matchJsonata": ["$not(isVulnerabilityAlert = true)"],
                "groupName": "python-dependencies",
                "automerge": True,
            },
            "python-dependencies-major": {
                "matchManagers": ["pep621"],
                "matchDepTypes": ["project.dependencies", "dependency-groups"],
                "matchUpdateTypes": ["major"],
                "matchJsonata": ["$not(isVulnerabilityAlert = true)"],
                "groupName": "python-dependencies-major",
                "automerge": True,
            },
            "github-actions": {
                "matchManagers": ["github-actions"],
                "matchDepTypes": ["action", "workflow", "uses-with", "docker", "container", "service"],
                "matchUpdateTypes": ["minor", "patch", "digest", "pin", "pinDigest"],
                "matchJsonata": ["$not(isVulnerabilityAlert = true)"],
                "groupName": "github-actions",
                "automerge": True,
            },
            "github-actions-major": {
                "matchManagers": ["github-actions"],
                "matchDepTypes": ["action", "workflow", "uses-with", "docker", "container", "service"],
                "matchUpdateTypes": ["major"],
                "matchJsonata": ["$not(isVulnerabilityAlert = true)"],
                "groupName": "github-actions-major",
                "automerge": True,
            },
        }

    def test_python_runtime_floor_and_runner_labels_not_updated(self):
        disabled = [r for r in RENOVATE["packageRules"] if r.get("enabled") is False and "matchDepTypes" in r]
        by_dep_types = {tuple(r["matchDepTypes"]): r for r in disabled}
        assert by_dep_types[("requires-python",)]["matchManagers"] == ["pep621"]
        assert by_dep_types[("github-runner",)]["matchManagers"] == ["github-actions"]

    def test_setup_python_limited_to_current_minor(self):
        rule = next(r for r in RENOVATE["packageRules"] if "allowedVersions" in r)
        assert rule["matchDepTypes"] == ["uses-with"]
        # uses-with 依赖以仓库名作 packageName，depName 才是 python。
        assert rule["matchPackageNames"] == ["actions/python-versions"]
        pattern = re.compile(rule["allowedVersions"].strip("/"))
        action = yaml.safe_load(
            (REPO / ".github" / "actions" / "setup-python-env" / "action.yml").read_text(encoding="utf-8")
        )
        setup = next(s for s in action["runs"]["steps"] if s.get("uses", "").startswith("actions/setup-python@"))
        current = setup["with"]["python-version"]
        assert pattern.fullmatch(current), "allowedVersions 必须允许当前钉扎的 Python 版本"
        major, minor, _ = current.split(".")
        assert pattern.fullmatch(f"{major}.{minor}.999")
        assert not pattern.fullmatch(f"{major}.{int(minor) + 1}.0")
        assert not pattern.fullmatch(f"{int(major) + 1}.0.0")

    def test_python_group_selectors_match_actual_pyproject_sections(self):
        pyproject_text = (REPO / "pyproject.toml").read_text(encoding="utf-8")
        assert "[project]" in pyproject_text and "dependencies = [" in pyproject_text
        assert "[dependency-groups]" in pyproject_text
        assert "optional-dependencies" not in pyproject_text, (
            "新增 optional-dependencies 须同步分组 depType，否则脱离自动合并分组"
        )

    def test_seven_day_cooldown_strict_except_kernel_and_timestampless_registry(self):
        assert RENOVATE["minimumReleaseAge"] == "7 days"
        assert RENOVATE["internalChecksFilter"] == "strict"
        cooldown_rules = [r for r in RENOVATE["packageRules"] if "minimumReleaseAge" in r]
        assert len(cooldown_rules) == 2
        assert all(r["minimumReleaseAge"] is None for r in cooldown_rules)
        exempted = {tuple(r["matchDatasources"]) for r in cooldown_rules}
        assert exempted == {("custom.mihomo",), ("docker",)}
        registry_rule = next(r for r in cooldown_rules if r["matchDatasources"] == ["docker"])
        assert registry_rule["matchManagers"] == ["github-actions"]
        assert "automerge" not in registry_rule, "冷却豁免不得同时扩大自动合并授权"

    def test_registry_cooldown_exemption_spares_images_with_release_timestamps(self):
        registry_rule = next(
            r for r in RENOVATE["packageRules"] if r.get("matchDatasources") == ["docker"]
        )
        images = docker_image_names()
        exempt = {name for name in images if matches_package_name(name, registry_rule["matchPackageNames"])}
        assert exempt == {"ghcr.io/google/osv-scanner-action"}
        # Docker Hub 提供 tag_last_pushed，仍须受七天冷却约束。
        assert "rhysd/actionlint" in images - exempt


class TestKernelAtomicUpgrade:
    def test_extracts_exactly_one_pinned_kernel_from_real_config(self):
        matches = extract_kernel(CONFIG_TEXT)
        assert len(matches) == 1
        groups = matches[0].groupdict()
        mihomo = yaml.safe_load(CONFIG_TEXT)["mihomo"]
        assert groups["registryUrl"] == mihomo["repo_api"]
        assert groups["currentValue"] == mihomo["pinned_version"]
        assert groups["currentDigest"] == mihomo["kernel_asset_digest"]
        assert KERNEL_DIGEST_RE.fullmatch(groups["currentDigest"])

    def test_auto_replace_writes_both_fields_and_preserves_other_bytes(self):
        template = KERNEL_MANAGER["autoReplaceStringTemplate"]
        match_string = KERNEL_MANAGER["matchStrings"][0]
        assert "(?<currentDigest>" in match_string
        assert "{{{newDigest}}}" in template and "{{{newValue}}}" in template, (
            "缺少任一字段会使版本更新丢摘要或摘要无法写入（confirmIfDepUpdated 拒绝该分支）"
        )
        match = extract_kernel(CONFIG_TEXT)[0]
        new_value, new_digest = "v99.0.0", "sha256:" + "ab" * 32
        updated = CONFIG_TEXT.replace(match.group(0), render_auto_replace(match, new_value, new_digest))
        reextracted = extract_kernel(updated)
        assert len(reextracted) == 1
        assert reextracted[0].group("currentValue") == new_value
        assert reextracted[0].group("currentDigest") == new_digest
        assert reextracted[0].group("registryUrl") == match.group("registryUrl")
        assert updated.replace(reextracted[0].group(0), "") == CONFIG_TEXT.replace(match.group(0), ""), (
            "kernel_pin 白名单要求 pin 行以外逐字节保留"
        )
        parsed = yaml.safe_load(updated)
        expected = yaml.safe_load(CONFIG_TEXT)
        expected["mihomo"]["pinned_version"] = new_value
        expected["mihomo"]["kernel_asset_digest"] = new_digest
        assert parsed == expected

    def test_pin_line_layout_drift_breaks_extraction(self):
        drifted = CONFIG_TEXT.replace('  pinned_version: "', '  pinned_version:  "', 1)
        assert extract_kernel(drifted) == [], "格式漂移必须表现为提取失败而不是部分匹配"

    def test_digest_versioning_and_naming_wired_to_custom_datasource(self):
        assert KERNEL_MANAGER["managerFilePatterns"] == ["/^config\\.yaml$/"]
        assert KERNEL_MANAGER["depNameTemplate"] == "MetaCubeX/mihomo"
        versioning = KERNEL_MANAGER["versioningTemplate"]
        assert versioning.startswith("regex:")
        pinned = yaml.safe_load(CONFIG_TEXT)["mihomo"]["pinned_version"]
        parsed = js_regex(versioning.removeprefix("regex:")).fullmatch(pinned)
        assert parsed and set(parsed.groupdict()) == {"major", "minor", "patch"}
        assert all(part.isdigit() for part in parsed.groupdict().values())
        assert "mihomo" in RENOVATE["customDatasources"]

    def test_kernel_group_slug_matches_ci_branch_contract(self):
        rule = kernel_rule()
        assert rule["groupName"] == "mihomo-kernel"
        assert rule["groupSlug"] == "mihomo-kernel"
        kernel_pin_source = (REPO / "scripts" / "kernel_pin.py").read_text(encoding="utf-8")
        prefix = re.search(r'_KERNEL_BRANCH_PREFIX = "([^"]+)"', kernel_pin_source).group(1)
        assert f"{RENOVATE['branchPrefix']}{rule['groupSlug']}" == prefix

    def test_standalone_digest_and_rollback_updates_disabled(self):
        rule = kernel_rule(update_types=True)
        assert rule["enabled"] is False
        assert set(rule["matchUpdateTypes"]) == {"digest", "pinDigest", "rollback", "replacement"}
        assert kernel_rule()["rollbackPrs"] is False

    def test_transform_binds_version_and_digest_to_the_same_release(self):
        """$type 守卫不可删除：字段缺失或非字符串时 $contains 抛错会使整个 datasource 查询失败，掩盖上游异常。"""
        transform = RENOVATE["customDatasources"]["mihomo"]["transformTemplates"][0]
        for required in (
            "'version': $tag",
            "'digest': $digest",
            "$asset := assets[name = ('mihomo-linux-amd64-' & $tag & '.gz')]",
            "$digest := $asset.digest",
            "$type($tag) = 'string'",
            "$type($digest) = 'string'",
            "draft = false",
            "prerelease = false",
            "$count($asset) = 1",
            "/^v[0-9]+\\.[0-9]+\\.[0-9]+$/",
            "/^sha256:[a-f0-9]{64}$/",
            "{'releases': []}",
        ):
            assert required in transform, f"transformTemplates 缺少拒绝/绑定条件: {required}"
