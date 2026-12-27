// Shared Core Animation timing, presentation hashing and layer traversal.
#import <TargetConditionals.h>

typedef struct {
    NSInteger caAnims;
    NSInteger scrolls;
    uint64_t hash;
    BOOL hasVisibleContent;
} ProbeScanResult;

static BOOL isIgnoredIndicatorSubtree(CALayer *layer);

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

#if TARGET_OS_IOS
    id delegate = layer.delegate;
    if (delegate && [delegate isKindOfClass:[UIScrollView class]]) {
        UIScrollView *sv = (UIScrollView *)delegate;
        if (sv.tracking || sv.dragging || sv.decelerating) {
            (*scrollCountOut)++;
        }
    }
#endif

    if (layer.mask) {
        inspectLayerSubtree(layer.mask, depth + 1, nowMedia, pendingCAKeys, expiredCAKeys, caAnimCountOut, scrollCountOut, hashOut, visited);
    }

    NSArray<CALayer *> *subs = [layer.sublayers copy];
    for (CALayer *sub in subs) {
        inspectLayerSubtree(sub, depth + 1, nowMedia, pendingCAKeys, expiredCAKeys, caAnimCountOut, scrollCountOut, hashOut, visited);
    }
}
