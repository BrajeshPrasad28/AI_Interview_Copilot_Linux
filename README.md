# 🚀 AI Interview Copilot — Linux Edition

A covert, ultra-fast, dual-device AI interview assistant engineered for live technical interviews, coding challenges (LeetCode / HackerRank), and proctored hiring assessments.

Powered by a **Dual-Engine AI architecture (Groq + Gemini 2.5 Flash)** with **PulseAudio/PipeWire system audio loopback**, **real-time screen vision OCR**, and **stealth desktop overlay**.

Designed for Ubuntu and other Linux desktop distributions.

---

## 🌟 Key Highlights

- ⚡ **Sub-Second Answers (< 1s Response):** Uses Groq's high-throughput LPU models for instant answers, with automatic failover to Google Gemini 2.5 Flash.
- 🎧 **System Audio Loopback (0% Mic Bleed):** Captures audio from your speakers/headphones using a **PulseAudio / PipeWire monitor source**. Your microphone is never captured.
- 🧠 **Silero VAD (Neural Voice Activity Detection):** ONNX runtime engine with 0% PyTorch bloat. Detects when the interviewer finishes speaking.
- 📄 **Direct Resume Upload (.pdf / .docx / .txt):** Resume text injected into AI context for STAR-method answers.
- 🔄 **5-Turn Auto-Truncating Rolling Memory:** Keeps conversational context while pruning older turns for sub-1s latency.
- 🎙️ **Groq Whisper Transcription:** ~200ms speech-to-text with intelligent silence debouncing.
- 📸 **Screen Snip & Vision Solver (`Ctrl + Shift + S`):** OCR and coding solution for LeetCode, HackerRank, or system design diagrams.
- 🖥️ **Desktop Overlay:** Transparent always-on-top Linux desktop overlay.
- 📱 **Dual-Device Mobile Companion:** Solutions stream silently to your smartphone.
- 🔒 **Local Network Pairing Security:** All endpoints locked with cryptographically secure 16-byte pairing tokens.

---

## 🏗️ Linux platform notes

- The desktop window uses GTK and WebKit2.
- Application data is stored in `$XDG_DATA_HOME/InterviewTool`, falling back to `~/.local/share/InterviewTool`.
- Preferences, resumes, notes, credits, and interview history are encrypted with AES-GCM. The encryption key is stored in the Linux desktop keyring through Secret Service; unlock the desktop keyring before launching the app. Existing plaintext JSON files are encrypted automatically when first read. If the keyring is unavailable, the app does not fall back to plaintext storage. Losing the keyring key makes those files unrecoverable.
- The `.env` configuration and diagnostic logs are not covered by this JSON encryption. At-rest encryption protects files from casual offline inspection, not from malware running as the same user, root access, or access while the app is running.
- Linux does not provide an application-level screen-capture exclusion feature; desktop overlays may appear in screen sharing or recording.

---

## ⚡ Quickstart Guide

### Install on Ubuntu / Debian from a `.deb`

Download the `ai-interview-copilot_0.1.4_all.deb` package shared by the project maintainer, then install it with `apt` (do not use `dpkg -i` alone, as it does not install system dependencies):

```bash
sudo apt update
sudo apt install ./ai-interview-copilot_0.1.4_all.deb
```

If `python3-venv`, `portaudio19-dev`, or `python3-pyaudio` cannot be found on Ubuntu, enable the `universe` repository (`sudo add-apt-repository universe && sudo apt update`) and re-run the install. If you previously ran `dpkg -i` and hit unmet dependency errors, fix it with:

```bash
sudo apt --fix-broken install
```

The package installs the app and launcher, installs Python packages from PyPI, and requires an internet connection
during installation. On first launch, it creates `~/.config/ai-interview-copilot/.env`; add your Gemini and Groq API
keys there. App data remains in your user account and is not removed when the package is uninstalled.

To build the package from a source checkout:

```bash
./build_deb.sh
```

The generated package is written to `dist/`. Pass an optional Debian version, for example `./build_deb.sh 0.1.5`,
to choose a different package version. On GNOME Wayland, the global window shortcuts are registered the first time
the app is launched.

### 1. Configure Your API Keys
```bash
cp .env.example .env
# Edit .env and add your keys:
#   GEMINI_API_KEY=your_gemini_api_key_here
#   GROQ_API_KEY=your_groq_api_key_here
```

### 2. Install System Dependencies (Ubuntu/Debian)
```bash
sudo apt install -y \
    portaudio19-dev python3-pyaudio pulseaudio-utils \
    python3-venv python3-dev python3-tk build-essential \
    python3-gi python3-gi-cairo \
    gir1.2-gtk-3.0 gir1.2-webkit2-4.1
```

**Fedora:**
```bash
sudo dnf install -y portaudio-devel gobject-introspection-devel webkit2gtk3-devel
```

**Arch Linux:**
```bash
sudo pacman -Sy portaudio python-gobject webkit2gtk
```

### 3. Run Automated Setup
```bash
bash setup.sh
```
This will create a virtualenv, install Python dependencies, and create a desktop shortcut.

### 4. Launch the App
```bash
# Desktop GUI window (default; auto-uses native Wayland when XWayland lacks ShapeInput)
bash run.sh

# Force X11/XWayland or native Wayland explicitly
bash run.sh --x11
bash run.sh --wayland

# Browser mode (open in your default browser)
bash run.sh --browser

# Debug mode (keep terminal visible)
bash run.sh --debug
```

---

## 🔊 PulseAudio Loopback Setup

The app automatically finds your default sink's monitor source. To verify it works:
```bash
# List all audio sources — look for lines containing "monitor"
pactl list short sources | grep monitor

# Example output:
# 1  alsa_output.pci-0000_00_1f.3.analog-stereo.monitor  ...
```

If audio capture doesn't work:
1. Make sure PulseAudio or PipeWire-pulse is running: `systemctl --user status pipewire-pulse`
2. Play audio from any app — the monitor source only captures when audio is actively playing.

---

## ⌨️ Global Hotkeys (Active Anytime)

| Hotkey | Action |
|---|---|
| **Ctrl + Shift + S** | Snip screen & solve coding problem |
| **Ctrl + Shift + C** | Panic clear — wipe all displayed text |

---

## 🎯 Specialized Modes

1. **General Tech:** Natural developer responses.
2. **DSA & Coding:** Algorithm breakdown, complexity, clean code.
3. **System Design:** Architecture, components, scaling, trade-offs.
4. **HR / Behavioral:** STAR method, integrates with uploaded resume.

---

## 📁 Project Structure

```text
AI Interview Copilot (Linux)/
├── run.py                     # Main application runner & port manager
├── run.sh                     # 🐧 Linux launch script
├── setup.sh                   # 🐧 Linux automated setup wizard
├── stop_copilot.sh            # 🐧 Linux stop script
├── create_shortcut.py         # 🐧 Linux XDG .desktop shortcut creator
├── server.py                  # FastAPI server, security tokens & WebSocket hub
├── session_history.py         # Persistent five-session Q&A history
├── ai_engine.py               # Groq + Gemini dual-engine AI, Whisper STT
├── loopback_audio.py          # 🐧 PulseAudio/PipeWire monitor source loopback
├── document_processor.py      # PDF, DOCX, TXT resume text extraction
├── screen_snipper.py          # Screen capture engine (MSS / PIL)
├── hotkeys.py                 # Global keyboard hook (pynput)
├── desktop_overlay.py         # 🐧 Transparent Tkinter overlay (Linux GTK hints)
├── models/
│   └── silero_vad.onnx        # ONNX neural voice activity detector (1.8MB)
├── templates/
│   ├── index.html             # Host PC dashboard
│   ├── overlay.html           # Transparent web overlay
│   └── mobile.html            # Mobile companion web app
├── static/                    # CSS & JS assets
├── requirements.txt           # 🐧 Linux Python dependencies
├── .env.example               # Environment variables template
└── README.md                  # This file
```

---

## 📄 Session History

Session history is stored in `~/.local/share/InterviewTool/session_history.json`.
The dashboard sidebar's **History** view stores the five most recent interview sessions.

---

## 📄 License
For personal educational use and interview preparation.
