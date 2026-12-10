/*
 * AutoRefineMacContinuityProbe.m
 *
 * Lightweight macOS AppKit / CoreAnimation runtime probe injected via
 * DYLD_INSERT_LIBRARIES.
 * Tracks active user interaction and animation reference counts using a single
 * monotonic clock (CACurrentMediaTime / CLOCK_UPTIME_RAW) and writes JSONL
 * interval events (probe_init, window_start, signal_change, window_end) to
 * AUTO_REFINE_PROBE_LOG.
 *
 * Supported input categories:
 *   - Mouse clicks and drags (left, right, other buttons)
 *   - Keyboard events (key down/up, shortcuts, typing bursts, key repeats)
 *   - Trackpad gestures and NSGestureRecognizer state transitions
 *   - Trackpad and wheel scrolling (NSScrollView live scroll & momentum)
 *   - Core Animation, NSAnimation, NSWindow, NSPopover, and CAMetalLayer
 *   - TBD: Joystick / game-controller events (GCController / HID gamepad)
 */

#import <AppKit/AppKit.h>
#import <CoreGraphics/CoreGraphics.h>
#import <Foundation/Foundation.h>
#import <QuartzCore/QuartzCore.h>
#import <math.h>
#import <objc/message.h>
#import <objc/runtime.h>
#import <os/lock.h>
#import <stdio.h>

static os_unfair_lock gProbeLock = OS_UNFAIR_LOCK_INIT;
static FILE *gLogFile = NULL;
static double gIdleGapSec = 0.150;
static BOOL gVerboseTicks = NO;

static BOOL gWindowOpen = NO;
static NSUInteger gWindowID = 0;
static double gWindowStartMedia = 0.0;
static double gLastActiveMedia = 0.0;
static double gFirstIdlePollMedia = 0.0;
static double gLastEmittedMedia = 0.0;
static double gLastDisplayTickMedia = 0.0;
static NSUInteger gWindowTickCount = 0;
static NSInteger gWindowMaxTouches = 0;
static NSInteger gWindowMaxKeys = 0;
static NSInteger gWindowMaxGestures = 0;
static NSInteger gWindowMaxScrolls = 0;
static NSMutableSet<NSString *> *gWindowReasons = nil;

static NSMutableDictionary<NSNumber *, NSNumber *> *gActiveMouseButtons = nil;
static NSMutableDictionary<NSNumber *, NSNumber *> *gActivePressedKeys = nil;
static NSMutableDictionary<NSNumber *, NSNumber *> *gActiveTrackpadGestures = nil;
static NSMutableDictionary<NSValue *, NSNumber *> *gActivePhaseScrolls = nil;
static NSMutableArray<NSNumber *> *gDiscreteScrollExpiries = nil;
static NSHashTable<NSGestureRecognizer *> *gActiveGestures = nil;
static NSMutableDictionary<NSValue *, NSNumber *> *gGestureLastSeenMedia = nil;
static NSHashTable<NSScrollView *> *gActiveLiveScrollViews = nil;
static NSHashTable<NSWindow *> *gActiveLiveResizeWindows = nil;
static NSHashTable<NSAnimation *> *gActiveNSAnimations = nil;
static NSMutableDictionary<NSValue *, NSNumber *> *gNSAnimationExpiries = nil;
static NSMutableDictionary<NSString *, NSNumber *> *gTrackedCAAnims = nil;
static NSMutableSet<NSString *> *gExpiredCAKeys = nil;
static NSMutableDictionary<NSString *, NSNumber *> *gPendingCADelayedTokens = nil;
static NSUInteger gNextCADelayToken = 1;
static NSMutableArray<NSNumber *> *gTrackedCAActions = nil;
static NSMutableDictionary<NSValue *, NSNumber *> *gTrackedWindowAnims = nil;
static NSMutableArray<NSNumber *> *gTransientWindowExpiries = nil;

static NSUInteger gPrevCatMouse = 0;
static NSUInteger gPrevCatKeyboard = 0;
static NSUInteger gPrevCatGesture = 0;
static NSUInteger gPrevCatAppKitAnim = 0;
static NSUInteger gPrevCatCA = 0;
static NSUInteger gPrevCatCAAction = 0;
static NSUInteger gPrevCatScroll = 0;
static NSUInteger gPrevCatWindow = 0;

static NSMapTable<NSWindow *, CADisplayLink *> *gWindowDisplayLinks = nil;
static NSMutableArray<id> *gDisplayTargets = nil;
static dispatch_source_t gIdlePollTimer = nil;
static uint64_t gLastPresentationHash = 0;
static BOOL gHasLastPresentationHash = NO;

static IMP gOrigSendEvent = NULL;
static IMP gOrigGestureSetState = NULL;
static IMP gOrigLayerAddAnim = NULL;
static IMP gOrigLayerRemoveAnimForKey = NULL;
static IMP gOrigLayerRemoveAllAnims = NULL;
static IMP gOrigLayerActionForKey = NULL;
static IMP gOrigMetalNextDrawable = NULL;
static IMP gOrigNSAnimStart = NULL;
static IMP gOrigNSAnimStop = NULL;
static IMP gOrigWindowSetFrameDisplayAnimate = NULL;
static IMP gOrigWindowBeginSheet = NULL;
static IMP gOrigWindowEndSheet = NULL;
static IMP gOrigWindowEndSheetReturnCode = NULL;
static IMP gOrigPopoverShow = NULL;
static IMP gOrigPopoverPerformClose = NULL;
static IMP gOrigPopoverClose = NULL;

typedef struct {
    NSInteger caAnims;
    NSInteger scrolls;
    uint64_t hash;
    BOOL hasVisibleContent;
} ProbeScanResult;

static double monotonicMediaNowLocked(void) {
    double now = CACurrentMediaTime();
    if (now < gLastEmittedMedia) {
        now = gLastEmittedMedia;
    } else {
        gLastEmittedMedia = now;
    }
    return now;
}

static void writeJSONLineLocked(NSString *line) {
    if (!gLogFile || !line) return;
    fprintf(gLogFile, "%s\n", line.UTF8String);
    fflush(gLogFile);
}

static void emitSignalChangeLocked(NSUInteger windowID, double mediaTime, NSString *category, NSUInteger active) {
    NSString *json = [NSString stringWithFormat:
        @"{\"type\":\"signal_change\",\"window_id\":%lu,"
         "\"media_time\":%.6f,\"category\":\"%@\",\"active\":%lu}",
        (unsigned long)windowID, mediaTime, category, (unsigned long)active];
    writeJSONLineLocked(json);
}

static void resetPrevCategoryCountsLocked(void) {
    gPrevCatMouse = 0;
    gPrevCatKeyboard = 0;
    gPrevCatGesture = 0;
    gPrevCatAppKitAnim = 0;
    gPrevCatCA = 0;
    gPrevCatCAAction = 0;
    gPrevCatScroll = 0;
    gPrevCatWindow = 0;
}

static void emitSignalTransitionsLocked(
    NSUInteger windowID,
    double mediaTime,
    NSUInteger curMouse,
    NSUInteger curKeyboard,
    NSUInteger curGesture,
    NSUInteger curAppKitAnim,
    NSUInteger curCA,
    NSUInteger curCAAction,
    NSUInteger curScroll,
    NSUInteger curWindow
) {
    if (curMouse != gPrevCatMouse) {
        emitSignalChangeLocked(windowID, mediaTime, @"mouse", curMouse);
        gPrevCatMouse = curMouse;
    }
    if (curKeyboard != gPrevCatKeyboard) {
        emitSignalChangeLocked(windowID, mediaTime, @"keyboard", curKeyboard);
        gPrevCatKeyboard = curKeyboard;
    }
    if (curGesture != gPrevCatGesture) {
        emitSignalChangeLocked(windowID, mediaTime, @"gesture", curGesture);
        gPrevCatGesture = curGesture;
    }
    if (curAppKitAnim != gPrevCatAppKitAnim) {
        emitSignalChangeLocked(windowID, mediaTime, @"appkit_anim", curAppKitAnim);
        gPrevCatAppKitAnim = curAppKitAnim;
    }
    if (curCA != gPrevCatCA) {
        emitSignalChangeLocked(windowID, mediaTime, @"ca_anim", curCA);
        gPrevCatCA = curCA;
    }
    if (curCAAction != gPrevCatCAAction) {
        emitSignalChangeLocked(windowID, mediaTime, @"ca_action", curCAAction);
        gPrevCatCAAction = curCAAction;
    }
    if (curScroll != gPrevCatScroll) {
        emitSignalChangeLocked(windowID, mediaTime, @"scroll", curScroll);
        gPrevCatScroll = curScroll;
    }
    if (curWindow != gPrevCatWindow) {
        emitSignalChangeLocked(windowID, mediaTime, @"window", curWindow);
        gPrevCatWindow = curWindow;
    }
}

static void pruneExpiredEntriesLocked(NSMutableDictionary *dict, NSMutableArray<NSNumber *> *arr, double nowMedia) {
    if (dict.count > 0) {
        NSMutableArray *expired = nil;
        for (id key in dict) {
            if ([dict[key] doubleValue] <= nowMedia) {
                if (!expired) expired = [NSMutableArray array];
                [expired addObject:key];
            }
        }
        if (expired) {
            [dict removeObjectsForKeys:expired];
        }
    }
    if (arr.count > 0) {
        NSMutableIndexSet *dropIdx = [NSMutableIndexSet indexSet];
        for (NSUInteger i = 0; i < arr.count; i++) {
            if (arr[i].doubleValue <= nowMedia) {
                [dropIdx addIndex:i];
            }
        }
        if (dropIdx.count > 0) {
            [arr removeObjectsAtIndexes:dropIdx];
        }
    }
}

static void pruneTrackedCAAnimsLocked(double nowMedia) {
    if (gTrackedCAAnims.count == 0) return;
    NSMutableArray<NSString *> *expired = nil;
    for (NSString *key in gTrackedCAAnims) {
        if (gTrackedCAAnims[key].doubleValue <= nowMedia) {
            if (!expired) expired = [NSMutableArray array];
            [expired addObject:key];
        }
    }
    if (expired) {
        for (NSString *key in expired) {
            [gExpiredCAKeys addObject:key];
        }
        [gTrackedCAAnims removeObjectsForKeys:expired];
    }
}

static NSInteger pruneStaleGesturesLocked(double nowMedia) {
    NSMutableArray<NSGestureRecognizer *> *stale = nil;
    for (NSGestureRecognizer *gr in gActiveGestures) {
        NSGestureRecognizerState st = gr.state;
        NSValue *ptr = [NSValue valueWithPointer:(__bridge const void *)gr];
        NSNumber *seen = gGestureLastSeenMedia[ptr];
        BOOL timedOut = (seen != nil) && ((nowMedia - seen.doubleValue) > 15.0);
        BOOL stillContinuous = (st == NSGestureRecognizerStateBegan || st == NSGestureRecognizerStateChanged);
        if (!stillContinuous || !gr.enabled || gr.view.window == nil || timedOut) {
            if (!stale) stale = [NSMutableArray array];
            [stale addObject:gr];
        }
    }
    for (NSGestureRecognizer *gr in stale) {
        [gActiveGestures removeObject:gr];
        [gGestureLastSeenMedia removeObjectForKey:[NSValue valueWithPointer:(__bridge const void *)gr]];
    }
    pruneExpiredEntriesLocked(gActiveTrackpadGestures, nil, nowMedia);
    return (NSInteger)(gActiveGestures.count + gActiveTrackpadGestures.count);
}

static NSInteger pruneStaleNSAnimationsLocked(double nowMedia) {
    NSMutableArray<NSAnimation *> *stale = nil;
    for (NSAnimation *anim in gActiveNSAnimations) {
        NSValue *ptr = [NSValue valueWithPointer:(__bridge const void *)anim];
        NSNumber *exp = gNSAnimationExpiries[ptr];
        BOOL expired = (exp != nil) && (nowMedia >= exp.doubleValue);
        if (!anim.isAnimating || expired) {
            if (!stale) stale = [NSMutableArray array];
            [stale addObject:anim];
        }
    }
    for (NSAnimation *anim in stale) {
        [gActiveNSAnimations removeObject:anim];
        [gNSAnimationExpiries removeObjectForKey:[NSValue valueWithPointer:(__bridge const void *)anim]];
    }
    pruneExpiredEntriesLocked(gNSAnimationExpiries, nil, nowMedia);
    return (NSInteger)gActiveNSAnimations.count;
}

static BOOL isIgnoredWindow(NSWindow *win) {
    if (!win) return YES;
    if (!win.visible || win.alphaValue <= 0.01) return YES;
    NSString *clsName = NSStringFromClass([win class]);
    if (!clsName) return YES;
    if ([clsName containsString:@"StatusBar"] ||
        [clsName containsString:@"ToolTip"] ||
        [clsName containsString:@"Cursor"] ||
        [clsName containsString:@"Candidate"] ||
        [clsName containsString:@"InputMethod"] ||
        [clsName containsString:@"TextInput"]) {
        return YES;
    }
    return NO;
}

static NSInteger pruneWindowAndScrollStateLocked(double nowMedia, NSInteger scannedScrolls) {
    pruneExpiredEntriesLocked(gActivePhaseScrolls, gDiscreteScrollExpiries, nowMedia);
    NSMutableArray<NSScrollView *> *staleScrolls = nil;
    for (NSScrollView *sv in gActiveLiveScrollViews) {
        if (!sv.window || !sv.window.visible) {
            if (!staleScrolls) staleScrolls = [NSMutableArray array];
            [staleScrolls addObject:sv];
        }
    }
    for (NSScrollView *sv in staleScrolls) {
        [gActiveLiveScrollViews removeObject:sv];
    }

    NSMutableArray<NSWindow *> *staleResize = nil;
    for (NSWindow *w in gActiveLiveResizeWindows) {
        if (!w.visible || !w.inLiveResize) {
            if (!staleResize) staleResize = [NSMutableArray array];
            [staleResize addObject:w];
        }
    }
    for (NSWindow *w in staleResize) {
        [gActiveLiveResizeWindows removeObject:w];
    }

    pruneExpiredEntriesLocked(gTrackedWindowAnims, gTransientWindowExpiries, nowMedia);
    return scannedScrolls + (NSInteger)gActivePhaseScrolls.count + (NSInteger)gDiscreteScrollExpiries.count + (NSInteger)gActiveLiveScrollViews.count;
}

static uint64_t fnvMix64(uint64_t h, uint64_t val) {
    h ^= val;
    h *= 1099511628211ULL;
    return h;
}

static uint64_t fnvMixDouble(uint64_t h, double d) {
    if (d == 0.0) d = 0.0;
    uint64_t bits = 0;
    memcpy(&bits, &d, sizeof(bits));
    return fnvMix64(h, bits);
}

static uint64_t fnvMixCGColor(uint64_t h, CGColorRef cgColor) {
    if (!cgColor) return fnvMix64(h, 0ULL);
    size_t count = CGColorGetNumberOfComponents(cgColor);
    const CGFloat *comps = CGColorGetComponents(cgColor);
    h = fnvMix64(h, (uint64_t)count);
    for (size_t i = 0; i < count && comps; i++) {
        h = fnvMixDouble(h, (double)comps[i]);
    }
    return h;
}

static double expectedCAAnimationDuration(CAAnimation *anim);

static BOOL isInfiniteCAAnimation(CAAnimation *anim) {
    if (!anim) return NO;
    Class matchMoveCls = NSClassFromString(@"CAMatchMoveAnimation");
    if (matchMoveCls && [anim isKindOfClass:matchMoveCls]) {
        return YES;
    }
    if (anim.speed == 0.0f) {
        return YES;
    }
    double dur = (double)anim.duration;
    double rep = (double)anim.repeatCount;
    double repDur = (double)anim.repeatDuration;
    if (isinf(dur) || dur >= 1e6 || isinf(rep) || rep >= 1e6 || isinf(repDur) || repDur >= 1e6) {
        return YES;
    }
    if ([anim isKindOfClass:[CAAnimationGroup class]]) {
        for (CAAnimation *child in ((CAAnimationGroup *)anim).animations) {
            if (isInfiniteCAAnimation(child)) return YES;
        }
    }
    return NO;
}

static BOOL isFiniteCAAnimation(CAAnimation *anim) {
    if (!anim || isInfiniteCAAnimation(anim)) return NO;
    double dur = expectedCAAnimationDuration(anim);
    return (dur > 0.0 && dur < 1e6);
}

static double singlePassCAAnimationDuration(CAAnimation *anim) {
    if (!anim) return 0.0;
    double d = 0.0;
    if ([anim isKindOfClass:[CASpringAnimation class]]) {
        d = (double)((CASpringAnimation *)anim).settlingDuration;
    }
    if ([anim isKindOfClass:[CAAnimationGroup class]]) {
        for (CAAnimation *child in ((CAAnimationGroup *)anim).animations) {
            double cd = singlePassCAAnimationDuration(child);
            if (cd > d) d = cd;
        }
    }
    if ((double)anim.duration > d) {
        d = (double)anim.duration;
    }
    return d;
}

static double expectedCAAnimationDuration(CAAnimation *anim) {
    if (!anim) return 0.25;
    double base = singlePassCAAnimationDuration(anim);
    if (base <= 0.0) {
        return 0.0;
    }
    double total = base;
    if (anim.autoreverses) {
        total *= 2.0;
    }
    double rep = (double)anim.repeatCount;
    if (rep > 1.0 && rep < 1e9) {
        total *= rep;
    }
    double repDur = (double)anim.repeatDuration;
    if (repDur > 0.0 && repDur < 1e9) {
        total = MAX(total, repDur * (anim.autoreverses ? 2.0 : 1.0));
    }
    float speed = anim.speed;
    if (speed > 0.0f) {
        total /= (double)speed;
    }
    return total;
}

static BOOL isIgnoredIndicatorSubtree(CALayer *layer) {
    if (!layer) return NO;
    id delegate = layer.delegate;
    if (delegate) {
        if ([delegate isKindOfClass:[NSProgressIndicator class]]) {
            if (((NSProgressIndicator *)delegate).isIndeterminate) {
                return YES;
            }
        }
        NSString *delCls = NSStringFromClass([delegate class]);
        if ([delCls containsString:@"TextInsertionIndicator"] ||
            [delCls containsString:@"InsertionIndicator"] ||
            [delCls containsString:@"CursorView"]) {
            return YES;
        }
    }
    NSString *layerCls = NSStringFromClass([layer class]);
    if ([layerCls containsString:@"TextInsertionIndicator"] ||
        [layerCls containsString:@"InsertionIndicator"] ||
        [layerCls containsString:@"_NSCursor"]) {
        return YES;
    }
    if (layer.name && ([layer.name containsString:@"InsertionIndicator"] ||
                       [layer.name containsString:@"caret"])) {
        return YES;
    }
    return NO;
}

static BOOL isLayerEffectivelyVisible(CALayer *layer) {
    CALayer *cur = layer;
    NSView *outerView = nil;
    while (cur) {
        if (cur.hidden || cur.opacity <= 0.01f) {
            return NO;
        }
        if (isIgnoredIndicatorSubtree(cur)) {
            return NO;
        }
        id delegate = cur.delegate;
        if (delegate && [delegate isKindOfClass:[NSView class]]) {
            outerView = (NSView *)delegate;
        }
        if (delegate && [delegate isKindOfClass:[NSWindow class]]) {
            return !isIgnoredWindow((NSWindow *)delegate);
        }
        cur = cur.superlayer;
    }
    if (outerView) {
        if (outerView.hiddenOrHasHiddenAncestor) return NO;
        return !isIgnoredWindow(outerView.window);
    }
    return NO;
}

static CALayer *safePresentationLayer(CALayer *layer) {
    if (!layer) return nil;
    @try {
        return layer.presentationLayer;
    } @catch (NSException * __unused exc) {
        return nil;
    }
}

static CFTimeInterval safeLayerConvertTimeToRoot(CALayer *layer, CFTimeInterval timeVal, CFTimeInterval fallback) {
    if (!layer) return fallback;
    @try {
        return [layer convertTime:timeVal toLayer:nil];
    } @catch (NSException * __unused exc) {
        return fallback;
    }
}

static void inspectLayerSubtree(
    CALayer *layer,
    int depth,
    double nowMedia,
    NSSet<NSString *> *pendingCAKeys,
    NSSet<NSString *> *expiredCAKeys,
    NSInteger *caAnimCountOut,
    NSInteger *scrollCountOut,
    uint64_t *hashOut,
    NSMutableSet<NSValue *> *visited
) {
    if (!layer || depth > 48) return;
    NSValue *ptrVal = [NSValue valueWithPointer:(__bridge const void *)layer];
    if ([visited containsObject:ptrVal]) return;
    [visited addObject:ptrVal];

    if (layer.hidden || layer.opacity <= 0.01f) return;
    if (isIgnoredIndicatorSubtree(layer)) return;

    CALayer *pres = safePresentationLayer(layer) ?: layer;
    @try {
        if (pres.hidden || pres.opacity <= 0.01f) return;
    } @catch (NSException * __unused exc) {
        pres = layer;
    }

    NSArray<NSString *> *keys = layer.animationKeys;
    BOOL hasOnlyInfiniteAnims = NO;
    if (keys.count > 0) {
        NSInteger finiteActiveOnLayer = 0;
        NSInteger infiniteOnLayer = 0;
        for (NSString *k in keys) {
            CAAnimation *a = [layer animationForKey:k];
            if (!a) continue;
            if (isFiniteCAAnimation(a)) {
                NSString *tKey = [NSString stringWithFormat:@"%p:%@", (__bridge const void *)layer, k];
                if ([pendingCAKeys containsObject:tKey] || [expiredCAKeys containsObject:tKey]) {
                    continue;
                }
                if (a.beginTime > 0.0) {
                    double startMedia = safeLayerConvertTimeToRoot(layer, a.beginTime, a.beginTime);
                    if (startMedia > nowMedia + 0.04) {
                        continue;
                    }
                    double expDur = expectedCAAnimationDuration(a);
                    if (expDur > 0.0 && (startMedia + expDur + 0.06) <= nowMedia) {
                        continue;
                    }
                }
                finiteActiveOnLayer++;
                (*caAnimCountOut)++;
            } else {
                infiniteOnLayer++;
            }
        }
        hasOnlyInfiniteAnims = (finiteActiveOnLayer == 0 && infiniteOnLayer > 0);
    }

    CALayer *hashLayer = hasOnlyInfiniteAnims ? layer : pres;
    @try {
        uint64_t h = *hashOut;
        CGRect bounds = hashLayer.bounds;
        CGPoint pos = hashLayer.position;
        CGPoint anchor = hashLayer.anchorPoint;
        CATransform3D t = hashLayer.transform;

        h = fnvMixDouble(h, bounds.origin.x);
        h = fnvMixDouble(h, bounds.origin.y);
        h = fnvMixDouble(h, bounds.size.width);
        h = fnvMixDouble(h, bounds.size.height);
        h = fnvMixDouble(h, pos.x);
        h = fnvMixDouble(h, pos.y);
        h = fnvMixDouble(h, anchor.x);
        h = fnvMixDouble(h, anchor.y);
        h = fnvMixDouble(h, hashLayer.opacity);
        h = fnvMixDouble(h, hashLayer.cornerRadius);
        h = fnvMixDouble(h, t.m11); h = fnvMixDouble(h, t.m12); h = fnvMixDouble(h, t.m13); h = fnvMixDouble(h, t.m14);
        h = fnvMixDouble(h, t.m21); h = fnvMixDouble(h, t.m22); h = fnvMixDouble(h, t.m23); h = fnvMixDouble(h, t.m24);
        h = fnvMixDouble(h, t.m31); h = fnvMixDouble(h, t.m32); h = fnvMixDouble(h, t.m33); h = fnvMixDouble(h, t.m34);
        h = fnvMixDouble(h, t.m41); h = fnvMixDouble(h, t.m42); h = fnvMixDouble(h, t.m43); h = fnvMixDouble(h, t.m44);
        h = fnvMixCGColor(h, hashLayer.backgroundColor);

        if ([hashLayer isKindOfClass:[CAShapeLayer class]]) {
            CAShapeLayer *sl = (CAShapeLayer *)hashLayer;
            h = fnvMixDouble(h, sl.strokeStart);
            h = fnvMixDouble(h, sl.strokeEnd);
            h = fnvMixDouble(h, sl.lineDashPhase);
            h = fnvMixCGColor(h, sl.fillColor);
            h = fnvMixCGColor(h, sl.strokeColor);
            if (sl.path) {
                CGRect pb = CGPathGetPathBoundingBox(sl.path);
                h = fnvMixDouble(h, pb.origin.x);
                h = fnvMixDouble(h, pb.origin.y);
                h = fnvMixDouble(h, pb.size.width);
                h = fnvMixDouble(h, pb.size.height);
            }
        } else if ([hashLayer isKindOfClass:[CAGradientLayer class]]) {
            CAGradientLayer *gl = (CAGradientLayer *)hashLayer;
            h = fnvMixDouble(h, gl.startPoint.x);
            h = fnvMixDouble(h, gl.startPoint.y);
            h = fnvMixDouble(h, gl.endPoint.x);
            h = fnvMixDouble(h, gl.endPoint.y);
            for (id locObj in gl.locations) {
                if ([locObj isKindOfClass:[NSNumber class]]) {
                    h = fnvMixDouble(h, ((NSNumber *)locObj).doubleValue);
                }
            }
            for (id c in gl.colors) {
                h = fnvMixCGColor(h, (__bridge CGColorRef)c);
            }
        } else if ([hashLayer isKindOfClass:[CAReplicatorLayer class]]) {
            CAReplicatorLayer *rl = (CAReplicatorLayer *)hashLayer;
            CATransform3D rt = rl.instanceTransform;
            h = fnvMix64(h, (uint64_t)rl.instanceCount);
            h = fnvMixDouble(h, rt.m41);
            h = fnvMixDouble(h, rt.m42);
            h = fnvMixDouble(h, rt.m11);
            h = fnvMixDouble(h, rt.m22);
        } else if ([hashLayer isKindOfClass:[CATextLayer class]]) {
            CATextLayer *tl = (CATextLayer *)hashLayer;
            id strObj = tl.string;
            if ([strObj respondsToSelector:@selector(hash)]) {
                h = fnvMix64(h, (uint64_t)[strObj hash]);
            }
            h = fnvMixDouble(h, tl.fontSize);
            h = fnvMixCGColor(h, tl.foregroundColor);
        }

        *hashOut = h;
    } @catch (NSException * __unused exc) {
        // Keep *hashOut unchanged and continue subtree traversal cleanly.
    }

    if (layer.mask) {
        inspectLayerSubtree(layer.mask, depth + 1, nowMedia, pendingCAKeys, expiredCAKeys, caAnimCountOut, scrollCountOut, hashOut, visited);
    }

    NSArray<CALayer *> *subs = [layer.sublayers copy];
    for (CALayer *sub in subs) {
        inspectLayerSubtree(sub, depth + 1, nowMedia, pendingCAKeys, expiredCAKeys, caAnimCountOut, scrollCountOut, hashOut, visited);
    }
}

static ProbeScanResult scanActiveWindowsMainThread(void) {
    ProbeScanResult result = {0, 0, 14695981039346656037ULL, NO};
    os_unfair_lock_lock(&gProbeLock);
    double nowMedia = CACurrentMediaTime();
    pruneTrackedCAAnimsLocked(nowMedia);
    NSSet<NSString *> *pendingCAKeys = [NSSet setWithArray:gPendingCADelayedTokens.allKeys];
    NSSet<NSString *> *expiredCAKeys = [gExpiredCAKeys copy];
    os_unfair_lock_unlock(&gProbeLock);

    if (!NSApp) return result;
    NSMutableSet<NSValue *> *visited = [NSMutableSet set];
    for (NSWindow *win in [NSApp windows]) {
        if (isIgnoredWindow(win)) continue;
        result.hasVisibleContent = YES;

        NSRect wf = win.frame;
        result.hash = fnvMixDouble(result.hash, wf.origin.x);
        result.hash = fnvMixDouble(result.hash, wf.origin.y);
        result.hash = fnvMixDouble(result.hash, wf.size.width);
        result.hash = fnvMixDouble(result.hash, wf.size.height);
        result.hash = fnvMixDouble(result.hash, win.alphaValue);

        NSView *rootView = win.contentView.superview ?: win.contentView;
        CALayer *rootLayer = rootView.layer;
        if (rootLayer) {
            inspectLayerSubtree(rootLayer, 0, nowMedia, pendingCAKeys, expiredCAKeys, &result.caAnims, &result.scrolls, &result.hash, visited);
        }
    }
    return result;
}

static void recordActivityEvent(NSString *primaryReason, ProbeScanResult scan, BOOL countTick, BOOL presentationChanged);

static void scheduleIdlePollTimerOnMainThread(void) {
    dispatch_block_t ensureBlock = ^{
        os_unfair_lock_lock(&gProbeLock);
        if (gIdlePollTimer != nil || !gWindowOpen) {
            os_unfair_lock_unlock(&gProbeLock);
            return;
        }
        dispatch_source_t timer = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
        dispatch_source_set_timer(timer, dispatch_time(DISPATCH_TIME_NOW, 20 * NSEC_PER_MSEC), 20 * NSEC_PER_MSEC, 5 * NSEC_PER_MSEC);
        dispatch_source_set_event_handler(timer, ^{
            ProbeScanResult scan = scanActiveWindowsMainThread();
            os_unfair_lock_lock(&gProbeLock);
            double nowMedia = monotonicMediaNowLocked();

            pruneExpiredEntriesLocked(gActiveMouseButtons, nil, nowMedia);
            pruneExpiredEntriesLocked(gActivePressedKeys, nil, nowMedia);
            NSInteger mouseBtns = (NSInteger)gActiveMouseButtons.count;
            NSInteger keys = (NSInteger)gActivePressedKeys.count;
            NSInteger gestures = pruneStaleGesturesLocked(nowMedia);
            NSInteger appkitAnims = pruneStaleNSAnimationsLocked(nowMedia);
            pruneTrackedCAAnimsLocked(nowMedia);
            pruneExpiredEntriesLocked(nil, gTrackedCAActions, nowMedia);
            NSInteger scrollTotal = pruneWindowAndScrollStateLocked(nowMedia, scan.scrolls);
            NSInteger caTracked = (NSInteger)gTrackedCAAnims.count;
            NSInteger caActions = (NSInteger)gTrackedCAActions.count;
            NSInteger winActive = (NSInteger)(gTrackedWindowAnims.count + gTransientWindowExpiries.count + gActiveLiveResizeWindows.count);

            NSInteger activeSignals = mouseBtns + keys + gestures + appkitAnims + caTracked + caActions + scan.caAnims + scrollTotal + winActive;

            if (activeSignals > 0) {
                gLastActiveMedia = nowMedia;
                gFirstIdlePollMedia = 0.0;
                if (mouseBtns > 0) [gWindowReasons addObject:@"mouse"];
                if (keys > 0) [gWindowReasons addObject:@"keyboard"];
                if (gestures > 0) [gWindowReasons addObject:@"gesture"];
                if (appkitAnims > 0) [gWindowReasons addObject:@"appkit_anim"];
                if ((caTracked + scan.caAnims) > 0) [gWindowReasons addObject:@"ca_anim"];
                if (caActions > 0) [gWindowReasons addObject:@"ca_action"];
                if (scrollTotal > 0) [gWindowReasons addObject:@"scroll"];
                if (winActive > 0) [gWindowReasons addObject:@"window"];

                if (mouseBtns > gWindowMaxTouches) gWindowMaxTouches = mouseBtns;
                if (keys > gWindowMaxKeys) gWindowMaxKeys = keys;
                if (gestures > gWindowMaxGestures) gWindowMaxGestures = gestures;
                if (scrollTotal > gWindowMaxScrolls) gWindowMaxScrolls = scrollTotal;

                if (gWindowOpen) {
                    emitSignalTransitionsLocked(
                        gWindowID,
                        nowMedia,
                        (NSUInteger)mouseBtns,
                        (NSUInteger)keys,
                        (NSUInteger)gestures,
                        (NSUInteger)appkitAnims,
                        (NSUInteger)(caTracked + scan.caAnims),
                        (NSUInteger)caActions,
                        (NSUInteger)scrollTotal,
                        (NSUInteger)winActive
                    );
                }
                os_unfair_lock_unlock(&gProbeLock);
                return;
            }

            if (gWindowOpen) {
                emitSignalTransitionsLocked(gWindowID, nowMedia, 0, 0, 0, 0, 0, 0, 0, 0);
                if (gFirstIdlePollMedia <= 0.0) {
                    gFirstIdlePollMedia = nowMedia;
                }
                BOOL pastIdle = (nowMedia - gLastActiveMedia) >= gIdleGapSec;
                BOOL pastMinDebounce = (nowMedia - gFirstIdlePollMedia) >= (gIdleGapSec * 0.5);
                if (pastIdle && pastMinDebounce) {
                    double endMedia = gLastActiveMedia;
                    double duration = MAX(0.0, endMedia - gWindowStartMedia);
                    NSArray<NSString *> *sortedReasons = [[gWindowReasons allObjects] sortedArrayUsingSelector:@selector(compare:)];
                    NSMutableArray<NSString *> *escapedReasons = [NSMutableArray arrayWithCapacity:sortedReasons.count];
                    for (NSString *r in sortedReasons) {
                        [escapedReasons addObject:[NSString stringWithFormat:@"\"%@\"", r]];
                    }
                    NSString *reasonsJson = [NSString stringWithFormat:@"[%@]", [escapedReasons componentsJoinedByString:@","]];
                    NSString *endJson = [NSString stringWithFormat:
                        @"{\"type\":\"window_end\",\"window_id\":%lu,"
                         "\"start_media_time\":%.6f,\"end_media_time\":%.6f,"
                         "\"close_media_time\":%.6f,\"duration_sec\":%.6f,"
                         "\"tick_count\":%lu,\"reasons\":%@,"
                         "\"max_touches\":%ld,\"max_keys\":%ld,"
                         "\"max_gestures\":%ld,\"max_scrolls\":%ld}",
                        (unsigned long)gWindowID, gWindowStartMedia, endMedia,
                        nowMedia, duration, (unsigned long)gWindowTickCount,
                        reasonsJson, (long)gWindowMaxTouches, (long)gWindowMaxKeys,
                        (long)gWindowMaxGestures, (long)gWindowMaxScrolls];
                    writeJSONLineLocked(endJson);

                    gWindowOpen = NO;
                    gFirstIdlePollMedia = 0.0;
                    [gWindowReasons removeAllObjects];
                    resetPrevCategoryCountsLocked();

                    if (gIdlePollTimer) {
                        dispatch_source_cancel(gIdlePollTimer);
                        gIdlePollTimer = nil;
                    }
                }
            } else {
                if (gIdlePollTimer) {
                    dispatch_source_cancel(gIdlePollTimer);
                    gIdlePollTimer = nil;
                }
            }
            os_unfair_lock_unlock(&gProbeLock);
        });
        gIdlePollTimer = timer;
        dispatch_resume(timer);
        os_unfair_lock_unlock(&gProbeLock);
    };

    if ([NSThread isMainThread]) {
        ensureBlock();
    } else {
        dispatch_async(dispatch_get_main_queue(), ensureBlock);
    }
}

static void recordActivityEvent(NSString *primaryReason, ProbeScanResult scan, BOOL countTick, BOOL presentationChanged) {
    BOOL openedNow = NO;
    os_unfair_lock_lock(&gProbeLock);
    double nowMedia = monotonicMediaNowLocked();

    pruneExpiredEntriesLocked(gActiveMouseButtons, nil, nowMedia);
    pruneExpiredEntriesLocked(gActivePressedKeys, nil, nowMedia);
    NSInteger mouseBtns = (NSInteger)gActiveMouseButtons.count;
    NSInteger keys = (NSInteger)gActivePressedKeys.count;
    NSInteger gestures = pruneStaleGesturesLocked(nowMedia);
    NSInteger appkitAnims = pruneStaleNSAnimationsLocked(nowMedia);
    pruneTrackedCAAnimsLocked(nowMedia);
    pruneExpiredEntriesLocked(nil, gTrackedCAActions, nowMedia);
    NSInteger scrollTotal = pruneWindowAndScrollStateLocked(nowMedia, scan.scrolls);

    NSInteger caTracked = (NSInteger)gTrackedCAAnims.count;
    NSInteger caActions = (NSInteger)gTrackedCAActions.count;
    NSInteger caTotal = caTracked + scan.caAnims;
    NSInteger winActive = (NSInteger)(gTrackedWindowAnims.count + gTransientWindowExpiries.count + gActiveLiveResizeWindows.count);

    if (!gWindowOpen) {
        gWindowOpen = YES;
        openedNow = YES;
        gWindowID += 1;
        gWindowStartMedia = nowMedia;
        gWindowTickCount = 0;
        gWindowMaxTouches = mouseBtns;
        gWindowMaxKeys = keys;
        gWindowMaxGestures = gestures;
        gWindowMaxScrolls = scrollTotal;
        if (!gWindowReasons) {
            gWindowReasons = [NSMutableSet set];
        } else {
            [gWindowReasons removeAllObjects];
        }
        resetPrevCategoryCountsLocked();

        NSString *openReason = primaryReason ?: @"activity";
        NSString *startJson = [NSString stringWithFormat:
            @"{\"type\":\"window_start\",\"window_id\":%lu,\"media_time\":%.6f,\"reason\":\"%@\"}",
            (unsigned long)gWindowID, nowMedia, openReason];
        writeJSONLineLocked(startJson);
    }

    gLastActiveMedia = nowMedia;
    gFirstIdlePollMedia = 0.0;
    if (countTick) {
        gWindowTickCount += 1;
    }
    if (mouseBtns > gWindowMaxTouches) gWindowMaxTouches = mouseBtns;
    if (keys > gWindowMaxKeys) gWindowMaxKeys = keys;
    if (gestures > gWindowMaxGestures) gWindowMaxGestures = gestures;
    if (scrollTotal > gWindowMaxScrolls) gWindowMaxScrolls = scrollTotal;

    if (primaryReason) [gWindowReasons addObject:primaryReason];
    if (presentationChanged) [gWindowReasons addObject:@"update"];
    if (mouseBtns > 0) [gWindowReasons addObject:@"mouse"];
    if (keys > 0) [gWindowReasons addObject:@"keyboard"];
    if (gestures > 0) [gWindowReasons addObject:@"gesture"];
    if (appkitAnims > 0) [gWindowReasons addObject:@"appkit_anim"];
    if (caTotal > 0) [gWindowReasons addObject:@"ca_anim"];
    if (caActions > 0) [gWindowReasons addObject:@"ca_action"];
    if (scrollTotal > 0) [gWindowReasons addObject:@"scroll"];
    if (winActive > 0) [gWindowReasons addObject:@"window"];

    emitSignalTransitionsLocked(
        gWindowID,
        nowMedia,
        (NSUInteger)mouseBtns,
        (NSUInteger)keys,
        (NSUInteger)gestures,
        (NSUInteger)appkitAnims,
        (NSUInteger)caTotal,
        (NSUInteger)caActions,
        (NSUInteger)scrollTotal,
        (NSUInteger)winActive
    );

    if (gVerboseTicks && countTick) {
        NSString *tickJson = [NSString stringWithFormat:
            @"{\"type\":\"frame_tick\",\"window_id\":%lu,\"media_time\":%.6f,"
             "\"mouse\":%ld,\"keyboard\":%ld,\"gestures\":%ld,\"appkit_anims\":%ld,"
             "\"ca_anims\":%ld,\"ca_actions\":%ld,\"scrolls\":%ld,\"windows\":%ld}",
            (unsigned long)gWindowID, nowMedia,
            (long)mouseBtns, (long)keys, (long)gestures, (long)appkitAnims,
            (long)caTotal, (long)caActions, (long)scrollTotal, (long)winActive];
        writeJSONLineLocked(tickJson);
    }
    os_unfair_lock_unlock(&gProbeLock);

    if (openedNow) {
        scheduleIdlePollTimerOnMainThread();
    }
}

static void recordDiscretePulse(NSString *category) {
    BOOL openedNow = NO;
    os_unfair_lock_lock(&gProbeLock);
    double nowMedia = monotonicMediaNowLocked();

    pruneExpiredEntriesLocked(gActiveMouseButtons, nil, nowMedia);
    pruneExpiredEntriesLocked(gActivePressedKeys, nil, nowMedia);
    NSInteger mouseBtns = (NSInteger)gActiveMouseButtons.count;
    NSInteger keys = (NSInteger)gActivePressedKeys.count;
    NSInteger gestures = pruneStaleGesturesLocked(nowMedia);
    NSInteger appkitAnims = pruneStaleNSAnimationsLocked(nowMedia);
    pruneTrackedCAAnimsLocked(nowMedia);
    pruneExpiredEntriesLocked(nil, gTrackedCAActions, nowMedia);
    NSInteger scrollTotal = pruneWindowAndScrollStateLocked(nowMedia, 0);
    NSInteger caTracked = (NSInteger)gTrackedCAAnims.count;
    NSInteger caActions = (NSInteger)gTrackedCAActions.count;
    NSInteger winActive = (NSInteger)(gTrackedWindowAnims.count + gTransientWindowExpiries.count + gActiveLiveResizeWindows.count);

    BOOL isMouse = [category isEqualToString:@"mouse"];
    BOOL isKey = [category isEqualToString:@"keyboard"];
    BOOL isGest = [category isEqualToString:@"gesture"];

    if (!gWindowOpen) {
        gWindowOpen = YES;
        openedNow = YES;
        gWindowID += 1;
        gWindowStartMedia = nowMedia;
        gWindowTickCount = 0;
        gWindowMaxTouches = isMouse ? MAX(1, mouseBtns) : mouseBtns;
        gWindowMaxKeys = isKey ? MAX(1, keys) : keys;
        gWindowMaxGestures = isGest ? MAX(1, gestures) : gestures;
        gWindowMaxScrolls = scrollTotal;
        if (!gWindowReasons) gWindowReasons = [NSMutableSet set];
        else [gWindowReasons removeAllObjects];
        resetPrevCategoryCountsLocked();

        NSString *startJson = [NSString stringWithFormat:
            @"{\"type\":\"window_start\",\"window_id\":%lu,\"media_time\":%.6f,\"reason\":\"%@\"}",
            (unsigned long)gWindowID, nowMedia, category];
        writeJSONLineLocked(startJson);
    }

    gLastActiveMedia = nowMedia;
    gFirstIdlePollMedia = 0.0;
    gWindowTickCount += 1;
    if (isMouse && gWindowMaxTouches < 1) gWindowMaxTouches = 1;
    if (isKey && gWindowMaxKeys < 1) gWindowMaxKeys = 1;
    if (isGest && gWindowMaxGestures < 1) gWindowMaxGestures = 1;
    [gWindowReasons addObject:category];

    emitSignalTransitionsLocked(
        gWindowID,
        nowMedia,
        isMouse ? MAX((NSUInteger)1, (NSUInteger)mouseBtns) : (NSUInteger)mouseBtns,
        isKey ? MAX((NSUInteger)1, (NSUInteger)keys) : (NSUInteger)keys,
        isGest ? MAX((NSUInteger)1, (NSUInteger)gestures) : (NSUInteger)gestures,
        (NSUInteger)appkitAnims,
        (NSUInteger)caTracked,
        (NSUInteger)caActions,
        (NSUInteger)scrollTotal,
        (NSUInteger)winActive
    );
    emitSignalTransitionsLocked(
        gWindowID,
        nowMedia,
        (NSUInteger)mouseBtns,
        (NSUInteger)keys,
        (NSUInteger)gestures,
        (NSUInteger)appkitAnims,
        (NSUInteger)caTracked,
        (NSUInteger)caActions,
        (NSUInteger)scrollTotal,
        (NSUInteger)winActive
    );
    os_unfair_lock_unlock(&gProbeLock);

    if (openedNow) {
        scheduleIdlePollTimerOnMainThread();
    }
}

@interface AutoRefineDisplayTarget : NSObject
@end

@implementation AutoRefineDisplayTarget
- (void)onDisplayLink:(CADisplayLink *)sender {
    double nowCheck = CACurrentMediaTime();
    os_unfair_lock_lock(&gProbeLock);
    if (nowCheck - gLastDisplayTickMedia < 0.004) {
        os_unfair_lock_unlock(&gProbeLock);
        return;
    }
    gLastDisplayTickMedia = nowCheck;
    os_unfair_lock_unlock(&gProbeLock);

    ProbeScanResult scan = scanActiveWindowsMainThread();

    BOOL presentationChanged = NO;
    os_unfair_lock_lock(&gProbeLock);
    double nowMedia = CACurrentMediaTime();
    if (scan.hasVisibleContent) {
        if (gHasLastPresentationHash && scan.hash != gLastPresentationHash) {
            presentationChanged = YES;
        }
        gLastPresentationHash = scan.hash;
        gHasLastPresentationHash = YES;
    }

    pruneExpiredEntriesLocked(gActiveMouseButtons, nil, nowMedia);
    pruneExpiredEntriesLocked(gActivePressedKeys, nil, nowMedia);
    NSInteger mouseBtns = (NSInteger)gActiveMouseButtons.count;
    NSInteger keys = (NSInteger)gActivePressedKeys.count;
    NSInteger gestures = pruneStaleGesturesLocked(nowMedia);
    NSInteger appkitAnims = pruneStaleNSAnimationsLocked(nowMedia);
    pruneTrackedCAAnimsLocked(nowMedia);
    pruneExpiredEntriesLocked(nil, gTrackedCAActions, nowMedia);
    NSInteger scrollTotal = pruneWindowAndScrollStateLocked(nowMedia, scan.scrolls);
    NSInteger winActive = (NSInteger)(gTrackedWindowAnims.count + gTransientWindowExpiries.count + gActiveLiveResizeWindows.count);

    BOOL hasTrackedState = (mouseBtns > 0) || (keys > 0) || (gestures > 0) || (appkitAnims > 0) ||
                           (gTrackedCAAnims.count > 0) || (gTrackedCAActions.count > 0) ||
                           (scrollTotal > 0) || (winActive > 0);
    os_unfair_lock_unlock(&gProbeLock);

    BOOL hasExplicitSignal = hasTrackedState || (scan.caAnims > 0) || (scan.scrolls > 0);
    if (!hasExplicitSignal && !presentationChanged) {
        return;
    }

    NSString *reason = @"update";
    if (mouseBtns > 0) reason = @"mouse";
    else if (keys > 0) reason = @"keyboard";
    else if (gestures > 0) reason = @"gesture";
    else if (scrollTotal > 0) reason = @"scroll";
    else if (appkitAnims > 0) reason = @"appkit_anim";
    else if (winActive > 0) reason = @"window";
    else if (scan.caAnims > 0) reason = @"ca_anim";

    recordActivityEvent(reason, scan, YES, presentationChanged);
}
@end

static void attachDisplayLinkToWindow(NSWindow *win) {
    if (!win || isIgnoredWindow(win)) return;
    if (![win respondsToSelector:@selector(displayLinkWithTarget:selector:)]) return;

    os_unfair_lock_lock(&gProbeLock);
    BOOL already = ([gWindowDisplayLinks objectForKey:win] != nil);
    os_unfair_lock_unlock(&gProbeLock);
    if (already) return;

    AutoRefineDisplayTarget *target = [[AutoRefineDisplayTarget alloc] init];
    CADisplayLink *link = [win displayLinkWithTarget:target selector:@selector(onDisplayLink:)];
    if (!link) return;
    [link addToRunLoop:[NSRunLoop mainRunLoop] forMode:NSRunLoopCommonModes];

    os_unfair_lock_lock(&gProbeLock);
    if ([gWindowDisplayLinks objectForKey:win] != nil) {
        [link invalidate];
    } else {
        [gWindowDisplayLinks setObject:link forKey:win];
        [gDisplayTargets addObject:target];
    }
    os_unfair_lock_unlock(&gProbeLock);
}

static void detachDisplayLinkFromWindow(NSWindow *win) {
    if (!win) return;
    os_unfair_lock_lock(&gProbeLock);
    CADisplayLink *link = [gWindowDisplayLinks objectForKey:win];
    if (link) {
        [link invalidate];
        [gWindowDisplayLinks removeObjectForKey:win];
    }
    os_unfair_lock_unlock(&gProbeLock);
}

static void attachToAllVisibleWindows(void) {
    if (!NSApp) return;
    for (NSWindow *win in [NSApp windows]) {
        attachDisplayLinkToWindow(win);
    }
}

static void hooked_sendEvent(id self, SEL _cmd, NSEvent *event) {
    if (!event) {
        if (gOrigSendEvent) ((void (*)(id, SEL, NSEvent *))gOrigSendEvent)(self, _cmd, event);
        return;
    }

    NSEventType type = event.type;
    NSString *reason = nil;
    NSString *discretePulse = nil;
    BOOL shouldRecord = NO;

    switch (type) {
        case NSEventTypeMouseMoved:
        case NSEventTypeMouseEntered:
        case NSEventTypeMouseExited:
        case NSEventTypeCursorUpdate:
        case NSEventTypeAppKitDefined:
        case NSEventTypeSystemDefined:
        case NSEventTypeApplicationDefined:
        case NSEventTypeFlagsChanged:
            // Ignore passive cursor hover and bare modifier/system events.
            break;

        case NSEventTypeLeftMouseDown:
        case NSEventTypeRightMouseDown:
        case NSEventTypeOtherMouseDown: {
            NSInteger btn = (type == NSEventTypeLeftMouseDown) ? 0 :
                            (type == NSEventTypeRightMouseDown) ? 1 : event.buttonNumber;
            os_unfair_lock_lock(&gProbeLock);
            double nowMedia = CACurrentMediaTime();
            gActiveMouseButtons[@(btn)] = @(nowMedia + 10.0);
            os_unfair_lock_unlock(&gProbeLock);
            reason = @"mouse";
            shouldRecord = YES;
            break;
        }
        case NSEventTypeLeftMouseDragged:
        case NSEventTypeRightMouseDragged:
        case NSEventTypeOtherMouseDragged: {
            NSInteger btn = (type == NSEventTypeLeftMouseDragged) ? 0 :
                            (type == NSEventTypeRightMouseDragged) ? 1 : event.buttonNumber;
            os_unfair_lock_lock(&gProbeLock);
            double nowMedia = CACurrentMediaTime();
            gActiveMouseButtons[@(btn)] = @(nowMedia + 10.0);
            os_unfair_lock_unlock(&gProbeLock);
            reason = @"mouse";
            shouldRecord = YES;
            break;
        }
        case NSEventTypeLeftMouseUp:
        case NSEventTypeRightMouseUp:
        case NSEventTypeOtherMouseUp: {
            NSInteger btn = (type == NSEventTypeLeftMouseUp) ? 0 :
                            (type == NSEventTypeRightMouseUp) ? 1 : event.buttonNumber;
            BOOL hadBtn = NO;
            os_unfair_lock_lock(&gProbeLock);
            if (gActiveMouseButtons[@(btn)] != nil) {
                [gActiveMouseButtons removeObjectForKey:@(btn)];
                hadBtn = YES;
            }
            os_unfair_lock_unlock(&gProbeLock);
            if (hadBtn) {
                reason = @"mouse";
                shouldRecord = YES;
            } else {
                discretePulse = @"mouse";
            }
            break;
        }

        case NSEventTypeKeyDown: {
            NSUInteger kc = event.keyCode;
            os_unfair_lock_lock(&gProbeLock);
            double nowMedia = CACurrentMediaTime();
            gActivePressedKeys[@(kc)] = @(nowMedia + 1.5);
            os_unfair_lock_unlock(&gProbeLock);
            reason = @"keyboard";
            shouldRecord = YES;
            break;
        }
        case NSEventTypeKeyUp: {
            NSUInteger kc = event.keyCode;
            BOOL hadKey = NO;
            os_unfair_lock_lock(&gProbeLock);
            if (gActivePressedKeys[@(kc)] != nil) {
                [gActivePressedKeys removeObjectForKey:@(kc)];
                hadKey = YES;
            }
            os_unfair_lock_unlock(&gProbeLock);
            if (hadKey) {
                reason = @"keyboard";
                shouldRecord = YES;
            } else {
                discretePulse = @"keyboard";
            }
            break;
        }

        case NSEventTypeScrollWheel: {
            NSEventPhase ph = event.phase;
            NSEventPhase mph = event.momentumPhase;
            NSValue *winKey = [NSValue valueWithPointer:(__bridge const void *)event.window];
            BOOL isPhaseActive = (ph == NSEventPhaseMayBegin || ph == NSEventPhaseBegan || ph == NSEventPhaseChanged ||
                                  mph == NSEventPhaseBegan || mph == NSEventPhaseChanged);
            BOOL isPhaseEnded = ((ph == NSEventPhaseEnded || ph == NSEventPhaseCancelled || ph == NSEventPhaseNone) &&
                                 (mph == NSEventPhaseEnded || mph == NSEventPhaseCancelled || mph == NSEventPhaseNone) &&
                                 (ph != NSEventPhaseNone || mph != NSEventPhaseNone));
            os_unfair_lock_lock(&gProbeLock);
            double nowMedia = CACurrentMediaTime();
            if (isPhaseActive) {
                gActivePhaseScrolls[winKey] = @(nowMedia + 0.50);
            } else if (isPhaseEnded) {
                [gActivePhaseScrolls removeObjectForKey:winKey];
            } else {
                // Discrete scroll wheel tick without trackpad phase.
                [gDiscreteScrollExpiries addObject:@(nowMedia + 0.16)];
            }
            os_unfair_lock_unlock(&gProbeLock);
            reason = @"scroll";
            shouldRecord = YES;
            break;
        }

        case NSEventTypeMagnify:
        case NSEventTypeRotate:
        case NSEventTypeSwipe:
        case NSEventTypeSmartMagnify:
        case NSEventTypeBeginGesture:
        case NSEventTypeEndGesture: {
            NSEventPhase ph = event.phase;
            os_unfair_lock_lock(&gProbeLock);
            double nowMedia = CACurrentMediaTime();
            if (type == NSEventTypeBeginGesture ||
                ph == NSEventPhaseMayBegin || ph == NSEventPhaseBegan || ph == NSEventPhaseChanged) {
                gActiveTrackpadGestures[@((NSInteger)type)] = @(nowMedia + 1.5);
                reason = @"gesture";
                shouldRecord = YES;
            } else if (type == NSEventTypeEndGesture ||
                       ph == NSEventPhaseEnded || ph == NSEventPhaseCancelled) {
                [gActiveTrackpadGestures removeObjectForKey:@((NSInteger)type)];
                [gActiveTrackpadGestures removeObjectForKey:@((NSInteger)NSEventTypeBeginGesture)];
                reason = @"gesture";
                shouldRecord = YES;
            } else {
                discretePulse = @"gesture";
            }
            os_unfair_lock_unlock(&gProbeLock);
            break;
        }

        default:
            break;
    }

    if (gOrigSendEvent) {
        ((void (*)(id, SEL, NSEvent *))gOrigSendEvent)(self, _cmd, event);
    }

    if (shouldRecord) {
        ProbeScanResult scan = scanActiveWindowsMainThread();
        recordActivityEvent(reason, scan, YES, NO);
    } else if (discretePulse) {
        recordDiscretePulse(discretePulse);
    }
}

static void hooked_gestureSetState(id self, SEL _cmd, NSGestureRecognizerState state) {
    NSGestureRecognizer *gr = (NSGestureRecognizer *)self;
    NSGestureRecognizerState prevState = gr.state;
    BOOL validTarget = (gr != nil && gr.enabled && gr.view.window != nil);

    if (gOrigGestureSetState) {
        ((void (*)(id, SEL, NSGestureRecognizerState))gOrigGestureSetState)(self, _cmd, state);
    }

    NSGestureRecognizerState finalState = gr.state;
    BOOL isContinuousNow = validTarget && (finalState == NSGestureRecognizerStateBegan || finalState == NSGestureRecognizerStateChanged);
    BOOL isDiscreteRecognized = validTarget &&
                                (prevState == NSGestureRecognizerStatePossible) &&
                                (finalState == NSGestureRecognizerStateEnded);

    if (isContinuousNow) {
        os_unfair_lock_lock(&gProbeLock);
        double nowMedia = CACurrentMediaTime();
        [gActiveGestures addObject:gr];
        gGestureLastSeenMedia[[NSValue valueWithPointer:(__bridge const void *)gr]] = @(nowMedia);
        os_unfair_lock_unlock(&gProbeLock);
        ProbeScanResult scan = scanActiveWindowsMainThread();
        recordActivityEvent(@"gesture", scan, YES, NO);
    } else if (isDiscreteRecognized) {
        recordDiscretePulse(@"gesture");
    } else {
        BOOL wasTracked = NO;
        os_unfair_lock_lock(&gProbeLock);
        if ([gActiveGestures containsObject:gr]) {
            [gActiveGestures removeObject:gr];
            [gGestureLastSeenMedia removeObjectForKey:[NSValue valueWithPointer:(__bridge const void *)gr]];
            wasTracked = YES;
        }
        os_unfair_lock_unlock(&gProbeLock);
        if (wasTracked) {
            ProbeScanResult scan = scanActiveWindowsMainThread();
            recordActivityEvent(@"gesture", scan, YES, NO);
        }
    }
}

static void hooked_nsAnimationStart(id self, SEL _cmd) {
    NSAnimation *anim = (NSAnimation *)self;
    if (anim) {
        double dur = (double)anim.duration;
        if (isinf(dur) || dur <= 0.0 || dur >= 1e6) {
            dur = 0.35;
        }
        os_unfair_lock_lock(&gProbeLock);
        double nowMedia = CACurrentMediaTime();
        [gActiveNSAnimations addObject:anim];
        gNSAnimationExpiries[[NSValue valueWithPointer:(__bridge const void *)anim]] = @(nowMedia + dur + 0.08);
        os_unfair_lock_unlock(&gProbeLock);

        ProbeScanResult scan = scanActiveWindowsMainThread();
        recordActivityEvent(@"appkit_anim", scan, YES, NO);
    }
    if (gOrigNSAnimStart) {
        ((void (*)(id, SEL))gOrigNSAnimStart)(self, _cmd);
    }
}

static void hooked_nsAnimationStop(id self, SEL _cmd) {
    if (gOrigNSAnimStop) {
        ((void (*)(id, SEL))gOrigNSAnimStop)(self, _cmd);
    }
    NSAnimation *anim = (NSAnimation *)self;
    if (!anim) return;
    BOOL wasTracked = NO;
    os_unfair_lock_lock(&gProbeLock);
    NSValue *ptr = [NSValue valueWithPointer:(__bridge const void *)anim];
    if ([gActiveNSAnimations containsObject:anim] || gNSAnimationExpiries[ptr] != nil) {
        [gActiveNSAnimations removeObject:anim];
        [gNSAnimationExpiries removeObjectForKey:ptr];
        wasTracked = YES;
    }
    os_unfair_lock_unlock(&gProbeLock);
    if (wasTracked) {
        ProbeScanResult scan = scanActiveWindowsMainThread();
        recordActivityEvent(@"appkit_anim", scan, YES, NO);
    }
}

static void hooked_windowSetFrameDisplayAnimate(id self, SEL _cmd, NSRect frameRect, BOOL displayFlag, BOOL animateFlag) {
    NSWindow *win = (NSWindow *)self;
    if (animateFlag && win && !isIgnoredWindow(win)) {
        double dur = (double)[win animationResizeTime:frameRect];
        if (dur <= 0.0 || isinf(dur) || dur >= 1e6) dur = 0.25;
        os_unfair_lock_lock(&gProbeLock);
        double nowMedia = CACurrentMediaTime();
        gTrackedWindowAnims[[NSValue valueWithPointer:(__bridge const void *)win]] = @(nowMedia + dur + 0.08);
        os_unfair_lock_unlock(&gProbeLock);

        ProbeScanResult scan = scanActiveWindowsMainThread();
        recordActivityEvent(@"window", scan, YES, NO);
    }
    if (gOrigWindowSetFrameDisplayAnimate) {
        ((void (*)(id, SEL, NSRect, BOOL, BOOL))gOrigWindowSetFrameDisplayAnimate)(self, _cmd, frameRect, displayFlag, animateFlag);
    }
}

static void trackWindowTransient(NSWindow *win, double durSec) {
    if (!win) return;
    os_unfair_lock_lock(&gProbeLock);
    double nowMedia = CACurrentMediaTime();
    gTrackedWindowAnims[[NSValue valueWithPointer:(__bridge const void *)win]] = @(nowMedia + durSec);
    os_unfair_lock_unlock(&gProbeLock);
    ProbeScanResult scan = scanActiveWindowsMainThread();
    recordActivityEvent(@"window", scan, YES, NO);
}

static void hooked_windowBeginSheet(id self, SEL _cmd, NSWindow *sheetWindow, void (^handler)(NSModalResponse)) {
    trackWindowTransient((NSWindow *)self, 0.35);
    if (gOrigWindowBeginSheet) {
        ((void (*)(id, SEL, NSWindow *, void (^)(NSModalResponse)))gOrigWindowBeginSheet)(self, _cmd, sheetWindow, handler);
    }
}

static void hooked_windowEndSheet(id self, SEL _cmd, NSWindow *sheetWindow) {
    trackWindowTransient((NSWindow *)self, 0.35);
    if (gOrigWindowEndSheet) {
        ((void (*)(id, SEL, NSWindow *))gOrigWindowEndSheet)(self, _cmd, sheetWindow);
    }
}

static void hooked_windowEndSheetReturnCode(id self, SEL _cmd, NSWindow *sheetWindow, NSModalResponse returnCode) {
    trackWindowTransient((NSWindow *)self, 0.35);
    if (gOrigWindowEndSheetReturnCode) {
        ((void (*)(id, SEL, NSWindow *, NSModalResponse))gOrigWindowEndSheetReturnCode)(self, _cmd, sheetWindow, returnCode);
    }
}

static void trackPopoverTransitionIfAnimated(NSPopover *popover) {
    if (!popover || !popover.animates) return;
    os_unfair_lock_lock(&gProbeLock);
    double nowMedia = CACurrentMediaTime();
    [gTransientWindowExpiries addObject:@(nowMedia + 0.25)];
    os_unfair_lock_unlock(&gProbeLock);
    ProbeScanResult scan = scanActiveWindowsMainThread();
    recordActivityEvent(@"window", scan, YES, NO);
}

static void hooked_popoverShow(id self, SEL _cmd, NSRect positioningRect, NSView *positioningView, NSRectEdge preferredEdge) {
    trackPopoverTransitionIfAnimated((NSPopover *)self);
    if (gOrigPopoverShow) {
        ((void (*)(id, SEL, NSRect, NSView *, NSRectEdge))gOrigPopoverShow)(self, _cmd, positioningRect, positioningView, preferredEdge);
    }
    attachToAllVisibleWindows();
}

static void hooked_popoverPerformClose(id self, SEL _cmd, id sender) {
    trackPopoverTransitionIfAnimated((NSPopover *)self);
    if (gOrigPopoverPerformClose) {
        ((void (*)(id, SEL, id))gOrigPopoverPerformClose)(self, _cmd, sender);
    }
}

static void hooked_popoverClose(id self, SEL _cmd) {
    trackPopoverTransitionIfAnimated((NSPopover *)self);
    if (gOrigPopoverClose) {
        ((void (*)(id, SEL))gOrigPopoverClose)(self, _cmd);
    }
}

static NSString *caTrackedKey(CALayer *layer, NSString *key) {
    return [NSString stringWithFormat:@"%p:%@", (__bridge const void *)layer, key ?: @"_anon_"];
}

static void hooked_layerAddAnimation(id self, SEL _cmd, CAAnimation *anim, NSString *key) {
    if (gOrigLayerAddAnim) {
        ((void (*)(id, SEL, CAAnimation *, NSString *))gOrigLayerAddAnim)(self, _cmd, anim, key);
    }

    CALayer *layer = (CALayer *)self;
    NSString *tKey = caTrackedKey(layer, key);

    if (!anim || !isFiniteCAAnimation(anim) || !isLayerEffectivelyVisible(layer)) {
        os_unfair_lock_lock(&gProbeLock);
        [gTrackedCAAnims removeObjectForKey:tKey];
        [gExpiredCAKeys removeObject:tKey];
        if (key) {
            [gPendingCADelayedTokens removeObjectForKey:tKey];
        }
        os_unfair_lock_unlock(&gProbeLock);
        return;
    }

    double dur = expectedCAAnimationDuration(anim);
    if (dur <= 0.0) {
        return;
    }

    double nowMedia = CACurrentMediaTime();
    double beginOffset = 0.0;
    if (anim.beginTime > 0.0) {
        double converted = safeLayerConvertTimeToRoot(layer, anim.beginTime, anim.beginTime);
        if (converted > nowMedia + 0.04) {
            beginOffset = converted - nowMedia;
        }
    }

    if (beginOffset > 0.0) {
        __weak CALayer *weakLayer = layer;
        NSString *keyCopy = [key copy];
        os_unfair_lock_lock(&gProbeLock);
        NSUInteger token = gNextCADelayToken++;
        gPendingCADelayedTokens[tKey] = @(token);
        [gTrackedCAAnims removeObjectForKey:tKey];
        [gExpiredCAKeys removeObject:tKey];
        os_unfair_lock_unlock(&gProbeLock);

        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(beginOffset * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
            CALayer *strongLayer = weakLayer;
            if (!strongLayer || !isLayerEffectivelyVisible(strongLayer)) return;

            os_unfair_lock_lock(&gProbeLock);
            NSNumber *curTok = gPendingCADelayedTokens[tKey];
            BOOL tokenValid = (curTok != nil && curTok.unsignedIntegerValue == token);
            if (!tokenValid) {
                os_unfair_lock_unlock(&gProbeLock);
                return;
            }
            [gPendingCADelayedTokens removeObjectForKey:tKey];

            CAAnimation *live = keyCopy ? [strongLayer animationForKey:keyCopy] : anim;
            if (!live || !isFiniteCAAnimation(live)) {
                os_unfair_lock_unlock(&gProbeLock);
                return;
            }
            double fireMedia = CACurrentMediaTime();
            double liveDur = expectedCAAnimationDuration(live);
            if (liveDur <= 0.0) {
                os_unfair_lock_unlock(&gProbeLock);
                return;
            }
            [gExpiredCAKeys removeObject:tKey];
            gTrackedCAAnims[tKey] = @(fireMedia + liveDur + 0.06);
            os_unfair_lock_unlock(&gProbeLock);

            ProbeScanResult scan = scanActiveWindowsMainThread();
            recordActivityEvent(@"ca_anim", scan, YES, NO);
        });
        return;
    }

    os_unfair_lock_lock(&gProbeLock);
    [gPendingCADelayedTokens removeObjectForKey:tKey];
    [gExpiredCAKeys removeObject:tKey];
    gTrackedCAAnims[tKey] = @(nowMedia + dur + 0.06);
    os_unfair_lock_unlock(&gProbeLock);

    ProbeScanResult scan = scanActiveWindowsMainThread();
    recordActivityEvent(@"ca_anim", scan, YES, NO);
}

static void hooked_layerRemoveAnimationForKey(id self, SEL _cmd, NSString *key) {
    if (gOrigLayerRemoveAnimForKey) {
        ((void (*)(id, SEL, NSString *))gOrigLayerRemoveAnimForKey)(self, _cmd, key);
    }
    if (!key) return;
    NSString *tKey = caTrackedKey((CALayer *)self, key);
    os_unfair_lock_lock(&gProbeLock);
    [gPendingCADelayedTokens removeObjectForKey:tKey];
    [gTrackedCAAnims removeObjectForKey:tKey];
    [gExpiredCAKeys removeObject:tKey];
    os_unfair_lock_unlock(&gProbeLock);
}

static void removeLayerKeysWithPrefixLocked(NSMutableDictionary<NSString *, id> *dict, NSString *prefix) {
    if (dict.count == 0) return;
    NSMutableArray<NSString *> *drop = nil;
    for (NSString *k in dict) {
        if ([k hasPrefix:prefix]) {
            if (!drop) drop = [NSMutableArray array];
            [drop addObject:k];
        }
    }
    if (drop) [dict removeObjectsForKeys:drop];
}

static void hooked_layerRemoveAllAnimations(id self, SEL _cmd) {
    if (gOrigLayerRemoveAllAnims) {
        ((void (*)(id, SEL))gOrigLayerRemoveAllAnims)(self, _cmd);
    }
    NSString *prefix = [NSString stringWithFormat:@"%p:", (__bridge const void *)self];
    os_unfair_lock_lock(&gProbeLock);
    removeLayerKeysWithPrefixLocked((NSMutableDictionary *)gPendingCADelayedTokens, prefix);
    removeLayerKeysWithPrefixLocked((NSMutableDictionary *)gTrackedCAAnims, prefix);
    NSMutableArray<NSString *> *dropExp = nil;
    for (NSString *k in gExpiredCAKeys) {
        if ([k hasPrefix:prefix]) {
            if (!dropExp) dropExp = [NSMutableArray array];
            [dropExp addObject:k];
        }
    }
    for (NSString *k in dropExp) {
        [gExpiredCAKeys removeObject:k];
    }
    os_unfair_lock_unlock(&gProbeLock);
}

@interface AutoRefineMacCAActionProxy : NSObject <CAAction>
@property (nonatomic, strong) id wrappedAction;
- (instancetype)initWithWrappedAction:(id)action;
@end

@implementation AutoRefineMacCAActionProxy
- (instancetype)initWithWrappedAction:(id)action {
    self = [super init];
    if (self) {
        _wrappedAction = action;
    }
    return self;
}

- (void)runActionForKey:(NSString *)event object:(id)anObject arguments:(NSDictionary *)dict {
    double txDur = [CATransaction disableActions] ? 0.0 : [CATransaction animationDuration];
    double customDur = 0.0;
    if ([_wrappedAction respondsToSelector:@selector(duration)]) {
        double d = [_wrappedAction duration];
        if (!isinf(d) && d > 0.0 && d < 1e6) {
            customDur = d;
        }
    }
    double dur = MAX(txDur, customDur);
    if (dur > 0.0 && (![anObject isKindOfClass:[CALayer class]] || isLayerEffectivelyVisible((CALayer *)anObject))) {
        os_unfair_lock_lock(&gProbeLock);
        double nowMedia = CACurrentMediaTime();
        [gTrackedCAActions addObject:@(nowMedia + dur + 0.08)];
        os_unfair_lock_unlock(&gProbeLock);

        ProbeScanResult scan = scanActiveWindowsMainThread();
        recordActivityEvent(@"ca_action", scan, YES, NO);
    }
    [(id<CAAction>)_wrappedAction runActionForKey:event object:anObject arguments:dict];
}
@end

static id<CAAction> hooked_layerActionForKey(id self, SEL _cmd, NSString *event) {
    id<CAAction> act = nil;
    if (gOrigLayerActionForKey) {
        act = ((id<CAAction> (*)(id, SEL, NSString *))gOrigLayerActionForKey)(self, _cmd, event);
    }
    id actObj = (id)act;
    if (!actObj || actObj == [NSNull null] || [actObj isKindOfClass:[CAAnimation class]] || [actObj isKindOfClass:[AutoRefineMacCAActionProxy class]]) {
        return act;
    }
    if (![actObj respondsToSelector:@selector(runActionForKey:object:arguments:)]) {
        return act;
    }
    const char *img = class_getImageName(object_getClass(actObj));
    if (img) {
        if (strstr(img, "/System/Library/") || strstr(img, "/usr/lib/") ||
            strstr(img, "/AppKit") || strstr(img, "/QuartzCore") || strstr(img, "/SwiftUI")) {
            return act;
        }
    }
    if (!isLayerEffectivelyVisible((CALayer *)self)) {
        return act;
    }
    return [[AutoRefineMacCAActionProxy alloc] initWithWrappedAction:actObj];
}

static id hooked_metalNextDrawable(id self, SEL _cmd) {
    id drawable = nil;
    if (gOrigMetalNextDrawable) {
        drawable = ((id (*)(id, SEL))gOrigMetalNextDrawable)(self, _cmd);
    }
    if (drawable && [self isKindOfClass:[CALayer class]] && isLayerEffectivelyVisible((CALayer *)self)) {
        ProbeScanResult scan = {0, 0, 0, YES};
        recordActivityEvent(@"metal_draw", scan, YES, NO);
    }
    return drawable;
}

static void swizzleMethod(Class cls, SEL sel, IMP newImp, IMP *outOrig) {
    if (!cls || !sel || !newImp) return;
    Method m = class_getInstanceMethod(cls, sel);
    if (!m) return;
    *outOrig = method_getImplementation(m);
    method_setImplementation(m, newImp);
}

__attribute__((constructor))
static void autoRefineMacContinuityProbeInit(void) {
    const char *logPathCStr = getenv("AUTO_REFINE_PROBE_LOG");
    if (!logPathCStr || logPathCStr[0] == '\0') {
        return;
    }

    const char *idleGapCStr = getenv("AUTO_REFINE_PROBE_IDLE_GAP_MS");
    if (idleGapCStr && idleGapCStr[0] != '\0') {
        double ms = atof(idleGapCStr);
        if (ms >= 30.0 && ms <= 2000.0) {
            gIdleGapSec = ms / 1000.0;
        }
    }
    const char *verboseCStr = getenv("AUTO_REFINE_PROBE_VERBOSE_TICKS");
    if (verboseCStr && strcmp(verboseCStr, "1") == 0) {
        gVerboseTicks = YES;
    }

    FILE *fp = fopen(logPathCStr, "a");
    if (!fp) return;

    os_unfair_lock_lock(&gProbeLock);
    gLogFile = fp;
    gActiveMouseButtons = [NSMutableDictionary dictionary];
    gActivePressedKeys = [NSMutableDictionary dictionary];
    gActiveTrackpadGestures = [NSMutableDictionary dictionary];
    gActivePhaseScrolls = [NSMutableDictionary dictionary];
    gDiscreteScrollExpiries = [NSMutableArray array];
    gActiveGestures = [NSHashTable weakObjectsHashTable];
    gGestureLastSeenMedia = [NSMutableDictionary dictionary];
    gActiveLiveScrollViews = [NSHashTable weakObjectsHashTable];
    gActiveLiveResizeWindows = [NSHashTable weakObjectsHashTable];
    gActiveNSAnimations = [NSHashTable weakObjectsHashTable];
    gNSAnimationExpiries = [NSMutableDictionary dictionary];
    gTrackedCAAnims = [NSMutableDictionary dictionary];
    gExpiredCAKeys = [NSMutableSet set];
    gPendingCADelayedTokens = [NSMutableDictionary dictionary];
    gTrackedCAActions = [NSMutableArray array];
    gTrackedWindowAnims = [NSMutableDictionary dictionary];
    gTransientWindowExpiries = [NSMutableArray array];
    gWindowReasons = [NSMutableSet set];
    gWindowDisplayLinks = [NSMapTable weakToStrongObjectsMapTable];
    gDisplayTargets = [NSMutableArray array];

    double initWall = [[NSDate date] timeIntervalSince1970];
    double initMedia = monotonicMediaNowLocked();
    NSString *initJson = [NSString stringWithFormat:
        @"{\"type\":\"probe_init\",\"platform\":\"macos\",\"wall_time\":%.6f,\"media_time\":%.6f,\"idle_gap_sec\":%.4f}",
        initWall, initMedia, gIdleGapSec];
    writeJSONLineLocked(initJson);
    os_unfair_lock_unlock(&gProbeLock);

    swizzleMethod([NSApplication class], @selector(sendEvent:), (IMP)hooked_sendEvent, &gOrigSendEvent);
    swizzleMethod([NSGestureRecognizer class], @selector(setState:), (IMP)hooked_gestureSetState, &gOrigGestureSetState);
    swizzleMethod([NSAnimation class], @selector(startAnimation), (IMP)hooked_nsAnimationStart, &gOrigNSAnimStart);
    swizzleMethod([NSAnimation class], @selector(stopAnimation), (IMP)hooked_nsAnimationStop, &gOrigNSAnimStop);

    swizzleMethod([NSWindow class], @selector(setFrame:display:animate:), (IMP)hooked_windowSetFrameDisplayAnimate, &gOrigWindowSetFrameDisplayAnimate);
    swizzleMethod([NSWindow class], @selector(beginSheet:completionHandler:), (IMP)hooked_windowBeginSheet, &gOrigWindowBeginSheet);
    swizzleMethod([NSWindow class], @selector(endSheet:), (IMP)hooked_windowEndSheet, &gOrigWindowEndSheet);
    swizzleMethod([NSWindow class], @selector(endSheet:returnCode:), (IMP)hooked_windowEndSheetReturnCode, &gOrigWindowEndSheetReturnCode);

    swizzleMethod([NSPopover class], @selector(showRelativeToRect:ofView:preferredEdge:), (IMP)hooked_popoverShow, &gOrigPopoverShow);
    swizzleMethod([NSPopover class], @selector(performClose:), (IMP)hooked_popoverPerformClose, &gOrigPopoverPerformClose);
    swizzleMethod([NSPopover class], @selector(close), (IMP)hooked_popoverClose, &gOrigPopoverClose);

    swizzleMethod([CALayer class], @selector(addAnimation:forKey:), (IMP)hooked_layerAddAnimation, &gOrigLayerAddAnim);
    swizzleMethod([CALayer class], @selector(removeAnimationForKey:), (IMP)hooked_layerRemoveAnimationForKey, &gOrigLayerRemoveAnimForKey);
    swizzleMethod([CALayer class], @selector(removeAllAnimations), (IMP)hooked_layerRemoveAllAnimations, &gOrigLayerRemoveAllAnims);
    swizzleMethod([CALayer class], @selector(actionForKey:), (IMP)hooked_layerActionForKey, &gOrigLayerActionForKey);

    Class metalLayerCls = NSClassFromString(@"CAMetalLayer");
    if (metalLayerCls) {
        swizzleMethod(metalLayerCls, @selector(nextDrawable), (IMP)hooked_metalNextDrawable, &gOrigMetalNextDrawable);
    }

    NSNotificationCenter *nc = [NSNotificationCenter defaultCenter];

    [nc addObserverForName:NSApplicationDidBecomeActiveNotification object:nil queue:[NSOperationQueue mainQueue] usingBlock:^(__unused NSNotification *note) {
        attachToAllVisibleWindows();
    }];
    [nc addObserverForName:NSApplicationDidResignActiveNotification object:nil queue:[NSOperationQueue mainQueue] usingBlock:^(__unused NSNotification *note) {
        os_unfair_lock_lock(&gProbeLock);
        [gActiveMouseButtons removeAllObjects];
        [gActivePressedKeys removeAllObjects];
        [gActiveTrackpadGestures removeAllObjects];
        os_unfair_lock_unlock(&gProbeLock);
    }];
    [nc addObserverForName:NSMenuDidEndTrackingNotification object:nil queue:[NSOperationQueue mainQueue] usingBlock:^(__unused NSNotification *note) {
        os_unfair_lock_lock(&gProbeLock);
        [gActiveMouseButtons removeAllObjects];
        os_unfair_lock_unlock(&gProbeLock);
    }];

    for (NSNotificationName winAttachName in @[NSWindowDidBecomeMainNotification, NSWindowDidBecomeKeyNotification, NSWindowDidExposeNotification]) {
        [nc addObserverForName:winAttachName object:nil queue:[NSOperationQueue mainQueue] usingBlock:^(NSNotification *note) {
            if ([note.object isKindOfClass:[NSWindow class]]) {
                attachDisplayLinkToWindow((NSWindow *)note.object);
            }
        }];
    }
    [nc addObserverForName:NSWindowWillCloseNotification object:nil queue:[NSOperationQueue mainQueue] usingBlock:^(NSNotification *note) {
        if ([note.object isKindOfClass:[NSWindow class]]) {
            detachDisplayLinkFromWindow((NSWindow *)note.object);
        }
    }];

    [nc addObserverForName:NSScrollViewWillStartLiveScrollNotification object:nil queue:[NSOperationQueue mainQueue] usingBlock:^(NSNotification *note) {
        if ([note.object isKindOfClass:[NSScrollView class]]) {
            os_unfair_lock_lock(&gProbeLock);
            [gActiveLiveScrollViews addObject:(NSScrollView *)note.object];
            os_unfair_lock_unlock(&gProbeLock);
            recordActivityEvent(@"scroll", scanActiveWindowsMainThread(), YES, NO);
        }
    }];
    [nc addObserverForName:NSScrollViewDidLiveScrollNotification object:nil queue:[NSOperationQueue mainQueue] usingBlock:^(NSNotification *note) {
        if ([note.object isKindOfClass:[NSScrollView class]]) {
            recordActivityEvent(@"scroll", scanActiveWindowsMainThread(), YES, NO);
        }
    }];
    [nc addObserverForName:NSScrollViewDidEndLiveScrollNotification object:nil queue:[NSOperationQueue mainQueue] usingBlock:^(NSNotification *note) {
        if ([note.object isKindOfClass:[NSScrollView class]]) {
            os_unfair_lock_lock(&gProbeLock);
            [gActiveLiveScrollViews removeObject:(NSScrollView *)note.object];
            os_unfair_lock_unlock(&gProbeLock);
            recordActivityEvent(@"scroll", scanActiveWindowsMainThread(), YES, NO);
        }
    }];
    [nc addObserverForName:NSScrollViewWillStartLiveMagnifyNotification object:nil queue:[NSOperationQueue mainQueue] usingBlock:^(NSNotification *note) {
        if ([note.object isKindOfClass:[NSScrollView class]]) {
            os_unfair_lock_lock(&gProbeLock);
            [gActiveLiveScrollViews addObject:(NSScrollView *)note.object];
            os_unfair_lock_unlock(&gProbeLock);
            recordActivityEvent(@"scroll", scanActiveWindowsMainThread(), YES, NO);
        }
    }];
    [nc addObserverForName:NSScrollViewDidEndLiveMagnifyNotification object:nil queue:[NSOperationQueue mainQueue] usingBlock:^(NSNotification *note) {
        if ([note.object isKindOfClass:[NSScrollView class]]) {
            os_unfair_lock_lock(&gProbeLock);
            [gActiveLiveScrollViews removeObject:(NSScrollView *)note.object];
            os_unfair_lock_unlock(&gProbeLock);
            recordActivityEvent(@"scroll", scanActiveWindowsMainThread(), YES, NO);
        }
    }];

    [nc addObserverForName:NSWindowWillStartLiveResizeNotification object:nil queue:[NSOperationQueue mainQueue] usingBlock:^(NSNotification *note) {
        if ([note.object isKindOfClass:[NSWindow class]]) {
            os_unfair_lock_lock(&gProbeLock);
            [gActiveLiveResizeWindows addObject:(NSWindow *)note.object];
            os_unfair_lock_unlock(&gProbeLock);
            recordActivityEvent(@"window", scanActiveWindowsMainThread(), YES, NO);
        }
    }];
    [nc addObserverForName:NSWindowDidEndLiveResizeNotification object:nil queue:[NSOperationQueue mainQueue] usingBlock:^(NSNotification *note) {
        if ([note.object isKindOfClass:[NSWindow class]]) {
            os_unfair_lock_lock(&gProbeLock);
            [gActiveLiveResizeWindows removeObject:(NSWindow *)note.object];
            os_unfair_lock_unlock(&gProbeLock);
            recordActivityEvent(@"window", scanActiveWindowsMainThread(), YES, NO);
        }
    }];

    for (NSNotificationName winEventName in @[
        NSWindowWillBeginSheetNotification,
        NSWindowDidEndSheetNotification,
        NSWindowWillEnterFullScreenNotification,
        NSWindowDidEnterFullScreenNotification,
        NSWindowWillExitFullScreenNotification,
        NSWindowDidExitFullScreenNotification,
    ]) {
        [nc addObserverForName:winEventName object:nil queue:[NSOperationQueue mainQueue] usingBlock:^(NSNotification *note) {
            if ([note.object isKindOfClass:[NSWindow class]]) {
                BOOL isFullScreenWill = [note.name isEqualToString:NSWindowWillEnterFullScreenNotification] ||
                                        [note.name isEqualToString:NSWindowWillExitFullScreenNotification];
                double hold = isFullScreenWill ? 0.65 : 0.25;
                trackWindowTransient((NSWindow *)note.object, hold);
            }
        }];
    }

    [nc addObserverForName:NSSplitViewDidResizeSubviewsNotification object:nil queue:[NSOperationQueue mainQueue] usingBlock:^(__unused NSNotification *note) {
        os_unfair_lock_lock(&gProbeLock);
        BOOL hasUserOrAnimActivity = (gWindowOpen || gActiveMouseButtons.count > 0 || gActivePressedKeys.count > 0 ||
                                      gActiveGestures.count > 0 || gActiveNSAnimations.count > 0 ||
                                      gTrackedCAAnims.count > 0 || gTrackedWindowAnims.count > 0);
        os_unfair_lock_unlock(&gProbeLock);
        if (hasUserOrAnimActivity) {
            recordActivityEvent(@"window", scanActiveWindowsMainThread(), YES, NO);
        }
    }];

    dispatch_async(dispatch_get_main_queue(), ^{
        attachToAllVisibleWindows();
    });
}
