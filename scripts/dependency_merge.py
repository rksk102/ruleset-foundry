#!/usr/bin/env python3
"""Dependabot 的原生 auto-merge 与受控内部 PR 的精确 HEAD 合并。

Dependabot 保留异步授权；内部 PR 先撤销旧授权再合并，不信任浮动差异。
CI 必须绑定精确 HEAD、同一可信 run 和 attempt。内部 PR 对 mergeable=UNKNOWN 有界重读。

退出码：0 = merge/wait/block；1 = 配置、API 或合并错误（reconcile 中单个 PR 出错
会继续处理其余 PR，最后仍以 1 退出）。
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

if __name__ == "__main__":
    from utils import anchor_cwd_to_repo_root

    anchor_cwd_to_repo_root()

from logger import error, gh_error, info, success, warning

GH_TIMEOUT = 120
DEFAULT_CONFIG_PATH = ".github/dependency-merge.yml"
LIST_LIMIT = 100
SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")
BRANCH_RE = re.compile(r"^dependabot/[^/]+(/[^/]+)+$")
AUTOMATION_BRANCH_RE = re.compile(r"^automation/[a-z0-9][a-z0-9/-]{0,200}$")
AUTOMATION_GROUP_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,50}$")
AUTOMATION_PATH_RE = re.compile(r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$")
REPOSITORY_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
COMMENT_MARKER = "<!-- ruleset-deps-merger:head-sha={sha} -->"
BOT_NAME = "ruleset-deps-merger"
BOT_ACTOR = f"{BOT_NAME}[bot]"
BOT_ACTORS = frozenset({BOT_ACTOR, f"app/{BOT_ACTOR}"})
MERGE_KIND = "merge"
WAIT_KIND = "wait"
BLOCK_KIND = "block"
ERROR_KIND = "error"
PASS_KIND = "pass"
PR_VIEW_FIELDS = (
    "number",
    "state",
    "isDraft",
    "baseRefName",
    "author",
    "headRepository",
    "headRepositoryOwner",
    "headRefName",
    "headRefOid",
    "baseRefOid",
    "autoMergeRequest",
    "mergeable",
    "reviewDecision",
    "isMergeQueueEnabled",
    "statusCheckRollup",
    "url",
)
# 辅助检查默认不参与合并判定；显式配置时仍按配置处理。
IGNORED_AI_CHECKS = frozenset(
    {
        "coderabbit",
        "coderabbitai",
        "coderabbit.ai",
        "greptile",
        "greptile-apps",
        "greptile review",
        "sourcery-ai",
        "sourcery",
        "gemini-code-assist",
        "qodo-merge-pro",
        "copilot-pull-request-reviewer",
    }
)
# 同名检查出现多条时取最严重状态，避免旧结果掩盖失败。
CHECK_SEVERITY = {"success": 0, "neutral": 1, "skipped": 2, "pending": 3, "failure": 4}
GITHUB_ACTIONS_APP_ID = 15368
CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
AUTOMATION_UNKNOWN_ATTEMPTS = 3
AUTOMATION_UNKNOWN_DELAY = 2
DECISION_LABELS = {MERGE_KIND: "自动合并", WAIT_KIND: "等待", BLOCK_KIND: "阻塞", ERROR_KIND: "错误"}


class GhError(RuntimeError):
    """gh CLI 调用失败或输出不可解析。"""


class MergeConfigError(ValueError):
    """dependency-merge 配置缺失或格式错误。"""


class _UniqueKeySafeLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _value_node in node.value:
            key = key_node.value
            if key in seen:
                raise MergeConfigError(f"配置包含重复键 {key!r}（第 {key_node.start_mark.line + 1} 行）")
            seen.add(key)
        return super().construct_mapping(node, deep)


@dataclass(frozen=True)
class OptionalCheck:
    name: str
    allow_conclusions: frozenset[str] = frozenset()


@dataclass(frozen=True)
class AutomationPolicy:
    head_branch: str
    group: str
    allowed_paths: frozenset[str]


@dataclass(frozen=True)
class MergeConfig:
    repository: str
    base_branch: str
    allowed_authors: frozenset[str]
    automation_actor: str
    automation_prs: tuple[AutomationPolicy, ...]
    allowed_groups: tuple[str, ...]
    required_checks: tuple[str, ...]
    optional_checks: tuple[OptionalCheck, ...]

    @property
    def configured_check_names(self):
        names = {name.casefold() for name in self.required_checks}
        names.update(check.name.casefold() for check in self.optional_checks)
        return names


@dataclass
class Decision:
    kind: str
    reason: str
    pr_number: int | None = None
    head_sha: str | None = None
    checks: dict[str, str] = field(default_factory=dict)
    already_merged: bool = False
    merged: bool = False
    auto_merge_enabled: bool = False
    automation: bool = False
    head_branch: str = ""
    base_branch: str = ""
    group: str = ""


def _config_str(data, key):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise MergeConfigError(f"配置项 {key} 必须是非空字符串")
    return value.strip()


def _config_str_list(data, key):
    value = data.get(key)
    if not isinstance(value, list) or not value:
        raise MergeConfigError(f"配置项 {key} 必须是非空字符串列表")
    items = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise MergeConfigError(f"配置项 {key} 只能包含非空字符串")
        items.append(item.strip())
    if len(set(items)) != len(items):
        raise MergeConfigError(f"配置项 {key} 存在重复值")
    return tuple(items)


def _optional_checks(raw):
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise MergeConfigError("配置项 optional_checks 必须是列表")
    checks = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            checks.append(OptionalCheck(item.strip()))
            continue
        if not isinstance(item, dict):
            raise MergeConfigError("optional_checks 的每一项必须是映射或字符串")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            raise MergeConfigError("optional_checks 每一项必须有非空 name")
        conclusions = item.get("allow_conclusions")
        if conclusions is None:
            conclusions = []
        if not isinstance(conclusions, list) or not all(
            isinstance(value, str) and value.strip() for value in conclusions
        ):
            raise MergeConfigError("optional_checks.allow_conclusions 必须是字符串列表")
        checks.append(
            OptionalCheck(
                name.strip(),
                frozenset(value.strip().casefold() for value in conclusions),
            )
        )
    return tuple(checks)


def _automation_prs(raw):
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise MergeConfigError("配置项 automation_prs 必须是列表")
    policies = []
    for item in raw:
        if not isinstance(item, dict):
            raise MergeConfigError("automation_prs 每一项必须是映射")
        head_branch = _config_str(item, "head_branch")
        group = _config_str(item, "group")
        paths = _config_str_list(item, "allowed_paths")
        if not AUTOMATION_BRANCH_RE.fullmatch(head_branch) or ".." in head_branch or "//" in head_branch:
            raise MergeConfigError("automation_prs.head_branch 格式无效")
        if not AUTOMATION_GROUP_RE.fullmatch(group):
            raise MergeConfigError("automation_prs.group 格式无效")
        if any(
            not AUTOMATION_PATH_RE.fullmatch(path) or any(part in (".", "..", ".git") for part in path.split("/"))
            for path in paths
        ):
            raise MergeConfigError("automation_prs.allowed_paths 包含不安全路径")
        policies.append(AutomationPolicy(head_branch, group, frozenset(paths)))
    if len({policy.head_branch for policy in policies}) != len(policies):
        raise MergeConfigError("automation_prs.head_branch 存在重复值")
    if len({policy.group for policy in policies}) != len(policies):
        raise MergeConfigError("automation_prs.group 存在重复值")
    return tuple(policies)


def parse_config(data):
    """校验并规范化配置映射；未知键忽略，缺失/类型错误全部拒绝。"""
    if not isinstance(data, dict):
        raise MergeConfigError("配置文件顶层必须是映射")
    repository = _config_str(data, "repository")
    if not REPOSITORY_RE.fullmatch(repository):
        raise MergeConfigError(f"repository 必须是 owner/repo 形式: {repository}")
    automation_prs = _automation_prs(data.get("automation_prs"))
    if automation_prs or data.get("automation_actor") is not None:
        automation_actor = _config_str(data, "automation_actor")
    else:
        automation_actor = ""
    return MergeConfig(
        repository=repository,
        base_branch=_config_str(data, "base_branch"),
        allowed_authors=frozenset(_config_str_list(data, "allowed_authors")),
        automation_actor=automation_actor,
        automation_prs=automation_prs,
        allowed_groups=_config_str_list(data, "allowed_groups"),
        required_checks=_config_str_list(data, "required_checks"),
        optional_checks=_optional_checks(data.get("optional_checks")),
    )


def load_config(path=DEFAULT_CONFIG_PATH):
    config_path = Path(path)
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise MergeConfigError(f"无法读取配置 {config_path}: {exc}") from exc
    try:
        data = yaml.load(text, Loader=_UniqueKeySafeLoader)
    except yaml.YAMLError as exc:
        raise MergeConfigError(f"配置 {config_path} 不是合法 YAML: {exc}") from exc
    return parse_config(data)


def subprocess_runner(cmd_list):
    """生产 runner：调用 gh CLI。GH_TOKEN 只从环境读取，不写入日志。"""
    if not os.environ.get("GH_TOKEN", "").strip():
        raise GhError("GH_TOKEN 未设置，拒绝在没有令牌的情况下调用 gh")
    try:
        result = subprocess.run(
            ["gh", *cmd_list],
            capture_output=True,
            text=True,
            check=True,
            timeout=GH_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise GhError(f"gh CLI 超时（>{GH_TIMEOUT}s）: {' '.join(cmd_list)}") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        raise GhError(f"gh CLI 失败: {' '.join(cmd_list)}: {detail}") from exc
    except UnicodeError as exc:
        raise GhError(f"gh CLI 输出解码失败: {' '.join(cmd_list)}: {exc}") from exc
    except OSError as exc:
        raise GhError(f"无法执行 gh CLI: {exc}") from exc
    return result.stdout.strip()


class Gh:
    """把判定需要的 gh 调用集中到可替换 runner 之后。"""

    def __init__(self, repository, runner=None):
        self.repository = repository
        self.runner = runner or subprocess_runner

    def _run(self, args):
        return self.runner(list(args))

    def _json(self, args):
        raw = self._run(args)
        try:
            return json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise GhError(f"gh 输出不是合法 JSON: {raw[:200]}") from exc

    def view_pr(self, number):
        return self._json(
            ["pr", "view", str(number), "--repo", self.repository, "--json", ",".join(PR_VIEW_FIELDS)]
        )

    def list_open_prs(self, head=None):
        cmd = [
            "pr",
            "list",
            "--repo",
            self.repository,
            "--state",
            "open",
            "--json",
            ",".join(PR_VIEW_FIELDS),
            "--limit",
            str(LIST_LIMIT),
        ]
        if head:
            cmd.extend(["--head", head])
        data = self._json(cmd)
        if not isinstance(data, list):
            raise GhError("gh pr list 输出不是列表")
        return [pr for pr in data if isinstance(pr, dict)]

    def merge_pr(self, number, sha, auto=False):
        if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
            raise GhError(f"拒绝合并 PR #{number}：head SHA 非法（{sha!r}）")
        self._run(
            [
                "pr",
                "merge",
                str(number),
                "--repo",
                self.repository,
                *(["--auto"] if auto else []),
                "--merge",
                "--match-head-commit",
                sha,
            ]
        )

    def list_comments(self, number):
        data = self._json(["pr", "view", str(number), "--repo", self.repository, "--json", "comments"])
        comments = data.get("comments") if isinstance(data, dict) else None
        return [str(item.get("body") or "") for item in comments or [] if isinstance(item, dict)]

    def disable_auto_merge(self, number):
        self._run(["pr", "merge", str(number), "--repo", self.repository, "--disable-auto"])

    def changed_files(self, base_sha, head_sha):
        if not (
            isinstance(base_sha, str) and SHA_RE.fullmatch(base_sha)
            and isinstance(head_sha, str) and SHA_RE.fullmatch(head_sha)
        ):
            raise GhError("文件白名单比较必须绑定完整的 base/head 提交 SHA")
        pages = self._json(
            [
                "api",
                f"repos/{self.repository}/compare/{base_sha}...{head_sha}",
                "--method",
                "GET",
                "-f",
                "per_page=100",
                "--paginate",
                "--slurp",
            ]
        )
        if not isinstance(pages, list) or not pages:
            raise GhError("compare API 分页输出不是非空页列表")
        files = []
        for page in pages:
            if not isinstance(page, dict):
                raise GhError("compare API 分页输出不是对象")
            base_commit = page.get("base_commit")
            merge_base = page.get("merge_base_commit")
            if (
                not isinstance(base_commit, dict) or base_commit.get("sha") != base_sha
                or not isinstance(merge_base, dict) or merge_base.get("sha") != base_sha
            ):
                raise GhError("compare 基线与捕获的 base 提交不一致，head 未基于已核验的 base")
            entries = page.get("files", [])
            if not isinstance(entries, list):
                raise GhError("compare API 的 files 不是列表")
            for entry in entries:
                name = entry.get("filename") if isinstance(entry, dict) else None
                if not isinstance(name, str) or not name.strip():
                    raise GhError("compare API 文件条目缺少有效 filename")
                files.append(name.strip())
                if entry.get("status") == "renamed":
                    previous = entry.get("previous_filename")
                    if not isinstance(previous, str) or not previous.strip():
                        raise GhError("compare API 重命名条目缺少有效源路径")
                    files.append(previous.strip())
            # compare 会限制返回的文件总数；无法证明白名单覆盖完整差异时拒绝放行。
            if len(entries) >= 100:
                raise GhError("compare API 单页文件数达到上限，拒绝不完整的白名单检查")
        return tuple(files)

    def trusted_check_runs(self, head_sha):
        data = self._json(
            [
                "api",
                f"repos/{self.repository}/commits/{head_sha}/check-runs",
                "--method",
                "GET",
                "-f",
                "per_page=100",
                "--paginate",
                "--slurp",
            ]
        )
        if not isinstance(data, list):
            raise GhError("Checks API 分页输出不是页列表")
        checks = []
        for page in data:
            entries = page.get("check_runs") if isinstance(page, dict) else None
            if not isinstance(entries, list):
                raise GhError("Checks API 分页输出缺少 check_runs 列表")
            checks.extend(entry for entry in entries if isinstance(entry, dict))
        return checks

    def workflow_run(self, run_id):
        data = self._json(["api", f"repos/{self.repository}/actions/runs/{run_id}"])
        return data if isinstance(data, dict) else {}

    def workflow_jobs(self, run_id, attempt):
        pages = self._json(
            [
                "api",
                f"repos/{self.repository}/actions/runs/{run_id}/attempts/{attempt}/jobs",
                "--method",
                "GET",
                "-f",
                "per_page=100",
                "--paginate",
                "--slurp",
            ]
        )
        if not isinstance(pages, list) or not pages:
            raise GhError("Actions jobs API 分页输出不是非空页列表")
        jobs = {}
        totals = set()
        for page in pages:
            entries = page.get("jobs") if isinstance(page, dict) else None
            total = page.get("total_count") if isinstance(page, dict) else None
            if not isinstance(entries, list) or type(total) is not int or total < 0:
                raise GhError("Actions jobs API 分页输出缺少有效的 jobs 或 total_count")
            totals.add(total)
            for job in entries:
                job_id = job.get("id") if isinstance(job, dict) else None
                if type(job_id) is not int or job_id <= 0 or job_id in jobs:
                    raise GhError("Actions jobs API 分页输出包含无效或重复的 job ID")
                jobs[job_id] = job
        if totals != {len(jobs)}:
            raise GhError("Actions jobs API 分页输出与 total_count 不符")
        return jobs.values()

    def comment_pr(self, number, body):
        self._run(["pr", "comment", str(number), "--repo", self.repository, "--body", body])


def _entry_name(entry):
    if not isinstance(entry, dict):
        return None
    name = entry.get("name") or entry.get("context")
    if not isinstance(name, str) or not name.strip():
        return None
    return name.strip()


def _entry_state(entry):
    """把 CheckRun / StatusContext 归一为 success|neutral|skipped|pending|failure。"""
    state = entry.get("state")
    if state:
        if state == "SUCCESS":
            return "success"
        if state in ("PENDING", "EXPECTED"):
            return "pending"
        if state in ("FAILURE", "ERROR"):
            return "failure"
        return "pending"
    status = entry.get("status")
    conclusion = entry.get("conclusion")
    if isinstance(status, str):
        status = status.upper()
    if isinstance(conclusion, str):
        conclusion = conclusion.upper()
    if status and status != "COMPLETED":
        return "pending"
    if conclusion == "SUCCESS":
        return "success"
    if conclusion == "SKIPPED":
        return "skipped"
    if conclusion == "NEUTRAL":
        return "neutral"
    if not conclusion:
        return "pending"
    return "failure"


def rollup_states(rollup, config):
    """收集检查状态；未配置的检查与忽略项不参与判定。"""
    configured = config.configured_check_names
    states = {}
    for entry in rollup or []:
        name = _entry_name(entry)
        if name is None:
            continue
        folded = name.casefold()
        if folded in IGNORED_AI_CHECKS and folded not in configured:
            continue
        state = _entry_state(entry)
        previous = states.get(name)
        if previous is None or CHECK_SEVERITY[state] > CHECK_SEVERITY[previous]:
            states[name] = state
    return states


def evaluate_checks(states, config, optional_states=None):
    """返回 (kind, reason)；required 缺失/pending 为 wait，失败为 block。"""
    if optional_states is None:
        optional_states = states
    waiting = []
    failing = []
    for name in config.required_checks:
        state = states.get(name)
        if state is None:
            waiting.append(f"{name} 缺失")
        elif state == "success":
            continue
        elif state == "pending":
            waiting.append(f"{name} pending")
        else:
            failing.append(f"{name} {state}")
    for check in config.optional_checks:
        state = optional_states.get(check.name)
        if state is None:
            continue  # 可选项缺席不阻塞
        if state == "success" or state in check.allow_conclusions:
            continue
        if state == "pending":
            waiting.append(f"{check.name} pending")
        else:
            failing.append(f"{check.name} {state}")
    if failing:
        return BLOCK_KIND, "检查未通过: " + ", ".join(failing)
    if waiting:
        return WAIT_KIND, "等待检查结果: " + ", ".join(waiting)
    return PASS_KIND, ""


def allowed_group(head_branch, allowed_groups):
    """只匹配明确列入白名单的分组，兼容 Dependabot 的去重后缀。"""
    if not isinstance(head_branch, str) or not BRANCH_RE.fullmatch(head_branch):
        return None, f"分支 {head_branch!r} 不是 dependabot/<ecosystem>/<path>/<group> 形态"
    leaf = head_branch.rsplit("/", 1)[-1]
    for group in sorted(allowed_groups, key=len, reverse=True):
        if leaf == group or re.fullmatch(re.escape(group) + r"-[0-9a-f]{4,40}", leaf):
            return group, ""
    return None, f"分支叶段 {leaf} 不属于允许分组"


def _same_repository(pr, repository):
    owner, name = repository.split("/", 1)
    owner_data = pr.get("headRepositoryOwner") or {}
    repo_data = pr.get("headRepository") or {}
    head_owner = owner_data.get("login") if isinstance(owner_data, dict) else None
    head_name = repo_data.get("name") if isinstance(repo_data, dict) else None
    if not head_name:
        name_with_owner = repo_data.get("nameWithOwner") if isinstance(repo_data, dict) else ""
        if isinstance(name_with_owner, str) and "/" in name_with_owner:
            head_name = name_with_owner.split("/", 1)[1]
    if not head_owner or not head_name:
        return False, "head 仓库不可识别（可能是已删除的 fork）"
    if head_owner.casefold() != owner.casefold() or head_name.casefold() != name.casefold():
        return False, f"head 仓库 {head_owner}/{head_name} 不是 {repository}（fork PR 不自动合并）"
    return True, ""


def _actions_job_ref(entry, repository):
    details_url = entry.get("details_url")
    if not isinstance(details_url, str):
        return None
    match = re.fullmatch(
        rf"https://github\.com/{re.escape(repository)}/actions/runs/([1-9][0-9]*)/job/([1-9][0-9]*)",
        details_url,
    )
    return (int(match.group(1)), int(match.group(2))) if match else None


def _matches_run_pr(run, pr):
    targets = run.get("pull_requests")
    if not isinstance(targets, list) or len(targets) != 1 or not isinstance(targets[0], dict):
        return False
    target = targets[0]
    base = target.get("base")
    head = target.get("head")
    return (
        type(target.get("number")) is int
        and target["number"] == pr.get("number")
        and isinstance(base, dict)
        and base.get("ref") == pr.get("baseRefName")
        and isinstance(head, dict)
        and head.get("ref") == pr.get("headRefName")
        and head.get("sha") == pr.get("headRefOid")
    )


def _trusted_ci_run(gh, rollup, config, pr):
    head_sha = pr["headRefOid"]
    runs = {}
    reasons = set()
    for entry in rollup:
        name = _entry_name(entry)
        if name not in config.required_checks:
            continue
        if entry.get("head_sha") != head_sha:
            reasons.add(f"{name} 不属于当前 head")
            continue
        app = entry.get("app")
        if (
            entry.get("__typename") == "StatusContext"
            or not isinstance(app, dict)
            or app.get("id") != GITHUB_ACTIONS_APP_ID
        ):
            reasons.add(f"{name} 来源不可信")
            continue
        job_ref = _actions_job_ref(entry, config.repository)
        if job_ref is None:
            reasons.add(f"{name} 缺少 Actions run 绑定")
            continue
        run_id, job_id = job_ref
        runs.setdefault(run_id, []).append((job_id, entry))
    if not runs:
        return None, sorted(reasons)[0] if reasons else "必需检查缺失"
    run_id = max(runs)
    run = gh.workflow_run(run_id)
    if (
        run.get("id") != run_id
        or run.get("head_sha") != head_sha
        or run.get("head_branch") != pr.get("headRefName")
    ):
        return None, "CI run 与当前 head 不匹配"
    if run.get("path") != CI_WORKFLOW_PATH or run.get("name") != "CI":
        return None, "必需检查不属于预期 CI 工作流"
    if run.get("event") != "pull_request" or not _matches_run_pr(run, pr):
        return None, "CI run 未绑定当前 PR 和 base 的 pull_request 事件"
    attempt = run.get("run_attempt")
    if type(attempt) is not int or attempt <= 0:
        return None, "CI run 缺少有效 attempt"
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        return None, "最新可信 CI run 尚未完成并通过"
    entries = runs[run_id]
    states = rollup_states((entry for _, entry in entries), config)
    if evaluate_checks(states, config, optional_states={})[0] != PASS_KIND:
        if reasons:
            return None, sorted(reasons)[0]
        if len(runs) > 1:
            return None, "必需检查不属于同一 CI run"
        return None, "最新可信 CI run 的必需检查未全部通过"
    check_jobs = {(job_id, _entry_name(entry)) for job_id, entry in entries}
    required_jobs = set()
    for job in gh.workflow_jobs(run_id, attempt):
        name = job.get("name")
        if name not in config.required_checks:
            continue
        if (
            job.get("run_id") != run_id
            or type(job.get("run_attempt")) is not int
            or job["run_attempt"] != attempt
            or job.get("head_sha") != head_sha
            or (job["id"], name) not in check_jobs
            or job.get("status") != "completed"
            or job.get("conclusion") != "success"
        ):
            return None, f"{name} 未在当前 CI attempt 中完成并通过来源核验"
        required_jobs.add(name)
    if required_jobs != set(config.required_checks):
        return None, "当前 CI attempt 缺少必需 job"
    return run_id, ""


def evaluate_pr(pr, config, expected_sha=None, *, load_checks=None, load_changed_files=None):
    if not isinstance(pr, dict):
        raise GhError("gh 返回的 PR 数据不是对象")
    number = pr.get("number")
    head_sha = pr.get("headRefOid")
    observed_states = rollup_states(pr.get("statusCheckRollup"), config)

    def decide(kind, reason, **kwargs):
        return Decision(
            kind=kind,
            reason=reason,
            pr_number=number,
            head_sha=head_sha,
            checks=dict(observed_states),
            **kwargs,
        )

    state = pr.get("state")
    if state == "MERGED":
        return decide(MERGE_KIND, "PR 已合并，幂等成功（不重复合并/评论）", already_merged=True)
    if state != "OPEN":
        return decide(BLOCK_KIND, f"PR 状态为 {state}，非 OPEN")

    base = pr.get("baseRefName")
    if base != config.base_branch:
        return decide(BLOCK_KIND, f"base 分支 {base} 不是 {config.base_branch}")

    if pr.get("isDraft"):
        return decide(BLOCK_KIND, "PR 仍为 Draft")

    same_repo, repo_reason = _same_repository(pr, config.repository)
    if not same_repo:
        return decide(BLOCK_KIND, repo_reason)

    auto_merge = pr.get("autoMergeRequest")
    own_auto_merge = False
    if auto_merge is not None:
        if not isinstance(auto_merge, dict):
            return decide(BLOCK_KIND, "原生 auto-merge 请求格式无效")
        enabled_by = auto_merge.get("enabledBy")
        actor = enabled_by.get("login") if isinstance(enabled_by, dict) else None
        if actor not in BOT_ACTORS or auto_merge.get("mergeMethod") != "MERGE":
            return decide(BLOCK_KIND, "已存在其他来源或合并策略的原生 auto-merge 请求，拒绝接管")
        own_auto_merge = True

    if pr.get("reviewDecision") == "CHANGES_REQUESTED":
        return decide(BLOCK_KIND, "审查状态为 CHANGES_REQUESTED")

    branch = pr.get("headRefName")
    automation = next((policy for policy in config.automation_prs if policy.head_branch == branch), None)
    author = (pr.get("author") or {}).get("login")
    normalized_author = author.removeprefix("app/") if isinstance(author, str) else author
    if automation is None:
        allowed_actors = {actor.removeprefix("app/") for actor in config.allowed_authors}
        if normalized_author not in allowed_actors:
            return decide(BLOCK_KIND, f"作者 {author} 不在允许列表")
        group, branch_reason = allowed_group(branch, config.allowed_groups)
        if group is None:
            return decide(BLOCK_KIND, branch_reason)
    else:
        if normalized_author != config.automation_actor.removeprefix("app/"):
            return decide(BLOCK_KIND, f"自动化 PR 作者 {author} 不是 {config.automation_actor}")
        group = automation.group

    if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
        return decide(BLOCK_KIND, f"无法确认有效 head SHA（{head_sha!r}），拒绝无绑定合并")
    if expected_sha is not None and head_sha != expected_sha:
        return decide(BLOCK_KIND, f"head SHA 已变化: 期望 {expected_sha}，当前 {head_sha}")

    if automation is not None:
        changed_files = load_changed_files() if load_changed_files is not None else ()
        if not changed_files or any(path not in automation.allowed_paths for path in changed_files):
            return decide(BLOCK_KIND, f"自动化 PR 文件超出 {automation.head_branch} 的白名单")

    mergeable = pr.get("mergeable")
    if mergeable == "CONFLICTING":
        return decide(BLOCK_KIND, "mergeable=CONFLICTING，存在冲突")
    if mergeable not in (("MERGEABLE",) if automation is not None else ("MERGEABLE", "UNKNOWN")):
        return decide(WAIT_KIND, f"mergeable={mergeable}，暂不能合并")

    rollup, source_reason = load_checks() if load_checks is not None else ((), "")
    verified_states = rollup_states(rollup, config)
    check_kind, check_reason = evaluate_checks(verified_states, config, observed_states)
    if check_kind != PASS_KIND:
        return decide(check_kind, check_reason)
    if source_reason:
        return decide(WAIT_KIND, source_reason)
    if own_auto_merge and automation is None:
        return decide(
            MERGE_KIND, f"本 App 已为 head {head_sha} 登记原生 auto-merge，等待 GitHub 合并",
            head_branch=branch, base_branch=config.base_branch, group=group,
            auto_merge_enabled=True,
        )
    return decide(
        MERGE_KIND, f"满足合并条件（分支 {branch}，分组 {group}，head {head_sha}）",
        head_branch=branch, base_branch=config.base_branch, group=group,
            automation=automation is not None,
    )


def _confirmed_auto_merge(fresh, head_sha):
    if not isinstance(fresh, dict) or fresh.get("state") != "OPEN" or fresh.get("headRefOid") != head_sha:
        return False
    request = fresh.get("autoMergeRequest")
    if not isinstance(request, dict) or request.get("mergeMethod") != "MERGE":
        return False
    enabled_by = request.get("enabledBy")
    return isinstance(enabled_by, dict) and enabled_by.get("login") in BOT_ACTORS


def _automation_decision(gh, config, pr, expected_sha):
    if pr.get("isMergeQueueEnabled"):
        return Decision(
            kind=BLOCK_KIND, reason="目标分支启用了 merge queue，不支持内部 PR 同步合并",
            pr_number=pr.get("number"), head_sha=pr.get("headRefOid"), automation=True,
        )
    for attempt in range(AUTOMATION_UNKNOWN_ATTEMPTS):
        current_pr = pr
        decision = evaluate_pr(
            current_pr, config, expected_sha=expected_sha,
            load_checks=lambda current_pr=current_pr: _load_verified_checks(gh, config, current_pr),
            load_changed_files=lambda current_pr=current_pr: gh.changed_files(
                current_pr.get("baseRefOid"), current_pr.get("headRefOid")
            ),
        )
        if decision.kind != WAIT_KIND or pr.get("mergeable") != "UNKNOWN":
            return decision
        if attempt + 1 < AUTOMATION_UNKNOWN_ATTEMPTS:
            info(f"PR #{decision.pr_number} 的 mergeable 仍为 UNKNOWN，进行有界重读")
            time.sleep(AUTOMATION_UNKNOWN_DELAY)
            pr = gh.view_pr(decision.pr_number)
    return decision


def _revoke_own_auto_merge(gh, pr, expected_sha=None):
    if not _confirmed_auto_merge(pr, pr.get("headRefOid")):
        return False
    gh.disable_auto_merge(pr["number"])
    fresh = gh.view_pr(pr["number"])
    if fresh.get("autoMergeRequest") is not None:
        raise GhError(f"PR #{pr['number']} 的 auto-merge 撤销未生效")
    if expected_sha is not None and fresh.get("headRefOid") != expected_sha:
        raise GhError(f"PR #{pr['number']} 撤销后 HEAD 已变化，拒绝合并")
    return True


def merge_and_confirm(gh, decision):
    if decision.automation:
        pr = gh.view_pr(decision.pr_number)
        if pr.get("isMergeQueueEnabled"):
            raise GhError(f"内部 PR #{decision.pr_number} 的目标分支启用了 merge queue，不支持同步合并")
        _revoke_own_auto_merge(gh, pr, expected_sha=decision.head_sha)
        gh.merge_pr(decision.pr_number, decision.head_sha)
        fresh = gh.view_pr(decision.pr_number)
        if fresh.get("state") != "MERGED" or fresh.get("headRefOid") != decision.head_sha:
            raise GhError(f"内部 PR #{decision.pr_number} 一次性合并后未确认精确 HEAD 的 MERGED")
        decision.merged = True
        return
    try:
        gh.merge_pr(decision.pr_number, decision.head_sha, auto=not decision.automation)
    except GhError:
        fresh = gh.view_pr(decision.pr_number)
        if fresh.get("state") != "MERGED" and not _confirmed_auto_merge(fresh, decision.head_sha):
            raise
    else:
        fresh = gh.view_pr(decision.pr_number)
    if fresh.get("state") != "MERGED":
        if decision.automation:
            raise GhError(f"内部 PR #{decision.pr_number} 一次性合并后未确认 MERGED")
        if not _confirmed_auto_merge(fresh, decision.head_sha):
            raise GhError(f"PR #{decision.pr_number} 登记后未确认 MERGED 或本 App 的 auto-merge 请求")
        decision.auto_merge_enabled = True
        decision.reason = "已登记原生 auto-merge，等待 GitHub 完成合并"
        return
    if fresh.get("headRefOid") != decision.head_sha:
        raise GhError(f"PR #{decision.pr_number} 合并后的 HEAD 无法确认")
    decision.merged = True


def comment_merged(gh, decision):
    """合并后的简短可识别通知；同一 HEAD 不重复评论。"""
    marker = COMMENT_MARKER.format(sha=decision.head_sha)
    try:
        if any(marker in body for body in gh.list_comments(decision.pr_number)):
            info(f"PR #{decision.pr_number} 已存在 head {decision.head_sha} 的合并评论，跳过")
            return
        body = f"""{marker}
### {BOT_NAME} 已合并

`{decision.base_branch}` 的必需检查已通过，更新分组 `{decision.group}` 已按提交 `{decision.head_sha[:12]}` 合并。
"""
        gh.comment_pr(decision.pr_number, body)
    except GhError as exc:
        warning(f"PR #{decision.pr_number} 已合并，但写入评论失败（忽略）: {exc}")


def _load_verified_checks(gh, config, pr):
    rollup = gh.trusted_check_runs(pr["headRefOid"])
    run_id, source_reason = _trusted_ci_run(gh, rollup, config, pr)
    if run_id is not None:
        rollup = [
            entry for entry in rollup
            if (job_ref := _actions_job_ref(entry, config.repository)) and job_ref[0] == run_id
        ]
    return rollup, source_reason


def process_pr(gh, config, pr, expected_sha=None, dry_run=False):
    automation = next((policy for policy in config.automation_prs if policy.head_branch == pr.get("headRefName")), None)
    if automation is not None:
        decision = _automation_decision(gh, config, pr, expected_sha)
    else:
        decision = evaluate_pr(
            pr, config, expected_sha=expected_sha, load_checks=lambda: _load_verified_checks(gh, config, pr),
        )
    if decision.kind in (BLOCK_KIND, WAIT_KIND) and _confirmed_auto_merge(pr, decision.head_sha) and not dry_run:
        try:
            gh.disable_auto_merge(decision.pr_number)
        except GhError as exc:
            raise GhError(
                f"PR #{decision.pr_number} 策略判定为{DECISION_LABELS[decision.kind]}，"
                f"但撤销本 App 的 auto-merge 请求失败: {exc}"
            ) from exc
        decision.reason += "；已撤销本 App 的原生 auto-merge 请求"
    if decision.kind != MERGE_KIND or decision.already_merged or decision.auto_merge_enabled:
        return decision
    if dry_run:
        decision.reason = f"{decision.reason}；dry-run 不执行合并/评论"
        return decision
    try:
        merge_and_confirm(gh, decision)
    except GhError as exc:
        raise GhError(f"PR #{decision.pr_number} head={decision.head_sha}: {exc}") from exc
    if decision.merged:
        comment_merged(gh, decision)
    return decision


def _locate_pr(gh, pr_number, head_branch, head_sha):
    if pr_number is not None:
        return gh.view_pr(pr_number)
    prs = gh.list_open_prs(head=head_branch)
    if not prs and head_sha and SHA_RE.fullmatch(head_sha):
        return Decision(BLOCK_KIND, f"分支 {head_branch} 没有开放 PR，跳过该事件", head_sha=head_sha)
    if len(prs) != 1:
        raise GhError(f"按 head 分支 {head_branch} 找到 {len(prs)} 个开放 PR，无法唯一确定")
    return prs[0]


def run_single(gh, config, pr_number=None, head_branch=None, head_sha=None, dry_run=False):
    if pr_number is None and not head_branch:
        raise GhError("必须提供 PR 编号或 head 分支")
    pr = _locate_pr(gh, pr_number, head_branch, head_sha)
    if isinstance(pr, Decision):
        return pr
    return process_pr(gh, config, pr, expected_sha=head_sha, dry_run=dry_run)


def run_reconcile(gh, config, dry_run=False):
    """扫描所有开放 PR；单个 PR 的 gh 错误不阻断其余 PR。"""
    decisions = []
    for pr in gh.list_open_prs():
        try:
            decisions.append(process_pr(gh, config, pr, expected_sha=None, dry_run=dry_run))
        except Exception as exc:
            decisions.append(
                Decision(
                    kind=ERROR_KIND,
                    reason=str(exc),
                    pr_number=pr.get("number"),
                    head_sha=pr.get("headRefOid"),
                )
            )
    return decisions


def report_decision(decision):
    label = DECISION_LABELS.get(decision.kind, decision.kind)
    number = f"#{decision.pr_number}" if decision.pr_number is not None else "#?"
    line = f"PR {number} head={decision.head_sha or '未知'} 决策={label} 原因={decision.reason}"
    if decision.kind == ERROR_KIND:
        error(line)
    else:
        info(line)
    for name in sorted(decision.checks):
        info(f"  检查 {name}: {decision.checks[name]}")
    if decision.merged:
        success(f"PR {number} 合并后已确认 MERGED（head={decision.head_sha}）")
    elif decision.auto_merge_enabled:
        success(f"PR {number} 已确认原生 auto-merge 登记（head={decision.head_sha}）")


def _md_cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ")


def append_step_summary(decisions):
    """把本轮判定追加到 GITHUB_STEP_SUMMARY；不写任何令牌。"""
    path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not path:
        return
    lines = [
        "## 自动化 PR 合并评估",
        "",
        "| PR | Head SHA | 决策 | 原因 |",
        "| --- | --- | --- | --- |",
    ]
    for decision in decisions:
        number = f"#{decision.pr_number}" if decision.pr_number is not None else "-"
        sha = f"`{decision.head_sha}`" if decision.head_sha else "-"
        label = DECISION_LABELS.get(decision.kind, decision.kind)
        lines.append(f"| {number} | {sha} | {_md_cell(label)} | {_md_cell(decision.reason)} |")
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    except OSError as exc:
        warning(f"写入 GITHUB_STEP_SUMMARY 失败（忽略）: {exc}")


def _parse_bool(value):
    lowered = value.strip().casefold()
    if lowered in {"true", "1", "yes", "on"}:
        return True
    if lowered in {"false", "0", "no", "off"}:
        return False
    raise argparse.ArgumentTypeError(f"需要 true 或 false，得到 {value!r}")


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description="按配置为 Dependabot 登记 auto-merge，并按精确 HEAD 合并内部 PR")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="合并配置路径")
    targets = parser.add_mutually_exclusive_group(required=True)
    targets.add_argument("--pr-number", type=int, help="只评估指定 PR 编号")
    targets.add_argument("--head-branch", help="按 head 分支唯一查找开放 PR")
    targets.add_argument("--reconcile", action="store_true", help="扫描所有开放 PR 并逐个评估")
    parser.add_argument("--head-sha", help="期望的 head SHA；workflow_run 调用方必须提供")
    parser.add_argument(
        "--dry-run",
        type=_parse_bool,
        default=False,
        metavar="true|false",
        help="只判定，不合并、不评论",
    )
    args = parser.parse_args(argv)
    args.head_sha = args.head_sha or None
    if args.reconcile and args.head_sha:
        parser.error("--reconcile 不能与 --head-sha 同时使用")
    if args.head_sha and not SHA_RE.fullmatch(args.head_sha):
        parser.error("--head-sha 必须是 40-64 位小写十六进制提交 SHA")
    return args


def main(argv=None, runner=None):
    """runner 仅供测试注入；生产从环境构造真实 subprocess runner。"""
    args = _parse_args(argv)
    try:
        config = load_config(args.config)
    except MergeConfigError as exc:
        error(str(exc))
        gh_error(f"Dependabot 合并配置错误: {exc}")
        return 1

    gh = Gh(config.repository, runner=runner)
    try:
        if args.reconcile:
            decisions = run_reconcile(gh, config, dry_run=args.dry_run)
        else:
            decisions = [
                run_single(
                    gh,
                    config,
                    pr_number=args.pr_number,
                    head_branch=args.head_branch,
                    head_sha=args.head_sha,
                    dry_run=args.dry_run,
                )
            ]
    except GhError as exc:
        decisions = [
            Decision(
                kind=ERROR_KIND,
                reason=str(exc),
                pr_number=args.pr_number,
                head_sha=args.head_sha,
            )
        ]

    for decision in decisions:
        report_decision(decision)
    append_step_summary(decisions)
    return 1 if any(decision.kind == ERROR_KIND for decision in decisions) else 0


if __name__ == "__main__":
    sys.exit(main())
