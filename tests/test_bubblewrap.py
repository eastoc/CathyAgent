from __future__ import annotations

import json
import os
import platform
import shlex
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from cathy.sandbox import SandboxError, SandboxLimits, SandboxPolicy, create_executor  # noqa: E402
from cathy.sandbox.bubblewrap import BubblewrapExecutor  # noqa: E402
from plugins.builtin.shell_exec.main import ShellExecPlugin  # noqa: E402


class BubblewrapFailureTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def run_command(self, command: str = "true", **policy_overrides):
        return BubblewrapExecutor().run(
            command=command, cwd=self.root, env={"PATH": os.defpath},
            limits=SandboxLimits(),
            policy=SandboxPolicy(workspace_root=self.root, **policy_overrides),
        )

    @patch("cathy.sandbox.bubblewrap.platform.system", return_value="Darwin")
    def test_wrong_platform_rejected(self, _system) -> None:
        with self.assertRaisesRegex(SandboxError, "仅支持 Linux"):
            self.run_command()

    @patch("cathy.sandbox.bubblewrap.platform.system", return_value="Linux")
    @patch("cathy.sandbox.bubblewrap.shutil.which", return_value=None)
    def test_missing_binary_does_not_execute_command(self, _which, _system) -> None:
        with patch("cathy.sandbox.bubblewrap.subprocess.run") as run:
            with self.assertRaisesRegex(SandboxError, "找不到 bwrap"):
                self.run_command()
            run.assert_not_called()

    @patch("cathy.sandbox.bubblewrap.platform.system", return_value="Linux")
    @patch("cathy.sandbox.bubblewrap.shutil.which", return_value="/usr/bin/bwrap")
    def test_failed_probe_never_runs_payload(self, _which, _system) -> None:
        with patch("cathy.sandbox.bubblewrap.subprocess.run", return_value=(
            subprocess.CompletedProcess([], 1, "", "Operation not permitted")
        )) as run:
            with self.assertRaisesRegex(SandboxError, "隔离探测失败.*Operation not permitted"):
                self.run_command("touch payload")
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][-1], "/bin/true")
        self.assertFalse((self.root / "payload").exists())

    @patch("cathy.sandbox.bubblewrap.platform.system", return_value="Linux")
    @patch("cathy.sandbox.bubblewrap.shutil.which", return_value="/usr/bin/bwrap")
    def test_probe_timeout_rejected(self, _which, _system) -> None:
        with patch("cathy.sandbox.bubblewrap.subprocess.run", side_effect=(
            subprocess.TimeoutExpired("bwrap", 5)
        )):
            with self.assertRaisesRegex(SandboxError, "启动失败"):
                self.run_command()

    @patch("cathy.sandbox.bubblewrap.platform.system", return_value="Linux")
    @patch("cathy.sandbox.bubblewrap.shutil.which", return_value="/usr/bin/bwrap")
    def test_domain_allowlist_is_rejected(self, _which, _system) -> None:
        with patch("cathy.sandbox.bubblewrap.subprocess.run") as run:
            with self.assertRaisesRegex(SandboxError, "域名网络白名单"):
                self.run_command(allow_network=True, allowed_domains=["example.com"])
            run.assert_not_called()

    @patch("cathy.sandbox.bubblewrap.platform.system", return_value="Linux")
    @patch("cathy.sandbox.bubblewrap.shutil.which", return_value="/usr/bin/bwrap")
    def test_missing_workspace_denial_fails_without_creating_files(self, _which, _system) -> None:
        with self.assertRaisesRegex(SandboxError, "不存在的工作区路径"):
            self.run_command(deny_write=["missing"])
        self.assertFalse((self.root / "missing").exists())


@unittest.skipUnless(platform.system() == "Linux", "仅 Linux 支持 Bubblewrap")
class BubblewrapIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # 不将已安装但不可用的隔离器静默当作成功；集成验证必须在支持 namespace 的宿主运行。
        if not Path("/usr/bin/bwrap").exists():
            raise unittest.SkipTest("请安装 bubblewrap 后运行真实隔离测试")

    def setUp(self) -> None:
        # 放在宿主普通文件系统上，避免把私有 /tmp 中的成功写入误判成宿主越界写入。
        self.temporary = tempfile.TemporaryDirectory(prefix=".cathy-bwrap-test-", dir=PROJECT_ROOT)
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.workspace = self.base / "workspace with spaces"
        self.workspace.mkdir()
        self.executor = create_executor("bubblewrap")

    def run_command(self, command: str, *, limits=None, env=None, **policy_overrides):
        return self.executor.run(
            command=command, cwd=self.workspace,
            env=env if env is not None else {"PATH": os.environ.get("PATH", os.defpath)},
            limits=limits or SandboxLimits(timeout_sec=5),
            policy=SandboxPolicy(workspace_root=self.workspace, **policy_overrides),
        )

    def python_command(self, code: str) -> str:
        return shlex.join([sys.executable, "-c", code])

    def test_workspace_writable_and_shell_interpreted_only_inside(self) -> None:
        result = self.run_command("printf '%s' 'a;$(echo literal)' > 'file name'; cat 'file name'")
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(result.stdout, "a;$(echo literal)")
        self.assertEqual((self.workspace / "file name").read_text(), result.stdout)
        self.assertEqual(result.backend, "bubblewrap")
        self.assertEqual(result.command, "printf '%s' 'a;$(echo literal)' > 'file name'; cat 'file name'")

    def test_outside_write_and_symlink_escape_blocked(self) -> None:
        outside = self.base / "outside.txt"
        outside.write_text("original")
        (self.workspace / "escape").symlink_to(outside)
        # 通过绝对路径、符号链接和相对路径均无法修改宿主的工作区外文件。
        for target in [str(outside), "escape", "../new.txt"]:
            with self.subTest(target=target):
                result = self.run_command(f"printf changed > {shlex.quote(target)}")
                self.assertNotEqual(result.exit_code, 0)
        self.assertEqual(outside.read_text(), "original")
        self.assertFalse((self.base / "new.txt").exists())

    def test_host_filesystem_is_readonly(self) -> None:
        target = PROJECT_ROOT / "cathy-bwrap-outside-test.txt"
        self.assertFalse(target.exists())
        result = self.run_command(f"printf blocked > {shlex.quote(str(target))}")
        self.assertNotEqual(result.exit_code, 0)
        self.assertFalse(target.exists())

    def test_relative_denials_and_overlapping_rules(self) -> None:
        secret = self.workspace / "secret"
        secret.mkdir()
        (secret / "key").write_text("secret-value")
        protected = self.workspace / "protected"
        protected.write_text("original")
        rules = dict(deny_read=["secret", "secret/key"], deny_write=["secret/key", "protected"])
        read = self.run_command("cat secret/key", **rules)
        self.assertNotEqual(read.exit_code, 0)
        self.assertNotIn("secret-value", read.stdout)
        for command in ["printf changed > protected", "rm protected", "chmod u+w protected"]:
            result = self.run_command(command, **rules)
            self.assertNotEqual(result.exit_code, 0, command)
        self.assertEqual(protected.read_text(), "original")

    def test_denied_file_cannot_be_read_or_unmasked(self) -> None:
        secret = self.workspace / "secret"
        secret.write_text("secret-value")
        for command in ["cat secret", "chmod 644 secret", "rm secret"]:
            with self.subTest(command=command):
                result = self.run_command(command, deny_read=["secret"])
                self.assertNotEqual(result.exit_code, 0)
                self.assertNotIn("secret-value", result.stdout)

    def test_private_tmp_is_writable_without_changing_host_tmp(self) -> None:
        name = "private-" + self.base.name
        result = self.run_command(f"printf temporary > /tmp/{name}; cat /tmp/{name}")
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(result.stdout, "temporary")
        self.assertFalse((Path("/tmp") / name).exists())

    def test_workspace_under_tmp_is_remounted_but_host_siblings_stay_hidden(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            workspace = parent / "workspace"
            workspace.mkdir()
            (parent / "host-secret").write_text("host-temp-secret")
            result = self.executor.run(
                command="printf allowed > inside; test ! -e ../host-secret",
                cwd=workspace, env={"PATH": os.defpath}, limits=SandboxLimits(),
                policy=SandboxPolicy(workspace_root=workspace),
            )
            self.assertEqual(result.exit_code, 0, result.stderr)
            self.assertEqual((workspace / "inside").read_text(), "allowed")

    def test_host_tmp_and_processes_are_hidden(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            secret = Path(temporary) / "secret"
            secret.write_text("host-temp-secret")
            result = self.run_command(f"cat {shlex.quote(str(secret))}")
            self.assertNotEqual(result.exit_code, 0)
            self.assertNotIn("host-temp-secret", result.stdout)
        result = self.run_command(f"test ! -e /proc/{os.getpid()}/environ")
        self.assertEqual(result.exit_code, 0, result.stderr)

    def test_default_plugin_hides_host_credentials(self) -> None:
        home = self.base / "home"
        home.mkdir()
        for name in (".ssh", ".aws", ".gnupg"):
            (home / name).mkdir()
            (home / name / "secret").write_text("host-credential")
        plugin = ShellExecPlugin()
        plugin.initialize({"workspace_root": str(self.workspace), "backend": "bubblewrap"})
        with patch.dict(os.environ, {"HOME": str(home)}):
            for name in (".ssh", ".aws", ".gnupg"):
                result = json.loads(plugin.execute("shell_exec", {
                    "command": f"cat {shlex.quote(str(home / name / 'secret'))}"
                }))
                self.assertNotEqual(result["exit_code"], 0)
                self.assertNotIn("host-credential", result["stdout"])

    def test_cwd_escape_rejected(self) -> None:
        with self.assertRaisesRegex(SandboxError, "cwd 越界"):
            self.executor.run(command="true", cwd=self.base, env={}, limits=SandboxLimits(),
                              policy=SandboxPolicy(workspace_root=self.workspace))

    def test_deny_workspace_ancestor_preserves_other_isolation(self) -> None:
        result = self.run_command("printf blocked > file", deny_write=[str(self.base)])
        self.assertNotEqual(result.exit_code, 0)
        self.assertFalse((self.workspace / "file").exists())

    def test_network_disabled_and_explicitly_enabled(self) -> None:
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            port = server.getsockname()[1]
            command = self.python_command(
                f"import socket; socket.create_connection(('127.0.0.1', {port}), timeout=0.5)"
            )
            blocked = self.run_command(command)
            self.assertNotEqual(blocked.exit_code, 0)
            allowed = self.run_command(command, allow_network=True)
            self.assertEqual(allowed.exit_code, 0, allowed.stderr)

    def test_timeout_kills_descendants_and_decodes_partial_output(self) -> None:
        command = self.python_command(
            "import subprocess, time; print('started', flush=True); "
            "subprocess.Popen(['/bin/sh', '-c', 'sleep 0.7; echo leaked > leaked']); time.sleep(5)"
        )
        result = self.run_command(command, limits=SandboxLimits(timeout_sec=0.2))
        self.assertTrue(result.timed_out)
        self.assertEqual(result.exit_code, 124)
        self.assertIn("started", result.stdout)
        json.dumps(result.to_dict())
        time.sleep(0.8)
        self.assertFalse((self.workspace / "leaked").exists())

    def test_output_limit_and_no_environment_inheritance(self) -> None:
        result = self.run_command("printf 1234567890", limits=SandboxLimits(max_output_bytes=4))
        self.assertEqual(result.stdout, "1234")
        with patch.dict(os.environ, {"CATHY_HOST_SECRET": "hidden"}):
            result = self.run_command(self.python_command(
                "import os; print(os.environ.get('CATHY_HOST_SECRET', 'absent'))"
            ))
        self.assertEqual(result.stdout.strip(), "absent")

    def test_shell_plugin_sessions_and_existing_env_protection(self) -> None:
        plugin = ShellExecPlugin()
        plugin.initialize({"workspace_root": str(self.workspace), "backend": "auto"})
        plugin.attach_session("alpha")
        session = self.workspace / "alpha"
        (session / ".env").write_text("original")
        result = json.loads(plugin.execute("shell_exec", {"command": "printf changed > .env"}))
        self.assertNotEqual(result["exit_code"], 0)
        self.assertEqual((session / ".env").read_text(), "original")
        result = json.loads(plugin.execute("shell_exec", {"command": "printf allowed > file"}))
        self.assertEqual(result["backend"], "bubblewrap")
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        plugin.attach_session("beta")
        result = json.loads(plugin.execute("shell_exec", {"command": "test ! -e file"}))
        self.assertEqual(result["exit_code"], 0)


if __name__ == "__main__":
    unittest.main()
