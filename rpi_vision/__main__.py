"""Command line: `rpi-vision gui`, `rpi-vision serve` or `rpi-vision modes`."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from collections.abc import Mapping
from pathlib import Path

from .api import DEFAULT_PORT, ApiServer
from .backend import Backend
from .service import CameraService
from .settings import Settings

DEFAULT_OUT = Path.home() / "rpi-vision-captures"


def make_backend(simulate: bool, camera: int, verbose: bool = False) -> Backend:
    if simulate:
        from .simulated import SimulatedBackend

        return SimulatedBackend()
    try:
        from .picamera import PicameraBackend, quiet_logs
    except ImportError as exc:  # pragma: no cover - depends on the machine
        raise SystemExit(f"Picamera2 is not available ({exc}); install python3-picamera2, or use --simulate") from exc
    if not verbose:
        quiet_logs()
    return PicameraBackend(camera)


NO_DISPLAY = """no display to show the GUI on. Start `rpi-vision gui` from a terminal on the Pi's desktop, or from SSH
with the desktop's Wayland session:

    WAYLAND_DISPLAY=wayland-0 QT_QPA_PLATFORM=wayland rpi-vision gui

`rpi-vision serve` runs the HTTP API without a display."""


def has_display(environ: Mapping[str, str], platform: str | None = None) -> bool:
    """Whether Qt has somewhere to show the GUI. On Linux that takes a Wayland or X11 session, or a platform chosen
    explicitly (such as `offscreen` or `eglfs`); without one, Qt aborts with a message that does not say why."""
    if not (platform or sys.platform).startswith("linux"):
        return True
    return any(environ.get(name) for name in ("WAYLAND_DISPLAY", "DISPLAY", "QT_QPA_PLATFORM"))


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="rpi-vision", description=__doc__)
    parser.add_argument("--simulate", action="store_true", help="use a simulated camera instead of the Pi camera")
    parser.add_argument("--camera", type=int, default=0, help="camera index (default 0)")
    parser.add_argument(
        "--out", type=Path, default=DEFAULT_OUT, help=f"where captures are saved (default {DEFAULT_OUT})"
    )
    parser.add_argument("--label", default="", help="label added to capture file names")
    parser.add_argument("--exposure-ms", type=float, default=10.0, help="initial exposure time in ms (default 10)")
    parser.add_argument("--gain", type=float, default=1.0, help="initial analog gain (default 1)")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    gui = sub.add_parser("gui", help="touch screen GUI")
    gui.add_argument("--windowed", action="store_true", help="800x480 window instead of full screen")
    gui.add_argument("--http", action="store_true", help="also serve the HTTP API on the PC link")
    gui.add_argument("--http-port", type=int, default=DEFAULT_PORT, help=f"HTTP port (default {DEFAULT_PORT})")

    serve = sub.add_parser("serve", help="serve the HTTP API on the PC link, without the GUI")
    serve.add_argument("--http-port", type=int, default=DEFAULT_PORT, help=f"HTTP port (default {DEFAULT_PORT})")

    sub.add_parser("modes", help="list the camera's sensor modes and limits, then exit")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    if args.command == "gui" and not has_display(os.environ):
        raise SystemExit(NO_DISPLAY)
    backend = make_backend(args.simulate, args.camera, args.verbose)

    if args.command == "modes":
        print(f"Camera: {backend.model}")
        for i, mode in enumerate(backend.sensor_modes()):
            print(f"  mode {i}: {mode.label}, crop {mode.crop_limits}, up to {mode.max_fps:.1f} fps")
        print(f"Exposure: {backend.exposure_limits()} µs; analog gain: {backend.gain_limits()}")
        backend.close()
        return 0

    settings = Settings(exposure_us=args.exposure_ms * 1000, gain=args.gain, label=args.label)
    service = CameraService(backend, args.out, settings)
    server = None
    service.start()
    try:
        if args.command == "serve" or args.http:
            server = start_server(service, args.http_port)
        if args.command == "serve":
            wait_for_signal()
            return 0
        from . import gui

        return gui.run(service, fullscreen=not args.windowed, argv=[sys.argv[0]])
    finally:
        if server is not None:
            server.close()
        service.stop()


def start_server(service: CameraService, port: int) -> ApiServer:
    try:
        server = ApiServer(service, "0.0.0.0", port)
    except OSError as exc:
        raise SystemExit(f"cannot serve the HTTP API on port {port}: {exc}") from exc
    server.start()
    logging.getLogger(__name__).info("serving the HTTP API on port %d, on link-local addresses only", server.port)
    return server


def wait_for_signal() -> None:
    """Block until SIGTERM or SIGINT."""
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    while not stop.wait(1.0):
        pass


if __name__ == "__main__":
    sys.exit(main())
