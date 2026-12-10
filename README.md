# Physical AI Workshop Setup

One command that prepares a computer for the Physical AI workshop. It installs:

| What | Why |
| --- | --- |
| **Google Antigravity** (standalone desktop app, version 2.39.0) | The agentic coding app used in the workshop |
| **[antigravity-add-model](https://github.com/vahapogut/antigravity-add-model)** add-on | Lets you add your own models and providers (OpenRouter, OpenAI, Anthropic, Groq, Ollama, LM Studio, …) next to the built-in ones |
| **[Robotics plugin](https://github.com/google-deepmind/robotics-antigravity-plugin)** by Google DeepMind, with the **MuJoCo skills** | Robot perception, motion planning, MuJoCo simulation, sim2real, SO-101 / YAM / Franka bring-up |
| **Node.js 22** and **uv** | Tools that the add-on and the Robotics skills need to run |

When it finishes, Antigravity opens with everything ready.

---

## Quick start

You need an internet connection and about **2 GB** of free disk space. You do **not** need to install anything first. The installer gets Python for you on Windows and tells you what to do on Linux and macOS if Python is missing.

### Windows

1. Open https://github.com/sarthakjain08/Physical-ai-workshop-setup and click **Code → Download ZIP**.
2. Unzip it, open the folder, and **double-click `install.bat`**.
3. If Windows shows "Windows protected your PC", click **More info → Run anyway**.

Or paste this into **PowerShell**:

```powershell
irm https://raw.githubusercontent.com/sarthakjain08/Physical-ai-workshop-setup/main/install.ps1 | iex
```

### macOS and Linux

Open a **Terminal** and paste:

```sh
curl -fsSL https://raw.githubusercontent.com/sarthakjain08/Physical-ai-workshop-setup/main/install.sh | sh
```

Or, from a downloaded or cloned copy of this repository:

```sh
cd Physical-ai-workshop-setup
sh install.sh
```

This works the same in bash, zsh and fish.

### Already have Python 3.8+?

You can run the script directly on any OS:

```sh
python3 setup.py      # Linux / macOS
py setup.py           # Windows
```

---

## What happens while it runs

The installer prints each step. A normal run looks like this:

```
==> Node.js 22 ...                  [OK]
==> Antigravity desktop app         [OK] Installed: ...
==> uv ...                          [OK]
==> Custom-models add-on ...        CHECK PASSED ... PATCH INSTALLED ...  [OK]
==> Robotics plugin ...             [OK] Robotics plugin 0.1.14 installed ...
==> Checking the result             [OK] ...
Setup complete. Everything is installed.
```

- It takes about **5–10 minutes**, mostly downloading (~250 MB).
- **If Antigravity is open**, it asks before closing it. Save your work first.
- **On Ubuntu 23.10 or newer** it may ask for your password once (`sudo`). Antigravity needs this to start on those systems.
- It ends with **`Setup complete. Everything is installed.`** If anything did not finish, it lists exactly what. **Running it again is always safe**: it reuses what is already installed.

---

## After installing

1. **Open Antigravity.**
   - Linux: the applications menu, or the `antigravity` command.
   - Windows: the Start menu.
   - macOS: Applications.
2. **Sign in** with your Google account (first start only).
3. **Add a custom model (optional):** go to **Settings → Models & Usage → Custom Models → Add model**.
   1. Choose a provider and enter its API key.
   2. Click **Test connection**, then **Save model**.
   3. Pick the model from the chat's model dropdown.
   
   For local models (Ollama, LM Studio), start the local server first, then click **Discover local**.
4. **Try the Robotics plugin.** Ask the agent, for example:
   > Generate a pelican riding a bicycle simulation in MuJoCo.

   > Create a MuJoCo grocery sorting task using a LeRobot SO-101 arm.

   Some Robotics skills use Gemini perception models. For those, set a `GEMINI_API_KEY` environment variable (get a key at https://aistudio.google.com/apikey), then restart Antigravity.

> [!WARNING]
> **Real robots:** a moving robot can injure people and damage equipment. Stay next to it, keep the workspace clear, and keep a way to cut power within reach.

---

## Options

Pass options to `setup.py`, `install.sh` or `install.ps1`, for example `sh install.sh --yes`.

| Option | What it does |
| --- | --- |
| `--yes` | Don't ask before closing Antigravity |
| `--no-launch` | Don't start Antigravity at the end |
| `--skip-app` | Use the Antigravity that is already installed |
| `--skip-addon` | Don't install the custom-models add-on |
| `--skip-robotics` | Don't install the Robotics plugin |
| `--skip-uv` | Don't install uv |
| `--reinstall-app` | Download and reinstall Antigravity even if it is installed |
| `--latest-app` | Install Google's newest Antigravity instead of the tested 2.39.0 (the add-on may not support it yet) |
| `--app-dir PATH` | (Linux) Use or install Antigravity in this folder |
| `--restore-addon` | Remove the custom-models add-on and restore the original app files |

---

## Where things are installed

| Item | Linux | macOS | Windows |
| --- | --- | --- | --- |
| Antigravity | `~/.local/share/Programs/antigravity` | `/Applications/Antigravity.app` (or `~/Applications`) | `%LOCALAPPDATA%\Programs\antigravity` |
| Node.js 22, add-on source | `~/.local/share/antigravity-setup` | `~/Library/Application Support/antigravity-setup` | `%LOCALAPPDATA%\antigravity-setup` |
| Robotics plugin | `~/.gemini/config/plugins/robotics` | same | `%USERPROFILE%\.gemini\config\plugins\robotics` |
| uv | `~/.local/bin/uv` | same | `%USERPROFILE%\.local\bin\uv.exe` |
| Launcher | `~/.local/bin/antigravity` + menu entry | – | – |
| Add-on backup of the original app | `~/.local/state/antigravity-add-model` | `~/Library/Application Support/antigravity-add-model` | `%LOCALAPPDATA%\antigravity-add-model` |

An existing Robotics plugin is never deleted. It is moved to `~/.gemini/config/plugins-backup-robotics-<date>`.

---

## Troubleshooting

| Problem | Fix |
| --- | --- |
| **Antigravity updated itself, and Custom Models disappeared** | Run the installer again. It keeps the app and re-applies the add-on. |
| `The add-on does not support this Antigravity version` | Antigravity was updated to a version the add-on does not know yet. The app still works, just without custom models. Check [antigravity-add-model](https://github.com/vahapogut/antigravity-add-model) for an update. |
| `APP_CHANGED` from the add-on | Run the installer (not the add-on's own scripts directly). It already includes the fix for this. |
| **Linux:** Antigravity does not start | Run `sudo chown root:root ~/.local/share/Programs/antigravity/chrome-sandbox && sudo chmod 4755 ~/.local/share/Programs/antigravity/chrome-sandbox` |
| **Linux:** `antigravity: command not found` | Open a new terminal, or use the applications menu. `~/.local/bin` must be on your PATH. |
| MuJoCo Studio panel does not open | Node.js must be visible to Antigravity. On macOS, install Node.js 22 from https://nodejs.org. On Windows, sign out and back in once after setup. |
| A download failed | Check your internet connection and run the installer again. |
| `Python 3.8 or newer is required` | Linux: `sudo apt install python3`. macOS: `xcode-select --install`. Windows: https://www.python.org/downloads/ |

When asking for help, include the full installer output and your operating system. **Before posting the output publicly, remove your username from any paths in it** (for example `/home/<you>/…` or `C:\Users\<you>\…`).

---

## Uninstall

1. **Remove the add-on only:** `python3 setup.py --restore-addon` (Windows: `py setup.py --restore-addon`).
2. **Remove the Robotics plugin:** delete `~/.gemini/config/plugins/robotics`.
3. **Remove Antigravity:**
   - Linux: delete `~/.local/share/Programs/antigravity`, `~/.local/bin/antigravity` and `~/.local/share/applications/antigravity.desktop`.
   - macOS: drag Antigravity to the Trash.
   - Windows: **Settings → Apps → Antigravity → Uninstall**.
4. **Remove the setup tools:** delete the `antigravity-setup` folder listed in [Where things are installed](#where-things-are-installed).

---

## Tested status

| Platform | Status |
| --- | --- |
| Linux x64 (Ubuntu 22.04) | Full install, re-run and `--restore-addon` tested |
| Linux arm64 | Not tested yet |
| Windows 10/11 | Not tested yet |
| macOS (Apple Silicon / Intel) | Not tested yet |

If you try it on an untested platform, please open an issue with the result.

---

## Credits and licenses

This repository only contains the installer scripts. Everything it installs is downloaded from its official source, under that project's own license:

- Google Antigravity: [antigravity.google](https://antigravity.google), Google's terms of service. Installing it means you accept them.
- antigravity-add-model: [vahapogut/antigravity-add-model](https://github.com/vahapogut/antigravity-add-model)
- Robotics plugin and MuJoCo: [google-deepmind/robotics-antigravity-plugin](https://github.com/google-deepmind/robotics-antigravity-plugin) and [google-deepmind/mujoco](https://github.com/google-deepmind/mujoco), Apache 2.0
- Node.js: [nodejs.org](https://nodejs.org). uv: [astral.sh/uv](https://docs.astral.sh/uv/)

The add-on changes Antigravity's application files. Google does not provide or support it.
