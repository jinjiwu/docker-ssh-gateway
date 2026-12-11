import argparse
import asyncio
import ipaddress
import logging
import os
import re
import sys
import warnings
from pathlib import Path

from .config import ConfigError, Settings, read_host_key, read_routes
from .docker import Docker, DockerError, find_docker


COMMAND = "docker-ssh-gateway"
HOST_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(
        prog=COMMAND, description="SSH access to authorized Docker containers",
        epilog="Without arguments in a non-interactive host SSH session, run stdio --direct.",
    )
    commands = cli.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--listen", help="bind address (default: 127.0.0.1)")
    common.add_argument("--port", help="listen port (default: 2222)")
    common.add_argument("--host-key", help="persistent Ed25519 private key")
    common.add_argument("--authorized-keys", help="gateway public keys, one option-free key per line")
    common.add_argument("--routes", help="optional TOML file restricting container/user routes")
    common.add_argument("--shell", help="auto (bash then sh), or an absolute container shell path")
    common.add_argument("--docker", help="Docker CLI name or path")
    serve = commands.add_parser("serve", parents=[common], help="run in the foreground")
    serve.add_argument("--unix", action="store_true", help="accept only same-user Unix socket connections")
    serve.add_argument("--socket", type=Path, help="override the private Unix socket path")
    stdio = commands.add_parser("stdio", parents=[common], help="run a gateway session over host SSH stdio")
    transport = stdio.add_mutually_exclusive_group()
    transport.add_argument("--direct", action="store_true", help="start a session without a gateway listener")
    transport.add_argument("--socket", type=Path, help="override the private Unix socket path")
    commands.add_parser("fingerprint", parents=[common], help="print the existing gateway host key fingerprint")
    commands.add_parser("systemd-unit", parents=[common], help="print a systemd user service unit")
    config = commands.add_parser("ssh-config", parents=[common], help="print OpenSSH client configuration")
    config.add_argument("--alias", default="containers", help="gateway client alias")
    config.add_argument("--host-key-alias", help="override the per-gateway known_hosts identity")
    config.add_argument("--jump", help="existing SSH config alias of the jump host")
    config.add_argument("--hostname", help="hostname or IP address as seen from the client or jump host")
    config.add_argument("--running", action="store_true", help="emit shortcuts only for running containers")
    return cli


async def ssh_config(settings: Settings, args) -> str:
    key_alias = args.host_key_alias or f"{args.alias}-key"
    for name, value in (("alias", args.alias), ("host-key-alias", key_alias), ("jump", args.jump)):
        if value is not None and not HOST_TOKEN.fullmatch(value):
            raise ConfigError(f"invalid SSH {name}")

    hostname = args.hostname or settings.listen
    if not HOST_TOKEN.fullmatch(hostname):
        try:
            if "%" in hostname:
                raise ValueError
            ipaddress.ip_address(hostname)
        except ValueError as exc:
            raise ConfigError("invalid SSH hostname") from exc

    routes = read_routes(settings.routes) if settings.routes is not None else None
    if args.running:
        authorized = None if routes is None else {route.container for route in routes.values()}
        running = set(await Docker(find_docker(settings.docker)).running_names(authorized))
        logins = running if routes is None else {login for login, route in routes.items() if route.container in running}
    else:
        logins = set(routes or {})
    aliases = {f"{args.alias}-{login}": login for login in sorted(logins)}
    if args.jump in aliases or args.jump == args.alias:
        raise ConfigError("the jump alias must differ from the generated gateway and container aliases")

    lines = ["Host " + " ".join([args.alias, *aliases]), f"    HostName {hostname}",
             f"    Port {settings.port}", f"    HostKeyAlias {key_alias}"]
    if args.jump:
        lines.append(f"    ProxyJump {args.jump}")
    for alias, login in aliases.items():
        lines.extend(("", f"Host {alias}", f"    User {login}"))
    return "\n".join(lines)


def systemd_unit(settings: Settings) -> str:
    def quote(value):
        value = str(value)
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ConfigError("control characters are not supported in systemd unit arguments")
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'

    executable = os.path.abspath(sys.argv[0])
    if not os.access(executable, os.X_OK):
        raise ConfigError("run systemd-unit from the installed command")
    args = [executable, "serve", "--listen", settings.listen, "--port", settings.port,
            "--host-key", settings.host_key, "--authorized-keys", settings.authorized_keys,
            "--shell", settings.shell, "--docker", find_docker(settings.docker)]
    if settings.routes is not None:
        args.extend(("--routes", settings.routes))
    # The ':' prefix disables systemd environment-variable substitution in ExecStart.
    invocation = ":" + " ".join(quote(arg) for arg in args)
    return ("[Unit]\nDescription=Docker SSH Gateway\n\n[Service]\n"
            f"ExecStart={invocation}\nRestart=on-failure\nRestartSec=3s\n"
            "KillMode=mixed\nTimeoutStopSec=10s\nUMask=0077\n\n[Install]\nWantedBy=default.target")


def main() -> int:
    argv = sys.argv[1:]
    if not argv and os.environ.get("SSH_CONNECTION") and not sys.stdin.isatty() and not sys.stdout.isatty():
        argv = ["stdio", "--direct"]
    args = parser().parse_args(argv)
    if sys.platform != "linux":
        print(f"{COMMAND}: run the gateway tool on the Linux Docker host", file=sys.stderr)
        return 1
    try:
        if args.command == "stdio" and not args.direct:
            from .local import default_socket_path, relay_stdio

            path = args.socket.expanduser().absolute() if args.socket else default_socket_path()
            asyncio.run(relay_stdio(path))
            return 0
        settings = Settings.from_args(args)
        if args.command == "stdio":
            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", message="DSA is deprecated.*", module=r"asyncssh\.crypto\.(misc|dsa)$")
                from .server import serve_stdio

            asyncio.run(serve_stdio(settings))
        elif args.command == "serve":
            from .local import default_socket_path
            from .server import serve

            if args.socket is not None and not args.unix:
                raise ConfigError("--socket requires --unix")
            if args.unix and (args.listen is not None or args.port is not None):
                raise ConfigError("--unix cannot be combined with --listen or --port")
            unix_path = None
            if args.unix:
                unix_path = args.socket.expanduser().absolute() if args.socket else default_socket_path()

            logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
            logging.getLogger("asyncssh").setLevel(logging.WARNING)
            asyncio.run(serve(settings, unix_path))
        elif args.command == "fingerprint":
            print(read_host_key(settings.host_key).get_fingerprint())
        elif args.command == "systemd-unit":
            print(systemd_unit(settings))
        elif args.command == "ssh-config":
            print(asyncio.run(ssh_config(settings, args)))
    except (OSError, ValueError, DockerError) as exc:
        print(f"{COMMAND}: {exc}", file=sys.stderr)
        return 1
    return 0
