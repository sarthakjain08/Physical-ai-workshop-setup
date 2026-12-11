#!/usr/bin/env python3
"""
One-step setup for Google Antigravity (standalone desktop app) with:

  1. the Antigravity desktop app itself (official download from Google),
  2. the "antigravity-add-model" add-on (custom models / providers in Settings),
  3. the Google DeepMind "Robotics" plugin, plus its MuJoCo skills,
  4. the tools those need at runtime: Node.js 22 and uv.

Repository: https://github.com/sarthakjain08/Physical-ai-workshop-setup (see README.md)

Usage (any OS, Python 3.8+), or use install.sh / install.bat which find Python for you:

    python3 setup.py            # Linux / macOS
    py setup.py                 # Windows

Useful options:

    --yes             do not ask before closing Antigravity
    --latest-app      install Google's newest Antigravity instead of the tested version
    --reinstall-app   download and install the app even if it is already installed
    --app-dir PATH    (Linux) use / install the app in this folder
    --skip-app / --skip-addon / --skip-robotics / --skip-uv
    --no-launch       do not start Antigravity at the end
    --restore-addon   remove the add-on again (restores the original app files)

On Linux, anything that needs admin rights (missing system packages, udev rules for
cameras / robot arms, the app's sandbox helper) is collected into one small script that
setup runs with sudo, which asks for your password once. If no password is given, the
command is shown at the end to run yourself. On macOS copying the app into /Applications
may need admin rights (it falls back to ~/Applications). Everything the script downloads comes from the
official sources: antigravity.google / storage.googleapis.com, nodejs.org,
astral.sh (uv) and github.com.
"""

import argparse
import hashlib
import io
import json
import os
import platform
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

# --------------------------------------------------------------------------------------
# Pinned, tested versions. Override with --latest-app / --addon-ref if you need newer ones.
# --------------------------------------------------------------------------------------
APP_VERSION = "2.39.0"
APP_BUILD = "2.39.0-6460267027103744"
APP_BASE = "https://storage.googleapis.com/antigravity-public/antigravity-hub"
APP_FILES = {
    ("linux", "x64"): "linux-x64/Antigravity.tar.gz",
    ("linux", "arm64"): "linux-arm/Antigravity.tar.gz",
    ("darwin", "x64"): "darwin-x64/Antigravity.dmg",
    ("darwin", "arm64"): "darwin-arm/Antigravity.dmg",
    ("windows", "x64"): "windows-x64/Antigravity-x64.exe",
    ("windows", "arm64"): "windows-arm/Antigravity-arm64.exe",
}
APP_DOCS = "https://antigravity.google/docs/getting-started.md"

ADDON_REPO = "vahapogut/antigravity-add-model"
ADDON_REF = "c59435e8f7c72eb7c2672f12f773005bdc514b96"  # tested with app 2.39.0

ROBOTICS_REPO = "google-deepmind/robotics-antigravity-plugin"
ROBOTICS_REF = "main"
SETUP_REPO_RAW = "https://raw.githubusercontent.com/sarthakjain08/Physical-ai-workshop-setup/main"
MUJOCO_REPO = "google-deepmind/mujoco"
MUJOCO_SKILLS = ["accelerated", "gui", "parity", "python", "rendering", "spec_editing", "studio", "deformables"]

NODE_MAJOR = 22
NODE_MIN = (22, 13, 0)
NODE_DIST = f"https://nodejs.org/dist/latest-v{NODE_MAJOR}.x/"

USER_AGENT = "antigravity-setup-script"

# macOS: apps in /Applications are signed and protected ("App Management"), so the add-on is
# applied to a separate copy that is re-signed locally. The official app is never modified.
MAC_CLONE_NAME = "Antigravity (add-model).app"
MAC_CLONE_BUNDLE_SUFFIX = ".addmodel"

# --------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------
IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")
HOME = Path.home()


def say(msg=""):
    print(msg, flush=True)


def step(msg):
    say(f"\n==> {msg}")


def ok(msg):
    say(f"    [OK] {msg}")


def warn(msg):
    say(f"    [WARN] {msg}")


PROBLEMS = []


def problem(msg):
    """A part of the setup that did not complete; listed again in the final summary."""
    PROBLEMS.append(msg)
    say(f"    [PROBLEM] {msg}")


class SetupError(Exception):
    pass


class IncompleteDownload(OSError):
    pass


def os_arch():
    system = "windows" if IS_WIN else "darwin" if IS_MAC else "linux" if IS_LINUX else None
    if system is None:
        raise SetupError(f"Unsupported operating system: {sys.platform}")
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64", "x64"):
        arch = "x64"
    elif machine in ("arm64", "aarch64", "armv8l"):
        arch = "arm64"
    else:
        raise SetupError(f"Unsupported CPU architecture: {machine} (need x64 or arm64)")
    return system, arch


def tools_dir():
    if IS_WIN:
        base = Path(os.environ.get("LOCALAPPDATA", HOME / "AppData" / "Local"))
    elif IS_MAC:
        base = HOME / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", HOME / ".local" / "share"))
    d = base / "antigravity-setup"
    d.mkdir(parents=True, exist_ok=True)
    return d


def retrying(fn, attempts=4):
    """Call fn(), retrying transient network errors with a short backoff."""
    for i in range(attempts):
        try:
            return fn()
        except (OSError, urllib.error.URLError, subprocess.CalledProcessError) as e:  # network hiccups
            if isinstance(e, urllib.error.HTTPError) and e.code < 500 and e.code != 429:
                raise
            if i == attempts - 1:
                raise
            time.sleep(2 * (i + 1))


_USE_CURL = False  # set when Python cannot verify HTTPS certificates (e.g. python.org Python on macOS)


def _is_cert_error(e):
    reason = getattr(e, "reason", e)
    return isinstance(reason, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(e)


def _curl(url, dest=None):
    """Download with the system curl (uses the OS certificate store)."""
    cmd = ["curl", "-fsSL", "--retry", "3", "-A", USER_AGENT, url]
    if dest:
        subprocess.run(cmd + ["-o", str(dest)], check=True)
        return None
    return subprocess.run(cmd, check=True, capture_output=True).stdout


def _urlopen(url, timeout):
    global _USE_CURL
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.URLError as e:
        if _is_cert_error(e) and shutil.which("curl"):
            warn("Python cannot verify HTTPS certificates here; downloading with curl instead.")
            _USE_CURL = True
            return None
        raise


def fetch(url, timeout=60):
    def once():
        if _USE_CURL:
            return _curl(url)
        r = _urlopen(url, timeout)
        if r is None:
            return _curl(url)
        with r:
            return r.read()
    return retrying(once)


def download(url, dest, expected_size=None, sha256=None):
    """Download with retries; verify size / sha256 when given."""
    return retrying(lambda: _download_once(url, dest, expected_size, sha256))


def _download_once(url, dest, expected_size=None, sha256=None):
    """Stream a URL to dest with a progress line; verify size / sha256 when given."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    total = 0
    r = None if _USE_CURL else _urlopen(url, 120)
    if r is None:  # curl fallback
        say(f"    downloading {dest.name} ...")
        _curl(url, tmp)
    else:
        with r, open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            last = 0.0
            while True:
                chunk = r.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                now = time.time()
                if total and now - last > 0.5 and sys.stdout.isatty():
                    last = now
                    print(f"\r    downloading {dest.name}: {done * 100 // total:3d}% "
                          f"({done // 1048576} / {total // 1048576} MB)", end="", flush=True)
    size = tmp.stat().st_size
    print(f"\r    downloaded {dest.name} ({size // 1048576} MB)                              ", flush=True)
    if total and size != total:
        tmp.unlink()
        raise IncompleteDownload(f"Download of {url} was incomplete ({size} of {total} bytes).")
    if expected_size and size != expected_size:
        tmp.unlink()
        raise SetupError(f"Downloaded file has an unexpected size: {url}")
    if sha256:
        h = hashlib.sha256()
        with open(tmp, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        if h.hexdigest() != sha256:
            tmp.unlink()
            raise SetupError(f"Checksum mismatch for {url}. The download may be corrupted; run setup again.")
    os.replace(tmp, dest)
    return dest


def run(cmd, cwd=None, env=None, check=True, capture=False):
    """Run a command, echoing it. Returns CompletedProcess."""
    shown = " ".join(str(c) for c in cmd)
    say(f"    $ {shown}")
    res = subprocess.run([str(c) for c in cmd], cwd=cwd, env=env, text=True,
                         stdout=subprocess.PIPE if capture else None,
                         stderr=subprocess.STDOUT if capture else None)
    if capture and res.stdout:
        for line in res.stdout.rstrip().splitlines():
            say(f"      {line}")
    if check and res.returncode != 0:
        raise SetupError(f"Command failed (exit {res.returncode}): {shown}")
    return res


def rmtree(path):
    def onerror(func, p, _exc):
        os.chmod(p, stat.S_IWRITE)
        func(p)
    if Path(path).exists():
        shutil.rmtree(path, onerror=onerror)


def safe_extract_tar(archive, dest):
    with tarfile.open(archive) as t:
        if hasattr(tarfile, "tar_filter"):
            t.extractall(dest, filter="tar")  # blocks path traversal, keeps permissions
        else:
            root = str(Path(dest).resolve()) + os.sep
            for m in t.getmembers():
                if not str((Path(root) / m.name).resolve()).startswith(root) or m.isdev():
                    raise SetupError(f"Unsafe entry in archive: {m.name}")
            t.extractall(dest)


def safe_extract_zip(data, dest):
    root = Path(dest).resolve()
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            out = (root / info.filename).resolve()
            if not str(out).startswith(str(root) + os.sep):
                raise SetupError(f"Unsafe path in archive: {info.filename}")
            z.extract(info, root)
            mode = (info.external_attr >> 16) & 0o777
            if mode and not info.is_dir() and not IS_WIN:
                os.chmod(out, mode)


def extract_github_zip(repo, ref, dest):
    """Download github.com/<repo> at <ref> as a zip and extract it to dest (replacing dest)."""
    url = f"https://codeload.github.com/{repo}/zip/{ref}"
    data = fetch(url, timeout=300)
    rmtree(dest)
    with tempfile.TemporaryDirectory() as tmp:
        safe_extract_zip(data, tmp)
        roots = [p for p in Path(tmp).iterdir() if p.is_dir()]
        if len(roots) != 1:
            raise SetupError(f"Unexpected archive layout for {repo}")
        shutil.move(str(roots[0]), str(dest))
    return Path(dest)


def confirm(question, assume_yes):
    if assume_yes:
        return True
    try:
        ans = input(f"    {question} [Y/n] ").strip().lower()
    except EOFError:
        return True
    return ans in ("", "y", "yes")


# --------------------------------------------------------------------------------------
# Node.js
# --------------------------------------------------------------------------------------
def node_version(node):
    try:
        out = subprocess.run([str(node), "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
        m = re.match(r"v(\d+)\.(\d+)\.(\d+)", out)
        return tuple(int(x) for x in m.groups()) if m else None
    except (OSError, subprocess.SubprocessError):
        return None


class Node:
    def __init__(self, node, npm_cli, bin_dir):
        self.node = Path(node)
        self.npm_cli = Path(npm_cli)
        self.bin_dir = Path(bin_dir)

    def env(self, extra_path=()):
        env = dict(os.environ)
        parts = [str(p) for p in extra_path] + [str(self.bin_dir)]
        env["PATH"] = os.pathsep.join(parts + [env.get("PATH", "")])
        return env

    def npm(self, args, cwd):
        return run([self.node, self.npm_cli] + list(args), cwd=cwd, env=self.env())


def find_npm_cli(node_path):
    node_path = Path(node_path).resolve()
    candidates = [
        node_path.parent / "node_modules" / "npm" / "bin" / "npm-cli.js",              # Windows layout
        node_path.parent.parent / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js",  # POSIX layout
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


def ensure_node(tools, system, arch):
    step(f"Node.js {NODE_MAJOR} (needed by the add-on and the MuJoCo Studio sidecar)")
    private = tools / "node"
    private_node = private / ("node.exe" if IS_WIN else "bin/node")
    if private_node.exists() and (node_version(private_node) or (0,)) >= NODE_MIN:
        npm_cli = find_npm_cli(private_node)
        if npm_cli:
            ok(f"Using Node {'.'.join(map(str, node_version(private_node)))} at {private_node}")
            return Node(private_node, npm_cli, private_node.parent)

    system_node = shutil.which("node")
    if system_node:
        v = node_version(system_node)
        npm_cli = find_npm_cli(system_node)
        if v and v >= NODE_MIN and npm_cli:
            ok(f"Using installed Node {'.'.join(map(str, v))} at {system_node}")
            return Node(system_node, npm_cli, Path(system_node).resolve().parent)
        if v:
            say(f"    Installed Node {'.'.join(map(str, v))} is too old; installing a private Node {NODE_MAJOR}.")

    plat = {"windows": "win", "darwin": "darwin", "linux": "linux"}[system]
    ext = "zip" if IS_WIN else "tar.gz" if IS_MAC else "tar.xz"
    sums = fetch(NODE_DIST + "SHASUMS256.txt").decode()
    m = re.search(rf"^([0-9a-f]{{64}})\s+(node-v[\d.]+-{plat}-{arch}\.{re.escape(ext)})$", sums, re.M)
    if not m:
        raise SetupError(f"Could not find a Node.js {NODE_MAJOR} build for {plat}-{arch}.")
    sha, name = m.groups()
    with tempfile.TemporaryDirectory() as tmp:
        archive = download(NODE_DIST + name, Path(tmp) / name, sha256=sha)
        out = Path(tmp) / "x"
        if IS_WIN:
            safe_extract_zip(Path(archive).read_bytes(), out)
        else:
            safe_extract_tar(archive, out)
        inner = next(out.iterdir())
        rmtree(private)
        shutil.move(str(inner), str(private))
    npm_cli = find_npm_cli(private_node)
    if not npm_cli or not node_version(private_node):
        raise SetupError("Node.js was downloaded but does not run on this machine.")
    ok(f"Installed Node {'.'.join(map(str, node_version(private_node)))} at {private}")
    return Node(private_node, npm_cli, private_node.parent)


# --------------------------------------------------------------------------------------
# uv (Python runner used by the Robotics skills: `uv run ...`)
# --------------------------------------------------------------------------------------
def uv_candidates():
    names = ["uv.exe"] if IS_WIN else ["uv"]
    dirs = [HOME / ".local" / "bin", HOME / ".cargo" / "bin"]
    return [d / n for d in dirs for n in names]


UV_TARGETS = {
    ("linux", "x64"): "x86_64-unknown-linux-gnu", ("linux", "arm64"): "aarch64-unknown-linux-gnu",
    ("darwin", "x64"): "x86_64-apple-darwin", ("darwin", "arm64"): "aarch64-apple-darwin",
    ("windows", "x64"): "x86_64-pc-windows-msvc", ("windows", "arm64"): "aarch64-pc-windows-msvc",
}


def ensure_uv():
    """Install uv from its official GitHub release (checksum-verified); needs no curl or wget."""
    step("uv (runs the Python code that the Robotics skills generate)")
    found = shutil.which("uv") or next((str(c) for c in uv_candidates() if c.exists()), None)
    if found:
        ok(f"uv already installed: {found}")
        return Path(found)
    target = UV_TARGETS[os_arch()]
    name = f"uv-{target}.{'zip' if IS_WIN else 'tar.gz'}"
    base = "https://github.com/astral-sh/uv/releases/latest/download/"
    sha = fetch(base + name + ".sha256").decode().split()[0]
    bin_dir = HOME / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        archive = download(base + name, Path(tmp) / name, sha256=sha)
        out = Path(tmp) / "x"
        if IS_WIN:
            safe_extract_zip(Path(archive).read_bytes(), out)
        else:
            safe_extract_tar(archive, out)
        for exe in ("uv", "uvx"):
            exe = exe + (".exe" if IS_WIN else "")
            src = next(out.rglob(exe), None)
            if src:
                shutil.copyfile(src, bin_dir / exe)
                (bin_dir / exe).chmod(0o755)
    uv = bin_dir / ("uv.exe" if IS_WIN else "uv")
    if not uv.exists() or subprocess.run([str(uv), "--version"], capture_output=True).returncode != 0:
        raise SetupError("uv was downloaded but does not run on this computer.")
    ok(f"uv installed: {uv}")
    return uv


# --------------------------------------------------------------------------------------
# Antigravity app
# --------------------------------------------------------------------------------------
def default_linux_app_dir():
    # This is the first place the add-on installer looks on Linux.
    return HOME / ".local" / "share" / "Programs" / "antigravity"


def resources_of(app_location):
    """Return the Electron resources dir for an installed app location, or None."""
    p = Path(app_location)
    for c in (p, p / "resources", p / "Contents" / "Resources"):
        if (c / "app.asar").exists():
            return c
    return None


def find_installed_app(args):
    if args.app_dir:
        return resources_of(args.app_dir)
    if IS_WIN:
        la = Path(os.environ.get("LOCALAPPDATA", HOME / "AppData" / "Local"))
        cands = [la / "Programs" / "antigravity"]
    elif IS_MAC:
        cands = [Path("/Applications/Antigravity.app"), HOME / "Applications" / "Antigravity.app"]
    else:
        cands = [default_linux_app_dir(), Path("/opt/antigravity"),
                 Path("/usr/lib/antigravity"), Path("/usr/local/lib/antigravity")]
    for c in cands:
        r = resources_of(c)
        if r:
            return r
    return None


def app_url(system, arch, latest):
    key = (system, arch)
    if key not in APP_FILES:
        raise SetupError(f"No Antigravity download for {system}-{arch}.")
    if latest:
        try:
            docs = fetch(APP_DOCS).decode("utf-8", "replace")
            m = re.search(r"https://storage\.googleapis\.com/antigravity-public/antigravity-hub/"
                          r"[^/\s)\"]+/" + re.escape(APP_FILES[key]), docs)
            if m:
                return m.group(0)
            warn("Could not find the newest build on the docs page; using the tested version.")
        except Exception as e:  # noqa: BLE001
            warn(f"Could not read the newest version ({e}); using the tested version.")
    return f"{APP_BASE}/{APP_BUILD}/{APP_FILES[key]}"


def linux_pids_in(app_root):
    root = str(Path(app_root).resolve()) + os.sep
    pids = []
    for d in Path("/proc").iterdir():
        if d.name.isdigit():
            try:
                if os.readlink(d / "exe").startswith(root):
                    pids.append(int(d.name))
            except OSError:
                pass
    return pids


def app_is_running(app_root=None):
    if IS_LINUX and app_root:
        return bool(linux_pids_in(app_root))
    try:
        if IS_WIN:
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Antigravity.exe"],
                                 capture_output=True, text=True).stdout
            return "Antigravity.exe" in out
        name = "Antigravity" if IS_MAC else "antigravity"
        return subprocess.run(["pgrep", "-x", name], capture_output=True).returncode == 0
    except OSError:
        return False


def close_app(assume_yes, app_root=None):
    """Close Antigravity. On Linux only the copy in app_root (if given) is closed."""
    if IS_LINUX and app_root is not None and not Path(app_root).exists():
        return
    if not app_is_running(app_root):
        return
    say("    Antigravity is running and must be closed to install the add-on.")
    if not confirm("Close Antigravity now? (unsaved work in it may be lost)", assume_yes):
        raise SetupError("Please close Antigravity and run setup again.")
    if IS_WIN:
        subprocess.run(["taskkill", "/IM", "Antigravity.exe", "/F", "/T"], capture_output=True)
    elif IS_MAC:
        subprocess.run(["osascript", "-e", 'quit app "Antigravity"'], capture_output=True)
        time.sleep(3)
        subprocess.run(["pkill", "-x", "Antigravity"], capture_output=True)
    elif app_root:
        import signal  # noqa: PLC0415
        for pid in linux_pids_in(app_root):
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
    else:
        subprocess.run(["pkill", "-x", "antigravity"], capture_output=True)
    for _ in range(30):
        if not app_is_running(app_root):
            ok("Antigravity closed")
            return
        time.sleep(1)
    raise SetupError("Antigravity did not close. Close it manually and run setup again.")


def install_app_linux(archive, target):
    with tempfile.TemporaryDirectory(dir=str(target.parent)) as tmp:
        safe_extract_tar(archive, tmp)
        inner = [p for p in Path(tmp).iterdir() if p.is_dir()]
        if len(inner) != 1 or not (inner[0] / "resources" / "app.asar").exists():
            raise SetupError("The downloaded Antigravity archive has an unexpected layout.")
        rmtree(target)
        shutil.move(str(inner[0]), str(target))


def install_app_mac(archive):
    mnt = Path(tempfile.mkdtemp(prefix="antigravity-dmg-"))
    run(["hdiutil", "attach", "-nobrowse", "-quiet", "-mountpoint", mnt, archive])
    try:
        apps = list(mnt.glob("*.app"))
        if not apps:
            raise SetupError("No .app found inside the Antigravity disk image.")
        dest_dir = Path("/Applications")
        if not os.access(dest_dir, os.W_OK):
            dest_dir = HOME / "Applications"
            dest_dir.mkdir(exist_ok=True)
            warn(f"/Applications is not writable; installing into {dest_dir}")
        dest = dest_dir / "Antigravity.app"
        rmtree(dest)
        run(["ditto", apps[0], dest])
        return dest
    finally:
        subprocess.run(["hdiutil", "detach", "-quiet", str(mnt)], capture_output=True)
        shutil.rmtree(mnt, ignore_errors=True)


def install_app_windows(installer):
    say("    Running the Antigravity installer (silent mode)...")
    res = subprocess.run([str(installer), "/S"])
    if res.returncode != 0:
        say("    Silent install was not accepted; opening the normal installer. Finish it, then come back.")
        subprocess.run([str(installer)])
    # The NSIS installer can return before the files are fully in place.
    for _ in range(60):
        r = find_installed_app(argparse.Namespace(app_dir=None))
        if r:
            return r
        time.sleep(2)
    raise SetupError("The Antigravity installer finished, but the app was not found in "
                     "%LOCALAPPDATA%\\Programs\\antigravity.")


def write_linux_launcher(app_root, node, uv):
    """~/.local/bin/antigravity + desktop entry, with Node and uv on Antigravity's PATH."""
    bin_dir = HOME / ".local" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    extra = [str(node.bin_dir)]
    if uv:
        extra.append(str(Path(uv).parent))
    launcher = bin_dir / "antigravity"
    if launcher.exists() and "antigravity setup.py" not in launcher.read_text(errors="ignore"):
        launcher = bin_dir / "antigravity-app"
        warn(f"{bin_dir / 'antigravity'} already exists and is not ours; using {launcher} instead")
    launcher.write_text(
        "#!/bin/sh\n"
        "# Created by antigravity setup.py: starts Antigravity with Node.js and uv on PATH\n"
        f'export PATH="{os.pathsep.join(extra)}:$PATH"\n'
        f'exec "{app_root / "antigravity"}" "$@"\n'
    )
    launcher.chmod(0o755)

    icon = extract_icon(app_root)
    apps = HOME / ".local" / "share" / "applications"
    apps.mkdir(parents=True, exist_ok=True)
    (apps / "antigravity.desktop").write_text(
        "[Desktop Entry]\n"
        "Name=Antigravity\n"
        "Comment=Google Antigravity with custom models and the Robotics plugin\n"
        f"Exec={launcher} %U\n"
        f"Icon={icon or 'antigravity'}\n"
        "Type=Application\n"
        "Categories=Development;\n"
        "StartupWMClass=Antigravity\n"
        "Terminal=false\n"
    )
    if shutil.which("update-desktop-database"):
        subprocess.run(["update-desktop-database", str(apps)], capture_output=True)
    ok(f"Launcher: {launcher}  (also in the applications menu as 'Antigravity')")
    path_dirs = os.environ.get("PATH", "").split(os.pathsep)
    if str(bin_dir) not in path_dirs:
        warn(f"{bin_dir} is not on your PATH; start Antigravity from the applications menu, "
             f"or run {launcher}")
    return launcher


def extract_icon(app_root):
    """Pull the 256px PNG out of the app's icon.ico for the Linux menu entry."""
    import struct
    ico = app_root / "resources" / "app.asar.unpacked" / "icon.ico"
    try:
        d = ico.read_bytes()
        count = struct.unpack("<HHH", d[:6])[2]
        best = None
        for i in range(count):
            w, _h, _c, _r, _p, _b, size, off = struct.unpack("<BBBBHHII", d[6 + 16 * i:22 + 16 * i])
            blob = d[off:off + size]
            if blob.startswith(b"\x89PNG\r\n\x1a\n") and (best is None or (w or 256) > best[0]):
                best = (w or 256, blob)
        if not best:
            return None
        out = HOME / ".local" / "share" / "icons" / "hicolor" / "256x256" / "apps" / "antigravity.png"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(best[1])
        return str(out)
    except (OSError, struct.error):
        return None


def ensure_app(args, system, arch):
    step("Antigravity desktop app")
    existing = find_installed_app(args)
    if existing and not args.reinstall_app:
        ok(f"Already installed: {existing}")
        return existing
    url = app_url(system, arch, args.latest_app)
    say(f"    Source: {url}")
    say("    By installing, you accept Google's Antigravity terms of service (https://antigravity.google).")
    if IS_LINUX:
        close_app(args.yes, Path(args.app_dir) if args.app_dir else default_linux_app_dir())
    else:
        close_app(args.yes)
    with tempfile.TemporaryDirectory() as tmp:
        archive = download(url, Path(tmp) / url.rsplit("/", 1)[1])
        if IS_LINUX:
            target = Path(args.app_dir) if args.app_dir else default_linux_app_dir()
            target.parent.mkdir(parents=True, exist_ok=True)
            install_app_linux(archive, target)
            res = resources_of(target)
        elif IS_MAC:
            res = resources_of(install_app_mac(archive))
        else:
            res = install_app_windows(archive)
    if not res:
        raise SetupError("Antigravity was installed but its files were not found.")
    ok(f"Installed: {res}")
    return res


def sandbox_needs_fix(app_root):
    """Ubuntu 23.10+ blocks Chromium's user-namespace sandbox for unconfined apps; Antigravity's
    chrome-sandbox helper must then be owned by root. Returns the helper's path if it needs that."""
    try:
        restricted = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns").read_text().strip() == "1"
    except OSError:
        restricted = False
    sandbox = Path(app_root) / "chrome-sandbox"
    if not restricted or not sandbox.exists():
        return None
    st = sandbox.stat()
    return None if (st.st_uid == 0 and st.st_mode & stat.S_ISUID) else sandbox


# --------------------------------------------------------------------------------------
# antigravity-add-model add-on
# --------------------------------------------------------------------------------------
def mac_clone_path():
    return HOME / "Applications" / MAC_CLONE_NAME


def is_mac_clone(app):
    """True if `app` is a copy made by the add-on's macos-clone script (never the official app)."""
    import plistlib  # noqa: PLC0415
    try:
        with open(Path(app) / "Contents" / "Info.plist", "rb") as f:
            return plistlib.load(f).get("CFBundleIdentifier", "").endswith(MAC_CLONE_BUNDLE_SUFFIX)
    except (OSError, ValueError):
        return False


def run_deploy(node, repo, extra_args, resources, script="deploy.mjs"):
    """Run an add-on script with a 022 umask (it compares file modes of its backup)."""
    cmd = [node.node, repo / "scripts" / script]
    cmd += extra_args if script != "deploy.mjs" else ["--resources", resources] + extra_args
    old = None
    if not IS_WIN:
        old = os.umask(0o022)
    try:
        return run(cmd, cwd=repo, env=node.env(), check=False, capture=True)
    finally:
        if old is not None:
            os.umask(old)


def install_addon(args, node, tools, resources):
    step("Custom-models add-on (antigravity-add-model)")
    repo = tools / "antigravity-add-model"
    say(f"    Downloading {ADDON_REPO} @ {args.addon_ref[:12]}")
    extract_github_zip(ADDON_REPO, args.addon_ref, repo)
    node.npm(["ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=repo)
    node.npm(["run", "build"], cwd=repo)

    close_app(args.yes, resources.parent if IS_LINUX else None)
    check = run_deploy(node, repo, ["--check"], resources)
    if check.returncode != 0 or "CHECK PASSED" not in (check.stdout or ""):
        raise SetupError("The add-on does not support this Antigravity version (see the output above). "
                         "The app was left unchanged. If you used --latest-app, run setup again without it.")
    if IS_MAC:
        # Patching the signed app in /Applications fails (EPERM from macOS App Management) and
        # would break its signature anyway. Patch a re-signed copy in ~/Applications instead.
        official = resources.parent.parent
        if is_mac_clone(official):
            raise SetupError(f"{official} is the add-on copy, not the official app. Run setup with "
                             "--app-dir pointing to the official Antigravity.app.")
        say(f"    Making a copy with the add-on: {mac_clone_path()} (the official app stays unchanged)")
        res = run_deploy(node, repo, ["--source", official, "--target", mac_clone_path()],
                         None, script="macos-clone.mjs")
        if res.returncode != 0 or "CLONE READY" not in (res.stdout or ""):
            raise SetupError("Making the add-on copy of Antigravity failed (see the output above). "
                             "The official app was left unchanged.")
        ok(f"Add-on installed in '{MAC_CLONE_NAME[:-4]}' (Settings -> Models & Usage -> Custom Models)")
        NOTES.append(f"Open '{MAC_CLONE_NAME[:-4]}' (in the Applications folder of your home folder, or "
                     "search it with Spotlight) to use custom models. The plain 'Antigravity' app "
                     "works too, just without them.")
        return repo
    res = run_deploy(node, repo, [], resources)
    out = res.stdout or ""
    if res.returncode != 0 or "PATCH INSTALLED" not in out:
        raise SetupError("The add-on installer reported a problem (see the output above). "
                         "The app was left unchanged.")
    ok("Add-on installed (Settings -> Models & Usage -> Custom Models)")
    return repo


def restore_addon(node, tools, resources, assume_yes):
    step("Removing the custom-models add-on")
    repo = tools / "antigravity-add-model"
    if not (repo / "scripts" / "deploy.mjs").exists():
        raise SetupError(f"The add-on was not installed by this script ({repo} is missing).")
    close_app(assume_yes, resources.parent if IS_LINUX else None)
    if IS_MAC:
        clone = mac_clone_path()
        if is_mac_clone(clone):
            rmtree(clone)
            ok(f"Removed {clone} (the official app was never changed)")
        else:
            ok("No add-on copy found; nothing to remove")
        return
    res = run_deploy(node, repo, ["--restore"], resources)
    if res.returncode != 0:
        raise SetupError("Restore failed (see the output above).")
    ok("Original Antigravity files restored")


# --------------------------------------------------------------------------------------
# Robotics plugin
# --------------------------------------------------------------------------------------
def install_robotics(args):
    step("Robotics plugin (google-deepmind/robotics-antigravity-plugin)")
    plugins = HOME / ".gemini" / "config" / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    target = plugins / "robotics"
    with tempfile.TemporaryDirectory() as tmp:
        src = extract_github_zip(ROBOTICS_REPO, ROBOTICS_REF, Path(tmp) / "repo")
        new = src / "plugins" / "robotics"
        if not (new / "plugin.json").exists():
            raise SetupError("The Robotics plugin download has an unexpected layout.")

        # MuJoCo API skills are not in the plugin repo; Google ships them in the MuJoCo repo.
        added = add_mujoco_skills(new / "skills")

        if target.exists():
            backup = plugins.parent / f"plugins-backup-robotics-{time.strftime('%Y%m%d-%H%M%S')}"
            shutil.move(str(target), str(backup))
            say(f"    Previous Robotics plugin moved to {backup}")
        shutil.copytree(str(new), str(target))
    version = json.loads((target / "plugin.json").read_text()).get("version", "?")
    ok(f"Robotics plugin {version} installed in {target}")
    if added:
        ok(f"MuJoCo skills added: {', '.join(added)}")
    return target


def add_mujoco_skills(skills_dir):
    try:
        tree = json.loads(fetch(f"https://api.github.com/repos/{MUJOCO_REPO}/git/trees/main?recursive=1"))
    except Exception as e:  # noqa: BLE001
        problem(f"Could not download the MuJoCo skills ({e}). Run setup again, or add them later "
                "with:  npx skills add google-deepmind/mujoco")
        return []
    added = []
    for name in MUJOCO_SKILLS:
        prefix = f"doc/skills/{name}/"
        files = [t["path"] for t in tree.get("tree", []) if t["type"] == "blob" and t["path"].startswith(prefix)]
        if not files:
            continue
        dest = skills_dir / name
        if dest.exists():
            continue
        try:
            for path in files:
                out = dest / path[len(prefix):]
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(fetch(f"https://raw.githubusercontent.com/{MUJOCO_REPO}/main/{path}"))
            added.append(name)
        except Exception as e:  # noqa: BLE001
            rmtree(dest)
            problem(f"MuJoCo skill '{name}' could not be downloaded ({e}); run setup again to retry")
    return added


# --------------------------------------------------------------------------------------
# System requirements: everything the app and the Robotics skills use at run time
# --------------------------------------------------------------------------------------
MIN_FREE_GB = 3
CAMERA_RULE_FILE = "/etc/udev/rules.d/70-camera-tune.rules"
NOTES = []  # things the user must do after setup (shown in the final summary)

# Libraries the Electron app needs on Linux, by package manager. "a|b" = first one available.
APT_APP_LIBS = [
    "libnss3", "libnspr4", "libatk1.0-0t64|libatk1.0-0", "libatk-bridge2.0-0t64|libatk-bridge2.0-0",
    "libcups2t64|libcups2", "libdrm2", "libgbm1", "libgtk-3-0t64|libgtk-3-0", "libasound2t64|libasound2",
    "libxkbcommon0", "libxcomposite1", "libxdamage1", "libxrandr2", "libxfixes3", "libpango-1.0-0",
    "libcairo2", "libx11-xcb1", "libxss1", "libsecret-1-0", "xdg-utils",
]
PACMAN_APP_LIBS = ["nss", "gtk3", "alsa-lib", "libxkbcommon", "libxcomposite", "libxdamage", "libxrandr",
                   "libcups", "mesa", "at-spi2-core", "libsecret", "xdg-utils"]
# Tools the Robotics skills call: git (clones robot / RL repos), ffmpeg (videos),
# OpenGL/EGL (MuJoCo rendering, including off-screen), curl; v4l-utils for camera tuning.
LINUX_TOOL_PKGS = {
    "apt": {"git": ["git"], "ffmpeg": ["ffmpeg"], "curl": ["curl"], "v4l2-ctl": ["v4l-utils"],
            "GL": ["libgl1"], "EGL": ["libegl1"]},
    "dnf": {"git": ["git"], "ffmpeg": ["ffmpeg-free"], "curl": ["curl"], "v4l2-ctl": ["v4l-utils"],
            "GL": ["mesa-libGL"], "EGL": ["mesa-libEGL"]},
    "pacman": {"git": ["git"], "ffmpeg": ["ffmpeg"], "curl": ["curl"], "v4l2-ctl": ["v4l-utils"],
               "GL": ["mesa"], "EGL": ["mesa"]},
    "zypper": {"git": ["git"], "ffmpeg": ["ffmpeg"], "curl": ["curl"], "v4l2-ctl": ["v4l-utils"],
               "GL": ["Mesa-libGL1"], "EGL": ["Mesa-libEGL1"]},
}


def check_https(args):
    """Make sure secure downloads work before starting (needs the OS certificate store)."""
    step("Checking the internet connection")
    test_url = NODE_DIST + "SHASUMS256.txt"
    req = urllib.request.Request(test_url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30):
            pass
        ok("Internet connection works")
        return
    except urllib.error.URLError as e:
        if not _is_cert_error(e):
            raise SetupError(f"Cannot reach the internet ({getattr(e, 'reason', e)}). "
                             "Check your connection and run setup again.")
    # Certificates are missing or unusable.
    if shutil.which("curl") and subprocess.run(["curl", "-fsS", "-o", os.devnull, test_url]).returncode == 0:
        global _USE_CURL
        _USE_CURL = True
        ok("Internet connection works (using curl for downloads)")
        return
    if IS_LINUX and linux_package_manager():
        pm = linux_package_manager()
        say("    Security certificates are missing; installing them (package: ca-certificates).")
        script = write_finish_script(tools_dir(), ["install security certificates (ca-certificates)"],
                                     install_commands(pm, ["ca-certificates"]), False, name="certificates.sh")
        done = run_as_admin(script)
        script.unlink(missing_ok=True)
        if done:
            ok("Security certificates installed")
            return
        cmd = " && ".join(install_commands(pm, ["ca-certificates"])[1:]).replace("apt-get", "sudo apt-get")
        raise SetupError("Your system is missing the security certificates needed for secure downloads.\n"
                         f"        Run this command, then run setup again:\n\n            {cmd}\n")
    if IS_MAC:
        raise SetupError("Python cannot verify secure downloads. If you installed Python from python.org, "
                         "open Applications > Python 3.x and double-click 'Install Certificates.command', "
                         "then run setup again.")
    raise SetupError("Secure downloads do not work on this computer (missing security certificates). "
                     "Install your system's 'ca-certificates' package and run setup again.")


def check_disk_space(tools):
    step("Checking free disk space")
    for d in {Path(tools), Path(tempfile.gettempdir()), HOME}:
        free = shutil.disk_usage(str(d)).free / 1024 ** 3
        if free < MIN_FREE_GB:
            raise SetupError(f"Only {free:.1f} GB free on the drive with {d}; setup needs {MIN_FREE_GB} GB. "
                             "Free up some space and run setup again.")
    ok(f"Enough free space (needs {MIN_FREE_GB} GB)")


def linux_package_manager():
    for pm in ("apt", "dnf", "pacman", "zypper"):
        if shutil.which("apt-get" if pm == "apt" else pm):
            return pm
    return None


def apt_pick(alternatives):
    """For 'a|b' return the first package name apt can install, or None."""
    for name in alternatives.split("|"):
        out = subprocess.run(["apt-cache", "policy", name], capture_output=True, text=True).stdout
        if "Candidate:" in out and "Candidate: (none)" not in out:
            return name
    return None


def missing_app_libs(app_root):
    binary = Path(app_root) / "antigravity"
    if not binary.exists() or not shutil.which("ldd"):
        return []
    out = subprocess.run(["ldd", str(binary)], capture_output=True, text=True).stdout
    return sorted({line.split()[0] for line in out.splitlines() if "not found" in line})


def find_lib(name):
    import ctypes.util  # noqa: PLC0415
    return ctypes.util.find_library(name)


SERIAL_RULE_FILE = "/etc/udev/rules.d/70-usb-serial-access.rules"
SERIAL_RULE = ("# Physical AI workshop setup: the person logged in at this computer may use USB serial\n"
               "# devices (robot arms such as the SO-101), the same way Ubuntu already handles cameras.\n"
               'SUBSYSTEM=="tty", KERNEL=="ttyACM[0-9]*|ttyUSB[0-9]*", TAG+="uaccess"\n')


def install_commands(pm, packages):
    q = " ".join(packages)
    return {
        "apt": ["export DEBIAN_FRONTEND=noninteractive",
                "apt-get update || true",  # a broken third-party source must not stop us
                f"apt-get install -y --no-install-recommends {q}"],
        "dnf": [f"dnf install -y {q}"],
        "pacman": [f"pacman -S --needed --noconfirm {q}"],
        "zypper": [f"zypper --non-interactive install {q}"],
    }[pm]


ADMIN = {"reasons": [], "commands": [], "app_blocked": False, "camera_rule": False}
FINISH_SCRIPT_NAME = "finish-setup.sh"


def queue_admin(reasons, commands, app_blocked=False):
    """Steps that need administrator rights and could not be done during setup (no password
    given, no sudo, no terminal). At the end the user gets a single command to run them."""
    ADMIN["reasons"] += reasons
    ADMIN["commands"] += commands
    ADMIN["app_blocked"] = ADMIN["app_blocked"] or app_blocked


def write_finish_script(tools, reasons, commands, camera_rule, name=FINISH_SCRIPT_NAME):
    lines = ["#!/bin/sh",
             "# Finishes the Physical AI workshop setup. Written by setup.py; run it with:",
             f"#     sudo sh {tools / name}",
             "# It only does the following:"]
    lines += [f"#   - {r}" for r in reasons]
    lines += ["set -e", ""]
    if any("/etc/udev/rules.d" in c for c in commands):
        lines.append("mkdir -p /etc/udev/rules.d")
    lines += commands
    if camera_rule:
        lines += ["# Tune cameras that are already plugged in (runs in your own session, not as root).",
                  "udevadm trigger --action=add --subsystem-match=video4linux || true"]
    lines += ["", 'echo "Done. The Physical AI workshop setup is complete."', ""]
    path = tools / name
    path.write_text("\n".join(lines))
    path.chmod(0o644)
    return path


def run_as_admin(script):
    """Run `script` as root now, letting sudo ask for the password in this terminal.
    Returns True if it ran successfully."""
    if os.geteuid() == 0:
        cmd = ["sh", str(script)]
    elif shutil.which("sudo"):
        cmd = ["sudo", "-p", "    Password for %u: ", "sh", str(script)]
        if subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode != 0:
            if not sys.stdin.isatty():
                return False  # no terminal to type a password into
            say("    Setup needs your computer password for this (the one you use to log in).")
            say("    Nothing appears on the screen while you type it; that is normal. Press Enter when done.")
    else:
        return False
    try:
        return subprocess.run(cmd).returncode == 0
    except KeyboardInterrupt:
        say("")
        return False


def linux_checks():
    libc, ver = platform.libc_ver()
    if libc == "glibc" and ver and tuple(int(x) for x in ver.split(".")[:2]) < (2, 28):
        raise SetupError(f"This Linux is too old (glibc {ver}); Antigravity needs glibc 2.28 or newer "
                         "(Ubuntu 20.04+, Debian 10+, Fedora 36+).")
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        warn("No desktop session detected. Antigravity is a desktop app: run it from a graphical login.")


def serial_access_ok():
    """True if this user can already open USB serial ports (robot arms)."""
    import grp  # noqa: PLC0415
    names = set()
    for gid in os.getgroups():
        try:
            names.add(grp.getgrgid(gid).gr_name)
        except KeyError:
            pass
    if names & {"dialout", "uucp"}:
        return True
    try:
        return Path(SERIAL_RULE_FILE).read_text() == SERIAL_RULE
    except OSError:
        return False


def linux_admin_step(args, app_root, camera_rule):
    """Everything that needs root, collected so the user is asked for a password at most once."""
    step("System check")
    linux_checks()
    pm = linux_package_manager()
    reasons, commands, packages, missing = [], [], [], []

    missing_libs = missing_app_libs(app_root) if app_root else []
    if missing_libs:
        missing.append(f"libraries Antigravity needs ({len(missing_libs)})")
        if pm == "apt":
            packages += [p for p in (apt_pick(a) for a in APT_APP_LIBS) if p]
        elif pm == "dnf":
            packages += [f"{lib}()(64bit)" for lib in missing_libs]
        elif pm == "pacman":
            packages += PACMAN_APP_LIBS
    tools = LINUX_TOOL_PKGS.get(pm, {})
    # Only what is really required: git (skills download robot code with it). ffmpeg is optional
    # (videos use the PyAV encoder that uv installs), so it is not installed here.
    wanted_tools = [("git", "git")]
    if camera_rule:
        wanted_tools.append(("v4l2-ctl", "v4l-utils"))
    for exe, label in wanted_tools:
        if not shutil.which(exe):
            missing.append(label)
            packages += tools.get(exe, [])
    for lib in ("GL", "EGL"):
        if not find_lib(lib):
            missing.append(f"{lib} graphics library")
            packages += tools.get(lib, [])
    packages = list(dict.fromkeys(packages))
    if missing and not pm:
        problem("Please install these with your package manager: " + ", ".join(missing))
    elif packages:
        reasons.append("install from your system's official software sources: " + ", ".join(missing))
        commands += install_commands(pm, packages)

    rules_changed = camera_rule_added = False
    if args.robot_arm and not serial_access_ok():
        reasons.append("let you use USB robot arms right away, without logging out "
                       f"(adds {SERIAL_RULE_FILE})")
        commands.append(f"cat > {SERIAL_RULE_FILE} <<'RULE_EOF'\n{SERIAL_RULE}RULE_EOF")
        rules_changed = True
    if camera_rule:
        try:
            current = Path(CAMERA_RULE_FILE).read_text()
        except OSError:
            current = ""
        if current != camera_rule:
            reasons.append(f"tune cameras automatically when they are plugged in (adds {CAMERA_RULE_FILE})")
            commands.append(f"cat > {CAMERA_RULE_FILE} <<'RULE_EOF'\n{camera_rule}RULE_EOF")
            camera_rule_added = True
            rules_changed = True
    if rules_changed:
        commands.append("udevadm control --reload-rules || true")
    if any(SERIAL_RULE_FILE in c for c in commands):
        commands.append("udevadm trigger --action=change --subsystem-match=tty || true")

    sandbox = sandbox_needs_fix(app_root) if app_root else None
    if sandbox:
        reasons.append("let Antigravity's security sandbox work on this Linux version")
        commands.append(f"chown root:root '{sandbox}' && chmod 4755 '{sandbox}'")

    if not commands:
        ok("Everything needed is already in place")
        return
    for r in reasons:
        say(f"    Needs administrator rights: {r}")
    # Cameras are tuned by setup itself a few steps later, so no udev trigger when run now.
    script = write_finish_script(tools_dir(), reasons, commands, camera_rule=False, name="system-step.sh")
    done = run_as_admin(script)
    script.unlink(missing_ok=True)
    if done:
        ok("System settings and packages are in place")
        return
    warn("This was not done now. You'll get one command to run for it at the end.")
    ADMIN["camera_rule"] = ADMIN["camera_rule"] or camera_rule_added
    queue_admin(reasons, commands, app_blocked=bool(missing_libs or sandbox))


def windows_refresh_path():
    import winreg  # noqa: PLC0415
    parts = []
    for root, sub in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                      (winreg.HKEY_CURRENT_USER, "Environment")):
        try:
            with winreg.OpenKey(root, sub) as k:
                parts.append(os.path.expandvars(winreg.QueryValueEx(k, "Path")[0]))
        except OSError:
            pass
    if parts:
        os.environ["PATH"] = ";".join(parts + [os.environ.get("PATH", "")])


def windows_requirements(args):
    step("System requirements (Windows)")
    wanted = []
    if not shutil.which("git"):
        wanted.append(("Git.Git", "Git"))
    if not wanted:
        ok("Git is present")
        return
    if not shutil.which("winget"):
        problem("Please install " + " and ".join(n for _, n in wanted)
                + ": https://git-scm.com/download/win "
                "(or update 'App Installer' from the Microsoft Store to get winget, then run setup again)")
        return
    for pkg, name in wanted:
        say(f"    Installing {name} ...")
        res = subprocess.run(["winget", "install", "--id", pkg, "-e", "--silent", "--scope", "user",
                              "--accept-package-agreements", "--accept-source-agreements"])
        if res.returncode != 0:  # some packages only offer a machine-wide installer
            res = subprocess.run(["winget", "install", "--id", pkg, "-e", "--silent",
                                  "--accept-package-agreements", "--accept-source-agreements"])
        windows_refresh_path()
        exe = "git" if pkg == "Git.Git" else "ffmpeg"
        if shutil.which(exe) or res.returncode == 0:
            ok(f"{name} installed")
        else:
            problem(f"Could not install {name}. Install it from winget or its website and run setup again.")


def mac_requirements(args):
    step("System requirements (macOS)")
    if subprocess.run(["xcode-select", "-p"], capture_output=True).returncode != 0:
        say("    Apple's Command Line Tools (includes git) are missing; opening their installer...")
        subprocess.run(["xcode-select", "--install"], capture_output=True)
        problem("Finish installing Apple's Command Line Tools in the window that opened, then run setup again")
    else:
        ok("git (Command Line Tools) is present")
    if shutil.which("ffmpeg"):
        ok("ffmpeg is present")
    elif shutil.which("brew"):
        if run(["brew", "install", "ffmpeg"], check=False).returncode == 0:
            ok("ffmpeg installed")
        else:
            warn("Could not install ffmpeg; video export will use the built-in encoder instead.")
    else:
        warn("ffmpeg not found (optional: video export uses a built-in encoder). "
             "To add it, install Homebrew (https://brew.sh) and run:  brew install ffmpeg")


def system_requirements(args, resources, camera_rule=None):
    if IS_LINUX:
        linux_admin_step(args, resources.parent if resources else None, camera_rule)
    elif IS_WIN:
        windows_requirements(args)
    elif IS_MAC:
        mac_requirements(args)


# --------------------------------------------------------------------------------------
# PATH for the app's runtime (sidecar needs `node`, skills need `uv`)
# --------------------------------------------------------------------------------------
def windows_add_user_path(dirs):
    import winreg  # noqa: PLC0415
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0,
                        winreg.KEY_READ | winreg.KEY_WRITE) as key:
        try:
            current, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            current, kind = "", winreg.REG_EXPAND_SZ
        parts = [p for p in current.split(";") if p]
        changed = False
        for d in dirs:
            if str(d).lower() not in (p.lower() for p in parts):
                parts.append(str(d))
                changed = True
        if changed:
            winreg.SetValueEx(key, "Path", 0, kind, ";".join(parts))
    if changed:
        import ctypes  # noqa: PLC0415
        ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x1A, 0, "Environment", 2, 5000, None)
    return changed


def expose_runtime_tools(node, uv):
    if IS_WIN:
        dirs = [node.bin_dir] + ([Path(uv).parent] if uv else [])
        if windows_add_user_path(dirs):
            ok("Added Node.js and uv to your user PATH")
    elif IS_MAC:
        # Apps started from the Dock do not see shell PATH changes.
        target = Path("/usr/local/bin")
        if shutil.which("node", path="/usr/local/bin:/opt/homebrew/bin:/usr/bin"):
            return
        if os.access(target, os.W_OK):
            for tool in ("node", "npm", "npx"):
                link = target / tool
                if not link.exists():
                    link.symlink_to(node.bin_dir / tool)
            ok("Linked node into /usr/local/bin for Antigravity")
        else:
            warn("Antigravity's MuJoCo Studio sidecar needs `node`. Install Node.js 22 from "
                 "https://nodejs.org (the macOS installer) if the sidecar does not start.")



# --------------------------------------------------------------------------------------
# Cameras (Linux): auto-tune USB cameras for robot vision and re-apply on plug-in
# --------------------------------------------------------------------------------------
def _plugin_cameras(py, env):
    """{device: (name, has_profile)} for plug-in USB cameras (built-in laptop cameras excluded)."""
    out = subprocess.run(py + ["list"], env=env, capture_output=True, text=True).stdout
    cams = {}
    for line in out.splitlines():
        parts = line.split()
        if line.startswith(("/dev/video", "usb:")) and "[plug-in]" in line:
            cams[parts[0]] = (" ".join(parts[2:-2]), line.endswith("profile: yes"))
    return cams


def _wait_for_new_camera(py, env, before, seconds=40):
    """Poll until a plug-in camera appears that was not in `before`; return its device or None."""
    for _ in range(seconds * 2):
        now = _plugin_cameras(py, env)
        new = [d for d in now if d not in before]
        if new:
            time.sleep(2)  # let it finish starting up
            return new[0]
        time.sleep(0.5)
    return None


def _ask(prompt):
    try:
        return input(f"    {prompt}").strip().lower()
    except EOFError:
        return ""


def choose_cameras(args, py, env):
    """Find the workspace camera(s), asking the user only when it is not obvious."""
    cams = _plugin_cameras(py, env)
    interactive = sys.stdin.isatty() and not args.yes
    if not interactive:
        return list(cams)
    if not cams:
        say("    No USB camera found.")
        if _ask("Plug in the camera that looks at your workspace, then press Enter "
                "(or type s and Enter to skip): ") == "s":
            return []
        dev = _wait_for_new_camera(py, env, set())
        if not dev:
            warn("No camera appeared. It will be tuned automatically whenever you plug it in.")
            return []
        ok(f"Found {_plugin_cameras(py, env).get(dev, ('camera',))[0]} at {dev}")
        return [dev]
    if len(cams) == 1:
        return list(cams)
    say(f"    {len(cams)} USB cameras are connected:")
    for dev, (name, _) in cams.items():
        say(f"      {dev}  {name}")
    say("    Let's find the one that looks at your workspace.")
    if _ask("UNPLUG that camera, then press Enter (or type a to tune all of them): ") == "a":
        return list(cams)
    after = _plugin_cameras(py, env)
    gone = [d for d in cams if d not in after]
    if len(gone) != 1:
        warn("Could not tell which camera was unplugged; tuning all USB cameras instead.")
        say("    Plug the camera back in now.")
        _wait_for_new_camera(py, env, after, seconds=30)
        return list(_plugin_cameras(py, env))
    say("    Got it. Now plug it back in.")
    dev = _wait_for_new_camera(py, env, after)
    if not dev:
        warn("The camera did not come back. It will be tuned automatically when you plug it in.")
        return []
    ok(f"Workspace camera: {_plugin_cameras(py, env).get(dev, ('camera',))[0]} at {dev}")
    return [dev]


def prepare_camera_tuner(tools):
    """Put camera_tune.py in place; return the udev rule text it needs (or None on failure)."""
    target = tools / "camera_tune.py"
    local = Path(__file__).resolve().parent / "camera_tune.py"
    try:
        if local.exists():
            shutil.copyfile(local, target)
        else:
            target.write_bytes(fetch(f"{SETUP_REPO_RAW}/camera_tune.py"))
        return subprocess.run([sys.executable, str(target), "rule"], capture_output=True,
                              text=True, check=True).stdout
    except (OSError, urllib.error.URLError, subprocess.CalledProcessError) as e:
        problem(f"Could not get the camera tuner ({e})")
        return None


def setup_cameras(args, tools, uv):
    step("Camera tuning (USB cameras for robot vision)")
    target = tools / "camera_tune.py"
    if not target.exists():
        return
    py = [sys.executable, str(target)]
    env = dict(os.environ)
    if uv:
        env["PATH"] = os.pathsep.join([str(Path(uv).parent), env.get("PATH", "")])
        # Download OpenCV (and on macOS the USB library) now, so tuning a newly plugged-in camera
        # later works offline and does not have to download it silently in the background.
        deps = ["opencv-python-headless", "numpy"] + (["pyusb", "libusb-package"] if IS_MAC else [])
        subprocess.run([str(uv), "run", "--quiet", "--no-project", "--python", "3.12"]
                       + [a for d in deps for a in ("--with", d)] + ["python", "-c", "import cv2"],
                       env=env, capture_output=True)
    if IS_MAC and not uv:
        problem("Camera tuning needs uv, which could not be installed. Run setup again.")
        return
    if IS_MAC:
        say("    macOS may ask whether Terminal can use the camera: click OK / Allow.")
    if IS_LINUX and not shutil.which("v4l2-ctl"):
        # Needs v4l-utils from the final command; the camera is tuned automatically right after it.
        subprocess.run(py + ["install", "--no-rule"], env=env, capture_output=True)
        say("    Cameras will be tuned automatically after you run the final command below.")
        return

    # While setup handles cameras, the plug-in rule must not tune the same camera at once.
    busy = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "camera-tune" / ".setup-active"
    busy.parent.mkdir(parents=True, exist_ok=True)
    busy.write_text(str(os.getpid()))
    try:
        chosen = choose_cameras(args, py, env)
        cams = _plugin_cameras(py, env)
        for dev in chosen:
            name, has_profile = cams.get(dev, (dev, False))
            if has_profile and not args.retune_cameras:
                subprocess.run(py + ["apply", "--device", dev, "--adapt"], env=env, capture_output=True)
                ok(f"{dev}: earlier tuning applied and brightness checked ({name})")
                continue
            say(f"    Tuning {dev} ({name}): keep it still, pointed at your workspace, lights on ...")
            if subprocess.run(py + ["tune", "--device", dev], env=env).returncode != 0:
                problem(f"{dev} could not be tuned. Close apps using the camera, then run:  "
                        f"python3 {target} tune --device {dev}")
    finally:
        busy.unlink(missing_ok=True)

    if subprocess.run(py + ["install", "--no-rule"], env=env).returncode == 0:
        if IS_MAC:
            # Background helpers get no camera access on macOS, so they re-apply but cannot measure.
            ok("From now on, the tuning is re-applied whenever the camera is plugged in")
            NOTES.append(f"Using a different camera? Tune it once:  python3 {target} tune")
        else:
            ok("From now on, cameras are tuned automatically whenever they are plugged in")
    else:
        problem("Could not set up automatic camera tuning (see the output above)")
    NOTES.append(f"Camera moved or lighting changed a lot? Re-tune:  python3 {target} tune")


# --------------------------------------------------------------------------------------
# Verification and launch
# --------------------------------------------------------------------------------------
def verify(resources, addon_repo, node, robotics_dir):
    step("Checking the result")
    if resources:
        asar = resources / "app.asar"
        if addon_repo:
            data = asar.read_bytes()
            if b"Custom Models" in data and b"custom_models" in data:
                ok("Add-on code is present in the app")
            else:
                problem("Add-on code was NOT found in the app")
            if IS_MAC:
                sig = subprocess.run(["codesign", "--verify", "--deep", "--strict", str(resources.parent.parent)],
                                     capture_output=True, text=True)
                if sig.returncode == 0:
                    ok("Add-on copy is correctly signed")
                else:
                    problem(f"The add-on copy's signature is not valid: {sig.stderr.strip()}")
            elif "CHECK PASSED" in (run_deploy(node, addon_repo, ["--check"], resources).stdout or ""):
                ok("Add-on compatibility check passes")
            else:
                problem("Add-on compatibility check failed after installing")
        else:
            ok(f"App present: {asar}")
    if robotics_dir:
        skills = sorted(p.name for p in (robotics_dir / "skills").iterdir() if p.is_dir())
        if (robotics_dir / "plugin.json").exists() and skills:
            ok(f"Robotics plugin has {len(skills)} skills")
        else:
            problem("Robotics plugin files are incomplete")


def launch(resources, launcher, node, uv):
    step("Starting Antigravity")
    env = node.env([Path(uv).parent] if uv else [])
    try:
        if IS_LINUX:
            target = [str(launcher)] if launcher else [str(resources.parent / "antigravity")]
            subprocess.Popen(target, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True, cwd=str(HOME), env=env)
        elif IS_MAC:
            subprocess.Popen(["open", str(resources.parent.parent)], env=env)
        else:
            subprocess.Popen([str(resources.parent / "Antigravity.exe")],
                             creationflags=0x00000008 | 0x00000200, cwd=str(HOME), env=env)
        ok("Antigravity started")
    except OSError as e:
        warn(f"Could not start Antigravity automatically: {e}")


# --------------------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Install Antigravity + custom-models add-on + Robotics plugin.")
    ap.add_argument("--yes", "-y", action="store_true",
                    help="answer yes to every question (e.g. closing Antigravity)")
    ap.add_argument("--app-dir", help="(Linux) where the app is / should be installed")
    ap.add_argument("--latest-app", action="store_true", help="install Google's newest app build (untested)")
    ap.add_argument("--reinstall-app", action="store_true", help="reinstall the app even if present")
    ap.add_argument("--addon-ref", default=ADDON_REF, help="git commit/branch of antigravity-add-model")
    ap.add_argument("--skip-app", action="store_true")
    ap.add_argument("--skip-addon", action="store_true")
    ap.add_argument("--skip-robotics", action="store_true")
    ap.add_argument("--skip-uv", action="store_true")
    ap.add_argument("--skip-cameras", action="store_true", help="(Linux, macOS) do not set up camera tuning")
    ap.add_argument("--retune-cameras", action="store_true",
                    help="(Linux, macOS) tune connected cameras again even if they already have a profile")
    ap.add_argument("--robot-arm", action="store_true",
                    help="(Linux) also allow using a real robot arm over USB (e.g. SO-101)")
    ap.add_argument("--no-launch", action="store_true")
    ap.add_argument("--restore-addon", action="store_true", help="remove the add-on and exit")
    args = ap.parse_args()

    if sys.version_info < (3, 8):
        raise SetupError("Python 3.8 or newer is required.")
    system, arch = os_arch()
    say(f"Antigravity setup  |  {system}-{arch}  |  Python {platform.python_version()}")
    tools = tools_dir()
    say(f"Setup files: {tools}")
    if not args.restore_addon:
        check_disk_space(tools)
    check_https(args)

    node = ensure_node(tools, system, arch)

    if args.restore_addon:
        resources = find_installed_app(args)
        if not resources:
            raise SetupError("Antigravity was not found.")
        restore_addon(node, tools, resources, args.yes)
        return 0

    resources = None
    if args.skip_app:
        resources = find_installed_app(args)
        if not resources and not args.skip_addon:
            raise SetupError("--skip-app was given but no installed Antigravity was found.")
    else:
        resources = ensure_app(args, system, arch)

    cameras = (IS_LINUX or IS_MAC) and not args.skip_cameras
    camera_rule = (prepare_camera_tuner(tools) or None) if cameras else None
    system_requirements(args, resources, camera_rule)
    uv = None if args.skip_uv else ensure_uv()

    launcher = None
    if IS_LINUX and resources:
        launcher = write_linux_launcher(resources.parent, node, uv)
    expose_runtime_tools(node, uv)

    addon_repo = None if args.skip_addon else install_addon(args, node, tools, resources)
    if IS_MAC and addon_repo:
        resources = resources_of(mac_clone_path()) or resources  # verify and open the add-on copy
    robotics_dir = None if args.skip_robotics else install_robotics(args)
    if cameras:
        setup_cameras(args, tools, uv)

    verify(resources, addon_repo, node, robotics_dir)

    if resources and not args.no_launch and not ADMIN["app_blocked"]:
        launch(resources, launcher, node, uv)

    say("\n" + "=" * 70)
    if PROBLEMS:
        say(f"Setup finished, but {len(PROBLEMS)} part(s) did not complete:")
        for msg in PROBLEMS:
            say(f"  - {msg}")
        say("Running setup again is safe: it reuses what is already installed.")
    elif ADMIN["commands"]:
        say("Almost done. Everything is installed except one last step (below).")
    else:
        say("Setup complete. Everything is installed.")
    say("""
In Antigravity:
  * Sign in with your Google account (first start only).
  * Try the Robotics plugin: "Generate a pelican riding a bicycle simulation in MuJoCo."
  * Optional: add other AI models in Settings -> Models & Usage -> Custom Models.""")
    for msg in NOTES:
        say(f"  * {msg}")
    say("=" * 70)
    if ADMIN["commands"]:
        script = write_finish_script(tools, ADMIN["reasons"], ADMIN["commands"], ADMIN["camera_rule"])
        say("\nONE LAST STEP: copy this command into the terminal and press Enter.")
        say("It asks for your computer password, because it changes system settings.\n")
        say(f"    sudo sh {script}\n")
        say("It will only:")
        for r in ADMIN["reasons"]:
            say(f"  - {r}")
        say(f"\n(To read exactly what it runs first:  cat {script} )")
        if ADMIN["app_blocked"]:
            say("After it finishes, open Antigravity from the applications menu.")
        say("")
    return 1 if PROBLEMS else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SetupError as e:
        say(f"\n[ERROR] {e}")
        sys.exit(1)
    except urllib.error.URLError as e:
        if _is_cert_error(e):
            say("\n[ERROR] A secure download failed because security certificates are missing. "
                "Install your system's 'ca-certificates' package and run setup again.")
        else:
            say(f"\n[ERROR] Could not download a file ({e.reason}). "
                "Check your internet connection and run setup again.")
        sys.exit(1)
    except KeyboardInterrupt:
        say("\nCancelled.")
        sys.exit(130)
