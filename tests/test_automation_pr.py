import json

import automation_pr as ap
import pytest

REPOSITORY = "rksk102/ruleset-foundry"
BASE = "a" * 40
HEAD = "b" * 40
REMOTE = "c" * 40
ACTOR = "ruleset-deps-merger[bot]"


class FakeRunner:
    def __init__(self, *, paths=("README.md", "state/release.sha256"), ancestor=True, open_pr=False,
                 remote=True):
        self.paths = paths
        self.ancestor = ancestor
        self.open_pr = open_pr
        self.remote = REMOTE if remote else None
        self.calls = []
        self.pr = None

    def __call__(self, command):
        self.calls.append(command)
        if command[:2] == ["git", "rev-parse"]:
            return HEAD
        if command[:2] == ["git", "merge-base"]:
            if not self.ancestor:
                raise ap.AutomationPrError("没有共同祖先")
            return BASE
        if command[:2] == ["git", "diff"]:
            return "\n".join(self.paths)
        if command[:2] == ["gh", "pr"] and command[2] == "list":
            return json.dumps([{"number": 71, "url": "https://example.test/71"}] if self.open_pr else [])
        if command[:2] == ["git", "-c"] and "ls-remote" in command:
            return f"{self.remote}\trefs/heads/automation/release-state\n" if self.remote else ""
        if command[:2] == ["git", "-c"] and "push" in command:
            self.remote = HEAD
            return ""
        if command[:3] == ["gh", "pr", "create"]:
            self.pr = {
                "number": 72,
                "state": "OPEN",
                "headRefOid": HEAD,
                "autoMergeRequest": None,
                "url": "https://example.test/72",
            }
            return self.pr["url"]
        if command[:3] == ["gh", "pr", "merge"]:
            raise AssertionError("内部 PR 发布器不得绕过 CI 直接登记合并")
        if command[:3] == ["gh", "pr", "view"]:
            return json.dumps(self.pr)
        raise AssertionError(f"未预期命令: {command}")


def publish(fake, **overrides):
    arguments = {
        "repository": REPOSITORY,
        "base_branch": "main",
        "head_branch": "automation/release-state",
        "expected_base": BASE,
        "allowed_paths": ("README.md", "state/release.sha256"),
        "title": "chore: 更新发布状态",
        "body": "自动化生成",
        "runner": fake,
    }
    arguments.update(overrides)
    return ap.publish_pr(**arguments)


def test_open_automation_pr_blocks_a_new_publish_before_any_git_write():
    fake = FakeRunner(open_pr=True)

    with pytest.raises(ap.AutomationPrError, match="仍有开放 PR"):
        publish(fake)

    assert not [call for call in fake.calls if "push" in call]
    assert not [call for call in fake.calls if call[:3] == ["gh", "pr", "create"]]


def test_publish_pushes_only_automation_branch_and_creates_pr():
    fake = FakeRunner()

    url = publish(fake)

    assert url == "https://example.test/72"
    push = next(call for call in fake.calls if "push" in call)
    assert f"--force-with-lease=refs/heads/automation/release-state:{REMOTE}" in push
    assert push[-1] == f"{HEAD}:refs/heads/automation/release-state"
    assert "refs/heads/main" not in push
    assert not [call for call in fake.calls if call[:3] == ["gh", "pr", "merge"]]


def test_publish_rejects_unexpected_files_before_push():
    fake = FakeRunner(paths=("README.md", "config.yaml"))

    with pytest.raises(ap.AutomationPrError, match="文件白名单"):
        publish(fake)

    assert not [call for call in fake.calls if "push" in call]


def test_publish_rejects_commit_not_rebased_on_verified_main():
    fake = FakeRunner(ancestor=False)

    with pytest.raises(ap.AutomationPrError, match="共同祖先"):
        publish(fake)

    assert not [call for call in fake.calls if "push" in call]


def test_check_only_uses_exact_base_and_head_branch():
    fake = FakeRunner()

    ap.ensure_no_open_pr(REPOSITORY, "main", "automation/mihomo-kernel", runner=fake)

    command = fake.calls[0]
    assert command[command.index("--base") + 1] == "main"
    assert command[command.index("--head") + 1] == "automation/mihomo-kernel"
    assert len(fake.calls) == 1
