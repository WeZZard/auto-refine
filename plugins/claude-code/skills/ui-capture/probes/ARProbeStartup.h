// Identify the process that loaded the probe independently of the requested target.
#import <Foundation/Foundation.h>

static NSString *ARProbeStartupJSON(NSString *platform, double mediaTime, double idleGapSec) {
    NSString *bundleID = NSBundle.mainBundle.bundleIdentifier;
    NSString *process = NSProcessInfo.processInfo.processName;
    if (!bundleID.length || !process.length) return nil;

    NSDictionary *event = @{
        @"type": @"probe_init",
        @"platform": platform,
        @"bundle_id": bundleID,
        @"process": process,
        @"wall_time": @(NSDate.date.timeIntervalSince1970),
        @"media_time": @(mediaTime),
        @"idle_gap_sec": @(idleGapSec),
    };
    NSData *data = [NSJSONSerialization dataWithJSONObject:event options:0 error:NULL];
    return data ? [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding] : nil;
}
