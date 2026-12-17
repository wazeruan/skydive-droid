# SkydiveDroid

Skydive-style **voice-controlled Android phone agent** combining a **thin native Kotlin Android companion app** (Samsung Galaxy S24+ / Android 11+) with **Microsoft Sico-GUI-4B / 9B** running locally on your **Apple Silicon Mac** over Tailscale / Wi-Fi.

## Architecture

```text
Samsung Galaxy S24+ (android/)              Mac M4 Server (src/skydive_droid/)
┌────────────────────────────────┐          ┌──────────────────────────────────┐
│ Floating Skydive Pill          │  Binary  │ FastAPI WebSocket (/ws/agent)    │
│ • MediaProjection 12 FPS stream│ ─(SKDR)▶ │ • AsyncLatestFrameMailbox (cap 1)│
│ • Android SpeechRecognizer/TTS │ ───────▶ │ • Goal-version fencing           │
│ • UI Tree updates + Gestures   │ ◀─────── │ • GuardianGate (Pay/Send/Delete) │
│ • Accessibility dispatchGesture│          │ • Official Sico-GUI prompt/parse │
└────────────────────────────────┘          └───────────────┬──────────────────┘
                                                            │ OpenAI-compat HTTP
                                                            ▼
                                            llama-server (Apple Silicon Metal)
                                            bartowski/Sico-GUI-4B-GGUF:Q4_K_M
                                            (or Sico-GUI-9B-GGUF:Q4_K_M)
```

## 1. Run on Your Mac M4

```bash
cd /Volumes/Samsung/Projects/skydive-droid
uv sync
cp .env.example .env
```

### Terminal 1 — Start local `Sico-GUI-4B` (or `--size 9b`) on Metal
```bash
uv run skydive-droid start-model --size 4b
# Or for higher accuracy on 24 GB M4:
# uv run skydive-droid start-model --size 9b
```
`llama-server` auto-downloads the quantized GGUF + `mmproj` vision projector from Hugging Face on first run.

### Terminal 2 — Start the WebSocket server
```bash
uv run skydive-droid serve --host 0.0.0.0 --port 8765
```
Open `http://127.0.0.1:8765` to check model health.

### Optional Quick Test via USB / Wireless ADB (Before Installing the APK)
```bash
brew install android-platform-tools
uv run skydive-droid adb-run --goal "Check my calendar for tomorrow" --execute
```

## 2. Build & Install the Android App on Samsung S24+

### Option A — Build via CLI (all SDK/Gradle caches on `/Volumes/Samsung/dev`)
```bash
cd /Volumes/Samsung/Projects/skydive-droid
./scripts/build_apk.sh
/Volumes/Samsung/dev/android-sdk/platform-tools/adb install -r android/app/build/outputs/apk/debug/app-debug.apk
```

### Option B — Android Studio
1. Open `/Volumes/Samsung/Projects/skydive-droid/android` in **Android Studio**.
2. Connect your Samsung S24+ (USB debugging enabled) and click **Run**.

### Setup on Your S24+
- Enter your Mac’s Tailscale (or LAN) URL: `ws://<mac-tailscale-ip>:8765/ws/agent`
- Tap **1. Grant Microphone Permission**
- Tap **2. Enable SkydiveDroid Accessibility Service**
- Tap **3. Start Live Video Stream & Skydive Pill** (or add the **Skydive Voice** Quick Settings tile / map Samsung Good Lock RegiStar back-tap).

## Safety
- Sensitive actions (`Pay`, `Buy`, `Transfer`, `Send`, `Delete`, `Uninstall`, `Sign out`) pause automatically and display an **Approve / Cancel** confirmation bar on the floating overlay.
- Say **"stop"** / **"pause"** or tap the red **STOP** button anytime to immediately fence and halt execution.
