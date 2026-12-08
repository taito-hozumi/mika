# mika-recorder ↔ Python contract (v1)

Location: `recorder/` at the repository root (a Swift package). The build
produces a single executable named `mika-recorder`.

Build: `swift build -c release --package-path recorder` produces
`recorder/.build/release/mika-recorder`.

Target: Apple Silicon, macOS 14.2 or later (`platforms: [.macOS("14.2")]`).

## Commands

- `mika-recorder --version` writes one line, `mika-recorder 0.1.0`, to stdout and exits with code 0.
- `mika-recorder check --source mic|system|both` writes one JSON line to stdout and exits with code 0.

  ```json
  {"event":"check","macos":"14.x.y","supported":true,"mic":"authorized|denied|not_determined|restricted","system":"unknown|authorized|denied"}
  ```

  This command shows no dialogs and does not request microphone permission.
  Before macOS 14.2 it reports `"supported":false` and includes a `"reason"`.
- `mika-recorder record --source mic|system|both --out-dir <absolute-path> [--rotate-seconds 60] [--synthetic <sine|silence>] [--synthetic-hz 440] [--duration <seconds>]`
  - `--out-dir` must be an existing absolute directory. The helper opens it
    at startup and rejects a symbolic link as its final path component. Python
    creates and passes `audio/<session-id>/`.
  - `--rotate-seconds` is an integer from 1 to 86400 inclusive and defaults to 60.
  - With `--synthetic`, the helper generates a waveform in real time for every
    selected track without opening any real devices or showing any permission
    dialogs. This mode is for tests and end-to-end checks.
  - With `--duration`, the helper stops automatically after the specified
    number of seconds and finalizes its files as it does for SIGINT.

## Recording files

- Format: RIFF WAVE, signed 16-bit little-endian PCM, 16000 Hz, mono. The
  helper sets the correct sizes in the header when it finalizes a file.
- The tracks are `mic` and `system`. With `--source both`, the helper
  writes the two tracks independently. Either track can also be recorded alone.
- Final name: `<track>-<start-unix-ms>-<six-digit-sequence>.wav`, for example
  `mic-1765180800123-000001.wav`. Each track starts its numbering at 1.
- While writing, the helper uses `.<final-name>.partial` in the same directory.
  It finalizes the header, calls fsync, then atomically moves the file to its
  final name using `renameatx_np(RENAME_EXCL)` relative to the directory
  descriptor. An existing final name causes an error and is preserved.
- Each track finalizes a file and starts a new one every `--rotate-seconds`.
  Rotation uses the sample count, 16000 × N frames, independent of elapsed time.
- A track also starts a new file when its capture configuration changes,
  when audio is dropped, or when an input timestamp differs from the expected
  time by more than 0.5 seconds. The new file uses the next batch's wall-clock time.
- The helper never finalizes a zero-frame file and removes its temporary file.

Each input generation has a bounded, preallocated ring. Its 256 slots hold
only the metadata of a callback's batch; the samples of all waiting batches
share one buffer of four seconds of input at the current sample rate and
channel count (at least two of the largest batches). Each batch is placed
contiguously after the previous one, or at the start of the buffer when the end
has no room; a batch that does not fit is dropped and reported as an `overrun`.
A single batch may hold at least 8,192 frames or half a second of input,
whichever is larger. System capture also accounts for the aggregate device's
reported IOProc buffer sizes when available. The recorder sizes a new ring
before installing a new callback. The callback copies into the existing buffer
without allocating or locking. For example, 96 kHz with 18 channels keeps about
28 MB resident (32 slots of half a second each kept about 110 MB).

## Stdout

Stdout uses JSON Lines, with one event per line and an immediate flush.

- `{"event":"ready","version":"0.1.0","tracks":["mic","system"],"synthetic":false}`
  Appears once after capture starts.
- `{"event":"segment","track":"mic","path":"mic-1765180800123-000001.wav","started_at":1765180800.123,"frames":960000,"sample_rate":16000}`
  Appears each time a file is finalized. `path` is the filename relative to
  `--out-dir`. `started_at` is the wall-clock time of the file's first sample,
  in fractional Unix seconds. The filename and event share the same rounded
  Unix millisecond.
- `{"event":"warning","track":"system","code":"silent","message":"..."}`
  The warning codes are:
  - `device_changed`: the helper detected a configuration change and will
    try to reopen the input. A temporarily unusable sample rate or channel
    count triggers retries about every 100 ms for up to five seconds while
    other tracks continue. If the format fails to recover or reopening fails
    for another reason, the helper finalizes available audio and emits `error`.
  - `stalled`: the track received no batches for five seconds. One warning
    is emitted per stall, including when reopening first encounters an
    unavailable format. Batches arriving again enable the next warning.
  - `overrun`: the bounded capture buffer dropped input frames. The
    message includes the number of dropped frames.
  - `gap`: a timestamp differed from its expected value by more than 0.5
    seconds, either forward or backward.
  - `silent`: the system audio track produced ten continuous seconds of
    zero-valued PCM. This may indicate quiet playback or missing permission.
- `{"event":"error","message":"..."}`
  Indicates a fatal error. The helper finalizes any files it can before
  emitting this event and immediately exits with a nonzero status.
- `{"event":"stopped"}`
  Appears as the final line once all remaining track audio is finalized.
  The helper then exits with code 0.

Stdout is reserved for JSON during recording. Human-readable explanations and
logs go to stderr.

## Stopping

- On SIGINT, SIGTERM, or SIGHUP, the helper stops capture, finalizes each track's
  remaining audio if it has at least one frame, emits the corresponding
  `segment` events, emits `stopped`, and exits with code 0.
- EOF on stdin stops the helper the same way, including if the parent exits.
- If a stdout event write returns EPIPE, the helper stops capture and
  suppresses further stdout writes. It drains each track, flushes the
  converters and finalizes the remaining WAVs before reporting the closed pipe
  on stderr and exiting with code 1.
- The helper blocks these signals at program entry. Before then, the child
  uses the signal mask it inherited from its launcher.
- Python launches the helper with `start_new_session=True` in a separate
  process group, so terminal Ctrl+C does not reach the helper directly.
  Python closes stdin first, sends SIGTERM once `ready` has arrived, reads
  stdout until EOF, and then runs `ingest end`.

## Python responsibilities

- Python handles `ingest start`, `ingest add`, `ingest end`, and all database
  operations. The Swift helper does not access SQLite.
- On each `segment` event, Python calls
  `ingest.add(session, track, started_at, path="<session-id>/<file>")`.
- Python remembers the store ID and the start time of the session it created. Every
  `ingest add`, `ingest end` and removal of an unused session checks both inside its
  write transaction (`index_state.store_id`, `sessions.started_at`). If the database was
  replaced meanwhile, nothing is written: Python leaves the files in `--out-dir`, says
  why once, stops the helper and exits nonzero. `python -m mika.ingest add|end` accepts
  the same check as the optional `--store-id` and `--session-started-at` (given
  together). The transcription thread of `mika record` reads `index_state.store_id`
  before each chunk and stops when it is not the store the recording started in.

## Python side of stopping and recovery

- On a stop request, Python first closes the helper's stdin. It sends SIGTERM only
  after the `ready` event, because the helper may not have installed its signal
  handlers before then; a stop requested earlier is delivered by EOF, or by SIGTERM
  as soon as `ready` arrives. If the helper has not exited 30 seconds after the stop
  request, Python kills it. Python treats its own SIGINT, SIGTERM and a first SIGHUP
  alike. A later SIGHUP is ignored, and a SIGHUP that was ignored when Python started
  stays ignored (nohup).
- Python compares `ready.version` with its own version and warns on a mismatch, and
  rejects a `segment` event whose `track` differs from the track in the file name.
  It passes `--duration` with every digit and accepts only the range the helper
  does (more than 0 and less than 576460752303423 seconds).
- Python starts transcribing when `ready` arrives, unless a stop was requested first: a
  stop before `ready` never starts on the transcription queue, even when `ready` still
  arrives. If the helper exits before `ready`, or a stop came before `ready`, and no file
  was finalized, Python removes the session it created. Files it did finalize are
  registered and stay queued; with transcription on, Python reports how many of their
  chunks wait and exits with 3. A repeated `ready` changes nothing.

### The session lock file

- Python creates `--out-dir` exclusively for each session and never reuses an existing
  directory. While recording it keeps `.mika-recording.lock` in that directory locked
  with flock(2) and passes the locked descriptor to the helper (`pass_fds`), so the
  lock stays held until both processes have exited. The helper keeps inherited
  descriptors open until it exits, does not hand them to child processes (it spawns
  none), and does not create, remove or rename the lock file.
- The lock file holds a space-padded JSON object, the marker: `session_id`,
  `started_at` and `store_id` (all three present; `store_id` may be null), naming the
  session of that database. It stays in the
  directory after the session closes, as the sign that Mika created the directory.
- The lock file starts as `.recording-<pid>-<random>.lock` in `audio/`, created and
  locked in one step (`O_EXLOCK`), and the directory is flushed (fsync) so the name
  survives a power loss. The session row is inserted in a transaction, and the marker
  is written and flushed into the file before that transaction commits: a committed
  row always has a marker naming it, and a start that dies before the commit leaves a
  marker naming a row that does not exist (or has another start time). Python then
  creates `--out-dir`, moves the file into it, and flushes both directories before it
  starts the helper.
- Ownership is judged one way everywhere (recovery, expiry, cleanup): Python opens the
  lock file without following links, locks it exclusively without waiting, checks that
  the name still refers to the locked file (device and inode), and only then reads the
  marker. The outcome is one of five:
  - owned: the marker matches the session's ID, start time and store ID. Python keeps
    the lock until it has finished with the directory (registered and closed the
    session, or removed files).
  - foreign: a valid marker that names another session or store.
  - busy: a lock it cannot take, a lock file removed or replaced while it was being
    locked, or a marker it cannot read right now. Nothing is touched; a later run tries
    again.
  - unknown: an empty or damaged marker (a missing key included), or a lock file that is
    not a regular file (a directory, a symbolic link). It proves nothing: such a
    directory is neither recovered nor cleaned up, and expiry leaves its file and the
    database row alone. `mika doctor` warns about these directories.
  - absent: no lock file at all (a session written through `python -m mika.ingest`).

### Registration and recovery

- Before `ingest end`, Python lists `--out-dir` and registers every finalized
  `<track>-<start-unix-ms>-<sequence>.wav` that the database does not list for the
  session at that moment (for example, after a helper crash, or after an older copy of
  the same store was restored), taking the track and start time from the file name.
  Earlier failed registrations are retried. `ingest end` then receives the paths it
  found registered and checks, in its own transaction, that the database still lists
  every one; otherwise the session stays open for the recovery below. A file that cannot be read for the moment
  (permissions, too many open files, I/O errors) is held back alone and the other
  files are still registered, while recording and at the end. SQLITE_BUSY and
  SQLITE_LOCKED affect every file: the remaining files wait together. At the end
  they are retried for up to 30 seconds in all. After a stop request, the 30 seconds
  count from the request, and `segment` events that arrive afterwards only add their
  file to the final pass. Once the 30 seconds are over (checked before each retry and
  each file), every file still left gets a single attempt with a 0.2-second busy
  timeout, and a database that is still busy ends the pass. If a file still cannot be
  registered, the session stays open. `.partial` files are never registered.
- If the Python process dies, the helper stops on stdin EOF and still finalizes its
  last file. The session stays open and stays locked until the helper exits; then the
  next `mika record`, `mika worker` or `mika setup` takes the lock as above, registers
  its finalized files and closes it at the end of its last file. Symbolic links and
  invalid WAV files are reported and skipped.
- A start that died before its lock file moved into `--out-dir` leaves the temporary
  file in `audio/`, unlocked. Recovery locks it and checks that the name still refers
  to the same file (device and inode); a file that moved meanwhile belongs to the
  session directory and is handled as above. An empty file comes from a start that
  died before writing the marker, before any row could commit, and is removed. A
  marker of another store is left alone, and so is a file that cannot be read right
  now (the next run retries). Otherwise the session the marker names is closed empty,
  but only if that row is open without recordings, no other temporary file with the
  same marker is still locked, and `audio/<id>/` holds no lock file of a start that got
  further. Recovery never removes a directory here: an empty `audio/<id>/` that the
  start may have created cannot be told from one that already existed.
- Leftover `.<track>-<start-unix-ms>-<sequence>.wav.partial` files are removed with the
  session's directory after the audio retention period, and only from directories
  that are owned by that session by the check above. Every entry is checked before
  anything is removed, and the lock file is removed last (then the directory), so a
  pass that fails halfway leaves the marker for the next one. If only removing the
  directory fails, the marker is written back into a new lock file. Expiring a finalized WAV
  follows the same check: busy or unknown means the file and the row stay as they are;
  foreign means the file at that path is not the recording's, so it stays and the
  recording's audio counts as gone; owned or absent removes only the registered file.

### Handing over transcription

- One process at a time transcribes a database: it holds the `.service.lock` sidecar
  and writes `running` or `closing` into it. A worker writes `closing` before its last
  look at the queue and as soon as it is asked to stop (even while a model call keeps
  its main thread busy).
- A worker takes the lock as `closing` and writes `running` only once a stop request
  can reach it; a stop that came before writes `closing` again right after. A finite
  run checks for a stop before it tries the lock.
- When the recording ends and another worker holds the lock with a state read as
  `running`, Python leaves the rest to it and exits with 0. With `closing`, or a state
  it cannot read, it waits up to 10 seconds for that worker to release the lock and
  then transcribes the rest itself; if the lock is not released in time, Python
  reports how many chunks are still queued and exits with 3 (0 when none is queued).
