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
BASE_SHA = "d" * 40

CONFIG_DATA = {
    "repository": REPO,
    "base_branch": "main",
    "allowed_authors": ["app/dependabot", "dependabot[bot]"],
    "automation_actor": "app/ruleset-deps-merger[bot]",
    "automation_prs": [
        {
            "head_branch": "automation/release-state",
            "group": "release-state",
            "allowed_paths": ["README.md", "state/release.sha256"],
        },
        {
            "head_branch": "automation/mihomo-kernel",
            "group": "mihomo-kernel",
            "allowed_paths": ["config.yaml"],
        },
    ],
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
    # 辅助检查失败不参与合并判定。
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
        "baseRefOid": BASE_SHA,
        "autoMergeRequest": None,
        "mergeable": "MERGEABLE",
        "isMergeQueueEnabled": False,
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

    def __init__(self, prs=(), comments=None, check_pages=None, run_overrides=None, job_pages=None,
                 auto_merge_pending=False, changed_files=None):
        self.prs = {int(pr["number"]): copy.deepcopy(pr) for pr in prs}
        self.check_pages = check_pages
        self.run_overrides = run_overrides or {}
        self.job_pages = {} if job_pages is None else job_pages
        self.comments = {int(number): list(bodies) for number, bodies in (comments or {}).items()}
        self.calls = []
        self.failures = []
        self.auto_merge_pending = auto_merge_pending
        self.changed_files = changed_files or {}

    def fail_when(self, predicate):
        self.failures.append(predicate)

    def __call__(self, cmd):
        cmd = list(cmd)
        self.calls.append(cmd)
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
        if "/compare/" in endpoint:
            base, _, head = endpoint.split("/compare/", 1)[1].partition("...")
            files = self.changed_files.get(head, [])
            return json.dumps([{
                "status": "ahead",
                "base_commit": {"sha": base},
                "merge_base_commit": {"sha": base},
                "files": [{"filename": name} for name in files],
            }])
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
        pr = self.prs[number]
        if "--disable-auto" in cmd:
            pr["autoMergeRequest"] = None
            return ""
        sha = _flag(cmd, "--match-head-commit")
        if pr["headRefOid"] != sha:
            raise dm.GhError(f"match-head-commit 不匹配: {sha} != {pr['headRefOid']}")
        if "--auto" in cmd:
            pr["autoMergeRequest"] = {
                "enabledBy": {"login": "app/ruleset-deps-merger[bot]"},
                "mergeMethod": "MERGE",
            }
            if self.auto_merge_pending:
                return ""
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
    return [call for call in fake.calls if call[:2] == ["pr", "merge"]]


def comment_calls(fake):
    return [call for call in fake.calls if call[:2] == ["pr", "comment"]]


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


def test_real_merge_uses_plain_merge_exact_head_sha_and_comment():
    decision, fake = run_pr(make_pr(), dry_run=False)

    assert decision.kind == dm.MERGE_KIND
    assert decision.merged is True
    assert merge_calls(fake) == [
        ["pr", "merge", "40", "--repo", REPO, "--auto", "--merge", "--match-head-commit", SHA]
    ]
    assert fake.prs[40]["state"] == "MERGED"
    bodies = fake.comments[40]
    assert len(bodies) == 1
    body = bodies[0]
    assert body.startswith("<!-- ruleset-deps-merger:head-sha=")
    assert "### ruleset-deps-merger 已合并" in body
    assert "`main` 的必需检查已通过" in body
    assert "`python-dependencies`" in body
    assert f"`{SHA[:12]}`" in body


def test_auto_merge_registration_accepts_open_pr_without_claiming_it_merged():
    fake = FakeGh([make_pr()], auto_merge_pending=True)

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert decision.kind == dm.MERGE_KIND
    assert decision.auto_merge_enabled is True
    assert decision.merged is False
    assert fake.prs[40]["state"] == "OPEN"
    assert comment_calls(fake) == []


def test_unknown_mergeable_is_delegated_to_native_auto_merge_after_ci_verification():
    decision, fake = run_pr(make_pr(mergeable="UNKNOWN"), dry_run=False)

    assert decision.merged is True
    assert "--auto" in merge_calls(fake)[0]


def test_own_auto_merge_request_is_idempotent_after_revalidation():
    pr = make_pr(autoMergeRequest={
        "enabledBy": {"login": "app/ruleset-deps-merger[bot]"},
        "mergeMethod": "MERGE",
    })

    decision, fake = run_pr(pr, dry_run=False)

    assert decision.auto_merge_enabled is True
    assert decision.merged is False
    assert merge_calls(fake) == []
    assert comment_calls(fake) == []


def own_request():
    return {
        "enabledBy": {"login": "app/ruleset-deps-merger[bot]"},
        "mergeMethod": "MERGE",
    }


def test_blocked_pr_revokes_its_own_auto_merge_request():
    pr = make_pr(autoMergeRequest=own_request(), reviewDecision="CHANGES_REQUESTED")

    decision, fake = run_pr(pr, dry_run=False)

    assert decision.kind == dm.BLOCK_KIND
    assert fake.prs[40]["autoMergeRequest"] is None
    assert merge_calls(fake) == [["pr", "merge", "40", "--repo", REPO, "--disable-auto"]]


def test_waiting_pr_revokes_its_own_auto_merge_request():
    pr = make_pr(autoMergeRequest=own_request())
    replace_check(pr, "test", check("test", status="IN_PROGRESS", conclusion=None))

    decision, fake = run_pr(pr, dry_run=False)

    assert decision.kind == dm.WAIT_KIND
    assert fake.prs[40]["autoMergeRequest"] is None
    assert merge_calls(fake) == [["pr", "merge", "40", "--repo", REPO, "--disable-auto"]]


def test_blocked_pr_without_own_request_does_not_touch_auto_merge():
    decision, fake = run_pr(make_pr(reviewDecision="CHANGES_REQUESTED"), dry_run=False)

    assert decision.kind == dm.BLOCK_KIND
    assert merge_calls(fake) == []


def test_dry_run_block_does_not_revoke_auto_merge():
    pr = make_pr(autoMergeRequest=own_request(), reviewDecision="CHANGES_REQUESTED")

    decision, fake = run_pr(pr, dry_run=True)

    assert decision.kind == dm.BLOCK_KIND
    assert fake.prs[40]["autoMergeRequest"] == own_request()
    assert merge_calls(fake) == []


def test_automation_files_are_bound_to_captured_base_and_head_commits():
    pr = make_pr(
        headRefName="automation/release-state",
        author={"login": "ruleset-deps-merger[bot]"},
    )
    fake = FakeGh([pr], changed_files={SHA: ["README.md", "state/release.sha256"]})

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=True)

    assert decision.kind == dm.MERGE_KIND
    compare = [call for call in fake.calls if call[0] == "api" and "/compare/" in call[1]]
    assert len(compare) == 1
    assert compare[0][1] == f"repos/{REPO}/compare/{BASE_SHA}...{SHA}"
    assert not [call for call in fake.calls if call[:2] == ["pr", "diff"]]


def test_gh_bot_author_and_auto_merge_actor_use_the_same_allowlist_identity():
    pr = make_pr(
        headRefName="automation/release-state",
        author={"login": "app/ruleset-deps-merger[bot]"},
        autoMergeRequest=own_request(),
    )
    fake = FakeGh([pr], changed_files={SHA: ["README.md"]})

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert decision.auto_merge_enabled is False
    assert decision.merged is True
    assert fake.prs[40]["autoMergeRequest"] is None
    assert merge_calls(fake) == [
        ["pr", "merge", "40", "--repo", REPO, "--disable-auto"],
        ["pr", "merge", "40", "--repo", REPO, "--merge", "--match-head-commit", SHA],
    ]


def test_renamed_file_checks_both_old_and_new_paths():
    allowed = dm.parse_config({
        **copy.deepcopy(CONFIG_DATA),
        "automation_prs": [{
            "head_branch": "automation/release-state",
            "group": "release-state",
            "allowed_paths": ["README.md", "state/release.sha256"],
        }],
    })
    gh = dm.Gh(REPO, runner=lambda cmd: json.dumps([{
        "base_commit": {"sha": BASE_SHA},
        "merge_base_commit": {"sha": BASE_SHA},
        "files": [{
            "status": "renamed",
            "filename": "state/release.sha256",
            "previous_filename": "config.yaml",
        }],
    }]))

    decision = dm.evaluate_pr(
        make_pr(
            headRefName="automation/release-state",
            author={"login": "app/ruleset-deps-merger[bot]"},
        ),
        allowed,
        load_changed_files=lambda: gh.changed_files(BASE_SHA, SHA),
    )

    assert decision.kind == dm.BLOCK_KIND
    assert "白名单" in decision.reason


def test_compare_accepts_later_pages_without_file_entries():
    responses = iter([
        [{
            "base_commit": {"sha": BASE_SHA},
            "merge_base_commit": {"sha": BASE_SHA},
            "files": [{"filename": "README.md"}],
        }],
        [{
            "base_commit": {"sha": BASE_SHA},
            "merge_base_commit": {"sha": BASE_SHA},
        }],
    ])

    files = dm.Gh(REPO, runner=lambda cmd: json.dumps(next(responses))).changed_files(BASE_SHA, SHA)

    assert files == ("README.md",)


def test_automation_compare_with_moved_base_is_rejected():
    pr = make_pr(
        headRefName="automation/release-state",
        author={"login": "ruleset-deps-merger[bot]"},
    )

    class MovedBaseGh(FakeGh):
        def _api(self, cmd):
            if "/compare/" in cmd[1]:
                return json.dumps([{
                    "status": "ahead",
                    "base_commit": {"sha": OTHER_SHA},
                    "merge_base_commit": {"sha": BASE_SHA},
                    "files": [{"filename": "README.md"}],
                }])
            return super()._api(cmd)

    fake = MovedBaseGh([pr], changed_files={SHA: ["README.md"]})

    with pytest.raises(dm.GhError, match="compare"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert merge_calls(fake) == []


def test_legacy_config_without_automation_keys_still_loads(work_dir):
    data = copy.deepcopy(CONFIG_DATA)
    data.pop("automation_actor")
    data.pop("automation_prs")
    path = write_config(work_dir, data)

    config = dm.load_config(path)

    assert config.automation_prs == ()


def test_automation_policies_require_an_actor(work_dir):
    data = copy.deepcopy(CONFIG_DATA)
    data.pop("automation_actor")
    path = write_config(work_dir, data)

    with pytest.raises(dm.MergeConfigError, match="automation_actor"):
        dm.load_config(path)


def test_auto_merge_response_loss_is_recovered_by_readback():
    class ResponseLostGh(FakeGh):
        def _merge(self, cmd):
            super()._merge(cmd)
            raise dm.GhError("响应丢失")

    fake = ResponseLostGh([make_pr()], auto_merge_pending=True)

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert decision.auto_merge_enabled is True
    assert len(merge_calls(fake)) == 1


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
    # 较新的成功 run 必须优先于旧 run。
    pr["statusCheckRollup"].extend(
        check(name, run_id=139, job_id=13901 + i) for i, name in enumerate(CONFIG.required_checks)
    )

    decision, fake = run_pr(pr)

    assert decision.kind == dm.MERGE_KIND
    assert any(call[1].endswith("/actions/runs/140") for call in fake.calls if call[0] == "api")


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
    command = next(call for call in fake.calls if call[0] == "api" and "/check-runs" in call[1])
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
    job_calls = [call for call in fake.calls if call[0] == "api" and call[1].endswith("/jobs")]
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


def test_trusted_automation_pr_uses_its_own_actor_and_file_policy():
    pr = make_pr(
        headRefName="automation/release-state",
        author={"login": "ruleset-deps-merger[bot]"},
    )
    fake = FakeGh([pr], changed_files={SHA: ["README.md", "state/release.sha256"]})

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert decision.kind == dm.MERGE_KIND
    assert decision.merged is True
    assert decision.auto_merge_enabled is False
    assert decision.group == "release-state"
    compare = [call for call in fake.calls if call[0] == "api" and "/compare/" in call[1]]
    assert len(compare) == 1
    assert merge_calls(fake) == [["pr", "merge", "40", "--repo", REPO, "--merge", "--match-head-commit", SHA]]


def test_automation_pr_with_unexpected_file_is_blocked_before_ci_or_merge():
    pr = make_pr(
        headRefName="automation/release-state",
        author={"login": "app/ruleset-deps-merger[bot]"},
    )
    fake = FakeGh([pr], changed_files={SHA: ["README.md", "config.yaml"]})

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert decision.kind == dm.BLOCK_KIND
    assert "白名单" in decision.reason
    assert not [call for call in fake.calls if call[0] == "api" and "/check-runs" in call[1]]
    assert merge_calls(fake) == []


def test_dependabot_actor_cannot_use_an_internal_automation_branch():
    pr = make_pr(headRefName="automation/mihomo-kernel")
    fake = FakeGh([pr], changed_files={SHA: ["config.yaml"]})

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert decision.kind == dm.BLOCK_KIND
    assert "自动化 PR 作者" in decision.reason
    assert not [call for call in fake.calls if call[:2] == ["pr", "diff"]]


def test_internal_automation_pr_does_not_leave_async_auto_merge_waiting():
    pr = make_pr(
        headRefName="automation/mihomo-kernel",
        author={"login": "app/ruleset-deps-merger[bot]"},
    )
    fake = FakeGh([pr], auto_merge_pending=True, changed_files={SHA: ["config.yaml"]})

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert decision.merged is True
    assert fake.prs[40]["state"] == "MERGED"
    assert "--auto" not in merge_calls(fake)[0]
    assert fake.prs[40]["autoMergeRequest"] is None


def test_internal_automation_pr_waits_for_real_mergeability_before_direct_merge():
    pr = make_pr(
        headRefName="automation/release-state",
        author={"login": "app/ruleset-deps-merger[bot]"},
        mergeable="UNKNOWN",
    )
    fake = FakeGh([pr], changed_files={SHA: ["README.md"]})

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert decision.kind == dm.WAIT_KIND
    assert merge_calls(fake) == []
    assert len([call for call in fake.calls if call[:2] == ["pr", "view"]]) == dm.AUTOMATION_UNKNOWN_ATTEMPTS


def test_internal_automation_pr_rechecks_checks_after_unknown_clears(monkeypatch):
    first = make_pr(
        headRefName="automation/release-state",
        author={"login": "app/ruleset-deps-merger[bot]"},
        mergeable="UNKNOWN",
    )
    second = make_pr(
        headRefName="automation/release-state",
        author={"login": "app/ruleset-deps-merger[bot]"},
        mergeable="MERGEABLE",
    )
    fake = FakeGh([second], changed_files={SHA: ["README.md"]})
    gh = dm.Gh(REPO, runner=fake)
    original_evaluate = dm.evaluate_pr
    observed = []

    def evaluate(pr, *args, **kwargs):
        observed.append(pr["mergeable"])
        return original_evaluate(pr, *args, **kwargs)

    monkeypatch.setattr(dm, "evaluate_pr", evaluate)
    gh.view_pr = lambda number: fake.prs[number]
    decision = dm._automation_decision(gh, CONFIG, first, expected_sha=SHA)

    assert decision.kind == dm.MERGE_KIND
    assert observed == ["UNKNOWN", "MERGEABLE"]
    assert len([call for call in fake.calls if call[0] == "api" and "/compare/" in call[1]]) == 2
    assert len([call for call in fake.calls if call[0] == "api" and "/check-runs" in call[1]]) == 1


def test_internal_automation_pr_rejects_merge_queue_without_writes():
    pr = make_pr(
        headRefName="automation/release-state",
        author={"login": "app/ruleset-deps-merger[bot]"},
        isMergeQueueEnabled=True,
    )
    fake = FakeGh([pr], changed_files={SHA: ["README.md"]})

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert decision.kind == dm.BLOCK_KIND
    assert "merge queue" in decision.reason
    assert merge_calls(fake) == []


def test_internal_automation_pr_dry_run_does_not_revoke_existing_request():
    pr = make_pr(
        headRefName="automation/release-state",
        author={"login": "app/ruleset-deps-merger[bot]"},
        autoMergeRequest=own_request(),
    )
    fake = FakeGh([pr], changed_files={SHA: ["README.md"]})

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=True)

    assert decision.kind == dm.MERGE_KIND
    assert fake.prs[40]["autoMergeRequest"] == own_request()
    assert merge_calls(fake) == []


def test_internal_automation_pr_does_not_merge_when_revocation_cannot_be_confirmed():
    class PendingRevocationGh(FakeGh):
        def _merge(self, cmd):
            if "--disable-auto" in cmd:
                return ""
            return super()._merge(cmd)

    pr = make_pr(
        headRefName="automation/release-state",
        author={"login": "app/ruleset-deps-merger[bot]"},
        autoMergeRequest=own_request(),
    )
    fake = PendingRevocationGh([pr], changed_files={SHA: ["README.md"]})

    with pytest.raises(dm.GhError, match="撤销未生效"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert not [call for call in fake.calls if call[:2] == ["pr", "merge"] and "--match-head-commit" in call]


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
    assert not [call for call in fake.calls if call[0] == "api"]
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
    assert all(command[:2] == ["pr", "view"] for command in fake.calls)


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
    assert [command[:2] for command in fake.calls] == [["pr", "list"]]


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
        ["pr", "merge", "40", "--repo", REPO, "--auto", "--merge", "--match-head-commit", SHA],
        ["pr", "merge", "41", "--repo", REPO, "--auto", "--merge", "--match-head-commit", OTHER_SHA],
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


def test_config_rejects_unsafe_automation_path(work_dir):
    data = copy.deepcopy(CONFIG_DATA)
    data["automation_prs"][0]["allowed_paths"] = ["README.md", "../config.yaml"]
    path = write_config(work_dir, data)

    with pytest.raises(dm.MergeConfigError, match="不安全路径"):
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


def test_subprocess_runner_uses_default_gh_timeout(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "test-token")
    observed = []

    def run(cmd, **kwargs):
        observed.append(kwargs["timeout"])
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(dm.subprocess, "run", run)

    with pytest.raises(dm.GhError, match=str(dm.GH_TIMEOUT)):
        dm.subprocess_runner(["pr", "view", "40"])

    assert observed == [dm.GH_TIMEOUT]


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
    assert comment_calls(fake) == []
    assert len([call for call in fake.calls if call[:2] == ["pr", "view"]]) == 1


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
    assert "自动化 PR" in text
    assert "#40" in text
    assert SHA in text
    assert "合并" in text
    assert "super-secret-token" not in text


def test_wait_decision_returns_without_retry_or_write():
    pr = make_pr()
    replace_check(pr, "test", check("test", status="IN_PROGRESS", conclusion=None))
    fake = FakeGh([pr])
    gh = dm.Gh(REPO, runner=fake)

    decision = dm.run_single(gh, CONFIG, pr_number=pr["number"], dry_run=False)

    assert decision.kind == dm.WAIT_KIND
    assert len([call for call in fake.calls if call[:2] == ["pr", "view"]]) == 1
    assert merge_calls(fake) == []
    assert comment_calls(fake) == []
