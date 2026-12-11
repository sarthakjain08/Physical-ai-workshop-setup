# Physical AI Workshop Setup

Get your computer ready for the Physical AI workshop with **one command**.

## Installation

### Linux

1. **Connect your USB camera** and point it at your workspace (skip this if you don't have one yet).
2. **Open a terminal** (press `Ctrl` + `Alt` + `T`), paste this command and press Enter:

   ```sh
   curl -fsSL https://raw.githubusercontent.com/sarthakjain08/Physical-ai-workshop-setup/main/install.sh | sh
   ```

   If it says `curl: command not found`, use this one instead:

   ```sh
   wget -qO- https://raw.githubusercontent.com/sarthakjain08/Physical-ai-workshop-setup/main/install.sh | sh
   ```

3. **Type your computer password if setup asks for it.** This only happens when your computer is missing something (setup lists exactly what first). Nothing appears on the screen while you type the password; that's normal, just press Enter.

If you have more than one USB camera, setup asks you to unplug and replug the one that looks at your workspace, so it knows which one to tune.

### Windows

1. **Open PowerShell** (search "PowerShell" in the Start menu) and paste this command:

   ```powershell
   irm https://raw.githubusercontent.com/sarthakjain08/Physical-ai-workshop-setup/main/install.ps1 | iex
   ```

   Prefer clicking? Download this repository (**Code → Download ZIP**), unzip it, and double-click **`install.bat`**. If Windows says "Windows protected your PC", click **More info → Run anyway**.

2. **Click "Yes"** if Windows asks for permission.

### macOS

Open **Terminal** and paste the same command as on Linux:

```sh
curl -fsSL https://raw.githubusercontent.com/sarthakjain08/Physical-ai-workshop-setup/main/install.sh | sh
```

On a Mac you get two apps: **Antigravity** (Google's official app, left unchanged) and **Antigravity (add-model)**, a copy with the custom models add-on. macOS doesn't allow changing the official app (its signature would break), so the add-on goes into the copy. Setup opens the copy for you. Later, find it with Spotlight or in the **Applications** folder inside your home folder. It has its own sign-in, so sign in once there too.

---

That's it. Setup takes about **5–10 minutes** and needs about **3 GB** of free space. When it's done you'll see:

```
Setup complete. Everything is installed.
```

Then Antigravity opens by itself. **Sign in with your Google account**, and you're ready.

**Good to know**
- **Save your work in Antigravity first** if it's open. Setup will ask before closing it.
- **Setup checks your computer first.** Anything that needs your password is done in one go, so you're asked at most once. If you skip it (press `Ctrl` + `C` at the password question), setup still finishes the rest and shows a single `sudo sh …` command to run later.
- **Cameras plugged in later** are tuned automatically the moment you connect them.
- **If something fails,** run the same command again. It's always safe and picks up where it left off.

---

## What gets installed

| | |
| --- | --- |
| **Google Antigravity** | The AI coding app used in the workshop |
| **Custom models add-on** | Lets you use other AI models in Antigravity: OpenAI, Anthropic, OpenRouter, Groq, Ollama, LM Studio and more |
| **Robotics plugin** by Google DeepMind | Robot simulation in MuJoCo, motion planning, perception, and real robot arms (SO-101, YAM, Franka) |
| **Camera tuning** (Linux, macOS) | Sets up USB cameras for robot vision: no flicker, steady brightness, true colours. Applied automatically whenever the camera is plugged in. |
| **Node.js** and **uv** | Helper tools that the above need |
| **Anything else your computer is missing** | Only what's required, for example git or graphics libraries. Setup checks first and installs only what's missing. On most computers nothing is. |

Everything is downloaded from its official source.

---

## First steps in Antigravity

1. **Sign in** with your Google account.
2. **Try the Robotics plugin.** Type this into the chat:
   > Generate a pelican riding a bicycle simulation in MuJoCo.
3. **(Optional) Add another AI model:**
   1. Go to **Settings → Models & Usage → Custom Models → Add model**.
   2. Pick a provider, paste your API key, then click **Test connection → Save model**.
   3. Choose the model from the model menu in the chat.
   
   Using Ollama or LM Studio on your own computer? Start it first, then click **Discover local**.

Some robotics features use Google's Gemini vision models. For those, get a free key at https://aistudio.google.com/apikey and save it as an environment variable named `GEMINI_API_KEY`, then restart Antigravity.

> [!WARNING]
> **Working with a real robot?** Stay next to it, keep the area clear, and keep a way to switch off its power within reach.

---

## Camera tuning (Linux, macOS)

Setup tunes every **plug-in USB camera** for robot vision. Built-in laptop cameras are left alone.

- **Flicker:** detects whether your lights flicker at 50 or 60 Hz and removes the stripes this causes.
- **Exposure:** locks it to a flicker-free value, so brightness doesn't jump when a hand or the arm moves.
- **Colour:** keeps natural colours (resets saturation, contrast and so on to the manufacturer's values) and uses the most neutral white balance.
- **Remembered:** the settings are saved for that camera and re-applied every time it's plugged in and at login.

**Tune again** whenever the lighting or the camera's position changes:

```sh
python3 ~/.local/share/antigravity-setup/camera_tune.py tune                      # Linux
python3 ~/Library/Application\ Support/antigravity-setup/camera_tune.py tune      # macOS
```

Other commands: `list` (show cameras), `reset` (manufacturer settings), `apply` (re-apply saved settings).

If tuning says the camera is busy, close apps that show it (Cheese, Photo Booth, a browser tab, a video call) and try again.

**On a Mac:**
- The first time, macOS asks whether **Terminal** may use the camera. Click **OK**. If you clicked "Don't Allow", turn on Terminal in **System Settings → Privacy & Security → Camera** and tune again.
- A small background helper re-applies the saved settings when the camera is plugged in, at login, and if an app switches the camera back to automatic. It can't measure a camera on its own, because macOS doesn't give background programs camera access. So a **new** camera needs `tune` once (setup does this for the camera that's connected during setup). Its log is in `~/Library/Logs/camera-tune.log`.
- Cameras are named like `usb:046d:082d@1-2` instead of `/dev/video2`. `list` shows them.

---

## Problems?

| What you see | What to do |
| --- | --- |
| Any error during setup | Run the install command again |
| Camera picture too dark, too bright, wrong colours or striped | Re-tune it with the `tune` command under [Camera tuning](#camera-tuning-linux-macos) |
| **Custom Models** disappeared after Antigravity updated | Run the install command again |
| `The add-on does not support this Antigravity version` | Antigravity updated to a version the add-on doesn't support yet. Antigravity still works, just without custom models for now. |
| Antigravity won't open (Linux) | Run: `sudo chown root:root ~/.local/share/Programs/antigravity/chrome-sandbox && sudo chmod 4755 ~/.local/share/Programs/antigravity/chrome-sandbox` |
| `antigravity: command not found` (Linux) | Open a new terminal, or start Antigravity from the applications menu |
| MuJoCo Studio panel doesn't open | Windows: sign out and back in once. macOS: install Node.js from https://nodejs.org. |
| `Python 3.8 or newer is required` | Linux: `sudo apt install python3`. macOS: `xcode-select --install`. |
| `Only … GB free` | Free up at least 3 GB of disk space and run the command again |
| Using a real robot arm: "permission denied" on `/dev/ttyACM0` (Linux) | Run the install command again with `--robot-arm` at the end (see Options). It takes effect right away, with no logout. |
| macOS: a window asks to install "Command Line Tools" | Click **Install**, wait for it to finish, then run the command again |

Still stuck? [Open an issue](https://github.com/sarthakjain08/Physical-ai-workshop-setup/issues) and include the setup output and your operating system. Remove your username from any file paths before posting.

---

<details>
<summary><strong>Advanced: options, install locations and uninstalling</strong></summary>

### Running from a downloaded copy

If you cloned or downloaded this repository, you can run it from that folder instead:

```sh
sh install.sh          # Linux / macOS
install.bat            # Windows
python3 setup.py       # any computer that already has Python 3.8+
```

`setup.py` does the actual work. `install.sh`, `install.bat` and `install.ps1` only make sure Python is available and then run it.

### Options

Add options to the end of any install command. For the one-line commands, use `sh -s -- <option>`. For example:

```sh
curl -fsSL https://raw.githubusercontent.com/sarthakjain08/Physical-ai-workshop-setup/main/install.sh | sh -s -- --yes
```

| Option | What it does |
| --- | --- |
| `--yes` | Answer "yes" to every question (closing Antigravity, installing missing system tools) |
| `--no-launch` | Don't open Antigravity at the end |
| `--skip-app` | Keep the Antigravity you already have |
| `--skip-addon` | Don't install the custom models add-on |
| `--skip-robotics` | Don't install the Robotics plugin |
| `--skip-uv` | Don't install uv |
| `--robot-arm` | (Linux) Also allow using a real robot arm over USB, such as the SO-101. This is added to the final `sudo sh …` command. |
| `--skip-cameras` | (Linux, macOS) Don't set up camera tuning |
| `--retune-cameras` | (Linux, macOS) Tune connected cameras again, even if they were tuned before |
| `--reinstall-app` | Reinstall Antigravity even if it's already installed |
| `--latest-app` | Install the newest Antigravity instead of the tested version 2.39.0 (the add-on may not support it yet) |
| `--app-dir PATH` | (Linux) Install Antigravity into this folder |
| `--restore-addon` | Remove the custom models add-on |

### Where things go

| | Linux | Windows | macOS |
| --- | --- | --- | --- |
| Antigravity | `~/.local/share/Programs/antigravity` | `%LOCALAPPDATA%\Programs\antigravity` | `/Applications/Antigravity.app` (unchanged), add-on copy: `~/Applications/Antigravity (add-model).app` |
| Robotics plugin | `~/.gemini/config/plugins/robotics` | `%USERPROFILE%\.gemini\config\plugins\robotics` | `~/.gemini/config/plugins/robotics` |
| Camera tuner and settings | `~/.local/share/antigravity-setup/camera_tune.py`, `~/.config/camera-tune/` | – | `~/Library/Application Support/antigravity-setup/camera_tune.py`, `~/.config/camera-tune/`, `~/Library/LaunchAgents/org.physical-ai.camera-tune.plist` |
| Node.js and add-on files | `~/.local/share/antigravity-setup` | `%LOCALAPPDATA%\antigravity-setup` | `~/Library/Application Support/antigravity-setup` |
| uv | `~/.local/bin/uv` | `%USERPROFILE%\.local\bin\uv.exe` | `~/.local/bin/uv` |

If you already had the Robotics plugin, the old copy is kept in `~/.gemini/config/plugins-backup-robotics-<date>`.

### Uninstall

1. **Custom models add-on:** run the install command with `--restore-addon`. (On macOS this deletes the `Antigravity (add-model)` copy.)
2. **Robotics plugin:** delete the `robotics` plugin folder shown above.
3. **Antigravity:**
   - Linux: delete `~/.local/share/Programs/antigravity`, `~/.local/bin/antigravity` and `~/.local/share/applications/antigravity.desktop`.
   - Windows: **Settings → Apps → Antigravity → Uninstall**.
   - macOS: drag Antigravity to the Trash.
4. **Camera tuning:**
   - Linux: run `python3 ~/.local/share/antigravity-setup/camera_tune.py reset`. Then delete `/etc/udev/rules.d/70-camera-tune.rules` (with `sudo`), `~/.config/systemd/user/camera-tune*` and `~/.config/camera-tune`.
   - macOS: run `python3 ~/Library/Application\ Support/antigravity-setup/camera_tune.py reset`, then `launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/org.physical-ai.camera-tune.plist`, and delete that file and `~/.config/camera-tune`.
5. **Setup files:** delete the `antigravity-setup` folder shown above.

### Tested on

| | |
| --- | --- |
| Linux: Ubuntu 22.04 and 24.04 (x64), including brand-new installs | ✅ Tested |
| Camera tuning: Lenovo FHD Webcam with an SO-101 workspace (Ubuntu 22.04) | ✅ Tested |
| Camera tuning on macOS | Not tested on a Mac yet |
| Windows 10/11 | Not tested yet |
| macOS | Install tested up to the add-on step; add-on copy not yet tested on a Mac |

Tried it on something not yet tested? Please share how it went in an issue.

</details>

---

## Credits

This repository contains only the setup scripts. Everything else is downloaded from its official source and stays under its own license:

- [Google Antigravity](https://antigravity.google). Installing it means you accept Google's terms of service.
- [antigravity-add-model](https://github.com/vahapogut/antigravity-add-model). This add-on is not made or supported by Google.
- [Robotics plugin](https://github.com/google-deepmind/robotics-antigravity-plugin) and [MuJoCo](https://github.com/google-deepmind/mujoco) by Google DeepMind (Apache 2.0)
- [Node.js](https://nodejs.org) and [uv](https://docs.astral.sh/uv/)
