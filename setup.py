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

Nothing needs admin rights except, on macOS, copying the app into /Applications
(it falls back to ~/Applications). Everything the script downloads comes from the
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
MUJOCO_REPO = "google-deepmind/mujoco"
MUJOCO_SKILLS = ["accelerated", "gui", "parity", "python", "rendering", "spec_editing", "studio", "deformables"]

NODE_MAJOR = 22
NODE_MIN = (22, 13, 0)
NODE_DIST = f"https://nodejs.org/dist/latest-v{NODE_MAJOR}.x/"

USER_AGENT = "antigravity-setup-script"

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
        except (OSError, urllib.error.URLError) as e:  # URLError, timeouts, SSL hiccups, resets
            if isinstance(e, urllib.error.HTTPError) and e.code < 500 and e.code != 429:
                raise
            if i == attempts - 1:
                raise
            time.sleep(2 * (i + 1))


def fetch(url, timeout=60):
    def once():
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as r:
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
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    h = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        last = 0.0
        while True:
            chunk = r.read(1024 * 1024)
            if not chunk:
                break
            f.write(chunk)
            h.update(chunk)
            done += len(chunk)
            now = time.time()
            if total and now - last > 0.5 and sys.stdout.isatty():
                last = now
                print(f"\r    downloading {dest.name}: {done * 100 // total:3d}% "
                      f"({done // 1048576} / {total // 1048576} MB)", end="", flush=True)
    print(f"\r    downloaded {dest.name} ({done // 1048576} MB)                              ", flush=True)
    size = tmp.stat().st_size
    if total and size != total:
        tmp.unlink()
        raise IncompleteDownload(f"Download of {url} was incomplete ({size} of {total} bytes).")
    if expected_size and size != expected_size:
        tmp.unlink()
        raise SetupError(f"Downloaded file has an unexpected size: {url}")
    if sha256 and h.hexdigest() != sha256:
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


def ensure_uv():
    step("uv (runs the Python code that the Robotics skills generate)")
    found = shutil.which("uv") or next((str(c) for c in uv_candidates() if c.exists()), None)
    if found:
        ok(f"uv already installed: {found}")
        return Path(found)
    with tempfile.TemporaryDirectory() as tmp:
        if IS_WIN:
            script = download("https://astral.sh/uv/install.ps1", Path(tmp) / "install.ps1")
            run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script])
        else:
            script = download("https://astral.sh/uv/install.sh", Path(tmp) / "install.sh")
            run(["sh", script])
    found = shutil.which("uv") or next((str(c) for c in uv_candidates() if c.exists()), None)
    if not found:
        raise SetupError("uv installation finished but uv was not found.")
    ok(f"uv installed: {found}")
    return Path(found)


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


def linux_sandbox_check(app_root):
    """Ubuntu 23.10+ blocks Chromium's user-namespace sandbox for unconfined apps."""
    try:
        restricted = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns").read_text().strip() == "1"
    except OSError:
        restricted = False
    sandbox = app_root / "chrome-sandbox"
    if not restricted or not sandbox.exists():
        return
    st = sandbox.stat()
    if st.st_uid == 0 and st.st_mode & stat.S_ISUID:
        return
    warn("This Linux restricts unprivileged sandboxes (Ubuntu 23.10+). Antigravity needs its")
    warn("chrome-sandbox helper to be owned by root. Asking for your password once (sudo):")
    try:
        run(["sudo", "chown", "root:root", sandbox])
        run(["sudo", "chmod", "4755", sandbox])
        ok("Sandbox helper configured")
    except SetupError:
        warn(f"Could not configure it. If Antigravity does not start, run:\n"
             f"      sudo chown root:root '{sandbox}' && sudo chmod 4755 '{sandbox}'")


# --------------------------------------------------------------------------------------
# antigravity-add-model add-on
# --------------------------------------------------------------------------------------
def run_deploy(node, repo, extra_args, resources):
    """Run the add-on installer with a 022 umask (it compares file modes of its backup)."""
    cmd = [node.node, repo / "scripts" / "deploy.mjs", "--resources", resources] + extra_args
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
            res = run_deploy(node, addon_repo, ["--check"], resources)
            if "CHECK PASSED" in (res.stdout or ""):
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
    ap.add_argument("--yes", "-y", action="store_true", help="do not ask before closing Antigravity")
    ap.add_argument("--app-dir", help="(Linux) where the app is / should be installed")
    ap.add_argument("--latest-app", action="store_true", help="install Google's newest app build (untested)")
    ap.add_argument("--reinstall-app", action="store_true", help="reinstall the app even if present")
    ap.add_argument("--addon-ref", default=ADDON_REF, help="git commit/branch of antigravity-add-model")
    ap.add_argument("--skip-app", action="store_true")
    ap.add_argument("--skip-addon", action="store_true")
    ap.add_argument("--skip-robotics", action="store_true")
    ap.add_argument("--skip-uv", action="store_true")
    ap.add_argument("--no-launch", action="store_true")
    ap.add_argument("--restore-addon", action="store_true", help="remove the add-on and exit")
    args = ap.parse_args()

    if sys.version_info < (3, 8):
        raise SetupError("Python 3.8 or newer is required.")
    system, arch = os_arch()
    say(f"Antigravity setup  |  {system}-{arch}  |  Python {platform.python_version()}")
    tools = tools_dir()
    say(f"Setup files: {tools}")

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

    uv = None if args.skip_uv else ensure_uv()

    launcher = None
    if IS_LINUX and resources:
        linux_sandbox_check(resources.parent)
        launcher = write_linux_launcher(resources.parent, node, uv)
    expose_runtime_tools(node, uv)

    addon_repo = None if args.skip_addon else install_addon(args, node, tools, resources)
    robotics_dir = None if args.skip_robotics else install_robotics(args)

    verify(resources, addon_repo, node, robotics_dir)

    if resources and not args.no_launch:
        launch(resources, launcher, node, uv)

    say("\n" + "=" * 70)
    if PROBLEMS:
        say(f"Setup finished, but {len(PROBLEMS)} part(s) did not complete:")
        for msg in PROBLEMS:
            say(f"  - {msg}")
        say("Running setup again is safe: it reuses what is already installed.")
    else:
        say("Setup complete. Everything is installed.")
    say("""
Next steps inside Antigravity:
  * Sign in with your Google account (first start only).
  * Custom models: Settings -> Models & Usage -> Custom Models -> Add model,
    then pick the model in the chat's model dropdown.
  * Robotics: try "Generate a pelican riding a bicycle simulation in MuJoCo."
    Skills that call Gemini perception need GEMINI_API_KEY set in your environment.

After Antigravity updates itself, run this setup again to re-apply the add-on
(it keeps the installed app and only re-patches it). To remove the add-on:  setup.py --restore-addon""")
    say("=" * 70)
    return 1 if PROBLEMS else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SetupError as e:
        say(f"\n[ERROR] {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        say("\nCancelled.")
        sys.exit(130)
