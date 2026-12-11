# Docker SSH Gateway

[English](README.en.md)

用 OpenSSH 登录正在运行的 Docker 容器，或在容器内执行命令。网关运行在 Linux 宿主机上，通过 `docker exec` 启动每个会话。容器镜像无需改动，容器内也无需运行 `sshd`。

适合单人或同一信任域内的开发环境。省略路由文件时，获准的连接可以以容器配置的默认用户进入任意运行中的容器，默认用户可能是 `root`。可以通过路由文件收窄访问范围。运行网关的宿主机账号需要能够访问 Docker，传统 Docker 的 `docker` 用户组具有宿主机 root 级权限。

## 在宿主机安装并运行

宿主机需要 `uv`、可用的 Docker CLI 和 Docker 守护进程。目标容器需要 `/bin/bash`、`/bin/sh` 或通过 `--shell` 指定的可执行 shell。通过 `rsync` 同步时，两端都需要安装 `rsync`。

```sh
uv tool install git+https://github.com/jinjiwu/docker-ssh-gateway.git
```

从源码目录安装时，运行 `uv tool install .`。如果安装后的命令还不在 `PATH` 中，运行 `uv tool update-shell` 后重新打开登录 shell。

### 复用宿主机 SSH 登录

宿主机 OpenSSH 负责用户认证。认证完成后，SSH 服务按连接启动 `docker-ssh-gateway`。程序在非交互 SSH 会话中收到无参数调用时，会直接通过标准输入输出处理连接。登录宿主机的账号需要能访问 Docker。

假设本机已有 `Host my-server`，先用 `ssh -T my-server 'command -v docker-ssh-gateway'` 确认远程命令能找到网关。在本机的 `~/.ssh/config` 添加容器别名，将 `devbox` 换成实际容器名。

```sshconfig
Host devbox
    User devbox
    HostKeyAlias my-server-docker-gateway
    ProxyCommand ssh -T my-server docker-ssh-gateway
```

执行 `ssh devbox` 即可登录。这种用法无需常驻网关、`ssh.sock` 文件或单独的 `authorized_keys`。客户端仍会验证网关主机指纹。首次发起连接时会自动生成主机私钥，可以在宿主机用 `docker-ssh-gateway fingerprint` 查看指纹。

已有的 `serve --unix` 常驻实例仍可使用 `stdio` 连接，非默认路径可用 `stdio --socket <绝对路径>` 指定。

如果宿主机把工具装在 `~/.local/bin`，而上面的 `command -v` 没有输出，需要把该目录加入宿主机非交互 SSH 会话的 `PATH`。例如，使用 Bash 时，可把 `export PATH="$HOME/.local/bin:$PATH"` 放在 `~/.bashrc` 的交互模式判断之前。

### TCP 监听与独立公钥认证

使用 `ProxyJump` 或内网直连时，启动 `docker-ssh-gateway serve`，并给网关配置自己的公钥文件。

```sh
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/docker-ssh-gateway"
install -d -m 700 "$config_dir"
# 将 /path/to/client.pub 替换为允许接入的客户端公钥文件。
install -m 600 /path/to/client.pub "$config_dir/authorized_keys"
tmux new-session -s docker-ssh-gateway 'docker-ssh-gateway serve'
```

TCP 模式的 `authorized_keys` 每行放一把不带选项的 OpenSSH 公钥。文件缺失、为空或格式错误时，网关会拒绝启动。两种模式首次启动时都会生成权限为 `0600` 的持久化 Ed25519 主机私钥。更新公钥或路由后，重启网关使配置生效。

网关在 tmux 窗格里前台运行。依次按 `Ctrl+b` 和 `d` 可离开会话，用 `tmux attach-session -t docker-ssh-gateway` 回去查看输出。在网关窗格内按 `Ctrl+c` 停止程序。

## TCP 模式的 OpenSSH 客户端配置

默认只在宿主机的 `127.0.0.1:2222` 监听。假设本机已有 `my-server` 这个 SSH 跳板别名，且该账号允许转发到网关端口，可以在宿主机生成配置，再复制到本机的 `~/.ssh/config`。把具体的 `Host` 段放在 `Host *` 等通配规则之前。

```sh
docker-ssh-gateway ssh-config --alias my-containers --jump my-server --running
```

使用容器名作为 SSH 用户名。例如，容器名为 `devbox` 时，可以用以下命令登录或执行远程命令：

```sh
ssh devbox@my-containers
ssh my-containers-devbox
ssh my-containers-devbox 'id; pwd'
ssh -T devbox@my-containers 'cat' <input.bin >output.bin
rsync -av ./project/ my-containers-devbox:/workspace/project/
```

`--running` 会为当前运行且可访问的容器生成快捷别名。省略它时，通用入口仍可使用，固定快捷别名由已有的路由文件生成。同一网关的别名共享一个 `HostKeyAlias`。配置多台网关时，用不同的 `--alias` 或 `--host-key-alias`。初次连接时，可通过可信的宿主机 SSH 会话运行 `docker-ssh-gateway fingerprint`，核对本机 OpenSSH 显示的网关指纹。

走内网或 VPN 直连时，用 `docker-ssh-gateway serve --listen <内网或VPN地址>` 启动。生成客户端配置时传入同一个 `--listen` 地址，并省略 `--jump`。

## 可选的路由限制

省略 `routes.toml` 时，SSH 用户名直接填容器名，网关使用容器配置的默认用户。需要限制可访问的容器，或允许指定容器内用户时，在配置目录创建 `routes.toml`：

```toml
[routes]
devbox = ["@default", "developer"]
worker = ["1000"]
```

`@default` 允许用 `devbox` 登录并沿用容器默认用户。`developer` 允许用 `developer+devbox` 登录，`1000` 则可以用 `1000+worker` 登录。网关会自动读取默认路径上已有的路由文件。指定 `--routes` 或 `DSG_ROUTES` 后，指定的文件必须存在且有效。

## 配置项

配置优先级为命令行参数、环境变量、默认值。默认配置目录是 `$XDG_CONFIG_HOME/docker-ssh-gateway`，未设置 `$XDG_CONFIG_HOME` 时使用 `~/.config/docker-ssh-gateway`。

| 参数 | 环境变量 | 默认值 |
| --- | --- | --- |
| `--listen` | `DSG_LISTEN` | `127.0.0.1` |
| `--port` | `DSG_PORT` | `2222` |
| `--host-key` | `DSG_HOST_KEY` | 配置目录下的 `host_ed25519` |
| `--authorized-keys` | `DSG_AUTHORIZED_KEYS` | 配置目录下的 `authorized_keys` |
| `--routes` | `DSG_ROUTES` | 配置目录下已有的 `routes.toml` |
| `--shell` | `DSG_SHELL` | `auto`，优先 `/bin/bash`，缺失时尝试 `/bin/sh` |
| `--docker` | `DSG_DOCKER` | `PATH` 中的 `docker` |

## 会话行为

- 交互终端传递 `TERM`、窗口尺寸变化和 Ctrl+C。PTY 会合并进程的标准输出和标准错误。
- 无 PTY 的会话按字节转发，保留独立的标准输出和标准错误。客户端结束标准输入后仍能接收命令输出和退出码。`rsync` 使用这种会话。
- 断线或停机时，网关会回收宿主机侧的 Docker CLI 进程。容器内的命令可能在会话结束后继续运行。
- 网关只接受 Shell 和远程命令会话。SSH 转发和 SFTP 子系统会被拒绝。现代 `scp` 默认使用 SFTP，文件同步可使用 `rsync`。

## 开发与验证

在装有 Docker、OpenSSH 和 rsync 的 Linux 环境中，使用 `uv` 运行测试并构建：

```sh
uv sync --locked
uv run --locked python -m unittest discover -s tests -v
uv build
```

集成测试使用临时 Alpine 容器和测试密钥，覆盖公钥认证、路由、PTY、二进制流、rsync 和宿主机进程回收。

## 手动发布版本

在 GitHub 中打开 **Actions → Publish release → Run workflow**，选择默认分支。工作流按计算时的北京时间使用 `YYYY.M.MICRO`，月份不补零。每月首次发布的 `MICRO` 是 `0`，之后取当月已有标签中的最大 `MICRO` 加 `1`。例如已有 `2026.12.0`，下一次会使用 `2026.12.1`。

Git 标签、该标签中的 Python 包版本、发布的 wheel 和源码包使用同一个版本号。安装某个已发布版本时，在 Git 安装 URL 后加上 `@<版本标签>`。
