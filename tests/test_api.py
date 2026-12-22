import http.client
import io
import json
from types import SimpleNamespace

import numpy as np
import pytest
from conftest import wait_idle

from rpi_vision.api import ApiServer, host_allowed, host_names, is_link_address, parse_settings
from rpi_vision.service import CameraService, ControlLocked
from rpi_vision.simulated import SimulatedBackend


@pytest.fixture
def server(service):
    srv = ApiServer(service, "127.0.0.1", 0)
    srv.start()
    yield srv
    srv.close()


def request(server, method, path, body=None, headers=None, content_type="application/json"):
    """Send a request; return (status, headers, body bytes)."""
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
    all_headers = dict(headers or {})
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
    if method in ("POST", "PATCH", "DELETE") and content_type is not None:
        all_headers.setdefault("Content-Type", content_type)
    try:
        conn.request(method, "/api/v1" + path, body=data, headers=all_headers)
        response = conn.getresponse()
        return response.status, response.headers, response.read()
    finally:
        conn.close()


def get_json(server, path, **kwargs):
    status, _, data = request(server, "GET", path, **kwargs)
    assert status == 200, data
    return json.loads(data)


# Addresses and host names


def test_only_link_and_loopback_addresses_count():
    assert is_link_address("169.254.200.6")
    assert is_link_address("127.0.0.1")
    assert not is_link_address("192.168.137.12")
    assert not is_link_address("10.0.0.1")
    assert not is_link_address("fe80::1")
    assert not is_link_address("::1")
    assert not is_link_address("rpi-imager-0.local")


def test_host_header_check():
    names = host_names("rpi-imager-0")
    assert host_allowed("rpi-imager-0.local:8080", names)
    assert host_allowed("RPI-imager-0.local", names)
    assert host_allowed("rpi-imager-0", names)
    assert host_allowed("localhost:8080", names)
    assert host_allowed("169.254.200.6:8080", names)
    assert host_allowed("127.0.0.1", names)
    assert not host_allowed("attacker.example:8080", names)
    assert not host_allowed("rpi-imager-0.local.attacker.example", names)
    assert not host_allowed("192.168.137.12", names)
    assert not host_allowed("[fe80::1]:8080", names)
    assert not host_allowed("", names)
    assert not host_allowed(None, names)


def test_connections_off_the_link_are_closed(server):
    def fake(address):
        return SimpleNamespace(getsockname=lambda: (address, server.port))

    assert server.verify_request(fake("169.254.200.6"), ("169.254.149.108", 50000))
    assert server.verify_request(fake("127.0.0.1"), ("127.0.0.1", 50000))
    assert not server.verify_request(fake("192.168.137.12"), ("192.168.137.1", 50000))


def test_unknown_host_names_are_refused(server):
    status, _, data = request(server, "GET", "/state", headers={"Host": "attacker.example:8080"})
    assert status == 421
    assert json.loads(data)["error"] == "unknown host name"
    status, _, _ = request(server, "GET", "/state", headers={"Host": f"localhost:{server.port}"})
    assert status == 200


# Reading state


def test_camera(server):
    camera = get_json(server, "/camera")
    assert camera["model"] == "simulated-imx477"
    assert [(m["width"], m["height"]) for m in camera["modes"]] == [(2028, 1520), (4056, 3040)]
    assert camera["modes"][1]["max_frames"] == 21
    assert camera["exposure_limits_us"] == [31.0, 10_000_000.0]
    assert camera["supports_dng"] is False
    assert camera["software"]["app"]


def test_state(server):
    state = get_json(server, "/state")
    assert state["settings"]["exposure_us"] == 10_000.0
    assert state["busy"] is False
    assert state["latest_sequence"] >= 1
    assert state["lock"] == {"held": False, "client": None, "expires_in_s": None}


def test_unknown_paths_and_methods(server):
    assert request(server, "GET", "/nothing")[0] == 404
    status, _, data = request(server, "DELETE", "/settings")
    assert status == 405 and "PATCH" in json.loads(data)["error"]


# Settings


def test_patch_settings_clamps_and_reports(server, service):
    s = json.loads(request(server, "PATCH", "/settings", {"exposure_us": 1, "gain": 2.5, "label": "bfp"})[2])
    assert s["exposure_us"] == 31.0 and s["gain"] == 2.5 and s["label"] == "bfp"
    assert service.settings.exposure_us == 31.0
    assert get_json(server, "/settings") == s


@pytest.mark.parametrize(
    "body",
    [
        {"exposure": 1000},
        {"exposure_us": "fast"},
        {"exposure_us": True},
        {"n_frames": 2.5},
        {"roi": [0, 0, 100]},
        {"roi": [0, 0, 100, 100.5]},
        {"save_npy": 1},
        [1, 2],
    ],
)
def test_invalid_settings_change_nothing(server, service, body):
    before = service.settings
    status, _, data = request(server, "PATCH", "/settings", body)
    assert status == 400, data
    assert service.settings == before


def test_non_finite_numbers_are_refused(server):
    status, _, _ = request(server, "PATCH", "/settings", b'{"exposure_us": NaN}')
    assert status == 400


def test_parse_settings():
    assert parse_settings({"exposure_us": 1000, "roi": None}) == {"exposure_us": 1000.0, "roi": None}


def test_an_roi_with_a_new_mode_is_in_its_pixels(server):
    request(server, "PATCH", "/settings", {"roi": [100, 200, 300, 400]})
    s = json.loads(request(server, "PATCH", "/settings", {"mode_index": 1, "roi": [100, 200, 300, 400]})[2])
    assert s["roi"] == [100, 200, 300, 400]
    # Without an ROI, a change of mode rescales the current one, as on the touch screen.
    s = json.loads(request(server, "PATCH", "/settings", {"mode_index": 0})[2])
    assert s["roi"] == [50, 100, 150, 200]


def test_a_tiny_roi_is_refused(server, service):
    status, _, data = request(server, "PATCH", "/settings", {"roi": [100, 100, 10, 10]})
    assert status == 400 and "16 pixels" in json.loads(data)["error"]
    assert service.settings.roi is None


# Changes must be JSON


@pytest.mark.parametrize("content_type", [None, "application/x-www-form-urlencoded", "text/plain"])
def test_changes_need_a_json_content_type(server, service, content_type):
    status, _, _ = request(server, "POST", "/captures", content_type=content_type)
    assert status == 415
    status, _, _ = request(server, "PATCH", "/settings", b"exposure_us=5", content_type=content_type)
    assert status == 415
    assert service.captures() == [] and not service.busy
    assert service.settings.exposure_us == 10_000.0


# Frames


def load_frame(data, headers):
    return np.load(io.BytesIO(data)), json.loads(headers["X-Rpi-Vision-Metadata"])


def test_snap_returns_a_settled_raw_frame_with_metadata(server):
    request(server, "PATCH", "/settings", {"exposure_us": 5_000, "gain": 2.0, "roi": [500, 300, 200, 100]})
    status, headers, data = request(server, "POST", "/snap")
    assert status == 200 and headers["Content-Type"] == "application/x-npy"
    frame, meta = load_frame(data, headers)
    assert frame.shape == (100, 200) and frame.dtype == np.uint16
    assert meta["settled"] is True
    assert meta["requested"] == {"exposure_us": 5000.0, "gain": 2.0}
    assert meta["exposure_us"] == 5000.0 and meta["gain"] == 2.0
    assert meta["roi"] == [500, 300, 200, 100] and meta["mode_index"] == 0
    assert meta["black_levels"] == [256.0] * 4 and meta["bit_depth"] == 12 and meta["white_level"] == 4095
    assert meta["bayer_order"] == "RGGB"


def test_snap_waits_for_a_frame_of_the_new_mode(server):
    request(server, "PATCH", "/settings", {"mode_index": 1})
    status, headers, data = request(server, "POST", "/snap")
    frame, meta = load_frame(data, headers)
    assert status == 200 and frame.shape == (3040, 4056) and meta["mode_index"] == 1


def test_snap_timeout_must_be_sensible(server):
    for value in ("0", "-1", "soon", "1e9", "nan"):
        assert request(server, "POST", f"/snap?timeout={value}")[0] == 400


def test_latest_frame(server):
    status, headers, data = request(server, "GET", "/frames/latest")
    frame, meta = load_frame(data, headers)
    assert status == 200 and frame.shape == (1520, 2028) and "settled" in meta
    assert request(server, "GET", "/frames/latest?format=png")[0] == 400


def test_latest_frame_as_jpeg(server):
    pytest.importorskip("PIL")
    status, headers, data = request(server, "GET", "/frames/latest?format=jpeg")
    assert status == 200 and headers["Content-Type"] == "image/jpeg" and data.startswith(b"\xff\xd8")


def test_mjpeg_stream(server):
    pytest.importorskip("PIL")
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    conn.request("GET", "/api/v1/stream.mjpg")
    response = conn.getresponse()
    assert response.status == 200
    assert response.headers["Content-Type"].startswith("multipart/x-mixed-replace")
    assert response.readline() == b"--frame\r\n"
    assert response.readline() == b"Content-Type: image/jpeg\r\n"
    length = int(response.readline().split(b":")[1])
    response.readline()
    assert response.read(length).startswith(b"\xff\xd8")
    conn.close()


# Captures and files


def test_capture_and_download(server, service):
    request(server, "PATCH", "/settings", {"n_frames": 5, "roi": [500, 300, 200, 100], "label": "api"})
    status, _, data = request(server, "POST", "/captures")
    assert status == 202
    capture_id = json.loads(data)["id"]
    assert request(server, "POST", "/captures")[0] == 409
    wait_idle(service)
    (entry,) = get_json(server, "/captures")
    assert entry["id"] == capture_id and entry["error"] is None and entry["settled"] is True
    assert entry["name"].endswith("_api") and entry["n_frames"] == 5
    npy_url = next(u for u in entry["files"] if u.endswith(".npy"))
    status, headers, data = request(server, "GET", npy_url.removeprefix("/api/v1"))
    assert status == 200 and int(headers["Content-Length"]) == len(data)
    assert np.load(io.BytesIO(data)).shape == (5, 100, 200)
    json_url = next(u for u in entry["files"] if u.endswith(".json"))
    assert json.loads(request(server, "GET", json_url.removeprefix("/api/v1"))[2])["label"] == "api"


@pytest.mark.parametrize(
    "path",
    ["/files/20261222/missing.npy", "/files/..%2F..%2Fetc/passwd", "/files/2026/x.npy", "/files/20261222/.hidden"],
)
def test_files_outside_the_capture_folders_are_not_served(server, service, path):
    (service.out_dir / "20261222").mkdir(parents=True)
    (service.out_dir / "20261222" / ".hidden").write_text("secret")
    assert request(server, "GET", path)[0] == 404


# Control


def test_the_lock(server, service):
    status, _, data = request(server, "POST", "/lock", {"client": "microscope-pc"})
    assert status == 200
    lock = json.loads(data)
    token = lock["token"]
    assert lock["held"] and lock["client"] == "microscope-pc" and 0 < lock["expires_in_s"] <= 30
    assert get_json(server, "/state")["lock"]["client"] == "microscope-pc"

    # Without the token, changes are refused, from the API and from the touch screen.
    assert request(server, "PATCH", "/settings", {"gain": 2.0})[0] == 423
    assert request(server, "POST", "/snap")[0] == 423
    assert request(server, "POST", "/captures")[0] == 423
    with pytest.raises(ControlLocked):
        service.update(gain=3.0)
    assert service.settings.gain == 1.0
    # Reading needs no token.
    assert request(server, "GET", "/frames/latest")[0] == 200

    auth = {"X-Lock-Token": token}
    assert request(server, "PATCH", "/settings", {"gain": 2.0}, headers=auth)[0] == 200
    assert request(server, "POST", "/snap", headers=auth)[0] == 200
    # Another client cannot take it, or release it.
    assert request(server, "POST", "/lock", {"client": "other"})[0] == 409
    assert request(server, "DELETE", "/lock", headers={"X-Lock-Token": "wrong"})[0] == 423
    # The holder renews it, and releases it.
    status, _, data = request(server, "POST", "/lock", {}, headers=auth)
    assert status == 200 and json.loads(data)["token"] == token
    assert request(server, "DELETE", "/lock", headers=auth)[0] == 204
    assert request(server, "PATCH", "/settings", {"gain": 1.5})[0] == 200
    assert request(server, "DELETE", "/lock")[0] == 204  # releasing a free lock is harmless


def test_a_client_name_is_required(server):
    assert request(server, "POST", "/lock", {})[0] == 400
    assert request(server, "POST", "/lock", {"client": "x" * 65})[0] == 400
    assert request(server, "POST", "/lock", {"client": 5})[0] == 400


# Events


def read_event(response):
    """The next event of a Server-Sent Events stream, as (kind, data)."""
    kind, data = None, None
    while True:
        line = response.readline().decode().rstrip("\n")
        if line.startswith("event: "):
            kind = line.removeprefix("event: ")
        elif line.startswith("data: "):
            data = json.loads(line.removeprefix("data: "))
        elif line == "" and kind is not None:
            return kind, data


def test_events(server, service):
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    conn.request("GET", "/api/v1/events")
    response = conn.getresponse()
    assert response.status == 200 and response.headers["Content-Type"] == "text/event-stream"
    assert response.readline() == b": connected\n"

    service.update(exposure_us=20_000)  # as from the touch screen
    kind, data = read_event(response)
    assert kind == "settings" and data["exposure_us"] == 20_000.0

    status, _, body = request(server, "POST", "/lock", {"client": "pc"})
    assert status == 200
    kind, data = read_event(response)
    assert (
        kind == "lock" and data["held"] and data["client"] == "pc" and data["expires_in_s"] == pytest.approx(30, abs=1)
    )
    request(server, "DELETE", "/lock", headers={"X-Lock-Token": json.loads(body)["token"]})
    assert read_event(response)[1]["held"] is False

    capture_id = json.loads(request(server, "POST", "/captures")[2])["id"]
    kind, data = read_event(response)
    assert kind == "capture" and data["id"] == capture_id
    conn.close()


def test_streams_end_when_the_server_closes(service):
    srv = ApiServer(service, "127.0.0.1", 0)
    srv.start()
    conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
    conn.request("GET", "/api/v1/events")
    response = conn.getresponse()
    response.readline()
    srv.close()
    try:
        assert response.read() == b"\n"  # the rest of ": connected\n\n", then the end of the stream
    except (TimeoutError, ConnectionError):
        pytest.fail("the stream did not end")
    conn.close()


def test_a_refused_request_does_not_spoil_a_kept_alive_connection(server):
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    body = json.dumps({"gain": 2.0})
    conn.request("PATCH", "/api/v1/nothing", body=body, headers={"Content-Type": "application/json"})
    response = conn.getresponse()
    assert response.status == 404
    response.read()
    conn.request("GET", "/api/v1/settings")
    response = conn.getresponse()
    assert response.status == 200 and json.loads(response.read())["gain"] == 1.0
    conn.close()


def test_renewing_an_expired_lock_says_so(server, service):
    token = json.loads(request(server, "POST", "/lock", {"client": "pc"})[2])["token"]
    auth = {"X-Lock-Token": token}
    assert json.loads(request(server, "POST", "/lock", {}, headers=auth)[2])["client"] == "pc"
    service.release_control(token)  # as if it expired
    status, _, data = request(server, "POST", "/lock", {}, headers=auth)
    assert status == 409 and "expired" in json.loads(data)["error"]
    assert request(server, "POST", "/lock", {"client": "pc"})[0] == 200


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_open_streams_do_not_keep_the_lock(tmp_path):
    clock = FakeClock()
    svc = CameraService(SimulatedBackend(seed=0, frame_rate_limit=False), tmp_path, clock=clock)
    svc.start()
    srv = ApiServer(svc, "127.0.0.1", 0)
    srv.start()
    try:
        token, _ = svc.acquire_control("pc")
        conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=10)
        conn.request("GET", "/api/v1/events", headers={"X-Lock-Token": token})
        response = conn.getresponse()
        assert response.readline() == b": connected\n"
        clock.now += 31
        assert not svc.control_state().held
        conn.close()
    finally:
        srv.close()
        svc.stop()


def test_an_event_id_from_before_a_restart_is_ignored(server, service):
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    conn.request("GET", "/api/v1/events", headers={"Last-Event-ID": "500"})
    response = conn.getresponse()
    assert response.readline() == b": connected\n"
    service.update(gain=3.0)
    kind, data = read_event(response)
    assert kind == "settings" and data["gain"] == 3.0
    conn.close()
