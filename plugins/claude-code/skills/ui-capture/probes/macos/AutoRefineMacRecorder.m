/*
 * AutoRefineMacRecorder.m
 *
 * Lightweight native macOS ScreenCaptureKit recorder `.app` that reports the
 * exact kernel monotonic presentation timestamp (`CMSampleBufferGetPresentationTimeStamp` /
 * `CLOCK_UPTIME_RAW` / `CACurrentMediaTime()`) of video frame 0 via a single
 * flushed JSON handshake line over a Unix-domain control socket (or stdout)
 * before finalizing MP4 output on control-socket `stop` (or `SIGINT`/`SIGTERM`).
 */

#import <AVFoundation/AVFoundation.h>
#import <AppKit/AppKit.h>
#import <CoreGraphics/CoreGraphics.h>
#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#import <Foundation/Foundation.h>
#import <QuartzCore/QuartzCore.h>
#import <ScreenCaptureKit/ScreenCaptureKit.h>
#import <errno.h>
#import <os/lock.h>
#import <signal.h>
#import <stdio.h>
#import <stdlib.h>
#import <string.h>
#import <sys/socket.h>
#import <sys/un.h>
#import <unistd.h>

static int ConnectControlSocket(NSString *socketPath, NSString **outError) {
    if (socketPath.length == 0) {
        return -1;
    }
    const char *rawPath = socketPath.fileSystemRepresentation;
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    if (strlen(rawPath) >= sizeof(addr.sun_path)) {
        if (outError) {
            *outError = [NSString stringWithFormat:@"Control socket path exceeds sun_path limit: %@", socketPath];
        }
        return -1;
    }
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) {
        if (outError) {
            *outError = [NSString stringWithFormat:@"socket() failed: %s", strerror(errno)];
        }
        return -1;
    }
    addr.sun_family = AF_UNIX;
    strncpy(addr.sun_path, rawPath, sizeof(addr.sun_path) - 1);
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        int err = errno;
        close(fd);
        if (outError) {
            *outError = [NSString stringWithFormat:@"connect(%@) failed: %s", socketPath, strerror(err)];
        }
        return -1;
    }
    return fd;
}

static BOOL WriteAllBytes(int fd, const uint8_t *bytes, size_t length) {
    size_t offset = 0;
    while (offset < length) {
        ssize_t n = write(fd, bytes + offset, length - offset);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            return NO;
        }
        if (n == 0) {
            return NO;
        }
        offset += (size_t)n;
    }
    return YES;
}

static BOOL WriteJSONFileAtomically(NSString *path, NSDictionary *payload) {
    NSError *jsonErr = nil;
    NSData *jsonData = [NSJSONSerialization dataWithJSONObject:payload options:0 error:&jsonErr];
    if (!jsonData || jsonErr) {
        return NO;
    }
    NSMutableData *line = [jsonData mutableCopy];
    [line appendBytes:"\n" length:1];

    NSString *dir = [path stringByDeletingLastPathComponent];
    NSString *tmpPath = [dir stringByAppendingPathComponent:
        [NSString stringWithFormat:@".ar-json-%d-%u.tmp", getpid(), arc4random()]];
    int fd = open(tmpPath.fileSystemRepresentation, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (fd < 0) {
        return NO;
    }
    BOOL ok = WriteAllBytes(fd, (const uint8_t *)line.bytes, line.length);
    close(fd);
    if (!ok) {
        unlink(tmpPath.fileSystemRepresentation);
        return NO;
    }
    if (rename(tmpPath.fileSystemRepresentation, path.fileSystemRepresentation) != 0) {
        unlink(tmpPath.fileSystemRepresentation);
        return NO;
    }
    return YES;
}

static BOOL WritePermissionFileAtomically(NSString *path, BOOL allowed) {
    NSString *dir = [path stringByDeletingLastPathComponent];
    NSString *tmpPath = [dir stringByAppendingPathComponent:
        [NSString stringWithFormat:@".ar-perm-%d-%u.tmp", getpid(), arc4random()]];
    const char *payload = allowed ? "1\n" : "0\n";
    int fd = open(tmpPath.fileSystemRepresentation, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (fd < 0) {
        return NO;
    }
    BOOL ok = WriteAllBytes(fd, (const uint8_t *)payload, 2);
    close(fd);
    if (!ok) {
        unlink(tmpPath.fileSystemRepresentation);
        return NO;
    }
    if (rename(tmpPath.fileSystemRepresentation, path.fileSystemRepresentation) != 0) {
        unlink(tmpPath.fileSystemRepresentation);
        return NO;
    }
    return YES;
}

static NSDictionary * _Nullable DetectBlockingSystemModalWindow(void) {
    NSArray *windows = CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly, kCGNullWindowID));
    if (![windows isKindOfClass:[NSArray class]]) {
        return nil;
    }
    NSSet<NSString *> *blockingOwners = [NSSet setWithArray:@[
        @"UserNotificationCenter",
        @"CoreServicesUIAgent",
        @"SecurityAgent",
        @"Setup Assistant",
    ]];
    for (id item in windows) {
        if (![item isKindOfClass:[NSDictionary class]]) {
            continue;
        }
        NSDictionary *win = (NSDictionary *)item;
        NSString *owner = win[(id)kCGWindowOwnerName];
        if (![owner isKindOfClass:[NSString class]] || ![blockingOwners containsObject:owner]) {
            continue;
        }
        NSNumber *layerNum = win[(id)kCGWindowLayer];
        NSInteger layer = [layerNum isKindOfClass:[NSNumber class]] ? layerNum.integerValue : 0;
        if (layer <= 0) {
            continue;
        }
        NSDictionary *boundsDict = win[(id)kCGWindowBounds];
        CGRect bounds = CGRectZero;
        if (![boundsDict isKindOfClass:[NSDictionary class]] ||
            !CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)boundsDict, &bounds)) {
            continue;
        }
        if (bounds.size.width < 120.0 || bounds.size.height < 80.0) {
            continue;
        }
        NSString *name = [win[(id)kCGWindowName] isKindOfClass:[NSString class]] ? win[(id)kCGWindowName] : @"";
        return @{
            @"owner": owner,
            @"name": name,
            @"layer": @(layer),
            @"width": @((int)bounds.size.width),
            @"height": @((int)bounds.size.height),
        };
    }
    return nil;
}

@interface AutoRefineMacSmokeProbe : NSObject <SCStreamOutput, SCStreamDelegate>
@property (nonatomic, copy) NSString *outputPath;
@property (nonatomic, strong) SCStream *stream;
@property (nonatomic, strong) dispatch_queue_t sampleQueue;
@property (nonatomic, assign) BOOL finished;
@property (nonatomic, assign) BOOL frame0Observed;
@property (nonatomic, assign) BOOL exitDispatched;
@property (nonatomic, assign) double timeoutSec;
@property (nonatomic, assign) size_t displayWidth;
@property (nonatomic, assign) size_t displayHeight;
@end

@implementation AutoRefineMacSmokeProbe {
    os_unfair_lock _lock;
}

- (instancetype)initWithOutputPath:(NSString *)outputPath {
    self = [super init];
    if (self) {
        _outputPath = [outputPath copy];
        _sampleQueue = dispatch_queue_create("com.wezzard-design.auto-refine.mac.recorder.smoke", DISPATCH_QUEUE_SERIAL);
        _lock = OS_UNFAIR_LOCK_INIT;
        _timeoutSec = 2.5;
    }
    return self;
}

- (void)finishWithPayload:(NSDictionary *)payload exitCode:(int)code {
    os_unfair_lock_lock(&_lock);
    if (self.finished) {
        os_unfair_lock_unlock(&_lock);
        return;
    }
    self.finished = YES;
    SCStream *stream = self.stream;
    self.stream = nil;
    os_unfair_lock_unlock(&_lock);

    void (^writeAndExitOnce)(void) = ^{
        os_unfair_lock_lock(&self->_lock);
        if (self.exitDispatched) {
            os_unfair_lock_unlock(&self->_lock);
            return;
        }
        self.exitDispatched = YES;
        os_unfair_lock_unlock(&self->_lock);

        WriteJSONFileAtomically(self.outputPath, payload);
        fflush(stdout);
        fflush(stderr);
        exit(code);
    };

    if (stream) {
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.5 * (double)NSEC_PER_SEC)),
                       dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
            writeAndExitOnce();
        });
        [stream stopCaptureWithCompletionHandler:^(NSError * _Nullable stopErr) {
            (void)stopErr;
            writeAndExitOnce();
        }];
    } else {
        writeAndExitOnce();
    }
}

- (void)startWithTimeoutSeconds:(double)timeoutSec {
    if (!CGPreflightScreenCaptureAccess()) {
        [self finishWithPayload:@{
            @"ok": @NO,
            @"reason": @"permission_denied",
            @"message": @"Screen Recording permission is not granted for AutoRefineMacRecorder.",
        } exitCode:1];
        return;
    }

    NSDictionary *existingModal = DetectBlockingSystemModalWindow();
    if (existingModal) {
        [self finishWithPayload:@{
            @"ok": @NO,
            @"reason": @"system_consent_modal_present",
            @"modal": existingModal,
            @"message": [NSString stringWithFormat:@"macOS system dialog (%@ at window layer %@) is on screen waiting for confirmation.", existingModal[@"owner"], existingModal[@"layer"]],
        } exitCode:1];
        return;
    }

    double bounded = timeoutSec >= 0.2 ? timeoutSec : 0.2;
    self.timeoutSec = bounded;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(bounded * (double)NSEC_PER_SEC)),
                   dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        [self finishWithPayload:@{
            @"ok": @NO,
            @"reason": @"timeout_or_consent_required",
            @"message": @"Timed out waiting for first ScreenCaptureKit frame.",
        } exitCode:1];
    });

    [SCShareableContent getShareableContentExcludingDesktopWindows:NO
                                              onScreenWindowsOnly:YES
                                                completionHandler:^(SCShareableContent * _Nullable content, NSError * _Nullable error) {
        if (error || !content || content.displays.count == 0) {
            NSString *msg = error.localizedDescription ?: @"No shareable display found";
            [self finishWithPayload:@{
                @"ok": @NO,
                @"reason": @"capture_error",
                @"message": msg,
            } exitCode:1];
            return;
        }

        SCDisplay *primaryDisplay = content.displays.firstObject;
        self.displayWidth = (size_t)primaryDisplay.width;
        self.displayHeight = (size_t)primaryDisplay.height;
        SCContentFilter *filter = [[SCContentFilter alloc] initWithDisplay:primaryDisplay excludingWindows:@[]];

        SCStreamConfiguration *cfg = [[SCStreamConfiguration alloc] init];
        cfg.width = 320;
        cfg.height = 180;
        cfg.minimumFrameInterval = CMTimeMake(1, 60);
        cfg.pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange;
        cfg.showsCursor = YES;

        SCStream *stream = [[SCStream alloc] initWithFilter:filter configuration:cfg delegate:self];
        NSError *outputErr = nil;
        if (![stream addStreamOutput:self type:SCStreamOutputTypeScreen sampleHandlerQueue:self.sampleQueue error:&outputErr]) {
            NSString *msg = outputErr.localizedDescription ?: @"Failed to add SCStream screen output";
            [self finishWithPayload:@{
                @"ok": @NO,
                @"reason": @"capture_error",
                @"message": msg,
            } exitCode:1];
            return;
        }

        os_unfair_lock_lock(&self->_lock);
        if (self.finished) {
            os_unfair_lock_unlock(&self->_lock);
            return;
        }
        self.stream = stream;
        os_unfair_lock_unlock(&self->_lock);

        [stream startCaptureWithCompletionHandler:^(NSError * _Nullable startErr) {
            if (startErr) {
                [self finishWithPayload:@{
                    @"ok": @NO,
                    @"reason": @"capture_error",
                    @"message": startErr.localizedDescription ?: @"SCStream failed to start",
                } exitCode:1];
            }
        }];
    }];
}

- (void)stream:(SCStream *)stream didOutputSampleBuffer:(CMSampleBufferRef)sampleBuffer ofType:(SCStreamOutputType)type {
    (void)stream;
    if (type != SCStreamOutputTypeScreen || !CMSampleBufferDataIsReady(sampleBuffer)) {
        return;
    }
    CFArrayRef attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, false);
    if (!attachments || CFArrayGetCount(attachments) == 0) {
        return;
    }
    CFDictionaryRef firstDict = (CFDictionaryRef)CFArrayGetValueAtIndex(attachments, 0);
    NSNumber *statusNum = (__bridge NSNumber *)CFDictionaryGetValue(firstDict, (__bridge const void *)SCStreamFrameInfoStatus);
    if (!statusNum || statusNum.integerValue != SCFrameStatusComplete) {
        return;
    }
    CMTime pts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer);
    if (!CMTIME_IS_VALID(pts)) {
        return;
    }

    os_unfair_lock_lock(&_lock);
    if (self.finished || self.frame0Observed) {
        os_unfair_lock_unlock(&_lock);
        return;
    }
    self.frame0Observed = YES;
    double timeoutSec = self.timeoutSec;
    os_unfair_lock_unlock(&_lock);

    double frame0Sec = CMTimeGetSeconds(pts);
    double settleSec = 0.30;
    if (timeoutSec < 1.0) {
        settleSec = timeoutSec * 0.4;
        if (settleSec < 0.05) {
            settleSec = 0.05;
        }
    }

    __weak typeof(self) weakSelf = self;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(settleSec * (double)NSEC_PER_SEC)),
                   self.sampleQueue, ^{
        __strong typeof(weakSelf) strongSelf = weakSelf;
        if (!strongSelf) {
            return;
        }
        NSDictionary *modal = DetectBlockingSystemModalWindow();
        if (modal) {
            [strongSelf finishWithPayload:@{
                @"ok": @NO,
                @"reason": @"system_consent_modal_present",
                @"modal": modal,
                @"message": [NSString stringWithFormat:@"macOS system dialog (%@ at window layer %@) is on screen waiting for confirmation.", modal[@"owner"], modal[@"layer"]],
            } exitCode:1];
            return;
        }
        [strongSelf finishWithPayload:@{
            @"ok": @YES,
            @"frame0_media_time": @(frame0Sec),
            @"width": @(strongSelf.displayWidth),
            @"height": @(strongSelf.displayHeight),
        } exitCode:0];
    });
}

- (void)stream:(SCStream *)stream didStopWithError:(NSError *)error {
    (void)stream;
    if (error) {
        [self finishWithPayload:@{
            @"ok": @NO,
            @"reason": @"capture_error",
            @"message": error.localizedDescription ?: @"SCStream stopped with error",
        } exitCode:1];
    }
}

@end

@interface AutoRefineMacScreenRecorder : NSObject <SCStreamOutput, SCStreamDelegate>
@property (nonatomic, copy) NSURL *outputURL;
@property (nonatomic, assign) int controlFD;
@property (nonatomic, strong) AVAssetWriter *writer;
@property (nonatomic, strong) AVAssetWriterInput *videoInput;
@property (nonatomic, strong) SCStream *stream;
@property (nonatomic, strong) dispatch_queue_t sampleQueue;
@property (nonatomic, assign) BOOL sessionStarted;
@property (nonatomic, assign) BOOL stopping;
@property (nonatomic, assign) BOOL finishedWithError;
@property (nonatomic, copy, nullable) NSString *lastErrorMessage;
@end

@implementation AutoRefineMacScreenRecorder {
    os_unfair_lock _lock;
    os_unfair_lock _ipcLock;
}

- (instancetype)initWithOutputURL:(NSURL *)outputURL controlFD:(int)controlFD {
    self = [super init];
    if (self) {
        _outputURL = [outputURL copy];
        _controlFD = controlFD;
        _sampleQueue = dispatch_queue_create("com.wezzard-design.auto-refine.mac.recorder.samples", DISPATCH_QUEUE_SERIAL);
        _lock = OS_UNFAIR_LOCK_INIT;
        _ipcLock = OS_UNFAIR_LOCK_INIT;
    }
    return self;
}

- (void)emitEvent:(NSDictionary *)payload alsoStdout:(BOOL)alsoStdout {
    NSError *jsonErr = nil;
    NSData *jsonData = [NSJSONSerialization dataWithJSONObject:payload options:0 error:&jsonErr];
    if (!jsonData || jsonErr) {
        return;
    }
    NSMutableData *line = [jsonData mutableCopy];
    [line appendBytes:"\n" length:1];

    os_unfair_lock_lock(&_ipcLock);
    if (self.controlFD >= 0) {
        WriteAllBytes(self.controlFD, (const uint8_t *)line.bytes, line.length);
    }
    if (alsoStdout || self.controlFD < 0) {
        fwrite(line.bytes, 1, line.length, stdout);
        fflush(stdout);
    }
    os_unfair_lock_unlock(&_ipcLock);
}

- (void)closeControlSocket {
    os_unfair_lock_lock(&_ipcLock);
    if (self.controlFD >= 0) {
        close(self.controlFD);
        self.controlFD = -1;
    }
    os_unfair_lock_unlock(&_ipcLock);
}

- (void)startCaptureWithCompletion:(void (^)(NSError * _Nullable error))completion {
    NSDictionary *existingModal = DetectBlockingSystemModalWindow();
    if (existingModal) {
        NSString *owner = existingModal[@"owner"] ?: @"UserNotificationCenter";
        NSError *modalErr = [NSError errorWithDomain:@"AutoRefineMacRecorder"
                                                code:6
                                            userInfo:@{
            NSLocalizedDescriptionKey: [NSString stringWithFormat:
                @"macOS system consent/onboarding dialog (%@) is on screen; click Allow and verify with doctor before recording",
                owner]
        }];
        completion(modalErr);
        return;
    }

    [SCShareableContent getShareableContentExcludingDesktopWindows:NO
                                              onScreenWindowsOnly:YES
                                                completionHandler:^(SCShareableContent * _Nullable content, NSError * _Nullable error) {
        if (error || !content || content.displays.count == 0) {
            NSError *err = error ?: [NSError errorWithDomain:@"AutoRefineMacRecorder"
                                                        code:1
                                                    userInfo:@{NSLocalizedDescriptionKey: @"No shareable display found"}];
            completion(err);
            return;
        }

        SCDisplay *primaryDisplay = content.displays.firstObject;
        SCContentFilter *filter = [[SCContentFilter alloc] initWithDisplay:primaryDisplay excludingWindows:@[]];

        SCStreamConfiguration *cfg = [[SCStreamConfiguration alloc] init];
        cfg.width = (size_t)primaryDisplay.width;
        cfg.height = (size_t)primaryDisplay.height;
        cfg.minimumFrameInterval = CMTimeMake(1, 60);
        cfg.pixelFormat = kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange;
        cfg.showsCursor = YES;
        if (@available(macOS 15.0, *)) {
            cfg.captureDynamicRange = SCCaptureDynamicRangeSDR;
        }

        NSError *writerErr = nil;
        AVAssetWriter *writer = [[AVAssetWriter alloc] initWithURL:self.outputURL fileType:AVFileTypeMPEG4 error:&writerErr];
        if (!writer || writerErr) {
            completion(writerErr ?: [NSError errorWithDomain:@"AutoRefineMacRecorder"
                                                        code:2
                                                    userInfo:@{NSLocalizedDescriptionKey: @"Failed to initialize AVAssetWriter"}]);
            return;
        }

        NSDictionary *videoSettings = @{
            AVVideoCodecKey: AVVideoCodecTypeH264,
            AVVideoWidthKey: @(cfg.width),
            AVVideoHeightKey: @(cfg.height),
        };
        AVAssetWriterInput *input = [[AVAssetWriterInput alloc] initWithMediaType:AVMediaTypeVideo outputSettings:videoSettings];
        input.expectsMediaDataInRealTime = YES;
        if ([writer canAddInput:input]) {
            [writer addInput:input];
        } else {
            completion([NSError errorWithDomain:@"AutoRefineMacRecorder"
                                           code:3
                                       userInfo:@{NSLocalizedDescriptionKey: @"Cannot add video input to AVAssetWriter"}]);
            return;
        }

        if (![writer startWriting]) {
            completion(writer.error ?: [NSError errorWithDomain:@"AutoRefineMacRecorder"
                                                           code:4
                                                       userInfo:@{NSLocalizedDescriptionKey: @"AVAssetWriter failed to start writing"}]);
            return;
        }

        self.writer = writer;
        self.videoInput = input;

        SCStream *stream = [[SCStream alloc] initWithFilter:filter configuration:cfg delegate:self];
        NSError *outputErr = nil;
        if (![stream addStreamOutput:self type:SCStreamOutputTypeScreen sampleHandlerQueue:self.sampleQueue error:&outputErr]) {
            completion(outputErr ?: [NSError errorWithDomain:@"AutoRefineMacRecorder"
                                                        code:5
                                                    userInfo:@{NSLocalizedDescriptionKey: @"Failed to add SCStream screen output"}]);
            return;
        }
        self.stream = stream;
        [stream startCaptureWithCompletionHandler:^(NSError * _Nullable startErr) {
            completion(startErr);
        }];
    }];
}

- (void)stream:(SCStream *)stream didOutputSampleBuffer:(CMSampleBufferRef)sampleBuffer ofType:(SCStreamOutputType)type {
    (void)stream;
    if (type != SCStreamOutputTypeScreen || !CMSampleBufferDataIsReady(sampleBuffer)) {
        return;
    }

    CFArrayRef attachments = CMSampleBufferGetSampleAttachmentsArray(sampleBuffer, false);
    if (!attachments || CFArrayGetCount(attachments) == 0) {
        return;
    }
    CFDictionaryRef firstDict = (CFDictionaryRef)CFArrayGetValueAtIndex(attachments, 0);
    NSNumber *statusNum = (__bridge NSNumber *)CFDictionaryGetValue(firstDict, (__bridge const void *)SCStreamFrameInfoStatus);
    if (!statusNum || statusNum.integerValue != SCFrameStatusComplete) {
        return;
    }

    os_unfair_lock_lock(&_lock);
    BOOL isStopping = self.stopping;
    os_unfair_lock_unlock(&_lock);
    if (isStopping) {
        return;
    }

    AVAssetWriter *writer = self.writer;
    AVAssetWriterInput *input = self.videoInput;
    if (!writer || !input) {
        return;
    }

    CMTime pts = CMSampleBufferGetPresentationTimeStamp(sampleBuffer);
    if (!CMTIME_IS_VALID(pts)) {
        return;
    }

    if (!self.sessionStarted) {
        self.sessionStarted = YES;
        [writer startSessionAtSourceTime:pts];
        double frame0Sec = CMTimeGetSeconds(pts);
        double ackSec = CACurrentMediaTime();
        [self emitEvent:@{
            @"event": @"recording_started",
            @"frame0_media_time": @(frame0Sec),
            @"ack_emit_media_time": @(ackSec),
            @"pid": @(getpid()),
        } alsoStdout:NO];
        __weak typeof(self) weakSelf = self;
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.30 * (double)NSEC_PER_SEC)),
                       self.sampleQueue, ^{
            __strong typeof(weakSelf) strongSelf = weakSelf;
            if (!strongSelf) {
                return;
            }
            os_unfair_lock_lock(&strongSelf->_lock);
            BOOL alreadyStopping = strongSelf.stopping;
            os_unfair_lock_unlock(&strongSelf->_lock);
            if (alreadyStopping) {
                return;
            }
            if (DetectBlockingSystemModalWindow() != nil) {
                os_unfair_lock_lock(&strongSelf->_lock);
                strongSelf.finishedWithError = YES;
                strongSelf.lastErrorMessage = @"macOS system consent/onboarding dialog appeared during capture; recording aborted to prevent occluded frames";
                os_unfair_lock_unlock(&strongSelf->_lock);
            }
        });
    }

    if (input.isReadyForMoreMediaData) {
        if (![input appendSampleBuffer:sampleBuffer] && writer.status == AVAssetWriterStatusFailed) {
            self.finishedWithError = YES;
            if (writer.error && !self.lastErrorMessage) {
                self.lastErrorMessage = writer.error.localizedDescription;
            }
        }
    }
}

- (void)stream:(SCStream *)stream didStopWithError:(NSError *)error {
    (void)stream;
    if (error) {
        self.finishedWithError = YES;
        self.lastErrorMessage = error.localizedDescription;
        fprintf(stderr, "SCStream stopped with error: %s\n", error.localizedDescription.UTF8String);
        fflush(stderr);
    }
}

- (void)stopCaptureWithCompletion:(void (^)(int exitCode, NSString * _Nullable errorMessage))completion {
    os_unfair_lock_lock(&_lock);
    if (self.stopping) {
        os_unfair_lock_unlock(&_lock);
        return;
    }
    self.stopping = YES;
    os_unfair_lock_unlock(&_lock);

    SCStream *stream = self.stream;
    void (^finalizeWriter)(void) = ^{
        dispatch_async(self.sampleQueue, ^{
            AVAssetWriter *writer = self.writer;
            AVAssetWriterInput *input = self.videoInput;
            if (!writer || !self.sessionStarted) {
                if (writer && writer.status == AVAssetWriterStatusWriting) {
                    [writer cancelWriting];
                }
                completion(1, self.lastErrorMessage ?: @"No frames captured before stop");
                return;
            }
            [input markAsFinished];
            [writer finishWritingWithCompletionHandler:^{
                BOOL ok = (!self.finishedWithError && writer.status == AVAssetWriterStatusCompleted);
                NSString *errMsg = self.lastErrorMessage;
                if (!ok && writer.error) {
                    errMsg = writer.error.localizedDescription;
                    fprintf(stderr, "AVAssetWriter finish error: %s\n", errMsg.UTF8String);
                    fflush(stderr);
                }
                completion(ok ? 0 : 1, ok ? nil : (errMsg ?: @"AVAssetWriter failed to finalize recording"));
            }];
        });
    };

    if (stream) {
        [stream stopCaptureWithCompletionHandler:^(NSError * _Nullable stopErr) {
            if (stopErr) {
                if (!self.lastErrorMessage) {
                    self.lastErrorMessage = stopErr.localizedDescription;
                }
                fprintf(stderr, "SCStream stopCapture error: %s\n", stopErr.localizedDescription.UTF8String);
                fflush(stderr);
            }
            finalizeWriter();
        }];
    } else {
        finalizeWriter();
    }
}

@end

static void PrintUsage(FILE *stream) {
    fprintf(stream,
            "Usage:\n"
            "  AutoRefineMacRecorder --check-permission [<output_file>]\n"
            "  AutoRefineMacRecorder --request-permission [<output_file>]\n"
            "  AutoRefineMacRecorder --smoke-frame <output_json> [--timeout-sec <sec>]\n"
            "  AutoRefineMacRecorder --output <output.mp4> [--control-socket <sock_path>]\n"
            "  AutoRefineMacRecorder <output.mp4>\n"
            "  AutoRefineMacRecorder -h | --help\n\n"
            "Check permission without prompting or request it in a GUI session.\n"
            "Both modes print 1 for granted or 0 for denied and optionally write that\n"
            "value to a file. Only the user can grant Screen Recording permission.\n\n"
            "Use --smoke-frame to test capture and write JSON with the result.\n"
            "The timeout defaults to 2.5 seconds with a minimum of 0.2 seconds.\n\n"
            "Recording replaces the output MP4. Read the recording_started JSON event\n"
            "on stdout or the supplied Unix socket for the first frame's timestamp.\n"
            "Send SIGINT, SIGTERM or a line containing stop on the socket to finish.\n"
            "Wait for recording_stopped before reading the video.\n\n"
            "Exit 0 means success, 1 means denied or capture failed and 2 indicates\n"
            "invalid arguments or a permission status file error.\n\n"
            "Example:\n  AutoRefineMacRecorder --smoke-frame result.json --timeout-sec 3\n");
}

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        signal(SIGPIPE, SIG_IGN);

        NSMutableArray<NSString *> *args = [NSMutableArray array];
        for (int i = 1; i < argc; i++) {
            NSString *arg = [NSString stringWithUTF8String:argv[i]];
            if ([arg hasPrefix:@"-psn_"]) {
                continue;
            }
            [args addObject:arg];
        }

        if ([args containsObject:@"--help"] || [args containsObject:@"-h"]) {
            PrintUsage(stdout);
            return 0;
        }

        if (args.count >= 1 && ([args[0] isEqualToString:@"--check-permission"] ||
                                [args[0] isEqualToString:@"--request-permission"])) {
            if (args.count > 2) {
                PrintUsage(stderr);
                return 2;
            }
            BOOL isRequest = [args[0] isEqualToString:@"--request-permission"];
            if (isRequest) {
                [NSApplication sharedApplication];
            }
            BOOL ok = isRequest ? CGRequestScreenCaptureAccess() : CGPreflightScreenCaptureAccess();
            if (args.count == 2) {
                if (!WritePermissionFileAtomically(args[1], ok)) {
                    fprintf(stderr, "Failed to write permission status file: %s\n", args[1].UTF8String);
                    return 2;
                }
            }
            fprintf(stdout, "%s\n", ok ? "1" : "0");
            fflush(stdout);
            return ok ? 0 : 1;
        }

        if (args.count >= 1 && [args[0] isEqualToString:@"--smoke-frame"]) {
            NSString *smokeOutPath = nil;
            double timeoutSec = 2.5;
            for (NSUInteger i = 1; i < args.count; i++) {
                NSString *arg = args[i];
                if (!smokeOutPath && ![arg hasPrefix:@"-"]) {
                    smokeOutPath = arg;
                } else if ([arg isEqualToString:@"--timeout-sec"] && i + 1 < args.count) {
                    timeoutSec = [args[++i] doubleValue];
                } else {
                    PrintUsage(stderr);
                    return 2;
                }
            }
            if (smokeOutPath.length == 0) {
                PrintUsage(stderr);
                return 2;
            }
            [[NSFileManager defaultManager] removeItemAtPath:smokeOutPath error:nil];
            [NSApplication sharedApplication];
            AutoRefineMacSmokeProbe *probe = [[AutoRefineMacSmokeProbe alloc] initWithOutputPath:smokeOutPath];
            [probe startWithTimeoutSeconds:timeoutSec];
            [NSApp run];
            return 0;
        }

        NSString *outPath = nil;
        NSString *socketPath = nil;
        if (args.count == 1 && ![args[0] hasPrefix:@"-"]) {
            outPath = args[0];
        } else {
            for (NSUInteger i = 0; i < args.count; i++) {
                NSString *arg = args[i];
                if ([arg isEqualToString:@"--output"] && i + 1 < args.count) {
                    outPath = args[++i];
                } else if ([arg isEqualToString:@"--control-socket"] && i + 1 < args.count) {
                    socketPath = args[++i];
                } else {
                    PrintUsage(stderr);
                    return 2;
                }
            }
        }

        if (outPath.length == 0) {
            PrintUsage(stderr);
            return 2;
        }

        int controlFD = -1;
        if (socketPath.length > 0) {
            NSString *connErr = nil;
            controlFD = ConnectControlSocket(socketPath, &connErr);
            if (controlFD < 0) {
                fprintf(stderr, "AutoRefineMacRecorder control socket error: %s\n",
                        connErr.UTF8String ?: "connect failed");
                fflush(stderr);
                return 1;
            }
        }

        [[NSFileManager defaultManager] removeItemAtPath:outPath error:nil];
        NSURL *outURL = [NSURL fileURLWithPath:outPath];

        AutoRefineMacScreenRecorder *recorder = [[AutoRefineMacScreenRecorder alloc] initWithOutputURL:outURL controlFD:controlFD];

        signal(SIGINT, SIG_IGN);
        signal(SIGTERM, SIG_IGN);
        dispatch_queue_t sigQueue = dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0);
        dispatch_source_t sigintSrc = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGINT, 0, sigQueue);
        dispatch_source_t sigtermSrc = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, sigQueue);

        void (^handleStop)(void) = ^{
            [recorder stopCaptureWithCompletion:^(int exitCode, NSString * _Nullable errMsg) {
                NSDictionary *stoppedPayload = @{
                    @"event": @"recording_stopped",
                    @"ok": (exitCode == 0 ? @YES : @NO),
                    @"error": errMsg ?: [NSNull null],
                };
                [recorder emitEvent:stoppedPayload alsoStdout:NO];
                [recorder closeControlSocket];
                fflush(stdout);
                fflush(stderr);
                exit(exitCode);
            }];
        };
        dispatch_source_set_event_handler(sigintSrc, handleStop);
        dispatch_source_set_event_handler(sigtermSrc, handleStop);
        dispatch_resume(sigintSrc);
        dispatch_resume(sigtermSrc);

        if (controlFD >= 0) {
            dispatch_async(sigQueue, ^{
                char buf[256];
                NSMutableString *lineBuf = [NSMutableString string];
                while (1) {
                    ssize_t n = read(controlFD, buf, sizeof(buf));
                    if (n < 0) {
                        if (errno == EINTR) {
                            continue;
                        }
                        handleStop();
                        break;
                    }
                    if (n == 0) {
                        handleStop();
                        break;
                    }
                    NSString *chunk = [[NSString alloc] initWithBytes:buf length:(NSUInteger)n encoding:NSUTF8StringEncoding];
                    if (chunk) {
                        [lineBuf appendString:chunk];
                    }
                    NSRange nlRange = [lineBuf rangeOfString:@"\n"];
                    while (nlRange.location != NSNotFound) {
                        NSString *cmdLine = [[lineBuf substringToIndex:nlRange.location]
                            stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
                        [lineBuf deleteCharactersInRange:NSMakeRange(0, nlRange.location + 1)];
                        if ([cmdLine isEqualToString:@"stop"]) {
                            handleStop();
                            return;
                        }
                        nlRange = [lineBuf rangeOfString:@"\n"];
                    }
                }
            });
        }

        [NSApplication sharedApplication];
        [recorder startCaptureWithCompletion:^(NSError * _Nullable error) {
            if (error) {
                NSString *errDesc = error.localizedDescription ?: @"Failed to start ScreenCaptureKit stream";
                fprintf(stderr, "AutoRefineMacRecorder start error: %s\n", errDesc.UTF8String);
                fflush(stderr);
                [recorder emitEvent:@{
                    @"event": @"error",
                    @"message": errDesc,
                } alsoStdout:NO];
                [recorder closeControlSocket];
                exit(1);
            }
        }];

        [NSApp run];
    }
    return 0;
}
