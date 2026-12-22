# rpi-vision

Raw camera capture for lab optical measurements on a Raspberry Pi. It shows a live, linear preview of the sensor's raw
green pixels on a touch screen, gives manual control of exposure, gain and a region of interest (ROI), and saves raw 12-bit frames with a JSON file of their metadata. Its first use is imaging the back focal plane
of a microscope objective. The design and its reasons are in [docs/design.md](docs/design.md).

Hardware: a Raspberry Pi 5 with the Raspberry Pi High Quality Camera (Sony IMX477) and the official 7" Touch Display
(800x480). Any camera that libcamera supports should work, and a Raspberry Pi 4 too.

## Install on the Raspberry Pi

On Raspberry Pi OS Trixie (Debian 13), with the camera connected and detected (`rpicam-hello --list-cameras`).

The Pi clones over SSH with a read-only deploy key, so that it pulls without a GitHub account. Make the key on the
Pi once, and add its public half under the repository's *Settings → Deploy keys*, with write access off. SSH offers
only keys with default names (such as `id_ed25519`) on its own, so `~/.ssh/config` names this one:

```sh
ssh-keygen -t ed25519 -f ~/.ssh/github_deploy -N "" -C "rpi-vision deploy key"
cat ~/.ssh/github_deploy.pub                  # paste into Settings → Deploy keys
cat >> ~/.ssh/config <<'END'
Host github.com
    IdentityFile ~/.ssh/github_deploy
    IdentitiesOnly yes
END
chmod 600 ~/.ssh/config ~/.ssh/github_deploy
ssh -T git@github.com                         # "Hi kmdouglass/rpi-vision! You've successfully authenticated, ..."
```

A deploy key opens one repository only. If the Pi clones other repositories from GitHub over SSH, give this key its
own host alias instead (`Host github-rpi-vision`, with `HostName github.com`) and clone from
`git@github-rpi-vision:kmdouglass/rpi-vision.git`. The repository is public, so cloning from
`https://github.com/kmdouglass/rpi-vision.git` works without a key too.

Then install the app:

```sh
sudo apt install -y python3-picamera2 python3-pyqt6 python3-pil python3-setuptools python3-wheel
git clone git@github.com:kmdouglass/rpi-vision.git ~/src/rpi-vision
python3 -m venv --system-site-packages ~/.venvs/rpi-vision        # sees the apt packages above
~/.venvs/rpi-vision/bin/pip install --no-deps --no-build-isolation -e ~/src/rpi-vision   # see Dependencies
~/.venvs/rpi-vision/bin/rpi-vision modes                          # lists the sensor modes and limits
```

If `rpicam-hello --list-cameras` says *No cameras available!*, check the ribbon cable with the Pi switched off. The
Pi 5 needs the camera cable with a narrow 22-pin end for the Pi and a wide 15-pin end for the HQ camera, pushed fully
in with the latch closed at both ends. Its contacts must face the way the
[camera documentation](https://www.raspberrypi.com/documentation/accessories/camera.html) shows for the Pi 5: a
cable that is upside down at either end gives exactly this message, and nothing in the kernel log.

The app is developed for Trixie. Bookworm should work too, with `python3-pyqt5` if `python3-pyqt6` is missing, but
it is not tested there.

### Dependencies

On the Pi, every dependency comes from Raspberry Pi OS through apt, and pip installs only the app itself:

- **The camera stack must come from Raspberry Pi.** Picamera2 needs the Raspberry Pi's own build of libcamera, which
  matches its kernel and comes with Raspberry Pi OS. Do not install Picamera2 or PyQt from PyPI on the Pi.
- **The OS release is the pin.** Within one Raspberry Pi OS release, apt packages change only for bug and security
  fixes. pip downloads nothing: `--no-deps` keeps it from resolving dependencies, so a missing one fails at import
  instead of being fetched from PyPI, and `--no-build-isolation` makes it build the app with apt's setuptools. The
  Pi needs no network access after the apt install.
- **A new dependency** comes from apt if Raspberry Pi OS packages it (add it to the `apt install` line above). If it
  does not, install it into the venv from a lock file with hashes (`pip install --require-hashes --no-deps -r ...`),
  and check that its wheel works with apt's numpy. Analysis that the Pi does not need runs on another computer.
- **Each capture records the software that took it:** the JSON's `software` holds the app, Python, numpy, kernel and
  OS versions, and the versions of the camera stack's Debian packages. Before a measurement series that must stay
  comparable, hold the camera packages (`sudo apt-mark hold python3-picamera2 python3-libcamera`) or image the SD
  card.

To start the app at login on the touch screen, copy [`deploy/rpi-vision.desktop`](deploy/rpi-vision.desktop) to
`~/.config/autostart/`, and to `~/.local/share/applications/` for a menu entry. It starts the HTTP API too
(`gui --http`), which answers only on the link to the microscope PC. If the virtual environment is not at
`~/.venvs/rpi-vision`, edit the path in the file. If the display is mounted upside down, rotate it in
*Screen Configuration*.

### Update

Changes reach the Pi through `main`: merge the pull request here, then on the Pi:

```sh
git -C ~/src/rpi-vision pull --ff-only
```

and restart the app. The install is editable, so it picks up the new code; run
`pip install --no-deps --no-build-isolation -e ~/src/rpi-vision` again only when `pyproject.toml` changed. After installing or upgrading Raspberry Pi OS, run `rpi-vision modes` and an
exposure series to check that the raw values are still linear and the black level is right: the tests cannot check
the Picamera2 backend against real hardware.

## Use

```sh
rpi-vision gui                         # full screen on the touch display
rpi-vision gui --http                  # with the HTTP API for the microscope PC
rpi-vision serve                       # the HTTP API alone, without a display
rpi-vision --simulate gui --windowed   # on a computer without a camera
```

Common options go before the command: `--out DIR` (default `~/rpi-vision-captures`), `--label TEXT`,
`--exposure-ms`, `--gain`, and `-v` for detailed logs, including libcamera's. Keyboard: Space captures, Esc quits.

**From SSH.** The GUI needs the Pi's desktop. To start it from an SSH session, with the desktop logged in as the same
user, point it at the desktop's Wayland session; the window opens on the touch screen and the log stays in the SSH
terminal:

```sh
WAYLAND_DISPLAY=wayland-0 QT_QPA_PLATFORM=wayland rpi-vision gui --http
```

**Touch screen.** The preview takes 640x480 on the left, with the actual exposure and gain and the statistics of the
green pixels in the ROI (maximum, mean, black level, headroom in stops before saturation, saturated fraction) at the
top, and a log-scaled histogram at the bottom right (the last bin, red, is saturation). On the right:

- **Exposure, Gain:** − and + step by a third of a stop on the photographic scale (10, 12.5, 16, 20 ms, ...); hold to
  repeat. Exposure and gain are always manual. Exposures can last minutes; a change during an exposure of a second
  or more takes effect at once, abandoning that frame (except during a capture, which keeps its settings).
- **Frames:** how many consecutive frames one capture saves (1, 2, 3, 5, 10, 20, 50, 100; capped at 512 MiB of raw data, so 21 full-resolution frames). A new capture is refused until the last one is saved.
- **ROI** then drag across the preview to set the region that is saved and measured; **Full** clears it. **Zoom** shows
  only the ROI. **Auto** scales the display to the brightest pixel instead of the white level (display only).
- **Menu:** sensor mode (2x2 binned 2028x1520 at up to 40 fps, or full 4056x3040 at 10 fps), which files to save, the
  label, and *Quit app*.
- **Capture:** waits until a frame shows the requested exposure and gain (at most 15 frames), then saves.

**From the microscope PC.** Connect the PC to the Pi with an Ethernet cable, as
[docs/pc-link.md](docs/pc-link.md) describes. With `--http` (or `serve`), programs on the PC control the camera,
take raw frames and download captures through the HTTP API ([docs/http-api.md](docs/http-api.md)), and can lock the
touch screen while they run. Captures can also be copied over SSH, or with a USB drive.

## Files

A capture goes to `<out>/<YYYYMMDD>/<YYYYMMDD>_<HHMMSS>_<ms>[_<label>]` (UTC), as:

| File | Content |
| --- | --- |
| `.npy` | `uint16` array of shape `(frames, height, width)`: the raw Bayer mosaic of the ROI (or the whole frame) in native 12-bit DN, black level **not** subtracted. Offsets are even, so the Bayer order is that of the full frame. |
| `_000.dng`, ... | Optional, one per frame: the whole frame (never cropped), written by Picamera2, for raw converters. |
| `.json` | Camera model, sensor mode and binning, ROI, Bayer order, bit depth, white level, black levels (R, Gr, Gb, B in DN), requested and actual exposure (µs) and analog gain, whether they had settled, the UTC time of each frame, each frame's full libcamera metadata (sensor timestamp, temperature, frame duration, ...), and the versions of the software that took it. |

To get the green channels in Python:

```python
import json, numpy as np

stack = np.load("capture.npy").astype(np.float32)
meta = json.load(open("capture.json"))
black = (meta["black_level_dn"][1] + meta["black_level_dn"][2]) / 2
g = stack[:, 0::2, 1::2] if meta["bayer_order"] in ("RGGB", "BGGR") else stack[:, 0::2, 0::2]
g = g - black  # one of the two green planes; the other is stack[:, 1::2, 0::2] (or [:, 1::2, 1::2])
```

On a Raspberry Pi 5, Picamera2 delivers unpacked raw samples left-aligned in 16 bits; the app shifts them back to
native DN, and converts `SensorBlackLevels` (given on a 16-bit scale) the same way, so files from a Pi 4 and a Pi 5 agree.

## Develop and test

The tests and the simulated camera run on any computer. With Nix, `nix-shell` (or direnv, through
[`.envrc`](.envrc)) provides Python, PyQt6, Pillow, pytest and ruff, and installs the app in editable mode into
`.venv`. Without Nix, use a virtual environment:

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[gui,web,test]'
```

Then:

```sh
ruff format . && ruff check .
python -m pytest                      # the GUI tests are skipped without PyQt
rpi-vision --simulate gui --windowed
```

GitHub Actions runs the same checks on every pull request ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)),
with Python 3.11 and 3.13 and without Nix.

The commit procedure is in [`.claude/skills/commit/SKILL.md`](.claude/skills/commit/SKILL.md), and the conventions for
contributors, human or agent, in [AGENTS.md](AGENTS.md).

## License

[MIT](LICENSE)
