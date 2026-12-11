import asyncio
import os
import re
import shutil
import signal
from dataclasses import dataclass

from .config import CONTAINER_NAME, DEFAULT_USER, ConfigError, Route


CHUNK_SIZE = 32768
QUERY_TIMEOUT = 8
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")


class DockerError(RuntimeError):
    pass


def find_docker(command: str) -> str:
    executable = shutil.which(command)
    if executable is None:
        raise ConfigError(f"Docker CLI executable not found: {command!r}")
    return os.path.abspath(executable)


async def _drain(reader: asyncio.StreamReader) -> None:
    while await reader.read(CHUNK_SIZE):
        pass


async def stop_child(child: asyncio.subprocess.Process) -> None:
    """Reap our host-side child even if its output stopped being consumed."""
    if child.stdin is not None:
        child.stdin.close()
    drains = [asyncio.create_task(_drain(reader)) for reader in (child.stdout, child.stderr)
              if reader is not None and not reader.at_eof()]
    try:
        if child.returncode is None:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(child.wait(), timeout=1)
        except TimeoutError:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await child.wait()
        if drains:
            await asyncio.wait(drains, timeout=1)
    finally:
        for task in drains:
            task.cancel()
        await asyncio.gather(*drains, return_exceptions=True)


async def _read_query(reader: asyncio.StreamReader) -> bytes:
    output = bytearray()
    while chunk := await reader.read(CHUNK_SIZE):
        if len(output) + len(chunk) > 65536:
            raise DockerError("Docker query produced too much output")
        output.extend(chunk)
    return bytes(output)


@dataclass(frozen=True)
class Docker:
    executable: str

    async def query(self, *args: str) -> tuple[int, str, str]:
        child = await asyncio.create_subprocess_exec(
            self.executable, *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        tasks = [asyncio.create_task(_read_query(reader)) for reader in (child.stdout, child.stderr)]
        try:
            async with asyncio.timeout(QUERY_TIMEOUT):
                stdout, stderr = await asyncio.gather(*tasks)
                status = await child.wait()
        except TimeoutError as exc:
            raise DockerError("Docker query timed out") from exc
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await stop_child(child)
        return status, stdout.decode(errors="replace"), stderr.decode(errors="replace")

    async def container_id(self, name: str) -> tuple[str | None, str]:
        status, output, _ = await self.query(
            "container", "ls", "--all", "--no-trunc", f"--filter=name=^/{re.escape(name)}$",
            "--format={{.ID}} {{.Names}} {{.State}}",
        )
        if status:
            raise DockerError("cannot list containers; check the Docker daemon, context and service user's permissions")
        for line in output.splitlines():
            fields = line.split()
            if len(fields) == 3 and fields[1] == name and CONTAINER_ID.fullmatch(fields[0]):
                return fields[0], fields[2]
        return None, "missing"

    async def running_names(self, authorized: set[str] | None) -> list[str]:
        status, output, _ = await self.query(
            "container", "ls", "--filter=status=running", "--format={{.Names}}",
        )
        if status:
            raise DockerError("could not list running containers")
        names = {name for name in output.splitlines() if CONTAINER_NAME.fullmatch(name)}
        return sorted(names if authorized is None else names & authorized)

    def exec_args(self, route: Route, container_id: str, *, terminal: str | None = None,
                  interactive: bool = False) -> list[str]:
        args = [self.executable, "container", "exec"]
        if interactive:
            args.append("-i")
        if terminal is not None:
            args.extend(("-t", f"--env=TERM={terminal}"))
        if route.user != DEFAULT_USER:
            args.append(f"--user={route.user}")
        args.append(container_id)
        return args

    async def select_shell(self, route: Route, container_id: str, preferred: str) -> str:
        candidates = ("/bin/bash", "/bin/sh") if preferred == "auto" else (preferred,)
        args = self.exec_args(route, container_id)
        args.insert(-1, "--env=BASH_ENV=")  # Do not run Bash startup files just to discover the shell.
        for shell in candidates:
            status, _, error = await self.query(*args[1:], shell, "-c", "exit 0")
            if status == 0:
                return shell
            if status != 127 and "executable file not found" not in error:
                raise DockerError(f"cannot start {shell} as the selected container user")
        raise DockerError("no usable shell found; configure an absolute shell path in the container")
