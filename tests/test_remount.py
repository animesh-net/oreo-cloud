import fcntl
import subprocess
from datetime import UTC, datetime, timedelta

import pytest

from oreo import alerts, backup, docker_api, remount

T0 = datetime(2026, 11, 30, 3, 42, tzinfo=UTC)
LATER = T0 + timedelta(seconds=60)
HOT = "Data (Hot Tier | data-hot-ssd1)"
MOUNT = "/mnt/data-hot-ssd1"
PHOTOS = {
    "Id": "p1",
    "Names": ["/oreo-cloud-photos"],
    "State": "running",
    "Mounts": [{"Source": "/mnt/data-hot-ssd1/library"}],
}
AGENT = {
    "Id": "a1",
    "Names": ["/oreo-cloud-agent"],
    "State": "running",
    "Mounts": [{"Source": "/mnt"}],  # the whole /mnt, not a folder on this drive
}
DB = {"Id": "d1", "Names": ["/oreo-cloud-db"], "State": "running", "Mounts": [{"Source": "/srv"}]}


def mountinfo(source=None, options="rw"):
    root = "25 1 259:2 / / rw - ext4 /dev/nvme0n1p2 rw\n"
    if not source:
        return root
    return root + f"27 25 8:1 / {MOUNT} rw,relatime shared:3 - ext4 /dev/{source} {options}\n"


class Fake:
    """A host whose drive is `partition`, mounted from `source`, with what the commands do."""

    def __init__(self, tmp_path, monkeypatch, *, partition="sdc1", source=None, fsck=0):
        self.tmp_path, self.partition, self.fsck = tmp_path, partition, fsck
        self.commands, self.stopped, self.started, self.sent = [], [], [], []
        self.info = tmp_path / "mountinfo"
        self.info.write_text(mountinfo(source))
        self.root = tmp_path / "root"
        (self.root / "mnt/data-hot-ssd1").mkdir(parents=True)
        self.running = [PHOTOS, AGENT, DB]
        self.mount_fails = False
        monkeypatch.setenv("OREO_STATE_DIR", str(tmp_path / "state"))
        monkeypatch.setattr(backup, "LOCK_FILE", tmp_path / "storage.lock")

    def run(self, command, timeout=60):
        self.commands.append(command[0])
        code = {"e2fsck": self.fsck, "mount": 1 if self.mount_fails else 0}.get(command[0], 0)
        if command[0] == "mount" and not self.mount_fails:
            self.info.write_text(mountinfo(self.partition))
        if command[0] in ("umount",):
            self.info.write_text(mountinfo())
        return subprocess.CompletedProcess(command, code, "", "mount: busy" if code else "")

    def host(self):
        return remount.Host(
            run=self.run,
            containers=lambda: self.running,
            stop=self.stopped.append,
            start=self.started.append,
            partition_of=lambda label: self.partition,
            mountinfo=self.info,
            host_root=self.root,
            send=lambda message, **kwargs: self.sent.append(message),
        )


@pytest.fixture
def make(tmp_path, monkeypatch):
    return lambda **kwargs: Fake(tmp_path, monkeypatch, **kwargs)


def check(fake, now):
    return fake.host().check("data-hot-ssd1", MOUNT, HOT, now)


def test_healthy_drive_is_left_alone(make):
    fake = make(partition="sdc1", source="sdc1")
    assert check(fake, T0).ok
    assert fake.commands == [] and fake.stopped == []


def test_no_drive_attached_does_nothing(make):
    fake = make(partition=None)
    fake.partition = None
    result = check(fake, T0)
    assert not result.ok and "not attached" in result.detail
    assert fake.commands == []


def test_first_sighting_only_waits(make):
    fake = make()
    assert "checking again" in check(fake, T0).detail
    assert fake.commands == [] and fake.stopped == []


def test_unmounted_drive_is_checked_mounted_and_containers_restarted(make):
    fake = make()
    check(fake, T0)
    result = check(fake, LATER)
    assert result.ok
    # Only the container with a folder on the drive is touched, not the agent or the database.
    assert fake.stopped == ["p1"] and fake.started == ["p1"]
    assert fake.commands == ["e2fsck", "mount"]
    assert fake.sent == [
        f"✅ {HOT}: remounted automatically (not mounted)\n🔍 Disk check: no errors\n"
        "▶️ Restarted: oreo-cloud-photos"
    ]
    assert alerts._load(alerts._state_path("remount-data-hot-ssd1")) == {}


def test_errors_fixed_by_the_disk_check_are_reported(make):
    fake = make(fsck=1)
    check(fake, T0)
    assert check(fake, LATER).ok
    assert "Disk check: errors found and fixed" in fake.sent[0]


def test_stale_mount_from_the_old_device_is_unmounted_first(make):
    fake = make(partition="sdc1", source="sda1")
    check(fake, T0)
    assert check(fake, LATER).ok
    assert fake.commands == ["umount", "e2fsck", "mount"]
    assert "still mounted from sda1, now sdc1" in fake.sent[0]


def test_read_only_mount_is_repaired(make):
    fake = make(partition="sdc1", source="sdc1")
    fake.info.write_text(mountinfo("sdc1", "ro,errors=remount-ro"))
    check(fake, T0)
    assert check(fake, LATER).ok
    assert fake.commands == ["umount", "e2fsck", "mount"]


def test_files_under_the_mount_point_stop_the_remount(make):
    fake = make()
    (fake.root / "mnt/data-hot-ssd1/library").mkdir()
    check(fake, T0)
    result = check(fake, LATER)
    assert not result.ok and "has files in it (library)" in result.detail
    assert fake.commands == []  # no e2fsck, no mount
    assert fake.started == []  # still stopped, so nothing writes into the empty folder
    assert alerts._load(alerts._state_path("remount-data-hot-ssd1"))["stopped"] == [
        ["p1", "oreo-cloud-photos"]
    ]


def test_errors_the_disk_check_cannot_fix_leave_the_drive_unmounted(make):
    fake = make(fsck=4)
    check(fake, T0)
    result = check(fake, LATER)
    assert not result.ok and "exit 4" in result.detail
    assert fake.commands == ["e2fsck"] and fake.started == []


def test_failed_mount_is_reported(make):
    fake = make()
    fake.mount_fails = True
    check(fake, T0)
    assert "mount failed: mount: busy" in check(fake, LATER).detail


def test_failed_attempt_is_not_repeated_straight_away(make):
    fake = make(fsck=4)
    check(fake, T0)
    check(fake, LATER)
    check(fake, LATER + timedelta(minutes=2))
    assert fake.commands == ["e2fsck"]
    fake.fsck = 0
    assert check(fake, LATER + timedelta(minutes=11)).ok
    assert fake.started == ["p1"]  # the container stopped by the first attempt starts again


def test_a_running_backup_delays_the_remount(make):
    fake = make()
    check(fake, T0)
    with backup.LOCK_FILE.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        result = check(fake, LATER)
    assert not result.ok and "backup or update is running" in result.detail
    assert fake.stopped == []
    assert check(fake, LATER + timedelta(seconds=60)).ok  # next run, lock free


def test_drive_mounted_by_hand_restarts_the_containers_stopped_earlier(make):
    fake = make(fsck=4)
    check(fake, T0)
    check(fake, LATER)
    fake.info.write_text(mountinfo("sdc1"))
    assert check(fake, LATER + timedelta(minutes=1)).ok
    assert fake.started == ["p1"]
    assert fake.sent[-1] == f"✅ {HOT}: mounted again; restarted: oreo-cloud-photos"


def test_docker_failure_is_reported(make):
    fake = make()
    host = fake.host()
    host.containers = lambda: (_ for _ in ()).throw(docker_api.DockerError("no socket"))
    alerts_sent = []
    host.send = lambda message, **kwargs: alerts_sent.append(message)
    host.check("data-hot-ssd1", MOUNT, HOT, T0)
    result = host.check("data-hot-ssd1", MOUNT, HOT, LATER)
    assert not result.ok and "no socket" in result.detail


def test_configured_pairs(monkeypatch):
    monkeypatch.setenv("OREO_REMOUNT", "a=/mnt/a; b=/mnt/b;broken")
    assert remount.configured() == [("a", "/mnt/a"), ("b", "/mnt/b")]
