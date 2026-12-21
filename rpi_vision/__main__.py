"""Command line: `rpi-vision gui`, `rpi-vision web` or `rpi-vision modes`."""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from pathlib import Path

from .backend import Backend
from .service import CameraService
from .settings import Settings

DEFAULT_OUT = Path.home() / "rpi-vision-captures"


def make_backend(simulate: bool, camera: int) -> Backend:
    if simulate:
        from .simulated import SimulatedBackend

        return SimulatedBackend()
    try:
        from .picamera import PicameraBackend
    except ImportError as exc:  # pragma: no cover - depends on the machine
        raise SystemExit(f"Picamera2 is not available ({exc}); install python3-picamera2, or use --simulate") from exc
    return PicameraBackend(camera)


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

    gui = sub.add_parser("gui", help="touch screen GUI (optionally with the web server)")
    gui.add_argument("--windowed", action="store_true", help="800x480 window instead of full screen")
    gui.add_argument("--web", metavar="[HOST:]PORT", help="also serve the web interface, for example --web 8080")

    web = sub.add_parser("web", help="web server only, without a display")
    web.add_argument("--host", default="0.0.0.0", help="address to bind (default all interfaces)")
    web.add_argument("--port", type=int, default=8080)

    sub.add_parser("modes", help="list the camera's sensor modes and limits, then exit")
    return parser.parse_args(argv)


def split_host_port(text: str) -> tuple[str, int]:
    host, _, port = text.rpartition(":")
    return host or "0.0.0.0", int(port)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s %(name)s: %(message)s"
    )
    backend = make_backend(args.simulate, args.camera)

    if args.command == "modes":
        print(f"Camera: {backend.model}")
        for i, mode in enumerate(backend.sensor_modes()):
            print(f"  mode {i}: {mode.label}, crop {mode.crop_limits}, up to {mode.max_fps:.1f} fps")
        print(f"Exposure: {backend.exposure_limits()} µs; analog gain: {backend.gain_limits()}")
        backend.close()
        return 0

    settings = Settings(exposure_us=args.exposure_ms * 1000, gain=args.gain, label=args.label)
    service = CameraService(backend, args.out, settings)
    service.start()
    server = None
    try:
        if args.command == "web":
            from .web import serve

            server = serve(service, args.host, args.port)
            print(f"Serving on {server.url} (Ctrl+C to stop); saving to {args.out}")
            stop = threading.Event()
            signal.signal(signal.SIGTERM, lambda *_: stop.set())
            try:
                stop.wait()
            except KeyboardInterrupt:
                pass
            return 0

        from . import gui

        web_url = None
        if args.web:
            from .web import serve

            server = serve(service, *split_host_port(args.web))
            web_url = server.url
        return gui.run(service, fullscreen=not args.windowed, web_url=web_url, argv=[sys.argv[0]])
    finally:
        if server is not None:
            server.stop()
        service.stop()


if __name__ == "__main__":
    sys.exit(main())
