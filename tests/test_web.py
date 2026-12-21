import json
import urllib.error
import urllib.request

import pytest
from conftest import wait_idle

pytest.importorskip("PIL")

from rpi_vision.web import parse_settings, serve


@pytest.fixture
def server(service):
    srv = serve(service, "127.0.0.1", 0)
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.stop()


def request(url, body=None, headers=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    with urllib.request.urlopen(req, timeout=10) as response:
        return response.status, response.headers, response.read()


def test_parse_settings():
    assert parse_settings({"roi": [1, 2.5, 30, 40], "gain": 2}) == {
        "roi": parse_settings({"roi": [1, 2, 30, 40]})["roi"],
        "gain": 2.0,
    }
    for bad in (
        {"gain": "2"},
        {"save_npy": 1},
        {"roi": [1, 2]},
        {"nope": 1},
        {"n_frames": True},
        {"gain": float("inf")},
    ):
        with pytest.raises(ValueError):
            parse_settings(bad)


def test_page_state_preview(server):
    status, headers, body = request(server + "/")
    assert status == 200 and b"rpi-vision" in body
    state = json.loads(request(server + "/api/state")[2])
    assert state["model"] == "simulated-imx477" and state["stats"]["white_dn"] == 4095
    status, headers, body = request(server + "/preview.jpg?w=200&h=150")
    assert headers["Content-Type"] == "image/jpeg" and body[:2] == b"\xff\xd8"


def test_settings_capture_and_download(server, service):
    _, _, body = request(server + "/api/settings", {"exposure_us": 2000, "roi": [100, 100, 64, 64], "label": "web"})
    assert json.loads(body)["settings"]["roi"] == [100, 100, 64, 64]
    with pytest.raises(urllib.error.HTTPError) as err:
        request(server + "/api/settings", {"gain": "high"})
    assert err.value.code == 400
    request(server + "/api/capture", {})
    wait_idle(service)
    state = json.loads(request(server + "/api/state")[2])
    files = state["captures"][0]["files"]
    npy = next(f for f in files if f["name"].endswith(".npy"))
    status, headers, body = request(server + npy["url"])
    assert status == 200 and body.startswith(b"\x93NUMPY")
    assert "attachment" in headers["Content-Disposition"]


def test_only_capture_files_are_served(server):
    for path in ("/files/x/y", "/files/..%2F..%2Fetc/passwd", "/files/a/b/c", "/nope"):
        with pytest.raises(urllib.error.HTTPError) as err:
            request(server + path)
        assert err.value.code == 404


def test_stream_sends_jpeg_parts(server):
    with urllib.request.urlopen(server + "/stream.mjpg?w=100&h=80", timeout=10) as response:
        assert response.headers["Content-Type"].startswith("multipart/x-mixed-replace")
        chunk = response.read(4096)
    assert chunk.startswith(b"--frame\r\nContent-Type: image/jpeg")


def test_cross_origin_posts_are_refused(server, service):
    host = server.removeprefix("http://")
    for headers in ({"Content-Type": "text/plain"}, {"Origin": "http://evil.example"}):
        with pytest.raises(urllib.error.HTTPError) as err:
            request(server + "/api/settings", {"gain": 4.0}, headers)
        assert err.value.code == 403
    assert service.settings.gain == 1.0
    request(server + "/api/settings", {"gain": 4.0}, {"Origin": f"http://{host}"})
    assert service.settings.gain == 4.0


def test_negative_content_length_is_refused(server):
    import http.client

    host, port = server.removeprefix("http://").split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=5)
    conn.putrequest("POST", "/api/settings")
    conn.putheader("Content-Type", "application/json")
    conn.putheader("Content-Length", "-1")
    conn.endheaders()
    assert conn.getresponse().status == 400
    conn.close()
