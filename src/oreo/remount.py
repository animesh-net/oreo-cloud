"""Remount a data drive that dropped off USB, after checking its filesystem.

A power dip can cut the USB drive for a moment. It comes back under a new kernel name, but
nothing mounts it again, and the containers keep the dead mount. When the drive is attached
but its mount point is missing, stale or read-only, this stops the containers that use it,
unmounts it, refuses to go on if the folder underneath has files in it (something wrote there
while the drive was away), runs e2fsck, mounts it, starts the containers again and sends one
ntfy message with the result. If any step fails the containers stay stopped, so nothing
writes into the empty folder, and the failure is reported like any other alert.

The commands run in the host's namespaces through nsenter, which needs the privileged agent
service in compose.yaml.
"""

import os
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from oreo import alerts, backup, docker_api, drives, net, notify, storage
from oreo.checks import Check

DEFAULT_REMOUNT = "data-hot-ssd1=/mnt/data-hot-ssd1"
HOST_ROOT = Path("/proc/1/root")
HOST_MOUNTINFO = Path("/proc/1/mountinfo")
# The drive must look wrong on two runs in a row before anything is touched: right after it
# comes back, udev is still settling.
SETTLE_SECONDS = 45
# After a failed attempt, wait this long before trying again; the alert says what failed.
RETRY_SECONDS = 600
FSCK_TIMEOUT = 1800

Runner = Callable[..., subprocess.CompletedProcess]


class RemountError(Exception):
    pass


def host_run(command: Sequence[str], timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(
        [*net.HOST_PREFIX, *command], capture_output=True, text=True, timeout=timeout, check=False
    )


def configured() -> list[tuple[str, str]]:
    """(label, mount point) pairs from OREO_REMOUNT: `label=/mount;label=/mount`."""
    pairs = []
    for item in os.environ.get("OREO_REMOUNT", DEFAULT_REMOUNT).split(";"):
        label, _, mount = item.partition("=")
        if label.strip() and mount.strip():
            pairs.append((label.strip(), mount.strip()))
    return pairs


def _under(mount: str, source: str) -> bool:
    return source == mount or source.startswith(mount.rstrip("/") + "/")


@dataclass
class Host:
    run: Runner = host_run
    containers: Callable[[], list[dict]] = docker_api.list_containers
    stop: Callable[[str], None] = docker_api.stop_container
    start: Callable[[str], None] = docker_api.start_container
    partition_of: Callable[[str], str | None] = drives.find_partition
    mountinfo: Path = HOST_MOUNTINFO
    host_root: Path = HOST_ROOT
    send: Callable[..., None] = notify.send

    def mount_state(self, mount: str) -> tuple[str, bool] | None:
        """(partition, read-only) of what is mounted at `mount`, or None."""
        found = None
        for line in self.mountinfo.read_text().splitlines():
            before, _, after = line.partition(" - ")
            fields, rest = before.split(), after.split()
            if len(fields) > 5 and len(rest) > 1 and storage._unescape(fields[4]) == mount:
                options = fields[5].split(",") + (rest[2].split(",") if len(rest) > 2 else [])
                found = (Path(rest[1]).name, "ro" in options)
        return found

    def problem(self, label: str, mount: str) -> tuple[bool, str | None]:
        """(healthy, why): why is None when there is nothing this job can do."""
        try:
            partition, state = self.partition_of(label), self.mount_state(mount)
        except OSError:  # no host access: not the privileged agent
            return False, None
        if partition is None:  # the drive is not attached; only a replug helps
            return False, None
        if state is None:
            return False, "not mounted"
        source, read_only = state
        if source != partition:
            return False, f"still mounted from {source}, now {partition}"
        if read_only:
            return False, "mounted read-only after errors"
        return True, None

    def _host(self, command: list[str], timeout: float = 60) -> subprocess.CompletedProcess:
        try:
            return self.run(command, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as error:
            raise RemountError(f"{command[0]}: {error}") from error

    def _stop_users(self, mount: str) -> list[list[str]]:
        """Stop the running containers that have a folder on this drive; [id, name] of each."""
        stopped = []
        for container in self.containers():
            sources = [m.get("Source", "") for m in container.get("Mounts") or []]
            if container.get("State") == "running" and any(_under(mount, s) for s in sources):
                stopped.append([container["Id"], container["Names"][0].lstrip("/")])
                self.stop(container["Id"])
        return stopped

    def _start(self, stopped: list[list[str]]) -> None:
        for container_id, _ in stopped:
            self.start(container_id)

    def repair(self, mount: str, partition: str, stopped: list[list[str]]) -> str:
        """Unmount, check and mount again; the e2fsck result in words."""
        if self.mount_state(mount) is not None:
            if self._host(["umount", mount]).returncode:
                self._host(["umount", "-l", mount])
            if self.mount_state(mount) is not None:
                raise RemountError("the old mount cannot be unmounted")
        leftover = sorted(os.listdir(self.host_root / mount.lstrip("/")))
        if leftover:
            raise RemountError(
                f"the folder under {mount} has files in it ({', '.join(leftover[:3])}), "
                "not mounting over them"
            )
        fsck = self._host(["e2fsck", "-p", f"/dev/{partition}"], FSCK_TIMEOUT)
        if fsck.returncode > 1:
            last = (fsck.stdout.strip() or fsck.stderr.strip()).splitlines()[-1:]
            raise RemountError(
                f"disk check found errors it could not fix (e2fsck exit {fsck.returncode}): "
                f"{last[0] if last else 'no output'}; run e2fsck by hand, the drive stays unmounted"
            )
        mounted = self._host(["mount", mount])
        state = self.mount_state(mount)
        if mounted.returncode or state is None or state[1] or state[0] != partition:
            raise RemountError(f"mount failed: {mounted.stderr.strip() or 'not read-write'}")
        return "errors found and fixed" if fsck.returncode == 1 else "no errors"

    def check(self, label: str, mount: str, name: str, now: datetime) -> Check:
        check_name = f"mount {mount}"
        key = f"remount-{label}"
        path = alerts._state_path(key)
        state = alerts._load(path)
        healthy, why = self.problem(label, mount)
        if healthy:
            return self._healthy(key, path, state, check_name, name)
        if why is None:
            if "seen" in state:
                alerts._save(path, {k: v for k, v in state.items() if k != "seen"})
            return Check(check_name, False, "drive not attached, nothing to remount")

        seen = datetime.fromisoformat(state["seen"]) if state.get("seen") else now
        tried = datetime.fromisoformat(state["tried"]) if state.get("tried") else None
        state["seen"] = seen.isoformat()
        if (now - seen).total_seconds() < SETTLE_SECONDS:
            alerts._save(path, state)
            return Check(check_name, False, f"{why}, checking again shortly")
        if tried and (now - tried).total_seconds() < RETRY_SECONDS:
            return Check(check_name, False, f"{why}, last attempt failed")
        partition = self.partition_of(label)
        if partition is None:
            return Check(check_name, False, "drive not attached, nothing to remount")
        try:
            with backup.storage_lock(0):
                state["tried"] = now.isoformat()
                stopped = state.get("stopped", [])
                alerts._save(path, state)
                new = self._stop_users(mount)
                state["stopped"] = stopped = stopped + [c for c in new if c not in stopped]
                alerts._save(path, state)
                result = self.repair(mount, partition, stopped)
                self._start(stopped)
        except backup.BackupError:
            return Check(check_name, False, f"{why}, a backup or update is running")
        except (RemountError, docker_api.DockerError, OSError) as error:
            detail = f"{why}; automatic remount failed: {error}"
            alerts.notify_on_change(
                f"{key}-alert",
                f"{name} remount",
                [Check(check_name, False, detail)],
                send=self.send,
            )
            return Check(check_name, False, detail)
        restarted = ", ".join(n for _, n in stopped) or "nothing was using it"
        self.send(
            f"✅ {name}: remounted automatically ({why})\n"
            f"🔍 Disk check: {result}\n▶️ Restarted: {restarted}",
            title="Oreo Cloud OK",
            tags="white_check_mark",
        )
        alerts.notify_on_change(
            f"{key}-alert", f"{name} remount", [Check(check_name, True, "mounted")], send=_quiet
        )
        alerts._save(path, {})
        return Check(check_name, True, f"remounted ({result})")

    def _healthy(self, key: str, path: Path, state: dict, check_name: str, name: str) -> Check:
        stopped = state.get("stopped")
        if stopped:  # a repair left containers stopped, or the drive was mounted by hand
            try:
                self._start(stopped)
            except docker_api.DockerError as error:
                detail = f"mounted, but a container could not be started: {error}"
                alerts.notify_on_change(
                    key, f"{name} remount", [Check(check_name, False, detail)], send=self.send
                )
                return Check(check_name, False, detail)
            self.send(
                f"✅ {name}: mounted again; restarted: {', '.join(n for _, n in stopped)}",
                title="Oreo Cloud OK",
                tags="white_check_mark",
            )
            alerts.notify_on_change(
                f"{key}-alert", f"{name} remount", [Check(check_name, True, "mounted")], send=_quiet
            )
        if state:
            alerts._save(path, {})
        return Check(check_name, True, "mounted")


def _quiet(*args, **kwargs) -> None:
    """Stands in for ntfy where only the stored alert state should be cleared."""


def run_once(host: Host | None = None, now: datetime | None = None) -> list[Check]:
    host = host or Host()
    now = now or datetime.now(UTC)
    names = dict(drives.configured())
    return [host.check(label, mount, names.get(label, label), now) for label, mount in configured()]
