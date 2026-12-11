# Docker SSH Gateway

[简体中文](README.md)

Use OpenSSH to open a shell or run commands in an authorized, running Docker container. The gateway runs on the Linux host and starts each session with `docker exec`. Container images stay as they are, with no in-container SSH server required.

This tool is for a single operator or a group with the same trust level. Without a route file, an authorized connection can enter any running container as its configured Docker user, which is commonly root. Use a route file to limit access to specific containers and users. The host service account needs access to the chosen Docker daemon. A conventional Docker group grants root-level access to the host. Review the privileges, mounts, and Docker socket access of each reachable container.

## Run on the Docker host

Prerequisites are a Linux host with a working Docker CLI and daemon, `uv`, and a usable `/bin/bash` or `/bin/sh` in each target container. A configured absolute shell path also works. Install tmux on the host if you want the gateway to keep running after detaching from your terminal. For `rsync`, both endpoints need `rsync`.

```sh
uv tool install git+https://github.com/jinjiwu/docker-ssh-gateway.git
```

From a checkout, run `uv tool install .`. If the installed command is outside `PATH`, use `uv tool update-shell` and open a new shell. Pin to a reviewed Git revision with a `@<commit-or-tag>` suffix when deploying a specific version.

### Use the existing host SSH login

The host's OpenSSH server authenticates the user and starts `docker-ssh-gateway` for the connection. With no arguments in a non-interactive SSH session, the gateway exchanges data over standard input and output. The SSH account on the host needs access to Docker.

Assuming you can already connect with `ssh my-server`, check that `ssh -T my-server 'command -v docker-ssh-gateway'` finds the executable. Add a container alias to your local `~/.ssh/config` and replace `devbox` with the target container name.

```sshconfig
Host devbox
    User devbox
    HostKeyAlias my-server-docker-gateway
    ProxyCommand ssh -T my-server docker-ssh-gateway
```

Run `ssh devbox` to connect. This mode needs no persistent gateway process, `ssh.sock` file, or separate `authorized_keys` file. The client still verifies the gateway's host key. The first connection creates it, and `docker-ssh-gateway fingerprint` displays its fingerprint on the host.

Use `stdio` to connect to an existing `serve --unix` listener, or `stdio --socket <absolute-path>` if it uses a custom path.

If you installed the tool in `~/.local/bin` and `command -v` returns no path, add that directory to the host's non-interactive SSH `PATH`. For Bash, place `export PATH="$HOME/.local/bin:$PATH"` before the interactive-shell check in `~/.bashrc`.

### TCP listener with separate key authentication

Use `serve` for ProxyJump or direct TCP access and install the public keys allowed to log into the gateway.

```sh
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/docker-ssh-gateway"
install -d -m 700 "$config_dir"
# Replace /path/to/client.pub with the public key you want to authorize.
install -m 600 /path/to/client.pub "$config_dir/authorized_keys"
tmux new-session -s docker-ssh-gateway 'docker-ssh-gateway serve'
```

Use the container name as the SSH login. For example, `devbox` enters the `devbox` container as its configured Docker user. Names are matched exactly. The gateway looks up the current container ID for each session and uses that ID for `docker exec`.

For the TCP listener, put each option-free OpenSSH public key on its own line. A missing file, a malformed line, or an empty key list stops startup. Restart the gateway to apply key or route changes. Either mode creates a private Ed25519 host key with mode `0600` on first startup. Back it up if you need to preserve the gateway's identity across host migrations.

The gateway runs in the foreground inside tmux. Press `Ctrl+b`, then `d`, to detach. Use `tmux attach-session -t docker-ssh-gateway` to return to its output. Press `Ctrl+c` in the gateway pane to stop it.

### Optional container and user allowlist

Create a `routes.toml` file in the config directory to require an explicit route for each allowed login:

```sh
cat >"$config_dir/routes.toml" <<'EOF'
[routes]
devbox = ["@default", "developer"]
worker = ["1000"]
EOF
```

`@default` grants the bare container-name login, and an explicit user grants a `user+container` login such as `developer+devbox` or `1000+worker`. Explicit user selection requires a route file. The gateway uses the default path when the file exists. Set `--routes` or `DSG_ROUTES` to require a particular file. An invalid route file or a missing explicitly configured file stops startup.

## Connect to the TCP listener with OpenSSH

For loopback access, keep the existing SSH alias for the Docker host and let that account forward TCP to the exact gateway address and port. For example, with an existing `my-server` alias:

```sh
# Run on the Docker host, then copy the output into your local ~/.ssh/config.
docker-ssh-gateway ssh-config --alias my-containers --jump my-server --running
```

The generated aliases share one `HostKeyAlias` for the gateway. Choose a distinct `--alias` or `--host-key-alias` for each separate gateway. `--running` emits shortcuts for currently running authorized containers. Without it, shortcuts come from the route file when one is present, and the general entry point works in either mode. Place the generated host entries before any broad defaults in your local config. On first connect, compare the presented gateway fingerprint with `docker-ssh-gateway fingerprint` from your trusted host session.

```sh
ssh devbox@my-containers                  # general entry point
ssh my-containers-devbox                  # fixed container using its default user
ssh my-containers-devbox 'id; pwd'
ssh -T devbox@my-containers 'cat' <input.bin >output.bin
ssh developer+devbox@my-containers        # requires the example allowlist
rsync -av ./project/ my-containers-devbox:/workspace/project/
```

For direct access, start with `docker-ssh-gateway serve --listen <LAN-or-VPN-IP>`, then generate the client config with the same `--listen` value and without `--jump`. The gateway accepts a specific bind address. Ensure the chosen network can reach the port and limit exposure to your intended clients.

## Settings

Command-line options take precedence over environment variables, then defaults. Under `$XDG_CONFIG_HOME` or `~/.config`, the default directory is `docker-ssh-gateway`.

| Flag | Environment variable | Default |
| --- | --- | --- |
| `--listen` | `DSG_LISTEN` | `127.0.0.1` |
| `--port` | `DSG_PORT` | `2222` |
| `--host-key` | `DSG_HOST_KEY` | `host_ed25519` in the config directory |
| `--authorized-keys` | `DSG_AUTHORIZED_KEYS` | `authorized_keys` in the config directory |
| `--routes` | `DSG_ROUTES` | `routes.toml` in the config directory, when present |
| `--shell` | `DSG_SHELL` | `auto` (`/bin/bash`, then `/bin/sh` if bash is missing) |
| `--docker` | `DSG_DOCKER` | `docker` from `PATH` |

## Session behavior

- A PTY session carries `TERM`, terminal size changes, and terminal input such as Ctrl+C. As with a regular TTY, it combines process stdout and stderr. Terminal capability data and programs such as tmux must be present in the container.
- A non-PTY session preserves binary streams and separates stdout and stderr. Client stdin EOF closes only the input pipe, allowing output and the command exit status to arrive afterward. Keep `rsync` sessions non-PTY and keep shell startup output off stdout.
- The gateway closes and reaps the host-side Docker CLI processes on disconnect and shutdown. Container-side process lifetime depends on Docker and the command. Detached work such as a tmux server can outlive a session. Silent network failures are detected by SSH keepalives.
- SSH password login, SSH forwarding, and subsystems including SFTP are rejected. Modern `scp` uses SFTP by default. Use `rsync` over the exec channel where both endpoints have it. The TCP listener still requires its own public-key authentication when reached through a VPN or jump host.

## Development and verification

Use `uv` for Python execution and dependencies. On Linux with Docker, OpenSSH, and rsync:

```sh
uv sync --locked
uv run --locked python -m unittest discover -s tests -v
uv build
```

The integration suite creates disposable Alpine containers and test keys. It checks OpenSSH authentication, route selection, exit status, binary streams, PTY behavior, rsync, and host-side cleanup. It pulls the Alpine image and installs rsync only into the disposable test container.

## Publish a release

Open **Actions → Publish release → Run workflow** in GitHub and select the default branch. Release tags use `YYYY.M.MICRO`, with the year and unpadded month taken from `Asia/Shanghai` when the runner calculates the version. The first release of each month uses micro `0`. Later releases increment the highest micro for that month. For example, after `2026.12.0` the next December tag is `2026.12.1`.

The workflow records the matching Python package version in the tagged commit and publishes a wheel and source distribution to GitHub Releases. To install a specific tagged version, append `@<tag>` to the Git install URL.
