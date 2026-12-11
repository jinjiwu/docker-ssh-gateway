# Docker SSH Gateway

Use OpenSSH to open a shell or run commands in an authorized, running Docker container. The gateway runs on the Linux host and starts each session with `docker exec`. Container images stay as they are, with no in-container SSH server required.

This tool is for a single operator or a group with the same trust level. Without a route file, each accepted key can enter any running container as its configured Docker user, which is commonly root. Use a route file to limit access to specific containers and users. The host service account needs access to the chosen Docker daemon. A conventional Docker group grants root-level access to the host. Review the privileges, mounts, and Docker socket access of each reachable container.

## Install and configure the host

Prerequisites are a Linux host with a working Docker CLI and daemon, `uv`, and a usable `/bin/bash` or `/bin/sh` in each target container. A configured absolute shell path also works. For `rsync`, both endpoints need `rsync`.

```sh
uv tool install git+https://github.com/jinjiwu/docker-ssh-gateway.git
```

From a checkout, run `uv tool install .`. If the installed command is outside `PATH`, use `uv tool update-shell` and open a new shell. Pin to a reviewed Git revision with a `@<commit-or-tag>` suffix when deploying a specific version.

```sh
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/docker-ssh-gateway"
install -d -m 700 "$config_dir"
# Replace /path/to/client.pub with the public key you want to authorize.
install -m 600 /path/to/client.pub "$config_dir/authorized_keys"
docker-ssh-gateway serve
```

Use the container name as the SSH login. For example, `devbox` enters the `devbox` container as its configured Docker user. Names are matched exactly. The gateway looks up the current container ID for each session and uses that ID for `docker exec`.

The gateway reads its own option-free OpenSSH public key file. Put each authorized `.pub` key on its own line. A missing file, a malformed line, or an empty key list stops startup. Restart the gateway to apply key or route changes. On first startup it creates a private Ed25519 host key with mode `0600`. Back it up if you need to preserve the gateway's identity across host migrations.

### Optional container and user allowlist

Create a `routes.toml` file in the config directory to require an explicit route for each allowed login:

```sh
cat >"$config_dir/routes.toml" <<'EOF'
[routes]
devbox = ["@default", "developer"]
worker = ["1000"]
EOF
```

`@default` grants the bare container-name login, and an explicit user grants a `user+container` login such as `developer+devbox` or `1000+worker`. Explicit user selection requires a route file. The gateway uses the default path when the file exists. Set `--routes` or `DSG_ROUTES` to require a particular file, including when running through systemd. An invalid route file or a missing explicitly configured file stops startup.

## Connect with OpenSSH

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

## Settings and systemd user service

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

To register a systemd user service, generate a unit with the same options as the foreground command:

```sh
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$unit_dir"
docker-ssh-gateway systemd-unit >"$unit_dir/docker-ssh-gateway.service"
systemctl --user daemon-reload
systemctl --user enable --now docker-ssh-gateway.service
journalctl --user -u docker-ssh-gateway.service -f
```

Where authorized by the host, use `loginctl enable-linger "$USER"` for boot startup and service operation after logout. The unit captures the configured argument values and resolves the Docker executable when it is generated. If the foreground session relied on `DOCKER_HOST`, `DOCKER_CONTEXT`, or another Docker CLI environment setting, configure the same environment for the user service. Stop the foreground listener before starting the service on the same port.

## Session behavior

- A PTY session carries `TERM`, terminal size changes, and terminal input such as Ctrl+C. As with a regular TTY, it combines process stdout and stderr. Terminal capability data and programs such as tmux must be present in the container.
- A non-PTY session preserves binary streams and separates stdout and stderr. Client stdin EOF closes only the input pipe, allowing output and the command exit status to arrive afterward. Keep `rsync` sessions non-PTY and keep shell startup output off stdout.
- The gateway closes and reaps the host-side Docker CLI processes on disconnect and shutdown. Container-side process lifetime depends on Docker and the command. Detached work such as a tmux server can outlive a session. Silent network failures are detected by SSH keepalives.
- SSH password login, SSH forwarding, and subsystems including SFTP are rejected. Modern `scp` uses SFTP by default. Use `rsync` over the exec channel where both endpoints have it. A VPN or jump host does not replace gateway public-key authentication.

## Development and verification

Use `uv` for Python execution and dependencies. On Linux with Docker, OpenSSH, and rsync:

```sh
uv sync --locked
uv run --locked python -m unittest discover -s tests -v
uv build
```

The integration suite creates disposable Alpine containers and test keys. It checks OpenSSH authentication, route selection, exit status, binary streams, PTY behavior, rsync, and host-side cleanup. It pulls the Alpine image and installs rsync only into the disposable test container.
