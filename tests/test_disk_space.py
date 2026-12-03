"""WSL virtual disks report their max size; the Windows drive is the real limit."""
from collections import namedtuple

from phonos_app.helpers import disk_space

DU = namedtuple("DU", "total used free")
GB = 1024 ** 3


def _patch(monkeypatch, wsl, fstype, vhd, host):
    monkeypatch.setattr(disk_space, "is_wsl", lambda: wsl)
    monkeypatch.setattr(disk_space, "_fstype", lambda p: fstype)
    monkeypatch.setattr(disk_space.shutil, "disk_usage", lambda p: host if str(p).startswith("/mnt/") else vhd)


def test_wsl_vhd_limited_by_full_windows_drive(monkeypatch):
    _patch(monkeypatch, True, "ext4", DU(1000 * GB, 3 * GB, 950 * GB), DU(238 * GB, 236 * GB, 2 * GB))
    du = disk_space.disk_usage("/root/phonos")
    assert du.free == 2 * GB and du.total == 238 * GB and du.limited_by == "C:"


def test_wsl_vhd_max_size_is_the_limit(monkeypatch):
    _patch(monkeypatch, True, "ext4", DU(256 * GB, 6 * GB, 250 * GB), DU(2000 * GB, 100 * GB, 1900 * GB))
    du = disk_space.disk_usage("/root/phonos")
    assert du.free == 250 * GB and du.limited_by is None


def test_drvfs_path_and_non_wsl_untouched(monkeypatch):
    vhd = DU(1000 * GB, 3 * GB, 950 * GB)
    _patch(monkeypatch, True, "9p", vhd, DU(238 * GB, 236 * GB, 2 * GB))
    assert disk_space.disk_usage("/data").free == 950 * GB
    _patch(monkeypatch, False, "ext4", vhd, DU(238 * GB, 236 * GB, 2 * GB))
    assert disk_space.disk_usage("/data").limited_by is None


def test_other_drive_via_env(monkeypatch):
    monkeypatch.setenv("PHONOS_WSL_VHD_DRIVE", "D:")
    assert disk_space._host_drive() == ("/mnt/d", "D:")
