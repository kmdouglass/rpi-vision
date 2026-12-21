import os
import stat

import pytest

from rpi_vision import versions
from rpi_vision.versions import SoftwareVersions, collect


def test_collect_on_this_machine():
    v = collect()
    assert v.app and v.python and v.numpy and v.kernel
    assert v.as_dict()["python"] == v.python


def test_versions_are_validated_and_frozen():
    with pytest.raises(ValueError, match="kernel"):
        SoftwareVersions("0.1.0", "3.13.5", "2.2.4", "", None)
    packages = {"libcamera0.5": "0.5.2", "python3-picamera2": "0.3.31-1"}
    v = SoftwareVersions("0.1.0", "3.13.5", "2.2.4", "6.12", None, packages)
    packages["python3-picamera2"] = "changed"
    assert v.packages["python3-picamera2"] == "0.3.31-1"
    with pytest.raises(TypeError):
        v.packages["libcamera0.5"] = "changed"


def test_debian_packages_keeps_only_installed_ones(tmp_path, monkeypatch):
    # A stand-in for dpkg-query: one installed package, one removed whose configuration files remain.
    script = tmp_path / "dpkg-query"
    script.write_text(
        "#!/bin/sh\n"
        "printf 'ii \\tpython3-picamera2\\t0.3.31-1\\n'\n"
        "printf 'rc \\tlibcamera0.3\\t0.3.2\\n'\n"
        "echo 'dpkg-query: no packages found matching rpicam-apps*' >&2\n"
        "exit 1\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    assert versions._debian_packages(versions.CAMERA_PACKAGES) == {"python3-picamera2": "0.3.31-1"}


def test_a_failing_dpkg_query_does_not_stop_the_app(monkeypatch):
    import subprocess

    def run(*args, **kwargs):
        raise subprocess.TimeoutExpired("dpkg-query", 10)

    monkeypatch.setattr(versions.shutil, "which", lambda _: "/usr/bin/dpkg-query")
    monkeypatch.setattr(versions.subprocess, "run", run)
    assert versions._debian_packages(versions.CAMERA_PACKAGES) == {}
