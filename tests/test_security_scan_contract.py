"""安全扫描工作流与 OSV 例外策略的契约。"""

import os
import re
import shlex
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOW = REPO / ".github" / "workflows" / "security-scan.yml"
SETUP_PYTHON_ENV = REPO / ".github" / "actions" / "setup-python-env" / "action.yml"
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
def load_workflow():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def scan_job():
    return load_workflow()["jobs"]["osv-scanner"]


def scan_step(name):
    return next(step for step in scan_job()["steps"] if step.get("name") == name)


def args_lines(step):
    return [line.strip() for line in step["with"]["args"].splitlines() if line.strip()]


def run_result_gate(work_dir, outcome):
    check = scan_step("Check that the scan completed")
    scanner_id = scan_step("Run scanner")["id"]
    outcome_expression = f"${{{{ steps.{scanner_id}.outcome }}}}"
    step_env = {key: outcome if value == outcome_expression else value for key, value in check.get("env", {}).items()}
    return subprocess.run(
        ["bash", "-e", "-c", check["run"]],
        cwd=work_dir,
        env={**os.environ, **step_env},
        capture_output=True,
        text=True,
        check=False,
    )


def test_triggers_include_weekly_schedule_and_dispatch():
    workflow = load_workflow()
    trigger = workflow.get("on") or workflow.get(True)
    crons = [entry["cron"] for entry in trigger["schedule"]]
    assert crons, "security-scan.yml 缺少 schedule 触发"
    assert all(len(cron.split()) == 5 for cron in crons), crons
    assert "workflow_dispatch" in trigger


@pytest.mark.parametrize(
    ("result", "existing", "expected"),
    [("success", "42", "issue close 42"), ("success", "", None),
     ("failure", "42", "issue comment 42"), ("cancelled", "", "issue create")],
)
def test_kernel_integrity_handoff_preserves_alert_recovery(work_dir, result, existing, expected):
    jobs = load_workflow()["jobs"]
    integrity = jobs["kernel-integrity"]
    alert = jobs["kernel-integrity-alert"]
    assert "vars.MIHOMO_UPDATE_PROVIDER == 'renovate'" in integrity["if"]
    assert alert["needs"] == "kernel-integrity"
    assert "vars.MIHOMO_UPDATE_PROVIDER == 'renovate'" in alert["if"]
    assert integrity["permissions"] == {"contents": "read"}
    assert alert["permissions"] == {"issues": "write"}
    legacy = yaml.safe_load((REPO / ".github/workflows/kernel-bump.yml").read_text(encoding="utf-8"))
    assert alert["concurrency"] == legacy["jobs"]["notify-on-failure"]["concurrency"]
    assert integrity["steps"][-1]["run"] == "python scripts/convert_mrs.py --verify-current-kernel --force-download"
    gh = work_dir / "gh"
    gh.write_text(
        '#!/bin/bash\n'
        'if [[ "$1 $2" == "issue list" ]]; then printf "%s\\n" "$EXISTING"; '
        'else printf "%s\\n" "$*" > action.txt; fi\n', encoding="utf-8",
    )
    gh.chmod(0o755)
    completed = subprocess.run(
        ["bash", "-c", alert["steps"][0]["run"]], cwd=work_dir, capture_output=True, text=True,
        env={**os.environ, "RESULT": result, "EXISTING": existing, "RUN_URL": "https://example.test/run/1",
             "PATH": f"{work_dir}{os.pathsep}{os.environ['PATH']}"},
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    action = work_dir / "action.txt"
    if expected is None:
        assert not action.exists()
    else:
        assert action.read_text().startswith(expected)


def test_setup_uv_pins_exact_approved_version():
    action = yaml.safe_load(SETUP_PYTHON_ENV.read_text(encoding="utf-8"))
    setup = next(
        step
        for step in action["runs"]["steps"]
        if step.get("uses", "").startswith("astral-sh/setup-uv@")
    )
    assert SHA_RE.fullmatch(setup["uses"].rsplit("@", 1)[1])
    assert re.fullmatch(r"\d+\.\d+\.\d+", setup["with"]["version"])


def test_scanner_and_reporter_use_pinned_oci_digest():
    job = scan_job()
    assert job["runs-on"] == "ubuntu-latest"
    assert "uses" not in job
    image = scan_step("Run scanner")["uses"]
    assert re.fullmatch(r"docker://ghcr\.io/google/osv-scanner-action(?::v[\d.]+)?@sha256:[a-f0-9]{64}", image)
    assert scan_step("Run osv-scanner-reporter")["uses"] == image


def test_all_github_actions_use_full_commit_shas():
    uses = {
        step["uses"]
        for step in scan_job()["steps"]
        if step.get("uses") and not step["uses"].startswith("docker://")
    }
    assert all(SHA_RE.fullmatch(ref.rsplit("@", 1)[1]) for ref in uses)


def test_scan_args_preserve_lockfile_and_output_contract():
    scanner = scan_step("Run scanner")
    assert shlex.split(scanner["with"]["args"]) == [
        "work_dir/osv-scan-entrypoint.sh",
        "--output-file=results.json",
        "--format=json",
        "--verbosity=error",
        "--lockfile=uv.lock",
        "--config=osv-scanner.toml",
    ]
    assert scanner["env"]["GOTOOLCHAIN"] == "auto"
    assert scanner["continue-on-error"] is True


@pytest.mark.parametrize(
    ("status", "diagnostic", "expected_status"),
    [
        ("0", "", 0),
        ("1", "", 0),
        ("1", "plugin failed", 1),
        ("127", "", 127),
        ("129", "API failed", 129),
    ],
    ids=["clean-with-warning", "vulnerabilities", "vulnerabilities-with-error", "plugin-error", "api-error"],
)
def test_scanner_entrypoint_reports_usable_results_only_for_success_or_vulnerabilities(
    work_dir, status, diagnostic, expected_status,
):
    scanner = scan_step("Run scanner")
    scanner_args = scanner["with"]
    fake_scanner = work_dir / "osv-scanner"
    fake_scanner.write_text(
        '#!/bin/bash\nprintf "%s\\n" "$SCAN_RESULTS" > results.json\n'
        'if [[ "$SCAN_STATUS" == 0 && " $* " != *" --verbosity=error "* ]]; then\n'
        '    printf "%s\\n" "Warning: scan completed with a warning" >&2\n'
        'fi\n'
        'printf "%s" "$SCAN_DIAGNOSTIC" >&2\nexit "$SCAN_STATUS"\n',
        encoding="utf-8",
    )
    fake_scanner.chmod(0o755)
    scan_results = (
        '{"results":[{"packages":[{"vulnerabilities":[{"id":"CVE-2026-1234"}]}]}]}'
        if status == "1"
        else '{"results":[]}'
    )
    env = {
        **os.environ,
        "PATH": f"{work_dir}:{os.environ['PATH']}",
        "SCAN_STATUS": status,
        "SCAN_DIAGNOSTIC": diagnostic,
        "SCAN_RESULTS": scan_results,
    }
    prepare = scan_step("Prepare scanner entrypoint")
    subprocess.run(["bash", "-e", "-c", prepare["run"]], cwd=work_dir, check=True)

    result = subprocess.run(
        [scanner_args["entrypoint"], *shlex.split(scanner_args["args"])],
        cwd=work_dir, env=env, capture_output=True, text=True, check=False,
    )

    assert result.returncode == expected_status, result.stdout + result.stderr
    assert (work_dir / "results.json").read_text(encoding="utf-8").strip() == scan_results
    assert result.stderr == diagnostic
    gate = run_result_gate(work_dir, "failure" if result.returncode else "success")
    assert gate.returncode == (1 if expected_status else 0), gate.stdout + gate.stderr


def test_result_gate_runs_after_scanner_before_reporter():
    steps = scan_job()["steps"]
    check = scan_step("Check that the scan completed")
    reporter = scan_step("Run osv-scanner-reporter")
    assert steps.index(scan_step("Prepare scanner entrypoint")) < steps.index(scan_step("Run scanner"))
    assert steps.index(scan_step("Run scanner")) < steps.index(check)
    assert steps.index(check) < steps.index(reporter)
    assert "if" not in check
    assert "if" not in reporter


@pytest.mark.parametrize(
    ("content", "outcome", "expected_code"),
    [
        (None, "success", 1),
        ("", "success", 1),
        ('{"results":[', "success", 1),
        ("[]", "success", 1),
        ("{}", "success", 1),
        ('{"results":{}}', "success", 1),
        ('{"results":[NaN]}', "success", 1),
        ('{"results":[42]}', "success", 1),
        ('{"results":[]}', "success", 0),
        ('{"results":[]}', "failure", 1),
        ('{"results":[{"source":{"path":"uv.lock"},"packages":[]}]}', "success", 0),
    ],
    ids=[
        "missing", "empty", "truncated", "not-object", "no-results",
        "not-array", "non-json-number", "non-object-result", "clean", "failed-scan", "populated",
    ],
)
def test_result_gate_requires_success_and_usable_scanner_output(work_dir, content, outcome, expected_code):
    if content is not None:
        (work_dir / "results.json").write_text(content, encoding="utf-8")

    result = run_result_gate(work_dir, outcome)

    assert result.returncode == expected_code, result.stdout + result.stderr
    if expected_code:
        assert "::error::" in result.stdout


def test_reporter_preserves_workspace_paths_and_vulnerability_gate():
    reporter = scan_step("Run osv-scanner-reporter")
    assert reporter["with"]["entrypoint"] == "/root/osv-reporter"
    assert args_lines(reporter) == [
        "--output=results.sarif",
        "--new=results.json",
        "--gh-annotations=false",
        "--fail-on-vuln=true",
    ]
    assert all(not line.startswith(("--output=/", "--new=/")) for line in args_lines(reporter))


@pytest.mark.parametrize(
    ("outcome", "report", "expected_code"),
    [("success", True, 0), ("failure", True, 0), ("failure", False, 0), ("success", False, 1)],
)
def test_sarif_gate_preserves_vulnerability_reports_and_rejects_missing_success_output(
    work_dir, outcome, report, expected_code,
):
    check = scan_step("Check SARIF report")
    output = work_dir / "github-output.txt"
    if report:
        (work_dir / "results.sarif").write_text('{"version":"2.1.0","runs":[]}', encoding="utf-8")

    result = subprocess.run(
        ["bash", "-c", check["run"]], cwd=work_dir, capture_output=True, text=True,
        env={**os.environ, "REPORTER_OUTCOME": outcome, "GITHUB_OUTPUT": str(output)},
    )

    assert result.returncode == expected_code, result.stdout + result.stderr
    if report:
        assert output.read_text(encoding="utf-8") == "ready=true\n"
    else:
        assert not output.exists()
    if expected_code:
        assert "::error::" in result.stdout


def test_sarif_upload_and_artifact_failure_semantics_are_preserved():
    artifact = scan_step("Upload artifact")
    assert artifact["id"] == "upload_artifact"
    gate = "${{ !cancelled() && steps.sarif.outputs.ready == 'true' }}"
    assert artifact["if"] == gate
    assert artifact["with"]["name"] == "OSV Scanner SARIF file"
    assert artifact["with"]["path"] == "results.sarif"
    assert artifact["with"]["retention-days"] == 5

    upload = scan_step("Upload to code-scanning")
    assert upload["if"] == gate
    assert upload["with"]["sarif_file"] == "results.sarif"

    troubleshooter = scan_step("Error troubleshooter")
    assert troubleshooter["if"] == "${{ always() && steps.upload_artifact.outcome == 'failure' }}"
    assert "exit 1" in troubleshooter["run"]


def test_permissions_grant_only_existing_security_events_write():
    workflow = load_workflow()
    job = scan_job()
    assert job["permissions"] == {
        "actions": "read",
        "contents": "read",
        "security-events": "write",
    }
    assert workflow["permissions"] == {"actions": "read", "contents": "read"}


def test_ignored_vulns_have_reason_and_ignore_until():
    config = tomllib.loads((REPO / "osv-scanner.toml").read_text(encoding="utf-8"))
    ignored = config.get("IgnoredVulns", [])
    assert isinstance(ignored, list)
    for entry in ignored:
        assert entry.get("reason"), f"IgnoredVulns 条目缺少 reason: {entry!r}"
        assert entry.get("ignoreUntil"), f"IgnoredVulns 条目缺少 ignoreUntil: {entry!r}"
