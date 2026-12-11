from __future__ import annotations

import ipaddress
import os
import re
import stat
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import asyncssh


DEFAULT_USER = "@default"
CONTAINER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]+")
CONTAINER_USER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
TERMINAL_TYPE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,63}")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Route:
    container: str
    user: str = DEFAULT_USER

    @property
    def login(self) -> str:
        return self.container if self.user == DEFAULT_USER else f"{self.user}+{self.container}"


@dataclass(frozen=True)
class Settings:
    listen: str
    port: int
    host_key: Path
    authorized_keys: Path
    routes: Path | None
    shell: str
    docker: str

    @classmethod
    def from_args(cls, args):
        config_dir = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config").expanduser()
        config_dir /= "docker-ssh-gateway"

        def setting(name, default):
            value = getattr(args, name, None)
            return value if value is not None else os.environ.get(f"DSG_{name.upper()}", default)

        try:
            address = ipaddress.ip_address(setting("listen", "127.0.0.1"))
            port = int(setting("port", 2222))
        except ValueError as exc:
            raise ConfigError("listen must be an IP address and port must be an integer") from exc
        if address.is_unspecified or address.is_multicast or not 1 <= port <= 65535:
            raise ConfigError("choose a specific unicast listen address and a port from 1 to 65535")

        shell = setting("shell", "auto")
        if shell != "auto" and (not shell.startswith("/") or any(ord(c) < 32 for c in shell)):
            raise ConfigError("shell must be 'auto' or an absolute path inside the container")

        paths = {}
        for name, filename in (("host_key", "host_ed25519"), ("authorized_keys", "authorized_keys")):
            value = setting(name, config_dir / filename)
            if not value:
                raise ConfigError(f"{name} path cannot be empty")
            paths[name] = Path(os.path.abspath(Path(value).expanduser()))

        routes_value = setting("routes", None)
        if routes_value is None:
            routes = Path(os.path.abspath(config_dir / "routes.toml"))
            try:
                routes.lstat()
            except FileNotFoundError:
                routes = None
        elif not routes_value:
            raise ConfigError("routes path cannot be empty")
        else:
            routes = Path(os.path.abspath(Path(routes_value).expanduser()))

        return cls(str(address), port, routes=routes, shell=shell, docker=setting("docker", "docker"), **paths)


def read_routes(path: Path) -> dict[str, Route]:
    with path.open("rb") as file:
        document = tomllib.load(file)
    routes = document.get("routes")
    if set(document) != {"routes"} or not isinstance(routes, dict) or not routes:
        raise ConfigError("routes.toml must contain a non-empty [routes] table")

    allowed = {}
    for name, users in routes.items():
        if not CONTAINER_NAME.fullmatch(name):
            raise ConfigError(f"invalid container name in routes: {name!r}")
        if not isinstance(users, list) or not users:
            raise ConfigError(f"route {name!r} needs a non-empty list of container users")
        for user in users:
            if not isinstance(user, str) or (user != DEFAULT_USER and not CONTAINER_USER.fullmatch(user)):
                raise ConfigError(f"route {name!r} has an invalid container user")
            route = Route(name, user)
            allowed[route.login] = route
    return allowed


def read_public_keys(path: Path) -> frozenset[bytes]:
    import asyncssh

    keys = set()
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        fields = line.split(maxsplit=2)
        if len(fields) < 2:
            raise ConfigError(f"invalid public key on line {line_number}")
        key_type, payload = fields[:2]
        try:
            key = asyncssh.import_public_key(f"{key_type} {payload}")
        except (ValueError, asyncssh.KeyImportError) as exc:
            raise ConfigError(f"expected an option-free OpenSSH public key on line {line_number}") from exc
        if key.get_algorithm() != key_type:
            raise ConfigError(f"public key type mismatch on line {line_number}")
        keys.add(key.public_data)
    if not keys:
        raise ConfigError("authorized_keys contains no public keys")
    return frozenset(keys)


def read_host_key(path: Path, *, create: bool = False) -> asyncssh.SSHKey:
    import asyncssh

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        if not create:
            raise
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = asyncssh.generate_private_key("ssh-ed25519")
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".host-key-") as file:
            file.write(key.export_private_key())
            file.flush()
            os.fsync(file.fileno())
            try:
                os.link(file.name, path)
            except FileExistsError:
                pass
        fd = os.open(path, flags)

    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ConfigError("host key must be a regular file owned by the service user with mode 0600 or stricter")
        key = asyncssh.import_private_key(file.read(65536))
    if key.get_algorithm() != "ssh-ed25519":
        raise ConfigError("host key must be Ed25519")
    return key
