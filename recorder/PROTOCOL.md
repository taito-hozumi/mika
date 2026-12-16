# mika-recorder ↔ Python contract (v1)

Location: `recorder/` at the repository root (a Swift package). The build
produces a single executable named `mika-recorder`.

Build: `swift build -c release --package-path recorder` produces
`recorder/.build/release/mika-recorder`.

Target: Apple Silicon, macOS 14.2 or later (`platforms: [.macOS("14.2")]`).

## Commands

- `mika-recorder --version` writes one line, `mika-recorder 0.3.0`, to stdout and exits with code 0.
- `mika-recorder check --source mic|system|both` writes one JSON line to stdout and exits with code 0.

  ```json
  {"event":"check","macos":"14.x.y","supported":true,"mic":"authorized|denied|not_determined|restricted","system":"unknown|authorized|denied"}
  ```

  This command shows no dialogs and does not request microphone permission.
  Before macOS 14.2 it reports `"supported":false` and includes a `"reason"`.
- `mika-recorder devices [--mic-device <UID>]` writes one JSON line to stdout and exits with code 0.

  ```json
  {"event":"devices","inputs":[{"uid":"...","name":"...","transport":"bltn","input_channels":1,"default":true,"usable":true}],"mic":{"uid":"...","name":"...","transport":"bltn","reason":"default","message":"..."}}
  ```

  `inputs` lists the visible input devices that are alive and have input channels.
  `input_channels` is `null` for a device whose input channels Core Audio could not
  read at that moment (it is still listed).
  `transport` is the four-character Core Audio transport type (`bltn` built-in,
  `usb `, `blue`/`blea` Bluetooth, `ccwl`/`ccwd` Continuity Camera, `grup`/`fgrp`
  aggregate, `virt` virtual, and so on; a value that is not printable shows as hex,
  and `null` means Core Audio did not report it). `usable` is false for devices
  the helper never opens, even when pinned; such a device also has
  `unusable_reason`, a sentence saying why (for example that it is an aggregate
  device, or that its input format is not one the helper takes). `mic` is the
  microphone `record` would open now, with `--mic-device` as given (see
  "Microphone selection"), stream formats included: `devices` and `record` (when it
  starts and when it reopens the microphone) make this decision with the same
  function. When there is none, `mic` is `null` and `message` explains why: no
  device qualifies, the pinned device is an aggregate, or the device that would be
  chosen has input stream formats that are not settled yet (usually in the middle
  of a change) or input channels Core Audio could not read. In those last cases `record` started at the same moment fails with an
  `error` carrying the same message, and a reopen while recording retries it; the
  helper does not move to another microphone instead, because such a device is
  usually the intended one changing its format, and a microphone chosen at the start
  is kept for the whole recording. When Core Audio cannot list the devices,
  `devices` emits `error` and exits with a nonzero status, except with a
  `--mic-device` UID that has the helper's own private prefix: that is refused
  before Core Audio is asked anything, so `mic` is `null` with the aggregate
  message and `inputs` is empty when the list cannot be read. This
  command only reads device properties, stream formats included: it starts no
  audio IO, changes no device setting and shows no permission dialog.
- `mika-recorder record --source mic|system|both --out-dir <absolute-path> [--rotate-seconds 60] [--synthetic <sine|silence>] [--synthetic-hz 440] [--duration <seconds>] [--mic-device <UID>] [--mic-suspended] [--exclude-bundle-id <ID>] [--exclude-bundle-prefix <prefix>]`
  - `--out-dir` must be an existing absolute directory. The helper opens it
    at startup and rejects a symbolic link as its final path component. Python
    creates and passes `audio/<session-id>/`.
  - `--rotate-seconds` is an integer from 1 to 86400 inclusive and defaults to 60.
  - With `--synthetic`, the helper generates a waveform in real time for every
    selected track without opening any real devices or showing any permission
    dialogs. This mode is for tests and end-to-end checks.
  - With `--duration`, the helper stops automatically after the specified
    number of seconds and finalizes its files as it does for SIGINT.
  - `--mic-device` pins the microphone by its Core Audio device UID, as `devices`
    lists it. It applies to the `mic` track and is ignored with `--synthetic`.
    Pinning an aggregate device is an `error`, whatever its input channels (none,
    or unreadable), when it is hidden, and including the helper's own private
    aggregate (see "Microphone selection").

### System audio exclusions

Python expands the media preset and any custom IDs into repeatable
`--exclude-bundle-id` and `--exclude-bundle-prefix` arguments. The helper matches
case-insensitively, always excludes itself, and refreshes its tap when the
Core Audio process list changes. It retries every three seconds. A previously
excluded process stays excluded while its bundle ID is unavailable. The
`exclusion_update_failed` warning means exclusions may be incomplete.

## Microphone control

Keep stdin open. EOF and a version 1 `stop` request both finalize the recording.
Each command is a single UTF-8 JSON line, up to 4096 bytes before the newline.
Omitting `v` selects version 1. Unknown versions and malformed lines are ignored.

```json
{"v":1,"cmd":"suspend_mic","request_id":"example"}
{"v":1,"cmd":"stop"}
```

With `--source both`, `suspend_mic` releases microphone IO and cancels pending
reopens. The system tap continues. Digital silence on the 16 kHz mono PCM16
microphone track follows the host clock. `--mic-suspended` skips microphone
authorization, selection and IO from startup. Other sources reject the flag
and answer suspension requests with `failed`.

```json
{"v":1,"event":"mic_state","state":"suspended","request_id":"example"}
```

The helper reports `active` or `suspended` after `ready` for a microphone track.
A request ID is optional (up to 128 UTF-8 bytes) and is null on unsolicited
events. An unconfirmed release reports `failed` and ends capture with an error.

### Managed recording

`mika record --managed` accepts the same stdin commands and also
`{"v":1,"cmd":"override_yield","request_id":"resume"}`. Suspension requests may
include a short `reason`. Managed `mic_state` events include `session_id` and
`yield_reason`. An override takes priority until the next clear answer. To
resume, Python checks the microphone, finalizes the session and starts another
with microphone IO. If the input is unavailable, system audio continues with a
silent mic track. For a restart, including a daily split, `capture_ended` carries
`restarting:true` and the same managed stream receives another `starting` and
`ready`. The database and status schema versions are unchanged.

For `both`, an optional `[record]` setting `yield_check_command` is a local argv
array executed directly without a shell or stdin. Its stdout must contain a
JSON object such as `{"yield":true,"reason":"busy"}` (4096 bytes maximum).
The reason is optional and visible in local status. Python polls at startup
and then every `yield_poll_seconds` (default 30). A true answer requests
suspension. Resuming takes `yield_resume_confirmations` consecutive false answers
(default 3). A nonzero exit, malformed output or three-second timeout preserves
the current microphone state and resets the confirmation count.

## Microphone selection

The helper opens the microphone directly through Core Audio, with an IOProc on
the chosen device; it never opens the system default input implicitly. Each time
the `mic` track starts or reopens, it chooses:

1. The device given with `--mic-device`, while it is connected and qualifies.
2. Otherwise the system default input, if it qualifies as a default. It does not
   when it is a Continuity Camera microphone (transport `ccwl`, `ccwd` or `ccap`):
   macOS can move the default input to a nearby iPhone or iPad when headphones
   disconnect or switch to another device. Bluetooth microphones, aggregate devices
   and other inputs excluded below also skip to step 3.
3. Otherwise the built-in microphone, then a wired one (USB, Thunderbolt,
   FireWire, PCI, AVB), in Core Audio's device order.

What qualifies:

- Continuity Camera microphones are never opened, not even when pinned.
- Aggregate devices (`grup`, `fgrp`) are never opened as the microphone, whether
  pinned, the default input or a fallback: their sub-devices can include a
  Continuity Camera microphone, can be disabled or nested where the helper cannot
  see them, and can change at any moment. When the default input is an aggregate
  device, the helper falls back as in step 3 and emits `mic_fallback`. Pinning one
  with `--mic-device` fails with an `error` ("Aggregate devices are not used as
  the microphone, because they can include a Continuity Camera microphone. Pass
  the physical device instead."). This is decided before anything else about the
  pinned device, so it holds when the aggregate has no input channels, when they
  cannot be read, and for the helper's own private aggregate: there is no
  exception that falls back silently. The helper resolves the pinned UID directly
  through Core Audio, so a hidden aggregate is refused too rather than reported as
  not connected, and it refuses a UID with its own private prefix before looking
  it up or listing any device, in `record` and in `devices`. Only an explicit
  answer that no device has the UID counts as disconnected. If the UID is missing
  from the visible list and the lookup fails, including when a device is found
  but its transport cannot be read, `devices` reports `mic` as `null` with the
  reason. `record` retries this lookup like an unreadable list, without opening
  a substitute. A resolved hidden device with a known, non-aggregate transport
  stays out of selection and the fallback message says it is not visible.
- A device whose transport type is unknown, or could not be read, is never
  opened: it could be anything, a Continuity microphone included.
- A device whose input streams are not all linear PCM, 32-bit float, packed, in
  native byte order, one frame per packet and interleaved within the stream (a
  non-interleaved stream only when mono) is never opened. The helper reads the
  stream formats without opening the device, and passes over such a device as
  it would any other that does not qualify: a pinned one falls back with a note,
  a default one falls back to the next candidate. A device whose formats are not
  readable yet (usually in the middle of a change) is not passed over for another
  microphone, but it cannot be opened now either: when it is the device to open,
  starting fails with an `error` (and `devices` reports no microphone), while a
  reopen retries it within its five seconds. The same holds for a device whose
  input channels Core Audio could not read: that is not the same as having none.
- Bluetooth microphones (`blue` and `blea`) require `--mic-device <UID>`.
  Opening a headset microphone can degrade playback and disrupt device switching.
  Even for a Bluetooth default, automatic selection tries built-in then wired.
  A successful fallback emits `mic_fallback` and `devices` reports
  `unusable_default` with the same explanation. With no fallback, microphone
  recording fails and `devices` reports `mic: null`.
- HDMI, DisplayPort and AirPlay devices are used only as the default input or
  when pinned, never as a fallback.
- A virtual device (`virt`) is used only when pinned with `--mic-device`. Where
  its audio comes from cannot be checked, so being the system default is not
  enough: it is used only when the user names it explicitly.
- The helper's own private aggregate device (for system audio) is never opened
  as a microphone.

### Starting capture

When starting with an active mic, after authorization the helper chooses the microphone and reads its
input layout before starting any audio IO. Only an unreadable device list
(including the failed UID lookup above) is retried, about every 100 ms for up to
five seconds. The helper checks the deadline before each attempt, including
immediately after each wait. Other failures, including an unsettled format,
end startup immediately.

With `--source both`, system audio starts first. The microphone stays closed
through any system audio permission prompt. The helper then uses the device ID
and layout it prepared, without repeating selection or waiting for a device list.
Immediately before and after starting microphone IO, it checks the device
directly. Its UID, transport, input channel count, sample rate, stream IDs and
formats must still match, and the device must still qualify for the chosen use.

Only after all requested inputs start and pass their checks does the helper emit
`ready`, followed by the microphone state and any `mic_fallback` warning and the normal recording loop.
If a check fails, the helper discards the unverified microphone capture, stops
the inputs and finalizes available system audio before reporting `error`.
It emits no `ready` for a failed start.

### Reopening during recording

A reopen selects the microphone again and performs the same checks around IO.
If the layout changes during opening or the post-start check fails, the helper
discards that capture and its audio and can build up to three captures per
attempt. An unavailable device, unreadable list, unsettled format or device
change during opening can be retried within the reopen deadline.

The five seconds of a reopen run from when the helper sees the change that
started it (after reading the audio already captured, and before it stops the old
microphone and finalizes its file) until the reopened microphone delivers its first
audio. One deadline check guards every entry: each attempt, each capture an attempt
builds again (see above), and each attempt after a wait. No attempt starts after
the five seconds; a microphone whose IO started before them and was kept still gets
its second for the first audio. If it stops again before that (an
abnormal IO stop, another change), the helper reopens it within the same five
seconds rather than starting over. When the five seconds pass without audio, the
helper ends with an `error`, as when reopening fails; a microphone opened just
before the deadline gets one more second for its first audio, counted from when its
IO actually started, however long opening took. The first audio counts by the time
it arrived from the device, not by when the helper read it: audio that arrived in
time is accepted even when the helper reads it after the deadline, and audio that
arrived after the deadline ends the recording with an `error` (that audio is still
written). These five seconds apply to the microphone track only: a reopened system
audio track that receives nothing keeps emitting `stalled` as before, because
system audio is silent while no app plays.

Before reopening, the helper stops the old microphone's IO and removes its IOProc.
If Core Audio does not confirm both (`AudioDeviceStop` or
`AudioDeviceDestroyIOProcID` returns an error), the old IOProc might still be
called: the helper keeps that capture's buffer until it exits, so the IOProc never
writes into freed memory, does not reopen the microphone, finalizes the audio it
has and ends with an `error` naming both Core Audio statuses. When recording stops
normally, the same failure is only written to stderr.

While recording, the helper does not follow changes of the default input: the
microphone it opened keeps recording when macOS or the user moves the default
input (macOS does so each time AirPods connect, and to an iPhone when they
leave), and when other devices arrive or leave. To switch to another input,
start recording again. The microphone track reopens (`device_changed`), and
chooses again as above, only when the open device itself changes: it dies or
leaves, its sample rate, input streams (including a stream replaced by another
one with the same format) or any stream's format change, it reports a
significant change (`kAudioDevicePropertyDeviceHasChanged`), or its IO stops
abnormally. A moment when Core Audio cannot read the device list does not count
as the microphone leaving: the helper asks the device itself whether it is alive and
still has the same UID, and keeps recording when it does. When the device cannot
tell either, the helper asks again about every 100 ms with a single timer
(notifications that arrive meanwhile join it), and reopens the microphone only if
it still cannot confirm it after ten of those re-queries, about one second.

When the helper stops a microphone or system audio capture, it removes the property
listeners it added and disables each of them, whether or not Core Audio confirmed the removal: a listener
Core Audio keeps after a failed removal does nothing and holds no reference to that
capture's buffer.

The helper writes the opened microphone (name, transport, channel count and the
reason) to stderr each time it opens one. When it records from another microphone
than the pinned device or the default input, it also emits a `mic_fallback`
warning after `ready`, once until it opens another device or the warning state
changes: reopening the same device, for a format change for example, does not
warn again.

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
whichever is larger. Microphone and system capture also account for the device's
reported IOProc buffer sizes, fixed and variable
(`kAudioDevicePropertyUsesVariableBufferFrameSizes`), when available. The recorder sizes a new ring
before installing a new callback. The callback copies into the existing buffer
without allocating or locking. For example, 96 kHz with 18 channels keeps about
28 MB resident (32 slots of half a second each kept about 110 MB).

## Stdout

Stdout uses JSON Lines, with one event per line and an immediate flush.

- `{"event":"ready","version":"0.3.0","tracks":["mic","system"],"synthetic":false}`
  Appears once after capture starts.
- `{"event":"segment","track":"mic","path":"mic-1765180800123-000001.wav","started_at":1765180800.123,"frames":960000,"sample_rate":16000}`
  Appears each time a file is finalized. `path` is the filename relative to
  `--out-dir`. `started_at` is the wall-clock time of the file's first sample,
  in fractional Unix seconds. The filename and event share the same rounded
  Unix millisecond.
- `{"event":"warning","track":"system","code":"silent","message":"..."}`
  Warning codes include the following.
  - `exclusion_update_failed` indicates that system audio exclusions may be incomplete.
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
  - `mic_fallback`: the microphone track records from another device than the
    pinned device or the default input, for example because the default input is
    a Continuity Camera microphone or an aggregate device. The message names both
    (see "Microphone selection").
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
