import copy
import json
import re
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
AUTOMATION_AUTHOR_ID = 353460148
AUTOMATION_AUTHOR = {"login": "ruleset-deps-merger[bot]", "id": AUTOMATION_AUTHOR_ID, "type": "Bot"}

CONFIG_DATA = {
    "repository": REPO,
    "base_branch": "main",
    "allowed_authors": ["app/dependabot", "dependabot[bot]"],
    "automation_author_id": AUTOMATION_AUTHOR_ID,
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
        "Analyze (actions)",
        "Analyze (python)",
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
        entry = {**entry, "details_url": f"https://github.com/{REPO}/actions/runs/140/job/5001"}
        pr["statusCheckRollup"].append(entry)


def _flag(cmd, flag):
    for index, value in enumerate(cmd):
        if value == flag:
            return cmd[index + 1]
        if value.startswith(f"{flag}="):
            return value.split("=", 1)[1]
    raise ValueError(f"Missing flag {flag}")


def _form_flag(cmd, flag):
    return next(value.split("=", 1)[1] for value in cmd if value.startswith(f"{flag}="))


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

    def __init__(self, prs=(), check_pages=None, run_overrides=None, job_pages=None,
                 changed_files=None, author_overrides=None, identity_overrides=None):
        self.prs = {int(pr["number"]): copy.deepcopy(pr) for pr in prs}
        self.check_pages = check_pages
        self.run_overrides = run_overrides or {}
        self.job_pages = {} if job_pages is None else job_pages
        self.calls = []
        self.failures = []
        self.changed_files = changed_files or {}
        self.author_overrides = author_overrides or {}
        self.identity_overrides = identity_overrides or {}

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
        if cmd[0] == "api" and cmd[1].endswith("/merge"):
            return self._merge(cmd)
        if cmd[0] == "api":
            return self._api(cmd)
        raise AssertionError(f"未预期的 gh 调用: {cmd}")

    def _api(self, cmd):
        endpoint = cmd[1]
        if re.fullmatch(r"repos/[^/]+/[^/]+/pulls/[1-9][0-9]*", endpoint):
            assert cmd[2:4] == ["--method", "GET"]
            number = int(endpoint.rsplit("/", 1)[1])
            pr = self.prs[number]
            return json.dumps({
                "number": number,
                "head": {"sha": pr["headRefOid"]},
                "user": copy.deepcopy(self.author_overrides.get(number, AUTOMATION_AUTHOR)),
                **copy.deepcopy(self.identity_overrides.get(number, {})),
            })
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
                        "status": entry.get("status", "completed"),
                        "conclusion": (entry.get("conclusion") or "").lower() or None,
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
        if number not in self.prs:
            raise dm.GhError(f"PR #{number} 不存在")
        supported = {
            "number", "state", "isDraft", "baseRefName", "author", "headRepository", "headRepositoryOwner",
            "headRefName", "headRefOid", "baseRefOid", "autoMergeRequest", "mergeable", "reviewDecision",
            "statusCheckRollup", "url",
        }
        unknown = set(fields) - supported
        if unknown:
            raise dm.GhError(f"Unknown JSON field: {sorted(unknown)[0]}")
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
        if cmd[0] != "api":
            raise AssertionError(f"未预期的合并写入: {cmd}")
        number = int(cmd[1].split("/")[-2])
        pr = self.prs[number]
        if cmd.count("PUT") != 1 or cmd.count("-X") != 1 or _form_flag(cmd, "sha") != pr["headRefOid"]:
            raise dm.GhError("REST merge 必须使用 PUT 和当前精确 HEAD")
        pr["state"] = "MERGED"
        pr["mergeCommit"] = {"oid": "c" * 40}
        return json.dumps({"merged": True, "sha": "c" * 40, "message": None})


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
    return [call for call in fake.calls if call[:2] == ["pr", "merge"] or call[1].endswith("/merge")]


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
    assert "CodeRabbit" not in decision.checks
    assert merge_calls(fake) == []


def test_current_head_merges_server_side_without_native_registration():
    decision, fake = run_pr(make_pr(), dry_run=False)

    assert decision.kind == dm.MERGE_KIND
    assert decision.merged is True
    assert fake.prs[40]["state"] == "MERGED"
    assert merge_calls(fake) == [
        ["api", f"repos/{REPO}/pulls/40/merge", "-X", "PUT", "-f", f"sha={SHA}", "-f", "merge_method=merge"]
    ]


def test_current_head_merge_is_idempotent_after_readback():
    decision, fake = run_pr(make_pr(), dry_run=False)

    assert decision.merged is True
    assert fake.prs[40]["state"] == "MERGED"
    assert merge_calls(fake) == [
        ["api", f"repos/{REPO}/pulls/40/merge", "-X", "PUT", "-f", f"sha={SHA}", "-f", "merge_method=merge"]
    ]


def own_request():
    return {
        "enabledBy": {"login": "app/ruleset-deps-merger[bot]"},
        "mergeMethod": "MERGE",
    }


@pytest.mark.parametrize(
    "scenario",
    ["dependabot-block", "dependabot-wait", "dependabot-merge", "internal-merge", "internal-check-error"],
)
def test_legacy_auto_merge_request_fails_closed_without_runtime_revocation(scenario):
    overrides = {"autoMergeRequest": own_request()}
    fake_kwargs = {}
    if scenario == "dependabot-block":
        overrides["reviewDecision"] = "CHANGES_REQUESTED"
    elif scenario.startswith("internal"):
        overrides.update(
            headRefName="automation/release-state",
            author={"login": "app/ruleset-deps-merger[bot]"},
        )
        fake_kwargs["changed_files"] = {SHA: ["README.md"]}
    pr = make_pr(**overrides)
    if scenario == "dependabot-wait":
        replace_check(pr, "test", check("test", status="IN_PROGRESS", conclusion=None))
    fake = FakeGh([pr], **fake_kwargs)
    if scenario == "internal-check-error":
        fake.fail_when(lambda cmd: cmd[0] == "api" and cmd[1].endswith("/check-runs"))

    with pytest.raises(dm.GhError, match="旧原生 auto-merge"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert fake.prs[40]["autoMergeRequest"] == own_request()
    assert merge_calls(fake) == []


def test_pending_pr_does_not_revoke_a_valid_native_request():
    pr = make_pr(autoMergeRequest=own_request())
    replace_check(pr, "test", check("test", status="IN_PROGRESS", conclusion=None))

    decision, fake = run_pr(pr, dry_run=False, expected_sha=OTHER_SHA)

    assert decision.kind == dm.WAIT_KIND
    assert fake.prs[40]["autoMergeRequest"] == own_request()
    assert merge_calls(fake) == []


def test_blocked_pr_without_own_request_does_not_touch_auto_merge():
    decision, fake = run_pr(make_pr(reviewDecision="CHANGES_REQUESTED"), dry_run=False)

    assert decision.kind == dm.BLOCK_KIND
    assert merge_calls(fake) == []


def test_dry_run_with_legacy_request_fails_closed_without_writes():
    pr = make_pr(autoMergeRequest=own_request(), reviewDecision="CHANGES_REQUESTED")
    fake = FakeGh([pr])

    with pytest.raises(dm.GhError, match="旧原生 auto-merge"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=True)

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


@pytest.mark.parametrize(
    ("override", "reason"),
    [({"baseRefName": "other"}, "base 分支已变化"), ({"baseRefOid": OTHER_SHA}, "base SHA 已变化")],
    ids=["base-branch", "base-commit"],
)
def test_merge_refuses_a_base_change_after_evaluation(override, reason):
    class ChangedBaseGh(FakeGh):
        def _view(self, cmd):
            if len(self.calls) > 2:
                self.prs[40].update(override)
            return super()._view(cmd)

    fake = ChangedBaseGh([automation_pr()], changed_files={SHA: ["README.md"]})

    with pytest.raises(dm.GhError, match=reason):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert merge_calls(fake) == []


def test_merge_refuses_to_modify_a_newer_head():
    class ChangedHeadGh(FakeGh):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.changed = False

        def _view(self, cmd):
            if len(self.calls) > 2:
                self.prs[40]["headRefOid"] = OTHER_SHA
            return super()._view(cmd)

    pr = make_pr(
        headRefName="automation/release-state",
        author={"login": "app/ruleset-deps-merger[bot]"},
    )
    fake = ChangedHeadGh([pr], changed_files={SHA: ["README.md"]})

    with pytest.raises(dm.GhError, match="写入前 HEAD 已变化"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert merge_calls(fake) == []


def test_stale_event_with_policy_block_never_revokes_current_request():
    pr = make_pr(autoMergeRequest=own_request(), reviewDecision="CHANGES_REQUESTED")

    decision, fake = run_pr(pr, dry_run=False, expected_sha=OTHER_SHA)

    assert decision.kind == dm.WAIT_KIND
    assert "过期事件" in decision.reason
    assert fake.prs[40]["autoMergeRequest"] == own_request()
    assert merge_calls(fake) == []
    assert not [call for call in fake.calls if call[0] == "api"]


@pytest.mark.parametrize(
    "overrides",
    [{"isDraft": True}, {"mergeable": "CONFLICTING"}, {"reviewDecision": "CHANGES_REQUESTED"}],
)
def test_stale_event_precedes_every_write_triggering_policy(overrides):
    pr = make_pr(autoMergeRequest=own_request(), **overrides)

    decision, fake = run_pr(pr, dry_run=False, expected_sha=OTHER_SHA)

    assert decision.kind == dm.WAIT_KIND
    assert "过期事件" in decision.reason
    assert fake.prs[40]["autoMergeRequest"] == own_request()
    assert merge_calls(fake) == []


def test_invalid_auto_merge_request_format_fails_closed():
    fake = FakeGh([make_pr(autoMergeRequest="invalid")])

    with pytest.raises(dm.GhError, match="格式无效"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert merge_calls(fake) == []


def test_merge_refuses_legacy_request_appearing_after_evaluation():
    class LegacyAppearsGh(FakeGh):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.views = 0

        def _view(self, cmd):
            self.views += 1
            if self.views > 1:
                self.prs[40]["autoMergeRequest"] = own_request()
            return super()._view(cmd)

    fake = LegacyAppearsGh([make_pr()])

    with pytest.raises(dm.GhError, match="写入前仍存在"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert merge_calls(fake) == []


def test_merge_api_denial_preserves_original_error():
    class DeniedGh(FakeGh):
        def _merge(self, cmd):
            if cmd[0] == "api" and cmd[1].endswith("/merge"):
                raise dm.GhError("GitHub 405: Required status check is expected")
            return super()._merge(cmd)

    fake = DeniedGh([make_pr()])

    with pytest.raises(dm.GhError, match="GitHub 405"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert fake.prs[40]["state"] == "OPEN"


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
        load_automation_author=lambda: (AUTOMATION_AUTHOR_ID, "Bot"),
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
    data.pop("automation_author_id")
    data.pop("automation_prs")
    path = write_config(work_dir, data)

    config = dm.load_config(path)

    assert config.automation_prs == ()
    assert config.automation_author_id is None


def test_automation_policies_require_an_author_id(work_dir):
    data = copy.deepcopy(CONFIG_DATA)
    data.pop("automation_author_id")
    path = write_config(work_dir, data)

    with pytest.raises(dm.MergeConfigError, match="automation_author_id"):
        dm.load_config(path)


@pytest.mark.parametrize("value", ["353460148", True, 0, -1, 1.5])
def test_automation_author_id_must_be_a_positive_integer(work_dir, value):
    data = {**copy.deepcopy(CONFIG_DATA), "automation_author_id": value}

    with pytest.raises(dm.MergeConfigError, match="automation_author_id"):
        dm.load_config(write_config(work_dir, data))


def test_explicit_null_author_id_is_rejected_even_without_automation_policies(work_dir):
    data = copy.deepcopy(CONFIG_DATA)
    data.pop("automation_prs")
    data["automation_author_id"] = None

    with pytest.raises(dm.MergeConfigError, match="automation_author_id"):
        dm.load_config(write_config(work_dir, data))


def test_removed_automation_actor_must_be_migrated(work_dir):
    data = copy.deepcopy(CONFIG_DATA)
    data.pop("automation_author_id")
    data["automation_actor"] = "app/ruleset-deps-merger[bot]"

    with pytest.raises(dm.MergeConfigError, match="automation_author_id"):
        dm.load_config(write_config(work_dir, data))


def test_merge_response_loss_is_recovered_by_readback():
    class ResponseLostGh(FakeGh):
        def _merge(self, cmd):
            super()._merge(cmd)
            raise dm.GhError("响应丢失")

    fake = ResponseLostGh([make_pr()])

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert decision.merged is True
    assert fake.prs[40]["state"] == "MERGED"


def test_foreign_check_run_cannot_satisfy_required_check():
    pr = make_pr()
    replace_check(pr, "test", check("test", app_id=999))

    with pytest.raises(dm.GhError, match="可信 CI run"):
        run_pr(pr)


def test_checks_from_other_head_cannot_satisfy_current_pr():
    pr = make_pr()
    replace_check(pr, "test", {**check("test"), "head_sha": OTHER_SHA})
    fake = FakeGh([pr])

    with pytest.raises(dm.GhError, match="test 不属于当前 head"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40)

    assert merge_calls(fake) == []


def test_required_checks_must_belong_to_the_same_ci_run():
    pr = make_pr()
    replace_check(pr, "test", check("test", run_id=102, job_id=2002))
    fake = FakeGh([pr], job_pages={1: [{"total_count": 0, "jobs": []}]})

    with pytest.raises(dm.GhError, match="当前 CI attempt"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40)

    assert merge_calls(fake) == []


def test_internal_automation_check_read_error_preserves_original_failure():
    pr = make_pr(
        headRefName="automation/release-state",
        author={"login": "app/ruleset-deps-merger[bot]"},
    )
    fake = FakeGh([pr], changed_files={SHA: ["README.md"]})
    fake.fail_when(lambda cmd: cmd[0] == "api" and cmd[1].endswith("/check-runs"))

    with pytest.raises(dm.GhError, match="注入的 gh 失败"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert merge_calls(fake) == []


def test_internal_automation_check_failure_preserves_original_failure():
    pr = make_pr(
        headRefName="automation/release-state",
        author={"login": "app/ruleset-deps-merger[bot]"},
    )
    replace_check(pr, "test", check("test", conclusion="FAILURE", run_id=140, job_id=5001))
    fake = FakeGh([pr], changed_files={SHA: ["README.md"]})

    with pytest.raises(dm.GhError, match="test failure"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert merge_calls(fake) == []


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

    with pytest.raises(dm.GhError, match="可信 CI run"):
        run_pr(pr)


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


def test_completed_run_with_unverifiable_job_fails_and_requests_exact_attempt(work_dir):
    pr = make_pr()
    jobs = workflow_jobs(pr, 140)
    jobs[0]["status"] = "in_progress"
    fake = FakeGh([pr], job_pages={1: [{"total_count": len(jobs), "jobs": jobs}]})

    code = dm.main(
        ["--config", str(write_config(work_dir)), "--pr-number", "40", "--dry-run", "true"],
        runner=fake,
    )

    assert code == 1
    assert merge_calls(fake) == []
    assert "140/attempts/1/jobs" in "\n".join(call[1] for call in fake.calls if call[0] == "api")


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
        {"status": "in_progress"},
        {"conclusion": "failure"},
    ],
    ids=[
        "no-target", "wrong-pr", "wrong-base", "wrong-pr-head", "multiple-targets",
        "wrong-head-branch", "push", "in-progress", "failed-run",
    ],
)
def test_run_for_wrong_pr_or_without_completed_success_does_not_merge(override):
    fake = FakeGh([make_pr()], run_overrides=override)
    gh = dm.Gh(REPO, runner=fake)

    decision = dm.run_single(gh, CONFIG, pr_number=40)

    assert decision.kind == dm.WAIT_KIND
    assert merge_calls(fake) == []


def test_invalid_attempt_is_error_without_merge():
    fake = FakeGh([make_pr()], run_overrides={"run_attempt": 0})

    with pytest.raises(dm.GhError, match="CI run 缺少有效 attempt"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40)

    assert merge_calls(fake) == []


@pytest.mark.parametrize(
    "override",
    [
        {"run_id": 139},
        {"run_attempt": 1},
        {"id": 9999},
        {"head_sha": OTHER_SHA},
        {"status": "in_progress", "conclusion": None},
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

    with pytest.raises(dm.GhError, match="当前 CI attempt"):
        dm.run_single(gh, CONFIG, pr_number=40)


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

    decision = dm.evaluate_pr(
        pr, CONFIG, load_checks=lambda: dm._load_verified_checks(gh, CONFIG, pr),
    )
    assert decision.kind == dm.WAIT_KIND
    assert "预期 CI 工作流" in decision.reason


def test_status_context_is_not_a_trusted_check_run_source():
    pr = make_pr()
    replace_check(pr, "test", {**status_context("test", "SUCCESS"), "name": "test", "head_sha": SHA})

    with pytest.raises(dm.GhError, match="可信 CI run"):
        run_pr(pr)


@pytest.mark.parametrize(
    ("replacement", "needle"),
    [
        (None, "test 缺失"),
        (check("test", status="IN_PROGRESS", conclusion=None), "test pending"),
        (check("test", conclusion="FAILURE"), "test failure"),
    ],
    ids=["missing", "pending", "failure"],
)
def test_required_check_boundaries_are_visible_errors(replacement, needle):
    pr = make_pr()
    replace_check(pr, "test", replacement)

    with pytest.raises(dm.GhError) as exc_info:
        run_pr(pr)
    assert "可信 CI run" in str(exc_info.value)
    assert needle in str(exc_info.value)


@pytest.mark.parametrize("name", ["Analyze (actions)", "Analyze (python)"])
def test_analysis_must_be_complete_in_the_trusted_ci_run(name):
    pr = make_pr()
    replace_check(pr, name, check(name, status="IN_PROGRESS", conclusion=None))

    with pytest.raises(dm.GhError) as exc_info:
        run_pr(pr)
    assert f"{name} pending" in str(exc_info.value)


def test_analysis_failure_in_trusted_ci_run_blocks_registration():
    pr = make_pr()
    replace_check(pr, "Analyze (python)", check("Analyze (python)", conclusion="FAILURE"))

    with pytest.raises(dm.GhError, match=r"Analyze \(python\) failure"):
        run_pr(pr)


def test_transient_inconsistent_check_is_reloaded_before_merging(monkeypatch):
    pr = make_pr()
    fake = FakeGh([pr])
    complete = fake.prs[pr["number"]]["statusCheckRollup"][4]
    complete["status"] = "IN_PROGRESS"
    calls = []

    def runner(cmd):
        result = fake(cmd)
        if cmd[0] == "api" and cmd[1].endswith("/check-runs"):
            calls.append(cmd)
            complete["status"] = "COMPLETED"
        return result

    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    decision = dm.run_single(dm.Gh(REPO, runner=runner), CONFIG, pr_number=pr["number"], head_sha=SHA)

    assert len(calls) == 2
    assert decision.merged


def test_persistent_inconsistent_job_remains_unmerged_after_bounded_recheck(monkeypatch):
    pr = make_pr()
    jobs = workflow_jobs(pr, 140)
    jobs[4]["status"] = "in_progress"
    fake = FakeGh([pr], job_pages={1: [{"total_count": len(jobs), "jobs": jobs}]})
    sleeps = []
    monkeypatch.setattr(dm.time, "sleep", sleeps.append)

    with pytest.raises(dm.InconsistentCheckState, match=r"CI run 140 attempt 1 job 5004.*工作流静态检查"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=pr["number"], head_sha=SHA)

    assert sleeps == [2, 4]
    assert fake.prs[pr["number"]]["state"] == "OPEN"
    assert not any(cmd[1].endswith("/merge") for cmd in fake.calls)


def test_scheduled_candidates_exclude_retired_state_prs_drafts_and_forks(capsys):
    prs = [
        make_pr(40),
        make_pr(41, headRefName="automation/mihomo-kernel", author=AUTOMATION_AUTHOR),
        make_pr(42, headRefName="automation/release-state", author=AUTOMATION_AUTHOR),
        make_pr(43, isDraft=True),
        make_pr(44, headRepositoryOwner={"login": "fork-owner"}),
        make_pr(45, author={"login": "human"}),
    ]
    fake = FakeGh(prs)

    assert dm.main(["--list-targets"], runner=fake) == 0

    assert json.loads(capsys.readouterr().out) == [{"number": 40, "head": SHA}, {"number": 41, "head": SHA}]
    assert len(fake.calls) == 1 and fake.calls[0][:2] == ["pr", "list"]


def test_status_context_cannot_replace_required_ci_check():
    for state in ("SUCCESS", "PENDING", "FAILURE"):
        pr = make_pr()
        replace_check(pr, "test", {**status_context("test", state), "name": "test"})
        with pytest.raises(dm.GhError, match="可信 CI run"):
            run_pr(pr)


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

    assert decision.kind == dm.WAIT_KIND
    assert OTHER_SHA in decision.reason
    assert SHA in decision.reason
    assert merge_calls(fake) == []


def test_stale_event_never_revokes_the_current_head_request():
    pr = make_pr(
        headRefName="automation/release-state",
        author={"login": "app/ruleset-deps-merger[bot]"},
        autoMergeRequest=own_request(),
    )
    fake = FakeGh([pr], changed_files={SHA: ["README.md"]})

    decision = dm.run_single(
        dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, head_sha=OTHER_SHA, dry_run=False,
    )

    assert decision.kind == dm.WAIT_KIND
    assert "head SHA 已变化" in decision.reason
    assert fake.prs[40]["autoMergeRequest"] == own_request()
    assert merge_calls(fake) == []
    assert not [call for call in fake.calls if call[0] == "api"]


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
        author={"login": "app/ruleset-deps-merger", "is_bot": True},
    )
    fake = FakeGh([pr], changed_files={SHA: ["README.md", "state/release.sha256"]})

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert decision.kind == dm.MERGE_KIND
    assert decision.merged is True
    assert decision.group == "release-state"
    compare = [call for call in fake.calls if call[0] == "api" and "/compare/" in call[1]]
    assert len(compare) == 1
    assert merge_calls(fake) == [
        ["api", f"repos/{REPO}/pulls/40/merge", "-X", "PUT", "-f", f"sha={SHA}", "-f", "merge_method=merge"]
    ]


def automation_pr(**overrides):
    return make_pr(headRefName="automation/release-state", **overrides)


def test_real_cli_author_with_matching_rest_bot_is_mergeable():
    pr = automation_pr(author={"login": "app/ruleset-deps-merger", "is_bot": True})
    fake = FakeGh([pr], changed_files={SHA: ["README.md", "state/release.sha256"]})

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=True)

    assert decision.kind == dm.MERGE_KIND
    assert merge_calls(fake) == []


@pytest.mark.parametrize(
    "author",
    [
        {"login": "ruleset-deps-merger[bot]", "id": AUTOMATION_AUTHOR_ID + 1, "type": "Bot"},
        {"login": "unrelated-user", "id": AUTOMATION_AUTHOR_ID, "type": "User"},
    ],
    ids=["other-bot-id", "same-id-human"],
)
def test_internal_author_requires_the_target_bot_identity(author):
    fake = FakeGh(
        [automation_pr(author={"login": "app/ruleset-deps-merger", "is_bot": True})],
        author_overrides={40: author},
    )

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40)

    assert decision.kind == dm.BLOCK_KIND
    assert "自动化 PR 作者身份不是目标 Bot" in decision.reason
    identity_call = ["api", f"repos/{REPO}/pulls/40", "--method", "GET"]
    assert identity_call in fake.calls
    assert not [call for call in fake.calls if "/compare/" in call[1]]
    assert not [call for call in fake.calls if "/check-runs" in call[1]]
    assert merge_calls(fake) == []


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        ({"user": None}, "作者对象"),
        ({"user": {"id": True, "type": "Bot"}}, "作者 ID 或类型"),
        ({"user": {"id": AUTOMATION_AUTHOR_ID}}, "作者 ID 或类型"),
        ({"number": 41}, "同一 PR 编号"),
        ({"head": None}, "HEAD SHA"),
    ],
    ids=["missing-user", "boolean-id", "missing-type", "other-pr", "missing-head"],
)
def test_invalid_internal_author_response_fails_closed(response, reason):
    fake = FakeGh([automation_pr()], identity_overrides={40: response})

    with pytest.raises(dm.GhError, match=reason):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40)

    assert not [call for call in fake.calls if "/compare/" in call[1]]
    assert merge_calls(fake) == []


def test_closed_internal_pr_does_not_fail_real_evaluation(work_dir):
    fake = FakeGh([automation_pr(state="CLOSED")])

    code = dm.main(
        ["--config", str(write_config(work_dir)), "--pr-number", "40", "--dry-run", "false"],
        runner=fake,
    )

    assert code == 0
    assert [call[:2] for call in fake.calls] == [["pr", "view"]]


def test_internal_author_api_error_exits_nonzero_even_in_dry_run(work_dir):
    fake = FakeGh([automation_pr()])
    fake.fail_when(lambda cmd: cmd[0] == "api" and cmd[1].endswith("/pulls/40"))

    code = dm.main(
        ["--config", str(write_config(work_dir)), "--pr-number", "40", "--dry-run", "true"],
        runner=fake,
    )

    assert code == 1
    assert merge_calls(fake) == []


def test_internal_pr_lookup_requires_requested_number():
    fake = FakeGh([make_pr()])
    original_view = fake._view

    def mismatched_view(cmd):
        data = json.loads(original_view(cmd))
        data["number"] = 41
        return json.dumps(data)

    fake._view = mismatched_view

    with pytest.raises(dm.GhError, match="请求编号"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40)

    assert merge_calls(fake) == []


def test_internal_malformed_cli_author_still_requires_rest_identity():
    fake = FakeGh([automation_pr(author="invalid")], changed_files={SHA: ["README.md"]})

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=True)

    assert decision.kind == dm.MERGE_KIND
    assert merge_calls(fake) == []


@pytest.mark.parametrize(
    ("pr", "dry_run", "expected"),
    [
        (automation_pr(state="MERGED"), "false", 0),
        (automation_pr(isDraft=True), "false", 1),
        (automation_pr(isDraft=True), "true", 0),
        (automation_pr(mergeable="UNKNOWN"), "true", 0),
    ],
    ids=["merged", "draft-real", "draft-dry", "pending-dry"],
)
def test_internal_pr_state_preserves_evaluation_and_dry_run_exit_contract(work_dir, pr, dry_run, expected):
    pr = copy.deepcopy(pr)
    if pr.get("mergeable") == "UNKNOWN":
        replace_check(pr, "test", check("test", status="IN_PROGRESS", conclusion=None))
    fake = FakeGh(
        [pr], changed_files={SHA: ["README.md"]},
        run_overrides={"status": "in_progress", "conclusion": None},
    )

    code = dm.main(
        ["--config", str(write_config(work_dir)), "--pr-number", "40", "--dry-run", dry_run],
        runner=fake,
    )

    assert code == expected
    assert merge_calls(fake) == []


def test_internal_author_head_change_waits_without_later_checks_or_merge():
    fake = FakeGh([automation_pr()], identity_overrides={40: {"head": {"sha": OTHER_SHA}}})

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, head_sha=SHA)

    assert decision.kind == dm.WAIT_KIND
    assert decision.automation is True
    assert OTHER_SHA in decision.reason
    assert not [call for call in fake.calls if "/compare/" in call[1]]
    assert not [call for call in fake.calls if "/check-runs" in call[1]]
    assert merge_calls(fake) == []


def test_dependabot_does_not_read_internal_author_identity():
    decision, fake = run_pr(make_pr())

    assert decision.kind == dm.MERGE_KIND
    assert not [
        call for call in fake.calls
        if re.fullmatch(r"repos/[^/]+/[^/]+/pulls/[1-9][0-9]*", call[1])
    ]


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
    fake = FakeGh(
        [pr],
        author_overrides={40: {"login": "dependabot[bot]", "id": 49699333, "type": "Bot"}},
        changed_files={SHA: ["config.yaml"]},
    )

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert decision.kind == dm.BLOCK_KIND
    assert "自动化 PR 作者" in decision.reason
    assert not [call for call in fake.calls if call[:2] == ["pr", "diff"]]


def test_internal_automation_pr_delegates_unknown_mergeability_to_service_side_merge():
    pr = make_pr(
        headRefName="automation/release-state",
        author={"login": "app/ruleset-deps-merger[bot]"},
        mergeable="UNKNOWN",
    )
    fake = FakeGh([pr], changed_files={SHA: ["README.md"]})

    decision = dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=False)

    assert decision.merged is True
    assert fake.prs[40]["state"] == "MERGED"
    assert len([call for call in fake.calls if call[:2] == ["pr", "view"]]) == 3


def test_internal_automation_pr_dry_run_with_legacy_request_fails_closed():
    pr = make_pr(
        headRefName="automation/release-state",
        author={"login": "app/ruleset-deps-merger[bot]"},
        autoMergeRequest=own_request(),
    )
    fake = FakeGh([pr], changed_files={SHA: ["README.md"]})

    with pytest.raises(dm.GhError, match="旧原生 auto-merge"):
        dm.run_single(dm.Gh(REPO, runner=fake), CONFIG, pr_number=40, dry_run=True)

    assert fake.prs[40]["autoMergeRequest"] == own_request()
    assert merge_calls(fake) == []


def test_already_merged_pr_is_idempotent_success():
    decision, _fake = run_pr(make_pr(state="MERGED"))

    assert decision.kind == dm.MERGE_KIND
    assert decision.already_merged is True
    assert decision.merged is False


def test_already_merged_pr_skips_checks_even_when_api_fails():
    fake = FakeGh([make_pr(state="MERGED")])
    fake.fail_when(lambda cmd: cmd[0] == "api")
    gh = dm.Gh(REPO, runner=fake)

    decision = dm.run_single(gh, CONFIG, pr_number=40)

    assert decision.already_merged is True
    assert not [call for call in fake.calls if call[0] == "api"]
    assert merge_calls(fake) == []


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

    expected_kind = dm.WAIT_KIND if expected_sha is not None else dm.BLOCK_KIND
    assert decision.kind == expected_kind
    assert all(command[:2] == ["pr", "view"] for command in fake.calls)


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


def test_load_config_from_work_dir(work_dir):
    path = write_config(work_dir)

    config = dm.load_config(path)

    assert config.repository == REPO
    assert config.base_branch == "main"
    assert "dependabot[bot]" in config.allowed_authors
    assert config.required_checks[0] == "lint"
    assert set(config.required_checks) == set(CONFIG_DATA["required_checks"])


def test_config_rejects_removed_optional_checks(work_dir):
    data = copy.deepcopy(CONFIG_DATA)
    data["optional_checks"] = ["CodeQL"]
    path = write_config(work_dir, data)

    with pytest.raises(dm.MergeConfigError, match=r"optional_checks.*不再支持"):
        dm.load_config(path)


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


@pytest.mark.parametrize("suffix", ["required_checks:\n  - lint\n", "allowed_groups:\n  - python-dependencies\n"])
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


def test_main_incomplete_ci_checks_exit_nonzero(work_dir):
    pr = make_pr()
    replace_check(pr, "test", None)
    fake = FakeGh([pr])

    code = dm.main(
        ["--config", str(write_config(work_dir)), "--pr-number", "40", "--dry-run", "false"],
        runner=fake,
    )

    assert code == 1
    assert len([call for call in fake.calls if call[:2] == ["pr", "view"]]) == 1


def test_main_block_is_exit_zero(work_dir):
    fake = FakeGh([make_pr(author={"login": "mallory"})])

    code = dm.main(
        ["--config", str(write_config(work_dir)), "--pr-number", "40", "--dry-run", "false"],
        runner=fake,
    )

    assert code == 0
    assert merge_calls(fake) == []


@pytest.mark.parametrize(("dry_run", "expected"), [("false", 1), ("true", 0)])
def test_internal_author_block_fails_real_evaluation_but_not_dry_run(work_dir, dry_run, expected):
    pr = automation_pr(author={"login": "app/ruleset-deps-merger", "is_bot": True})
    fake = FakeGh([pr], author_overrides={40: {**AUTOMATION_AUTHOR, "id": AUTOMATION_AUTHOR_ID + 1}})

    code = dm.main(
        ["--config", str(write_config(work_dir)), "--pr-number", "40", "--dry-run", dry_run],
        runner=fake,
    )

    assert code == expected
    assert merge_calls(fake) == []
    assert not [call for call in fake.calls if "/check-runs" in call[1]]


def test_main_merge_error_exits_nonzero(work_dir):
    fake = FakeGh([make_pr()])
    fake.fail_when(lambda cmd: cmd[0] == "api" and cmd[1].endswith("/merge"))

    code = dm.main(
        ["--config", str(write_config(work_dir)), "--pr-number", "40", "--dry-run", "false"],
        runner=fake,
    )

    assert code == 1
    assert merge_calls(fake)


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


def test_wait_decision_returns_without_retry_or_write(work_dir):
    pr = make_pr()
    replace_check(pr, "test", check("test", status="IN_PROGRESS", conclusion=None))
    fake = FakeGh([pr])

    code = dm.main(
        ["--config", str(write_config(work_dir)), "--pr-number", "40", "--dry-run", "true"],
        runner=fake,
    )

    assert code == 1
    assert len([call for call in fake.calls if call[:2] == ["pr", "view"]]) == 1
