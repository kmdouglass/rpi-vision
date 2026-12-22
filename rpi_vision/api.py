"""The HTTP API: a second front end on the camera service, for programs on the PC at the other end of the link.

The design, and the reasons for it, are in docs/http-api.md. The server uses only the standard library, plus Pillow
for the JPEG previews. It answers only on link-local and loopback addresses, and only to requests addressed to the
Pi's own names or such addresses, since it has no authentication.
"""

from __future__ import annotations

import io
import ipaddress
import json
import logging
import math
import re
import shutil
import socket
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import numpy as np

from . import __version__, preview
from .backend import Frame
from .service import (
    CameraService,
    CaptureResult,
    ControlExpired,
    ControlLocked,
    ControlState,
    Event,
    InvalidSettings,
    ServiceStopped,
    is_settled,
    max_frames,
)
from .settings import Roi, Settings
from .storage import crop, to_jsonable

log = logging.getLogger(__name__)

DEFAULT_PORT = 8080
PREFIX = "/api/v1"
TOKEN_HEADER = "X-Lock-Token"
METADATA_HEADER = "X-Rpi-Vision-Metadata"
MAX_BODY = 64 * 1024
STREAM_FPS = 10.0
STREAM_SIZE = (1014, 760)
KEEPALIVE_S = 15.0
MAX_SNAP_TIMEOUT_S = 3600.0
FILE_TYPES = {".npy": "application/octet-stream", ".json": "application/json", ".dng": "image/x-adobe-dng"}
# The service's events by the names the API gives them.
EVENT_NAMES = {"control": "lock"}
_DATE = re.compile(r"\d{8}")
_FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


# Addresses and names


def is_link_address(text: str) -> bool:
    """Whether `text` is an IPv4 address on the link (link-local) or of this machine (loopback)."""
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    return address.version == 4 and (address.is_link_local or address.is_loopback)


def host_names(hostname: str | None = None) -> frozenset[str]:
    """The names a request may address the Pi by: its host name, with and without `.local`, and `localhost`."""
    name = (hostname if hostname is not None else socket.gethostname()).lower().rstrip(".")
    short = name.split(".")[0]
    return frozenset({"localhost", name, short, short + ".local"})


def host_allowed(host_header: str | None, names: frozenset[str]) -> bool:
    """Whether a `Host` header names this machine: one of `names` or a link address, with or without a port."""
    if not host_header:
        return False
    host = host_header.strip().lower()
    if host.startswith("["):
        return False  # an IPv6 literal; the server answers only on IPv4
    host = host.rsplit(":", 1)[0] if ":" in host else host
    return host.rstrip(".") in names or is_link_address(host)


# JSON


def settings_json(s: Settings) -> dict[str, Any]:
    return {
        "exposure_us": s.exposure_us,
        "gain": s.gain,
        "mode_index": s.mode_index,
        "roi": s.roi.as_list() if s.roi is not None else None,
        "n_frames": s.n_frames,
        "save_npy": s.save_npy,
        "save_dng": s.save_dng,
        "label": s.label,
    }


def _number(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{name} must be a number")
    return float(value)


def _integer(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{name} must be an integer")
    return value


def _boolean(name: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{name} must be true or false")
    return value


def _text(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{name} must be a string")
    return value


def _roi(name: str, value: object) -> Roi | None:
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 4:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"{name} must be [x, y, width, height] or null")
    x, y, width, height = (_integer(name, v) for v in value)
    return Roi(x, y, width, height)


_SETTINGS_FIELDS: dict[str, Callable[[str, object], object]] = {
    "exposure_us": _number,
    "gain": _number,
    "mode_index": _integer,
    "roi": _roi,
    "n_frames": _integer,
    "save_npy": _boolean,
    "save_dng": _boolean,
    "label": _text,
}


def parse_settings(body: Mapping[str, object]) -> dict[str, object]:
    """The changes a PATCH asks for, checked field by field; any unknown field or wrong type is an `ApiError`."""
    unknown = sorted(set(body) - set(_SETTINGS_FIELDS))
    if unknown:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"unknown settings: {', '.join(unknown)}")
    return {name: _SETTINGS_FIELDS[name](name, value) for name, value in body.items()}


def control_json(state: ControlState) -> dict[str, Any]:
    return {"held": state.held, "client": state.client, "expires_in_s": state.expires_in_s}


def file_url(path: Path) -> str:
    return f"{PREFIX}/files/{path.parent.name}/{path.name}"


def capture_json(result: CaptureResult) -> dict[str, Any]:
    return {
        "id": result.id,
        "name": f"{result.base.parent.name}/{result.base.name}",
        "requested_at": result.requested_at.isoformat(),
        "finished_at": result.finished.isoformat(),
        "n_frames": result.n_frames,
        "settled": result.settled,
        "error": result.error,
        "files": [file_url(p) for p in result.files],
    }


def event_json(event: Event) -> Any:
    if event.kind == "settings":
        assert isinstance(event.data, Settings)
        return settings_json(event.data)
    if event.kind == "capture":
        assert isinstance(event.data, CaptureResult)
        return capture_json(event.data)
    if event.kind == "control":
        assert isinstance(event.data, ControlState)
        return control_json(event.data)
    return {"error": event.data}


def frame_metadata(frame: Frame, settings: Settings, mode_index: int, roi: Roi | None, settled: bool) -> dict[str, Any]:
    """What a client needs to interpret a raw frame, for the metadata header."""
    return to_jsonable(
        {
            "sequence": frame.sequence,
            "timestamp": frame.received,
            "mode_index": mode_index,
            "roi": roi.as_list() if roi is not None else None,
            "settled": settled,
            "requested": {"exposure_us": settings.exposure_us, "gain": settings.gain},
            "exposure_us": frame.exposure_us,
            "gain": frame.analogue_gain,
            "bit_depth": frame.bit_depth,
            "white_level": frame.white_level,
            "black_levels": list(frame.black_levels),
            "bayer_order": frame.bayer_order,
            "sensor_temperature_c": frame.metadata.get("SensorTemperature"),
        }
    )


def npy_bytes(raw: np.ndarray) -> bytes:
    buffer = io.BytesIO()
    np.save(buffer, raw, allow_pickle=False)
    return buffer.getvalue()


def jpeg_bytes(frame: Frame, roi: Roi | None) -> bytes:
    """A preview of the frame as JPEG: the same linear green channel the touch screen shows, saturation in red."""
    try:
        from PIL import Image
    except ImportError as exc:
        raise ApiError(HTTPStatus.NOT_IMPLEMENTED, "JPEG previews need Pillow (apt install python3-pil)") from exc
    width, height = STREAM_SIZE
    result = preview.render(frame, roi, preview.View(max_width=width, max_height=height))
    buffer = io.BytesIO()
    Image.fromarray(result.rgb).save(buffer, format="JPEG", quality=85)
    return buffer.getvalue()


# The server


@dataclass(frozen=True)
class _Route:
    method: str
    pattern: re.Pattern[str]
    handler: str
    # Whether a request with the lock's token keeps the lock while it runs. Not for the streams, which stay open for
    # as long as the client likes and would keep the lock from ever expiring.
    holds_lock: bool = True


def _route(method: str, path: str, handler: str, holds_lock: bool = True) -> _Route:
    return _Route(method, re.compile(PREFIX + path), handler, holds_lock)


ROUTES = (
    _route("GET", "/camera", "get_camera"),
    _route("GET", "/state", "get_state"),
    _route("GET", "/settings", "get_settings"),
    _route("PATCH", "/settings", "patch_settings"),
    _route("POST", "/snap", "post_snap"),
    _route("GET", "/frames/latest", "get_latest_frame"),
    _route("GET", "/captures", "get_captures"),
    _route("POST", "/captures", "post_capture"),
    _route("GET", r"/files/([^/]+)/([^/]+)", "get_file"),
    _route("GET", "/stream.mjpg", "get_stream", holds_lock=False),
    _route("GET", "/events", "get_events", holds_lock=False),
    _route("POST", "/lock", "post_lock"),
    _route("DELETE", "/lock", "delete_lock"),
)
CHANGING_METHODS = frozenset({"POST", "PATCH", "DELETE"})


class ApiServer(ThreadingHTTPServer):
    """The HTTP server, one daemon thread per connection. Connections that do not arrive at a link-local or loopback
    address are closed at once."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, service: CameraService, host: str = "0.0.0.0", port: int = DEFAULT_PORT) -> None:
        self.service = service
        self.names = host_names()
        self.stopping = threading.Event()
        self._thread: threading.Thread | None = None
        super().__init__((host, port), Handler)

    def verify_request(self, request: Any, client_address: Any) -> bool:
        local = request.getsockname()[0]
        if is_link_address(local):
            return True
        log.warning("refused a connection from %s to %s, which is not on the link", client_address[0], local)
        return False

    def start(self) -> None:
        """Serve in a thread of its own."""
        self._thread = threading.Thread(
            target=self.serve_forever, kwargs={"poll_interval": 0.1}, name="rpi-vision-http", daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        """Stop serving, end the streams, and close the socket."""
        self.stopping.set()
        if self._thread is not None:
            self.shutdown()
            self._thread.join()
        self.server_close()

    @property
    def port(self) -> int:
        return self.server_address[1]


class Handler(BaseHTTPRequestHandler):
    server: ApiServer
    server_version = f"rpi-vision/{__version__}"
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def log_message(self, format: str, *args: Any) -> None:
        log.debug("%s %s", self.address_string(), format % args)

    @property
    def service(self) -> CameraService:
        return self.server.service

    # Dispatch

    def _dispatch(self, method: str) -> None:
        try:
            # The body is read first, whatever the answer, so that a refused request does not leave it in a kept-alive
            # connection, to be read as the next request.
            data = self._read_data()
            if not host_allowed(self.headers.get("Host"), self.server.names):
                raise ApiError(HTTPStatus.MISDIRECTED_REQUEST, "unknown host name")
            url = urlsplit(self.path)
            route, args = self._find_route(method, url.path)
            body = self._parse_body(method, data)
            self.query = {k: v[-1] for k, v in parse_qs(url.query).items()}
            self.body = body
            token = self.headers.get(TOKEN_HEADER) if route.holds_lock else None
            with self.service.using_control(token):
                getattr(self, route.handler)(*args)
        except ApiError as exc:
            self._send_error(exc.status, exc.message)
        except ControlLocked as exc:
            self._send_error(HTTPStatus.LOCKED, str(exc))
        except (InvalidSettings, ValueError) as exc:
            self._send_error(HTTPStatus.BAD_REQUEST, str(exc))
        except TimeoutError as exc:
            self._send_error(HTTPStatus.GATEWAY_TIMEOUT, str(exc))
        except ServiceStopped as exc:
            self._send_error(HTTPStatus.SERVICE_UNAVAILABLE, str(exc))
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except Exception:
            log.exception("error handling %s %s", method, self.path)
            self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR, "internal error")

    def _find_route(self, method: str, path: str) -> tuple[_Route, tuple[str, ...]]:
        allowed = []
        for route in ROUTES:
            match = route.pattern.fullmatch(path)
            if match:
                if route.method == method:
                    return route, match.groups()
                allowed.append(route.method)
        if allowed:
            raise ApiError(HTTPStatus.METHOD_NOT_ALLOWED, f"use {' or '.join(allowed)}")
        raise ApiError(HTTPStatus.NOT_FOUND, "no such path")

    def _read_data(self) -> bytes:
        """The request's body, which must have a Content-Length. Without one, or with one that is too large, the
        connection is closed after the answer, since the rest of the request cannot be skipped."""
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            raise ApiError(HTTPStatus.LENGTH_REQUIRED, "send the body with a Content-Length")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            self.close_connection = True
            raise ApiError(HTTPStatus.BAD_REQUEST, "bad Content-Length") from exc
        if not 0 <= length <= MAX_BODY:
            self.close_connection = True
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "the body is too large")
        return self.rfile.read(length) if length > 0 else b""

    def _parse_body(self, method: str, data: bytes) -> dict[str, Any]:
        """The JSON body of a request that changes something. Such requests must say they are JSON, even when the
        body is empty, so that a web page cannot send them without the browser's preflight check."""
        if method not in CHANGING_METHODS:
            return {}
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            raise ApiError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "send Content-Type: application/json")
        if not data.strip():
            return {}
        try:
            body = json.loads(data, parse_constant=_reject_constant)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, f"invalid JSON: {exc}") from exc
        if not isinstance(body, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "the body must be a JSON object")
        return body

    # Responses

    def _send_bytes(
        self, status: HTTPStatus, data: bytes, content_type: str, headers: Mapping[str, str] | None = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, status: HTTPStatus, value: Any) -> None:
        self._send_bytes(status, json.dumps(value).encode() + b"\n", "application/json")

    def _send_error(self, status: HTTPStatus, message: str) -> None:
        try:
            self._send_json(status, {"error": message})
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _start_stream(self, content_type: str) -> None:
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()

    def _send_frame(self, frame: Frame, roi: Roi | None, metadata: dict[str, Any]) -> None:
        raw = crop(frame.raw, roi) if roi is not None else frame.raw
        header = json.dumps(metadata, separators=(",", ":"), ensure_ascii=True)
        self._send_bytes(HTTPStatus.OK, npy_bytes(raw), "application/x-npy", {METADATA_HEADER: header})

    # Endpoints

    def get_camera(self) -> None:
        service = self.service
        modes = [
            {
                "index": i,
                "width": mode.size[0],
                "height": mode.size[1],
                "bit_depth": mode.bit_depth,
                "binning": mode.binning,
                "max_fps": mode.max_fps,
                "max_frames": max_frames(mode),
                "exposure_limits_us": list(service.mode_exposure_limits(i)),
            }
            for i, mode in enumerate(service.modes)
        ]
        self._send_json(
            HTTPStatus.OK,
            {
                "model": service.model,
                "modes": modes,
                "exposure_limits_us": list(service.exposure_limits),
                "gain_limits": list(service.gain_limits),
                "supports_dng": service.backend.supports_dng,
                "software": service.software.as_dict(),
            },
        )

    def get_state(self) -> None:
        service = self.service
        frame = service.latest_frame()
        self._send_json(
            HTTPStatus.OK,
            {
                "settings": settings_json(service.settings),
                "busy": service.busy,
                "message": service.message,
                "error": service.error,
                "latest_sequence": frame.sequence if frame is not None else None,
                "lock": control_json(service.control_state()),
            },
        )

    def get_settings(self) -> None:
        self._send_json(HTTPStatus.OK, settings_json(self.service.settings))

    def patch_settings(self) -> None:
        changes = parse_settings(self.body)
        settings = self.service.update(self.headers.get(TOKEN_HEADER), **changes)
        self._send_json(HTTPStatus.OK, settings_json(settings))

    def post_snap(self) -> None:
        timeout = None
        if "timeout" in self.query:
            try:
                timeout = float(self.query["timeout"])
            except ValueError:
                timeout = math.nan
            if not 0 < timeout <= MAX_SNAP_TIMEOUT_S:
                raise ApiError(
                    HTTPStatus.BAD_REQUEST, f"timeout must be a number of seconds up to {MAX_SNAP_TIMEOUT_S}"
                )
        result = self.service.snap(self.headers.get(TOKEN_HEADER), timeout)
        s = result.settings
        metadata = frame_metadata(result.frame, s, s.mode_index, s.roi, result.settled)
        self._send_frame(result.frame, None, metadata)

    def get_latest_frame(self) -> None:
        service = self.service
        frame = service.latest_frame()
        if frame is None:
            raise ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "no frame yet")
        settings = service.settings
        size = frame.raw.shape[::-1]
        mode_index = next((i for i, m in enumerate(service.modes) if m.size == size), settings.mode_index)
        # Right after a change of sensor mode, the latest frame can be of the old mode, which the ROI does not fit.
        roi = settings.roi if mode_index == settings.mode_index else None
        fmt = self.query.get("format", "npy")
        if fmt == "npy":
            self._send_frame(frame, roi, frame_metadata(frame, settings, mode_index, roi, is_settled(frame, settings)))
        elif fmt == "jpeg":
            self._send_bytes(HTTPStatus.OK, jpeg_bytes(frame, roi), "image/jpeg")
        else:
            raise ApiError(HTTPStatus.BAD_REQUEST, "format must be npy or jpeg")

    def get_captures(self) -> None:
        self._send_json(HTTPStatus.OK, [capture_json(r) for r in self.service.captures()])

    def post_capture(self) -> None:
        capture_id = self.service.request_capture(self.headers.get(TOKEN_HEADER))
        if capture_id is None:
            raise ApiError(HTTPStatus.CONFLICT, "a capture is still running or being saved")
        self._send_json(HTTPStatus.ACCEPTED, {"id": capture_id})

    def get_file(self, date: str, name: str) -> None:
        if not _DATE.fullmatch(date) or not _FILE_NAME.fullmatch(name):
            raise ApiError(HTTPStatus.NOT_FOUND, "no such file")
        path = self.service.out_dir / date / name
        try:
            handle = path.open("rb")
        except OSError as exc:
            raise ApiError(HTTPStatus.NOT_FOUND, "no such file") from exc
        with handle:
            size = path.stat().st_size
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", FILE_TYPES.get(path.suffix.lower(), "application/octet-stream"))
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.end_headers()
            shutil.copyfileobj(handle, self.wfile, 1 << 20)

    def get_stream(self) -> None:
        # Fail with 501 before the stream starts if Pillow is missing.
        try:
            import PIL  # noqa: F401
        except ImportError as exc:
            raise ApiError(HTTPStatus.NOT_IMPLEMENTED, "the stream needs Pillow (apt install python3-pil)") from exc
        self._start_stream("multipart/x-mixed-replace; boundary=frame")
        service, last, interval = self.service, -1, 1.0 / STREAM_FPS
        while not self.server.stopping.is_set() and service.running:
            started = time.monotonic()
            frame = service.wait_for_frame(last, timeout=1.0)
            if frame is None:
                continue
            last = frame.sequence
            settings = service.settings
            roi = settings.roi if frame.raw.shape[::-1] == service.modes[settings.mode_index].size else None
            data = jpeg_bytes(frame, roi)
            self.wfile.write(
                b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n%s\r\n" % (len(data), data)
            )
            self.wfile.flush()
            self.server.stopping.wait(max(0.0, interval - (time.monotonic() - started)))

    def get_events(self) -> None:
        latest = self.service.last_event_seq
        try:
            after = int(self.headers.get("Last-Event-ID") or latest)
        except ValueError:
            after = latest
        # An id above the latest is from before the app restarted, when the count began again: send only new events.
        after = min(after, latest)
        self._start_stream("text/event-stream")
        self.wfile.write(b": connected\n\n")
        self.wfile.flush()
        service, last_write = self.service, time.monotonic()
        while not self.server.stopping.is_set() and service.running:
            # Wake every second to notice when the server stops.
            events = service.events_after(after, timeout=1.0)
            if not events:
                if time.monotonic() - last_write >= KEEPALIVE_S:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_write = time.monotonic()
                continue
            for event in events:
                data = json.dumps(event_json(event), separators=(",", ":"))
                name = EVENT_NAMES.get(event.kind, event.kind)
                self.wfile.write(f"id: {event.seq}\nevent: {name}\ndata: {data}\n\n".encode())
                after = event.seq
            self.wfile.flush()
            last_write = time.monotonic()

    def post_lock(self) -> None:
        client = self.body.get("client", "")
        if not isinstance(client, str):
            raise ApiError(HTTPStatus.BAD_REQUEST, "client must be a string")
        try:
            token, state = self.service.acquire_control(client, self.headers.get(TOKEN_HEADER))
        except (ControlLocked, ControlExpired) as exc:
            raise ApiError(HTTPStatus.CONFLICT, str(exc)) from exc
        self._send_json(HTTPStatus.OK, {"token": token, **control_json(state)})

    def delete_lock(self) -> None:
        self.service.release_control(self.headers.get(TOKEN_HEADER))
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Content-Length", "0")
        self.end_headers()


def _reject_constant(name: str) -> None:
    raise ValueError(f"{name} is not allowed")
