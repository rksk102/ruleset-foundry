#!/usr/bin/env python3
"""按白名单策略和当前精确 HEAD 合并受控 PR。

所有受控检查必须绑定精确 HEAD、同一可信 CI run 和当前 attempt。
检查状态矛盾时有限复读；写入前重新读取 PR，过期事件只读退出。
不创建或撤销原生 auto-merge 授权；本 App 的残留旧授权显式失败，交由上线时一次性人工核验处理。

退出码：0 = 合并、已合并、等待或策略拒绝；1 = 配置、API、合并或残留旧授权错误。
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
DECISION_LABELS = {MERGE_KIND: "自动合并", WAIT_KIND: "等待", BLOCK_KIND: "阻塞", ERROR_KIND: "错误"}


class GhError(RuntimeError):
    """gh CLI 调用失败或输出不可解析。"""


class StalePrSnapshotError(GhError):
    """身份复核发现当前 HEAD 已不同于首次评估快照。"""


class InconsistentCheckState(GhError):
    pass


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
class AutomationPolicy:
    head_branch: str
    group: str
    allowed_paths: frozenset[str]


@dataclass(frozen=True)
class MergeConfig:
    repository: str
    base_branch: str
    allowed_authors: frozenset[str]
    automation_author_id: int | None
    automation_prs: tuple[AutomationPolicy, ...]
    allowed_groups: tuple[str, ...]
    required_checks: tuple[str, ...]

    @property
    def configured_check_names(self):
        names = {name.casefold() for name in self.required_checks}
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
    base_ref_name: str = ""
    base_sha: str = ""
    group: str = ""
    automation: bool = False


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
    """校验并规范化配置映射；已删除的检查语义必须显式迁移，不得静默忽略。"""
    if not isinstance(data, dict):
        raise MergeConfigError("配置文件顶层必须是映射")
    if "optional_checks" in data:
        raise MergeConfigError("配置项 optional_checks 已不再支持，请把必需检查加入 required_checks")
    repository = _config_str(data, "repository")
    if not REPOSITORY_RE.fullmatch(repository):
        raise MergeConfigError(f"repository 必须是 owner/repo 形式: {repository}")
    automation_prs = _automation_prs(data.get("automation_prs"))
    if "automation_actor" in data:
        raise MergeConfigError("配置项 automation_actor 已迁移为 automation_author_id")
    if automation_prs or "automation_author_id" in data:
        automation_author_id = data.get("automation_author_id")
        if type(automation_author_id) is not int or automation_author_id <= 0:
            raise MergeConfigError("配置项 automation_author_id 必须是正整数 Bot 用户 ID")
    else:
        automation_author_id = None
    return MergeConfig(
        repository=repository,
        base_branch=_config_str(data, "base_branch"),
        allowed_authors=frozenset(_config_str_list(data, "allowed_authors")),
        automation_author_id=automation_author_id,
        automation_prs=automation_prs,
        allowed_groups=_config_str_list(data, "allowed_groups"),
        required_checks=_config_str_list(data, "required_checks"),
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

    def automation_author(self, number, expected_head_sha):
        if type(number) is not int or number <= 0:
            raise GhError("身份读取必须绑定有效的 PR 编号")
        data = self._json(
            ["api", f"repos/{self.repository}/pulls/{number}", "--method", "GET"]
        )
        if not isinstance(data, dict) or type(data.get("number")) is not int or data["number"] != number:
            raise GhError(f"PR #{number} 身份响应未绑定同一 PR 编号")
        head = data.get("head")
        head_sha = head.get("sha") if isinstance(head, dict) else None
        if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
            raise GhError(f"PR #{number} 身份响应缺少有效 HEAD SHA")
        if head_sha != expected_head_sha:
            raise StalePrSnapshotError(
                f"PR #{number} 身份复核时 HEAD 已变化，期望 {expected_head_sha}，当前 {head_sha}"
            )
        user = data.get("user")
        if not isinstance(user, dict):
            raise GhError(f"PR #{number} 身份响应缺少作者对象")
        author_id = user.get("id")
        author_type = user.get("type")
        if type(author_id) is not int or author_id <= 0 or not isinstance(author_type, str):
            raise GhError(f"PR #{number} 身份响应缺少有效的作者 ID 或类型")
        return author_id, author_type

    def list_open_prs(self, head=None, *, fields=PR_VIEW_FIELDS):
        cmd = [
            "pr",
            "list",
            "--repo",
            self.repository,
            "--state",
            "open",
            "--json",
            ",".join(fields),
            "--limit",
            str(LIST_LIMIT),
        ]
        if head:
            cmd.extend(["--head", head])
        data = self._json(cmd)
        if not isinstance(data, list):
            raise GhError("gh pr list 输出不是列表")
        return [pr for pr in data if isinstance(pr, dict)]

    def merge_pr(self, number, sha):
        if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
            raise GhError(f"拒绝合并 PR #{number}：head SHA 非法（{sha!r}）")
        data = self._json(
            [
                "api", f"repos/{self.repository}/pulls/{number}/merge", "-X", "PUT",
                "-f", f"sha={sha}", "-f", "merge_method=merge",
            ]
        )
        if data.get("merged") is not True:
            raise GhError(f"PR #{number} 的服务端合并未成功: {data.get('message', '未知原因')}")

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


def evaluate_checks(states, config):
    """返回 (kind, reason)；required 缺失/pending 为 wait，失败为 block。"""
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
    if reasons:
        return None, sorted(reasons)[0]
    for job_id, entry in entries:
        if _entry_state(entry) == "pending" and str(entry.get("conclusion")).lower() == "success":
            raise InconsistentCheckState(
                f"CI run {run_id} attempt {attempt} job {job_id}（{_entry_name(entry)}）"
                f"状态为 {entry.get('status')!r} 但结论为 success"
            )
    if evaluate_checks(states, config)[0] != PASS_KIND:
        detail = evaluate_checks(states, config)[1]
        return None, f"最新可信 CI run 的必需检查未全部通过: {detail}"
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
        ):
            return None, f"{name} 未在当前 CI attempt 中完成并通过来源核验"
        if job.get("status") != "completed" and job.get("conclusion") == "success":
            raise InconsistentCheckState(
                f"CI run {run_id} attempt {attempt} job {job['id']}（{name}）"
                f"状态为 {job.get('status')!r} 但结论为 success"
            )
        if job.get("status") != "completed" or job.get("conclusion") != "success":
            return None, f"{name} 未在当前 CI attempt 中完成并通过来源核验"
        required_jobs.add(name)
    if required_jobs != set(config.required_checks):
        return None, "当前 CI attempt 缺少必需 job"
    return run_id, ""


def evaluate_pr(
    pr, config, expected_sha=None, *,
    load_checks=None, load_changed_files=None, load_automation_author=None,
):
    if not isinstance(pr, dict):
        raise GhError("gh 返回的 PR 数据不是对象")
    number = pr.get("number")
    head_sha = pr.get("headRefOid")
    observed_states = rollup_states(pr.get("statusCheckRollup"), config)
    automation = next((policy for policy in config.automation_prs if policy.head_branch == pr.get("headRefName")), None)

    def decide(kind, reason, **kwargs):
        return Decision(
            kind=kind,
            reason=reason,
            pr_number=number,
            head_sha=head_sha,
            checks=dict(observed_states),
            automation=automation is not None and pr.get("state") == "OPEN",
            base_ref_name=pr.get("baseRefName", ""),
            base_sha=pr.get("baseRefOid", ""),
            **kwargs,
        )

    state = pr.get("state")
    if state == "MERGED":
        return decide(MERGE_KIND, "PR 已合并，幂等成功（不重复合并/评论）", already_merged=True)
    if state != "OPEN":
        return decide(BLOCK_KIND, f"PR 状态为 {state}，非 OPEN")

    def stale_wait(reason):
        return decide(WAIT_KIND, reason)

    base = pr.get("baseRefName")
    if base != config.base_branch:
        return decide(BLOCK_KIND, f"base 分支 {base} 不是 {config.base_branch}")

    same_repo, repo_reason = _same_repository(pr, config.repository)
    if not same_repo:
        return decide(BLOCK_KIND, repo_reason)

    if expected_sha is not None and head_sha != expected_sha:
        return decide(WAIT_KIND, f"过期事件: head SHA 已变化，期望 {expected_sha}，当前 {head_sha}；不修改当前授权")

    if pr.get("isDraft"):
        return decide(BLOCK_KIND, "PR 仍为 Draft")

    auto_merge = pr.get("autoMergeRequest")
    if auto_merge is not None:
        if not isinstance(auto_merge, dict):
            raise GhError("原生 auto-merge 请求格式无效")
        if _own_auto_merge_request(pr):
            raise GhError(
                f"PR #{number} 存在本 App 的旧原生 auto-merge 请求；"
                "需人工按当前 HEAD 核验并撤销后重试"
            )
        return decide(BLOCK_KIND, "已存在其他来源或合并策略的原生 auto-merge 请求，拒绝接管")

    if pr.get("reviewDecision") == "CHANGES_REQUESTED":
        return decide(BLOCK_KIND, "审查状态为 CHANGES_REQUESTED")

    branch = pr.get("headRefName")
    author_data = pr.get("author")
    author = author_data.get("login") if isinstance(author_data, dict) else None
    if automation is None:
        allowed_actors = {actor.removeprefix("app/") for actor in config.allowed_authors}
        normalized_author = author.removeprefix("app/") if isinstance(author, str) else author
        if normalized_author not in allowed_actors:
            return decide(BLOCK_KIND, f"作者 {author} 不在允许列表")
        group, branch_reason = allowed_group(branch, config.allowed_groups)
        if group is None:
            return decide(BLOCK_KIND, branch_reason)
    else:
        group = automation.group

    if not isinstance(head_sha, str) or not SHA_RE.fullmatch(head_sha):
        return decide(BLOCK_KIND, f"无法确认有效 head SHA（{head_sha!r}），拒绝无绑定合并")

    if automation is not None:
        if load_automation_author is None:
            raise GhError("内部自动化 PR 缺少身份核验入口")
        try:
            author_id, author_type = load_automation_author()
        except StalePrSnapshotError as exc:
            return stale_wait(str(exc))
        if author_id != config.automation_author_id or author_type != "Bot":
            return decide(
                BLOCK_KIND,
                f"自动化 PR 作者身份不是目标 Bot（id={author_id}，type={author_type}）",
            )
        changed_files = load_changed_files() if load_changed_files is not None else ()
        if not changed_files or any(path not in automation.allowed_paths for path in changed_files):
            return decide(BLOCK_KIND, f"自动化 PR 文件超出 {automation.head_branch} 的白名单")

    mergeable = pr.get("mergeable")
    if mergeable == "CONFLICTING":
        return decide(BLOCK_KIND, "mergeable=CONFLICTING，存在冲突")
    if mergeable not in ("MERGEABLE", "UNKNOWN"):
        return decide(WAIT_KIND, f"mergeable={mergeable}，暂不能合并")

    rollup, source_reason = load_checks() if load_checks is not None else ((), "")
    verified_states = rollup_states(rollup, config)
    check_kind, check_reason = evaluate_checks(verified_states, config)
    if check_kind != PASS_KIND:
        return decide(check_kind, check_reason)
    if source_reason:
        return decide(WAIT_KIND, source_reason)
    return decide(
        MERGE_KIND, f"满足合并条件（分支 {branch}，分组 {group}，head {head_sha}）",
        group=group,
    )


def _own_auto_merge_request(pr):
    request = pr.get("autoMergeRequest") if isinstance(pr, dict) else None
    if not isinstance(request, dict) or request.get("mergeMethod") != "MERGE":
        return False
    enabled_by = request.get("enabledBy")
    return isinstance(enabled_by, dict) and enabled_by.get("login") in BOT_ACTORS


def merge_current_pr(gh, decision):
    current = gh.view_pr(decision.pr_number)
    if current.get("headRefOid") != decision.head_sha:
        raise GhError(f"PR #{decision.pr_number} 写入前 HEAD 已变化")
    if current.get("baseRefName") != decision.base_ref_name:
        raise GhError(f"PR #{decision.pr_number} 写入前 base 分支已变化")
    if current.get("baseRefOid") != decision.base_sha:
        raise GhError(f"PR #{decision.pr_number} 写入前 base SHA 已变化")
    if _own_auto_merge_request(current):
        raise GhError(f"PR #{decision.pr_number} 写入前仍存在本 App 的旧原生 auto-merge 请求")
    merge_error = None
    try:
        gh.merge_pr(decision.pr_number, decision.head_sha)
    except GhError as exc:
        merge_error = exc
    try:
        fresh = gh.view_pr(decision.pr_number)
    except GhError as read_exc:
        if merge_error is not None:
            raise GhError(f"{merge_error}；合并后回读失败: {read_exc}") from merge_error
        raise
    if fresh.get("state") == "MERGED" and fresh.get("headRefOid") == decision.head_sha:
        decision.merged = True
        return
    if merge_error is not None:
        raise GhError(f"{merge_error}；回读未确认精确 HEAD 的 MERGED") from merge_error
    raise GhError(f"PR #{decision.pr_number} 服务端合并后未确认精确 HEAD 的 MERGED")


def _load_verified_checks(gh, config, pr):
    for delay in (2, 4, None):
        rollup = gh.trusted_check_runs(pr["headRefOid"])
        try:
            run_id, source_reason = _trusted_ci_run(gh, rollup, config, pr)
            break
        except InconsistentCheckState as exc:
            if delay is None:
                raise
            warning(f"{exc}，{delay} 秒后复核")
            time.sleep(delay)
    if run_id is not None:
        rollup = [
            entry for entry in rollup
            if (job_ref := _actions_job_ref(entry, config.repository)) and job_ref[0] == run_id
        ]
        return rollup, ""
    # 合并器只绑定当前 CI 完成事件，不监听不可信的第三方检查。
    candidates = {
        job_ref[0]
        for entry in rollup
        if _entry_name(entry) in config.required_checks
        and entry.get("head_sha") == pr["headRefOid"]
        and (job_ref := _actions_job_ref(entry, config.repository)) is not None
    }
    for candidate in sorted(candidates):
        run = gh.workflow_run(candidate)
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            continue
        if run.get("event") != "pull_request" or run.get("path") != CI_WORKFLOW_PATH or run.get("name") != "CI":
            continue
        if not _matches_run_pr(run, pr) or run.get("head_branch") != pr["headRefName"]:
            continue
        raise GhError(f"可信 CI run {candidate} 已成功，但必需检查无法核验: {source_reason}")
    return rollup, source_reason


def process_pr(gh, config, pr, expected_sha=None, dry_run=False):
    automation = next((policy for policy in config.automation_prs if policy.head_branch == pr.get("headRefName")), None)
    number = pr.get("number")
    if type(number) is not int or number <= 0:
        raise GhError("PR 编号无效，拒绝无绑定评估")
    decision = evaluate_pr(
        pr,
        config,
        expected_sha=expected_sha,
        load_checks=lambda: _load_verified_checks(gh, config, pr),
        load_automation_author=(
            (lambda: gh.automation_author(number, pr["headRefOid"]))
            if automation is not None else None
        ),
        load_changed_files=(
            (lambda: gh.changed_files(pr.get("baseRefOid"), pr.get("headRefOid")))
            if automation is not None else None
        ),
    )
    if decision.kind != MERGE_KIND or decision.already_merged:
        return decision
    if dry_run:
        decision.reason = f"{decision.reason}；dry-run 不执行合并"
        return decision
    try:
        merge_current_pr(gh, decision)
    except GhError as exc:
        raise GhError(f"PR #{decision.pr_number} head={decision.head_sha}: {exc}") from exc
    return decision


def _locate_pr(gh, pr_number, head_branch, head_sha):
    if pr_number is not None:
        pr = gh.view_pr(pr_number)
        if not isinstance(pr, dict) or pr.get("number") != pr_number:
            raise GhError("PR 查询响应未绑定请求编号")
        return pr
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


def reconciliation_targets(gh, config):
    prs = gh.list_open_prs(fields=(
        "number", "isDraft", "baseRefName", "author", "headRepository", "headRepositoryOwner",
        "headRefName", "headRefOid",
    ))
    if len(prs) >= LIST_LIMIT:
        raise GhError("定时复核的开放 PR 列表达到上限")
    targets = []
    internal_branches = {policy.head_branch for policy in config.automation_prs}
    for pr in prs:
        if pr.get("isDraft") or pr.get("baseRefName") != config.base_branch:
            continue
        if not _same_repository(pr, config.repository)[0]:
            continue
        branch = pr.get("headRefName")
        author_data = pr.get("author")
        author = author_data.get("login") if isinstance(author_data, dict) else None
        if branch in internal_branches:
            if author not in BOT_ACTORS:
                continue
        elif author not in config.allowed_authors or not allowed_group(branch, config.allowed_groups)[0]:
            continue
        number, head = pr.get("number"), pr.get("headRefOid")
        if type(number) is not int or number <= 0 or not isinstance(head, str) or not SHA_RE.fullmatch(head):
            raise GhError("定时复核候选缺少有效的 PR 编号或 HEAD")
        targets.append({"number": number, "head": head})
    return targets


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
    parser = argparse.ArgumentParser(description="按白名单策略和当前精确 HEAD 合并受控 PR")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="合并配置路径")
    targets = parser.add_mutually_exclusive_group(required=True)
    targets.add_argument("--pr-number", type=int, help="只评估指定 PR 编号")
    targets.add_argument("--head-branch", help="按 head 分支唯一查找开放 PR")
    targets.add_argument("--list-targets", action="store_true", help="只读列出定时复核的 PR 和 HEAD")
    parser.add_argument("--head-sha", help="期望的 head SHA；workflow_run 调用方必须提供")
    parser.add_argument(
        "--dry-run",
        type=_parse_bool,
        default=False,
        metavar="true|false",
        help="只判定，不执行合并",
    )
    args = parser.parse_args(argv)
    args.head_sha = args.head_sha or None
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
        if args.list_targets:
            print(json.dumps(reconciliation_targets(gh, config), separators=(",", ":")))
            return 0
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
    return 1 if any(
        decision.kind == ERROR_KIND
        or (decision.kind == BLOCK_KIND and decision.automation and not args.dry_run)
        for decision in decisions
    ) else 0


if __name__ == "__main__":
    sys.exit(main())
