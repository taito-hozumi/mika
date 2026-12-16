# mika

**Search what you said in a meeting and what your coding agent wrote, all on your Mac.**

![macOS 14.2+](https://img.shields.io/badge/macOS-14.2%2B-334155) ![Apple Silicon](https://img.shields.io/badge/Apple_Silicon-334155) ![Local-only](https://img.shields.io/badge/Local--only-087F72) ![No PyTorch](https://img.shields.io/badge/No_PyTorch-087F72) [![MIT](https://img.shields.io/badge/license-MIT-5253AA)](LICENSE)

[日本語](README.ja.md) · [Quick start](#quick-start) · [Full guide](docs/details.md)

![Mic, system audio and AI logs → local transcription and search → SQLite, mmap and stdio MCP](docs/assets/architecture.png)

## Why Mika?

- **No dedicated recorder.** Use your Mac instead of carrying a device like PLAUD. Core Audio Tap captures system audio on a separate track from your mic.
- **Offline transcription.** After setup, Mika needs no API key or cloud upload. It forces offline model loading for Qwen3-ASR on MLX.
- **Up to three search stages.** Start with SQLite full-text search. Add ONNX embeddings and reranking for meaning and relevance, without PyTorch or Transformers.
- **Ask from Claude Code or Codex.** Connect over stdio MCP to find the recording and timestamp behind a quote, or search AI logs you explicitly import.

> Get consent before recording. Cloud-based MCP clients can send returned text off your Mac. [Privacy](docs/details.md#privacy)

## Quick start

**`pip install mika` installs a different project.** The distribution name here is `mika-voice-memory`. The command and Python import remain `mika`. Use this checkout for recording because the wheel does not include the Swift helper.

Aim for a **five-minute first transcript** with the [prerequisites](docs/details.md#requirements) ready. Allow extra time for builds, downloads (~2.47 GB) and permission prompts.

```sh
git clone https://github.com/taito-hozumi/mika.git
cd mika
uv sync --locked --extra asr --extra mcp --extra setup
.venv/bin/mika init
.venv/bin/mika record --source mic --rotate-seconds 10
# Allow microphone access, say "blue notebook", press Ctrl+C once and wait.
.venv/bin/mika tail
```

In `mika init`, choose `speech` and approve the helper build if needed. Enter absolute paths or choose `fetch` for ASR and VAD. Press Enter to skip optional search models. Review each source, license and size. Only approved models are downloaded. Hosts see your IP address and requested files. Recording, transcription and search run offline.

- If no transcript appears, check `.venv/bin/mika status` for pending or failed chunks, [permissions](docs/details.md#permissions) and, if needed, run `.venv/bin/mika worker --once`.
- For recording only, use `init --profile record` and `record --no-transcribe`. For storage only, use `init --profile storage --offline`. For search models, add `--extra search` at sync and run `mika index` for existing data. Include every extra you need each time you sync.
- [Manual placement](docs/details.md#speech-recognition-models) and `mika setup` still work. Editing existing TOML requires the `setup` extra.
- AI clients may send results off your Mac. Run `.venv/bin/mika init --print-mcp codex` to print registration instructions. Also accepts `claude-code` and `claude-desktop`. No client files are edited. [Connection guide](docs/details.md#search-transcripts-over-mcp)

## Status

v0.3.0 · Developer preview · [Roadmap](docs/roadmap.md) (Japanese)

| Area | Status |
| --- | --- |
| Local store, `init`, `setup`, `doctor`, `status`, `tail`, `list`, `show` | Works |
| Recording the microphone and system audio with `mika record` and the Swift helper | Works |
| Local speech recognition (Qwen3-ASR on MLX) and voice activity detection (Silero VAD) | Works with approved downloads or local paths |
| Transcription worker `mika worker` (always on, or `--once`) | Works |
| Search over stdio MCP (full-text, optional local ONNX embeddings and reranking) | Works |
| Import and search of Claude Code and Codex conversation logs | Works |
| Start and stop recording from the menu bar | Works (build from source) |
| Screen context (frontmost app and visible apps on each display while recording) | Off by default. Window titles for allowed apps and MCP access are separate opt-ins. |
| Recording across two Macs | Not yet |

After setting up the CLI and recorder, run `./menubar/scripts/package-app.sh --dmg` from the repository root. It creates an ad-hoc signed `Mika.app` and `Mika-0.3.0.dmg` in `menubar/.build/`. Run `mika init --write-cli` before opening the app. If no CLI is saved, Mika automatically connects to the trusted environment in `cli.json` and saves it. To connect manually, open the advanced settings under 詳細設定.

## Full guide

- <a name="requirements"></a>[Requirements](docs/details.md#requirements) · <a name="record-and-transcribe"></a>[Record and transcribe](docs/details.md#record-and-transcribe) · <a name="speech-recognition-models"></a>[Models](docs/details.md#speech-recognition-models) · <a name="record"></a>[Recording](docs/details.md#record) · <a name="permissions"></a>[Permissions](docs/details.md#permissions) · <a name="try-the-first-milestone"></a>[First test](docs/details.md#try-the-first-milestone)
- <a name="interrupted-recordings"></a>[Interrupted recordings](docs/details.md#interrupted-recordings) · <a name="transcription-worker"></a>[Worker](docs/details.md#transcription-worker) · <a name="configuration-and-data"></a>[Configuration and data](docs/details.md#configuration-and-data)
- <a name="search-transcripts-over-mcp"></a>[MCP](docs/details.md#search-transcripts-over-mcp) · <a name="how-search-ranks-results"></a>[Ranking](docs/details.md#how-search-ranks-results) · <a name="local-search-models"></a>[Search models](docs/details.md#local-search-models) · <a name="import-and-search-local-ai-conversations"></a>[AI logs](docs/details.md#import-and-search-local-ai-conversations)
- <a name="screen-context"></a>[Screen context](docs/details.md#screen-context) · <a name="known-limitations"></a>[Known limitations](docs/details.md#known-limitations) · <a name="privacy"></a>[Privacy](docs/details.md#privacy) · <a name="development"></a>[Development](docs/details.md#development)
- <a name="technical-details"></a>[Technical details](docs/details.md#technical-details) · <a name="model-inputs-and-outputs"></a>[Model I/O](docs/details.md#model-inputs-and-outputs) · <a name="indexing"></a>[Indexing](docs/details.md#indexing) · <a name="vector-snapshot"></a>[Vector snapshot](docs/details.md#vector-snapshot)

## License

[MIT](LICENSE).
