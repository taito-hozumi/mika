# Mika Recorder

`mika-recorder` is Mika's local audio capture helper for Apple Silicon Macs
running macOS 14.2 or later. Build it from the repository root with Swift 6 or later.

```sh
swift build -c release --package-path recorder
recorder/.build/release/mika-recorder --version
recorder/.build/release/mika-recorder check --source both
```

See the [Python integration protocol](PROTOCOL.md) for the CLI, WAV segments,
JSON events, and shutdown behavior. Keep the helper's stdin open during
recording. Closing it or sending SIGINT, SIGTERM, or SIGHUP requests a graceful
stop. Pass an existing absolute output directory. The helper rejects a symbolic
link as the destination directory and uses the open directory descriptor and
`renameatx_np(RENAME_EXCL)` to publish each completed WAV without overwriting
an existing name. A closed stdout pipe (EPIPE) stops capture and suppresses
further events. The helper drains audio and finalizes both tracks, then emits
a stderr diagnostic and exits with code 1. An inherited session lock stays
held through that finalization.

Each capture ring is preallocated: 256 slots for callback metadata, and one
sample buffer of four seconds of input shared by all waiting batches, so its
memory follows the buffered duration rather than the slot count. A single batch
may hold at least 8,192 frames or half a second at the input sample rate,
whichever is larger. Both microphone and system capture also allow for the
fixed and variable IOProc buffer sizes reported by the device.

`--rotate-seconds` accepts 1–86400 seconds and defaults to 60. A device
configuration change (`device_changed`), dropped frames (`overrun`), or
a timestamp discontinuity over 0.5 seconds (`gap`) ends the affected
track's current file. Capture resumes in a new file using the next batch's
time. A track that receives no batches for five seconds emits one `stalled`
warning until audio resumes. After a configuration change, a temporarily
unusable sample rate or channel count also emits `stalled`. The helper retries
about every 100 ms for up to five seconds while the other track continues.
If the format fails to recover, the helper finalizes available audio and
reports an error. A multichannel microphone uses the channel with the highest
energy in each batch at its original gain. System stereo uses the average of
the left and right channels.

## Microphone selection

The helper uses the microphone pinned with `--mic-device <UID>` while it is
connected and eligible. Otherwise it tries the system default input. If the
default is a Bluetooth microphone (`blue` or `blea`), a Continuity Camera
microphone, or another ineligible input, the helper tries the built-in
microphone first, then a wired one such as USB. It emits a `mic_fallback`
warning explaining the switch. If neither is available, recording with a
microphone fails.

To use a Bluetooth headset such as AirPods, pass its UID with `--mic-device`.
Opening its microphone can reduce playback quality and disrupt automatic
switching between devices. Continuity microphones are never opened, nor are devices
of unknown transport or with an input format the helper cannot take as it is.

Aggregate devices are never opened as the microphone, because they can include a
Continuity Camera microphone. When the default input is an aggregate device, the
helper falls back as above; pinning one with `--mic-device` is an error, even
when it has no input channels, is hidden or is the helper's own. Pin the physical device
instead.

Virtual devices are used only when pinned: where their audio comes from cannot be
checked, so the helper uses one only when you name it explicitly.

While recording, the helper does not follow changes of the default input: the
microphone it opened keeps recording when the default moves, for example to
AirPods as they connect, and when Core Audio briefly cannot list the devices. To
switch to another input, start recording again. A device whose input format is in
the middle of a change, or whose input channels Core Audio cannot read for the
moment, is not replaced by another microphone: `devices` then shows no microphone
and `record` cannot start until it settles. A device list Core Audio cannot read
when recording starts is retried for up to five seconds, before system audio
starts: the helper chooses the microphone before any audio IO starts, then opens
system audio and the microphone as before. If Core Audio does not
confirm that the old microphone stopped before a reopen, the helper keeps its
buffer, does not reopen, and ends with an error after finalizing its audio.

To see the input devices and the microphone `record` would use, without opening
any device:

```sh
recorder/.build/release/mika-recorder devices
```

See [Microphone selection](PROTOCOL.md#microphone-selection) for the details.

## Permissions

The executable embeds `NSMicrophoneUsageDescription` for microphone access and
`NSAudioCaptureUsageDescription` for the Core Audio process tap. The process tap
uses the **system audio recording** permission. macOS can ask for this
permission when recording begins from the tap's aggregate device.
[Microphone authorization](https://developer.apple.com/documentation/bundleresources/requesting-authorization-for-media-capture-on-macos)
· [Core Audio taps](https://developer.apple.com/documentation/coreaudio/capturing-system-audio-with-core-audio-taps)
· [Embedded Info.plist](https://developer.apple.com/documentation/xcode/build-settings-reference#create-infoplist-section-in-binary)

macOS can attribute the permission to the app responsible for launching the
helper, such as the terminal app. Check that app's entry under System Settings →
Privacy & Security → Microphone or Screen & System Audio Recording as
appropriate. [Apple's explanation of permission attribution](https://developer.apple.com/forums/thread/678819)

`check` reads microphone status without prompting and reports system audio
status as `unknown`. The helper emits one `silent` warning after ten continuous
seconds of zero-valued system audio. Missing permission or quiet playback can
produce silence. [Apple Developer Forums](https://developer.apple.com/forums/thread/771864)

## Synthetic recording

The smoke test uses synthetic sine and silence, open stdin pipes, and temporary
directories. It exercises file rotation, startup and graceful stops, and
symlink rejection. It also checks that a closed stdout pipe during rotation
preserves the final WAV lengths and that an inherited session lock is held
until exit. The smoke test and Swift unit tests use device-free inputs.

```sh
python3 recorder/scripts/smoke.py
swift test --package-path recorder
```

To run a five-second synthetic recording interactively with stdin open:

```sh
out_dir=$(mktemp -d)
recorder/.build/release/mika-recorder record --source both --out-dir "$out_dir" \
  --synthetic sine --rotate-seconds 2 --duration 5
```
