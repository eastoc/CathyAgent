"""Linux Bubblewrap 后端：只读宿主文件系统、可写工作区和独立 namespace。"""

from __future__ import annotations

import platform
import shutil
import subprocess
import tempfile
from pathlib import Path

from .base import (
    SandboxError,
    SandboxExecutor,
    SandboxLimits,
    SandboxPolicy,
    SandboxResult,
    resolve_in_workspace,
    run_subprocess,
)


def _denied_paths(paths: list[str], root: Path) -> list[Path]:
    result: set[Path] = set()
    for raw in paths:
        path = Path(raw).expanduser()
        path = (path if path.is_absolute() else root / path).resolve()
        if path.exists():
            result.add(path)
        elif path == root or root in path.parents:
            # bind mount 无法无副作用地保护尚不存在的工作区路径。
            raise SandboxError(f"Bubblewrap 拒绝规则指向不存在的工作区路径: {path}")
    return sorted(result, key=lambda path: (len(path.parts), str(path)))


def _arguments(binary: str, policy: SandboxPolicy, masks: Path) -> list[str]:
    if policy.allowed_domains:
        raise SandboxError("Bubblewrap 不支持直接配置域名网络白名单；需要受控代理，已拒绝执行")
    root = policy.workspace_root.expanduser().resolve()
    # 禁止将系统隔离目录或整个宿主根重新暴露成可写工作区。
    private = [Path(path).resolve() for path in ("/proc", "/dev", "/run", "/tmp", "/var/tmp")]
    if root == Path("/") or any(root == path or root in path.parents for path in private):
        raise SandboxError(f"Bubblewrap 工作区不能覆盖系统隔离目录: {root}")
    if any(path in root.parents for path in private[:3]):
        raise SandboxError(f"Bubblewrap 工作区不能位于 /proc、/dev 或 /run 内: {root}")

    args = [
        binary, "--unshare-user", "--unshare-ipc", "--unshare-pid", "--unshare-uts",
        "--die-with-parent", "--new-session", "--cap-drop", "ALL",
        "--ro-bind", "/", "/",
        "--proc", "/proc", "--dev", "/dev",
    ]
    if not policy.allow_network:
        args.append("--unshare-net")
    for path in private[2:]:
        args.extend(["--tmpfs", str(path)])
    args.extend(["--bind", str(root), str(root)])

    # 先限制写，再遮盖读取，避免重叠规则重新暴露已隐藏的数据。
    for path in _denied_paths(policy.deny_write, root):
        if path in root.parents:
            path = root  # 工作区的祖先不可写时，只读挂载工作区，不重新暴露宿主祖先。
        if any(parent == path or parent in path.parents for parent in private):
            if path != root and root not in path.parents:
                continue  # 已被独立的 /tmp、/run 等挂载隐藏。
        args.extend(["--ro-bind", str(path), str(path)])
    hidden: list[Path] = []
    for path in _denied_paths(policy.deny_read, root):
        if any(parent == path or parent in path.parents for parent in hidden):
            continue
        if path != root and path not in root.parents and any(
            parent == path or parent in path.parents for parent in private
        ) and root not in path.parents:
            continue
        # 空的只读遮盖物；权限为 000，cap-drop 防止 namespace 内的 root 绕过。
        source = masks / ("directory" if path.is_dir() else "file")
        args.extend(["--ro-bind", str(source), str(path)])
        hidden.append(path)
    return args


class BubblewrapExecutor(SandboxExecutor):
    @property
    def backend_name(self) -> str:
        return "bubblewrap"

    def run(
        self,
        *,
        command: str,
        cwd: Path,
        env: dict[str, str],
        limits: SandboxLimits,
        policy: SandboxPolicy,
    ) -> SandboxResult:
        if platform.system() != "Linux":
            raise SandboxError("bubblewrap 后端仅支持 Linux")
        # 使用宿主的受信 PATH 查找，不使用命令允许透传的 env/PATH。
        binary = shutil.which("bwrap", path="/usr/bin:/bin:/usr/local/bin")
        if binary is None:
            raise SandboxError(
                "找不到 bwrap；请安装系统 bubblewrap 软件包"
                "（Ubuntu/Debian: sudo apt install bubblewrap）"
            )
        safe_cwd = resolve_in_workspace(policy.workspace_root, cwd)
        with tempfile.TemporaryDirectory(prefix="cathy-bwrap-") as temporary:
            masks = Path(temporary)
            (masks / "directory").mkdir(mode=0o000)
            (masks / "file").touch(mode=0o000)
            prefix = _arguments(binary, policy, masks)
            prefix.extend(["--chdir", str(safe_cwd), "--"])
            try:
                probe = subprocess.run(
                    [*prefix, "/bin/true"], cwd=safe_cwd, env=env,
                    capture_output=True, text=True, timeout=5, check=False,
                )
                if probe.returncode != 0:
                    raise SandboxError(
                        "Bubblewrap 隔离探测失败（检查 user/network namespace、AppArmor 或容器权限）: "
                        + probe.stderr.strip()[:500]
                    )
                # 直接启动 bwrap，避免外层 shell 使超时只杀死包装进程。
                result = run_subprocess(
                    command=[*prefix, "/bin/sh", "-c", command],
                    cwd=safe_cwd, env=env, limits=limits, backend_name=self.backend_name,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise SandboxError(f"Bubblewrap 启动失败: {exc}") from exc
        result.command = command
        return result
