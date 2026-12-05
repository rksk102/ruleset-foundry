import copy
import json
import subprocess

import dependency_merge as dm
import pytest
import yaml

REPO = "rksk102/ruleset-foundry"
SHA = "a" * 40
OTHER_SHA = "b" * 40
NESTED_BRANCH = "dependabot/uv/project/python-dependencies-1234abcd"
MAJOR_BRANCH = "dependabot/uv/project/python-dependencies-major-1234abcd"

CONFIG_DATA = {
    "repository": REPO,
    "base_branch": "main",
    "allowed_authors": ["app/dependabot", "dependabot[bot]"],
    "allowed_groups": ["python-dependencies", "python-dependencies-major", "github-actions", "github-actions-major"],
    "required_checks": [
        "lint",
        "test",
        "依赖审查",
        "内核冒烟",
        "工作流静态检查",
        "禁止提交生成产物",
    ],
    "optional_checks": [
        {"name": "Analyze (python)"},
        {"name": "Analyze (actions)"},
        {"name": "CodeQL", "allow_conclusions": ["SKIPPED", "NEUTRAL"]},
    ],
}
CONFIG = dm.parse_config(CONFIG_DATA)


def check(name, conclusion="SUCCESS", status="COMPLETED", app_id=15368, run_id=101, job_id=1001):
    if job_id == 1001 and run_id is not None:
        job_id += (run_id - 101) * 100
    entry = {
        "__typename": "CheckRun",
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "head_sha": SHA,
        "app": {"id": app_id} if app_id is not None else None,
    }
    if run_id is not None and job_id is not None:
        entry["details_url"] = f"https://github.com/{REPO}/actions/runs/{run_id}/job/{job_id}"
    return entry


def status_context(name, state):
    return {"__typename": "StatusContext", "context": name, "state": state}


def default_checks():
    entries = [check(name) for name in CONFIG_DATA["required_checks"]]
    entries.append(check("Analyze (python)"))
    entries.append(check("Analyze (actions)"))
    entries.append(check("CodeQL", conclusion="SKIPPED"))
    # 审查类机器人失败不应影响合并。
    entries.append(check("CodeRabbit", conclusion="FAILURE"))
    return entries


def make_pr(number=40, **overrides):
    pr = {
        "number": number,
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "author": {"login": "dependabot[bot]"},
        "headRepository": {"name": "ruleset-foundry"},
        "headRepositoryOwner": {"login": "rksk102"},
        "headRefName": NESTED_BRANCH,
        "headRefOid": SHA,
        "autoMergeRequest": None,
        "mergeable": "MERGEABLE",
        "reviewDecision": None,
        "statusCheckRollup": [
            {
                **check(
                    item["name"],
                    conclusion=item.get("conclusion"),
                    status=item.get("status"),
                    run_id=100 + number,
                    job_id=1000 + number * 100 + index,
                ),
                "head_sha": overrides.get("headRefOid", SHA),
            }
            for index, item in enumerate(default_checks())
        ],
        "url": f"https://github.com/{REPO}/pull/{number}",
    }
    pr.update(overrides)
    return pr


def replace_check(pr, name, entry):
    pr["statusCheckRollup"] = [
        item for item in pr["statusCheckRollup"] if (item.get("name") or item.get("context")) != name
    ]
    if entry is not None:
        pr["statusCheckRollup"].append(entry)


def _flag(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def workflow_jobs(pr, run_id, attempt=1):
    jobs = []
    for entry in pr["statusCheckRollup"]:
        details_url = entry.get("details_url", "")
        if f"/actions/runs/{run_id}/job/" not in details_url:
            continue
        jobs.append({
            "id": int(details_url.rsplit("/", 1)[1]),
            "run_id": run_id,
            "run_attempt": attempt,
            "head_sha": pr["headRefOid"],
            "name": entry["name"],
            "status": (entry.get("status") or "").lower(),
            "conclusion": (entry.get("conclusion") or "").lower() or None,
        })
    return jobs


class FakeGh:
    """gh 命令边界替身；只实现本模块用到的调用，不访问网络。"""

    def __init__(self, prs=(), comments=None, check_pages=None, run_overrides=None, job_pages=None):
        self.prs = {int(pr["number"]): copy.deepcopy(pr) for pr in prs}
        self.check_pages = check_pages
        self.run_overrides = run_overrides or {}
        self.job_pages = {} if job_pages is None else job_pages
        self.comments = {int(number): list(bodies) for number, bodies in (comments or {}).items()}
        self.calls = []
        self.failures = []

    def fail_when(self, predicate):
        self.failures.append(predicate)

    def __call__(self, cmd, timeout=None):
        cmd = list(cmd)
        self.calls.append((cmd, timeout))
        for predicate in self.failures:
            if predicate(cmd):
                raise dm.GhError("注入的 gh 失败")
        if cmd[:2] == ["pr", "view"]:
            return self._view(cmd)
        if cmd[:2] == ["pr", "list"]:
            return self._list(cmd)
        if cmd[:2] == ["pr", "merge"]:
            return self._merge(cmd)
        if cmd[:2] == ["pr", "comment"]:
            return self._comment(cmd)
        if cmd[0] == "api":
            return self._api(cmd)
        raise AssertionError(f"未预期的 gh 调用: {cmd}")

    def _api(self, cmd):
        endpoint = cmd[1]
        if "/commits/" in endpoint and endpoint.endswith("/check-runs"):
            pr = next((pr for pr in self.prs.values() if f"/{pr['headRefOid']}/" in endpoint), None)
            checks = pr["statusCheckRollup"] if pr is not None else []
            pages = self.check_pages if self.check_pages is not None else [checks]
            rest_pages = [
                [
                    {
                        **entry,
                        "status": entry.get("status", "completed").lower(),
                        "conclusion": (entry.get("conclusion") or entry.get("state") or "").lower() or None,
                    }
                    for entry in page
                ]
                for page in pages
            ]
            return json.dumps([{"total_count": len(checks), "check_runs": page} for page in rest_pages])
        if "/actions/runs/" in endpoint:
            run_path = endpoint.split("/actions/runs/", 1)[1].split("/")
            run_id = int(run_path[0])
            pr = next(
                (pr for pr in self.prs.values() if f"actions/runs/{run_id}/" in str(pr["statusCheckRollup"])),
                None,
            )
            if len(run_path) > 1:
                assert run_path[1] == "attempts" and run_path[3:] == ["jobs"]
                assert "--paginate" in cmd and "--slurp" in cmd
                attempt = int(run_path[2])
                if attempt in self.job_pages:
                    return json.dumps(self.job_pages[attempt])
                jobs = workflow_jobs(pr, run_id) if pr is not None and attempt == 1 else []
                return json.dumps([{"total_count": len(jobs), "jobs": jobs}])
            pull_requests = [] if pr is None else [{
                "number": pr["number"],
                "base": {"ref": pr["baseRefName"]},
                "head": {"ref": pr["headRefName"], "sha": pr["headRefOid"]},
            }]
            return json.dumps({
                "id": run_id,
                "head_sha": pr["headRefOid"] if pr is not None else SHA,
                "head_branch": pr["headRefName"] if pr is not None else NESTED_BRANCH,
                "path": ".github/workflows/ci.yml",
                "name": "CI",
                "event": "pull_request",
                "status": "completed",
                "conclusion": "success",
                "run_attempt": 1,
                "pull_requests": pull_requests,
                **self.run_overrides,
            })
        raise AssertionError(f"未预期的 API 调用: {cmd}")

    def _view(self, cmd):
        number = int(cmd[2])
        fields = _flag(cmd, "--json").split(",")
        if fields == ["comments"]:
            bodies = self.comments.get(number, [])
            return json.dumps({"comments": [{"body": body} for body in bodies]})
        if number not in self.prs:
            raise dm.GhError(f"PR #{number} 不存在")
        return json.dumps(copy.deepcopy(self.prs[number]))

    def _list(self, cmd):
        head = _flag(cmd, "--head") if "--head" in cmd else None
        prs = [
            copy.deepcopy(pr)
            for pr in self.prs.values()
            if pr["state"] == "OPEN" and (head is None or pr["headRefName"] == head)
        ]
        return json.dumps(prs)

    def _merge(self, cmd):
        number = int(cmd[2])
        sha = _flag(cmd, "--match-head-commit")
        pr = self.prs[number]
        if pr["headRefOid"] != sha:
            raise dm.GhError(f"match-head-commit 不匹配: {sha} != {pr['headRefOid']}")
        pr["state"] = "MERGED"
        pr["mergeCommit"] = {"oid": "c" * 40}
        return ""

    def _comment(self, cmd):
        number = int(cmd[2])
        self.comments.setdefault(number, []).append(_flag(cmd, "--body"))
        return ""


def run_pr(pr, *, config=CONFIG, dry_run=True, expected_sha=None, use_branch=False):
    fake = FakeGh([pr])
    gh = dm.Gh(REPO, runner=fake)
    if use_branch:
        decision = dm.run_single(
            gh,
            config,
            head_branch=pr["headRefName"],
            head_sha=expected_sha,
            dry_run=dry_run,
        )
    else:
        decision = dm.run_single(
            gh,
            config,
            pr_number=pr["number"],
            head_sha=expected_sha,
            dry_run=dry_run,
        )
    return decision, fake


def merge_calls(fake):
    return [cmd for cmd, _timeout in fake.calls if cmd[:2] == ["pr", "merge"]]


def comment_calls(fake):
    return [cmd for cmd, _timeout in fake.calls if cmd[:2] == ["pr", "comment"]]


def write_config(work_dir, data=None):
    path = work_dir / "dependency-merge.yml"
    path.write_text(
        yaml.safe_dump(CONFIG_DATA if data is None else data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


def test_pr40_like_eligible_pr_is_dry_run_merge():
    decision, fake = run_pr(make_pr())

    assert decision.kind == dm.MERGE_KIND
    assert decision.merged is False
    assert decision.head_sha == SHA
    assert decision.checks["CodeQL"] == "skipped"
    assert "CodeRabbit" not in decision.checks
    assert merge_calls(fake) == []
    assert comment_calls(fake) == []


def test_real_merge_uses_plain_merge_and_exact_head_sha():
    decision, fake = run_pr(make_pr(), dry_run=False)

    assert decision.kind == dm.MERGE_KIND
    assert decision.merged is True
    assert merge_calls(fake) == [
        ["pr", "merge", "40", "--repo", REPO, "--merge", "--match-head-commit", SHA]
    ]
    assert fake.prs[40]["state"] == "MERGED"


def test_successful_merge_comment_contains_head_marker():
    decision, fake = run_pr(make_pr(), dry_run=False)

    bodies = fake.comments[40]
    assert len(bodies) == 1
    body = bodies[0]
    assert body.startswith("<!-- ruleset-deps-merger:head-sha=")
    assert "### ruleset-deps-merger 已合并" in body
    assert "`main` 的必需检查已通过" in body
    assert "`python-dependencies`" in body
    assert f"`{SHA[:12]}`" in body
    assert decision.merged is True


def test_existing_head_marker_comment_is_deduplicated():
    marker_body = f"{dm.COMMENT_MARKER.format(sha=SHA)}\n旧评论"
    fake = FakeGh([make_pr()], comments={40: [marker_body]})
    gh = dm.Gh(REPO, runner=fake)

    decision = dm.run_single(gh, CONFIG, pr_number=40, dry_run=False)

    assert decision.merged is True
    assert fake.comments[40] == [marker_body]
    assert comment_calls(fake) == []


def test_comment_failure_only_warns_after_confirmed_merge():
    fake = FakeGh([make_pr()])
    fake.fail_when(lambda cmd: cmd[:2] == ["pr", "comment"])
    gh = dm.Gh(REPO, runner=fake)

    decision = dm.run_single(gh, CONFIG, pr_number=40, dry_run=False)

    assert decision.kind == dm.MERGE_KIND
    assert decision.merged is True
    assert fake.prs[40]["state"] == "MERGED"


def test_foreign_check_run_cannot_satisfy_required_check():
    pr = make_pr()
    replace_check(pr, "test", check("test", app_id=999))

    decision, fake = run_pr(pr)

    assert decision.kind == dm.WAIT_KIND
    assert "test 来源不可信" in decision.reason
    assert merge_calls(fake) == []


def test_checks_from_other_head_cannot_satisfy_current_pr():
    pr = make_pr()
    replace_check(pr, "test", {**check("test"), "head_sha": OTHER_SHA})

    decision, _fake = run_pr(pr)

    assert decision.kind == dm.WAIT_KIND
    assert "test 不属于当前 head" in decision.reason


def test_required_checks_must_belong_to_the_same_ci_run():
    pr = make_pr()
    replace_check(pr, "test", check("test", run_id=102, job_id=2002))

    decision, _fake = run_pr(pr)

    assert decision.kind == dm.WAIT_KIND
    assert "必需检查不属于同一 CI run" in decision.reason


def test_latest_complete_successful_run_is_selected():
    pr = make_pr()
    # 默认完整成功 run 140 之外，再添加完整成功 run 139。
    pr["statusCheckRollup"].extend(
        check(name, run_id=139, job_id=13901 + i) for i, name in enumerate(CONFIG.required_checks)
    )

    decision, fake = run_pr(pr)

    assert decision.kind == dm.MERGE_KIND
    assert any(cmd[1].endswith("/actions/runs/140") for cmd, _timeout in fake.calls if cmd[0] == "api")


def test_old_failure_does_not_block_new_successful_run():
    pr = make_pr()
    pr["statusCheckRollup"].append(check("test", conclusion="FAILURE", run_id=139, job_id=13999))

    decision, _fake = run_pr(pr)

    assert decision.kind == dm.MERGE_KIND


def test_new_failure_cannot_be_hidden_by_old_success():
    pr = make_pr()
    replace_check(pr, "test", check("test", conclusion="FAILURE"))
    pr["statusCheckRollup"].extend(
        check(name, run_id=139, job_id=13901 + i) for i, name in enumerate(CONFIG.required_checks)
    )

    decision, _fake = run_pr(pr)

    assert decision.kind == dm.BLOCK_KIND
    assert "test failure" in decision.reason


def test_checks_are_read_from_all_paginated_pages():
    pr = make_pr()
    checks = pr["statusCheckRollup"]
    fake = FakeGh([pr], check_pages=[checks[:1], checks[1:]])
    gh = dm.Gh(REPO, runner=fake)

    decision = dm.run_single(gh, CONFIG, pr_number=40, dry_run=True)

    assert decision.kind == dm.MERGE_KIND
    command = next(cmd for cmd, _timeout in fake.calls if cmd[0] == "api" and "/check-runs" in cmd[1])
    assert "--paginate" in command and "--slurp" in command


def test_completed_pull_request_run_can_merge_using_only_its_current_attempt():
    pr = make_pr()
    jobs = workflow_jobs(pr, 140, attempt=2)
    fake = FakeGh(
        [pr],
        run_overrides={"run_attempt": 2},
        job_pages={2: [
            {"total_count": len(jobs), "jobs": jobs[:1]},
            {"total_count": len(jobs), "jobs": jobs[1:]},
        ]},
    )
    gh = dm.Gh(REPO, runner=fake)

    decision = dm.run_single(gh, CONFIG, pr_number=40)

    assert decision.merged is True
    job_calls = [cmd for cmd, _timeout in fake.calls if cmd[0] == "api" and cmd[1].endswith("/jobs")]
    assert [call[1] for call in job_calls] == [f"repos/{REPO}/actions/runs/140/attempts/2/jobs"]


@pytest.mark.parametrize(
    "override",
    [
        {"pull_requests": []},
        {"pull_requests": [{"number": 41, "base": {"ref": "main"}, "head": {"ref": NESTED_BRANCH, "sha": SHA}}]},
        {"pull_requests": [{"number": 40, "base": {"ref": "other"}, "head": {"ref": NESTED_BRANCH, "sha": SHA}}]},
        {"pull_requests": [{"number": 40, "base": {"ref": "main"}, "head": {"ref": NESTED_BRANCH, "sha": OTHER_SHA}}]},
        {"pull_requests": [
            {"number": 40, "base": {"ref": "main"}, "head": {"ref": NESTED_BRANCH, "sha": SHA}},
            {"number": 41, "base": {"ref": "main"}, "head": {"ref": NESTED_BRANCH, "sha": SHA}},
        ]},
        {"head_branch": "main"},
        {"event": "push"},
        {"run_attempt": True},
        {"run_attempt": 0},
        {"status": "in_progress"},
        {"conclusion": "failure"},
    ],
    ids=[
        "no-target", "wrong-pr", "wrong-base", "wrong-pr-head", "multiple-targets",
        "wrong-head-branch", "push", "boolean-attempt", "zero-attempt",
        "in-progress", "failed-run",
    ],
)
def test_run_for_wrong_pr_or_without_completed_success_does_not_merge(override):
    fake = FakeGh([make_pr()], run_overrides=override)
    gh = dm.Gh(REPO, runner=fake)

    decision = dm.run_single(gh, CONFIG, pr_number=40)

    assert decision.kind == dm.WAIT_KIND
    assert merge_calls(fake) == []
    assert comment_calls(fake) == []


@pytest.mark.parametrize(
    "override",
    [
        {"run_id": 139},
        {"run_attempt": 1},
        {"id": 9999},
        {"head_sha": OTHER_SHA},
        {"status": "in_progress"},
        {"conclusion": "failure"},
        {"name": "unrelated"},
    ],
    ids=["other-run", "old-attempt", "unmatched-id", "other-head", "running-job", "failed-job", "missing-job"],
)
def test_successful_check_cannot_replace_matching_successful_attempt_job(override):
    pr = make_pr()
    jobs = workflow_jobs(pr, 140, attempt=2)
    jobs[0].update(override)
    fake = FakeGh(
        [pr], run_overrides={"run_attempt": 2},
        job_pages={2: [{"total_count": len(jobs), "jobs": jobs}]},
    )
    gh = dm.Gh(REPO, runner=fake)

    decision = dm.run_single(gh, CONFIG, pr_number=40)

    assert decision.kind == dm.WAIT_KIND
    assert merge_calls(fake) == []
    assert comment_calls(fake) == []


def test_incomplete_jobs_pagination_stops_merge_even_when_first_page_has_all_required_jobs():
    pr = make_pr()
    jobs = workflow_jobs(pr, 140)
    total_count = len(jobs) + 1
    fake = FakeGh([pr], job_pages={1: [
        {"total_count": total_count, "jobs": jobs},
        {"total_count": total_count, "jobs": []},
    ]})
    gh = dm.Gh(REPO, runner=fake)

    with pytest.raises(dm.GhError, match="jobs API"):
        dm.run_single(gh, CONFIG, pr_number=40)

    assert merge_calls(fake) == []


@pytest.mark.parametrize("suffix", ["/runs/140", "/attempts/1/jobs"], ids=["run-api", "jobs-pagination"])
def test_workflow_query_failure_stops_merge(suffix):
    fake = FakeGh([make_pr()])
    fake.fail_when(lambda cmd: cmd[0] == "api" and cmd[1].endswith(suffix))
    gh = dm.Gh(REPO, runner=fake)

    with pytest.raises(dm.GhError, match="注入的 gh 失败"):
        dm.run_single(gh, CONFIG, pr_number=40)

    assert merge_calls(fake) == []


def test_unexpected_workflow_cannot_satisfy_required_checks():
    pr = make_pr()
    fake = FakeGh([pr], run_overrides={"path": ".github/workflows/other.yml", "name": "Other"})
    gh = dm.Gh(REPO, runner=fake)

    decision = dm.run_single(gh, CONFIG, pr_number=pr["number"], dry_run=True)

    assert decision.kind == dm.WAIT_KIND
    assert "预期 CI 工作流" in decision.reason


def test_status_context_is_not_a_trusted_check_run_source():
    pr = make_pr()
    replace_check(pr, "test", {**status_context("test", "SUCCESS"), "name": "test", "head_sha": SHA})

    decision, _fake = run_pr(pr)

    assert decision.kind == dm.WAIT_KIND
    assert "test 来源不可信" in decision.reason


@pytest.mark.parametrize(
    ("replacement", "expected_kind", "needle"),
    [
        (None, dm.WAIT_KIND, "test 缺失"),
        (check("test", status="IN_PROGRESS", conclusion=None), dm.WAIT_KIND, "test pending"),
        (check("test", conclusion="FAILURE"), dm.BLOCK_KIND, "test failure"),
    ],
    ids=["missing", "pending", "failure"],
)
def test_required_check_boundaries(replacement, expected_kind, needle):
    pr = make_pr()
    replace_check(pr, "test", replacement)

    decision, fake = run_pr(pr)

    assert decision.kind == expected_kind
    assert needle in decision.reason
    assert merge_calls(fake) == []


@pytest.mark.parametrize(
    ("name", "replacement", "expected_kind", "needle"),
    [
        ("Analyze (python)", None, dm.MERGE_KIND, ""),
        (
            "Analyze (actions)",
            check("Analyze (actions)", status="IN_PROGRESS", conclusion=None, run_id=140, job_id=14098),
            dm.WAIT_KIND,
            "Analyze (actions) pending",
        ),
        (
            "Analyze (python)",
            check("Analyze (python)", conclusion="SKIPPED", run_id=140, job_id=14099),
            dm.BLOCK_KIND,
            "skipped",
        ),
        ("CodeQL", check("CodeQL", conclusion="NEUTRAL"), dm.MERGE_KIND, ""),
    ],
    ids=["absent", "pending", "unallowed-skipped", "codeql-neutral"],
)
def test_optional_check_boundaries(name, replacement, expected_kind, needle):
    pr = make_pr()
    replace_check(pr, name, replacement)

    decision, _fake = run_pr(pr, expected_sha=SHA)

    assert decision.kind == expected_kind
    if needle:
        assert needle in decision.reason


def test_optional_codeql_failure_outside_ci_run_blocks_merge():
    pr = make_pr()
    replace_check(pr, "CodeQL", {
        "__typename": "CheckRun", "name": "CodeQL", "status": "completed", "conclusion": "failure",
        "head_sha": SHA, "app": {"id": 57789}, "details_url": f"https://github.com/{REPO}/runs/777",
    })

    decision, _fake = run_pr(pr)

    assert decision.kind == dm.BLOCK_KIND
    assert "CodeQL failure" in decision.reason


def test_optional_pending_check_outside_ci_run_waits():
    pr = make_pr()
    replace_check(pr, "Analyze (python)", {
        "__typename": "CheckRun", "name": "Analyze (python)", "status": "in_progress", "conclusion": None,
        "head_sha": SHA, "app": {"id": 57789}, "details_url": f"https://github.com/{REPO}/runs/778",
    })

    decision, _fake = run_pr(pr)

    assert decision.kind == dm.WAIT_KIND
    assert "Analyze (python) pending" in decision.reason


def test_all_optional_checks_absent_do_not_block():
    pr = make_pr()
    for name in ("Analyze (python)", "Analyze (actions)", "CodeQL"):
        replace_check(pr, name, None)

    decision, _fake = run_pr(pr)

    assert decision.kind == dm.MERGE_KIND


def test_status_context_cannot_replace_required_ci_check():
    for state, expected in (("SUCCESS", dm.WAIT_KIND), ("PENDING", dm.WAIT_KIND), ("FAILURE", dm.BLOCK_KIND)):
        pr = make_pr()
        replace_check(pr, "test", {**status_context("test", state), "name": "test"})
        decision, _fake = run_pr(pr)
        assert decision.kind == expected


def test_ignored_ai_checks_and_unconfigured_checks_do_not_participate():
    pr = make_pr()
    pr["statusCheckRollup"].extend(
        [
            check("coderabbitai", conclusion="FAILURE"),
            check("sourcery-ai", status="IN_PROGRESS", conclusion=None),
            check("gemini-code-assist", conclusion="FAILURE"),
            check("build", conclusion="FAILURE"),
        ]
    )

    decision, _fake = run_pr(pr)

    assert decision.kind == dm.MERGE_KIND
    assert "build" in decision.checks  # 观察到但不影响判定
    assert "coderabbitai" not in decision.checks


@pytest.mark.parametrize(
    ("override", "expected_kind", "needle"),
    [
        ({"state": "CLOSED"}, dm.BLOCK_KIND, "非 OPEN"),
        ({"author": {"login": "mallory"}}, dm.BLOCK_KIND, "mallory"),
        ({"baseRefName": "develop"}, dm.BLOCK_KIND, "develop"),
        ({"isDraft": True}, dm.BLOCK_KIND, "Draft"),
        ({"headRepositoryOwner": {"login": "someone-else"}}, dm.BLOCK_KIND, "fork"),
        ({"headRepository": {"name": "other-repo"}}, dm.BLOCK_KIND, "fork"),
        ({"headRepository": None}, dm.BLOCK_KIND, "fork"),
        ({"autoMergeRequest": {"enabledBy": {"login": "dependabot[bot]"}}}, dm.BLOCK_KIND, "auto-merge"),
        ({"reviewDecision": "CHANGES_REQUESTED"}, dm.BLOCK_KIND, "CHANGES_REQUESTED"),
        ({"headRefName": "dependabot/uv/requests/unknown-group"}, dm.BLOCK_KIND, "unknown-group"),
        ({"headRefName": "dependabot/uv/requests/security"}, dm.BLOCK_KIND, "security"),
        ({"mergeable": "UNKNOWN"}, dm.WAIT_KIND, "UNKNOWN"),
        ({"mergeable": "CONFLICTING"}, dm.BLOCK_KIND, "CONFLICTING"),
        ({"headRefOid": "not-a-sha"}, dm.BLOCK_KIND, "head SHA"),
    ],
    ids=[
        "closed",
        "author",
        "base",
        "draft",
        "fork-owner",
        "fork-repo",
        "deleted-fork",
        "native-auto-merge",
        "changes-requested",
        "ungrouped",
        "security",
        "unknown-mergeable",
        "conflicting",
        "invalid-head-sha",
    ],
)
def test_metadata_gates(override, expected_kind, needle):
    decision, fake = run_pr(make_pr(**override))

    assert decision.kind == expected_kind
    assert needle in decision.reason
    assert merge_calls(fake) == []


def test_expected_head_mismatch_blocks():
    decision, fake = run_pr(make_pr(), expected_sha=OTHER_SHA)

    assert decision.kind == dm.BLOCK_KIND
    assert OTHER_SHA in decision.reason
    assert SHA in decision.reason
    assert merge_calls(fake) == []


@pytest.mark.parametrize(
    "branch",
    [
        "dependabot/uv/python-dependencies",
        "dependabot/uv/requirements/dev/python-dependencies-1a2b3c4d",
        "dependabot/uv/project/python-dependencies-1234abcd",
        MAJOR_BRANCH,
        "dependabot/github_actions/project/github-actions-major-1234abcd",
        "dependabot/github_actions/dot-github/actions/setup-python-env/github-actions-7313d4f700",
    ],
    ids=[
        "two-segments", "nested-suffix", "nested-default",
        "major", "actions-major", "actions-nested-path",
    ],
)
def test_configured_dependabot_branches_are_allowed(branch):
    decision, _fake = run_pr(make_pr(headRefName=branch))

    assert decision.kind == dm.MERGE_KIND


def test_unconfigured_dependabot_group_is_rejected():
    branch = "dependabot/uv/requirements/dev/unconfigured-group"
    decision, _fake = run_pr(make_pr(headRefName=branch))

    assert decision.kind == dm.BLOCK_KIND
    assert "不属于允许分组" in decision.reason


def test_already_merged_pr_is_idempotent_success():
    decision, fake = run_pr(make_pr(state="MERGED"))

    assert decision.kind == dm.MERGE_KIND
    assert decision.already_merged is True
    assert decision.merged is False
    assert merge_calls(fake) == []
    assert comment_calls(fake) == []


def test_already_merged_pr_skips_checks_even_when_api_fails():
    fake = FakeGh([make_pr(state="MERGED")])
    fake.fail_when(lambda cmd: cmd[0] == "api")
    gh = dm.Gh(REPO, runner=fake)

    decision = dm.run_single(gh, CONFIG, pr_number=40)

    assert decision.already_merged is True
    assert not [cmd for cmd, _timeout in fake.calls if cmd[0] == "api"]
    assert merge_calls(fake) == [] and comment_calls(fake) == []


@pytest.mark.parametrize(
    ("overrides", "expected_sha", "reason"),
    [
        ({"author": {"login": "someone"}}, None, "不在允许列表"),
        ({"headRefName": "dependabot/uv/project/unconfigured-update"}, None, "不属于允许分组"),
        ({}, OTHER_SHA, "head SHA 已变化"),
    ],
    ids=["unapproved-author", "unconfigured-group", "stale-event"],
)
def test_ineligible_pr_is_rejected_before_loading_ci(overrides, expected_sha, reason):
    fake = FakeGh([make_pr(**overrides)])
    fake.fail_when(lambda command: command[0] == "api")
    gh = dm.Gh(REPO, runner=fake)

    decision = dm.run_single(gh, CONFIG, pr_number=40, head_sha=expected_sha)

    assert decision.kind == dm.BLOCK_KIND
    assert reason in decision.reason
    assert all(cmd[:2] == ["pr", "view"] for cmd, _timeout in fake.calls)


def test_reconcile_isolates_non_gh_error_per_pr(monkeypatch):
    fake = FakeGh([make_pr(40), make_pr(41, headRefOid=OTHER_SHA), make_pr(42, headRefOid="c" * 40)])
    gh = dm.Gh(REPO, runner=fake)
    original = dm.process_pr

    def fail_one(gh, config, pr, **kwargs):
        if pr["number"] == 41:
            raise RuntimeError("boom")
        return original(gh, config, pr, **kwargs)

    monkeypatch.setattr(dm, "process_pr", fail_one)
    decisions = dm.run_reconcile(gh, CONFIG, dry_run=True)

    assert [decision.kind for decision in decisions] == [dm.MERGE_KIND, dm.ERROR_KIND, dm.MERGE_KIND]
    assert decisions[1].pr_number == 41


def test_head_branch_lookup_requires_unique_open_pr():
    fake = FakeGh([make_pr(40), make_pr(41)])
    gh = dm.Gh(REPO, runner=fake)

    with pytest.raises(dm.GhError, match="无法唯一确定"):
        dm.run_single(gh, CONFIG, head_branch=NESTED_BRANCH, head_sha=SHA, dry_run=True)


def test_completed_event_for_closed_pr_exits_without_loading_ci():
    fake = FakeGh([make_pr(state="MERGED")])
    gh = dm.Gh(REPO, runner=fake)

    decision = dm.run_single(gh, CONFIG, head_branch=NESTED_BRANCH, head_sha=SHA)

    assert decision.kind == dm.BLOCK_KIND
    assert "没有开放 PR" in decision.reason
    assert [cmd[:2] for cmd, _timeout in fake.calls] == [["pr", "list"]]


def test_head_branch_lookup_finds_single_pr():
    decision, fake = run_pr(make_pr(), use_branch=True, expected_sha=SHA)

    assert decision.kind == dm.MERGE_KIND
    assert merge_calls(fake) == []


def test_reconcile_uses_each_pr_current_head_sha():
    fake = FakeGh([make_pr(40), make_pr(41, headRefOid=OTHER_SHA)])
    gh = dm.Gh(REPO, runner=fake)

    decisions = dm.run_reconcile(gh, CONFIG, dry_run=False)

    assert [decision.kind for decision in decisions] == [dm.MERGE_KIND, dm.MERGE_KIND]
    assert merge_calls(fake) == [
        ["pr", "merge", "40", "--repo", REPO, "--merge", "--match-head-commit", SHA],
        ["pr", "merge", "41", "--repo", REPO, "--merge", "--match-head-commit", OTHER_SHA],
    ]


def test_reconcile_continues_after_one_pr_error():
    fake = FakeGh([
        make_pr(40),
        make_pr(41, author={"login": "mallory"}, headRefOid=OTHER_SHA),
        make_pr(42, headRefOid="c" * 40),
    ])
    fake.fail_when(lambda cmd: cmd[:2] == ["pr", "merge"] and cmd[2] == "42")
    gh = dm.Gh(REPO, runner=fake)

    decisions = dm.run_reconcile(gh, CONFIG, dry_run=False)

    assert [decision.kind for decision in decisions] == [
        dm.MERGE_KIND,
        dm.BLOCK_KIND,
        dm.ERROR_KIND,
    ]
    assert fake.prs[40]["state"] == "MERGED"
    assert fake.prs[41]["state"] == "OPEN"
    assert fake.prs[42]["state"] == "OPEN"


def test_load_config_from_work_dir(work_dir):
    path = write_config(work_dir)

    config = dm.load_config(path)

    assert config.repository == REPO
    assert config.base_branch == "main"
    assert "dependabot[bot]" in config.allowed_authors
    assert config.required_checks[0] == "lint"
    assert config.optional_checks[-1].allow_conclusions == frozenset({"skipped", "neutral"})


def test_config_rejects_missing_required_key(work_dir):
    data = dict(CONFIG_DATA)
    data.pop("required_checks")
    path = write_config(work_dir, data)

    with pytest.raises(dm.MergeConfigError, match="required_checks"):
        dm.load_config(path)


def test_config_rejects_bad_repository(work_dir):
    data = dict(CONFIG_DATA)
    data["repository"] = "not-a-repository"
    path = write_config(work_dir, data)

    with pytest.raises(dm.MergeConfigError, match="owner/repo"):
        dm.load_config(path)


def test_config_rejects_missing_file(work_dir):
    with pytest.raises(dm.MergeConfigError, match="无法读取配置"):
        dm.load_config(work_dir / "missing.yml")


def test_config_rejects_invalid_yaml(work_dir):
    path = work_dir / "broken.yml"
    path.write_text("repository: [\n", encoding="utf-8")

    with pytest.raises(dm.MergeConfigError, match="YAML"):
        dm.load_config(path)


@pytest.mark.parametrize("suffix", ["required_checks:\n  - lint\n", "  name: Analyze (python)\n"])
def test_config_rejects_duplicate_keys(work_dir, suffix):
    path = write_config(work_dir)
    with path.open("a", encoding="utf-8") as handle:
        handle.write("\n" + suffix)

    with pytest.raises(dm.MergeConfigError, match="重复键"):
        dm.load_config(path)


def test_subprocess_runner_requires_gh_token(monkeypatch):
    monkeypatch.delenv("GH_TOKEN", raising=False)

    with pytest.raises(dm.GhError, match="GH_TOKEN"):
        dm.subprocess_runner(["pr", "view", "40"])


def test_main_dry_run_true_does_not_merge(work_dir):
    fake = FakeGh([make_pr()])

    code = dm.main(
        ["--config", str(write_config(work_dir)), "--pr-number", "40", "--dry-run", "true"],
        runner=fake,
    )

    assert code == 0
    assert merge_calls(fake) == []
    assert comment_calls(fake) == []


def test_main_empty_head_sha_uses_current_pr_head(work_dir):
    fake = FakeGh([make_pr()])

    code = dm.main(
        [
            "--config",
            str(write_config(work_dir)),
            "--pr-number",
            "40",
            "--head-sha",
            "",
            "--dry-run",
            "false",
        ],
        runner=fake,
    )

    assert code == 0
    assert merge_calls(fake)


def test_main_wait_is_exit_zero(work_dir):
    pr = make_pr()
    replace_check(pr, "test", None)
    fake = FakeGh([pr])

    code = dm.main(
        ["--config", str(write_config(work_dir)), "--pr-number", "40", "--dry-run", "false"],
        runner=fake,
    )

    assert code == 0
    assert merge_calls(fake) == []


def test_main_block_is_exit_zero(work_dir):
    fake = FakeGh([make_pr(author={"login": "mallory"})])

    code = dm.main(
        ["--config", str(write_config(work_dir)), "--pr-number", "40", "--dry-run", "false"],
        runner=fake,
    )

    assert code == 0
    assert merge_calls(fake) == []


def test_main_merge_error_exits_nonzero(work_dir):
    fake = FakeGh([make_pr()])
    fake.fail_when(lambda cmd: cmd[:2] == ["pr", "merge"])

    code = dm.main(
        ["--config", str(write_config(work_dir)), "--pr-number", "40", "--dry-run", "false"],
        runner=fake,
    )

    assert code == 1
    assert merge_calls(fake)


def test_main_reconcile_error_continues_and_exits_nonzero(work_dir):
    fake = FakeGh([make_pr(40), make_pr(41, headRefOid=OTHER_SHA)])
    fake.fail_when(lambda cmd: cmd[:2] == ["pr", "merge"] and cmd[2] == "41")

    code = dm.main(
        ["--config", str(write_config(work_dir)), "--reconcile", "--dry-run", "false"],
        runner=fake,
    )

    assert code == 1
    assert fake.prs[40]["state"] == "MERGED"


def test_main_rejects_malformed_head_sha(work_dir):
    with pytest.raises(SystemExit):
        dm.main(
            [
                "--config",
                str(write_config(work_dir)),
                "--head-branch",
                NESTED_BRANCH,
                "--head-sha",
                "abc",
            ],
            runner=FakeGh([]),
        )


def test_main_rejects_reconcile_with_pr_number(work_dir):
    with pytest.raises(SystemExit):
        dm.main(
            ["--config", str(write_config(work_dir)), "--reconcile", "--pr-number", "40"],
            runner=FakeGh([]),
        )


def test_main_appends_step_summary_without_secrets(work_dir, monkeypatch):
    summary = work_dir / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GH_TOKEN", "super-secret-token")
    fake = FakeGh([make_pr()])

    code = dm.main(
        ["--config", str(write_config(work_dir)), "--pr-number", "40", "--dry-run", "true"],
        runner=fake,
    )

    assert code == 0
    text = summary.read_text(encoding="utf-8")
    assert "Dependabot" in text
    assert "#40" in text
    assert SHA in text
    assert "合并" in text
    assert "super-secret-token" not in text


def test_temporary_mergeable_wait_is_re_evaluated_then_merges(monkeypatch):
    pr = make_pr(mergeable="UNKNOWN")
    fake = FakeGh([pr])
    gh = dm.Gh(REPO, runner=fake)
    sleeps = []

    def settle(seconds):
        sleeps.append(seconds)
        fake.prs[pr["number"]]["mergeable"] = "MERGEABLE"

    monkeypatch.setattr(dm.time, "sleep", settle)

    decision = dm.run_single(
        gh, CONFIG, pr_number=pr["number"], dry_run=False,
        wait_attempts=3, wait_delay=20, wait_budget=60,
    )

    assert decision.kind == dm.MERGE_KIND and decision.merged
    assert sleeps == [20]
    assert len(merge_calls(fake)) == 1


def test_persistent_wait_exhausts_budget_without_writes(monkeypatch):
    pr = make_pr(mergeable="UNKNOWN")
    fake = FakeGh([pr])
    gh = dm.Gh(REPO, runner=fake)
    sleeps = []
    monkeypatch.setattr(dm.time, "sleep", sleeps.append)

    decision = dm.run_single(
        gh, CONFIG, pr_number=pr["number"], dry_run=False,
        wait_attempts=2, wait_delay=20, wait_budget=60,
    )

    assert decision.kind == dm.WAIT_KIND
    assert sleeps == [20, 20]
    assert merge_calls(fake) == []
    assert comment_calls(fake) == []


def test_block_decision_is_not_retried(monkeypatch):
    pr = make_pr(author={"login": "someone-else"})
    fake = FakeGh([pr])
    gh = dm.Gh(REPO, runner=fake)
    sleeps = []
    monkeypatch.setattr(dm.time, "sleep", sleeps.append)

    decision = dm.run_single(
        gh, CONFIG, pr_number=pr["number"], dry_run=False,
        wait_attempts=3, wait_delay=20, wait_budget=60,
    )

    assert decision.kind == dm.BLOCK_KIND
    assert sleeps == []
    assert len([cmd for cmd, _timeout in fake.calls if cmd[:2] == ["pr", "view"]]) == 1


def test_wait_arguments_reject_reconcile_and_out_of_range_values():
    with pytest.raises(SystemExit):
        dm._parse_args(["--reconcile", "--wait-attempts", "2"])
    with pytest.raises(SystemExit):
        dm._parse_args(["--reconcile", "--wait-budget", "240"])
    with pytest.raises(SystemExit):
        dm._parse_args(["--pr-number", "40", "--wait-attempts", str(dm.MAX_WAIT_ATTEMPTS + 1)])
    with pytest.raises(SystemExit):
        dm._parse_args(["--pr-number", "40", "--wait-delay", "-1"])
    with pytest.raises(SystemExit):
        dm._parse_args(["--pr-number", "40", "--wait-attempts", "1", "--wait-budget", "0"])
    args = dm._parse_args(["--pr-number", "40"])
    assert args.wait_attempts == 0
    assert args.wait_budget == 0


def test_retry_requires_positive_budget():
    with pytest.raises(dm.GhError, match="正数总预算"):
        dm.run_single(dm.Gh(REPO, runner=FakeGh([])), CONFIG, pr_number=40, wait_attempts=1)


def test_retry_budget_stops_sleep_when_api_time_exhausts_it(monkeypatch):
    fake = FakeGh([make_pr(mergeable="UNKNOWN")])
    clock = [0.0]
    sleeps = []

    def slow_runner(cmd, timeout):
        clock[0] += 10
        return fake(cmd, timeout)

    gh = dm.Gh(REPO, runner=slow_runner)
    monkeypatch.setattr(dm.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(dm.time, "sleep", sleeps.append)

    decision = dm.run_single(
        gh, CONFIG, pr_number=40, dry_run=False,
        wait_attempts=2, wait_delay=1, wait_budget=5,
    )

    assert decision.kind == dm.WAIT_KIND
    assert sleeps == []
    assert len([cmd for cmd, _timeout in fake.calls if cmd[:2] == ["pr", "view"]]) == 1
    assert merge_calls(fake) == []


def test_retry_sleep_is_clamped_and_next_call_fails_closed_at_budget(monkeypatch):
    fake = FakeGh([make_pr(mergeable="UNKNOWN")])
    clock = [0.0]
    sleeps = []

    def slow_runner(cmd, timeout):
        if cmd[:2] == ["pr", "view"]:
            clock[0] += 1
        return fake(cmd, timeout)

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    gh = dm.Gh(REPO, runner=slow_runner)
    monkeypatch.setattr(dm.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(dm.time, "sleep", sleep)

    with pytest.raises(dm.GhError, match="总预算已用尽"):
        dm.run_single(
            gh, CONFIG, pr_number=40, dry_run=False,
            wait_attempts=2, wait_delay=5, wait_budget=3,
        )

    assert sleeps == [2]
    assert clock[0] == 3
    assert len([cmd for cmd, _timeout in fake.calls if cmd[:2] == ["pr", "view"]]) == 1
    assert merge_calls(fake) == []


def test_retry_stops_before_sleep_when_budget_is_exhausted(monkeypatch):
    fake = FakeGh([make_pr(mergeable="UNKNOWN")])
    clock = [0.0]
    sleeps = []

    def slow_runner(cmd, timeout):
        if cmd[:2] == ["pr", "view"]:
            clock[0] += 4
        return fake(cmd, timeout)

    gh = dm.Gh(REPO, runner=slow_runner)
    monkeypatch.setattr(dm.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(dm.time, "sleep", sleeps.append)

    decision = dm.run_single(
        gh, CONFIG, pr_number=40, dry_run=False,
        wait_attempts=2, wait_delay=5, wait_budget=3,
    )

    assert decision.kind == dm.WAIT_KIND
    assert sleeps == []
    assert clock[0] == 4
    assert len([cmd for cmd, _timeout in fake.calls if cmd[:2] == ["pr", "view"]]) == 1


def test_retry_budget_limits_each_gh_call_timeout(monkeypatch):
    fake = FakeGh([make_pr(mergeable="UNKNOWN")])
    clock = [0.0]

    def slow_runner(cmd, timeout):
        if cmd[:2] == ["pr", "view"]:
            clock[0] += 2
        return fake(cmd, timeout)

    gh = dm.Gh(REPO, runner=slow_runner)
    monkeypatch.setattr(dm.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(dm.time, "sleep", lambda seconds: None)

    dm.run_single(
        gh, CONFIG, pr_number=40, dry_run=False,
        wait_attempts=1, wait_delay=0, wait_budget=5,
    )

    timeouts = [timeout for cmd, timeout in fake.calls if cmd[:2] == ["pr", "view"]]
    assert timeouts == [5, 3]


def test_main_passes_retry_budget_to_gh_calls(work_dir, monkeypatch):
    fake = FakeGh([make_pr(mergeable="UNKNOWN")])
    clock = [0.0]
    monkeypatch.setattr(dm.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(dm.time, "sleep", lambda seconds: None)

    code = dm.main(
        [
            "--config", str(write_config(work_dir)), "--pr-number", "40",
            "--wait-attempts", "1", "--wait-delay", "0", "--wait-budget", "5",
        ],
        runner=fake,
    )

    assert code == 0
    view_timeouts = [timeout for cmd, timeout in fake.calls if cmd[:2] == ["pr", "view"]]
    assert view_timeouts == [5, 5]
    assert all(0 < timeout <= 5 for _cmd, timeout in fake.calls)


def test_gh_call_is_rejected_when_retry_budget_is_exhausted(monkeypatch):
    fake = FakeGh([make_pr()])
    gh = dm.Gh(REPO, runner=fake)
    monkeypatch.setattr(dm.time, "monotonic", lambda: 10)

    with gh.deadline(9), pytest.raises(dm.GhError, match="总预算已用尽"):
        gh.view_pr(40)

    assert fake.calls == []


def test_subprocess_runner_uses_supplied_timeout(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "test-token")
    observed = []

    def run(cmd, **kwargs):
        observed.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(dm.subprocess, "run", run)

    with pytest.raises(dm.GhError, match="3"):
        dm.subprocess_runner(["pr", "view", "40"], timeout=3)

    assert observed == [3]
