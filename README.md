# Voice Claude

A voice-driven idea-development assistant. Talk through a half-formed idea into your microphone and Claude listens, asks a focused question, and builds a structured brief plus a ready-to-paste AI prompt in real time on screen. When you're happy, say "execute it" and the whole thing files itself as three markdown files under `dev-planning/<slug>/`.

It runs locally on Windows, keeps the conversation in memory for the session, and does not cost per-token: the Claude call goes through your existing Claude Code login.

Two ways to use it: push-to-toggle (F9) or fully hands-free (**live mode**, with voice-activity detection and barge-in).

## Prerequisites

- Windows 11.
- Python 3.12 on PATH as `py -3.12`.
- Claude Code CLI installed and logged in. Verify with:
  ```
  claude --version
  ```
  If that command prompts you to log in, finish the login flow before running the app.
- A microphone.
- **Headphones are required for live mode.** Claude's reply plays while the mic is still open; if the sound comes out of a speaker, it will re-trigger the mic and create a feedback loop. Toggle mode does not have this problem — the mic is closed while Claude speaks — so speakers are fine there.

No `ANTHROPIC_API_KEY` is needed. Authentication piggybacks on the `claude` CLI.

## Setup

```
git clone <this repo>
cd AIInterfaceApp
py -3.12 -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

First run will also download a `faster-whisper` model (`base.en`, ~140 MB) the first time you speak. Expect a one-off delay on the first transcription.

## Running

```
.venv\Scripts\python.exe main.py
```

A dark three-pane window opens titled **Voice Claude**:

- **Left:** a **mode switch** (Toggle / Live), a large circular **MIC** button, a status line (idle / listening / thinking / speaking / awaiting confirmation), and a scrolling transcript.
- **Top-right:** the live **Brief** — a structured markdown outline Claude grows turn by turn.
- **Bottom-right:** the live **Generated Prompt** — a ready-to-use prompt for another AI, with a **Copy** button in its header.

Press `F9` anywhere in the window to drive the mic without reaching for the mouse. What `F9` does depends on which mode is selected.

## How to use

### Toggle mode (default)

Good for deliberate, turn-by-turn conversation. The mic only opens when you ask it to.

1. Press `F9` (or click the mic). Status flips to **Listening**, the mic pulses red.
2. Speak. Describe the idea, answer Claude's last question, whatever.
3. Press `F9` again. Status flips to **Thinking**, then **Speaking**. Claude's reply plays through your headphones (or speakers — your call) and scrolls into the transcript. The Brief and Generated Prompt panes refresh.
4. Repeat. Each turn matures the brief and the generated prompt. Claude asks at most one focused follow-up per turn.

### Live mode (hands-free)

Good for flow-state brainstorming where you want to keep your hands on whatever you're already holding.

1. Flip the mode switch to **Live**. (Requires headphones — see prerequisites.)
2. Press `F9` or click the mic **once** to engage live mode. The mic stays open until you disengage.
3. Just start talking. When you stop for ~1.2 seconds, the app decides you're done, sends the utterance to Claude, and plays the reply in your headphones.
4. To interrupt Claude mid-reply, **start speaking**. His voice cuts out within ~300 ms and your new utterance is recorded instead. No button press needed.
5. When done, press `F9` or click the mic again to disengage live mode.

Unlike toggle mode, `F9` in live mode flips the *whole* mode on and off — not one utterance at a time. You can switch modes mid-session; any in-flight reply finishes or is interrupted cleanly.

### Filing the idea

When you like what's on screen, say something like **"execute it"** or **"go ahead and file this"**. Claude will ask for confirmation ("Confirm execution, sir?") and the prompt pane will show an amber border. Say **"yes"** (or supply a name: "yes, call it the voice-claude app"). The status flashes **Filed under `<slug>`** for a few seconds and three files appear under `dev-planning/<slug>/`.

If you change your mind during the confirmation, say "no" or "hold off" — nothing is written.

The **Copy** button on the Generated Prompt pane copies the raw markdown to your clipboard at any point, independent of the execute flow.

## Configuration

Set these in a `.env` file in the repo root. All are optional — defaults are sensible.

| Variable | Default | What it does |
|---|---|---|
| `WHISPER_MODEL_SIZE` | `base.en` | Whisper model. `small.en` is a drop-in accuracy upgrade at the cost of latency. |
| `LIVE_MODE_SILENCE_MS` | `1200` | How long a pause (ms) ends an utterance in live mode. Lower = snappier, higher = more patient. |
| `LIVE_MODE_MIN_SPEECH_MS` | `300` | Minimum continuous speech (ms) before the app treats it as a real utterance. Raise this if coughs or background noise are triggering sends. |
| `LIVE_MODE_BARGE_IN_MS` | `300` | How much speech (ms) is needed to interrupt Claude mid-reply. |

Restart the app after changing these.

## Troubleshooting

- **`claude` CLI not found.** The app prints a warning at startup and Claude calls will fail. Run `where claude` in a shell — on this machine it should live at `C:\Users\lbazj\.local\bin\claude.exe`. If missing, install Claude Code and log in.
- **"No microphone detected" in the status bar.** No input device is available. Check Windows Sound settings, unplug/replug USB mics, and confirm no other app is holding the mic exclusively (Teams and Zoom are frequent offenders). Restart the app once the device is free.
- **No sound coming out.** Windows SAPI is used for speech. Verify the default playback device in Windows Sound settings. If the transcript and panes update but the voice is silent, SAPI failed quietly — check the console log.
- **"Live mode unavailable".** The voice-activity detector (`webrtcvad`) failed to import. The mode switch bounces back to Toggle and a banner appears. Fix: re-run `pip install -r requirements.txt` — it now pulls `webrtcvad-wheels`, which ships prebuilt binaries for Windows.
- **Live mode cuts me off mid-sentence.** The silence threshold is too tight. Set `LIVE_MODE_SILENCE_MS=1500` (or `2000` if you pause a lot while thinking) in `.env` and restart.
- **Live mode feels slow or sluggish to send.** The silence threshold is too patient. Set `LIVE_MODE_SILENCE_MS=800` in `.env` and restart.
- **Live mode keeps triggering on coughs or background noise.** Raise the minimum-speech gate: `LIVE_MODE_MIN_SPEECH_MS=500` in `.env`. Anything shorter than that is ignored.
- **Live mode is echoing Claude's own voice back as input.** You are on speakers. Plug in headphones, or switch to Toggle mode.
- **Long silence before Claude starts speaking.** The streaming parser waits for the `spoken_reply` field to start arriving. If the CLI is buffering the whole turn before emitting, you'll hear the full reply in one go at the end. Functional, just less snappy. No action needed unless it's always like this.
- **First transcription stalls for ~20 seconds.** Whisper is loading its model on first use. Subsequent turns are fast.
- **Firewall prompt on first run.** Windows Defender may ask about `python.exe` when `sounddevice` opens the mic or `claude` makes its first call. Allow it.
- **Garbled speech recognition.** `WHISPER_MODEL_SIZE=small.en` in `.env` is a drop-in accuracy upgrade at the cost of a bit more latency. Restart the app after changing it.

## Where the files go

Each executed idea lands under:

```
dev-planning\<slug>\
  brief.md         # the structured brief, markdown verbatim
  prompt.md        # the generated prompt, ready to paste into another AI
  transcript.md    # the full conversation up to the execute turn
```

The `<slug>` is a lowercased, kebab-cased version of whatever project name Claude inferred (or you supplied). If that directory already exists, a numeric suffix is appended (`-2`, `-3`, …) — nothing is ever overwritten.

## Roadmap

v2 is where the more ambitious things go: drawing-tablet input so you can sketch as you talk, persistent conversation history across restarts with a project picker, and an optional paid TTS upgrade (ElevenLabs) for less robotic speech. See `dev-planning/voice-claude/spec.md` §12 for the full list.
