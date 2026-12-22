# The development shell: Python with everything the app and its tests need, including PyQt6 and Pillow, so that the GUI
# and HTTP API tests run too. The Raspberry Pi does not use it: there the app runs on Raspberry Pi OS's own Python
# packages (see README.md).
let

  # nixpkgs-unstable. To update the pin, replace the commit and set sha256 to the output of
  # `nix-prefetch-url --unpack <url>`. Then set ruff's version in pyproject.toml to this shell's `ruff --version`.
  nixpkgs = fetchTarball {
    url = "https://github.com/NixOS/nixpkgs/archive/619c39f6eac5d1ed6b8f073a9414baf7034b2356.tar.gz";
    sha256 = "1m4bsj927vplp8rd4fgb789cf897frgvcnp8q8w51bsycvjqzbd1";
  };

  pkgs = import nixpkgs { config = { }; overlays = [ ]; };

  python = pkgs.python3.withPackages (ps: with ps; [
    numpy
    pillow
    pip
    pyqt6
    pytest
    setuptools
  ]);
in

pkgs.mkShellNoCC {
  name = "rpi-vision";

  packages = [
    python
    pkgs.ruff
  ];

  # The app is installed in editable mode into a virtual environment that sees the shell's Python packages, so the
  # `rpi-vision` command is on the PATH. The environment lives in the repository (git-ignored) and is recreated when the
  # shell's Python changes, its interpreter link no longer resolves, or the last install failed (the marker is written
  # only after a successful one).
  shellHook = ''
    root="${toString ./.}"
    venv="$root/.venv"
    if [ "$(cat "$venv/.nix-python" 2>/dev/null)" != "${python}" ] || [ ! -e "$venv/bin/python" ]; then
      ${python}/bin/python -m venv --clear --system-site-packages "$venv" \
        && "$venv/bin/python" -m pip install --quiet --disable-pip-version-check --no-deps --no-build-isolation \
          --editable "$root" \
        && echo "${python}" > "$venv/.nix-python"
    fi
    export VIRTUAL_ENV="$venv"
    export PATH="$venv/bin:$PATH"
  '';
}
