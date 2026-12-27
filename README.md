# assistant-tools

JSON-first CLI toolbox for personal agent workflows.

Main command:

```bash
kit
```

Current command groups:

- `stt` — speech to text through an OpenAI-compatible endpoint (OpenRouter Qwen3 ASR by default); long local media is split on pauses and paged
- `tts` — text to speech through OpenRouter
- `search` — web search via Keenable, Exa, or Parallel with a fallback chain
- `extract` — URL extraction via Keenable, Exa, or Parallel with a fallback chain
- `shardx` — client for a local ShardX-compatible browser control service
- `vtt` — video to text via Supadata
- `video` — local video/GIF or URL to frames, source metadata, contact sheet, and optional audio transcript
- `tg` — Telegram CLI via Telethon
- `x` — X (Twitter) CLI via user session cookies (GraphQL/REST)

Command results go to stdout as JSON by default.

## Install

```bash
uv tool install git+https://github.com/kyoukisu/assistant-tools
```

That installs these commands:

- `kit`
- `assistant-tools`

Upgrade later with:

```bash
uv tool upgrade assistant-tools
```

Check the install:

```bash
kit --version
kit --help
```

## Nix / NixOS / Home Manager

The repository now exposes a Nix flake package.

Build it directly:

```bash
nix build github:kyoukisu/assistant-tools
```

Run it directly:

```bash
nix run github:kyoukisu/assistant-tools -- --help
nix run github:kyoukisu/assistant-tools#kit -- tts "Hello there"
```

Use it from Home Manager:

```nix
{
  inputs.assistant-tools.url = "github:kyoukisu/assistant-tools";

  outputs = { self, nixpkgs, home-manager, assistant-tools, ... }: {
    # ...
    home-manager.users.your-user = { pkgs, ... }: {
      home.packages = [
        assistant-tools.packages.${pkgs.system}.default
      ];
    };
  };
}
```

This path is the recommended declarative install method on NixOS. Runtime state such as Telegram session files and STT caches still lives outside the Nix store.

## Music recognition

Install the optional `music` extra (`pip install 'assistant-tools[music]'`) and put
`ffmpeg` on PATH. ShazamIO is loaded only for recognition; other commands do not
need it. This uses published ShazamIO 0.8.1, not unreleased Git master, and adds
`audioop-lts` on Python 3.13+ for pydub compatibility. The default Nix flake
includes pinned recognition dependencies and headless ffmpeg, including
`shazamio-core==1.1.2`; no runtime package installation is required.

```bash
kit music recognize ./clip.mp4 --start 25 --duration 12 --timeout 60
```

Only local files are accepted. The default sample is 15 seconds, capped at 30;
start must be nonnegative and all numeric options must be finite. ffmpeg extracts
a temporary 16 kHz mono PCM WAV, removed on success and failure. `--timeout`
bounds each of conversion and recognition separately (60 seconds each by default).
Recognition sends the sample to Shazam's unofficial service; no API key is needed.
The normal JSON envelope contains `data: {"matched": true, "track": {"title": ...,
"artist": ..., "key": ..., "url": ...}}`; no match is successful with
`data: {"matched": false, "track": null}`. Service/conversion/dependency errors
use the normal error envelope and a nonzero exit status, not a false no-match.

## Secrets

These are expected via environment variables:

- `OPENROUTER_API_KEY` (STT and TTS; `GROQ_API_KEY` is still accepted for STT)
- `KEENABLE_API_KEY` (required only for the Keenable web provider)
- `PARALLEL_API_KEY` (required only for the Parallel web provider)
- `EXA_API_KEY` (required only for the Exa web provider)
- `SUPADATA_API_KEY`
- `TELEGRAM_API_ID`
- `TELEGRAM_API_HASH`

Optional:

- `TELEGRAM_SESSION_STRING`

## Config

Default config path:

```text
~/.config/assistant-tools/config.toml
```

By default, HTTP tools do **not** inherit shell proxy environment variables.
If you want proxying for `stt`, `search`, `extract`, `vtt`, or transcript-enabled `video`, set it explicitly in config:

```toml
[network]
timeout_seconds = 60
proxy = "http://127.0.0.1:7897"
```

### Web providers

`search` and `extract` select a provider independently, with optional `fallback_providers` tried on retryable failures. Override one command with `--provider keenable|exa|parallel` (no fallback).

```toml
[search]
provider = "exa"
exa_type = "auto"
exa_highlights = true
max_results = 5

[extract]
provider = "exa"
full_content = false
max_chars_per_result = 5000
```

The Exa search path requests at most the configured URL results and compact highlights only: it does not request page text, summaries, subpages, or link extras. Exa extraction requests one bounded text representation per URL by default. `--full-content` is the explicit opt-in for unbounded text; Exa does not apply `--objective`, and reports that in result metadata instead of spending on an LLM summary.

## Quick usage

### Speech to text

```bash
kit stt ./voice.ogg
kit stt ./voice.ogg --timestamps segment
kit stt https://example.com/audio.mp3
```

### Text to speech

```bash
kit tts "Hello there."
kit tts "Привет" --voice Kore --language ru --no-play --save
kit tts "Hello there." --output /tmp/hello.wav --no-play
```

Defaults: model `google/gemini-3.8-flash-lite-tts`, voice `Kore`, autoplay on, WAV kept only with `--save` or `--output`.

### Web search

```bash
kit search "parallel ai extract api"
kit search "nixos home manager sops" --provider exa --domain nixos.org --domain github.com
kit search "zed release notes" --after-date 2026-01-01
```

### URL extract

```bash
kit extract https://docs.parallel.ai/getting-started/overview
kit extract https://example.com/post --provider exa
kit extract https://example.com/post --full-content
```

### Video to text

```bash
kit vtt https://www.youtube.com/watch?v=dQw4w9WgXcQ
kit vtt https://youtu.be/dQw4w9WgXcQ --mode native
kit vtt https://youtu.be/dQw4w9WgXcQ --chunks
```

### Video to frames, metadata, and transcript

Accepts a local file or an `http(s)` URL. URL downloads go through the bundled `yt-dlp`
(no separate install) and are bounded to 1200s, 512 MiB, and 720p. `ffmpeg`/`ffprobe` must be on `PATH`.

```bash
kit video ./clip.mp4
kit video https://youtube.com/shorts/Rfrsxszvibw --no-transcribe
kit video ./clip.mp4 --max-frames 30 --seconds-per-frame 2
kit video ./clip.mp4 --timestamps word
kit video ./clip.mp4 --at 3.5 --at 9 --at 12.2
kit video ./clip.mp4 --no-align-to-segments
kit video ./clip.mp4 --no-transcribe
kit video ./animation.gif --max-frames 12
kit video https://example.com/clip.mp4 --no-contact-sheet
```

For visual questions ("what game is this"), start with `--no-transcribe`: the frame grid and
`source.metadata` (title, channel, description, tags) answer most of them without paying for STT.

YouTube may demand an authenticated session from some networks. Then pass cookies:

```bash
kit video https://youtu.be/ID --cookies-from-browser firefox
kit video https://youtu.be/ID --cookies ~/cookies.txt
```

Default behavior:

- downloads URLs into the run directory and records title, channel, description, tags, and duration under `source.metadata`
- extracts up to `30` frames
- composes one contact sheet per 16 frames (grid order = frame order, left to right, top to bottom)
- spreads frames across the full duration
- if transcript segments exist, nudges frame timestamps toward nearby speech segments
- if `--at` is provided, extracts frames exactly near those second offsets instead of auto spreading
- writes a run directory with:
  - `frames/`
  - `contact-sheet-N.jpg`
  - optional `source/` (downloaded media) and `audio.wav`
  - `manifest.json`
- returns JSON with:
  - frame paths
  - transcript text
  - transcript segments with timestamps
  - a simple `timeline` that pairs each frame with the nearest transcript segment

Config example:

```toml
[video]
output_dir = "~/.local/state/assistant-tools/video"
max_frames = 30
seconds_per_frame = 2.0
frame_format = "jpg"
align_to_segments = true
transcribe = true
timestamps = "segment"
contact_sheet = true
# cookies_from_browser = "firefox"
# cookies = "~/cookies.txt"
```

Notes for agents:

- `stt`/`video` with `timestamps = "segment"` already returns speech timing.
- For a first pass, call `video` without `--at` and inspect `contact_sheets` first; open individual
  `frames` only when a detail matters.
- `source.metadata` is a hint, not proof: confirm the visible content in the frames too.
- If a specific spoken moment matters, call `video --at <seconds>` to fetch only the frame(s) around those timestamps.
- If there is no useful audio, the tool still returns evenly spread frames for visual inspection.

## Telegram

Telegram uses:

- one default profile, usually `main`
- optional named profiles, selected via `--profile`
- one session file per profile

You do **not** need to pre-create profiles manually.

New profile flow:

```bash
kit tg --profile work auth login
```

That creates and uses the `work` session automatically.

### Telegram auth

Default profile:

```bash
kit tg auth login
kit tg auth status
kit tg auth export-session
kit tg auth logout
```

Named profile:

```bash
kit tg --profile work auth login
kit tg --profile work auth status
```

### Telegram reading

```bash
kit tg find-dialog "дд джун" --limit 400 --top 10
kit tg dialogs --limit 20
kit tg resolve me
kit tg resolve username
kit tg resolve "partial dialog name"
kit tg history me --limit 20
kit tg history -1001234567890 --limit 40 --media-only --format text
kit tg get me 1 2 3
kit tg search me "hello" --limit 20
```

A unique exact name in the selected account's dialogs is accepted (case and
whitespace are normalized). Use `resolve` to list partial matches or duplicate
exact names; it does not select a peer in either case. Choose the candidate's
signed `peer_id` or `@username` for the next command. `find-dialog` is a separate
global search. If an older Telegram daemon is still running after an upgrade,
name-based requests fail safely until it restarts (it exits after 10 minutes idle).

`history --media-only` shows messages with a recognized `media_type` **within**
the requested history window; it does not fetch older messages to fill the limit.
`--format text` prints one line per message (ID, timestamp, direction, sender,
media type, and a short excerpt), or no lines if the window yields no matches.
JSON is the default, and `--full` expands its message objects. In compact JSON,
`outgoing` is `true` for outgoing, `false` for incoming, and `null` when the
direction is unavailable. A dialog's `last_message` also includes its `from`
author when known.

### Telegram actions

```bash
kit tg send me "hello"
kit tg send me "reply text" --reply-to 123
kit tg send-file me /tmp/doc.pdf
kit tg send-photo me /tmp/image.png --caption "see this"
kit tg send-voice me /tmp/voice.ogg
kit tg send-voice me /tmp/hello.wav
kit tg speak me "You can feel the shift before you can name it."
kit tg wait-next me --timeout-seconds 30
kit tg react me 123 "🔥"
kit tg copy me 123 another_chat
```

### Telegram Mini Apps

Get a short-lived launch URL for a bot's configured Main Mini App:

```bash
kit tg miniapp main @example_bot
kit tg miniapp main @example_bot --start-param campaign --fullscreen
kit tg miniapp menu @example_bot
```

The returned `data.url` is sensitive, account-bound launch data. Pass it
directly to a WebView and do not log, save, or share it. This command obtains
a Telegram-issued URL; it does not emulate Telegram's WebApp browser bridge.

Notes:

- `send-file` sends a local file as a document.
- `send-photo` sends a local image as a Telegram photo.
- `send-voice` sends a local audio file as a Telegram voice note.
- `speak` synthesizes speech through OpenRouter and sends it as a Telegram voice note in one step.
- `wait-next` waits for the next incoming message in the target chat and requires `--timeout-seconds`.
- If `send-voice` gets a non-ogg/non-opus file such as WAV, it auto-converts it to OGG/Opus with `ffmpeg` before upload.

### Telegram media

```bash
kit tg media-info me 123
kit tg media-download me 123
kit tg media-download me 123 --output-dir /tmp/tg
```

## Telegram profiles

Default profile is controlled by:

```toml
[tg]
default_profile = "main"
```

By default:

- `main` uses `~/.local/state/assistant-tools/tg/main.session`
- other profiles use `~/.local/state/assistant-tools/tg/sessions/<profile>.session`

Examples:

```bash
kit tg auth login
kit tg --profile work auth login
kit tg --profile alt dialogs
```

Optional explicit profile config:

```toml
[tg]
default_profile = "main"
session_file = "~/.local/state/assistant-tools/tg/main.session"
session_dir = "~/.local/state/assistant-tools/tg/sessions"
download_dir = "~/.local/state/assistant-tools/tg/downloads"
cache_dir = "~/.local/state/assistant-tools/tg/cache"

[tg.profiles.work]
session_file = "~/.local/state/assistant-tools/tg/work.session"

[tg.profiles.alt]
session_file = "~/.local/state/assistant-tools/tg/alt.session"
download_dir = "~/.local/state/assistant-tools/tg/downloads-alt"
```

## Output contract

Commands return JSON to stdout by default. `tg history --format text` instead
prints rows to stdout and errors to stderr. Failed commands exit nonzero.

Success shape:

```json
{
  "ok": true,
  "command": "search",
  "provider": "parallel",
  "data": {},
  "error": null,
  "meta": {}
}
```

Error shape:

```json
{
  "ok": false,
  "command": "tg",
  "provider": "unknown",
  "data": null,
  "error": {
    "type": "missing_env",
    "message": "Missing required environment variable: TELEGRAM_API_ID"
  },
  "meta": {
    "command": "tg"
  }
}
```

## Config example

```toml
[network]
timeout_seconds = 60

[stt]
url = "https://openrouter.ai/api/v1/audio/transcriptions"
model = "qwen/qwen3-asr-flash-2026-02-10"
language = ""
timestamps = "none"
temperature = 0.0
prompt = ""

[search]
mode = "agentic"
max_results = 5
max_chars_per_result = 4000
max_chars_total = 12000

[extract]
full_content = false
max_chars_per_result = 5000

[vtt]
mode = "auto"
text = true
lang = ""
wait = true
poll_interval_seconds = 1.0
wait_timeout_seconds = 180.0

[tts]
model = "google/gemini-3.8-flash-lite-tts"
voice = "Kore"
speed = 1.0
autoplay = true
volume = 45000
output_dir = "~/.local/state/assistant-tools/tts"

[tg]
default_profile = "main"
api_id = 0
api_hash = ""
session_file = "~/.local/state/assistant-tools/tg/main.session"
session_dir = "~/.local/state/assistant-tools/tg/sessions"
download_dir = "~/.local/state/assistant-tools/tg/downloads"
cache_dir = "~/.local/state/assistant-tools/tg/cache"
session_string = ""
proxy = ""
takeout = false
sleep_threshold = 10
hide_password = false

[tg.profiles.work]
session_file = "~/.local/state/assistant-tools/tg/work.session"

[x]
# Optional Chromium CDP endpoint to pull fresh x.com cookies automatically
# cdp_url = "http://127.0.0.1:9222"
# cookies_path = "~/.config/assistant-tools/x-cookies.json"
cookie_cache_ttl_seconds = 900
```

## X (Twitter)

Install the optional `x` extra (`pip install 'assistant-tools[x]'`) or use the Nix
flake, which bundles `curl-cffi`, `beautifulsoup4`, and `xclienttransaction`
lazily (no startup penalty for other `kit` commands).

### Authentication

Provide cookies via any of:

- Environment variables: `TWITTER_COOKIE_STRING` or `TWITTER_AUTH_TOKEN` + `TWITTER_CT0` (or `TWITTER_COOKIES_FILE`)
- Chromium CDP (`[x].cdp_url = "http://127.0.0.1:9222"` or `KIT_X_CDP_URL`): `kit x` pulls `x.com` cookies via `Storage.getCookies`, caches them with `0600` permissions in `~/.config/assistant-tools/x-cookies.json`, and auto-refreshes from CDP if a request returns `401`/CSRF mismatch.

```bash
kit x auth sync
kit x auth status
kit x me
```

### Reading & research

```bash
kit x feed --type following --limit 20
kit x search "nixos" --tab latest --limit 10
kit x search "nixos" --tab people --limit 10
kit x tweet https://x.com/user/status/1234567890 --replies 20
kit x tweet 1234567890 --replies 0
kit x user @handle
kit x user-tweets @handle --no-retweets --limit 20
kit x user-tweets @handle --include-replies --limit 20
kit x likes --limit 20
kit x bookmarks --limit 20
kit x lists
kit x list-tweets https://x.com/i/lists/123456789 --limit 20
kit x news --limit 15
```

### Actions

```bash
kit x post "Hello world"
kit x post --text-file ./draft.txt
kit x post --media ./pic.png
kit x post "Reply text" --reply-to https://x.com/user/status/1234567890
kit x post "Quoted take" --quote 1234567890 --media ./pic.png
kit x delete 1234567890
kit x like 1234567890
kit x unlike 1234567890
kit x retweet 1234567890
kit x unretweet 1234567890
kit x bookmark 1234567890
kit x unbookmark 1234567890
kit x follow @handle
kit x unfollow @handle
```
