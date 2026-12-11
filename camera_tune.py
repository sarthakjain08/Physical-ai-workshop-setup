#!/usr/bin/env python3
"""
Automatic camera tuning for robot vision (Linux, any USB/UVC camera).

Uses V4L2 controls (through `v4l2-ctl`) and measurements of real frames to make the
picture consistent and detection-friendly:

  * mains-light flicker: detects 50 Hz vs 60 Hz lighting and sets power_line_frequency,
  * exposure: fixed (not auto) and a whole multiple of the flicker period, so there are
    no rolling bands and brightness does not jump when the arm or a hand moves,
  * gain: just enough to reach a mid-grey average brightness without clipping,
  * white balance: fixed if the camera's fixed setting is neutral, otherwise automatic,
  * everything else (saturation, hue, contrast, gamma, sharpness...) back to the
    manufacturer's defaults, which are the most faithful colours.

The result is saved as a profile per camera model and re-applied automatically whenever
the camera is plugged in (see `install`).

Usage:
    python3 camera_tune.py list                 # cameras and whether they have a profile
    python3 camera_tune.py tune [--device /dev/video2]   # tune one or all cameras
    python3 camera_tune.py apply [--device /dev/video2] [--tune-missing]
    python3 camera_tune.py reset [--device /dev/video2]  # back to manufacturer defaults
    python3 camera_tune.py install              # auto-apply on plug-in (asks for sudo once)

Tuning needs OpenCV + NumPy; if they are missing the script re-runs itself through `uv`.
Close apps that show the camera (Cheese, browser tabs, video calls) before tuning.
"""

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "camera-tune"
PROFILE_DIR = CONFIG_DIR / "profiles"
TARGET_MEAN = 120           # mid-grey average brightness (0-255)
MAX_EXPOSURE_PERIODS = 3    # longest exposure = 3 flicker periods (~30 ms): limits motion blur
MAX_GAIN_FRACTION = 0.7     # never use the top 30% of the gain range (too noisy)
CAPTURE_SIZE = (1280, 720)
UNIT_NAME = "camera-tune@.service"
LOGIN_UNIT = "camera-tune-login.service"
UDEV_RULE = "/etc/udev/rules.d/70-camera-tune.rules"
UDEV_RULE_TEXT = ('ACTION=="add", SUBSYSTEM=="video4linux", ENV{ID_V4L_CAPABILITIES}=="*:capture:*", '
                  'TAG+="systemd", ENV{SYSTEMD_USER_WANTS}+="camera-tune@%k.service"\n')


def log(msg):
    print(msg, flush=True)


# ------------------------------------------------------------------ v4l2 helpers
def v4l2(*args, check=True):
    res = subprocess.run(["v4l2-ctl", *args], capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"v4l2-ctl {' '.join(args)}: {res.stderr.strip()}")
    return res.stdout


def capture_devices():
    """Video nodes that can capture frames (skips metadata nodes)."""
    devs = []
    for dev in sorted(glob.glob("/dev/video*"), key=lambda d: int(re.sub(r"\D", "", d) or 0)):
        info = v4l2("-d", dev, "--info", check=False)
        m = re.search(r"Device Caps\s*:\s*0x([0-9a-f]+)", info)
        if m and int(m.group(1), 16) & 0x1:  # V4L2_CAP_VIDEO_CAPTURE
            devs.append(dev)
    return devs


def is_builtin(dev):
    """Laptop/monitor cameras report their USB port as 'fixed'; plug-in cameras as 'removable'."""
    try:
        node = Path(os.path.realpath(f"/sys/class/video4linux/{Path(dev).name}/device"))
        return (node.parent / "removable").read_text().strip() == "fixed"
    except OSError:
        return False


def udev_props(dev):
    out = subprocess.run(["udevadm", "info", "-q", "property", "-n", dev],
                         capture_output=True, text=True).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def camera_key(dev):
    p = udev_props(dev)
    raw = "{}_{}_{}".format(p.get("ID_VENDOR_ID", "0000"), p.get("ID_MODEL_ID", "0000"),
                            p.get("ID_SERIAL_SHORT") or p.get("ID_SERIAL") or "noserial")
    return re.sub(r"[^A-Za-z0-9_.-]", "_", raw)


def camera_name(dev):
    p = udev_props(dev)
    return p.get("ID_V4L_PRODUCT") or p.get("ID_MODEL") or dev


def read_controls(dev):
    """{name: {type, min, max, default, value, inactive}}"""
    ctrls = {}
    for line in v4l2("-d", dev, "--list-ctrls").splitlines():
        m = re.match(r"\s*(\w+)\s+0x[0-9a-f]+\s+\((\w+)\)\s*:\s*(.*)", line)
        if not m:
            continue
        name, typ, rest = m.groups()
        c = {"type": typ, "inactive": "inactive" in rest}
        for k in ("min", "max", "default", "value", "step"):
            mm = re.search(rf"\b{k}=(-?\d+)", rest)
            if mm:
                c[k] = int(mm.group(1))
        ctrls[name] = c
    return ctrls


def set_ctrl(dev, **values):
    for name, val in values.items():
        v4l2("-d", dev, f"--set-ctrl={name}={int(val)}", check=False)


# Order matters: automatic modes must be switched off before their manual values apply.
APPLY_ORDER = ["power_line_frequency", "white_balance_automatic", "white_balance_temperature",
               "auto_exposure", "exposure_dynamic_framerate", "exposure_time_absolute", "gain"]


def apply_values(dev, values):
    ordered = [k for k in APPLY_ORDER if k in values] + [k for k in values if k not in APPLY_ORDER]
    for k in ordered:
        set_ctrl(dev, **{k: values[k]})


def reset_defaults(dev, ctrls):
    skip = {"exposure_time_absolute", "white_balance_temperature", "focus_absolute"}
    vals = {n: c["default"] for n, c in ctrls.items()
            if "default" in c and n not in skip and c["type"] in ("int", "bool", "menu")}
    apply_values(dev, vals)
    return vals


# ------------------------------------------------------------------ capture
class Camera:
    def __init__(self, dev):
        import cv2  # noqa: PLC0415
        self.cv2 = cv2
        idx = int(re.sub(r"\D", "", dev))
        self.cap = cv2.VideoCapture(idx, cv2.CAP_V4L2)
        if not self.cap.isOpened():
            raise RuntimeError(f"{dev} is busy or cannot be opened. Close apps that use the camera "
                               "(Cheese, browser tabs, video calls) and try again.")
        self.cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, CAPTURE_SIZE[0])
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, CAPTURE_SIZE[1])
        ok, _ = self.cap.read()
        if not ok:
            self.release()
            raise RuntimeError(f"{dev} opened but returned no picture.")

    def frames(self, n=1, settle=6):
        for _ in range(settle):  # let new control values take effect
            self.cap.read()
        out = []
        for _ in range(n):
            ok, f = self.cap.read()
            if ok:
                out.append(f)
        if not out:
            raise RuntimeError("The camera stopped sending pictures.")
        return out

    def release(self):
        self.cap.release()


class PipeWireCamera:
    """Reads frames through PipeWire when another app (Cheese, a browser...) holds the camera."""

    def __init__(self, dev):
        import cv2  # noqa: PLC0415
        import numpy as np  # noqa: PLC0415
        self.cv2, self.np = cv2, np
        node = self._node_for(dev)
        if node is None or not shutil.which("gst-launch-1.0"):
            raise RuntimeError("busy")
        self.w, self.h = CAPTURE_SIZE
        self.size = self.w * self.h * 3
        self.proc = subprocess.Popen(
            ["gst-launch-1.0", "-q", "pipewiresrc", f"path={node}", "!", "videoconvert", "!",
             "videoscale", "!", f"video/x-raw,format=BGR,width={self.w},height={self.h}", "!",
             "fdsink", "fd=1", "sync=false"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.frames(1, settle=2)

    @staticmethod
    def _node_for(dev):
        path = udev_props(dev).get("ID_PATH", "").replace(":", "_")
        try:
            data = json.loads(subprocess.run(["pw-dump"], capture_output=True, text=True).stdout)
        except (OSError, ValueError):
            return None
        for o in data:
            p = (o.get("info") or {}).get("props") or {}
            if p.get("media.class") == "Video/Source" and path and path in str(p.get("node.name", "")):
                return o["id"]
        return None

    def _read(self):
        buf = b""
        while len(buf) < self.size:
            chunk = self.proc.stdout.read(self.size - len(buf))
            if not chunk:
                raise RuntimeError("PipeWire stopped sending pictures.")
            buf += chunk
        return self.np.frombuffer(buf, self.np.uint8).reshape(self.h, self.w, 3).copy()

    def frames(self, n=1, settle=6):
        for _ in range(settle + 2):
            self._read()
        return [self._read() for _ in range(n)]

    def release(self):
        self.proc.kill()
        self.proc.wait()


def open_camera(dev):
    try:
        return Camera(dev)
    except RuntimeError as direct_error:
        try:
            cam = PipeWireCamera(dev)
            log("    (camera is in use by another app; reading it through PipeWire)")
            return cam
        except Exception:  # noqa: BLE001
            raise direct_error from None


def gray_stats(cam, frame):
    import numpy as np  # noqa: PLC0415
    g = cam.cv2.cvtColor(frame, cam.cv2.COLOR_BGR2GRAY)
    return float(g.mean()), float(np.mean(g >= 250) * 100)


def band_scores(cam, frames):
    """Horizontal flicker bands. Returns (spatial, temporal):
    spatial  = row-brightness detail in each frame (includes the scene itself),
    temporal = how much that detail changes between consecutive frames (scene cancels out;
               50 Hz bands drift between frames at 30 fps, so this is the reliable signal)."""
    import numpy as np  # noqa: PLC0415
    profiles = []
    for f in frames:
        g = cam.cv2.cvtColor(f, cam.cv2.COLOR_BGR2GRAY).astype(np.float32)
        rows = g.mean(axis=1)
        k = max(3, len(rows) // 12) | 1
        profiles.append((rows - np.convolve(rows, np.ones(k) / k, mode="same")) / max(rows.mean(), 1.0))
    edge = len(profiles[0]) // 12
    p = np.array(profiles)[:, edge:-edge]
    return float(np.mean(np.std(p, axis=1))), float(np.mean(np.std(np.diff(p, axis=0), axis=1)))


def colour_ratios(cam, frame):
    """(B/G, R/G) of the brightest 15% of the picture."""
    import numpy as np  # noqa: PLC0415
    g = cam.cv2.cvtColor(frame, cam.cv2.COLOR_BGR2GRAY)
    m = g >= np.percentile(g, 85)
    b, gg, r = (float(frame[:, :, i][m].astype(np.float32).mean()) for i in range(3))
    return b / max(gg, 1.0), r / max(gg, 1.0)


# ------------------------------------------------------------------ tuning steps
def guess_mains_hz():
    """Fallback when the lights do not flicker measurably: guess from the time zone."""
    tz = os.environ.get("TZ", "")
    if not tz:
        try:
            tz = os.path.realpath("/etc/localtime").split("zoneinfo/")[-1]
        except OSError:
            tz = ""
    fifty_in_americas = ("Argentina", "Santiago", "Montevideo", "Asuncion", "La_Paz", "Punta_Arenas")
    if tz.startswith("America/") and not any(x in tz for x in fifty_in_americas):
        return 60
    if tz in ("Asia/Taipei", "Asia/Seoul", "Asia/Manila", "Asia/Riyadh", "Pacific/Honolulu", "Pacific/Guam"):
        return 60
    return 50


def exposure_for(hz, periods=1):
    """exposure_time_absolute is in 100 µs units; one flicker period is 1/(2*hz) s."""
    return round(periods * 10000 / (2 * hz))


def detect_flicker(dev, cam, ctrls):
    """50 Hz or 60 Hz mains lighting?

    Exposures of exactly one flicker period (10 ms for 50 Hz, 8.33 ms for 60 Hz) cancel the
    flicker; a very short exposure shows it strongly. 50 Hz bands drift between frames at
    30 fps (temporal score); 60 Hz bands stand still at 30 fps, so they show up as extra
    row detail (spatial score) at the short exposure.
    """
    gain = ctrls.get("gain")
    exp_min = ctrls["exposure_time_absolute"]["min"]

    def scores(exp, gain_fraction):
        set_ctrl(dev, exposure_time_absolute=max(exp, exp_min))
        if gain:
            set_ctrl(dev, gain=int(gain["min"] + gain_fraction * (gain["max"] - gain["min"])))
        return band_scores(cam, cam.frames(10))

    s50, t50 = scores(exposure_for(50), 0.25)   # 10 ms: no 50 Hz flicker
    s60, t60 = scores(exposure_for(60), 0.30)   # 8.33 ms: no 60 Hz flicker
    ss, ts = scores(20, 0.70)                   # 2 ms: any flicker shows
    if ts > 3 * t50 and t60 > 1.5 * t50 and ts > 0.006:
        log(f"    lights flicker at 50 Hz (band drift {t50:.4f} at 10 ms vs {t60:.4f} at 8.3 ms)")
        return 50
    if ss > 1.3 * s60 and ss - s60 > 0.004:
        log(f"    lights flicker at 60 Hz (bands {ss:.4f} at 2 ms vs {s60:.4f} at 8.3 ms)")
        return 60
    hz = guess_mains_hz()
    log(f"    no measurable light flicker; using {hz} Hz for this region")
    return hz


def tune_exposure(dev, cam, ctrls, hz):
    exp_c, gain_c = ctrls["exposure_time_absolute"], ctrls.get("gain")
    gmin = gain_c["min"] if gain_c else 0
    gmax = int(gmin + MAX_GAIN_FRACTION * (gain_c["max"] - gmin)) if gain_c else 0

    def measure(exp, gain):
        set_ctrl(dev, exposure_time_absolute=exp, **({"gain": gain} if gain_c else {}))
        return gray_stats(cam, cam.frames(1)[0])

    # 1) shortest flicker-safe exposure that gets close to the target without gain
    exp = exposure_for(hz, 1)
    for k in range(1, MAX_EXPOSURE_PERIODS + 1):
        exp = min(exposure_for(hz, k), exp_c["max"])
        mean, _ = measure(exp, gmin)
        if mean >= 0.8 * TARGET_MEAN:
            break
    # 2) very bright scene: go below one period (flicker matters little in strong light)
    if mean > 1.3 * TARGET_MEAN and exp == exposure_for(hz, 1):
        lo, hi = exp_c["min"], exp
        for _ in range(7):
            mid = (lo + hi) // 2
            mean, _ = measure(mid, gmin)
            lo, hi = (mid, hi) if mean < TARGET_MEAN else (lo, mid)
        exp = hi
    # 3) fine-tune with gain
    gain = gmin
    if gain_c and mean < TARGET_MEAN:
        lo, hi = gmin, gmax
        for _ in range(7):
            mid = (lo + hi) // 2
            mean, _ = measure(exp, mid)
            lo, hi = (mid, hi) if mean < TARGET_MEAN else (lo, mid)
        gain = hi
    mean, clipped = measure(exp, gain)
    if clipped > 2.0 and gain_c and gain > gmin:  # protect highlights
        gain = max(gmin, int(gain * 0.8))
        mean, clipped = measure(exp, gain)
    log(f"    exposure {exp / 10:.1f} ms, gain {gain}: brightness {mean:.0f}/255, clipped {clipped:.1f}%")
    return exp, gain, mean


def camera_auto_is_better(dev, cam, manual_mean):
    """Some cheap cameras (often small wrist cameras) barely respond to manual exposure and gain.
    If manual settings cannot reach a good brightness, try the camera's own automatic exposure
    and keep whichever is closer to the target. Leaves the camera in the chosen mode."""
    if manual_mean >= 0.8 * TARGET_MEAN:
        return False
    manual = {k: read_controls(dev)[k]["value"] for k in ("exposure_time_absolute", "gain")
              if k in read_controls(dev)}
    set_ctrl(dev, auto_exposure=3)
    time.sleep(1.5)
    auto_mean, clipped = gray_stats(cam, cam.frames(1, settle=30)[0])
    if abs(auto_mean - TARGET_MEAN) < abs(manual_mean - TARGET_MEAN):
        log(f"    this camera's manual exposure is too weak (best {manual_mean:.0f}/255); "
            f"using its automatic exposure instead: brightness {auto_mean:.0f}/255, clipped {clipped:.1f}%")
        return True
    set_ctrl(dev, auto_exposure=1, **manual)
    return False


def tune_white_balance(dev, cam, ctrls):
    """Keep automatic white balance unless a fixed setting reproduces its colours.

    The camera's own automatic white balance is the reference. A fixed setting is only
    used if it matches that reference within 5% (fixed is steadier when the scene changes);
    many cheap webcams have no fixed setting that matches, so they stay automatic.
    """
    if "white_balance_automatic" not in ctrls:
        return {}
    set_ctrl(dev, white_balance_automatic=1)
    time.sleep(2)
    ref = colour_ratios(cam, cam.frames(1, settle=20)[0])
    temp_c = ctrls.get("white_balance_temperature")
    best = None
    if temp_c:
        set_ctrl(dev, white_balance_automatic=0)
        lo, hi = max(temp_c["min"], 2800), min(temp_c["max"], 6500)
        for t in range(lo, hi + 1, 300):
            set_ctrl(dev, white_balance_temperature=t)
            r = colour_ratios(cam, cam.frames(1, settle=8)[0])
            dist = abs(r[0] - ref[0]) + abs(r[1] - ref[1])
            if best is None or dist < best[1]:
                best = (t, dist)
    if best and best[1] < 0.05:
        log(f"    white balance fixed at {best[0]} K (matches automatic within {best[1] * 100:.0f}%)")
        set_ctrl(dev, white_balance_temperature=best[0])
        return {"white_balance_automatic": 0, "white_balance_temperature": best[0]}
    log("    white balance automatic" + (f" (closest fixed setting differs by {best[1] * 100:.0f}%)" if best else ""))
    set_ctrl(dev, white_balance_automatic=1)
    return {"white_balance_automatic": 1}


def tune(dev):
    log(f"\n==> Tuning {camera_name(dev)} ({dev})")
    ctrls = read_controls(dev)
    values = reset_defaults(dev, ctrls)
    cam = open_camera(dev)
    try:
        hz = 50
        if "power_line_frequency" in ctrls:
            manual = "auto_exposure" in ctrls and "exposure_time_absolute" in ctrls
            if manual:
                set_ctrl(dev, auto_exposure=1)
                if "exposure_dynamic_framerate" in ctrls:
                    set_ctrl(dev, exposure_dynamic_framerate=0)
                hz = detect_flicker(dev, cam, ctrls)
            else:
                hz = guess_mains_hz()
            values["power_line_frequency"] = 1 if hz == 50 else 2
            set_ctrl(dev, power_line_frequency=values["power_line_frequency"])
        if "auto_exposure" in ctrls and "exposure_time_absolute" in ctrls:
            values["auto_exposure"] = 1
            set_ctrl(dev, auto_exposure=1)
            if "exposure_dynamic_framerate" in ctrls:
                values["exposure_dynamic_framerate"] = 0
            exp, gain, mean = tune_exposure(dev, cam, ctrls, hz)
            if camera_auto_is_better(dev, cam, mean):
                values["auto_exposure"] = 3
                values.pop("exposure_dynamic_framerate", None)
            else:
                values["exposure_time_absolute"] = exp
                if "gain" in ctrls:
                    values["gain"] = gain
        else:
            log("    camera has no manual exposure; leaving exposure automatic")
        values.update(tune_white_balance(dev, cam, ctrls))
    finally:
        cam.release()
    apply_values(dev, values)
    profile = {"camera": camera_name(dev), "key": camera_key(dev), "mains_hz": hz,
               "tuned_at": time.strftime("%Y-%m-%d %H:%M:%S"), "controls": values}
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    path = PROFILE_DIR / f"{profile['key']}.json"
    path.write_text(json.dumps(profile, indent=2) + "\n")
    log(f"    [OK] tuned and saved: {path}")
    return profile


# ------------------------------------------------------------------ commands
def ensure_cv():
    """Re-run through uv with OpenCV + NumPy when they are not importable."""
    probe = subprocess.run([sys.executable, "-c", "import cv2, numpy"], capture_output=True)
    if probe.returncode == 0:
        return
    if os.environ.get("CAMERA_TUNE_UV"):
        sys.exit("OpenCV could not be loaded even through uv.")
    uv = shutil.which("uv") or str(Path.home() / ".local/bin/uv")
    if not Path(uv).exists():
        sys.exit("Tuning needs OpenCV. Install uv (https://docs.astral.sh/uv/) or: pip install opencv-python-headless")
    env = dict(os.environ, CAMERA_TUNE_UV="1")
    cmd = [uv, "run", "--quiet", "--no-project", "--python", "3.12", "--with", "opencv-python-headless",
           "--with", "numpy", "python", os.path.abspath(__file__)] + sys.argv[1:]
    sys.exit(subprocess.run(cmd, env=env).returncode)


def selected(args, include_builtin=True):
    if args.device:
        return [args.device]
    devs = [d for d in capture_devices() if include_builtin or not is_builtin(d)]
    if not devs:
        log("No cameras found." if include_builtin else "No plug-in cameras found (built-in cameras are skipped).")
    return devs


def cmd_list(args):
    for dev in capture_devices():
        prof = PROFILE_DIR / f"{camera_key(dev)}.json"
        kind = "built-in" if is_builtin(dev) else "plug-in"
        log(f"{dev}  [{kind}]  {camera_name(dev)}  profile: {'yes' if prof.exists() else 'no'}")


def cmd_tune(args):
    ensure_cv()
    failed = 0
    for dev in selected(args, include_builtin=False):
        try:
            tune(dev)
        except Exception as e:  # noqa: BLE001
            failed += 1
            log(f"    [PROBLEM] {dev}: {e}")
    return 1 if failed else 0


def setup_running():
    """setup.py is handling cameras right now (it tunes them itself)."""
    marker = CONFIG_DIR / ".setup-active"
    try:
        return time.time() - marker.stat().st_mtime < 15 * 60
    except OSError:
        return False


def cmd_apply(args):
    rc = 0
    if setup_running():
        args.tune_missing = args.adapt = False
    if args.adapt:
        ensure_cv()  # re-runs this command through uv if OpenCV is missing, so do it first
    for dev in selected(args):
        prof = PROFILE_DIR / f"{camera_key(dev)}.json"
        if prof.exists():
            profile = json.loads(prof.read_text())
            apply_values(dev, profile["controls"])
            log(f"{dev}: applied {prof.name}")
            if args.adapt and not is_builtin(dev):
                ensure_cv()
                try:
                    adapt_brightness(dev, profile, prof)
                except Exception as e:  # noqa: BLE001
                    log(f"{dev}: could not check brightness: {e}")
        elif args.tune_missing and (args.device and not is_builtin(dev)):
            time.sleep(2)  # let the camera finish starting up
            ensure_cv()
            try:
                tune(dev)
            except Exception as e:  # noqa: BLE001
                rc = 1
                log(f"{dev}: could not tune: {e}")
        else:
            log(f"{dev}: no profile yet (run: camera_tune.py tune --device {dev})")
    return rc


def adapt_brightness(dev, profile, prof_path):
    """Lighting changes during the day: re-adjust exposure/gain if the picture is now too dark or
    too bright. Flicker frequency and colour settings from the profile are kept."""
    ctrls = read_controls(dev)
    if "exposure_time_absolute" not in ctrls or profile["controls"].get("auto_exposure") != 1:
        return
    time.sleep(1)  # let a freshly plugged camera start up
    cam = open_camera(dev)
    try:
        mean, _ = gray_stats(cam, cam.frames(1, settle=10)[0])
        if 0.8 * TARGET_MEAN <= mean <= 1.25 * TARGET_MEAN:
            log(f"{dev}: brightness {mean:.0f}/255 is fine")
            return
        log(f"{dev}: brightness {mean:.0f}/255 is off (lighting changed); re-adjusting exposure")
        exp, gain, mean = tune_exposure(dev, cam, ctrls, profile.get("mains_hz", 50))
        if camera_auto_is_better(dev, cam, mean):
            for k in ("exposure_time_absolute", "gain", "exposure_dynamic_framerate"):
                profile["controls"].pop(k, None)
            profile["controls"]["auto_exposure"] = 3
            profile["adjusted_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            prof_path.write_text(json.dumps(profile, indent=2) + "\n")
            return
    finally:
        cam.release()
    profile["controls"]["exposure_time_absolute"] = exp
    if "gain" in ctrls:
        profile["controls"]["gain"] = gain
    profile["adjusted_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    prof_path.write_text(json.dumps(profile, indent=2) + "\n")


def cmd_reset(args):
    for dev in selected(args):
        reset_defaults(dev, read_controls(dev))
        set_ctrl(dev, auto_exposure=3, white_balance_automatic=1)
        log(f"{dev}: manufacturer defaults restored")
    return 0


def admin_prefix():
    """How to run a command as root: already root, cached/terminal sudo, or the desktop's password dialog."""
    if os.geteuid() == 0:
        return []
    if shutil.which("sudo") and subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0:
        return ["sudo"]
    if sys.stdin.isatty() and shutil.which("sudo"):
        return ["sudo"]
    if shutil.which("pkexec") and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return ["pkexec"]
    return None


def cmd_install(args):
    """Apply profiles automatically on plug-in and at login (user service + one udev rule)."""
    script = Path(__file__).resolve()
    units = Path.home() / ".config/systemd/user"
    units.mkdir(parents=True, exist_ok=True)
    path_env = f"{Path.home() / '.local/bin'}:/usr/local/bin:/usr/bin:/bin"
    (units / UNIT_NAME).write_text(
        "[Unit]\nDescription=Apply camera tuning to /dev/%I\n\n"
        "[Service]\nType=oneshot\n"
        f"Environment=PATH={path_env}\n"
        f"ExecStart=/usr/bin/python3 {script} apply --device /dev/%I --tune-missing --adapt\n")
    (units / LOGIN_UNIT).write_text(
        "[Unit]\nDescription=Apply camera tuning at login\n\n"
        "[Service]\nType=oneshot\n"
        f"Environment=PATH={path_env}\n"
        f"ExecStart=/usr/bin/python3 {script} apply --adapt\n\n"
        "[Install]\nWantedBy=default.target\n")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    subprocess.run(["systemctl", "--user", "enable", LOGIN_UNIT], check=False, capture_output=True)
    rule = UDEV_RULE_TEXT
    current = Path(UDEV_RULE).read_text() if Path(UDEV_RULE).exists() else ""
    if current != rule and not args.no_rule:
        log("Adding a system rule so cameras are tuned when plugged in (may ask for your password)...")
        sudo = admin_prefix()
        if sudo is None:
            log(f"Could not get administrator rights to write {UDEV_RULE}. Run this command in a terminal.")
            return 1
        # One elevated call, so the password is asked only once.
        res = subprocess.run(sudo + ["sh", "-c", f"cat > {UDEV_RULE} && udevadm control --reload-rules"],
                             input=rule, text=True)
        if res.returncode != 0:
            log(f"Could not write {UDEV_RULE}. Run this command again in a terminal.")
            return 1
    log("Camera tuning will be applied automatically when a camera is plugged in and at login.")
    return 0


def main():
    ap = argparse.ArgumentParser(description="Tune USB cameras for robot vision (Linux, V4L2).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("list", "tune", "apply", "reset", "install", "rule"):
        p = sub.add_parser(name)
        if name in ("tune", "apply", "reset"):
            p.add_argument("--device", help="e.g. /dev/video2 (default: all cameras)")
        if name == "install":
            p.add_argument("--no-rule", action="store_true",
                           help="only the per-user part (the system rule is added separately)")
        if name == "apply":
            p.add_argument("--tune-missing", action="store_true", help="tune cameras without a profile")
            p.add_argument("--adapt", action="store_true",
                           help="re-adjust exposure if the lighting changed since tuning")
    args = ap.parse_args()
    if not sys.platform.startswith("linux"):
        sys.exit("Camera tuning uses V4L2 and works on Linux only.")
    if args.cmd == "rule":  # the udev rule text, for setup.py's single administrator step
        sys.stdout.write(UDEV_RULE_TEXT)
        return 0
    if not shutil.which("v4l2-ctl"):
        sys.exit("v4l2-ctl is missing. Install it with:  sudo apt install v4l-utils")
    return {"list": cmd_list, "tune": cmd_tune, "apply": cmd_apply,
            "reset": cmd_reset, "install": cmd_install}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
