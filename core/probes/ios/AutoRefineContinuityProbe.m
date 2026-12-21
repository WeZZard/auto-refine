/*
 * AutoRefineContinuityProbe.m
 *
 * Lightweight iOS runtime probe injected via DYLD_INSERT_LIBRARIES.
 * Tracks active user interaction and animation reference counts using a single
 * monotonic clock (CACurrentMediaTime) and writes JSONL interval events
 * (probe_init, window_start, signal_change, window_end) to AUTO_REFINE_PROBE_LOG.
 */

#import <CoreGraphics/CoreGraphics.h>
#import <Foundation/Foundation.h>
#import <QuartzCore/QuartzCore.h>
#import <UIKit/UIKit.h>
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
static NSUInteger gWindowTickCount = 0;
static NSInteger gWindowMaxTouches = 0;
static NSInteger gWindowMaxGestures = 0;
static NSInteger gWindowMaxScrolls = 0;
static NSMutableSet<NSString *> *gWindowReasons = nil;

static NSHashTable<UITouch *> *gActiveTouches = nil;
static NSMutableDictionary<NSValue *, NSNumber *> *gTouchLastSeenMedia = nil;
static NSHashTable<UIEvent *> *gActivePointerEvents = nil;
static NSHashTable<UIGestureRecognizer *> *gActiveGestures = nil;
static NSMutableDictionary<NSValue *, NSNumber *> *gGestureLastSeenMedia = nil;
static NSMutableDictionary<NSValue *, NSNumber *> *gTrackedUIViewAnims = nil;
static NSMutableArray<NSNumber *> *gNilUIViewAnimExpiries = nil;
static NSMutableDictionary<NSString *, NSNumber *> *gTrackedCAAnims = nil;
static NSMutableSet<NSString *> *gExpiredCAKeys = nil;
static NSMutableDictionary<NSString *, NSNumber *> *gPendingCADelayedTokens = nil;
static NSUInteger gNextCADelayToken = 1;
static NSMutableArray<NSNumber *> *gTrackedCAActions = nil;

static NSUInteger gPrevCatTouch = 0;
static NSUInteger gPrevCatGesture = 0;
static NSUInteger gPrevCatUIView = 0;
static NSUInteger gPrevCatCA = 0;
static NSUInteger gPrevCatCAAction = 0;
static NSUInteger gPrevCatScroll = 0;

static NSMutableSet *gAttachedScenes = nil;
static NSMutableArray *gUpdateLinks = nil;
static dispatch_source_t gIdlePollTimer = nil;
static uint64_t gLastPresentationHash = 0;
static BOOL gHasLastPresentationHash = NO;

static IMP gOrigSendEvent = NULL;
static IMP gOrigGestureSetState = NULL;
static IMP gOrigAnimDidStart = NULL;
static IMP gOrigAnimDidStop = NULL;
static IMP gOrigLayerAddAnim = NULL;
static IMP gOrigLayerRemoveAnimForKey = NULL;
static IMP gOrigLayerRemoveAllAnims = NULL;
static IMP gOrigLayerActionForKey = NULL;
static IMP gOrigMetalNextDrawable = NULL;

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
    gPrevCatTouch = 0;
    gPrevCatGesture = 0;
    gPrevCatUIView = 0;
    gPrevCatCA = 0;
    gPrevCatCAAction = 0;
    gPrevCatScroll = 0;
}

static void emitSignalTransitionsLocked(
    NSUInteger windowID,
    double mediaTime,
    NSUInteger curTouch,
    NSUInteger curGesture,
    NSUInteger curUIView,
    NSUInteger curCA,
    NSUInteger curCAAction,
    NSUInteger curScroll
) {
    if (curTouch != gPrevCatTouch) {
        emitSignalChangeLocked(windowID, mediaTime, @"touch", curTouch);
        gPrevCatTouch = curTouch;
    }
    if (curGesture != gPrevCatGesture) {
        emitSignalChangeLocked(windowID, mediaTime, @"gesture", curGesture);
        gPrevCatGesture = curGesture;
    }
    if (curUIView != gPrevCatUIView) {
        emitSignalChangeLocked(windowID, mediaTime, @"uiview_anim", curUIView);
        gPrevCatUIView = curUIView;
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

static NSInteger pruneStaleTouchesLocked(double nowMedia) {
    NSMutableArray<UITouch *> *staleTouches = nil;
    for (UITouch *touch in gActiveTouches) {
        NSValue *ptr = [NSValue valueWithPointer:(__bridge const void *)touch];
        NSNumber *seen = gTouchLastSeenMedia[ptr];
        BOOL timedOut = (seen != nil) && ((nowMedia - seen.doubleValue) > 10.0);
        if (touch.phase == UITouchPhaseEnded ||
            touch.phase == UITouchPhaseCancelled ||
            touch.window == nil ||
            timedOut) {
            if (!staleTouches) staleTouches = [NSMutableArray array];
            [staleTouches addObject:touch];
        }
    }
    for (UITouch *touch in staleTouches) {
        [gActiveTouches removeObject:touch];
        [gTouchLastSeenMedia removeObjectForKey:[NSValue valueWithPointer:(__bridge const void *)touch]];
    }

    NSMutableArray<UIEvent *> *stalePtrEvents = nil;
    for (UIEvent *ev in gActivePointerEvents) {
        // Auto-expire pointer events without window or after 3s safety window.
        if (!ev) continue;
        if (ev.timestamp > 0 && (nowMedia - ev.timestamp) > 3.0) {
            if (!stalePtrEvents) stalePtrEvents = [NSMutableArray array];
            [stalePtrEvents addObject:ev];
        }
    }
    for (UIEvent *ev in stalePtrEvents) {
        [gActivePointerEvents removeObject:ev];
    }

    return (NSInteger)(gActiveTouches.count + gActivePointerEvents.count);
}

static NSInteger pruneStaleGesturesLocked(double nowMedia) {
    NSMutableArray<UIGestureRecognizer *> *stale = nil;
    for (UIGestureRecognizer *gr in gActiveGestures) {
        UIGestureRecognizerState st = gr.state;
        NSValue *ptr = [NSValue valueWithPointer:(__bridge const void *)gr];
        NSNumber *seen = gGestureLastSeenMedia[ptr];
        BOOL timedOut = (seen != nil) && ((nowMedia - seen.doubleValue) > 15.0);
        BOOL stillContinuous = (st == UIGestureRecognizerStateBegan || st == UIGestureRecognizerStateChanged);
        if (!stillContinuous || !gr.enabled || gr.view.window == nil || timedOut) {
            if (!stale) stale = [NSMutableArray array];
            [stale addObject:gr];
        }
    }
    for (UIGestureRecognizer *gr in stale) {
        [gActiveGestures removeObject:gr];
        [gGestureLastSeenMedia removeObjectForKey:[NSValue valueWithPointer:(__bridge const void *)gr]];
    }
    return (NSInteger)gActiveGestures.count;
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

static BOOL matchesIgnoredIndicatorPattern(NSString *value) {
    if (!value || value.length == 0) return NO;
    return [value containsString:@"TextInsertionIndicator"] ||
           [value containsString:@"InsertionIndicator"] ||
           [value containsString:@"TextCursorView"] ||
           [value containsString:@"CursorView"] ||
           [value containsString:@"TextSelectionView"] ||
           [value containsString:@"UITextRangeView"] ||
           [value containsString:@"_UITextCursor"] ||
           [value rangeOfString:@"caret" options:NSCaseInsensitiveSearch].location != NSNotFound;
}

static BOOL isIgnoredIndicatorSubtree(CALayer *layer) {
    if (!layer) return NO;
    id delegate = layer.delegate;
    if (delegate) {
        if ([delegate isKindOfClass:[UIActivityIndicatorView class]]) {
            return YES;
        }
        NSString *delCls = NSStringFromClass([delegate class]);
        if (matchesIgnoredIndicatorPattern(delCls)) {
            return YES;
        }
    }
    NSString *layerCls = NSStringFromClass([layer class]);
    if (matchesIgnoredIndicatorPattern(layerCls)) {
        return YES;
    }
    if (layer.name && ([layer.name containsString:@"InsertionIndicator"] ||
                       [layer.name rangeOfString:@"caret" options:NSCaseInsensitiveSearch].location != NSNotFound)) {
        return YES;
    }
    return NO;
}

static BOOL isLayerEffectivelyVisible(CALayer *layer) {
    CALayer *cur = layer;
    while (cur) {
        if (cur.hidden || cur.opacity <= 0.01f) {
            return NO;
        }
        if (isIgnoredIndicatorSubtree(cur)) {
            return NO;
        }
        if ([cur.delegate isKindOfClass:[UIWindow class]]) {
            UIWindow *win = (UIWindow *)cur.delegate;
            return !win.hidden && win.alpha > 0.01 && win.windowScene != nil &&
                   (win.windowScene.activationState == UISceneActivationStateForegroundActive ||
                    win.windowScene.activationState == UISceneActivationStateForegroundInactive);
        }
        cur = cur.superlayer;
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

    id delegate = layer.delegate;
    if (delegate && [delegate isKindOfClass:[UIScrollView class]]) {
        UIScrollView *sv = (UIScrollView *)delegate;
        if (sv.tracking || sv.dragging || sv.decelerating) {
            (*scrollCountOut)++;
        }
    }

    if (layer.mask) {
        inspectLayerSubtree(layer.mask, depth + 1, nowMedia, pendingCAKeys, expiredCAKeys, caAnimCountOut, scrollCountOut, hashOut, visited);
    }

    NSArray<CALayer *> *subs = [layer.sublayers copy];
    for (CALayer *sub in subs) {
        inspectLayerSubtree(sub, depth + 1, nowMedia, pendingCAKeys, expiredCAKeys, caAnimCountOut, scrollCountOut, hashOut, visited);
    }
}

static ProbeScanResult scanActiveSceneActivityMainThread(void) {
    ProbeScanResult result = {0, 0, 14695981039346656037ULL, NO};
    os_unfair_lock_lock(&gProbeLock);
    double nowMedia = CACurrentMediaTime();
    pruneTrackedCAAnimsLocked(nowMedia);
    NSSet<NSString *> *pendingCAKeys = [NSSet setWithArray:gPendingCADelayedTokens.allKeys];
    NSSet<NSString *> *expiredCAKeys = [gExpiredCAKeys copy];
    os_unfair_lock_unlock(&gProbeLock);

    NSMutableSet<NSValue *> *visited = [NSMutableSet set];
    for (UIScene *scene in [UIApplication sharedApplication].connectedScenes) {
        if (![scene isKindOfClass:[UIWindowScene class]]) continue;
        UIWindowScene *ws = (UIWindowScene *)scene;
        if (ws.activationState != UISceneActivationStateForegroundActive &&
            ws.activationState != UISceneActivationStateForegroundInactive) {
            continue;
        }
        for (UIWindow *win in ws.windows) {
            if (win.hidden || win.alpha <= 0.01) continue;
            result.hasVisibleContent = YES;
            inspectLayerSubtree(win.layer, 0, nowMedia, pendingCAKeys, expiredCAKeys, &result.caAnims, &result.scrolls, &result.hash, visited);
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
            ProbeScanResult scan = scanActiveSceneActivityMainThread();
            os_unfair_lock_lock(&gProbeLock);
            double nowMedia = monotonicMediaNowLocked();

            NSInteger touches = pruneStaleTouchesLocked(nowMedia);
            NSInteger gestures = pruneStaleGesturesLocked(nowMedia);
            pruneExpiredEntriesLocked(gTrackedUIViewAnims, gNilUIViewAnimExpiries, nowMedia);
            pruneTrackedCAAnimsLocked(nowMedia);
            pruneExpiredEntriesLocked(nil, gTrackedCAActions, nowMedia);

            NSInteger uiAnims = (NSInteger)(gTrackedUIViewAnims.count + gNilUIViewAnimExpiries.count);
            NSInteger caTracked = (NSInteger)gTrackedCAAnims.count;
            NSInteger caActions = (NSInteger)gTrackedCAActions.count;
            NSInteger activeSignals = touches + gestures + uiAnims + caTracked + caActions + scan.caAnims + scan.scrolls;

            if (activeSignals > 0) {
                gLastActiveMedia = nowMedia;
                gFirstIdlePollMedia = 0.0;
                if (scan.caAnims > 0) [gWindowReasons addObject:@"ca_anim"];
                if (scan.scrolls > 0) [gWindowReasons addObject:@"scroll"];
                if (touches > gWindowMaxTouches) gWindowMaxTouches = touches;
                if (gestures > gWindowMaxGestures) gWindowMaxGestures = gestures;
                if (scan.scrolls > gWindowMaxScrolls) gWindowMaxScrolls = scan.scrolls;
                if (gWindowOpen) {
                    emitSignalTransitionsLocked(
                        gWindowID,
                        nowMedia,
                        (NSUInteger)touches,
                        (NSUInteger)gestures,
                        (NSUInteger)uiAnims,
                        (NSUInteger)(caTracked + scan.caAnims),
                        (NSUInteger)caActions,
                        (NSUInteger)scan.scrolls
                    );
                }
                os_unfair_lock_unlock(&gProbeLock);
                return;
            }

            if (gWindowOpen) {
                emitSignalTransitionsLocked(gWindowID, nowMedia, 0, 0, 0, 0, 0, 0);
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
                         "\"max_touches\":%ld,\"max_gestures\":%ld,\"max_scrolls\":%ld}",
                        (unsigned long)gWindowID, gWindowStartMedia, endMedia,
                        nowMedia, duration, (unsigned long)gWindowTickCount,
                        reasonsJson, (long)gWindowMaxTouches, (long)gWindowMaxGestures, (long)gWindowMaxScrolls];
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

    NSInteger touches = pruneStaleTouchesLocked(nowMedia);
    NSInteger gestures = pruneStaleGesturesLocked(nowMedia);
    pruneExpiredEntriesLocked(gTrackedUIViewAnims, gNilUIViewAnimExpiries, nowMedia);
    pruneTrackedCAAnimsLocked(nowMedia);
    pruneExpiredEntriesLocked(nil, gTrackedCAActions, nowMedia);

    NSInteger uiAnims = (NSInteger)(gTrackedUIViewAnims.count + gNilUIViewAnimExpiries.count);
    NSInteger caTracked = (NSInteger)gTrackedCAAnims.count;
    NSInteger caActions = (NSInteger)gTrackedCAActions.count;
    NSInteger caTotal = caTracked + scan.caAnims;

    if (!gWindowOpen) {
        gWindowOpen = YES;
        openedNow = YES;
        gWindowID += 1;
        gWindowStartMedia = nowMedia;
        gWindowTickCount = 0;
        gWindowMaxTouches = touches;
        gWindowMaxGestures = gestures;
        gWindowMaxScrolls = scan.scrolls;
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
    if (touches > gWindowMaxTouches) gWindowMaxTouches = touches;
    if (gestures > gWindowMaxGestures) gWindowMaxGestures = gestures;
    if (scan.scrolls > gWindowMaxScrolls) gWindowMaxScrolls = scan.scrolls;

    if (primaryReason) [gWindowReasons addObject:primaryReason];
    if (presentationChanged) [gWindowReasons addObject:@"update"];
    if (touches > 0) [gWindowReasons addObject:@"touch"];
    if (gestures > 0) [gWindowReasons addObject:@"gesture"];
    if (uiAnims > 0) [gWindowReasons addObject:@"uiview_anim"];
    if (caTotal > 0) [gWindowReasons addObject:@"ca_anim"];
    if (caActions > 0) [gWindowReasons addObject:@"ca_action"];
    if (scan.scrolls > 0) [gWindowReasons addObject:@"scroll"];

    emitSignalTransitionsLocked(
        gWindowID,
        nowMedia,
        (NSUInteger)touches,
        (NSUInteger)gestures,
        (NSUInteger)uiAnims,
        (NSUInteger)caTotal,
        (NSUInteger)caActions,
        (NSUInteger)scan.scrolls
    );

    if (gVerboseTicks && countTick) {
        NSString *tickJson = [NSString stringWithFormat:
            @"{\"type\":\"frame_tick\",\"window_id\":%lu,\"media_time\":%.6f,"
             "\"touches\":%ld,\"gestures\":%ld,\"uiview_anims\":%ld,"
             "\"ca_anims\":%ld,\"ca_actions\":%ld,\"scrolls\":%ld}",
            (unsigned long)gWindowID, nowMedia,
            (long)touches, (long)gestures, (long)uiAnims,
            (long)caTotal, (long)caActions, (long)scan.scrolls];
        writeJSONLineLocked(tickJson);
    }
    os_unfair_lock_unlock(&gProbeLock);

    if (openedNow) {
        scheduleIdlePollTimerOnMainThread();
    }
}

static void recordDiscreteGesturePulse(void) {
    BOOL openedNow = NO;
    os_unfair_lock_lock(&gProbeLock);
    double nowMedia = monotonicMediaNowLocked();

    NSInteger touches = pruneStaleTouchesLocked(nowMedia);
    NSInteger gestures = pruneStaleGesturesLocked(nowMedia);
    pruneExpiredEntriesLocked(gTrackedUIViewAnims, gNilUIViewAnimExpiries, nowMedia);
    pruneTrackedCAAnimsLocked(nowMedia);
    pruneExpiredEntriesLocked(nil, gTrackedCAActions, nowMedia);

    NSInteger uiAnims = (NSInteger)(gTrackedUIViewAnims.count + gNilUIViewAnimExpiries.count);
    NSInteger caTracked = (NSInteger)gTrackedCAAnims.count;
    NSInteger caActions = (NSInteger)gTrackedCAActions.count;

    if (!gWindowOpen) {
        gWindowOpen = YES;
        openedNow = YES;
        gWindowID += 1;
        gWindowStartMedia = nowMedia;
        gWindowTickCount = 0;
        gWindowMaxTouches = touches;
        gWindowMaxGestures = 1;
        gWindowMaxScrolls = 0;
        if (!gWindowReasons) gWindowReasons = [NSMutableSet set];
        else [gWindowReasons removeAllObjects];
        resetPrevCategoryCountsLocked();

        NSString *startJson = [NSString stringWithFormat:
            @"{\"type\":\"window_start\",\"window_id\":%lu,\"media_time\":%.6f,\"reason\":\"gesture\"}",
            (unsigned long)gWindowID, nowMedia];
        writeJSONLineLocked(startJson);
    }

    gLastActiveMedia = nowMedia;
    gFirstIdlePollMedia = 0.0;
    gWindowTickCount += 1;
    if (gWindowMaxGestures < 1) gWindowMaxGestures = 1;
    [gWindowReasons addObject:@"gesture"];

    emitSignalTransitionsLocked(
        gWindowID,
        nowMedia,
        (NSUInteger)touches,
        MAX((NSUInteger)1, (NSUInteger)gestures),
        (NSUInteger)uiAnims,
        (NSUInteger)caTracked,
        (NSUInteger)caActions,
        0
    );
    emitSignalTransitionsLocked(
        gWindowID,
        nowMedia,
        (NSUInteger)touches,
        (NSUInteger)gestures,
        (NSUInteger)uiAnims,
        (NSUInteger)caTracked,
        (NSUInteger)caActions,
        0
    );
    os_unfair_lock_unlock(&gProbeLock);

    if (openedNow) {
        scheduleIdlePollTimerOnMainThread();
    }
}

static void attachUpdateLinkToScene(UIScene *scene) {
    if (![scene isKindOfClass:[UIWindowScene class]]) return;
    if (@available(iOS 18.0, *)) {
        Class updateLinkCls = NSClassFromString(@"UIUpdateLink");
        if (!updateLinkCls) return;

        UIWindowScene *ws = (UIWindowScene *)scene;
        if (ws.activationState == UISceneActivationStateUnattached) {
            return;
        }

        os_unfair_lock_lock(&gProbeLock);
        BOOL already = [gAttachedScenes containsObject:scene];
        if (!already) {
            [gAttachedScenes addObject:scene];
        }
        os_unfair_lock_unlock(&gProbeLock);
        if (already) return;

        UIUpdateLink *link = [UIUpdateLink updateLinkForWindowScene:ws];
        if (!link) return;
        [link addActionToPhase:UIUpdateActionPhase.afterCATransactionCommit
                       handler:^(UIUpdateLink *ul, UIUpdateInfo *info) {
            ProbeScanResult scan = scanActiveSceneActivityMainThread();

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
            NSInteger touches = pruneStaleTouchesLocked(nowMedia);
            NSInteger gestures = pruneStaleGesturesLocked(nowMedia);
            pruneExpiredEntriesLocked(gTrackedUIViewAnims, gNilUIViewAnimExpiries, nowMedia);
            pruneTrackedCAAnimsLocked(nowMedia);
            pruneExpiredEntriesLocked(nil, gTrackedCAActions, nowMedia);
            BOOL hasTrackedState = (touches > 0) || (gestures > 0) ||
                                   (gTrackedUIViewAnims.count > 0) || (gNilUIViewAnimExpiries.count > 0) ||
                                   (gTrackedCAAnims.count > 0) || (gTrackedCAActions.count > 0);
            os_unfair_lock_unlock(&gProbeLock);

            BOOL hasExplicitSignal = hasTrackedState || (scan.caAnims > 0) || (scan.scrolls > 0);
            if (!hasExplicitSignal && !presentationChanged) {
                return;
            }

            NSString *reason = @"update";
            if (touches > 0) reason = @"touch";
            else if (gestures > 0) reason = @"gesture";
            else if (scan.scrolls > 0) reason = @"scroll";
            else if (scan.caAnims > 0) reason = @"ca_anim";

            recordActivityEvent(reason, scan, YES, presentationChanged);
        }];
        link.enabled = YES;

        os_unfair_lock_lock(&gProbeLock);
        [gUpdateLinks addObject:link];
        os_unfair_lock_unlock(&gProbeLock);
    }
}

static void attachToAllConnectedScenes(void) {
    for (UIScene *scene in [UIApplication sharedApplication].connectedScenes) {
        attachUpdateLinkToScene(scene);
    }
}

static void hooked_sendEvent(id self, SEL _cmd, UIEvent *event) {
    BOOL touchDownOrMove = NO;
    BOOL touchEndedOrCancel = NO;
    BOOL pointerActive = NO;
    BOOL pointerEnded = NO;
    BOOL keyPressEvent = NO;

    if (event && event.type == UIEventTypeTouches) {
        os_unfair_lock_lock(&gProbeLock);
        double nowMedia = CACurrentMediaTime();
        for (UITouch *touch in event.allTouches) {
            NSValue *ptr = [NSValue valueWithPointer:(__bridge const void *)touch];
            switch (touch.phase) {
                case UITouchPhaseBegan:
                case UITouchPhaseMoved:
                case UITouchPhaseStationary:
                    [gActiveTouches addObject:touch];
                    gTouchLastSeenMedia[ptr] = @(nowMedia);
                    touchDownOrMove = YES;
                    break;
                case UITouchPhaseEnded:
                case UITouchPhaseCancelled:
                    [gActiveTouches removeObject:touch];
                    [gTouchLastSeenMedia removeObjectForKey:ptr];
                    touchEndedOrCancel = YES;
                    break;
                default:
                    [gActiveTouches removeObject:touch];
                    [gTouchLastSeenMedia removeObjectForKey:ptr];
                    break;
            }
        }
        os_unfair_lock_unlock(&gProbeLock);
    } else if (event && (event.type == UIEventTypeScroll || event.type == UIEventTypeTransform)) {
        SEL phaseSel = NSSelectorFromString(@"phase");
        if ([event respondsToSelector:phaseSel]) {
            NSInteger phase = ((NSInteger (*)(id, SEL))objc_msgSend)(event, phaseSel);
            // UIScrollEvent/UITransformEvent phase values: MayBegin(1), Began(2), Changed(3).
            os_unfair_lock_lock(&gProbeLock);
            if (phase == 1 || phase == 2 || phase == 3) {
                [gActivePointerEvents addObject:event];
                pointerActive = YES;
            } else {
                [gActivePointerEvents removeObject:event];
                pointerEnded = YES;
            }
            os_unfair_lock_unlock(&gProbeLock);
        }
    } else if (event && event.type == UIEventTypePresses) {
        keyPressEvent = YES;
    }

    if (gOrigSendEvent) {
        ((void (*)(id, SEL, UIEvent *))gOrigSendEvent)(self, _cmd, event);
    }

    if (touchDownOrMove || touchEndedOrCancel || pointerActive || pointerEnded) {
        ProbeScanResult scan = scanActiveSceneActivityMainThread();
        recordActivityEvent(@"touch", scan, YES, NO);
    } else if (keyPressEvent) {
        ProbeScanResult scan = scanActiveSceneActivityMainThread();
        recordActivityEvent(@"keyboard", scan, YES, NO);
    }
}

static void hooked_gestureSetState(id self, SEL _cmd, UIGestureRecognizerState state) {
    UIGestureRecognizer *gr = (UIGestureRecognizer *)self;
    UIGestureRecognizerState prevState = gr.state;
    BOOL validTarget = (gr != nil && gr.enabled && gr.view.window != nil);

    if (validTarget && (state == UIGestureRecognizerStateBegan || state == UIGestureRecognizerStateChanged)) {
        os_unfair_lock_lock(&gProbeLock);
        double nowMedia = CACurrentMediaTime();
        [gActiveGestures addObject:gr];
        gGestureLastSeenMedia[[NSValue valueWithPointer:(__bridge const void *)gr]] = @(nowMedia);
        os_unfair_lock_unlock(&gProbeLock);

        ProbeScanResult scan = scanActiveSceneActivityMainThread();
        recordActivityEvent(@"gesture", scan, YES, NO);
    }

    if (gOrigGestureSetState) {
        ((void (*)(id, SEL, UIGestureRecognizerState))gOrigGestureSetState)(self, _cmd, state);
    }

    UIGestureRecognizerState finalState = gr.state;
    BOOL isContinuousNow = (finalState == UIGestureRecognizerStateBegan || finalState == UIGestureRecognizerStateChanged);
    BOOL isDiscreteRecognized = validTarget &&
                                (prevState == UIGestureRecognizerStatePossible) &&
                                (finalState == UIGestureRecognizerStateEnded);

    if (isContinuousNow) {
        os_unfair_lock_lock(&gProbeLock);
        double nowMedia = CACurrentMediaTime();
        [gActiveGestures addObject:gr];
        gGestureLastSeenMedia[[NSValue valueWithPointer:(__bridge const void *)gr]] = @(nowMedia);
        os_unfair_lock_unlock(&gProbeLock);
        ProbeScanResult scan = scanActiveSceneActivityMainThread();
        recordActivityEvent(@"gesture", scan, YES, NO);
    } else if (isDiscreteRecognized) {
        recordDiscreteGesturePulse();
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
            ProbeScanResult scan = scanActiveSceneActivityMainThread();
            recordActivityEvent(@"gesture", scan, YES, NO);
        }
    }
}

static void hooked_animationDidStart(id self, SEL _cmd, id anim) {
    BOOL shouldTrack = YES;
    if (anim && [anim isKindOfClass:[CAAnimation class]]) {
        if (!isFiniteCAAnimation((CAAnimation *)anim)) {
            shouldTrack = NO;
        }
    }

    if (shouldTrack) {
        os_unfair_lock_lock(&gProbeLock);
        double nowMedia = CACurrentMediaTime();
        if (anim) {
            double dur = [anim isKindOfClass:[CAAnimation class]] ? expectedCAAnimationDuration((CAAnimation *)anim) : 2.0;
            if (dur <= 0.0) dur = 0.25;
            gTrackedUIViewAnims[[NSValue valueWithPointer:(__bridge const void *)anim]] = @(nowMedia + dur + 0.12);
        } else {
            [gNilUIViewAnimExpiries addObject:@(nowMedia + 1.5)];
        }
        os_unfair_lock_unlock(&gProbeLock);

        ProbeScanResult scan = scanActiveSceneActivityMainThread();
        recordActivityEvent(@"uiview_anim", scan, YES, NO);
    }

    if (gOrigAnimDidStart) {
        ((void (*)(id, SEL, id))gOrigAnimDidStart)(self, _cmd, anim);
    }
}

static void hooked_animationDidStop(id self, SEL _cmd, id anim, BOOL finished) {
    BOOL wasTracked = NO;
    os_unfair_lock_lock(&gProbeLock);
    if (anim) {
        NSValue *key = [NSValue valueWithPointer:(__bridge const void *)anim];
        if (gTrackedUIViewAnims[key] != nil) {
            [gTrackedUIViewAnims removeObjectForKey:key];
            wasTracked = YES;
        }
    } else if (gNilUIViewAnimExpiries.count > 0) {
        [gNilUIViewAnimExpiries removeObjectAtIndex:0];
        wasTracked = YES;
    }
    os_unfair_lock_unlock(&gProbeLock);

    if (wasTracked) {
        ProbeScanResult scan = scanActiveSceneActivityMainThread();
        recordActivityEvent(@"uiview_anim", scan, YES, NO);
    }

    if (gOrigAnimDidStop) {
        ((void (*)(id, SEL, id, BOOL))gOrigAnimDidStop)(self, _cmd, anim, finished);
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

            ProbeScanResult scan = scanActiveSceneActivityMainThread();
            recordActivityEvent(@"ca_anim", scan, YES, NO);
        });
        return;
    }

    os_unfair_lock_lock(&gProbeLock);
    [gPendingCADelayedTokens removeObjectForKey:tKey];
    [gExpiredCAKeys removeObject:tKey];
    gTrackedCAAnims[tKey] = @(nowMedia + dur + 0.06);
    os_unfair_lock_unlock(&gProbeLock);

    ProbeScanResult scan = scanActiveSceneActivityMainThread();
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

@interface AutoRefineCAActionProxy : NSObject <CAAction>
@property (nonatomic, strong) id wrappedAction;
- (instancetype)initWithWrappedAction:(id)action;
@end

@implementation AutoRefineCAActionProxy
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

        ProbeScanResult scan = scanActiveSceneActivityMainThread();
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
    if (!actObj || actObj == [NSNull null] || [actObj isKindOfClass:[CAAnimation class]] || [actObj isKindOfClass:[AutoRefineCAActionProxy class]]) {
        return act;
    }
    if (![actObj respondsToSelector:@selector(runActionForKey:object:arguments:)]) {
        return act;
    }
    const char *img = class_getImageName(object_getClass(actObj));
    if (img) {
        if (strstr(img, "/System/Library/") || strstr(img, "/usr/lib/") ||
            strstr(img, "/UIKitCore") || strstr(img, "/QuartzCore") || strstr(img, "/SwiftUI")) {
            return act;
        }
    }
    if (!isLayerEffectivelyVisible((CALayer *)self)) {
        return act;
    }
    return [[AutoRefineCAActionProxy alloc] initWithWrappedAction:actObj];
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
static void autoRefineContinuityProbeInit(void) {
    const char *logPathCStr = getenv("AUTO_REFINE_PROBE_LOG");
    if (!logPathCStr || logPathCStr[0] == '\0') {
        return;
    }

    NSString *bundleID = [[NSBundle mainBundle] bundleIdentifier];
    if (!bundleID || bundleID.length == 0) {
        return;
    }
    NSString *processName = [[NSProcessInfo processInfo] processName] ?: @"";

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
    gActiveTouches = [NSHashTable weakObjectsHashTable];
    gTouchLastSeenMedia = [NSMutableDictionary dictionary];
    gActivePointerEvents = [NSHashTable weakObjectsHashTable];
    gActiveGestures = [NSHashTable weakObjectsHashTable];
    gGestureLastSeenMedia = [NSMutableDictionary dictionary];
    gTrackedUIViewAnims = [NSMutableDictionary dictionary];
    gNilUIViewAnimExpiries = [NSMutableArray array];
    gTrackedCAAnims = [NSMutableDictionary dictionary];
    gExpiredCAKeys = [NSMutableSet set];
    gPendingCADelayedTokens = [NSMutableDictionary dictionary];
    gTrackedCAActions = [NSMutableArray array];
    gWindowReasons = [NSMutableSet set];
    gAttachedScenes = [NSMutableSet set];
    gUpdateLinks = [NSMutableArray array];

    double initWall = [[NSDate date] timeIntervalSince1970];
    double initMedia = monotonicMediaNowLocked();
    NSDictionary *initPayload = @{
        @"type": @"probe_init",
        @"bundle_id": bundleID,
        @"process": processName,
        @"wall_time": @(initWall),
        @"media_time": @(initMedia),
        @"idle_gap_sec": @(gIdleGapSec),
    };
    NSData *initData = [NSJSONSerialization dataWithJSONObject:initPayload options:0 error:nil];
    NSString *initJson = initData
        ? [[NSString alloc] initWithData:initData encoding:NSUTF8StringEncoding]
        : [NSString stringWithFormat:
            @"{\"type\":\"probe_init\",\"bundle_id\":\"%@\",\"wall_time\":%.6f,\"media_time\":%.6f,\"idle_gap_sec\":%.4f}",
            bundleID, initWall, initMedia, gIdleGapSec];
    writeJSONLineLocked(initJson);
    os_unfair_lock_unlock(&gProbeLock);

    swizzleMethod([UIApplication class], @selector(sendEvent:), (IMP)hooked_sendEvent, &gOrigSendEvent);
    swizzleMethod([UIGestureRecognizer class], @selector(setState:), (IMP)hooked_gestureSetState, &gOrigGestureSetState);

    Class animStateCls = NSClassFromString(@"UIViewAnimationState");
    if (animStateCls) {
        swizzleMethod(animStateCls, @selector(animationDidStart:), (IMP)hooked_animationDidStart, &gOrigAnimDidStart);
        swizzleMethod(animStateCls, @selector(animationDidStop:finished:), (IMP)hooked_animationDidStop, &gOrigAnimDidStop);
    }

    swizzleMethod([CALayer class], @selector(addAnimation:forKey:), (IMP)hooked_layerAddAnimation, &gOrigLayerAddAnim);
    swizzleMethod([CALayer class], @selector(removeAnimationForKey:), (IMP)hooked_layerRemoveAnimationForKey, &gOrigLayerRemoveAnimForKey);
    swizzleMethod([CALayer class], @selector(removeAllAnimations), (IMP)hooked_layerRemoveAllAnimations, &gOrigLayerRemoveAllAnims);
    swizzleMethod([CALayer class], @selector(actionForKey:), (IMP)hooked_layerActionForKey, &gOrigLayerActionForKey);

    Class metalLayerCls = NSClassFromString(@"CAMetalLayer");
    if (metalLayerCls) {
        swizzleMethod(metalLayerCls, @selector(nextDrawable), (IMP)hooked_metalNextDrawable, &gOrigMetalNextDrawable);
    }

    NSNotificationCenter *nc = [NSNotificationCenter defaultCenter];
    [nc addObserverForName:UISceneDidActivateNotification
                    object:nil
                     queue:[NSOperationQueue mainQueue]
                usingBlock:^(NSNotification *note) {
        attachUpdateLinkToScene(note.object);
    }];
    [nc addObserverForName:UIApplicationDidBecomeActiveNotification
                    object:nil
                     queue:[NSOperationQueue mainQueue]
                usingBlock:^(__unused NSNotification *note) {
        attachToAllConnectedScenes();
    }];
    [nc addObserverForName:UIWindowDidBecomeVisibleNotification
                    object:nil
                     queue:[NSOperationQueue mainQueue]
                usingBlock:^(NSNotification *note) {
        if ([note.object isKindOfClass:[UIWindow class]]) {
            UIWindow *win = (UIWindow *)note.object;
            if (win.windowScene) {
                attachUpdateLinkToScene(win.windowScene);
            }
        }
    }];

    [nc addObserverForName:UITextFieldTextDidChangeNotification
                    object:nil
                     queue:[NSOperationQueue mainQueue]
                usingBlock:^(__unused NSNotification *note) {
        ProbeScanResult scan = scanActiveSceneActivityMainThread();
        recordActivityEvent(@"keyboard", scan, YES, NO);
    }];
    [nc addObserverForName:UITextViewTextDidChangeNotification
                    object:nil
                     queue:[NSOperationQueue mainQueue]
                usingBlock:^(__unused NSNotification *note) {
        ProbeScanResult scan = scanActiveSceneActivityMainThread();
        recordActivityEvent(@"keyboard", scan, YES, NO);
    }];

    dispatch_async(dispatch_get_main_queue(), ^{
        attachToAllConnectedScenes();
    });
}
