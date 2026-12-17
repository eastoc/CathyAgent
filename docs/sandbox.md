# Shell 执行沙箱

[沙盒策略](../config/policies/sandbox.yaml)中的 `backend: auto` 在 Linux 上选择 Bubblewrap，在 macOS 上选择 Seatbelt。
也可以显式配置 `bubblewrap`（或别名 `bwrap`）、`seatbelt`、`local_restricted`。
`local_restricted` 没有系统级隔离，仅供显式选择的开发测试使用；自动选择不会降级到它。

设置 `sandbox.enabled: false` 会在加载前禁用内置 `shell_exec` 插件。文件插件仍使用配置中的工作区。启用时，`max_timeout_sec` 同时用于命令执行和外层工具调度。

## Linux 安装与配置

通过系统包管理器安装 [Bubblewrap](https://github.com/containers/bubblewrap)：

```bash
# Ubuntu / Debian
sudo apt install bubblewrap
# Fedora
sudo dnf install bubblewrap
```

后端从 `/usr/bin:/bin:/usr/local/bin` 查找 `bwrap`，不使用命令传入的 PATH 查找隔离器。
需要宿主允许创建 user、mount、PID、IPC、UTS namespace，默认禁网时还需要 network namespace。
如果容器权限、AppArmor 或系统策略阻止创建 namespace，会明确拒绝执行。
不需要以 root 运行 CathyAgent，也不会自动修改宿主安全策略。

```yaml
# config/config.local.yaml
sandbox:
  enabled: true
  backend: auto
  workspace_root: workspaces
  default_timeout_sec: 10
  max_timeout_sec: 30
  max_output_bytes: 65536
  network:
    allow: false
    allowed_domains: []
```

相对 `workspace_root` 按项目根目录解析；每个会话实际写入 `<workspace_root>/<session_id>/`。
原来配置的 macOS 绝对路径需要改成 Linux 路径或相对路径。

## 隔离边界

- 宿主文件系统默认只读，会话工作区可写；保留宿主 Python/Conda 等工具的原有路径。
  这不是“只能读取工作区”：未显式禁止且宿主用户有权读取的普通文件仍可读取。
- `/proc` 使用独立 PID namespace 的进程视图，`/dev` 使用最小设备视图，
  `/run`、`/tmp`、`/var/tmp` 使用私有临时文件系统。位于 `/tmp` 下的工作区会单独重新挂载。
- 默认使用独立网络 namespace。`network.allow: true` 明确共享宿主网络；
  非空 `allowed_domains` 会被拒绝，域名白名单需要另行实现强制经过的受控代理。
- `deny_read` 用不可读取的只读遮盖物隐藏现有文件/目录；`deny_write` 将现有路径只读挂载。
  相对拒绝路径按工作区解析；工作区内尚不存在的显式拒绝路径会报错，避免静默忽略规则或创建占位文件。
- Shell 插件默认隐藏 `~/.ssh`、`~/.aws`、`~/.gnupg`，并保护当前工作区内已存在的 `.env` 不被修改。
  该保护针对执行前已存在的 `.env`；不禁止在工作区新建 `.env`。
- 命令通过参数列表直接启动 `bwrap`，Shell 语法在隔离器内部解释。
  执行前以同一挂载策略运行 `/bin/true` 探测；探测失败不会执行实际命令。
  超时终止 `bwrap`，由 PID namespace 和 `--die-with-parent` 清理沙箱进程。

这个后端实现 Bubblewrap 隔离，没有额外加载 Codex 的 seccomp 规则或配置 cgroup 资源上限。
输出长度限制只截断返回结果，不限制执行期间管道捕获所占内存。
网络 namespace 也不能阻止连接所有基于文件路径的 Unix socket；不应将工作区或可见目录中的宿主控制 socket 暴露给不可信命令。
参数语义见 [Bubblewrap 官方手册](https://github.com/containers/bubblewrap/blob/main/bwrap.xml)。

## 验证

在支持 namespace 的 Linux 宿主执行：

```bash
python -m unittest discover -s tests -p 'test_bubblewrap.py' -v
python -m unittest discover -s tests -p 'test_sandbox_factory.py' -v
python -m unittest discover -s tests -p 'test_shell_exec_plugin.py' -v
```

真实隔离测试覆盖工作区写入、工作区外及符号链接写入拦截、敏感路径拒绝、临时目录、网络开关、
超时子进程清理和 Shell 插件调用。Linux 已安装 `bwrap` 但隔离不可用时，测试会失败并显示原因。
