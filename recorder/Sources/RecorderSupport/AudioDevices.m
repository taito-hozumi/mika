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

OSStatus mika_remove_property_listener(MikaPropertyListener *listener, dispatch_queue_t queue) {
    AudioObjectPropertyListenerBlock block =
        (__bridge_transfer AudioObjectPropertyListenerBlock)listener->callback;
    OSStatus status = AudioObjectRemovePropertyListenerBlock(
        listener->object, &listener->address, queue, block
    );
    free(listener);
    return status;
}
