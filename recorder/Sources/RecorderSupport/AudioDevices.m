#import "RecorderSupport.h"
#include <stdlib.h>

// AVAudioEngine can raise Objective-C exceptions if the device changes
// during setup. Catch them here so the recorder can finalize other tracks.
AVAudioInputNode *mika_microphone_input(
    AVAudioEngine *engine, AVAudioFormat **format, NSString **failure
) {
    @try {
        AVAudioInputNode *input = engine.inputNode;
        *format = [input outputFormatForBus:0];
        return input;
    } @catch (NSException *exception) {
        *failure = exception.reason ?: exception.name;
        return nil;
    }
}

NSString *mika_install_microphone_tap(AVAudioInputNode *input, AVAudioNodeTapBlock tap) {
    @try {
        [input installTapOnBus:0 bufferSize:1024 format:nil block:tap];
        return nil;
    } @catch (NSException *exception) {
        return exception.reason ?: exception.name;
    }
}

NSString *mika_start_microphone_engine(AVAudioEngine *engine) {
    @try {
        [engine prepare];
        NSError *error = nil;
        if ([engine startAndReturnError:&error]) {
            return nil;
        }
        return error.localizedDescription ?: @"AVAudioEngine could not start.";
    } @catch (NSException *exception) {
        return exception.reason ?: exception.name;
    }
}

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
