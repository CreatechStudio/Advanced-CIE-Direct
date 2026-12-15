"""自更新：从 GitHub Releases 下载本平台的二进制，按 SHA256SUMS 校验后替换正在运行的程序。

发布：改 pyproject.toml 的 version，推送 v<version> 标签，CI 构建各平台二进制并创建 Release
（资产名见 asset_name()，另附 SHA256SUMS）。
"""

import contextlib
import hashlib
import importlib.metadata
import os
import platform
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

REPO = "CreatechStudio/Advanced-CIE-Direct"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"


class UpdateError(Exception):
    pass


@dataclass
class Release:
    version: str
    url: str  # Release 页面
    assets: dict[str, str]  # 文件名 → 下载地址


def current_version() -> str:
    return importlib.metadata.version("cie-direct")


def parse_version(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.removeprefix("v").split("."))


def is_frozen() -> bool:
    return getattr(sys, "frozen", False)


def asset_name() -> str:
    """本平台对应的 Release 资产名，如 cie-direct-macos-arm64、cie-direct-windows-x86_64.exe。"""
    system = {"darwin": "macos", "linux": "linux", "win32": "windows"}[sys.platform]
    machine = platform.machine().lower()
    machine = {"amd64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    return f"cie-direct-{system}-{machine}" + (".exe" if system == "windows" else "")


def latest_release(timeout: float = 10) -> Release:
    resp = httpx.get(LATEST_URL, headers={"Accept": "application/vnd.github+json"}, timeout=timeout)
    if resp.status_code == 404:
        raise UpdateError("GitHub 上还没有发布任何版本")
    resp.raise_for_status()
    data = resp.json()
    return Release(
        version=data["tag_name"].removeprefix("v"),
        url=data["html_url"],
        assets={a["name"]: a["browser_download_url"] for a in data["assets"]},
    )


def check(timeout: float = 10) -> Release | None:
    """有比当前更新的版本则返回它。"""
    rel = latest_release(timeout)
    return rel if parse_version(rel.version) > parse_version(current_version()) else None


def install(rel: Release, on_progress: Callable[[int, int], None] | None = None) -> Path:
    """下载并校验 rel 中本平台的二进制，替换当前程序，返回程序路径。新版本下次启动生效。"""
    if not is_frozen():
        raise UpdateError("当前是从源码运行，不能自更新；请用 git pull 更新源码")
    name = asset_name()
    if name not in rel.assets:
        raise UpdateError(f"v{rel.version} 没有本平台的文件 {name}")
    if "SHA256SUMS" not in rel.assets:
        raise UpdateError(f"v{rel.version} 缺少 SHA256SUMS，无法校验，已取消")

    with httpx.Client(follow_redirects=True, timeout=30) as http:
        sums = http.get(rel.assets["SHA256SUMS"]).raise_for_status().text
        expected = next((h for h, f in (line.split() for line in sums.splitlines() if line.strip())
                         if f.lstrip("*") == name), None)
        if expected is None:
            raise UpdateError(f"SHA256SUMS 里没有 {name}")

        exe = Path(sys.executable).resolve()
        new = exe.with_name(exe.name + ".new")  # 放在同一目录，保证替换是同一文件系统内的 rename
        digest = hashlib.sha256()
        try:
            with http.stream("GET", rel.assets[name]) as resp, new.open("wb") as f:
                resp.raise_for_status()
                total = int(resp.headers.get("Content-Length", 0))
                for chunk in resp.iter_bytes():
                    f.write(chunk)
                    digest.update(chunk)
                    if on_progress:
                        on_progress(resp.num_bytes_downloaded, total)
            if digest.hexdigest() != expected.lower():
                raise UpdateError(f"SHA256 校验失败（期望 {expected}，实际 {digest.hexdigest()}），已取消")
            new.chmod(exe.stat().st_mode)
            if sys.platform == "win32":
                # Windows 不能覆盖正在运行的 exe，但可以改名；旧文件下次启动时由 cleanup() 删除
                old = exe.with_name(exe.name + ".old")
                old.unlink(missing_ok=True)
                exe.rename(old)
                try:
                    os.replace(new, exe)
                except OSError:
                    old.rename(exe)
                    raise
            else:
                os.replace(new, exe)
        except PermissionError as e:
            raise UpdateError(f"没有权限写入 {exe.parent}（{e.strerror}）；请用有权限的账户运行") from e
        finally:
            new.unlink(missing_ok=True)
    return exe


def cleanup() -> None:
    """删除 Windows 上一次更新留下的旧 exe。"""
    if is_frozen() and sys.platform == "win32":
        exe = Path(sys.executable).resolve()
        with contextlib.suppress(OSError):  # 旧进程可能还没退出
            exe.with_name(exe.name + ".old").unlink(missing_ok=True)
