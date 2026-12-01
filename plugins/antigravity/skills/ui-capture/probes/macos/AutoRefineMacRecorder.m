/*
 * AutoRefineMacRecorder.m
 *
 * Lightweight native macOS ScreenCaptureKit recorder that reports the exact
 * kernel monotonic presentation timestamp (`CMSampleBufferGetPresentationTimeStamp` /
 * `CLOCK_UPTIME_RAW` / `CACurrentMediaTime()`) of video frame 0 via a single
 * flushed JSON handshake line on stdout before finalizing MP4 output on SIGINT.
 */

#import <AVFoundation/AVFoundation.h>
#import <CoreGraphics/CoreGraphics.h>
#import <CoreMedia/CoreMedia.h>
#import <CoreVideo/CoreVideo.h>
#import <Foundation/Foundation.h>
#import <QuartzCore/QuartzCore.h>
#import <ScreenCaptureKit/ScreenCaptureKit.h>
#import <os/lock.h>
#import <signal.h>
#import <stdio.h>

@interface AutoRefineMacScreenRecorder : NSObject <SCStreamOutput, SCStreamDelegate>
@property (nonatomic, copy) NSURL *outputURL;
@property (nonatomic, strong) AVAssetWriter *writer;
@property (nonatomic, strong) AVAssetWriterInput *videoInput;
@property (nonatomic, strong) SCStream *stream;
@property (nonatomic, strong) dispatch_queue_t sampleQueue;
@property (nonatomic, assign) BOOL sessionStarted;
@property (nonatomic, assign) BOOL stopping;
@property (nonatomic, assign) BOOL finishedWithError;
@end

@implementation AutoRefineMacScreenRecorder {
    os_unfair_lock _lock;
}

- (instancetype)initWithOutputURL:(NSURL *)outputURL {
    self = [super init];
    if (self) {
        _outputURL = [outputURL copy];
        _sampleQueue = dispatch_queue_create("com.autorefine.mac.recorder.samples", DISPATCH_QUEUE_SERIAL);
        _lock = OS_UNFAIR_LOCK_INIT;
    }
    return self;
}

- (void)startCaptureWithCompletion:(void (^)(NSError * _Nullable error))completion {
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
        fprintf(stdout,
                "{\"event\":\"recording_started\",\"frame0_media_time\":%.6f,\"ack_emit_media_time\":%.6f}\n",
                frame0Sec,
                ackSec);
        fflush(stdout);
    }

    if (input.isReadyForMoreMediaData) {
        if (![input appendSampleBuffer:sampleBuffer] && writer.status == AVAssetWriterStatusFailed) {
            self.finishedWithError = YES;
        }
    }
}

- (void)stream:(SCStream *)stream didStopWithError:(NSError *)error {
    (void)stream;
    if (error) {
        self.finishedWithError = YES;
        fprintf(stderr, "SCStream stopped with error: %s\n", error.localizedDescription.UTF8String);
        fflush(stderr);
    }
}

- (void)stopCaptureWithCompletion:(void (^)(int exitCode))completion {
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
                completion(1);
                return;
            }
            [input markAsFinished];
            [writer finishWritingWithCompletionHandler:^{
                BOOL ok = (!self.finishedWithError && writer.status == AVAssetWriterStatusCompleted);
                if (!ok && writer.error) {
                    fprintf(stderr, "AVAssetWriter finish error: %s\n", writer.error.localizedDescription.UTF8String);
                    fflush(stderr);
                }
                completion(ok ? 0 : 1);
            }];
        });
    };

    if (stream) {
        [stream stopCaptureWithCompletionHandler:^(NSError * _Nullable stopErr) {
            if (stopErr) {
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

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc == 2 && strcmp(argv[1], "--check-permission") == 0) {
            BOOL ok = CGPreflightScreenCaptureAccess();
            fprintf(stdout, "%s\n", ok ? "1" : "0");
            fflush(stdout);
            return ok ? 0 : 1;
        }
        if (argc != 2 || argv[1][0] == '-') {
            fprintf(stderr, "Usage: AutoRefineMacRecorder <output.mp4> | --check-permission\n");
            return 2;
        }

        NSString *outPath = [NSString stringWithUTF8String:argv[1]];
        [[NSFileManager defaultManager] removeItemAtPath:outPath error:nil];
        NSURL *outURL = [NSURL fileURLWithPath:outPath];

        AutoRefineMacScreenRecorder *recorder = [[AutoRefineMacScreenRecorder alloc] initWithOutputURL:outURL];

        signal(SIGINT, SIG_IGN);
        signal(SIGTERM, SIG_IGN);
        dispatch_queue_t sigQueue = dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0);
        dispatch_source_t sigintSrc = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGINT, 0, sigQueue);
        dispatch_source_t sigtermSrc = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, sigQueue);

        void (^handleStop)(void) = ^{
            [recorder stopCaptureWithCompletion:^(int exitCode) {
                exit(exitCode);
            }];
        };
        dispatch_source_set_event_handler(sigintSrc, handleStop);
        dispatch_source_set_event_handler(sigtermSrc, handleStop);
        dispatch_resume(sigintSrc);
        dispatch_resume(sigtermSrc);

        [recorder startCaptureWithCompletion:^(NSError * _Nullable error) {
            if (error) {
                fprintf(stderr, "AutoRefineMacRecorder start error: %s\n", error.localizedDescription.UTF8String);
                fflush(stderr);
                exit(1);
            }
        }];

        dispatch_main();
    }
    return 0;
}
