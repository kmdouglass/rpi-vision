"""The versions of the software that takes the captures, recorded in each capture's metadata.

The camera stack (libcamera, Picamera2 and the kernel) comes from Raspberry Pi OS, not from this repository, so its
versions can change with any `apt upgrade`. Recording them with every capture tells which stack took it.
"""

from __future__ import annotations

import logging
import platform
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

import numpy as np

from . import __version__

log = logging.getLogger(__name__)

# Raspberry Pi OS packages of the camera stack. The libcamera and libpisp library packages carry their ABI version in
# their names (for example libcamera0.5), hence the patterns.
CAMERA_PACKAGES = ("python3-picamera2", "python3-libcamera", "libcamera0*", "libpisp*", "rpicam-apps*")


@dataclass(frozen=True)
class SoftwareVersions:
    app: str
    python: str
    numpy: str
    kernel: str
    os: str | None
    # Debian package name to version, for the CAMERA_PACKAGES that are installed. Empty off Raspberry Pi OS.
    packages: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("app", "python", "numpy", "kernel"):
            if not getattr(self, name):
                raise ValueError(f"{name} version is empty")
        # Freeze the mapping as well, so the instance cannot change after it is checked.
        object.__setattr__(self, "packages", MappingProxyType(dict(sorted(self.packages.items()))))

    def as_dict(self) -> dict[str, Any]:
        return {
            "app": self.app,
            "python": self.python,
            "numpy": self.numpy,
            "kernel": self.kernel,
            "os": self.os,
            "packages": dict(self.packages),
        }


def collect() -> SoftwareVersions:
    """The versions on this machine. Call it once at startup: it runs `dpkg-query`."""
    return SoftwareVersions(
        app=__version__,
        python=platform.python_version(),
        numpy=np.__version__,
        kernel=platform.release(),
        os=_os_release(),
        packages=_debian_packages(CAMERA_PACKAGES),
    )


def _os_release() -> str | None:
    try:
        return platform.freedesktop_os_release().get("PRETTY_NAME")
    except OSError:
        return None


def _debian_packages(patterns: tuple[str, ...]) -> dict[str, str]:
    """Installed Debian packages that match the patterns, with their versions; empty where there is no dpkg."""
    dpkg_query = shutil.which("dpkg-query")
    if dpkg_query is None:
        return {}
    # check=False: dpkg-query exits with an error when a pattern matches nothing, which is normal (for example on a Pi
    # without rpicam-apps); the packages it did find are still on its output.
    try:
        result = subprocess.run(
            [dpkg_query, "--show", "--showformat=${db:Status-Abbrev}\t${Package}\t${Version}\n", *patterns],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        # The versions are a record, not a requirement: never keep the camera from starting because of them.
        log.warning("could not read the Debian package versions: %s", exc)
        return {}
    packages = {}
    for line in result.stdout.splitlines():
        status, _, rest = line.partition("\t")
        name, _, version = rest.partition("\t")
        if status.startswith("ii") and name and version:  # installed, not just known to dpkg
            packages[name] = version
    return packages
