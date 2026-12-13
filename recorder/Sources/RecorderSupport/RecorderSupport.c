#include "RecorderSupport.h"

#include <errno.h>
#include <mach/mach_time.h>
#include <pthread.h>
#include <signal.h>
#include <stdint.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

_Static_assert(__atomic_always_lock_free(sizeof(uint64_t), 0), "Ring cursors must be lock-free");
_Static_assert(ATOMIC_BOOL_LOCK_FREE == 2, "Format change flag must be lock-free");

// One producer (the audio callback) and one consumer (the recorder thread). Slots hold the
// metadata of each callback's batch; the samples live in one shared buffer of total_frames
// frames, where each batch takes a contiguous run right after the previous one (or from the
// start, when the end has no room). So the memory follows the audio duration buffered, not
// the number of slots times the largest batch.
struct MikaAudioRing {
    uint32_t capacity;
    uint32_t max_frames;
    uint32_t channels;
    size_t total_samples;
    MikaAudioSlot *slots;
    size_t *offsets;
    float *samples;
    uint32_t *widths;
    size_t head;  // producer only: where the newest batch ends
    _Atomic uint64_t written;
    _Atomic uint64_t read;
    _Atomic uint64_t dropped;
    _Atomic bool changed;
};

static void touch_pages(void *storage, size_t size) {
    volatile unsigned char *bytes = storage;
    size_t page_size = (size_t)getpagesize();
    for (size_t i = 0; i < size; i += page_size) {
        bytes[i] = 0;
    }
    bytes[size - 1] = 0;
}

MikaAudioRing *mika_ring_create(
    uint32_t capacity, uint32_t max_frames, uint32_t total_frames, uint32_t channels
) {
    if (!capacity || !max_frames || !channels || total_frames < max_frames ||
        SIZE_MAX / sizeof(float) / channels < total_frames ||
        SIZE_MAX / sizeof(uint32_t) / channels < capacity) {
        return NULL;
    }

    MikaAudioRing *ring = calloc(1, sizeof(*ring));
    if (!ring) {
        return NULL;
    }

    size_t widths = (size_t)capacity * channels;
    size_t total_samples = (size_t)total_frames * channels;
    size_t sample_bytes = total_samples * sizeof(float);
    ring->samples = malloc(sample_bytes);
    ring->widths = malloc(widths * sizeof(*ring->widths));
    ring->slots = calloc(capacity, sizeof(*ring->slots));
    ring->offsets = calloc(capacity, sizeof(*ring->offsets));
    if (!ring->samples || !ring->widths || !ring->slots || !ring->offsets) {
        mika_ring_destroy(ring);
        return NULL;
    }
    // Fault every page in now, so the audio callback never takes a page fault: the
    // samples and widths it writes, and the slot metadata and offsets it updates per batch.
    touch_pages(ring->samples, sample_bytes);
    touch_pages(ring->widths, widths * sizeof(*ring->widths));
    touch_pages(ring->slots, (size_t)capacity * sizeof(*ring->slots));
    touch_pages(ring->offsets, (size_t)capacity * sizeof(*ring->offsets));

    ring->capacity = capacity;
    ring->max_frames = max_frames;
    ring->channels = channels;
    ring->total_samples = total_samples;
    ring->head = 0;
    atomic_init(&ring->written, 0);
    atomic_init(&ring->read, 0);
    atomic_init(&ring->dropped, 0);
    atomic_init(&ring->changed, false);
    for (uint32_t i = 0; i < capacity; i++) {
        ring->slots[i].samples = ring->samples;
        ring->slots[i].group_widths = ring->widths + (size_t)i * channels;
    }
    return ring;
}

void mika_ring_destroy(MikaAudioRing *ring) {
    free(ring->offsets);
    free(ring->slots);
    free(ring->widths);
    free(ring->samples);
    free(ring);
}

size_t mika_ring_storage_bytes(const MikaAudioRing *ring) {
    return ring->total_samples * sizeof(float) +
           (size_t)ring->capacity * ring->channels * sizeof(uint32_t) +
           (size_t)ring->capacity * (sizeof(*ring->slots) + sizeof(*ring->offsets));
}

// Where a batch of needed samples goes, or SIZE_MAX when the unread batches leave no room.
static size_t place(MikaAudioRing *ring, uint64_t written, uint64_t read, size_t needed) {
    if (written == read) {
        return 0;  // nothing unread: the consumer no longer looks at any sample
    }
    size_t tail = ring->offsets[read % ring->capacity];  // start of the oldest unread batch
    size_t head = ring->head;
    if (head > tail) {
        if (ring->total_samples - head >= needed) {
            return head;
        }
        return tail >= needed ? 0 : SIZE_MAX;
    }
    // Wrapped: the free run lies between the newest batch and the oldest one.
    return tail - head >= needed ? head : SIZE_MAX;
}

void mika_ring_push(MikaAudioRing *ring, const AudioBufferList *buffers, const AudioTimeStamp *time) {
    if (mika_ring_changed(ring)) {
        return;
    }
    uint64_t arrival_host = mach_absolute_time();
    uint64_t arrival_continuous = mach_continuous_time();
    uint32_t frames = 0;
    uint32_t channels = 0;
    bool empty_data = false;
    for (uint32_t i = 0; i < buffers->mNumberBuffers; i++) {
        const AudioBuffer *buffer = &buffers->mBuffers[i];
        uint32_t width = buffer->mNumberChannels;
        size_t stride = (size_t)width * sizeof(float);
        if (!width || width > ring->channels - channels || buffer->mDataByteSize % stride) {
            mika_ring_mark_changed(ring);
            return;
        }
        channels += width;
        if (buffer->mDataByteSize) {
            uint32_t count = (uint32_t)(buffer->mDataByteSize / stride);
            if (frames && count != frames) {
                mika_ring_mark_changed(ring);
                return;
            }
            frames = count;
        } else {
            empty_data |= buffer->mData != NULL;
        }
    }
    if (!frames) {
        return;
    }
    if (channels != ring->channels || empty_data) {
        mika_ring_mark_changed(ring);
        return;
    }

    uint64_t written = atomic_load_explicit(&ring->written, memory_order_relaxed);
    uint64_t read = atomic_load_explicit(&ring->read, memory_order_acquire);
    uint64_t dropped = atomic_load_explicit(&ring->dropped, memory_order_relaxed);
    size_t needed = (size_t)frames * ring->channels;
    size_t start = SIZE_MAX;
    if (written - read < ring->capacity && frames <= ring->max_frames) {
        start = place(ring, written, read, needed);
    }
    if (start == SIZE_MAX) {
        atomic_store_explicit(&ring->dropped, dropped + frames, memory_order_relaxed);
        return;
    }

    size_t index = written % ring->capacity;
    MikaAudioSlot *slot = &ring->slots[index];
    float *destination = ring->samples + start;
    uint32_t *widths = ring->widths + index * ring->channels;
    for (uint32_t i = 0; i < buffers->mNumberBuffers; i++) {
        const AudioBuffer *buffer = &buffers->mBuffers[i];
        widths[i] = buffer->mNumberChannels;
        size_t count = (size_t)frames * widths[i];
        if (buffer->mData) {
            memcpy(destination, buffer->mData, count * sizeof(float));
        } else {
            memset(destination, 0, count * sizeof(float));
        }
        destination += count;
    }
    ring->offsets[index] = start;
    ring->head = start + needed;
    slot->samples = ring->samples + start;
    slot->groups = buffers->mNumberBuffers;
    slot->frames = frames;
    slot->host_time = (time->mFlags & kAudioTimeStampHostTimeValid) ? time->mHostTime : 0;
    slot->arrival_host_time = arrival_host;
    slot->arrival_continuous_time = arrival_continuous;
    slot->dropped_frames = dropped;
    atomic_store_explicit(&ring->written, written + 1, memory_order_release);
}

const MikaAudioSlot *mika_ring_peek(MikaAudioRing *ring) {
    uint64_t read = atomic_load_explicit(&ring->read, memory_order_relaxed);
    uint64_t written = atomic_load_explicit(&ring->written, memory_order_acquire);
    return read == written ? NULL : &ring->slots[read % ring->capacity];
}

void mika_ring_pop(MikaAudioRing *ring) {
    uint64_t read = atomic_load_explicit(&ring->read, memory_order_relaxed);
    atomic_store_explicit(&ring->read, read + 1, memory_order_release);
}

uint64_t mika_ring_dropped(const MikaAudioRing *ring) {
    return atomic_load_explicit(&ring->dropped, memory_order_relaxed);
}

bool mika_ring_changed(const MikaAudioRing *ring) {
    return atomic_load_explicit(&ring->changed, memory_order_relaxed);
}

void mika_ring_mark_changed(MikaAudioRing *ring) {
    atomic_store_explicit(&ring->changed, true, memory_order_relaxed);
}

void mika_zero_buffers(AudioBufferList *buffers) {
    if (!buffers) {
        return;
    }
    for (uint32_t i = 0; i < buffers->mNumberBuffers; i++) {
        AudioBuffer *buffer = &buffers->mBuffers[i];
        if (buffer->mData && buffer->mDataByteSize) {
            memset(buffer->mData, 0, buffer->mDataByteSize);
        }
    }
}

OSStatus mika_ring_ioproc(
    AudioObjectID device, const AudioTimeStamp *now, const AudioBufferList *input,
    const AudioTimeStamp *input_time, AudioBufferList *output, const AudioTimeStamp *output_time,
    void *ring
) {
    (void)device;
    (void)now;
    (void)output_time;
    mika_zero_buffers(output);
    if (ring) {
        mika_ring_push(ring, input, input_time);
    }
    return 0;
}

static sigset_t stop_signals(void) {
    sigset_t signals;
    sigemptyset(&signals);
    sigaddset(&signals, SIGINT);
    sigaddset(&signals, SIGTERM);
    sigaddset(&signals, SIGHUP);
    return signals;
}

static _Atomic bool stop_requested;

bool mika_stop_requested(void) {
    return atomic_load_explicit(&stop_requested, memory_order_relaxed);
}

void mika_request_stop(void) {
    atomic_store_explicit(&stop_requested, true, memory_order_relaxed);
}

static void handle_stop_signal(int signum) {
    (void)signum;
    mika_request_stop();
}

int mika_block_stop_signals(void) {
    sigset_t signals = stop_signals();
    int status = pthread_sigmask(SIG_BLOCK, &signals, NULL);
    if (status) {
        return status;
    }

    // Core Audio or the system may create threads with their own masks.
    // If the kernel delivers a stop signal there, latch it without interrupting capture.
    struct sigaction action = {0};
    action.sa_handler = handle_stop_signal;
    action.sa_mask = signals;
    action.sa_flags = SA_RESTART;
    if (sigaction(SIGINT, &action, NULL) || sigaction(SIGTERM, &action, NULL) ||
        sigaction(SIGHUP, &action, NULL)) {
        return errno;
    }
    return 0;
}

int mika_wait_for_stop_signal(void) {
    sigset_t signals = stop_signals();
    int received;
    int status;
    do {
        status = sigwait(&signals, &received);
    } while (status == EINTR);
    if (status == 0) {
        mika_request_stop();
    }
    return status;
}
