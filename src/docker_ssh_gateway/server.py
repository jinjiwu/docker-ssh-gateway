import asyncio
import logging
import signal
import socket
from contextlib import nullcontext
from pathlib import Path

import asyncssh

from .bridge import pipe_session, pty_session
from .config import CONTAINER_NAME, TERMINAL_TYPE, ConfigError, Route, Settings, read_host_key, read_public_keys, read_routes
from .docker import Docker, DockerError, find_docker
from .local import private_listener, relay_stream, same_user_peer


LOG = logging.getLogger(__name__)
MAX_CONNECTIONS = 64
MAX_CHANNELS = 64
MAX_CHANNELS_PER_CONNECTION = 8


class GatewaySession(asyncssh.SSHServerProcess):
    def __init__(self, client):
        super().__init__(client.gateway.handle_session, None, 3, False)
        self.client = client
        self.terminal = None

    def pty_requested(self, term_type, term_size, term_modes):
        return not term_type or TERMINAL_TYPE.fullmatch(term_type) is not None

    def terminal_size_changed(self, width, height, pixwidth, pixheight):
        if self.terminal is not None:
            self.terminal.resize(width, height, pixwidth, pixheight)

    def subsystem_requested(self, subsystem):
        return False

    def signal_received(self, signal_name):
        # Ctrl+C on an allocated PTY goes through the container's terminal.
        pass

    def break_received(self, milliseconds):
        return False

    def connection_lost(self, exc):
        self.client.channels.discard(self)
        self.client.gateway.channels.discard(self)
        super().connection_lost(exc)


class GatewayClient(asyncssh.SSHServer):
    def __init__(self, gateway):
        self.gateway = gateway
        self.channels = set()
        self.trusted_peer = False

    def connection_made(self, conn):
        self.connection = conn
        if self.gateway.closing or len(self.gateway.connections) >= MAX_CONNECTIONS:
            conn.abort()
            return
        if self.gateway.unix_socket is not None:
            self.trusted_peer = same_user_peer(conn.get_extra_info("socket"))
            if not self.trusted_peer:
                conn.abort()
                return
        self.gateway.connections.add(conn)

    def connection_lost(self, exc):
        self.gateway.connections.discard(self.connection)

    def begin_auth(self, username):
        return not self.trusted_peer

    def public_key_auth_supported(self):
        return self.gateway.keys is not None

    def validate_public_key(self, username, key):
        return self.gateway.keys is not None and key.public_data in self.gateway.keys

    def session_requested(self):
        if (self.gateway.closing or len(self.channels) >= MAX_CHANNELS_PER_CONNECTION
                or len(self.gateway.channels) >= MAX_CHANNELS):
            return False
        session = GatewaySession(self)
        self.channels.add(session)
        self.gateway.channels.add(session)
        return session


class Gateway:
    def __init__(self, settings: Settings, unix_socket: socket.socket | None = None):
        if unix_socket is not None and unix_socket.family != socket.AF_UNIX:
            raise ConfigError("local gateway requires a Unix socket")
        self.settings = settings
        self.unix_socket = unix_socket
        self.routes = read_routes(settings.routes) if settings.routes is not None else None
        self.keys = read_public_keys(settings.authorized_keys) if unix_socket is None else None
        self.host_key = read_host_key(settings.host_key, create=True)
        self.docker = Docker(find_docker(settings.docker))
        self.connections = set()
        self.channels = set()
        self.tasks = set()
        self.closing = False

    async def listen(self):
        endpoint = ({"host": self.settings.listen, "port": self.settings.port}
                    if self.unix_socket is None else {"sock": self.unix_socket})
        return await asyncssh.listen(**endpoint, **self._ssh_options())

    def _ssh_options(self):
        return dict(
            config=None,
            server_factory=lambda: GatewayClient(self), server_host_keys=[self.host_key],
            encoding=None, line_editor=False, accept_env=None, allow_scp=False,
            agent_forwarding=False, x11_forwarding=False, host_based_auth=False,
            gss_host=None, gss_auth=False, gss_kex=False,
            password_auth=False, kbdint_auth=False, public_key_auth=self.keys is not None,
            login_timeout=20, keepalive_interval=30, keepalive_count_max=3,
            window=256 * 1024,
        )

    async def handle_session(self, session: GatewaySession) -> None:
        if self.closing or len(self.tasks) >= MAX_CHANNELS:
            session.exit(1)
            return
        handler = asyncio.current_task()
        self.tasks.add(handler)
        work = asyncio.create_task(self.run_session(session))
        disconnected = asyncio.create_task(session.channel.wait_closed())
        try:
            completed, _ = await asyncio.wait((work, disconnected), return_when=asyncio.FIRST_COMPLETED)
            if work not in completed or disconnected in completed:
                return
            try:
                status = work.result()
            except DockerError as exc:
                session.stderr.write(f"docker-ssh-gateway: {exc}\n".encode())
                status = 1
            except Exception:
                LOG.exception("SSH session failed")
                session.stderr.write(b"docker-ssh-gateway: session failed; see the gateway log\n")
                status = 1
            session.exit(status if status >= 0 else 128 - status)
        finally:
            work.cancel()
            disconnected.cancel()
            await asyncio.gather(work, disconnected, return_exceptions=True)
            self.tasks.discard(handler)

    async def run_session(self, session: GatewaySession) -> int:
        login = session.channel.get_extra_info("username", "")
        if self.routes is None:
            route = Route(login) if CONTAINER_NAME.fullmatch(login) else None
        else:
            route = self.routes.get(login)
        if route is None:
            raise DockerError("route not authorized")
        command = session.command
        if command is not None and ("\0" in command or len(command.encode()) > 65536):
            raise DockerError("invalid or oversized SSH command")

        container_id, state = await self.docker.container_id(route.container)
        if state != "running":
            message = f"container {route.container!r} is {state}"
            try:
                authorized = None if self.routes is None else {entry.container for entry in self.routes.values()}
                names = await self.docker.running_names(authorized)
            except DockerError:
                raise DockerError(message) from None
            raise DockerError(f"{message}; authorized running containers: {', '.join(names) or '(none)'}")

        shell = await self.docker.select_shell(route, container_id, self.settings.shell)
        term = session.term_type
        if term == "":
            term = "dumb"
        args = self.docker.exec_args(route, container_id, terminal=term, interactive=True)
        args.append(shell)
        if command is not None:
            args.extend(("-c", command))
        LOG.info("opening %s session for %s", "PTY" if term else "pipe", route.login)
        return await (pty_session(session, args) if term else pipe_session(session, args))

    async def close(self, listener=None):
        self.closing = True
        if listener is not None:
            listener.close()
        connections = list(self.connections)
        for conn in connections:
            conn.close()
        if self.tasks:
            _, pending = await asyncio.wait(list(self.tasks), timeout=5)
            if pending:
                LOG.error("%d SSH session handlers exceeded the shutdown grace period", len(pending))
        for conn in connections:
            conn.abort()
        if listener is not None:
            await listener.wait_closed()


async def serve_stdio(settings: Settings) -> None:
    # Both endpoints stay within this process. There is no listener for other clients.
    server_end, relay_end = socket.socketpair()
    with server_end, relay_end:
        gateway = Gateway(settings, server_end)
        loop = asyncio.get_running_loop()
        handler = asyncio.current_task()
        for sig in (signal.SIGTERM, signal.SIGHUP):
            loop.add_signal_handler(sig, handler.cancel)
        relay = asyncio.create_task(relay_stream(relay_end))
        try:
            conn = await asyncssh.run_server(server_end, **gateway._ssh_options())
            await conn.wait_closed()
            await relay
        except asyncssh.DisconnectError:
            if relay.done():
                relay.result()
        except asyncio.CancelledError:
            pass
        finally:
            for sig in (signal.SIGTERM, signal.SIGHUP):
                loop.remove_signal_handler(sig)
            relay.cancel()
            await asyncio.gather(relay, return_exceptions=True)
            await gateway.close()


async def serve(settings: Settings, unix_path: Path | None = None) -> None:
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopping.set)

    with (private_listener(unix_path) if unix_path is not None else nullcontext()) as unix_socket:
        gateway = Gateway(settings, unix_socket)
        listener = await gateway.listen()
        address = str(unix_path) if unix_path is not None else f"{settings.listen} port {listener.get_port()}"
        LOG.info("listening on %s with host key %s", address, gateway.host_key.get_fingerprint())
        if gateway.routes is None:
            LOG.info("no route file: authorized connections may use the default user of any running container")
        try:
            await stopping.wait()
        finally:
            await gateway.close(listener)
