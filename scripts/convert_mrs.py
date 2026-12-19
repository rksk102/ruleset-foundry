import contextlib
import gzip
import hashlib
import io
import json
import os
import platform
import re
import stat
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

import config_loader
import mrs_format
from config_loader import KERNEL_DIGEST_RE, ConfigError, get
from logger import error, gh_error, group_end, group_start, info, success, warning
from utils import (
    anchor_cwd_to_repo_root,
    clean_directory,
    file_sha256,
    get_rule_type,
    is_repo_subdir,
    is_safe_component,
)

if __name__ == "__main__":
    anchor_cwd_to_repo_root()

try:
    SRC_ROOT = get("paths", "merged_output_dir", default="merged-rules")
    DST_ROOT = get("paths", "mrs_output_dir", default="merged-rules-mrs")
    REPO_API = get("mihomo", "repo_api", default="https://api.github.com/repos/MetaCubeX/mihomo/releases/latest")
    PINNED_VERSION = (get("mihomo", "pinned_version", default="") or "").strip()
    EXPECTED_DIGEST = get("mihomo", "kernel_asset_digest", default="")
    KERNEL_CACHE_DIR = Path(get("mihomo", "kernel_cache_path", default=".cache/mihomo-kernel"))
except ConfigError as _cfg_err:
    gh_error(f"配置校验失败: {_cfg_err}")
    sys.exit(1)
KERNEL_BIN = str(KERNEL_CACHE_DIR / "mihomo")
MAX_KERNEL_BYTES = 100 * 1024 * 1024
CONVERT_TIMEOUT = 120
RELEASE_TOTAL_TIMEOUT = 90
DOWNLOAD_TOTAL_TIMEOUT = 300
ELF_MACHINE_AMD64 = 0x3E


def normalize_kernel_arch(machine):
    normalized = (machine or "").strip().lower()
    if normalized in ("x86_64", "amd64"):
        return "amd64"
    return None


def current_kernel_arch():
    return normalize_kernel_arch(platform.machine())


def _kernel_cache_paths(digest):
    if not isinstance(digest, str) or not KERNEL_DIGEST_RE.fullmatch(digest):
        raise ValueError("缺少有效 kernel_asset_digest")
    directory = KERNEL_CACHE_DIR / "amd64" / digest.removeprefix("sha256:")
    if not all(is_repo_subdir(path) for path in (directory, directory / "mihomo.gz", directory / "mihomo")):
        raise ValueError("内核缓存路径超出仓库或指向受保护目录")
    return directory / "mihomo", directory / "mihomo.gz"


def ensure_kernel_platform():
    if not sys.platform.startswith("linux"):
        error(
            "  内核准备需要执行 Linux 版 mihomo（mihomo -v）做可运行性校验；"
            "请在 Linux/WSL 上运行，或交给 CI 的 kernel-bump 工作流"
        )
        sys.exit(1)
    arch = current_kernel_arch()
    if arch is None:
        error(f"  不支持的 Linux CPU 架构: {platform.machine()!r}；当前仅支持 x86_64/amd64")
        sys.exit(1)
    return arch


def ensure_config_usable():
    if getattr(config_loader, "_HAS_YAML", True):
        return
    config_file = config_loader.resolve_config_file()
    if config_file is None or not Path(config_file).exists():
        return
    error(f"检测到 {config_file} 但 PyYAML 未安装，配置将被整份忽略；请先执行 uv sync")
    sys.exit(1)


def expected_kernel_asset_name(tag_name):
    return f"mihomo-linux-amd64-{tag_name}.gz"


def release_api_url(pinned_version, repo_api=None):
    root = (repo_api or REPO_API).rstrip("/")
    if root.endswith("/latest"):
        root = root[: -len("/latest")]
    if pinned_version:
        return f"{root}/tags/{pinned_version}"
    return f"{root}/latest"


def _require_https(url, what):
    try:
        scheme = urlsplit(str(url)).scheme
    except ValueError:
        scheme = ""
    if scheme != "https":
        raise ValueError(f"{what}必须为 https://: {url!r}")


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _require_https(newurl, "重定向目标")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_HTTPS_OPENER = urllib.request.build_opener(_HttpsOnlyRedirectHandler())


def _open_url(req, timeout):
    return _HTTPS_OPENER.open(req, timeout=timeout)


def _remaining_time(deadline, operation):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"{operation}超过总时限")
    return remaining


def _set_response_timeout(resp, deadline, operation):
    remaining = _remaining_time(deadline, operation)
    fp = getattr(resp, "fp", None)
    raw = getattr(fp, "raw", None)
    sock = getattr(raw, "_sock", None)
    if sock is None:
        # urllib 的 addinfourl 还会再包一层 HTTPResponse。
        raw = getattr(getattr(fp, "fp", None), "raw", None)
        sock = getattr(raw, "_sock", None)
    if sock is not None:
        sock.settimeout(remaining)


def select_kernel_asset(assets, tag_name):
    """按官方命名规则取指定架构压缩包；命名不符即返回 None（调用方 fail-closed）。"""
    if not tag_name:
        return None
    matches = [asset for asset in assets if asset["name"] == expected_kernel_asset_name(tag_name)]
    if len(matches) != 1:
        return None
    asset = matches[0]
    return {
        "name": asset["name"],
        "url": asset["browser_download_url"],
        "digest": asset.get("digest") or "",
    }


def verify_kernel_file(path, expected_sha):
    with open(path, "rb") as f:
        header = f.read(20)
    magic = header[:4]
    if magic != b"\x7fELF":
        raise ValueError(f"内核不是有效 ELF 文件（magic={magic!r}）")
    if len(header) < 20:
        raise ValueError("ELF 头不完整，无法校验内核架构")
    actual_machine = struct.unpack_from("<H", header, 18)[0]
    if actual_machine != ELF_MACHINE_AMD64:
        raise ValueError(f"内核架构不匹配：期望 AMD64，实际 e_machine={actual_machine:#x}")

    actual = file_sha256(path)
    if not expected_sha:
        raise ValueError("缺少可信解压 SHA-256，拒绝执行内核")
    if actual != expected_sha:
        raise ValueError(f"内核哈希不匹配：期望 {expected_sha}，实际 {actual}")
    return actual


def _fetch_latest_release_info(max_retries=3, pinned=None, repo_api=None):
    version = PINNED_VERSION if pinned is None else pinned
    url = release_api_url(version, repo_api or REPO_API)
    _require_https(url, "release API 地址")
    deadline = time.monotonic() + RELEASE_TOTAL_TIMEOUT
    last_err = None
    for attempt in range(max_retries):
        try:
            remaining = _remaining_time(deadline, "获取 release 信息")
            req = urllib.request.Request(url)
            with _open_url(req, timeout=min(30, remaining)) as resp:
                _require_https(getattr(resp, "url", url), "release API 响应")
                body = bytearray()
                while True:
                    _set_response_timeout(resp, deadline, "读取 release 信息")
                    chunk = resp.read(65536)
                    _remaining_time(deadline, "读取 release 信息")
                    if not chunk:
                        break
                    body.extend(chunk)
                return json.loads(body.decode("utf-8"))
        except Exception as e:
            last_err = e
            if attempt < max_retries - 1:
                warning(f"  获取 release 信息失败 [{attempt + 1}/{max_retries}]: {e}，重试中...")
                remaining = _remaining_time(deadline, "获取 release 信息")
                time.sleep(min(2 * (attempt + 1), remaining))
    raise last_err


def _download_kernel(download_url, expected_digest=None, max_retries=3, output_path=None):
    _require_https(download_url, "内核下载地址")
    if not isinstance(expected_digest, str) or not KERNEL_DIGEST_RE.fullmatch(expected_digest):
        raise ValueError("资产 digest 必须为 sha256: 加 64 位小写十六进制字符")
    want = expected_digest.removeprefix("sha256:")
    deadline = time.monotonic() + DOWNLOAD_TOTAL_TIMEOUT
    last_err = None
    target_path = Path(output_path or Path(KERNEL_BIN).with_suffix(".gz"))
    target_path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(max_retries):
        temp_path = None
        try:
            remaining = _remaining_time(deadline, "下载内核")
            fd, temp_name = tempfile.mkstemp(prefix=f".{target_path.name}.", suffix=".tmp", dir=target_path.parent)
            temp_path = Path(temp_name)
            dl_req = urllib.request.Request(download_url)
            with os.fdopen(fd, "wb") as target, _open_url(dl_req, timeout=min(120, remaining)) as dl_resp:
                _require_https(getattr(dl_resp, "url", download_url), "内核下载响应")
                digest = hashlib.sha256()
                total = 0
                while True:
                    _set_response_timeout(dl_resp, deadline, "读取内核下载")
                    chunk = dl_resp.read(65536)
                    _remaining_time(deadline, "读取内核下载")
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_KERNEL_BYTES:
                        raise ValueError(f"内核压缩包超过上限 {MAX_KERNEL_BYTES} 字节，已中止")
                    digest.update(chunk)
                    target.write(chunk)

                actual_digest = digest.hexdigest()
                if actual_digest != want:
                    raise ValueError(f"内核资产摘要不匹配：期望 {want}，实际 {actual_digest}")

            os.replace(temp_path, target_path)
            temp_path = None
            return
        except Exception as e:
            last_err = e
            if attempt < max_retries - 1:
                warning(f"  下载内核失败 [{attempt + 1}/{max_retries}]: {e}，重试中...")
                remaining = _remaining_time(deadline, "下载内核")
                time.sleep(min(2 * (attempt + 1), remaining))
        finally:
            if temp_path is not None:
                with contextlib.suppress(OSError):
                    temp_path.unlink()
    raise last_err


def _unpack_kernel(archive, expected_digest, candidate):
    with open(archive, "rb") as source:
        compressed = source.read(MAX_KERNEL_BYTES + 1)
    if len(compressed) > MAX_KERNEL_BYTES:
        raise ValueError("内核压缩包超过上限")
    actual_digest = "sha256:" + hashlib.sha256(compressed).hexdigest()
    if actual_digest != expected_digest:
        raise ValueError(f"内核资产摘要不匹配：期望 {expected_digest}，实际 {actual_digest}")
    deadline = time.monotonic() + DOWNLOAD_TOTAL_TIMEOUT
    digest = hashlib.sha256()
    written = 0
    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream, open(candidate, "wb") as target:
        while True:
            _remaining_time(deadline, "解压内核")
            chunk = stream.read(65536)
            _remaining_time(deadline, "解压内核")
            if not chunk:
                break
            written += len(chunk)
            if written > MAX_KERNEL_BYTES:
                raise ValueError("内核解压后超过上限")
            digest.update(chunk)
            target.write(chunk)
    actual_sha = verify_kernel_file(candidate, digest.hexdigest())
    os.chmod(candidate, 0o700)
    return actual_sha


def _verify_kernel(kernel_bin=None):
    kernel_bin = kernel_bin or KERNEL_BIN
    try:
        ver_out = subprocess.check_output([kernel_bin, "-v"], text=True, timeout=10)
        return ver_out.strip()
    except Exception:
        return None


def _atomic_write_text(path, text, mode=None):
    path = Path(path)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        if mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(temp_path, mode)
        os.replace(temp_path, path)
        temp_path = None
    finally:
        if temp_path is not None:
            with contextlib.suppress(OSError):
                temp_path.unlink()


def _release_asset(data, tag):
    if not isinstance(data, dict) or data.get("tag_name") != tag or not is_safe_component(tag):
        raise ValueError(f"Release tag 与目标版本 {tag!r} 不一致或无效")
    if not isinstance(data.get("assets"), list):
        raise ValueError("Release 缺少有效资产列表")
    asset = select_kernel_asset(data["assets"], tag)
    if not asset:
        raise ValueError(f"未找到唯一内核资产 {expected_kernel_asset_name(tag)}")
    if not isinstance(asset["digest"], str) or not KERNEL_DIGEST_RE.fullmatch(asset["digest"]):
        raise ValueError("上游未提供有效资产 digest")
    return asset


def _prepare_kernel(archive, digest, kernel_bin, *, asset=None, execute=True):
    kernel_bin.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".candidate-", dir=kernel_bin.parent) as directory:
        candidate = Path(directory) / "mihomo"
        source = archive
        if asset is not None:
            source = Path(directory) / "mihomo.gz"
            _download_kernel(asset["url"], expected_digest=digest, output_path=source)
        actual_sha = _unpack_kernel(source, digest, candidate)
        if execute:
            ver_out = _verify_kernel(str(candidate))
            if not ver_out or "Mihomo" not in ver_out:
                raise ValueError("内核无法运行或版本输出异常")
            if asset is not None:
                os.replace(source, archive)
            os.replace(candidate, kernel_bin)
            info(f"  内核准备成功: {ver_out}")
        return actual_sha


def get_latest_mihomo(*, force_download=False, execute=True):
    global KERNEL_BIN

    group_start("准备 Mihomo 内核")
    try:
        if not PINNED_VERSION or not is_safe_component(PINNED_VERSION):
            raise ValueError("缺少有效 pinned_version")
        kernel_bin, archive = _kernel_cache_paths(EXPECTED_DIGEST)
        KERNEL_BIN = str(kernel_bin)
        if not force_download and archive.is_file():
            try:
                actual_sha = _prepare_kernel(archive, EXPECTED_DIGEST, kernel_bin, execute=execute)
            except (OSError, EOFError, ValueError) as exc:
                warning(f"  缓存内核校验失败，将重新下载: {exc}")
            else:
                info(f"  使用已验证的压缩包缓存 ({PINNED_VERSION})")
                return actual_sha

        data = _fetch_latest_release_info(pinned=PINNED_VERSION)
        asset = _release_asset(data, PINNED_VERSION)
        if asset["digest"] != EXPECTED_DIGEST:
            raise ValueError(f"内核资产摘要漂移：配置 {EXPECTED_DIGEST}，上游 {asset['digest']}")
        return _prepare_kernel(archive, EXPECTED_DIGEST, kernel_bin, asset=asset, execute=execute)
    except Exception as exc:
        error(f"  内核准备失败: {exc}")
        sys.exit(1)
    finally:
        group_end()


def has_valid_content(filepath):
    found = False
    with open(filepath, encoding="utf-8") as f:
        for line in f:
            content = line.strip()
            if content and not content.startswith("#"):
                found = True
    return found


def write_summary(stats, total_time):
    if "GITHUB_STEP_SUMMARY" not in os.environ:
        return

    is_failed = stats["failed"] > 0
    status_text = "失败" if is_failed else "成功"

    markdown = [
        "\n### MRS 转换报告",
        f"**结果**: {status_text} (耗时: {total_time:.2f}s)",
        "",
        "| 指标 | 计数 |",
        "| :--- | :--- |",
        f"| 成功 | {stats['success']} |",
        f"| 失败 | **{stats['failed']}** |",
        f"| 跳过 | {stats['skipped']} |",
        f"| 总数 | {stats['total']} |",
        "",
    ]
    if is_failed:
        markdown.append("**错误**: 部分文件转换失败，请检查上方日志。")

    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
        f.write("\n".join(markdown))


def _set_config_field(text, key, value):
    new_text, count = re.subn(rf'(\b{key}:)\s*(?:"[^"]*"|\S+)', rf'\1 "{value}"', text, flags=re.M)
    if count != 1:
        error(f"  config.yaml 中 {key} 命中 {count} 次，拒绝写入")
        sys.exit(1)
    return new_text


def _smoke_convert(kernel_bin=None):
    kernel_bin = kernel_bin or KERNEL_BIN
    try:
        KERNEL_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="smoke-", dir=KERNEL_CACHE_DIR) as directory:
            for behavior, rules in (
                ("domain", "smoke-test.com\n+.example.org\n"),
                ("ipcidr", "1.1.1.0/24\n172.16.0.0/12\n2001:db8::/32\n"),
            ):
                src = Path(directory) / f"{behavior}.txt"
                dst = src.with_suffix(".mrs")
                src.write_text(rules, encoding="utf-8")
                subprocess.run(
                    [kernel_bin, "convert-ruleset", behavior, "text", str(src), str(dst)],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                mrs_format.verify_product_pair(src, dst, behavior)
    except subprocess.CalledProcessError as e:
        error(f"  内核冒烟转换失败: {(e.stderr or '').strip()}")
        sys.exit(1)
    except (OSError, UnicodeError, subprocess.TimeoutExpired, mrs_format.MrsFormatError) as e:
        error(f"  内核冒烟转换输出校验失败: {e}")
        sys.exit(1)


def _config_pin_value(text, key):
    match = re.search(rf'^[ \t]*{key}:[ \t]*(?:"([^"]*)"|(\S+))', text, flags=re.M)
    if not match:
        return None
    raw = match.group(1) if match.group(1) is not None else match.group(2)
    return raw.strip()


def bump_config():
    data = _fetch_latest_release_info(pinned="")
    tag = data.get("tag_name", "")
    if not is_safe_component(tag):
        error(f"  远端 tag 不是安全组件名，拒绝写入: {tag!r}")
        gh_error(f"远端 tag 不是安全组件名，拒绝写入: {tag!r}")
        sys.exit(1)

    cfg_path = Path("config.yaml")
    text = cfg_path.read_text(encoding="utf-8")
    cfg_mode = stat.S_IMODE(cfg_path.stat().st_mode)

    try:
        asset = _release_asset(data, tag)
        digest = asset["digest"]
        same_tag = _config_pin_value(text, "pinned_version") == tag
        pinned_digest = _config_pin_value(text, "kernel_asset_digest")
        if same_tag and pinned_digest and pinned_digest != digest:
            raise ValueError(f"同 tag 资产摘要漂移：配置 {pinned_digest}，上游 {digest}，拒绝写入")
        kernel_bin, archive = _kernel_cache_paths(digest)
        execute = not (same_tag and pinned_digest == digest)
        _prepare_kernel(archive, digest, kernel_bin, asset=asset, execute=execute)
        if not execute:
            info(f"  已是最新正式版 {tag} 且资产完整，无需更新")
            return
        _smoke_convert(str(kernel_bin))
    except (OSError, EOFError, ValueError) as exc:
        gh_error(f"内核钉扎更新失败: {exc}")
        sys.exit(1)

    text = _set_config_field(text, "pinned_version", tag)
    text = _set_config_field(text, "kernel_asset_digest", digest)
    _atomic_write_text(cfg_path, text, mode=cfg_mode)
    info(f"  已更新 config.yaml: {tag} ({digest})")

    output_file = os.environ.get("GITHUB_OUTPUT")
    if output_file:
        with open(output_file, "a", encoding="utf-8") as f:
            f.write(f"changed=true\ntag={tag}\n")


def ensure_products_anchored():
    for label, path in (("源目录", SRC_ROOT), ("输出目录", DST_ROOT)):
        if not is_repo_subdir(path):
            target = Path(path).resolve()
            error(f"  {label}不在仓库内或等于仓库根，拒绝继续: {target}")
            gh_error(f"{label}不在仓库内或等于仓库根，拒绝继续: {target}")
            sys.exit(1)


def main():
    ensure_kernel_platform()
    ensure_config_usable()

    if "--print-kernel-hash" in sys.argv:
        print(get_latest_mihomo(execute=False))
        return

    if "--verify-current-kernel" in sys.argv:
        get_latest_mihomo(force_download="--force-download" in sys.argv)
        _smoke_convert()
        return

    if "--bump-config" in sys.argv:
        bump_config()
        return

    start_time = time.time()
    ensure_products_anchored()

    # 源目录缺失时必须在清理输出目录之前失败，旧 MRS 逐字节保留。
    if not os.path.exists(SRC_ROOT):
        error(f"源目录 {SRC_ROOT} 不存在！")
        sys.exit(1)

    get_latest_mihomo()

    cleanup_errors = clean_directory(DST_ROOT)
    if cleanup_errors:
        for stale, why in cleanup_errors:
            error(f"  清理失败: {stale} -> {why}")
        gh_error("MRS 输出清理失败，中止本轮转换")
        sys.exit(1)

    group_start(f"转换: {SRC_ROOT} -> {DST_ROOT}")

    files_map = []
    for root, dirs, files in os.walk(SRC_ROOT):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            if f.startswith("."):
                continue
            if f.endswith(".txt"):
                files_map.append(os.path.join(root, f))

    total_files = len(files_map)
    stats = {"success": 0, "failed": 0, "skipped": 0, "total": total_files}
    info(f"  发现 {total_files} 个文本规则文件")

    for idx, src_path in enumerate(files_map, 1):
        rel_path = os.path.relpath(src_path, SRC_ROOT)
        prefix = f"[{idx}/{total_files}]"

        path_parts = rel_path.split(os.sep)
        rule_type = get_rule_type(path_parts)

        dst_rel = os.path.splitext(rel_path)[0] + ".mrs"
        dst_path = os.path.join(DST_ROOT, dst_rel)
        os.makedirs(os.path.dirname(dst_path), exist_ok=True)

        if not rule_type:
            warning(f"  {prefix} 跳过: {rel_path} (未知类型)")
            stats["skipped"] += 1
            continue

        try:
            has_content = has_valid_content(src_path)
        except (OSError, UnicodeError) as exc:
            error(f"  {prefix} {rel_path}")
            error(f"      L TXT 读取或 UTF-8 解码失败: {exc}")
            stats["failed"] += 1
            continue
        if not has_content:
            warning(f"  {prefix} 跳过: {rel_path} (无有效规则)")
            stats["skipped"] += 1
            continue

        temp_path = None
        try:
            fd, temp_name = tempfile.mkstemp(prefix=".convert-", suffix=".mrs", dir=os.path.dirname(dst_path))
            os.close(fd)
            temp_path = Path(temp_name)
            temp_path.unlink()
            cmd = [KERNEL_BIN, "convert-ruleset", rule_type, "text", src_path, str(temp_path)]
            subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=CONVERT_TIMEOUT)
            try:
                output_stat = os.lstat(temp_path)
                output_valid = stat.S_ISREG(output_stat.st_mode) and output_stat.st_size > 0
            except OSError:
                output_valid = False
            if not output_valid:
                error(f"  {prefix} {rel_path}")
                error("      L 转换未产出非空普通文件")
                stats["failed"] += 1
                continue
            try:
                mrs_format.validate_mrs(temp_path, rule_type)
            except mrs_format.MrsFormatError as e:
                error(f"  {prefix} {rel_path}")
                error(f"      L MRS 格式校验失败: {e}")
                stats["failed"] += 1
                continue
            os.replace(temp_path, dst_path)
            temp_path = None
            success(f"  {prefix} {rel_path} -> MRS")
            stats["success"] += 1
        except subprocess.TimeoutExpired:
            error(f"  {prefix} {rel_path}")
            error(f"      L 转换超时（>{CONVERT_TIMEOUT}s）")
            stats["failed"] += 1
        except subprocess.CalledProcessError as e:
            err_msg = e.stderr.strip() if e.stderr else "未知错误"
            error(f"  {prefix} {rel_path}")
            error(f"      L {err_msg}")
            stats["failed"] += 1
        except UnicodeError as e:
            error(f"  {prefix} {rel_path}")
            error(f"      L 转换输出解码失败（非 UTF-8）: {e}")
            stats["failed"] += 1
        except OSError as e:
            error(f"  {prefix} {rel_path}")
            error(f"      L 输出文件处理失败: {e}")
            stats["failed"] += 1
        finally:
            if temp_path is not None:
                with contextlib.suppress(OSError):
                    temp_path.unlink()

    group_end()

    duration = time.time() - start_time
    write_summary(stats, duration)

    if stats["failed"] > 0:
        error(f"转换失败！ {stats['failed']} 个文件无法转换")
        sys.exit(1)
    else:
        success(f"转换完成 ({stats['success']} 成功, {stats['skipped']} 跳过)")
        sys.exit(0)


if __name__ == "__main__":
    main()
