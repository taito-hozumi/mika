#import "RecorderSupport.h"
#include <stdlib.h>

// Swift bridges a closure to a fresh block on each call. Save the exact block
// registered with Core Audio so listener removal uses the same identity.
struct MikaPropertyListener {
    AudioObjectID object;
    AudioObjectPropertyAddress address;
    void *callback;
};

MikaPropertyListener *mika_add_property_listener(
    AudioObjectID object, const AudioObjectPropertyAddress *address,
    dispatch_queue_t queue, AudioObjectPropertyListenerBlock callback, OSStatus *status
) {
    MikaPropertyListener *listener = malloc(sizeof(*listener));
    if (!listener) {
        *status = kAudioHardwareUnspecifiedError;
        return NULL;
    }
    listener->object = object;
    listener->address = *address;
    AudioObjectPropertyListenerBlock block = [callback copy];
    *status = AudioObjectAddPropertyListenerBlock(object, address, queue, block);
    if (*status != noErr) {
        free(listener);
        return NULL;
    }
    listener->callback = (__bridge_retained void *)block;
    return listener;
}

// Frees the handle (and releases its block) only when Core Audio removed the listener.
// On failure the handle stays valid: Core Audio may still hold and call the block, and the
// caller may keep the handle (and disable what the block calls) instead of freeing it.
OSStatus mika_remove_property_listener(MikaPropertyListener *listener, dispatch_queue_t queue) {
    AudioObjectPropertyListenerBlock block =
        (__bridge AudioObjectPropertyListenerBlock)listener->callback;
    OSStatus status = AudioObjectRemovePropertyListenerBlock(
        listener->object, &listener->address, queue, block
    );
    if (status != noErr) {
        return status;
    }
    CFRelease(listener->callback);
    free(listener);
    return status;
}
