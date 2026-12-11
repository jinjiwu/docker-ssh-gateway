import argparse
import asyncio
import os
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import patch

import asyncssh

from docker_ssh_gateway.bridge import pipe_session
from docker_ssh_gateway.cli import ssh_config
from docker_ssh_gateway.config import ConfigError, Settings, read_host_key, read_public_keys, read_routes
from docker_ssh_gateway.local import private_listener, same_user_peer
from docker_ssh_gateway.server import Gateway


def docker(*args):
    return subprocess.run(("docker", *args), check=True, capture_output=True, timeout=90).stdout.decode().strip()


def cleanup_container(name):
    subprocess.run(("docker", "rm", "--force", name), capture_output=True, timeout=20)


def write_key(path, key):
    path.write_bytes(key.export_private_key())
    path.chmod(0o600)


@dataclass
class CommandResult:
    status: int
    stdout: bytes
    stderr: bytes


async def run(*args, data=b""):
    process = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(data), 25)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise
    return CommandResult(process.returncode, stdout, stderr)


class ConfigTests(unittest.TestCase):
    def test_no_arguments_outside_ssh_still_requires_subcommand(self):
        executable = Path(sys.executable).with_name("docker-ssh-gateway")
        env = os.environ.copy()
        env.pop("SSH_CONNECTION", None)
        result = subprocess.run([executable], env=env, stdin=subprocess.DEVNULL,
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"the following arguments are required: command", result.stderr)

    def test_key_file_fails_closed_and_host_key_is_persistent(self):
        with tempfile.TemporaryDirectory() as temp:
            host_key = Path(temp) / "host_ed25519"
            public_keys = Path(temp) / "authorized_keys"
            with self.assertRaises(FileNotFoundError):
                read_public_keys(public_keys)
            public_keys.write_text("# no keys\n")
            with self.assertRaises(ConfigError):
                read_public_keys(public_keys)
            fingerprint = read_host_key(host_key, create=True).get_fingerprint()
            self.assertEqual(host_key.stat().st_mode & 0o777, 0o600)
            self.assertEqual(read_host_key(host_key, create=True).get_fingerprint(), fingerprint)
            key = asyncssh.generate_private_key("ssh-ed25519")
            public_keys.write_bytes(key.export_public_key())
            self.assertEqual(read_public_keys(public_keys), {key.public_data})
            with public_keys.open("ab") as file:
                file.write(b'restrict ' + key.export_public_key())
            with self.assertRaises(ConfigError):
                read_public_keys(public_keys)
            host_key.chmod(0o644)
            with self.assertRaises(ConfigError):
                read_host_key(host_key, create=True)

    def test_routes_reject_invalid_names_and_include_explicit_users(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "routes.toml"
            path.write_text('[routes]\ndev = ["@default", "65534"]\n')
            self.assertEqual(set(read_routes(path)), {"dev", "65534+dev"})
            path.write_text('[routes]\n"-dev" = ["@default"]\n')
            with self.assertRaises(ConfigError):
                read_routes(path)
            path.write_text('[routes]\ndev = ["root:root"]\n')
            with self.assertRaises(ConfigError):
                read_routes(path)

    def test_route_file_discovery_requires_files_explicitly_selected(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"XDG_CONFIG_HOME": temp}, clear=True):
            cli_args = argparse.Namespace()
            self.assertIsNone(Settings.from_args(cli_args).routes)

            explicit = Path(temp) / "explicit.toml"
            with self.assertRaises(FileNotFoundError):
                Gateway(Settings.from_args(argparse.Namespace(routes=str(explicit))))
            with patch.dict(os.environ, {"DSG_ROUTES": str(explicit)}):
                with self.assertRaises(FileNotFoundError):
                    Gateway(Settings.from_args(cli_args))

            default_path = Path(temp) / "docker-ssh-gateway" / "routes.toml"
            default_path.parent.mkdir()
            default_path.symlink_to(explicit)
            with self.assertRaises(FileNotFoundError):
                Gateway(Settings.from_args(cli_args))
            explicit.write_text("[routes]\n")
            self.assertEqual(Settings.from_args(cli_args).routes, default_path)
            with self.assertRaises(ConfigError):
                Gateway(Settings.from_args(cli_args))

    def test_local_listener_requires_private_directory_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / "private"
            directory.mkdir()
            directory.chmod(0o755)
            path = directory / "ssh.sock"
            with self.assertRaises(PermissionError):
                with private_listener(path):
                    self.fail("insecure socket directory was accepted")
            directory.chmod(0o700)

            with private_listener(path) as listener:
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                with self.assertRaises(OSError):
                    with private_listener(path):
                        self.fail("opened a second listener at the same path")
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
                    peer.connect(str(path))
                    connected, _ = listener.accept()
                    with connected:
                        self.assertTrue(same_user_peer(connected))
                        with patch("docker_ssh_gateway.local.os.geteuid", return_value=os.geteuid() + 1):
                            self.assertFalse(same_user_peer(connected))
            self.assertFalse(path.exists())

    def test_local_gateway_rejects_tcp_socket(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            with self.assertRaises(ConfigError):
                Gateway(Settings.from_args(argparse.Namespace()), sock)


@unittest.skipUnless(shutil.which("docker") and shutil.which("ssh"), "requires Docker and OpenSSH")
class GatewayTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        prefix = f"dsg-test-{secrets.token_hex(4)}"
        cls.target = f"{prefix}-dev"
        cls.stopped = f"{prefix}-stopped"
        cls.unlisted = f"{prefix}-private"
        cls.addClassCleanup(cleanup_container, cls.target)
        docker("run", "--rm", "-d", "--name", cls.target, "alpine:3.22", "sleep", "3600")
        cls.addClassCleanup(cleanup_container, cls.unlisted)
        docker("run", "--rm", "-d", "--user=65534", "--name", cls.unlisted, "alpine:3.22", "sleep", "3600")
        cls.addClassCleanup(cleanup_container, cls.stopped)
        docker("create", "--name", cls.stopped, "alpine:3.22", "true")
        if shutil.which("rsync"):
            docker("exec", cls.target, "apk", "add", "--no-cache", "rsync")

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.key = asyncssh.generate_private_key("ssh-ed25519")
        self.key_file = self.path / "identity"
        write_key(self.key_file, self.key)
        self.keys = self.path / "authorized_keys"
        self.keys.write_bytes(self.key.export_public_key())
        self.host_key = self.path / "host_key"
        self.routes = self.path / "routes.toml"
        self.routes.write_text(f'[routes]\n{self.target} = ["@default", "65534"]\n{self.stopped} = ["@default"]\n')
        self.settings = Settings("127.0.0.1", 0, self.host_key, self.keys, self.routes, "auto", "docker")
        self.listener = None
        await self.start_gateway()

    async def start_gateway(self):
        self.gateway = Gateway(self.settings)
        self.listener = await self.gateway.listen()
        self.port = self.listener.get_port()
        self.known_hosts = self.path / "known_hosts"
        self.known_hosts.write_bytes(f"[127.0.0.1]:{self.port} ".encode() + self.gateway.host_key.export_public_key())

    async def asyncTearDown(self):
        if self.listener is not None:
            await self.gateway.close(self.listener)

    def ssh_args(self, identity=None):
        return ["ssh", "-F", "/dev/null", "-T", "-p", str(self.port),
                "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
                "-o", f"UserKnownHostsFile={self.known_hosts}", "-i", str(identity or self.key_file)]

    async def connect(self):
        return await asyncssh.connect("127.0.0.1", self.port, config=None, username=self.target,
                                      client_keys=[self.key], known_hosts=str(self.known_hosts))

    async def test_authentication_and_authorized_identity(self):
        wrong_key = self.path / "incorrect"
        write_key(wrong_key, asyncssh.generate_private_key("ssh-ed25519"))
        denied = await run(*self.ssh_args(wrong_key), f"{self.target}@127.0.0.1", "id")
        self.assertEqual(denied.status, 255, denied.stderr)
        self.assertIn(b"Permission denied", denied.stderr)

        for login, uid in ((self.target, b"0\n"), (f"65534+{self.target}", b"65534\n")):
            result = await run(*self.ssh_args(), f"{login}@127.0.0.1", "id -u")
            self.assertEqual((result.status, result.stdout, result.stderr), (0, uid, b""))
        denied = await run(*self.ssh_args(), f"root+{self.target}@127.0.0.1", "id")
        self.assertEqual(denied.status, 1)
        self.assertIn(b"route not authorized", denied.stderr)

    async def test_without_route_file_uses_each_containers_default_user(self):
        await self.gateway.close(self.listener)
        self.listener = None
        self.settings = replace(self.settings, routes=None)
        await self.start_gateway()

        for container, uid in ((self.target, b"0\n"), (self.unlisted, b"65534\n")):
            result = await run(*self.ssh_args(), f"{container}@127.0.0.1", "id -u")
            self.assertEqual((result.status, result.stdout, result.stderr), (0, uid, b""))
        denied_user = await run(*self.ssh_args(), f"root+{self.unlisted}@127.0.0.1", "id -u")
        self.assertEqual(denied_user.status, 1)
        self.assertIn(b"route not authorized", denied_user.stderr)
        wrong_key = self.path / "incorrect"
        write_key(wrong_key, asyncssh.generate_private_key("ssh-ed25519"))
        denied_key = await run(*self.ssh_args(wrong_key), f"{self.unlisted}@127.0.0.1", "id -u")
        self.assertEqual(denied_key.status, 255, denied_key.stderr)
        self.assertIn(b"Permission denied", denied_key.stderr)

        args = argparse.Namespace(alias="containers", host_key_alias=None, jump=None, hostname=None, running=False)
        generic = await ssh_config(self.settings, args)
        self.assertEqual(generic.splitlines()[0], "Host containers")
        args.running = True
        with_shortcuts = await ssh_config(self.settings, args)
        self.assertIn(f"\n    User {self.unlisted}\n", with_shortcuts + "\n")
        self.assertNotIn(self.stopped, with_shortcuts)

    async def test_stopped_route_lists_only_authorized_running_containers(self):
        result = await run(*self.ssh_args(), f"{self.stopped}@127.0.0.1", "id")
        self.assertEqual(result.status, 1)
        self.assertEqual(result.stdout, b"")
        self.assertIn(self.target.encode(), result.stderr)
        self.assertNotIn(self.unlisted.encode(), result.stderr)

    async def test_binary_input_eof_stderr_and_status(self):
        payload = bytes(range(256)) * 24576
        result = await run(*self.ssh_args(), f"{self.target}@127.0.0.1",
                           "cat; printf ':eof'; printf 'stderr-marker' >&2; exit 37", data=payload)
        self.assertEqual(result.status, 37, result.stderr)
        self.assertEqual(result.stderr, b"stderr-marker")
        self.assertEqual(result.stdout, payload + b":eof")

    async def test_pty_term_resize_and_ctrl_c(self):
        async with await self.connect() as client:
            process = await client.create_process(
                "stty -echo; printf '%s\\n' \"$TERM\"; stty size; while read -r _; do stty size; done",
                term_type="xterm-256color", term_size=(91, 33), encoding=None,
            )
            self.assertEqual((await asyncio.wait_for(process.stdout.readline(), 10)).strip(), b"xterm-256color")
            self.assertEqual((await asyncio.wait_for(process.stdout.readline(), 3)).strip(), b"33 91")
            process.change_terminal_size(108, 46)
            limit = time.monotonic() + 3
            while True:
                process.stdin.write(b"size\n")
                size = (await asyncio.wait_for(process.stdout.readline(), 1)).strip()
                if size == b"46 108":
                    break
                self.assertLess(time.monotonic(), limit, f"PTY remained at {size!r}")
                await asyncio.sleep(0.05)
            process.close()
            await process.wait_closed()

            interruptible = await client.create_process(
                "trap 'printf interrupted; exit 42' INT; echo ready; while :; do sleep 1; done",
                term_type="xterm", encoding=None,
            )
            self.assertEqual((await asyncio.wait_for(interruptible.stdout.readline(), 8)).strip(), b"ready")
            interruptible.stdin.write(b"\x03")
            result = await interruptible.wait(timeout=5)
            self.assertEqual(result.exit_status, 42, result.stdout)
            self.assertIn(b"interrupted", result.stdout)

    async def test_interactive_shell_without_remote_command(self):
        async with await self.connect() as client:
            shell = await client.create_process(term_type="xterm", encoding=None)
            shell.stdin.write(b'''printf '\\nINTERACTIVE_OK:%s\\n' "$(id -u)"; exit 19\n''')
            result = await shell.wait(timeout=8)
            self.assertEqual(result.exit_status, 19, result.stdout)
            self.assertIn(b"INTERACTIVE_OK:0", result.stdout)

    async def test_forwarding_and_subsystems_are_rejected(self):
        async with await self.connect() as client:
            with self.assertRaises(asyncssh.ChannelOpenError):
                await client.open_connection("127.0.0.1", self.port)
            with self.assertRaises(asyncssh.ChannelOpenError):
                await client.create_process(subsystem="example")
            with self.assertRaises(asyncssh.ChannelOpenError):
                await client.start_sftp_client()

    async def test_native_proxy_jump(self):
        destination = self.port

        class JumpServer(asyncssh.SSHServer):
            def connection_requested(self, dest_host, dest_port, orig_host, orig_port):
                return dest_host == "127.0.0.1" and dest_port == destination

        jump_key = asyncssh.generate_private_key("ssh-ed25519")
        async with await asyncssh.listen("127.0.0.1", 0, server_host_keys=[jump_key],
                                         server_factory=JumpServer, authorized_client_keys=str(self.keys),
                                         config=None) as jump:
            with self.known_hosts.open("ab") as file:
                file.write(f"[127.0.0.1]:{jump.get_port()} ".encode() + jump_key.export_public_key())
                file.write(b"jumped-key " + self.gateway.host_key.export_public_key())
            args = argparse.Namespace(alias="jumped", host_key_alias=None, jump="fixture-jump",
                                      hostname=None, running=False)
            settings = Settings("127.0.0.1", self.port, self.host_key, self.keys, self.routes, "auto", "docker")
            config = self.path / "ssh_config"
            config.write_text(await ssh_config(settings, args) + f"\n\nHost fixture-jump\n"
                              f"    HostName 127.0.0.1\n    Port {jump.get_port()}\n    User fixture\n\n"
                              f"Host *\n    IdentityFile {self.key_file}\n    IdentitiesOnly yes\n"
                              f"    UserKnownHostsFile {self.known_hosts}\n    StrictHostKeyChecking yes\n    BatchMode yes\n")
            result = await run("ssh", "-F", str(config), f"jumped-{self.target}", "echo jumped")
            self.assertEqual((result.status, result.stdout), (0, b"jumped\n"), result.stderr)

    async def test_private_socket_through_authenticated_host_ssh(self):
        path = self.path / "private" / "ssh.sock"
        settings = replace(self.settings, authorized_keys=self.path / "unused-key-file", routes=None)
        with private_listener(path) as sock:
            local = Gateway(settings, sock)
            listener = await local.listen()
            try:
                await self.check_stdio_login(local.host_key, ["--socket", str(path)])
            finally:
                await local.close(listener)

    async def test_stdio_runs_through_host_ssh_without_listener_or_key_file(self):
        await self.gateway.close(self.listener)
        self.listener = None
        isolated_home = self.path / "isolated-home"
        isolated_home.mkdir()
        env_command = ["env", f"HOME={isolated_home}", f"XDG_CONFIG_HOME={isolated_home / '.config'}"]
        executable = str(Path(sys.executable).with_name("docker-ssh-gateway"))
        existing_mode = await run(*env_command, executable, "stdio")
        self.assertEqual(existing_mode.status, 1)
        self.assertIn(b"docker-ssh-gateway", existing_mode.stderr)
        await self.check_stdio_login(self.gateway.host_key, ["--direct", "--host-key", str(self.host_key)], env_command)
        self.assertEqual(list(isolated_home.iterdir()), [])

    async def test_bare_command_through_authenticated_host_ssh(self):
        await self.gateway.close(self.listener)
        self.listener = None
        home = self.path / "bare-home"
        config_dir = home / ".config" / "docker-ssh-gateway"
        host_key = read_host_key(config_dir / "host_ed25519", create=True)
        path = str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")
        env_command = ["env", f"HOME={home}", f"XDG_CONFIG_HOME={home / '.config'}", f"PATH={path}",
                       "SSH_CONNECTION=127.0.0.1 40000 127.0.0.1 22"]
        await self.check_stdio_login(host_key, [], env_command, bare=True)
        self.assertEqual({file.name for file in config_dir.iterdir()}, {"host_ed25519"})
        self.assertFalse((home / ".local" / "state" / "docker-ssh-gateway").exists())

    async def check_stdio_login(self, inner_host_key, args, env_command=(), *, bare=False):
        executable = "docker-ssh-gateway" if bare else str(Path(sys.executable).with_name("docker-ssh-gateway"))
        host_command = "docker-ssh-gateway" if bare else "fixture-stdio"
        command = [executable] if bare else [executable, "stdio", *args]

        async def host_exec(process):
            if process.command == host_command:
                status = await pipe_session(process, [*env_command, *command])
                process.exit(status)
            else:
                process.exit(1)

        host_key = asyncssh.generate_private_key("ssh-ed25519")
        async with await asyncssh.listen("127.0.0.1", 0, server_host_keys=[host_key],
                                         authorized_client_keys=str(self.keys), config=None,
                                         process_factory=host_exec, encoding=None) as host:
            self.known_hosts.write_bytes(f"[127.0.0.1]:{host.get_port()} ".encode() + host_key.export_public_key()
                                         + b"private-key " + inner_host_key.export_public_key())
            host_config = self.path / "host_config"
            host_config.write_text(
                f"Host fixture-host\n    HostName 127.0.0.1\n    Port {host.get_port()}\n"
                f"    User fixture\n    IdentityFile {self.key_file}\n    IdentitiesOnly yes\n"
                f"    UserKnownHostsFile {self.known_hosts}\n    StrictHostKeyChecking yes\n    BatchMode yes\n"
            )
            proxy = shlex.join(["ssh", "-F", str(host_config), "-T", "fixture-host", host_command])
            payload = bytes(range(256)) * 4096
            result = await run("ssh", "-F", "/dev/null", "-T", "-o", f"ProxyCommand={proxy}",
                               "-o", "HostKeyAlias=private-key", "-o", "PubkeyAuthentication=no",
                               "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                               "-o", f"UserKnownHostsFile={self.known_hosts}",
                               f"{self.unlisted}@private-gateway", "id -u; cat; exit 37", data=payload)
            self.assertEqual((result.status, result.stdout, result.stderr), (37, b"65534\n" + payload, b""))

    @unittest.skipUnless(shutil.which("rsync"), "requires rsync")
    async def test_rsync_transfer(self):
        local = self.path / "payload.bin"
        local.write_bytes(bytes(range(256)) * 4096)
        destination = f"{self.target}@127.0.0.1:/tmp/{secrets.token_hex(8)}.bin"
        result = await run("rsync", "-a", "-e", shlex.join(self.ssh_args()), str(local), destination)
        self.assertEqual(result.status, 0, result.stderr)
        downloaded = self.path / "downloaded.bin"
        result = await run("rsync", "-a", "-e", shlex.join(self.ssh_args()), destination, str(downloaded))
        self.assertEqual(result.status, 0, result.stderr)
        self.assertEqual(local.read_bytes(), downloaded.read_bytes())

    async def test_disconnect_and_shutdown_reap_host_processes(self):
        thread_children = Path(f"/proc/{os.getpid()}/task/{os.getpid()}/children")
        for term_type, shutdown in ((None, False), ("xterm", False), ("xterm", True)):
            client = await self.connect()
            self.addAsyncCleanup(client.wait_closed)
            self.addCleanup(client.abort)
            process = await client.create_process('echo "ready $$"; exec sleep 90',
                                                  term_type=term_type, encoding=None)
            ready = (await asyncio.wait_for(process.stdout.readline(), 8)).split()
            self.assertEqual(ready[0], b"ready")
            container_pid = str(int(ready[1]))
            children = [pid for pid in thread_children.read_text().split()
                        if b"\0container\0exec\0" in Path(f"/proc/{pid}/cmdline").read_bytes()]
            self.assertTrue(children, "no host-side docker exec process found")
            if shutdown:
                await self.gateway.close(self.listener)
                self.listener = None
            else:
                client.abort()
            await asyncio.wait_for(client.wait_closed(), 5)
            async with asyncio.timeout(5):
                while self.gateway.tasks or any(Path(f"/proc/{pid}").exists() for pid in children):
                    await asyncio.sleep(0.05)
            state = await run("docker", "exec", self.target, "/bin/sh", "-c",
                              'if test -r "/proc/$1/stat"; then cut -d " " -f 3 "/proc/$1/stat"; '
                              'else echo exited; fi', "sh", container_pid)
            self.assertEqual(state.status, 0, state.stderr)
            phase = "shutdown" if shutdown else "disconnect"
            mode = "PTY" if term_type else "pipe"
            print(f"Docker foreground state after {mode} {phase}: {state.stdout.decode().strip()}", flush=True)


if __name__ == "__main__":
    unittest.main()
