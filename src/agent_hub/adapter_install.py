"""接入时准备清单内的 ACP 适配器。每个精确版本使用独立的用户目录。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Callable

from .acp_agents import Candidate, KNOWN, launch_lock
from .auth import check_handshake

PACKAGE = re.compile(r"((?:@[a-z0-9_-][a-z0-9._-]*/)?[a-z0-9_][a-z0-9._-]*)@(\d+\.\d+\.\d+(?:-[a-zA-Z0-9.-]+)?)")


class AdapterError(Exception):
    pass


def _entry(root: Path, name: str, version: str) -> Path | None:
    modules = root / "node_modules"
    try:
        data = json.loads((modules / name / "package.json").read_text(encoding="utf-8"))
        if data["name"] != name or data["version"] != version:
            return None
        bins = data["bin"]
        key = name.split("/")[-1]
        if isinstance(bins, dict) and len(bins) == 1:
            key = next(iter(bins))
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", key):
            return None
        path = modules / ".bin" / (key + (".cmd" if os.name == "nt" else ""))
        if path.is_file() and os.access(path, os.X_OK):
            return path
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _install(package: str, folder: Path, report: Callable[[str], None]) -> None:
    npm = shutil.which("npm")
    if not npm:
        raise AdapterError("缺少 npm，请先安装 Node.js 和 npm")
    args = [npm, "install", "--prefix", str(folder), "--no-save", "--no-audit", "--no-fund",
            "--bin-links=true", "--loglevel=http", package]
    # 只展示解包进度或错误码，原始 npm 日志可能含有私有仓库地址。
    with tempfile.TemporaryFile() as log:
        with subprocess.Popen(args, cwd=folder, stdin=subprocess.DEVNULL,
                              stdout=log, stderr=subprocess.STDOUT) as proc:
            try:
                for tick in range(600):
                    try:
                        proc.wait(timeout=3)
                        break
                    except subprocess.TimeoutExpired:
                        size = 0
                        for parent, _, files in os.walk(folder):
                            for file in files:
                                try:
                                    size += os.lstat(os.path.join(parent, file)).st_size
                                except OSError:
                                    continue
                        report(f"正在下载并解包 {package}（已等待 {(tick + 1) * 3} 秒，已解包 {size / 1048576:.1f} MiB）")
                else:
                    raise AdapterError(f"{package} 下载超时，请检查 npm 网络后重试")
            finally:
                if proc.poll() is None:
                    proc.kill()
        if proc.returncode:
            log.seek(0)
            code = re.search(rb"npm (?:error|ERR!) code ([A-Z0-9_]+)", log.read())
            reason = code[1].decode() if code else f"退出码 {proc.returncode}"
            raise AdapterError(f"安装 {package} 失败（{reason}），请检查 npm 网络与目录权限后重试")


def _root() -> Path:
    return Path.home() / ".local" / "share" / "agent-hub" / "adapters"


def _key(package: str) -> str:
    return hashlib.sha256(package.encode()).hexdigest()[:24]


def use_cached(candidate: Candidate) -> bool:
    """扫描和“检查能否启动”用：清单给出 npx 命令且本机已有同版本适配器时，改用本地入口（和接入后保存的一致）。

    不下载、不握手；没有缓存、自定义命令、原生 agent 都保持原样。返回是否改用了本地入口。"""
    cmd = candidate.command
    if KNOWN.get(candidate.id, {}).get("native") or cmd[:2] != ["npx", "-y"] or len(cmd) < 3:
        return False
    match = PACKAGE.fullmatch(cmd[2])
    if not match:
        return False
    entry = _entry(_root() / _key(cmd[2]), *match.groups())
    if not entry:
        return False
    candidate.command = [str(entry), *cmd[3:]]
    candidate.via = f"本机 ACP 适配器 {cmd[2]}"
    return True


def prepare(candidate: Candidate, report: Callable[[str], None] = print) -> None:
    cmd = candidate.command
    if KNOWN.get(candidate.id, {}).get("native"):
        return
    if cmd[:1] == ["uvx"]:
        report("正在通过 uvx 准备 ACP 并验证握手，下载的版本由 uv 缓存")
        try:
            check_handshake(cmd, candidate.env, timeout=600)
        except Exception as e:
            raise AdapterError(f"uvx 下载或 ACP 握手失败（{type(e).__name__}），请检查网络和 uv 后重试") from None
        return
    if cmd[:2] != ["npx", "-y"]:
        return
    package = cmd[2]
    match = PACKAGE.fullmatch(package)
    if not match:
        raise AdapterError("ACP 清单缺少明确的 npm 包版本，请刷新清单或指定已有的 ACP 命令")
    name, version = match.groups()
    root = _root()
    key = _key(package)
    target = root / key
    report(f"正在检查 {package}")
    try:
        with launch_lock(root, key):
            def verify(binary: Path) -> None:
                report(f"正在验证 {package} 的 ACP 握手")
                try:
                    check_handshake([str(binary), *cmd[3:]], candidate.env)
                except Exception as e:
                    raise AdapterError(f"{package} ACP 握手失败（{type(e).__name__}），请检查运行依赖后重试") from None

            entry = _entry(target, name, version)
            if entry:
                try:
                    verify(entry)
                except AdapterError:
                    # 入口还在但内部依赖可能已损坏：重新安装到临时目录，验证通过才替换缓存，
                    # 否则保留原缓存（其他实例也在用），重试时不会一直卡在同一份坏缓存上。
                    report(f"已缓存的 {package} 无法完成握手，正在重新安装")
                    entry = None
            if not entry:
                report(f"正在下载 {package}")
                with tempfile.TemporaryDirectory(dir=root) as tmp:
                    stage = Path(tmp) / "install"
                    stage.mkdir()
                    _install(package, stage, report)
                    binary = _entry(stage, name, version)
                    if not binary:
                        raise AdapterError(f"{package} 安装后没有找到匹配的可执行文件，请检查 npm 配置")
                    verify(binary)
                    previous = Path(tmp) / "previous"
                    if target.exists():
                        target.rename(previous)
                    try:
                        stage.rename(target)
                    except OSError:
                        if previous.exists():
                            previous.rename(target)
                        raise
                    entry = target / binary.relative_to(stage)
            candidate.command = [str(entry), *cmd[3:]]
            candidate.via = f"本机 ACP 适配器 {package}"
    except OSError as e:
        raise AdapterError(f"准备 {package} 失败（{e.strerror}），请检查 npm 和用户目录") from None
