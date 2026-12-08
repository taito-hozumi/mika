# mika

[日本語](README.ja.md)

Mika is a local voice memory for Apple Silicon Macs, built to minimize the daily
friction of taking meeting notes, trying to remember what was said, and feeding
that context back into an AI assistant. The goal is to record your microphone
and computer audio, transcribe it, and let you or an MCP client (such as Claude)
search what was said.

Mika itself is designed to run entirely on your Mac with no API keys and no
network calls at runtime. That said, given current speech-recognition trade-offs,
calling a cloud transcription API (the author also uses ElevenLabs models for
some workloads) can be a practical option today. Because Mika's transcription
queue accepts a pluggable Python recognizer, you can keep everything local or
wire in your own transcription backend.

## Status

Version 0.0.1 is an early developer preview. Recording and speech recognition
are not connected yet, so Mika cannot turn your voice into transcripts on its
own.

| Area | Status |
| --- | --- |
| Local store, `setup`, `doctor`, `status`, `tail`, `list`, `show` | Works |
| Search over stdio MCP (full-text, optional local ONNX embeddings and reranking) | Works |
| Import and search of Claude Code and Codex conversation logs | Works |
| Registering finished WAV files and the transcription queue | Works as a Python API; you supply the speech recognizer |
| Built-in speech recognition (Qwen3-ASR) and voice activity detection (Silero VAD) | Not yet |
| Always-on recording from a menu bar app | Not yet |
| Recording across two Macs | Not yet |

What you can try today: set up the store, import AI conversation logs, and
search them from an MCP client. The [roadmap](docs/roadmap.md) (in Japanese)
has the details.

The first milestone is this flow:

1. Say a short phrase, such as “the blue notebook is ready.”
2. Run `mika tail` to see it transcribed.
3. Ask a connected MCP client to search for the phrase.

## Requirements

An Apple Silicon Mac, Python 3.11 or later with SQLite FTS5 and the trigram
tokenizer, and [uv](https://docs.astral.sh/uv/). Development currently uses
uv 0.11 and Python 3.13, and the lock file resolves for Python 3.11 to 3.14.
The first `uv run` in a checkout downloads the locked tools, so it needs network
access or a prepared uv cache.

## Quick start

```sh
git clone https://github.com/taito-hozumi/mika.git
cd mika
uv run mika doctor   # check the environment
uv run mika setup    # create the config, database and audio directory
uv run mika status   # show paths and queue counts
```

`doctor` checks the platform, Python, SQLite FTS5 with the trigram tokenizer,
the configuration, the local search model paths and the data directory. It
reports missing setup as a warning when the data directory can be created and
exits with code 1 on any failed check. A configured model directory that is
unusable, or a configured model without the `search` extra installed, is a
failed check. For model files, `doctor` checks presence only; `mika index`
loads the embedding model and encodes a probe. `setup` creates the default TOML,
a SQLite database in WAL mode, and the audio directory. You can run it again to
keep using your existing configuration and data. New directories use mode 0700
and a new TOML uses 0600. `status` reports paths, active recording sessions,
chunk counts, and recent transcript segments when the database exists.

Run `mika` with no arguments to see all commands. `tail`, `list` and
`show <id>` read transcripts once recordings exist; on a new store `tail`
prints `No transcripts yet.` and `list` prints `No recordings yet.` `tail` prints the five most recent transcript
segments, newest first. `list` prints saved recordings and their IDs. Pass an ID
from that list to `show` to read its transcript in order and see whether the
source audio is present, missing, or marked as deleted. Diagnostic and viewing
commands never create a missing database. `index` embeds transcripts with a
local embedding model; see [Local search models](#local-search-models).
`python -m mika` is also available in the installed environment.

## Search transcripts over MCP

Prepare the optional SDK with `uv sync --locked --extra mcp` from the checkout,
or `uv sync --locked --extra mcp --extra search` to use local search models as
well. Then point your MCP client at the `mika` executable in the checkout's
virtual environment, using an absolute path:

```json
{
  "mcpServers": {
    "mika": {
      "command": "/absolute/path/to/mika/.venv/bin/mika",
      "args": ["mcp"]
    }
  }
}
```

Add `"--db", "/path/to/mika.sqlite3"` to `args` to select another database;
without it the server uses the configured data directory. The server opens the
database read-only. If it reports an older schema version, run `mika setup` once
to migrate the store.

| Tool | Arguments |
| --- | --- |
| `search_recordings` | `query`, optional `limit` (default 10, maximum 50), `cursor`, `since` and `until`, `session_id`, `recording_id`, `dedupe_seconds`, or `queries` instead of `query` |
| `read_transcript` | `recording_id`, optional `cursor` |
| `get_context` | `recording_id`, `seconds` from the recording start, optional `before_seconds` and `after_seconds` (each defaults to 60 and caps at 300), `all_tracks`, `cursor` |

`since` and `until` are Unix timestamps in seconds and keep hits whose absolute
start time (recording start plus offset) falls inside the range, inclusive.
`session_id` and `recording_id` narrow the search to one recording session or
one recording; filters given together must all match. `dedupe_seconds` keeps
only the best-ranked hit within that many seconds of another in the same
recording (default 0, off). `queries` takes 1 to 5 queries and runs them in one
call with the same limit and filters. It returns `{"searches": [...]}`, one
entry per query in input order, each with its `query` and the same fields as a
single search. A blank query yields an empty entry. `queries` cannot be combined
with `query` or `cursor`; to read further results for one of them, search that
query again with `query` and `cursor`. With `all_tracks` true, `get_context`
returns the same time window across every track of the recording’s session.

Each text excerpt includes its segment ID, recording ID, session ID, track,
start and end seconds within the recording, the recording start time
(`recorded_at`, Unix seconds), and the text. Transcripts remain readable after
source audio expires. Search uses the first 1,000 characters of each query,
and full-text search uses the first 64 distinct terms after normalization;
the `query` echoed in a `queries` response is the text as given.
Each page (for `queries`, each query's page) returns at most 200 excerpts, 2,000 characters
per excerpt, and 40,000 characters in total. If `truncated` is true, pass
`next_cursor` as `cursor` on the same tool with the same arguments. A continued
excerpt keeps its segment ID and includes its character offset as
`text_offset`. Page positions refer to the current transcript and search
results.

### How search ranks results

`search_recordings` combines up to three stages. All of them run locally.

1. Full-text search: SQLite FTS5 BM25 over Japanese character 2-grams and
   alphanumeric words. Mika first requires every query term and then falls back
   to any term, skipping common Japanese particles. Single-character Japanese
   terms use a substring check.
2. Vector search, when an embedding model is configured: the inner product of
   the query vector and L2-normalized FP16 vectors stored in SQLite or in the
   [vector snapshot](#vector-snapshot). On macOS the coarse scoring uses the
   Accelerate framework through ctypes with no extra dependency, with a
   pure-Python fallback. Mika recomputes the final scores exactly, so every path
   returns the same results. Reciprocal rank fusion merges the full-text and
   vector rankings, and ties are ordered by recording start time and segment ID.
3. Reranking, when a reranker is configured: a local cross-encoder scores the
   first `rerank_candidates` fused hits (a fixed pool). Within the pool, hits
   that match the query text or receive a positive logit come first (tier 1),
   followed by the rest (tier 2), each ordered by logit. Hits beyond the pool
   keep their fused order.

Finally, when two hits in one recording overlap by more than half of the shorter
one, Mika keeps the better-ranked hit. Strong hits are kept first, so a weak hit
never removes a strong one.

In practice, building the initial vector index (`mika index`) or loading the
local search models for the first time takes a moment, while subsequent queries
against a warm model and snapshot feel snappy in day-to-day use. Models release
automatically after `idle_release_seconds` (default 300 s) to save memory, so
the first query after an idle period incurs a brief reload.

Each search hit has `match` set to `"strong"` or `"weak"`, and each search page
has `no_match`. A hit is strong when it matches the query text in full-text
search or, within the rerank pool, receives a positive reranker logit. Without a
reranker, hits found only by vector search are weak. `no_match` is computed
across the full ranked result. It is true when there are hits and none is strong.
An empty page reports `no_match=false`.

For agents and other MCP clients:

- Treat a weak hit as a candidate that may be unrelated to the question. Read
  the surrounding transcript with `get_context` before relying on it.
- `no_match: true`, or an empty result, does not prove that something was never
  said. Automatic transcripts contain recognition errors. Try other wording, a
  wider time range, or `read_transcript`, and say that the answer was not found
  in the searched range rather than that it does not exist.
- Rank order and `match` are not guarantees of relevance. Cite the recording ID
  and seconds of the excerpts you actually used.

## Local search models

Vector search and reranking are optional. Without them, `search_recordings`
uses full-text search only. Mika runs both models on your Mac with ONNX Runtime
and never downloads models.

| Stage | Default model name | Setting for the local directory |
| --- | --- | --- |
| Embedding | `ruri-v3-30m` | `search.embedding_model_path` |
| Reranker | `japanese-reranker-xsmall-v2` | `search.reranker_model_path` |

1. Install the `search` extra: `uv sync --locked --extra mcp --extra search`
   from the checkout, or `pip install '.[mcp,search]'`. It adds only `numpy`,
   `onnxruntime` and `tokenizers`; it never installs torch, transformers or
   sentence-transformers. `tokenizers` pulls in `huggingface-hub`, but Mika
   never calls it. The core package keeps no dependencies.
2. Download `onnx/model.onnx` and `tokenizer.json` from the verified revisions
   below, check their licenses and terms, and place each model in its own
   directory, for example:

   ```text
   ~/models/ruri-v3-30m/
     model.onnx          (or onnx/model.onnx)
     tokenizer.json
   ```

3. Set the directories in `config.toml` and check them with `mika doctor`:

   ```toml
   [search]
   embedding_model = "ruri-v3-30m"
   embedding_model_path = "~/models/ruri-v3-30m"
   reranker_model = "japanese-reranker-xsmall-v2"
   reranker_model_path = "~/models/japanese-reranker-xsmall-v2"
   rerank_candidates = 30
   idle_release_seconds = 300
   ```

4. Run `mika index` to embed existing transcripts and write the vector
   snapshot, then start or restart `mika mcp`.

An empty path keeps that stage off. You can enable the embedding model, the
reranker, or both. Relative model paths in TOML are resolved from the configuration
file's directory. Relative paths in environment variables use the current working
directory. In both cases, `~/` uses your home directory. A path must be an
existing local directory: a remote model ID such as `org/model` is rejected.
`rerank_candidates` sets the rerank pool size, from 1 to 200 (default 30).
Each loaded model is released after `idle_release_seconds` without use
(default 300; 0 keeps it loaded) and loads again on the next request.

These FP32 ONNX builds were verified on Apple Silicon:

| Model | ONNX graph | Tokenizer | License |
| --- | --- | --- | --- |
| Ruri v3 30M | [`onnx/model.onnx` from `onnx-community/ruri-v3-30m-ONNX`](https://huggingface.co/onnx-community/ruri-v3-30m-ONNX/blob/1b41a27f31213fc55a9c4653c067770e39406408/onnx/model.onnx) | [`tokenizer.json` from `cl-nagoya/ruri-v3-30m`](https://huggingface.co/cl-nagoya/ruri-v3-30m/blob/24899e5de370b56d179604a007c0d727bf144504/tokenizer.json) | Apache-2.0 |
| Japanese Reranker XSmall v2 | [`onnx/model.onnx` from `hotchpotch/japanese-reranker-xsmall-v2`](https://huggingface.co/hotchpotch/japanese-reranker-xsmall-v2/blob/de99fd2f16c7b5df1df1bcc1d9ad2c16d88ce93a/onnx/model.onnx) | [`tokenizer.json` from the same revision](https://huggingface.co/hotchpotch/japanese-reranker-xsmall-v2/blob/de99fd2f16c7b5df1df1bcc1d9ad2c16d88ce93a/tokenizer.json) | MIT |

The Ruri vectors had cosine similarity above 0.999999 to the official PyTorch
vectors on the Japanese examples tested. Reranker logits agreed with the
PyTorch CrossEncoder within 0.004 on the tested pairs. Both builds worked
together in `mika index` and MCP search on synthetic transcripts. A relevant
passage can still receive a negative logit and appear as a weak hit.

See [Technical details](#technical-details) for the model input and output
contract, the runtime settings and how `mika index` keys vectors to model files.

## Import and search local AI conversations

In `config.toml`, enable the feature and each source you want to use. List the
individual JSONL files you have chosen. Relative paths use the directory
containing the configuration file, and `~/` uses your home directory.

```toml
[agent_logs]
enabled = true
claude_code = true
claude_code_paths = ["selected/claude.jsonl"]
codex = true
codex_paths = ["selected/codex.jsonl"]
```

Run `mika import-agent-logs` after adding files or appending messages. Mika opens
only the listed files for enabled sources and leaves the originals and their
sidecars untouched. An incomplete final line is retried when its newline
arrives. Lines may be up to 8 MiB including the newline; a longer line is
skipped once its newline arrives. After an oversized Codex row, messages are
skipped until the next valid `session_meta`, so they are never attributed to
the wrong conversation. The importer reports counts of skipped rows
and non-text blocks without logging their contents.

Supported UTF-8 JSONL formats are fixed by the
[synthetic fixtures](tests/fixtures/agent_logs/).

| Source | Supported records |
| --- | --- |
| Claude Code | `user` and `assistant` rows with `sessionId`, `uuid`, `timestamp`, and `message.content` as a string or `text` blocks |
| Codex | Rollout `session_meta` with `payload.id`, then timestamped `response_item` rows with `payload.type = "message"`, user or assistant role, and `input_text` or `output_text` blocks. Uses `payload.id` when present and derives a stable message ID from the timestamp, role and redacted text otherwise. |

Before storing or indexing text, Mika masks PEM private keys, common token
formats, Bearer and Basic credentials, and the values of fields whose names
contain terms such as `password`, `secret`, `token`, `api_key`, `authorization`
or `cookie` (for example `x-api-key` or `GITHUB_TOKEN`). It also masks the
values of long CLI options such as `--password`, `.netrc` password fields, the
whole value of `Cookie` and `Set-Cookie` headers, and the password in URL
userinfo (`https://user:[REDACTED]@host/`). It keeps the fields that follow
and counters such as `max_tokens` and `token_count`. It uses opaque
IDs for provenance fields containing paths or recognized secrets. Masking is pattern-based: a secret in a form Mika
does not recognize is stored as written and can be returned to the connected
MCP client, so choose the files you import with care.

Start or restart `mika mcp` after editing the settings. When `agent_logs.enabled`
is true, the stdio server also offers these tools.

| Tool | Arguments |
| --- | --- |
| `search_agent_logs` | `query`, optional `limit` (default 10, maximum 50), `cursor` |
| `read_agent_session` | `source` (`claude_code` or `codex`), `conversation_id` from search, optional `cursor` |

Each message includes its source, conversation ID, message ID, timestamp, role
and text. Both tools use the transcript page limits and `truncated`,
`next_cursor` and `text_offset` fields. Turning a source off hides its
previously imported messages from both tools. Removing a file from the path
list only stops future imports from it, and a message whose ID was already
imported keeps its first imported text: imported messages stay searchable
while their source is on. The connected MCP client receives the returned text.

## Configuration and data

| Location | Override order, highest priority first |
| --- | --- |
| TOML configuration | `MIKA_CONFIG`, `$MIKA_HOME/config.toml`, `$XDG_CONFIG_HOME/mika/config.toml`, `~/.config/mika/config.toml` |
| Data directory | `MIKA_DATA_DIR`, `$MIKA_HOME/data`, `$XDG_DATA_HOME/mika`, `~/.local/share/mika` |

The data directory contains `mika.sqlite3`, an `audio/` directory for source
audio, and an `index/` directory for vector snapshots. Mika creates a missing
data directory and database readable only by your user and leaves the
permissions of existing directories and files unchanged. An absent TOML file
uses defaults. Unknown keys and invalid values are configuration errors.
Loading settings creates no files.

Commands that write, such as `setup`, `index` and `import-agent-logs`, migrate
an older database in one transaction and leave it unchanged if the migration
fails. Read-only commands and the MCP server never migrate; they report the
version and how to migrate instead.

The defaults are shown below. `[asr]` and `[vad]` are read by the transcription
worker API. `[dual_mac]` is reserved and has no effect yet.

```toml
audio_retention_days = 7

[asr]
model = "Qwen3-ASR-1.7B-8bit"
residency = "resident"
idle_release_seconds = 60

[vad]
enabled = true
threshold = 0.5

[search]
embedding_model = "ruri-v3-30m"
embedding_model_path = ""
reranker_model = "japanese-reranker-xsmall-v2"
reranker_model_path = ""
rerank_candidates = 30
idle_release_seconds = 300

[agent_logs]
enabled = false
claude_code = false
codex = false
claude_code_paths = []
codex_paths = []

[dual_mac]
enabled = false
peer_name = ""
```

Set `audio_retention_days = 0` to disable automatic deletion. On periodic runs,
the worker expires source WAVs in closed sessions once all their chunks are
done and the configured number of days has elapsed since the end of the WAV.
The worker skips recordings with a symbolic link in `audio/` or below it; the
data directory itself may be, or sit under, a symbolic link. It preserves
transcripts and their recording references. For a 16 GB Mac, choose
`residency = "release_when_idle"` to free model memory after the configured idle
interval.

Environment overrides take priority over TOML and defaults.

| Environment variable | TOML key |
| --- | --- |
| `MIKA_ASR_MODEL` | `asr.model` |
| `MIKA_ASR_RESIDENCY` | `asr.residency` |
| `MIKA_ASR_IDLE_RELEASE_SECONDS` | `asr.idle_release_seconds` |
| `MIKA_VAD_ENABLED` | `vad.enabled` |
| `MIKA_AUDIO_RETENTION_DAYS` | `audio_retention_days` |
| `MIKA_EMBEDDING_MODEL` | `search.embedding_model` |
| `MIKA_EMBEDDING_MODEL_PATH` | `search.embedding_model_path` |
| `MIKA_RERANKER_MODEL_PATH` | `search.reranker_model_path` |
| `MIKA_AGENT_LOGS_ENABLED` | `agent_logs.enabled` |

Use `true` or `false` for boolean overrides. An empty model path variable turns
that stage off.

## Privacy

Mika is designed to process recordings and transcripts locally. It makes no
network requests at runtime: transcripts, embeddings and search stay on your
Mac, and models are local files that you place yourself. The tests use
synthetic data only. Get participants’ consent and follow applicable laws when
recording.

The stdio server returns transcript text to the MCP client you connect. If that
client uses a cloud model, the text leaves your Mac. Likewise, if you plug a
cloud speech-to-text API into the transcription queue, audio leaves your Mac.
Review each provider's data handling first.

## Development

```sh
uv sync --locked --extra mcp
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

Tests use synthetic data and temporary directories only. Add `--extra search`
to the sync to try local search models. [AGENTS.md](AGENTS.md) holds the same
rules for AI coding agents. Bug reports, small fixes, and documentation
improvements are welcome. Because Mika is still in an early stage, please open
an issue to discuss larger features before sending a pull request.

## Technical details

### Model inputs and outputs

Mika expects these model inputs and outputs:

- Inputs named `input_ids`, `attention_mask` and optionally `token_type_ids`.
  Text is truncated to 512 tokens.
- For the embedding model, a first output shaped `[batch, dim]`, or
  `[batch, tokens, dim]`, which Mika mean-pools with the attention mask.
  Queries get the prefix `検索クエリ: ` and transcripts `検索文書: `, as
  ruri-v3 expects. Vectors are L2-normalized and stored as FP16.
- For the reranker, one raw logit per query and document pair, shaped `[batch]`
  or `[batch, 1]`.

ONNX Runtime runs on the CPU execution provider with 2 intra-op threads,
1 inter-op thread and no CPU memory arena. Inputs are sorted by length and run
in batches of 4. Models load on first use. Mika rejects non-finite outputs. If
the embedding model cannot load or encode a query, search falls back to
full-text search. If the reranker fails, the stage-one order is kept. A model
load failure disables that stage for the running process and preserves existing
vectors. `mika index` loads only the embedding model. When `mika mcp` starts, it
writes one warning to stderr for each configured model stage whose directory
or dependencies are unusable and serves search with the remaining stages; with
neither, search is full-text only. `mika doctor` reports such a model as `NG`.
A model whose files are present but whose contents are broken passes these
startup checks and `doctor`; it fails when first loaded, and that stage then
falls back as described above. Run `mika index` to load the embedding model
and catch this early.

### Indexing

`mika index` embeds the transcript segments that have no vector for the
configured `embedding_model` yet, then writes the vector snapshot. It exits with
code 1 when the database is not set up, no embedding path is set, the model
cannot be loaded, or any segment could not be embedded. It loads the model and
encodes a probe text before touching the index, so a broken model never removes
existing vectors. Only one index run or transcription worker uses the database
at a time; a second one exits with a message. Run it again after new
transcripts arrive; a transcription worker given an embedding loader keeps the
index up to date as well. The transcription worker, `mika index` and `mika mcp`
share the `name@fingerprint` embedding model key (`ruri-v3-30m@<16 hex digits>`).
The fingerprint covers `model.onnx`, `tokenizer.json` and every other file in
the directory that holds `model.onnx` and its subdirectories (ONNX external data
can use any name), except other `.onnx` graphs, hidden files such as `.git` or
`.DS_Store`, and README or LICENSE files. Symbolic links to files or directories
are followed, as ONNX Runtime follows them. Point the setting at a directory that
holds only the ONNX export to keep hashing fast. Mika checks that fingerprint when loading or reloading a
model. If the files changed, restart Mika or run `mika index`. A new key causes
transcripts to be re-embedded. Old vectors stay until the new model has written
its first batch.

### Vector snapshot

Writers (`mika index` and the transcription worker) publish a read-only copy
of the vectors at `index/vectors-<hash>.bin` next to the database, where
`<hash>` is derived from the embedding model key. The file uses mode 0600 in a
0700 directory and is replaced atomically. Readers such as `mika mcp`
memory-map it read-only and share it. When a reader maps the file it verifies a
SHA-256 of the payload and the consistency of every column. Before every search
it checks that the store ID, embedding generation, generation token and SQLite
schema version still match the database, that the triggers maintaining that
state are present, and that the path still points to the same regular file at
its original size. Every hit from the snapshot is checked again against SQLite
before it is returned. A missing, stale or corrupt snapshot is ignored, and search falls back to
scanning SQLite with identical results. You can delete the file at any
time; `mika index` writes it again.

On a synthetic micro-benchmark (random vectors, 50,000 rows × 256 dimensions,
Apple Silicon, best of 5 runs), one query took 43.5 ms with the SQLite scan and
4.6 ms with the snapshot, and five batched queries took 52.5 ms and 14.5 ms.
These numbers are not measurements with real models or transcripts.

## License

[MIT](LICENSE).
