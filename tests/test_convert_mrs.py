import gzip
import hashlib
import io
import os
import stat
import subprocess
import sys
from pathlib import Path

import config_loader
import convert_mrs
import pytest
from support import domain_mrs_bytes, ipcidr_mrs_bytes, valid_mrs_bytes

API_LATEST = "https://api.github.com/repos/MetaCubeX/mihomo/releases/latest"


def asset(name, digest="sha256:" + "0" * 64):
    return {
        "name": name,
        "browser_download_url": f"https://example.com/{name}",
        "digest": digest,
    }


def elf_binary(machine):
    data = bytearray(20)
    data[:4] = b"\x7fELF"
    data[18:20] = machine.to_bytes(2, "little")
    return bytes(data)


class TestProductsAnchored:
    def test_outside_repo_is_rejected(self, monkeypatch):
        monkeypatch.setattr(convert_mrs, "error", lambda *a, **k: None)
        monkeypatch.setattr(convert_mrs, "gh_error", lambda *a, **k: None)
        # 受限环境 TMP 不可写时 gettempdir() 会回退到仓库根，改用仓库上级目录保证在仓库外
        outside = Path(__file__).resolve().parents[2] / "ruleset-foundry-outside-repo"
        monkeypatch.setattr(convert_mrs, "SRC_ROOT", str(outside))
        monkeypatch.setattr(convert_mrs, "DST_ROOT", str(outside))
        with pytest.raises(SystemExit) as exc:
            convert_mrs.ensure_products_anchored()
        assert exc.value.code == 1

    def test_subdir_is_accepted(self, monkeypatch):
        repo = Path(__file__).resolve().parent.parent
        monkeypatch.setattr(convert_mrs, "SRC_ROOT", str(repo / "merged-rules"))
        monkeypatch.setattr(convert_mrs, "DST_ROOT", str(repo / "merged-rules-mrs"))
        convert_mrs.ensure_products_anchored()


class TestWriteSummary:
    def test_writes_utf8_step_summary(self, work_dir, monkeypatch):
        target = work_dir / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(target))
        convert_mrs.write_summary({"success": 2, "failed": 1, "skipped": 0, "total": 3}, 1.23)
        text = target.read_text(encoding="utf-8")
        assert "MRS 转换报告" in text
        assert "1.23" in text

    def test_missing_summary_env_writes_nothing(self, work_dir, monkeypatch):
        monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
        convert_mrs.write_summary({"success": 0, "failed": 0, "skipped": 0, "total": 0}, 0.5)
        assert not list(work_dir.iterdir())


class TestReleaseApiUrl:
    def test_pinned_version_uses_tags(self):
        assert (
            convert_mrs.release_api_url("v1.19.30", API_LATEST)
            == "https://api.github.com/repos/MetaCubeX/mihomo/releases/tags/v1.19.30"
        )

    def test_empty_version_follows_latest(self):
        assert convert_mrs.release_api_url("", API_LATEST) == API_LATEST

    def test_root_without_latest_suffix(self):
        root = "https://api.github.com/repos/X/Y/releases"
        assert convert_mrs.release_api_url("v1.0", root) == f"{root}/tags/v1.0"
        assert convert_mrs.release_api_url("", root) == f"{root}/latest"


class TestReleaseApiHttps:
    def test_http_redirect_is_rejected(self, monkeypatch):
        class FakeResp:
            url = "http://api.github.com/repos/MetaCubeX/mihomo/releases/latest"

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _size=-1):
                return b"{}"

        monkeypatch.setattr(convert_mrs, "_open_url", lambda req, timeout=None: FakeResp())
        with pytest.raises(ValueError, match="https"):
            convert_mrs._fetch_latest_release_info(max_retries=1)

    def test_http_request_url_is_rejected_before_fetch(self, monkeypatch):
        called = []
        monkeypatch.setattr(convert_mrs, "_open_url", lambda *a, **k: called.append(True))
        monkeypatch.setattr(convert_mrs, "REPO_API", "http://api.github.com/repos/X/Y/releases")
        with pytest.raises(ValueError, match="https"):
            convert_mrs._fetch_latest_release_info(max_retries=1)
        assert called == []


class TestHttpsRedirectHandler:
    def test_opener_uses_https_only_redirect_handler(self):
        assert any(
            isinstance(handler, convert_mrs._HttpsOnlyRedirectHandler) for handler in convert_mrs._HTTPS_OPENER.handlers
        )

    def test_http_redirect_target_is_rejected(self):
        handler = convert_mrs._HttpsOnlyRedirectHandler()
        req = convert_mrs.urllib.request.Request("https://example.com/a")
        with pytest.raises(ValueError, match="https"):
            handler.redirect_request(req, None, 302, "Found", {}, "http://example.com/b")

    def test_https_redirect_target_is_allowed(self):
        handler = convert_mrs._HttpsOnlyRedirectHandler()
        req = convert_mrs.urllib.request.Request("https://example.com/a")
        redirected = handler.redirect_request(req, None, 302, "Found", {}, "https://example.com/b")
        assert redirected.full_url == "https://example.com/b"


class TestKernelArchitecture:
    @pytest.mark.parametrize(
        "machine, expected",
        [("x86_64", "amd64"), ("AMD64", "amd64"), ("aarch64", None), ("ARM64", None)],
    )
    def test_machine_names_are_normalized(self, machine, expected):
        assert convert_mrs.normalize_kernel_arch(machine) == expected

    def test_unsupported_machine_is_rejected(self):
        assert convert_mrs.normalize_kernel_arch("riscv64") is None

    def test_asset_name_encodes_architecture(self):
        assert convert_mrs.expected_kernel_asset_name("v1.19.32") == "mihomo-linux-amd64-v1.19.32.gz"

    def test_amd64_asset_is_selected_instead_of_arm64(self):
        assets = [
            asset("mihomo-linux-amd64-v1.19.32.gz"),
            asset("mihomo-linux-arm64-v1.19.32.gz"),
        ]
        got = convert_mrs.select_kernel_asset(assets, "v1.19.32")
        assert got["name"] == "mihomo-linux-amd64-v1.19.32.gz"

    def test_linux_arm64_is_rejected(self, monkeypatch):
        monkeypatch.setattr(convert_mrs.sys, "platform", "linux")
        monkeypatch.setattr(convert_mrs.platform, "machine", lambda: "aarch64")
        with pytest.raises(SystemExit) as exc:
            convert_mrs.ensure_kernel_platform()
        assert exc.value.code == 1

    def test_unsupported_linux_architecture_fails_before_download(self, monkeypatch):
        monkeypatch.setattr(convert_mrs.sys, "platform", "linux")
        monkeypatch.setattr(convert_mrs.platform, "machine", lambda: "riscv64")
        with pytest.raises(SystemExit) as exc:
            convert_mrs.ensure_kernel_platform()
        assert exc.value.code == 1

    def test_verify_current_kernel_runs_version_and_smoke_checks(self, monkeypatch, work_dir):
        calls = []
        monkeypatch.setattr(convert_mrs, "ensure_kernel_platform", lambda: None)
        monkeypatch.setattr(convert_mrs, "ensure_config_usable", lambda: None)
        monkeypatch.setattr(convert_mrs, "get_latest_mihomo", lambda **kwargs: calls.append("load"))
        monkeypatch.setattr(convert_mrs, "_verify_kernel", lambda *a, **k: calls.append("version") or "Mihomo")
        monkeypatch.setattr(convert_mrs, "_smoke_convert", lambda *a, **k: calls.append("smoke"))
        monkeypatch.setattr(convert_mrs.sys, "argv", ["convert_mrs.py", "--verify-current-kernel"])

        convert_mrs.main()

        assert calls == ["load", "smoke"]


class TestSelectKernelAsset:
    def test_matches_derived_asset_name(self):
        assets = [asset("mihomo-linux-amd64-v1.19.30.gz")]
        got = convert_mrs.select_kernel_asset(assets, "v1.19.30")
        assert got["url"] == "https://example.com/mihomo-linux-amd64-v1.19.30.gz"
        assert got["name"] == "mihomo-linux-amd64-v1.19.30.gz"
        assert got["digest"].startswith("sha256:")

    def test_digest_is_carried_through(self):
        assets = [asset("mihomo-linux-amd64-v1.19.30.gz", digest="sha256:deadbeef")]
        got = convert_mrs.select_kernel_asset(assets, "v1.19.30")
        assert got["digest"] == "sha256:deadbeef"

    def test_missing_digest_becomes_empty_string(self):
        assets = [{"name": "mihomo-linux-amd64-v1.19.30.gz", "browser_download_url": "https://example.com/x.gz"}]
        got = convert_mrs.select_kernel_asset(assets, "v1.19.30")
        assert got["digest"] == ""

    def test_other_version_returns_none(self):
        assets = [asset("mihomo-linux-amd64-v1.19.30.gz")]
        assert convert_mrs.select_kernel_asset(assets, "v1.19.31") is None

    def test_variants_are_never_selected(self):
        assets = [
            asset("mihomo-linux-amd64-go1.24-v1.19.32.gz"),
            asset("mihomo-linux-amd64-compatible-v1.19.32.gz"),
            asset("mihomo-linux-amd64-v3-v1.19.32.gz"),
        ]
        assert convert_mrs.select_kernel_asset(assets, "v1.19.32") is None

    def test_exact_name_wins_among_variants(self):
        assets = [
            asset("mihomo-linux-amd64-go1.24-v1.19.32.gz"),
            asset("mihomo-linux-amd64-compatible-v1.19.32.gz"),
            asset("mihomo-linux-amd64-v1.19.32.gz"),
        ]
        got = convert_mrs.select_kernel_asset(assets, "v1.19.32")
        assert got["url"] == "https://example.com/mihomo-linux-amd64-v1.19.32.gz"

    def test_empty_tag_returns_none(self):
        assert convert_mrs.select_kernel_asset([asset("mihomo-linux-amd64-v1.19.32.gz")], "") is None


class TestDownloadKernelDigest:
    def _payload(self, body=b"ELF-BODY-CONTENT"):
        import gzip
        import io

        buf = io.BytesIO()
        with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
            gz.write(body)
        return buf.getvalue()

    def _run(
        self,
        monkeypatch,
        work_dir,
        expected_digest,
        payload=None,
        *,
        request_url="https://example.com/k.gz",
        response_url=None,
        existing=None,
        on_read=None,
    ):
        import io as _io

        payload = payload if payload is not None else self._payload()
        kernel_dir = work_dir / "k"
        kernel_dir.mkdir(parents=True, exist_ok=True)
        target = kernel_dir / "kernel"
        if existing is not None:
            target.write_bytes(existing)

        class FakeResp(_io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, *args):
                if on_read is not None:
                    on_read()
                return super().read(*args)

        if response_url is not None:
            FakeResp.url = response_url

        monkeypatch.setattr(convert_mrs, "_open_url", lambda req, timeout=None: FakeResp(payload))
        monkeypatch.setattr(convert_mrs, "KERNEL_BIN", str(target))
        try:
            convert_mrs._download_kernel(
                request_url, expected_digest=expected_digest, max_retries=1, output_path=target
            )
            return True, target.read_bytes() if target.exists() else None
        except Exception as e:
            return False, e

    def test_correct_digest_accepted(self, work_dir, monkeypatch):
        import hashlib

        payload = self._payload()
        ok, data = self._run(monkeypatch, work_dir, "sha256:" + hashlib.sha256(payload).hexdigest(), payload=payload)
        assert ok is True
        assert data == payload

    def test_http_response_url_is_rejected(self, work_dir, monkeypatch):
        ok, err = self._run(
            monkeypatch,
            work_dir,
            "sha256:" + "0" * 64,
            response_url="http://mirror.example.com/k.gz",
        )
        assert ok is False
        assert "https" in str(err).lower()

    def test_http_request_url_is_rejected_before_fetch(self, work_dir, monkeypatch):
        called = []
        monkeypatch.setattr(convert_mrs, "_open_url", lambda *a, **k: called.append(True))
        with pytest.raises(ValueError, match="https"):
            convert_mrs._download_kernel(
                "http://example.com/k.gz",
                expected_digest="sha256:" + "0" * 64,
                max_retries=1,
            )
        assert called == []

    def test_wrong_digest_rejected_and_not_written(self, work_dir, monkeypatch):
        ok, err = self._run(monkeypatch, work_dir, "sha256:" + "0" * 64)
        assert ok is False
        assert "摘要不匹配" in str(err)
        kernel = work_dir / "k" / "kernel"
        assert not kernel.exists(), f"校验失败不得落盘，但 {kernel} 存在"

    def test_failure_preserves_concurrently_replaced_target(self, work_dir, monkeypatch):
        kernel = work_dir / "k" / "kernel"
        concurrent = b"valid-kernel-from-another-process"
        ok, err = self._run(
            monkeypatch,
            work_dir,
            "sha256:" + "0" * 64,
            existing=b"old-kernel",
            on_read=lambda: kernel.write_bytes(concurrent),
        )
        assert ok is False
        assert "摘要不匹配" in str(err)
        assert kernel.read_bytes() == concurrent
        assert list(kernel.parent.iterdir()) == [kernel]

    @pytest.mark.parametrize("variant", ("uppercase-algo", "no-prefix", "padded"))
    def test_digest_format_variants_rejected(self, work_dir, monkeypatch, variant):
        import hashlib

        payload = self._payload()
        hexdigest = hashlib.sha256(payload).hexdigest()
        expected = {
            "uppercase-algo": "SHA256:" + hexdigest,
            "no-prefix": hexdigest,
            "padded": "sha256:" + hexdigest + " ",
        }[variant]
        ok, err = self._run(monkeypatch, work_dir, expected)
        assert ok is False
        assert "digest" in str(err)

    def test_other_algorithm_fails_closed(self, work_dir, monkeypatch):
        ok, _err = self._run(monkeypatch, work_dir, "sha512:" + "0" * 128)
        assert ok is False, "未知算法必须响亮失败，不得静默通过"

    def test_empty_digest_is_refused(self, work_dir, monkeypatch):
        ok, err = self._run(monkeypatch, work_dir, "")
        assert ok is False, "上游未提供 digest 时必须拒绝下载，不得降级为仅校验解压后哈希"
        assert "digest" in str(err)

    def test_compressed_stream_size_capped(self, work_dir, monkeypatch):
        import hashlib
        import os as _os

        payload = self._payload(_os.urandom(4096))
        monkeypatch.setattr(convert_mrs, "MAX_KERNEL_BYTES", 64)
        ok, err = self._run(monkeypatch, work_dir, "sha256:" + hashlib.sha256(payload).hexdigest(), payload=payload)
        assert ok is False
        assert "压缩包超过上限" in str(err)


class TestNetworkTotalDeadline:
    def test_release_read_is_bounded_by_total_deadline(self, monkeypatch):
        clock = [0.0]

        class SlowResp:
            url = API_LATEST

            def __init__(self):
                self.sent = False

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _size=-1):
                if self.sent:
                    return b""
                self.sent = True
                clock[0] += 1000
                return b"{}"

        monkeypatch.setattr(convert_mrs.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(convert_mrs, "_open_url", lambda req, timeout=None: SlowResp())
        with pytest.raises(TimeoutError, match="总时限"):
            convert_mrs._fetch_latest_release_info(max_retries=1)

    def test_each_network_read_uses_remaining_socket_timeout(self, monkeypatch):
        clock = [0.0]

        class Socket:
            def __init__(self):
                self.timeouts = []

            def settimeout(self, value):
                self.timeouts.append(value)

        class Raw:
            def __init__(self, sock):
                self._sock = sock

        class Fp:
            def __init__(self, sock):
                self.raw = Raw(sock)

        class SlowResp:
            url = API_LATEST

            def __init__(self):
                self.sock = Socket()
                self.fp = Fp(self.sock)
                self.reads = 0

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _size=-1):
                self.reads += 1
                clock[0] += 40 if self.reads == 1 else 1000
                return b"{}" if self.reads == 1 else b""

        response = SlowResp()
        monkeypatch.setattr(convert_mrs.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(convert_mrs, "_open_url", lambda req, timeout=None: response)
        with pytest.raises(TimeoutError, match="总时限"):
            convert_mrs._fetch_latest_release_info(max_retries=1)
        assert response.sock.timeouts == [90, 50]

    def test_download_read_is_bounded_and_preserves_existing_target(self, monkeypatch, work_dir):
        clock = [0.0]
        target = work_dir / "kernel"
        target.write_bytes(b"old-kernel")

        class SlowResp:
            url = "https://example.com/k.gz"

            def __init__(self):
                self.sent = False

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, _size=-1):
                if self.sent:
                    return b""
                self.sent = True
                clock[0] += 1000
                return b"slow-chunk"

        monkeypatch.setattr(convert_mrs.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(convert_mrs, "_open_url", lambda req, timeout=None: SlowResp())
        with pytest.raises(TimeoutError, match="总时限"):
            convert_mrs._download_kernel(
                "https://example.com/k.gz",
                expected_digest="sha256:" + "0" * 64,
                max_retries=1,
                output_path=target,
            )
        assert target.read_bytes() == b"old-kernel"
        assert list(work_dir.iterdir()) == [target]


class TestVerifyKernelRequireSha:
    def test_missing_sha_rejected_when_required(self, work_dir):
        target = work_dir / "kernel"
        target.write_bytes(elf_binary(0x3E))
        with pytest.raises(ValueError, match="缺少可信解压 SHA-256"):
            convert_mrs.verify_kernel_file(str(target), "")

    def test_matching_sha_is_accepted(self, work_dir):
        target = work_dir / "kernel"
        payload = elf_binary(0x3E)
        target.write_bytes(payload)
        expected = hashlib.sha256(payload).hexdigest()
        assert convert_mrs.verify_kernel_file(str(target), expected) == expected

    def test_wrong_magic_rejected(self, work_dir):
        target = work_dir / "kernel"
        target.write_bytes(b"NOTELF" + b"\x00" * 32)
        with pytest.raises(ValueError, match="ELF"):
            convert_mrs.verify_kernel_file(str(target), "")

    def test_sha_mismatch_rejected(self, work_dir):
        target = work_dir / "kernel"
        target.write_bytes(elf_binary(0x3E))
        with pytest.raises(ValueError, match="哈希不匹配"):
            convert_mrs.verify_kernel_file(str(target), "0" * 64)


class TestVerifyKernelArchitecture:
    def test_expected_arch_mismatch_rejected(self, work_dir):
        target = work_dir / "kernel"
        target.write_bytes(elf_binary(0xB7))
        with pytest.raises(ValueError, match="架构"):
            convert_mrs.verify_kernel_file(str(target), hashlib.sha256(target.read_bytes()).hexdigest())

    def test_truncated_elf_header_rejected(self, work_dir):
        target = work_dir / "kernel"
        target.write_bytes(b"\x7fELF")
        with pytest.raises(ValueError, match="ELF 头不完整"):
            convert_mrs.verify_kernel_file(target, hashlib.sha256(target.read_bytes()).hexdigest())


class TestSetConfigField:
    def test_replaces_single_occurrence(self):
        text = 'mihomo:\n  pinned_version: "v1.19.30"\n'
        out = convert_mrs._set_config_field(text, "pinned_version", "v1.19.32")
        assert '"v1.19.32"' in out
        assert "v1.19.30" not in out

    def test_accepts_unquoted_values(self):
        text = "mihomo:\n  pinned_version: v1.0\n  kernel_sha256: 'aa'\n"
        assert 'pinned_version: "v2.0"' in convert_mrs._set_config_field(text, "pinned_version", "v2.0")
        assert 'kernel_sha256: "bb"' in convert_mrs._set_config_field(text, "kernel_sha256", "bb")

    def test_missing_key_exits(self):
        with pytest.raises(SystemExit) as exc:
            convert_mrs._set_config_field("mihomo:\n", "pinned_version", "v1")
        assert exc.value.code == 1

    def test_duplicate_key_exits(self):
        text = 'pinned_version: "a"\npinned_version: "b"\n'
        with pytest.raises(SystemExit) as exc:
            convert_mrs._set_config_field(text, "pinned_version", "c")
        assert exc.value.code == 1


class TestGetRuleType:
    def test_ipcidr(self):
        assert convert_mrs.get_rule_type(["direct", "ipcidr", "Owner", "cn.txt"]) == "ipcidr"

    def test_domain(self):
        assert convert_mrs.get_rule_type(["block", "domain", "Owner", "ads.txt"]) == "domain"

    def test_unknown(self):
        assert convert_mrs.get_rule_type(["misc", "Owner", "x.txt"]) is None

    def test_policy_segment_with_ip_substring_does_not_leak(self):
        assert convert_mrs.get_rule_type(["skip", "domain", "Owner", "ads.txt"]) == "domain"
        assert convert_mrs.get_rule_type(["skip", "ipcidr", "Owner", "cn.txt"]) == "ipcidr"


class TestHasValidContent:
    def test_only_comments_is_invalid(self, work_dir):
        target = work_dir / "only-comments.txt"
        target.write_text("# header\n\n# another\n", encoding="utf-8")
        assert convert_mrs.has_valid_content(str(target)) is False

    def test_rule_present_is_valid(self, work_dir):
        target = work_dir / "rules.txt"
        target.write_text("# header\nexample.com\n", encoding="utf-8")
        assert convert_mrs.has_valid_content(str(target)) is True

    def test_missing_file_is_a_read_error(self, work_dir, monkeypatch):
        with pytest.raises(FileNotFoundError):
            convert_mrs.has_valid_content(str(work_dir / "nope.txt"))

    @pytest.mark.parametrize("content", [b"# generated\n\xff\n", b"example.com\n\xff\n"])
    def test_invalid_utf8_raises_instead_of_empty_skip(self, work_dir, monkeypatch, content):
        target = work_dir / "broken.txt"
        target.write_bytes(content)
        with pytest.raises(UnicodeError):
            convert_mrs.has_valid_content(str(target))

    def test_read_error_is_not_empty_content(self, work_dir, monkeypatch):
        target = work_dir / "unreadable.txt"
        target.write_text("example.com\n", encoding="utf-8")
        monkeypatch.setattr("builtins.open", lambda *a, **k: (_ for _ in ()).throw(PermissionError("denied")))
        with pytest.raises(PermissionError):
            convert_mrs.has_valid_content(str(target))


class TestBumpConfig:
    def run_with(self, monkeypatch, work_dir, tag, assets, config_text):
        cfg = work_dir / "config.yaml"
        cfg.write_text(config_text, encoding="utf-8")
        monkeypatch.setattr(
            convert_mrs,
            "_fetch_latest_release_info",
            lambda max_retries=3, pinned=None: {"tag_name": tag, "assets": assets},
        )
        monkeypatch.chdir(work_dir)
        convert_mrs.bump_config()
        return cfg.read_text(encoding="utf-8")

    def test_same_tag_must_still_verify_asset(self, monkeypatch, work_dir):
        text = 'mihomo:\n  pinned_version: "v9.9.9"\n'
        with pytest.raises(SystemExit) as exc:
            self.run_with(monkeypatch, work_dir, "v9.9.9", [], text)
        assert exc.value.code == 1

    def test_missing_asset_exits(self, monkeypatch, work_dir):
        with pytest.raises(SystemExit) as exc:
            self.run_with(monkeypatch, work_dir, "v9.9.9", [], 'mihomo:\n  pinned_version: "v1.0.0"\n')
        assert exc.value.code == 1

    def test_missing_digest_exits(self, monkeypatch, work_dir):
        assets = [{"name": "mihomo-linux-amd64-v9.9.9.gz", "browser_download_url": "https://example.com/k.gz"}]
        with pytest.raises(SystemExit) as exc:
            self.run_with(monkeypatch, work_dir, "v9.9.9", assets, 'mihomo:\n  pinned_version: "v1.0.0"\n')
        assert exc.value.code == 1


class TestBumpConfigExactAsset:
    CONFIG = (
        "mihomo:\n"
        '  pinned_version: "v1.0.0"\n'
        '  kernel_asset_digest: "sha256:' + "a" * 64 + '"\n'
    )

    def _bump(self, monkeypatch, work_dir, tag, assets):
        (work_dir / "config.yaml").write_text(self.CONFIG, encoding="utf-8")
        monkeypatch.setattr(
            convert_mrs,
            "_fetch_latest_release_info",
            lambda max_retries=3, pinned=None: {"tag_name": tag, "assets": assets},
        )
        monkeypatch.chdir(work_dir)
        convert_mrs.bump_config()

    def test_no_guess_when_exact_asset_absent(self, monkeypatch, work_dir):
        assets = [
            asset("mihomo-linux-amd64-v9.9.8.gz"),
            asset("mihomo-linux-amd64-compatible-v9.9.9.gz"),
        ]
        with pytest.raises(SystemExit) as ei:
            self._bump(monkeypatch, work_dir, "v9.9.9", assets)
        assert ei.value.code == 1

    def test_selection_receives_the_target_tag(self, monkeypatch, work_dir):
        seen = {}

        def fake_select(assets, tag_name):
            seen.setdefault("calls", []).append(tag_name)
            return None

        monkeypatch.setattr(convert_mrs, "select_kernel_asset", fake_select)
        with pytest.raises(SystemExit):
            self._bump(monkeypatch, work_dir, "v9.9.9", [asset("mihomo-linux-amd64-v9.9.9.gz")])
        assert seen == {"calls": ["v9.9.9"]}

    def test_bump_rejects_arm64_only_release(self, monkeypatch, work_dir):
        assets = [asset("mihomo-linux-arm64-v9.9.9.gz")]
        downloads = []
        monkeypatch.setattr(convert_mrs, "_download_kernel", lambda *a, **k: downloads.append(a))
        with pytest.raises(SystemExit) as exc:
            self._bump(monkeypatch, work_dir, "v9.9.9", assets)
        assert exc.value.code == 1
        assert downloads == []


class TestBumpConfigTagValidation:
    def test_unsafe_tag_is_rejected(self, monkeypatch, work_dir):
        monkeypatch.chdir(work_dir)
        monkeypatch.setattr(
            convert_mrs,
            "_fetch_latest_release_info",
            lambda *a, **k: {"tag_name": "bad\n::error::x", "assets": []},
        )
        monkeypatch.setattr(convert_mrs, "error", lambda *a, **k: None)
        monkeypatch.setattr(convert_mrs, "gh_error", lambda *a, **k: None)
        with pytest.raises(SystemExit) as exc:
            convert_mrs.bump_config()
        assert exc.value.code == 1


class TestNoTokenInjection:
    def capture_requests(self, monkeypatch):
        requests = []

        def stop_after_capture(request, timeout=None):
            requests.append(request)
            raise RuntimeError("capture-only")

        monkeypatch.setattr(convert_mrs, "_open_url", stop_after_capture)
        monkeypatch.setattr(convert_mrs.time, "sleep", lambda _seconds: None)
        return requests

    def assert_unauthenticated(self, requests):
        assert requests
        for request in requests:
            headers = {key.lower() for key, _value in request.header_items()}
            assert "authorization" not in headers
            assert "proxy-authorization" not in headers

    def test_release_request_has_no_auth_headers(self, monkeypatch):
        requests = self.capture_requests(monkeypatch)
        with pytest.raises(RuntimeError, match="capture-only"):
            convert_mrs._fetch_latest_release_info(max_retries=1)
        self.assert_unauthenticated(requests)

    def test_download_request_has_no_auth_headers(self, monkeypatch):
        requests = self.capture_requests(monkeypatch)
        with pytest.raises(RuntimeError, match="capture-only"):
            convert_mrs._download_kernel(
                "https://example.com/kernel.gz", expected_digest="sha256:" + "0" * 64, max_retries=1
            )
        self.assert_unauthenticated(requests)


class TestConfigGuard:
    def break_yaml(self, monkeypatch, work_dir, exists=True):
        cfg = work_dir / "config.yaml"
        if exists:
            cfg.write_text(
                'mihomo:\n  pinned_version: "v1.19.30"\n',
                encoding="utf-8",
            )
        monkeypatch.setattr(config_loader, "_HAS_YAML", False)
        monkeypatch.setattr(config_loader, "_CONFIG_FILE", cfg)
        monkeypatch.setattr(config_loader, "_CONFIG", None)
        monkeypatch.chdir(work_dir)
        return cfg

    def test_config_without_pyyaml_is_not_silently_applied(self, monkeypatch, work_dir):
        self.break_yaml(monkeypatch, work_dir)
        with pytest.raises(config_loader.ConfigError, match="PyYAML 未安装"):
            config_loader.get("mihomo", "pinned_version", default="")

    def test_missing_pyyaml_hard_fails(self, monkeypatch, work_dir):
        self.break_yaml(monkeypatch, work_dir)
        with pytest.raises(SystemExit) as ei:
            convert_mrs.ensure_config_usable()
        assert ei.value.code == 1

    def test_main_aborts_before_bump_when_config_ignored(self, monkeypatch, work_dir):
        self.break_yaml(monkeypatch, work_dir)
        called = []
        monkeypatch.setattr(convert_mrs, "bump_config", lambda: called.append(True))
        monkeypatch.setattr(sys, "argv", ["convert_mrs.py", "--bump-config"])
        with pytest.raises(SystemExit) as ei:
            convert_mrs.main()
        assert ei.value.code == 1
        assert called == [], "配置未生效时不得进入 --bump-config"

    def test_yaml_available_loads_actual_config(self, monkeypatch, work_dir):
        cfg = work_dir / "config.yaml"
        cfg.write_text('mihomo:\n  pinned_version: "v1"\n', encoding="utf-8")
        monkeypatch.setattr(config_loader, "_CONFIG_FILE", cfg)
        monkeypatch.setattr(config_loader, "_CONFIG", None)

        convert_mrs.ensure_config_usable()

        assert config_loader.get("mihomo", "pinned_version") == "v1"


class TestBumpQueriesLatest:
    def test_bump_actually_requests_the_latest_url(self, monkeypatch, work_dir):
        seen = []

        def fake_urlopen(req, timeout=None):
            seen.append(req.full_url)
            raise RuntimeError("stop-after-recording")

        monkeypatch.setattr(convert_mrs, "_open_url", fake_urlopen)
        monkeypatch.setattr(convert_mrs.time, "sleep", lambda _s: None)
        monkeypatch.chdir(work_dir)
        (work_dir / "config.yaml").write_text(
            'mihomo:\n  pinned_version: "v1.19.30"\n  kernel_asset_digest: ""\n', encoding="utf-8"
        )
        with pytest.raises(RuntimeError):
            convert_mrs.bump_config()
        assert seen, "bump 路径没有发出任何请求"
        assert seen[0].endswith("/releases/latest"), seen[0]
        assert "/tags/" not in seen[0]


class TestGetLatestMihomo:
    PAYLOAD = elf_binary(0x3E)
    ARCHIVE = gzip.compress(PAYLOAD, mtime=0)
    DIGEST = "sha256:" + hashlib.sha256(ARCHIVE).hexdigest()

    def setup_kernel(self, monkeypatch, work_dir, *, cached=False):
        monkeypatch.setattr(convert_mrs, "KERNEL_CACHE_DIR", work_dir / "kernel")
        monkeypatch.setattr(convert_mrs, "EXPECTED_DIGEST", self.DIGEST)
        monkeypatch.setattr(convert_mrs, "PINNED_VERSION", "v1.2.3")
        monkeypatch.setattr(convert_mrs, "KERNEL_BIN", str(work_dir / "unused"))
        bin_path, archive = convert_mrs._kernel_cache_paths(self.DIGEST)
        bin_path.parent.mkdir(parents=True)
        if cached:
            archive.write_bytes(self.ARCHIVE)
        self.executed = []
        self.requests = []

        def run_kernel(candidate):
            self.executed.append(Path(candidate).read_bytes())
            return "Mihomo Meta v1.2.3"

        def open_url(request, timeout=None):
            self.requests.append(request.full_url)
            if request.full_url.endswith("/tags/v1.2.3"):
                return io.BytesIO(convert_mrs.json.dumps(self.release()).encode())
            return io.BytesIO(self.ARCHIVE)

        monkeypatch.setattr(convert_mrs, "_verify_kernel", run_kernel)
        monkeypatch.setattr(convert_mrs, "_open_url", open_url)
        monkeypatch.setattr(convert_mrs.time, "sleep", lambda *_: None)
        return bin_path, archive

    def release(self):
        return {"tag_name": "v1.2.3", "assets": [asset("mihomo-linux-amd64-v1.2.3.gz", self.DIGEST)]}

    def offline(self, monkeypatch):
        def fail(*args, **kwargs):
            raise OSError("offline")

        monkeypatch.setattr(convert_mrs, "_open_url", fail)

    def test_cache_paths_are_isolated_by_digest(self, monkeypatch, work_dir):
        self.setup_kernel(monkeypatch, work_dir)
        first = convert_mrs._kernel_cache_paths(self.DIGEST)
        second = convert_mrs._kernel_cache_paths("sha256:" + "f" * 64)
        assert first[0].parent != second[0].parent
        assert first[1].name == "mihomo.gz"

    def test_digest_cache_cannot_escape_into_protected_directory(self, monkeypatch, work_dir):
        bin_path, archive = self.setup_kernel(monkeypatch, work_dir)
        archive.symlink_to(Path(convert_mrs.__file__))
        with pytest.raises(SystemExit):
            convert_mrs.get_latest_mihomo()
        assert self.requests == []
        assert self.executed == []
        assert archive.is_symlink()
        assert not bin_path.exists()

    def test_legacy_elf_cache_is_not_trusted(self, monkeypatch, work_dir):
        bin_path, archive = self.setup_kernel(monkeypatch, work_dir)
        legacy = work_dir / "kernel" / "amd64" / "mihomo"
        legacy.write_bytes(self.PAYLOAD)
        self.offline(monkeypatch)
        with pytest.raises(SystemExit):
            convert_mrs.get_latest_mihomo()
        assert self.executed == []
        assert legacy.read_bytes() == self.PAYLOAD
        assert not archive.exists()
        assert not bin_path.exists()

    def test_verified_archive_rebuilds_tampered_elf_offline(self, monkeypatch, work_dir):
        bin_path, archive = self.setup_kernel(monkeypatch, work_dir, cached=True)
        bin_path.write_bytes(b"tampered ELF")
        self.offline(monkeypatch)
        convert_mrs.get_latest_mihomo()
        assert self.executed == [self.PAYLOAD]
        assert bin_path.read_bytes() == self.PAYLOAD
        assert archive.read_bytes() == self.ARCHIVE

    @pytest.mark.parametrize("cached", [False, True])
    def test_download_installs_verified_kernel_and_archive(self, monkeypatch, work_dir, cached):
        bin_path, archive = self.setup_kernel(monkeypatch, work_dir, cached=cached)
        if cached:
            archive.write_bytes(b"tampered gzip")
        convert_mrs.get_latest_mihomo()
        assert self.requests == [
            "https://api.github.com/repos/MetaCubeX/mihomo/releases/tags/v1.2.3",
            "https://example.com/mihomo-linux-amd64-v1.2.3.gz",
        ]
        assert self.executed == [self.PAYLOAD]
        assert bin_path.read_bytes() == self.PAYLOAD
        assert archive.read_bytes() == self.ARCHIVE

    @pytest.mark.parametrize("problem", ["wrong-tag", "missing-asset", "digest-drift"])
    def test_release_metadata_mismatch_rejects_even_with_cache(self, monkeypatch, work_dir, problem):
        bin_path, archive = self.setup_kernel(monkeypatch, work_dir, cached=True)
        bin_path.write_bytes(self.PAYLOAD)
        release = self.release()
        if problem == "wrong-tag":
            release["tag_name"] = "v9.9.9"
        elif problem == "missing-asset":
            release["assets"] = []
        else:
            release["assets"][0]["digest"] = "sha256:" + "f" * 64
        monkeypatch.setattr(convert_mrs, "_fetch_latest_release_info", lambda **kwargs: release)
        with pytest.raises(SystemExit) as exc:
            convert_mrs.get_latest_mihomo(force_download=True)
        assert exc.value.code == 1
        assert self.requests == []
        assert self.executed == []
        assert archive.read_bytes() == self.ARCHIVE
        assert bin_path.read_bytes() == self.PAYLOAD

    def test_print_hash_mode_preserves_cached_kernel(self, monkeypatch, work_dir, capsys):
        bin_path, archive = self.setup_kernel(monkeypatch, work_dir, cached=True)
        bin_path.write_bytes(b"untrusted")
        monkeypatch.setattr(sys, "argv", ["convert_mrs.py", "--print-kernel-hash"])
        convert_mrs.main()
        assert hashlib.sha256(self.PAYLOAD).hexdigest() in capsys.readouterr().out
        assert self.executed == []
        assert self.requests == []
        assert bin_path.read_bytes() == b"untrusted"
        assert archive.read_bytes() == self.ARCHIVE

    def test_post_download_sha_mismatch_exits(self, monkeypatch, work_dir):
        bin_path, archive = self.setup_kernel(monkeypatch, work_dir)
        original = convert_mrs.verify_kernel_file

        def corrupt_candidate(path, expected_sha):
            path.write_bytes(self.PAYLOAD + b"corrupt")
            return original(path, expected_sha)

        monkeypatch.setattr(convert_mrs, "verify_kernel_file", corrupt_candidate)
        with pytest.raises(SystemExit):
            convert_mrs.get_latest_mihomo()
        assert self.executed == []
        assert not bin_path.exists()
        assert not archive.exists()

    @pytest.mark.parametrize("cached", [False, True])
    def test_failed_candidate_preserves_existing_cache(self, monkeypatch, work_dir, cached):
        bin_path, archive = self.setup_kernel(monkeypatch, work_dir, cached=cached)
        if cached:
            bin_path.write_bytes(self.PAYLOAD)
        calls = []

        def fail(candidate):
            calls.append(Path(candidate))
            return "unknown"

        monkeypatch.setattr(convert_mrs, "_verify_kernel", fail)
        with pytest.raises(SystemExit):
            convert_mrs.get_latest_mihomo(force_download=True)
        assert len(calls) == 1 and calls[0] != bin_path
        assert bin_path.exists() == cached
        assert archive.exists() == cached
        if cached:
            assert archive.read_bytes() == self.ARCHIVE
            assert bin_path.read_bytes() == self.PAYLOAD

    def test_fetch_failure_without_usable_cache_exits(self, monkeypatch, work_dir):
        bin_path, archive = self.setup_kernel(monkeypatch, work_dir, cached=True)
        archive.write_bytes(b"invalid")
        self.offline(monkeypatch)
        with pytest.raises(SystemExit):
            convert_mrs.get_latest_mihomo()
        assert self.executed == []
        assert not bin_path.exists()
        assert archive.read_bytes() == b"invalid"

    @pytest.mark.parametrize(
        ("payload", "limit"),
        [(gzip.compress(b"X" * 4096, mtime=0), 128), (gzip.compress(elf_binary(0xB7), mtime=0), 1024)],
        ids=["decompression-limit", "wrong-elf-machine"],
    )
    def test_pinned_archive_must_still_pass_extraction_and_elf_checks(self, monkeypatch, work_dir, payload, limit):
        self.setup_kernel(monkeypatch, work_dir)
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        monkeypatch.setattr(convert_mrs, "EXPECTED_DIGEST", digest)
        monkeypatch.setattr(convert_mrs, "MAX_KERNEL_BYTES", limit)
        binary, archive = convert_mrs._kernel_cache_paths(digest)
        archive.parent.mkdir(parents=True)
        archive.write_bytes(payload)
        self.offline(monkeypatch)
        with pytest.raises(SystemExit):
            convert_mrs.get_latest_mihomo()
        assert self.executed == []
        assert not binary.exists()
        assert archive.read_bytes() == payload

    def test_platform_guard_exits_off_linux(self, monkeypatch):
        monkeypatch.setattr(convert_mrs.sys, "platform", "win32")
        with pytest.raises(SystemExit) as exc:
            convert_mrs.ensure_kernel_platform()
        assert exc.value.code == 1


class TestConvertOutput:
    def run_conversion(self, monkeypatch, work_dir, output):
        src = work_dir / "src"
        dst = work_dir / "dst"
        src.mkdir()
        dst.mkdir()
        (src / "rules.txt").write_text("example.com\n", encoding="utf-8")
        monkeypatch.setattr(convert_mrs, "SRC_ROOT", str(src))
        monkeypatch.setattr(convert_mrs, "DST_ROOT", str(dst))
        monkeypatch.setattr(convert_mrs, "ensure_kernel_platform", lambda: None)
        monkeypatch.setattr(convert_mrs, "ensure_config_usable", lambda: None)
        monkeypatch.setattr(convert_mrs, "ensure_products_anchored", lambda: None)
        monkeypatch.setattr(convert_mrs, "get_latest_mihomo", lambda: None)
        monkeypatch.setattr(convert_mrs, "get_rule_type", lambda _parts: "domain")
        monkeypatch.setattr(convert_mrs, "write_summary", lambda *a, **k: None)
        monkeypatch.setattr(convert_mrs.subprocess, "run", lambda cmd, **k: Path(cmd[-1]).write_bytes(output))
        monkeypatch.setattr(sys, "argv", ["convert_mrs.py"])
        for name in ("info", "warning", "error", "success", "group_start", "group_end"):
            monkeypatch.setattr(convert_mrs, name, lambda *a, **k: None)

    def test_zero_exit_with_empty_output_is_failure(self, monkeypatch, work_dir):
        self.run_conversion(monkeypatch, work_dir, b"")
        with pytest.raises(SystemExit) as exc:
            convert_mrs.main()
        assert exc.value.code == 1

    def test_invalid_utf8_txt_is_failure_not_skip(self, monkeypatch, work_dir):
        self.run_conversion(monkeypatch, work_dir, valid_mrs_bytes())
        (work_dir / "src" / "rules.txt").write_bytes(b"# generated\n\xff\n")
        summaries = []
        monkeypatch.setattr(convert_mrs, "write_summary", lambda stats, _t: summaries.append(dict(stats)))
        calls = []
        monkeypatch.setattr(convert_mrs.subprocess, "run", lambda *a, **k: calls.append(a))

        with pytest.raises(SystemExit) as exc:
            convert_mrs.main()

        assert exc.value.code == 1
        assert summaries == [{"success": 0, "failed": 1, "skipped": 0, "total": 1}]
        assert calls == []

    def test_zero_exit_with_valid_mrs_file_succeeds(self, monkeypatch, work_dir):
        self.run_conversion(monkeypatch, work_dir, valid_mrs_bytes())
        with pytest.raises(SystemExit) as exc:
            convert_mrs.main()
        assert exc.value.code == 0

    @pytest.mark.parametrize("stale_name", ["rules.mrs", "stale.md"])
    def test_cleanup_failure_aborts_even_when_conversion_would_succeed(self, monkeypatch, work_dir, capsys, stale_name):
        self.run_conversion(monkeypatch, work_dir, valid_mrs_bytes())
        output = work_dir / "dst"
        stale = output / stale_name
        stale.write_bytes(b"stale-output")
        monkeypatch.setattr(convert_mrs, "clean_directory", lambda _path: [(str(stale), "locked")])

        with pytest.raises(SystemExit) as exc:
            convert_mrs.main()

        assert exc.value.code == 1
        assert "清理失败" in capsys.readouterr().out
        assert stale.read_bytes() == b"stale-output"
        assert list(output.iterdir()) == [stale]

    def test_undecodable_kernel_output_fails_single_file(self, monkeypatch, work_dir):
        self.run_conversion(monkeypatch, work_dir, b"ignored")
        summaries = []
        monkeypatch.setattr(convert_mrs, "write_summary", lambda stats, _t: summaries.append(dict(stats)))

        def fake_run(cmd, **_kwargs):
            Path(cmd[-1]).write_bytes(b"partial-mrs")
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        monkeypatch.setattr(convert_mrs.subprocess, "run", fake_run)

        with pytest.raises(SystemExit) as exc:
            convert_mrs.main()

        assert exc.value.code == 1
        assert summaries == [{"success": 0, "failed": 1, "skipped": 0, "total": 1}]
        assert not (work_dir / "dst" / "rules.mrs").exists()
        assert not list((work_dir / "dst").glob(".convert-*")), "失败后必须清理临时文件"


class TestMissingSourceKeepsPreviousOutput:
    def test_missing_source_aborts_before_cleanup(self, monkeypatch, work_dir):
        dst = work_dir / "dst"
        dst.mkdir()
        stale = dst / "rules.mrs"
        stale.write_bytes(b"old-mrs")
        monkeypatch.setattr(convert_mrs, "SRC_ROOT", str(work_dir / "missing-src"))
        monkeypatch.setattr(convert_mrs, "DST_ROOT", str(dst))
        monkeypatch.setattr(convert_mrs, "ensure_kernel_platform", lambda: None)
        monkeypatch.setattr(convert_mrs, "ensure_config_usable", lambda: None)
        monkeypatch.setattr(convert_mrs, "ensure_products_anchored", lambda: None)
        kernel_prep = []
        monkeypatch.setattr(convert_mrs, "get_latest_mihomo", lambda *a, **k: kernel_prep.append(True))
        cleaned = []
        monkeypatch.setattr(convert_mrs, "clean_directory", lambda path: cleaned.append(path) or [])
        monkeypatch.setattr(sys, "argv", ["convert_mrs.py"])
        for name in ("info", "warning", "error", "success", "group_start", "group_end"):
            monkeypatch.setattr(convert_mrs, name, lambda *a, **k: None)

        with pytest.raises(SystemExit) as exc:
            convert_mrs.main()

        assert exc.value.code == 1
        assert cleaned == [], "缺失源目录时不得清理输出目录"
        assert kernel_prep == []
        assert stale.read_bytes() == b"old-mrs"


class TestSmokeConvert:
    def prepare(self, monkeypatch, work_dir):
        monkeypatch.setattr(convert_mrs, "KERNEL_CACHE_DIR", work_dir)
        monkeypatch.setattr(convert_mrs, "KERNEL_BIN", str(work_dir / "mihomo"))
        for name in ("info", "warning", "error", "success", "group_start", "group_end"):
            monkeypatch.setattr(convert_mrs, name, lambda *a, **k: None)

    def test_success_cleans_up_temp_files(self, monkeypatch, work_dir):
        self.prepare(monkeypatch, work_dir)
        behaviors = []

        def fake_run(cmd, **_kwargs):
            behaviors.append(cmd[2])
            rules = Path(cmd[-2]).read_text().splitlines()
            encoder = domain_mrs_bytes if cmd[2] == "domain" else ipcidr_mrs_bytes
            Path(cmd[-1]).write_bytes(encoder(rules))

        monkeypatch.setattr(convert_mrs.subprocess, "run", fake_run)

        convert_mrs._smoke_convert()

        assert behaviors == ["domain", "ipcidr"]
        assert not list(work_dir.iterdir())

    @pytest.mark.parametrize("behavior", ["domain", "ipcidr"])
    def test_structurally_valid_unrelated_rules_are_rejected(self, monkeypatch, work_dir, behavior):
        self.prepare(monkeypatch, work_dir)
        substitutes = {
            "domain": "smoke-test.com\n+.example.net\n",
            "ipcidr": "1.1.1.0/24\n172.16.0.0/12\n2001:db8:1::/48\n",
        }

        def fake_run(cmd, **_kwargs):
            rules = Path(cmd[-2]).read_text().splitlines()
            if cmd[2] == behavior:
                encoder = domain_mrs_bytes if behavior == "domain" else ipcidr_mrs_bytes
                Path(cmd[-1]).write_bytes(encoder(substitutes[behavior].splitlines()))
            else:
                encoder = domain_mrs_bytes if cmd[2] == "domain" else ipcidr_mrs_bytes
                Path(cmd[-1]).write_bytes(encoder(rules))

        monkeypatch.setattr(convert_mrs.subprocess, "run", fake_run)

        with pytest.raises(SystemExit) as exc:
            convert_mrs._smoke_convert()

        assert exc.value.code == 1
        assert not list(work_dir.iterdir())

    def test_kernel_failure_exits(self, monkeypatch, work_dir):
        self.prepare(monkeypatch, work_dir)

        def fake_run(cmd, **_kwargs):
            raise subprocess.CalledProcessError(1, cmd, stderr="boom")

        monkeypatch.setattr(convert_mrs.subprocess, "run", fake_run)

        with pytest.raises(SystemExit) as exc:
            convert_mrs._smoke_convert()

        assert exc.value.code == 1

    def test_missing_output_exits(self, monkeypatch, work_dir):
        self.prepare(monkeypatch, work_dir)
        monkeypatch.setattr(convert_mrs.subprocess, "run", lambda cmd, **k: None)

        with pytest.raises(SystemExit) as exc:
            convert_mrs._smoke_convert()

        assert exc.value.code == 1

    def test_stale_output_does_not_pass_smoke(self, monkeypatch, work_dir):
        self.prepare(monkeypatch, work_dir)
        (work_dir / "smoke-output.mrs").write_bytes(b"stale")
        monkeypatch.setattr(convert_mrs.subprocess, "run", lambda cmd, **k: None)

        with pytest.raises(SystemExit) as exc:
            convert_mrs._smoke_convert()

        assert exc.value.code == 1
        assert (work_dir / "smoke-output.mrs").read_bytes() == b"stale"

    @pytest.mark.parametrize("nested_fails", [False, True])
    def test_overlapping_smokes_use_independent_files(self, monkeypatch, work_dir, nested_fails):
        self.prepare(monkeypatch, work_dir)
        sources = []
        nested = False

        def fake_run(cmd, **_kwargs):
            nonlocal nested
            source = Path(cmd[-2])
            rules = source.read_text().splitlines()
            sources.append(source)
            if not nested:
                nested = True
                if nested_fails:
                    with pytest.raises(SystemExit):
                        convert_mrs._smoke_convert()
                else:
                    convert_mrs._smoke_convert()
                assert source.read_text().splitlines() == rules
            elif nested_fails and source.parent != sources[0].parent:
                raise subprocess.CalledProcessError(1, cmd)
            encoder = domain_mrs_bytes if cmd[2] == "domain" else ipcidr_mrs_bytes
            Path(cmd[-1]).write_bytes(encoder(rules))

        monkeypatch.setattr(convert_mrs.subprocess, "run", fake_run)
        convert_mrs._smoke_convert()
        assert len(sources) == (3 if nested_fails else 4)
        assert len({source.parent for source in sources}) == 2
        assert not list(work_dir.iterdir())

    def test_undecodable_output_exits_and_cleans_up(self, monkeypatch, work_dir):
        self.prepare(monkeypatch, work_dir)

        def fake_run(cmd, **_kwargs):
            Path(cmd[-1]).write_bytes(b"partial")
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

        monkeypatch.setattr(convert_mrs.subprocess, "run", fake_run)

        with pytest.raises(SystemExit) as exc:
            convert_mrs._smoke_convert()

        assert exc.value.code == 1
        assert not (work_dir / "smoke-input.txt").exists()
        assert not (work_dir / "smoke-output.mrs").exists()


class TestBumpConfigRecomputesSameTag:
    TAG = "v9.9.9"
    PAYLOAD = elf_binary(0x3E)
    ARCHIVE = gzip.compress(PAYLOAD, mtime=0)
    DIGEST = "sha256:" + hashlib.sha256(ARCHIVE).hexdigest()

    def config_text(self, tag=None, digest=None):
        return (
            "mihomo:\n"
            f'  pinned_version: "{self.TAG if tag is None else tag}"\n'
            f'  kernel_asset_digest: "{self.DIGEST if digest is None else digest}"\n'
        )

    def release_assets(self, tag=None):
        target = self.TAG if tag is None else tag
        return [asset(f"mihomo-linux-amd64-{target}.gz", self.DIGEST)]

    def run_bump(self, monkeypatch, work_dir, config_text, *, tag=None, assets=None):
        cfg = work_dir / "config.yaml"
        cfg.write_text(config_text, encoding="utf-8")
        os.chmod(cfg, 0o400)
        gh_output = work_dir / "gh_output.txt"
        monkeypatch.chdir(work_dir)
        monkeypatch.setenv("GITHUB_OUTPUT", str(gh_output))
        monkeypatch.setattr(convert_mrs, "KERNEL_CACHE_DIR", work_dir / "cache")
        monkeypatch.setattr(convert_mrs, "KERNEL_BIN", str(work_dir / "cache" / "mihomo"))
        monkeypatch.setattr(
            convert_mrs,
            "_fetch_latest_release_info",
            lambda max_retries=3, pinned=None: {
                "tag_name": self.TAG if tag is None else tag,
                "assets": self.release_assets(tag) if assets is None else assets,
            },
        )
        downloads = []

        def open_url(request, timeout=None):
            downloads.append(request.full_url)
            return io.BytesIO(self.ARCHIVE)

        monkeypatch.setattr(convert_mrs, "_open_url", open_url)
        monkeypatch.setattr(convert_mrs.time, "sleep", lambda *_: None)
        kernel_runs = []
        def run_kernel(candidate):
            kernel_runs.append(Path(candidate).read_bytes())
            return "Mihomo Meta v9.9.9"

        monkeypatch.setattr(convert_mrs, "_verify_kernel", run_kernel)
        smoke = []
        monkeypatch.setattr(convert_mrs, "_smoke_convert", lambda candidate: smoke.append(Path(candidate).read_bytes()))
        for name in ("info", "warning", "error", "success", "group_start", "group_end", "gh_error"):
            monkeypatch.setattr(convert_mrs, name, lambda *a, **k: None)
        convert_mrs.bump_config()
        return cfg, gh_output, downloads, kernel_runs, smoke

    def test_exact_match_is_noop_after_recompute(self, monkeypatch, work_dir):
        text = self.config_text()
        cfg, gh_output, downloads, kernel_runs, smoke = self.run_bump(monkeypatch, work_dir, text)

        assert cfg.read_text(encoding="utf-8") == text
        assert not gh_output.exists(), "完全匹配时不得输出 changed"
        assert downloads == [f"https://example.com/mihomo-linux-amd64-{self.TAG}.gz"]
        assert kernel_runs == []
        assert smoke == []

    def test_empty_digest_is_recomputed_and_reported(self, monkeypatch, work_dir):
        cfg, gh_output, _downloads, kernel_runs, smoke = self.run_bump(
            monkeypatch, work_dir, self.config_text(digest="")
        )

        assert cfg.read_text(encoding="utf-8") == self.config_text()
        assert gh_output.read_text(encoding="utf-8") == f"changed=true\ntag={self.TAG}\n"
        assert kernel_runs == smoke == [self.PAYLOAD]
        assert stat.S_IMODE(cfg.stat().st_mode) == 0o400
        assert not list(work_dir.glob(".config.yaml.*")), "原子写入不得残留临时文件"

    def test_drifted_digest_is_rejected(self, monkeypatch, work_dir):
        text = self.config_text(digest="sha256:" + "0" * 64)
        with pytest.raises(SystemExit) as exc:
            self.run_bump(monkeypatch, work_dir, text)

        assert exc.value.code == 1
        assert (work_dir / "config.yaml").read_text(encoding="utf-8") == text
        assert not (work_dir / "gh_output.txt").exists()

    def test_new_tag_rewrites_both_pin_fields(self, monkeypatch, work_dir):
        text = self.config_text(tag="v1.0.0", digest="sha256:" + "a" * 64)
        cfg, gh_output, downloads, kernel_runs, smoke = self.run_bump(monkeypatch, work_dir, text)

        assert cfg.read_text(encoding="utf-8") == self.config_text()
        assert gh_output.read_text(encoding="utf-8") == f"changed=true\ntag={self.TAG}\n"
        assert downloads == [f"https://example.com/mihomo-linux-amd64-{self.TAG}.gz"]
        assert kernel_runs == smoke == [self.PAYLOAD]

    @pytest.mark.parametrize("missing", ["asset", "digest"])
    def test_same_tag_missing_requirements_fail_closed(self, missing, monkeypatch, work_dir):
        text = self.config_text()
        assets = [] if missing == "asset" else [asset(f"mihomo-linux-amd64-{self.TAG}.gz", digest="")]
        with pytest.raises(SystemExit) as exc:
            self.run_bump(monkeypatch, work_dir, text, assets=assets)

        assert exc.value.code == 1
        assert (work_dir / "config.yaml").read_text(encoding="utf-8") == text
        assert not (work_dir / "gh_output.txt").exists()
