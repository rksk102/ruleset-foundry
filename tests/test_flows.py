"""进程内驱动 main() 与 convert_mrs.main()：补上编排路径的覆盖。"""

import base64
import gzip
import hashlib
import os
import subprocess
import sys
from pathlib import Path

import convert_mrs
import main
import manifest
import merger
import pytest

SCRIPTS = str(Path(__file__).resolve().parent.parent / "scripts")

SOURCES = """[policy:reject]
[type:domain]
[domain-kind:exact]
https://raw.githubusercontent.com/o/keep/keep.txt
https://raw.githubusercontent.com/o/drop/drop.txt
"""


class TestConfigDirsWiring:
    def test_product_dirs_and_readme_dirs_follow_config(self, work_dir):
        (work_dir / "config.yaml").write_text(
            'paths:\n  merged_output_dir: "out-txt"\n  mrs_output_dir: "out-mrs"\n', encoding="utf-8"
        )
        child = (
            "import gen_readme, release_handler\n"
            "print(release_handler.product_dirs())\n"
            "print(sorted(release_handler.TARGET_CONFIG))\n"
            "print(gen_readme.DIR_RULES.endswith('out-txt'),"
            " gen_readme.DIR_MRS.endswith('out-mrs'))\n"
        )
        env = dict(os.environ, PYTHONPATH=SCRIPTS, PYTHONIOENCODING="utf-8")
        proc = subprocess.run(
            [sys.executable, "-c", child],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=60,
        )
        out = (proc.stdout or "").strip()
        assert "('out-txt', 'out-mrs')" in out, out or proc.stderr
        assert "['out-mrs', 'out-txt']" in out, out
        assert "True True" in out, out


PAYLOADS = {
    "keep.txt": b"a.example\nb.example\n",
    "drop.txt": b"c.example\n",
}


class TestMainFlow:
    def setup_run(self, monkeypatch, work_dir, sources=SOURCES, payloads=None, allow_partial=False):
        payloads = PAYLOADS if payloads is None else payloads
        rulesets = work_dir / "rulesets"
        sources_file = work_dir / "sources.urls"
        sources_file.write_text(sources, encoding="utf-8")
        monkeypatch.setattr(main, "SOURCES_FILE", str(sources_file))
        monkeypatch.setattr(main, "RULESETS_DIR", rulesets)
        monkeypatch.setattr(main, "MANIFEST_FILE", rulesets / "products.manifest")
        monkeypatch.setattr(main, "ALLOW_PARTIAL", allow_partial)
        monkeypatch.setattr(main, "MIN_SUCCESS_RATIO", 0.0)
        monkeypatch.setattr(main, "UNRECOGNIZED_WARN_RATIO", 0.10)
        monkeypatch.setattr(main, "UNRECOGNIZED_MIN_LINES", 20)

        async def fake_download_all(tasks):
            results = []
            for task in tasks:
                name = task["url"].rsplit("/", 1)[-1]
                body = payloads.get(name)
                results.append((task, body, None if body is not None else "下载失败"))
            return results

        monkeypatch.setattr(main, "download_all", fake_download_all)
        return rulesets

    def manifest_entries(self, rulesets):
        loaded = manifest.load_manifest(rulesets / "products.manifest")
        return sorted(loaded.entries) if loaded else None

    def disk_entries(self, rulesets):
        return sorted(str(p.relative_to(rulesets)).replace("\\", "/") for p in rulesets.rglob("*.txt"))

    def test_healthy_run_writes_a_manifest_matching_disk(self, monkeypatch, work_dir):
        rulesets = self.setup_run(monkeypatch, work_dir)

        main.main()

        assert self.manifest_entries(rulesets) == self.disk_entries(rulesets)
        assert self.disk_entries(rulesets) == ["block/domain/o/drop.txt", "block/domain/o/keep.txt"]

    def test_stale_orphan_is_cleaned_and_never_recorded(self, monkeypatch, work_dir):
        rulesets = self.setup_run(monkeypatch, work_dir)
        main.main()

        sources = SOURCES.replace("https://raw.githubusercontent.com/o/drop/drop.txt\n", "")
        self.setup_run(monkeypatch, work_dir, sources=sources)
        main.main()

        assert self.disk_entries(rulesets) == ["block/domain/o/keep.txt"]
        assert self.manifest_entries(rulesets) == ["block/domain/o/keep.txt"], "被清理掉的孤儿不得留在产物清单里"

    def test_degraded_run_preserves_verifiable_previous_products(self, monkeypatch, work_dir):
        rulesets = self.setup_run(monkeypatch, work_dir)
        main.main()
        before = {rel: (rulesets / rel).read_bytes() for rel in self.disk_entries(rulesets)}
        before_manifest = (rulesets / "products.manifest").read_bytes()

        payloads = dict(PAYLOADS, **{"drop.txt": None})
        self.setup_run(monkeypatch, work_dir, payloads=payloads)
        with pytest.raises(SystemExit) as exc:
            main.main()

        assert exc.value.code == 1
        assert self.disk_entries(rulesets) == ["block/domain/o/drop.txt", "block/domain/o/keep.txt"]
        assert {rel: (rulesets / rel).read_bytes() for rel in before} == before
        assert (rulesets / "products.manifest").read_bytes() == before_manifest
        assert not (rulesets / "sync-summary.txt").exists()
        monkeypatch.setattr(merger, "SOURCE_DIR", str(rulesets))
        assert merger.load_and_verify_source_manifest() is not None

    def test_degraded_summary_symlink_cannot_overwrite_config_and_retry_recovers(
        self, monkeypatch, work_dir
    ):
        rulesets = self.setup_run(monkeypatch, work_dir)
        main.main()
        settings = work_dir / "settings.yml"
        original = b"behavior:\n  allow_partial: false\n"
        settings.write_bytes(original)
        summary = rulesets / "sync-summary.txt"
        summary.symlink_to("../settings.yml")

        payloads = dict(PAYLOADS, **{"drop.txt": None})
        self.setup_run(monkeypatch, work_dir, payloads=payloads)
        with pytest.raises(SystemExit) as exc:
            main.main()

        assert exc.value.code == 1
        assert settings.read_bytes() == original
        assert not summary.exists()
        monkeypatch.setattr(merger, "SOURCE_DIR", str(rulesets))
        assert merger.load_and_verify_source_manifest() is not None

        self.setup_run(monkeypatch, work_dir)
        main.main()
        assert settings.read_bytes() == original
        assert not summary.exists()

    @pytest.mark.parametrize("defect", ["hosts", "empty-payload", "mapped-boundary", "base64-mixed"])
    def test_rejected_ip_inputs_preserve_previous_generation(self, monkeypatch, work_dir, defect):
        sources = "[policy:direct]\n[type:ipcidr]\nhttps://raw.githubusercontent.com/o/keep/keep.txt\n"
        rulesets = self.setup_run(
            monkeypatch, work_dir, sources=sources, payloads={"keep.txt": b"198.51.100.0/24\n"}
        )
        main.main()
        product = rulesets / "direct" / "ipcidr" / "o" / "keep.txt"
        before_product = product.read_bytes()
        before_manifest = (rulesets / "products.manifest").read_bytes()
        if defect == "hosts":
            raw = b"0.0.0.0 IP-CIDR,192.0.2.0/24\n"
        elif defect == "empty-payload":
            lines = [f"10.0.0.{i}/32" for i in range(1, 181)] + [f"bad-{i}" for i in range(20)]
            raw = ("\n".join(lines) + "\nIP-CIDR,\n").encode()
        elif defect == "base64-mixed":
            raw = base64.b64encode(b"192.0.2.0/24\nnot-a-cidr")
        else:
            raw = b"::fffe:0:0/95\n"
        self.setup_run(monkeypatch, work_dir, sources=sources, payloads={"keep.txt": raw})

        with pytest.raises(SystemExit) as exc:
            main.main()

        assert exc.value.code == 1
        assert product.read_bytes() == before_product
        assert (rulesets / "products.manifest").read_bytes() == before_manifest
        assert not list(rulesets.glob(".staging-*"))

    def test_complete_ip_address_family_aborts_even_with_partial_enabled(self, monkeypatch, work_dir, capsys):
        sources = SOURCES + "[policy:direct]\n[type:ipcidr]\nhttps://raw.githubusercontent.com/o/ip/ip.txt\n"
        rulesets = self.setup_run(
            monkeypatch, work_dir, sources=sources, payloads={**PAYLOADS, "ip.txt": b"192.0.2.0/24\n"}
        )
        main.main()
        files = [rulesets / rel for rel in self.disk_entries(rulesets)] + [rulesets / manifest.MANIFEST_NAME]
        before = {path: path.read_bytes() for path in files}
        capsys.readouterr()
        self.setup_run(
            monkeypatch, work_dir, sources=sources,
            payloads={**PAYLOADS, "keep.txt": b"new.example\n", "ip.txt": b"0.0.0.0/1\n128.0.0.0/1\n"},
            allow_partial=True,
        )

        with pytest.raises(SystemExit) as exc:
            main.main()

        assert exc.value.code == 1
        output = capsys.readouterr().out
        assert "::error::拒绝生成" in output and "覆盖整个 IPv4 地址族" in output
        assert {path: path.read_bytes() for path in files} == before
        assert not list(rulesets.glob(".staging-*"))

    @pytest.mark.parametrize(
        ("raw", "expected_error"),
        [
            (b'"payload": [good.example, false, null]', "YAML 非字符串或空规则候选 2 项，已拒绝"),
            (b"{rules: [good.example, false, null]}", "YAML 非字符串或空规则候选 2 项，已拒绝"),
            (b"payload: [missing.example]\npayload: [good.example]", "YAML 重复映射键: 'payload'"),
        ],
    )
    def test_invalid_yaml_preserves_previous_generation(self, monkeypatch, work_dir, raw, expected_error, capsys):
        sources = SOURCES.replace("https://raw.githubusercontent.com/o/drop/drop.txt\n", "")
        rulesets = self.setup_run(monkeypatch, work_dir, sources=sources)
        main.main()
        product = rulesets / "block" / "domain" / "o" / "keep.txt"
        before_product = product.read_bytes()
        before_manifest = (rulesets / "products.manifest").read_bytes()
        self.setup_run(monkeypatch, work_dir, sources=sources, payloads={"keep.txt": raw})

        with pytest.raises(SystemExit) as exc:
            main.main()

        assert exc.value.code == 1
        assert expected_error in capsys.readouterr().out
        assert product.read_bytes() == before_product
        assert (rulesets / "products.manifest").read_bytes() == before_manifest

    @pytest.mark.parametrize(
        ("plain", "strip_padding", "expected_rules"),
        [
            (b"198.51.100.0/24\n", False, ["198.51.100.0/24"]),
            (b"198.51.100.0/24\n2001:db8::/32", False, ["198.51.100.0/24", "2001:db8::/32"]),
            (b"198.51.100.0/24\n2001:db8::/32", True, ["198.51.100.0/24", "2001:db8::/32"]),
        ],
        ids=["single", "multiline-padded", "multiline-stripped"],
    )
    def test_base64_ipcidr_updates_product_and_manifest(
        self, monkeypatch, work_dir, plain, strip_padding, expected_rules,
    ):
        sources = "[policy:direct]\n[type:ipcidr]\nhttps://raw.githubusercontent.com/o/keep/keep.txt\n"
        rulesets = self.setup_run(
            monkeypatch, work_dir, sources=sources, payloads={"keep.txt": b"192.0.2.0/24\n"}
        )
        main.main()
        manifest_path = rulesets / manifest.MANIFEST_NAME
        before_manifest = manifest_path.read_bytes()
        raw = base64.b64encode(plain)
        if strip_padding:
            raw = raw.rstrip(b"=")
        self.setup_run(monkeypatch, work_dir, sources=sources, payloads={"keep.txt": raw})

        main.main()

        product = rulesets / "direct" / "ipcidr" / "o" / "keep.txt"
        assert product.read_text(encoding="utf-8").splitlines() == [
            "# Source: https://raw.githubusercontent.com/o/keep/keep.txt", *expected_rules,
        ]
        assert manifest_path.read_bytes() != before_manifest
        assert manifest.verify_manifest(manifest.load_manifest(manifest_path), rulesets, "sync")

    def test_base64_shaped_domain_is_written_with_its_original_match(self, monkeypatch, work_dir):
        plain = b"aaaaaaaaaa\nbbbbbbb"
        raw = base64.b64encode(plain)
        sources = SOURCES.replace("https://raw.githubusercontent.com/o/drop/drop.txt\n", "")
        rulesets = self.setup_run(monkeypatch, work_dir, sources=sources, payloads={"keep.txt": raw})

        main.main()

        product = rulesets / "block" / "domain" / "o" / "keep.txt"
        rules = [line for line in product.read_text(encoding="utf-8").splitlines() if not line.startswith("#")]
        assert rules == [raw.decode().lower()]
        assert manifest.verify_manifest(manifest.load_manifest(rulesets / "products.manifest"), rulesets, "sync")

    def test_min_success_ratio_gate_blocks_publish(self, monkeypatch, work_dir):
        rulesets = self.setup_run(monkeypatch, work_dir)
        main.main()
        before = self.manifest_entries(rulesets)

        payloads = dict(PAYLOADS, **{"drop.txt": None})
        self.setup_run(monkeypatch, work_dir, payloads=payloads, allow_partial=True)
        monkeypatch.setattr(main, "MIN_SUCCESS_RATIO", 0.9)
        with pytest.raises(SystemExit) as exc:
            main.main()

        assert exc.value.code == 1
        assert self.manifest_entries(rulesets) == before


class TestConvertMrsFlow:
    def test_print_kernel_hash_prints_the_file_digest(self, monkeypatch, work_dir, capsys):
        binary = bytearray(20)
        binary[:4] = b"\x7fELF"
        binary[18:20] = b"\x3e\x00"
        compressed = gzip.compress(binary, mtime=0)
        digest = "sha256:" + hashlib.sha256(compressed).hexdigest()
        monkeypatch.setattr(convert_mrs, "KERNEL_CACHE_DIR", work_dir)
        monkeypatch.setattr(convert_mrs, "EXPECTED_DIGEST", digest)
        monkeypatch.setattr(convert_mrs, "PINNED_VERSION", "v1.2.3")
        monkeypatch.setattr(convert_mrs, "KERNEL_BIN", str(work_dir / "unused"))
        kernel, archive = convert_mrs._kernel_cache_paths(digest)
        archive.parent.mkdir(parents=True)
        archive.write_bytes(compressed)
        monkeypatch.setattr(convert_mrs, "ensure_kernel_platform", lambda: None)
        monkeypatch.setattr(convert_mrs.sys, "argv", ["convert_mrs.py", "--print-kernel-hash"])
        monkeypatch.setattr(convert_mrs, "_verify_kernel", lambda *a: pytest.fail("哈希查询不得执行 ELF"))

        convert_mrs.main()

        printed = capsys.readouterr().out.strip().splitlines()[-1]
        assert printed == hashlib.sha256(binary).hexdigest()
        assert not kernel.exists()

    def test_conversion_failure_exits_nonzero(self, monkeypatch, work_dir):
        product = work_dir / "merged-rules" / "block" / "domain" / "Owner" / "ads.txt"
        product.parent.mkdir(parents=True)
        product.write_text("a.example\n", encoding="utf-8")
        monkeypatch.setattr(convert_mrs, "SRC_ROOT", str(work_dir / "merged-rules"))
        monkeypatch.setattr(convert_mrs, "DST_ROOT", str(work_dir / "merged-rules-mrs"))
        monkeypatch.setattr(convert_mrs, "KERNEL_BIN", sys.executable)
        monkeypatch.setattr(convert_mrs, "ensure_kernel_platform", lambda: None)
        monkeypatch.setattr(convert_mrs, "get_latest_mihomo", lambda: None)
        monkeypatch.setattr(convert_mrs.sys, "argv", ["convert_mrs.py"])

        with pytest.raises(SystemExit) as exc:
            convert_mrs.main()

        assert exc.value.code == 1

    def test_empty_product_is_skipped_not_failed(self, monkeypatch, work_dir):
        product = work_dir / "merged-rules" / "block" / "domain" / "Owner" / "ads.txt"
        product.parent.mkdir(parents=True)
        product.write_text("# 只有注释\n", encoding="utf-8")
        monkeypatch.setattr(convert_mrs, "SRC_ROOT", str(work_dir / "merged-rules"))
        monkeypatch.setattr(convert_mrs, "DST_ROOT", str(work_dir / "merged-rules-mrs"))
        monkeypatch.setattr(convert_mrs, "KERNEL_BIN", str(work_dir / "missing-kernel"))
        monkeypatch.setattr(convert_mrs, "ensure_kernel_platform", lambda: None)
        monkeypatch.setattr(convert_mrs, "get_latest_mihomo", lambda: None)
        monkeypatch.setattr(convert_mrs.sys, "argv", ["convert_mrs.py"])

        with pytest.raises(SystemExit) as exc:
            convert_mrs.main()

        assert exc.value.code == 0, "只有被跳过的文件时不算失败（配对校验在发布环节兜底）"
        assert not list(Path(convert_mrs.DST_ROOT).rglob("*.mrs"))


class TestDegradedSummary:
    def test_reasons_are_listed_and_cells_are_escaped(self, work_dir, monkeypatch):
        summary = work_dir / "summary.md"
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
        stats = main.SyncStats()
        stats.download_errors.append(("https://x.test/a|b.txt", "第一行\n第二行|尾巴"))
        stats.parse_errors.append(("https://x.test/c.txt", "解析失败: 多行\n错误"))

        main.generate_summary(stats, ["存在失败源（下载 1 / 解析 1）且 behavior.allow_partial=false"])

        text = summary.read_text(encoding="utf-8")
        assert "### 本次未发布（消费者继续使用上一版产物）" in text
        assert "- 存在失败源（下载 1 / 解析 1）且 behavior.allow_partial=false" in text
        assert "第一行 第二行\\|尾巴" in text
        assert "第一行\n第二行" not in text


EMPTY_PAYLOAD_CHILD = r"""
import main as M
async def fake(tasks):
    return [(t, b'payload: []\n', None) for t in tasks]
M.download_all = fake
M.main()
"""


class TestEmptyPayloadDoesNotSilentlyDelete:
    def test_empty_payload_exits_and_keeps_previous_products(self, work_dir):
        victim = work_dir / "rulesets" / "block" / "domain" / "old" / "keep.txt"
        victim.parent.mkdir(parents=True)
        victim.write_text("+.keep.example\n", encoding="utf-8")
        (work_dir / "config.yaml").write_text(
            "network:\n  timeout_seconds: 15\n  max_retries: 2\n  max_source_bytes: 67108864\n"
            'paths:\n  sources_file: "sources.urls"\n  rulesets_dir: "rulesets"\n'
            "behavior:\n  min_source_success_ratio: 0.0\n"
            "  allow_partial: false\n",
            encoding="utf-8",
        )
        (work_dir / "sources.urls").write_text(
            "[policy:block]\n[type:domain]\nhttps://raw.githubusercontent.com/example/repo/main/ads.txt\n",
            encoding="utf-8",
        )
        env = dict(os.environ, PYTHONPATH=SCRIPTS, PYTHONIOENCODING="utf-8")
        proc = subprocess.run(
            [sys.executable, "-c", EMPTY_PAYLOAD_CHILD],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=120,
        )
        assert proc.returncode == 1, proc.stdout
        assert victim.exists()
        assert "未解析出任何行" in (proc.stdout or "")
