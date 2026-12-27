// Core Animation and Metal activity tracked separately in each probe.
// The platform supplies visibility, window scanning, and activity reporting.
static BOOL isLayerEffectivelyVisible(CALayer *layer);
static inline ProbeScanResult scanActiveLayersMainThread(void);
static void recordActivityEvent(NSString *primaryReason, ProbeScanResult scan, BOOL countTick, BOOL presentationChanged);

static NSMutableDictionary<NSString *, NSNumber *> *gTrackedCAAnims = nil;
static NSMutableSet<NSString *> *gExpiredCAKeys = nil;
static NSMutableDictionary<NSString *, NSNumber *> *gPendingCADelayedTokens = nil;
static NSUInteger gNextCADelayToken = 1;
static NSMutableArray<NSNumber *> *gTrackedCAActions = nil;

static IMP gOrigLayerAddAnim = NULL;
static IMP gOrigLayerRemoveAnimForKey = NULL;
static IMP gOrigLayerRemoveAllAnims = NULL;
static IMP gOrigLayerActionForKey = NULL;
static IMP gOrigMetalNextDrawable = NULL;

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

            ProbeScanResult scan = scanActiveLayersMainThread();
            recordActivityEvent(@"ca_anim", scan, YES, NO);
        });
        return;
    }

    os_unfair_lock_lock(&gProbeLock);
    [gPendingCADelayedTokens removeObjectForKey:tKey];
    [gExpiredCAKeys removeObject:tKey];
    gTrackedCAAnims[tKey] = @(nowMedia + dur + 0.06);
    os_unfair_lock_unlock(&gProbeLock);

    ProbeScanResult scan = scanActiveLayersMainThread();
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

static void recordCustomAction(id action, id anObject) {
    double txDur = [CATransaction disableActions] ? 0.0 : [CATransaction animationDuration];
    double customDur = 0.0;
    if ([action respondsToSelector:@selector(duration)]) {
        double d = [action duration];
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

        ProbeScanResult scan = scanActiveLayersMainThread();
        recordActivityEvent(@"ca_action", scan, YES, NO);
    }
}

static BOOL shouldWrapLayerAction(id actObj, Class proxyClass, const char *framework, CALayer *layer) {
    if (!actObj || actObj == [NSNull null] || [actObj isKindOfClass:[CAAnimation class]] || [actObj isKindOfClass:proxyClass]) {
        return NO;
    }
    if (![actObj respondsToSelector:@selector(runActionForKey:object:arguments:)]) {
        return NO;
    }
    const char *img = class_getImageName(object_getClass(actObj));
    if (img) {
        if (strstr(img, "/System/Library/") || strstr(img, "/usr/lib/") ||
            strstr(img, framework) || strstr(img, "/QuartzCore") || strstr(img, "/SwiftUI")) {
            return NO;
        }
    }
    if (!isLayerEffectivelyVisible(layer)) {
        return NO;
    }
    return YES;
}
