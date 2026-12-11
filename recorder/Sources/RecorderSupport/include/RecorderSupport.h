#pragma once

#include <CoreAudio/AudioHardwareBase.h>
#include <CoreAudio/CoreAudioTypes.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#pragma clang assume_nonnull begin

typedef struct MikaAudioRing MikaAudioRing;

typedef struct {
    const float *samples;
    const uint32_t *group_widths;
    uint32_t groups;
    uint32_t frames;
    uint64_t host_time;
    uint64_t arrival_host_time;
    uint64_t arrival_continuous_time;
    uint64_t dropped_frames;
} MikaAudioSlot;

// capacity: how many batches (callbacks) can wait. max_frames: the largest batch accepted.
// total_frames (at least max_frames): the frames all waiting batches share.
MikaAudioRing *_Nullable mika_ring_create(
    uint32_t capacity, uint32_t max_frames, uint32_t total_frames, uint32_t channels
);
void mika_ring_destroy(MikaAudioRing *ring);
size_t mika_ring_storage_bytes(const MikaAudioRing *ring);

// Only the audio callback may push. Only the consumer may peek and pop.
// A peeked slot's data remains valid until the consumer pops it.
void mika_ring_push(MikaAudioRing *ring, const AudioBufferList *buffers, const AudioTimeStamp *time);
const MikaAudioSlot *_Nullable mika_ring_peek(MikaAudioRing *ring);
void mika_ring_pop(MikaAudioRing *ring);
uint64_t mika_ring_dropped(const MikaAudioRing *ring);
bool mika_ring_changed(const MikaAudioRing *ring);
void mika_ring_mark_changed(MikaAudioRing *ring);

// Zeroes every output buffer an IOProc was handed (an input-only IOProc normally gets
// none). Real-time safe: no allocation, no lock.
void mika_zero_buffers(AudioBufferList *_Nullable buffers);

// An AudioDeviceIOProc for an input device, with the ring as its client data: zeroes any
// output buffer and pushes the input into the ring. Plain C on the IO thread, so no Swift
// runtime call (retain, release, metadata lookup) ever runs there.
OSStatus mika_ring_ioproc(
    AudioObjectID device, const AudioTimeStamp *now, const AudioBufferList *input,
    const AudioTimeStamp *input_time, AudioBufferList *output, const AudioTimeStamp *output_time,
    void *_Nullable ring
);

int mika_block_stop_signals(void);
int mika_wait_for_stop_signal(void);
bool mika_stop_requested(void);
void mika_request_stop(void);

#pragma clang assume_nonnull end

#ifdef __OBJC__
#import <Foundation/Foundation.h>
#import <CoreAudio/CoreAudio.h>

typedef struct MikaPropertyListener MikaPropertyListener;
MikaPropertyListener *_Nullable mika_add_property_listener(
    AudioObjectID object, const AudioObjectPropertyAddress *_Nonnull address,
    dispatch_queue_t _Nonnull queue, AudioObjectPropertyListenerBlock _Nonnull callback,
    OSStatus *_Nonnull status
);
// On success the handle is freed. On failure it stays valid (Core Audio may still call its block).
OSStatus mika_remove_property_listener(MikaPropertyListener *_Nonnull listener, dispatch_queue_t _Nonnull queue);
#endif
