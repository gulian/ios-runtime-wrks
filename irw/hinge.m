// hinge: fold, unfold and rotate a foldable iPhone in the Simulator, from the command line.
//
// Run it INSIDE the simulator (`xcrun simctl spawn <udid> hinge`). It reads one command per line on stdin and
// answers OK or ERROR:
//   angle <degrees>              0 closed, ~130 half open, 180 flat
//   sweep <from> <to> <ms>       a continuous movement, like a hand would do: iOS follows it better than a jump
//   orientation <1|2|3|4>        portrait, upside down, landscape left, landscape right
// The posture only holds while the process is alive.
//
// simctl has no hinge command. This registers a virtual HID service, like Xcode's Device Hub does, and sends the
// vendor-defined event (page 0xff61, usage 0x5b) that the fold motion controller listens to.
// Private Simulator APIs: a new Xcode may break it.
//
// Derived from serve-sim (https://github.com/EvanBacon/serve-sim), packages/serve-sim/Sources/SimDuoHID/main.m,
// Copyright the serve-sim authors, licensed under the Apache License, Version 2.0. Changes: reduced to the
// hinge and orientation controls, line-based command reader, sweep command.
//
// Build:
//   xcrun --sdk iphonesimulator clang -arch arm64 -mios-simulator-version-min=15.0 -fobjc-arc \
//     -framework Foundation -Wl,-adhoc_codesign -o hinge hinge.m
#import <Foundation/Foundation.h>
#import <dlfcn.h>
#import <mach/mach_time.h>
#import <objc/message.h>
#import <objc/runtime.h>
#import <math.h>
#import <unistd.h>

@interface Delegate : NSObject
@property NSDictionary *properties;
@end
@implementation Delegate
- (id)propertyForKey:(NSString *)key forService:(id)service { return self.properties[key]; }
- (BOOL)setProperty:(id)value forKey:(NSString *)key forService:(id)service { return YES; }
- (id)copyEventMatching:(id)matching forService:(id)service { return nil; }
- (BOOL)setOutputEvent:(id)event forService:(id)service { return YES; }
- (void)notification:(uint32_t)type withProperty:(id)property forService:(id)service {}
@end

// The serialized dictionary Device Hub sends (HID property format: a 4-byte header per value).
static void header(NSMutableData *d, uint32_t n, uint8_t type) {
    uint8_t o[] = {n & 255, (n >> 8) & 255, (n >> 16) & 255, type};
    [d appendBytes:o length:4];
}
static void string(NSMutableData *d, const char *t, BOOL isKey, BOOL last) {
    size_t n = strlen(t) + (isKey ? 1 : 0);
    header(d, (uint32_t)n, (isKey ? 8 : 9) | (last ? 0x80 : 0));
    [d appendBytes:t length:n];
    while (d.length % 4) { uint8_t z = 0; [d appendBytes:&z length:1]; }
}
static NSMutableData *begin(const char *source, const char *type) {
    NSMutableData *d = [NSMutableData data];
    header(d, 0xd3, 0);
    header(d, 4, 0x81);
    string(d, "provider", YES, NO); string(d, "com.apple.Virtualization.VirtualMachines", NO, NO);
    string(d, "source", YES, NO); string(d, source, NO, NO);
    string(d, "type", YES, NO); string(d, type, NO, NO);
    string(d, "value", YES, NO);
    return d;
}
static NSData *hinge(double degrees) {
    NSMutableData *d = begin("hinge-slider-control", "range");
    header(d, 0x3f, 0x84);
    [d appendBytes:&degrees length:sizeof(degrees)];
    return d;
}
static NSData *orientation(unsigned o) {
    const char *v = o == 1 ? "portrait" : o == 2 ? "pud" : o == 3 ? "landscape-left" : o == 4 ? "landscape-right" : NULL;
    if (!v) return nil;
    NSMutableData *d = begin("orientation-picker-control", "enum");
    string(d, v, NO, YES);
    return d;
}

static id service(uint32_t page, uint32_t usage) {
    Class c = NSClassFromString(@"HIDVirtualEventService");
    if (!c) return nil;
    id s = [[c alloc] init];
    Delegate *dl = [Delegate new];
    dl.properties = @{
        @"PrimaryUsagePage": @(page), @"PrimaryUsage": @(usage),
        @"DeviceUsagePairs": @[@{@"DeviceUsagePage": @(page), @"DeviceUsage": @(usage)}],
        @"Transport": @"CoreDevice", @"Product": @"irw hinge", @"Built-In": @NO,
        @"VendorID": @0, @"ProductID": @0, @"VersionNumber": @0, @"ReportInterval": @8000,
    };
    objc_setAssociatedObject(s, @selector(properties), dl, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    ((void (*)(id, SEL, id))objc_msgSend)(s, sel_registerName("setDelegate:"), dl);
    ((void (*)(id, SEL, id))objc_msgSend)(s, sel_registerName("setDispatchQueue:"), dispatch_queue_create("irw.hinge", DISPATCH_QUEUE_SERIAL));
    ((void (*)(id, SEL))objc_msgSend)(s, sel_registerName("activate"));
    return ((uint64_t (*)(id, SEL))objc_msgSend)(s, sel_registerName("serviceID")) ? s : nil;
}

typedef CFTypeRef (*EventFactory)(CFAllocatorRef, uint64_t, uint32_t, uint32_t, uint32_t, const void *, CFIndex, uint32_t);
static BOOL post(id s, EventFactory f, NSData *d) {
    if (!d) return NO;
    CFTypeRef e = f(NULL, mach_absolute_time(), 0xff61, 0x5b, 0, d.bytes, d.length, 0);
    if (!e) return NO;
    BOOL ok = ((BOOL (*)(id, SEL, id))objc_msgSend)(s, sel_registerName("dispatchEvent:"), (__bridge id)e);
    CFRelease(e);
    return ok;
}

int main(void) {
    @autoreleasepool {
        dlopen("/System/Library/PrivateFrameworks/HID.framework/HID", RTLD_NOW);
        void *io = dlopen("/System/Library/Frameworks/IOKit.framework/IOKit", RTLD_NOW);
        EventFactory f = (EventFactory)dlsym(io, "IOHIDEventCreateVendorDefinedEvent");
        id s = service(0xff61, 0x5b);
        if (!f || !s) { fprintf(stderr, "the hinge HID service is not available on this simulator\n"); return 1; }
        usleep(300000);   // give backboardd time to notice the new service
        char *line = NULL; size_t cap = 0;
        while (getline(&line, &cap, stdin) > 0) {
            @autoreleasepool {
                double a, b, ms; unsigned o; BOOL ok = NO;
                if (sscanf(line, "angle %lf", &a) == 1 && a >= 0 && a <= 180) {
                    ok = post(s, f, hinge(a));
                } else if (sscanf(line, "sweep %lf %lf %lf", &a, &b, &ms) == 3 && a >= 0 && a <= 180 && b >= 0 && b <= 180 && ms >= 0 && ms <= 3000) {
                    int n = MAX(1, (int)ceil(ms / 16.667));
                    ok = YES;
                    for (int i = 1; i <= n && ok; i++) {
                        double p = (double)i / n, e = 1 - pow(1 - p, 3);
                        ok = post(s, f, hinge(a + (b - a) * e));
                        if (i < n) usleep((useconds_t)(ms * 1000 / n));
                    }
                } else if (sscanf(line, "orientation %u", &o) == 1) {
                    ok = post(s, f, orientation(o));
                }
                printf("%s\n", ok ? "OK" : "ERROR"); fflush(stdout);
            }
        }
        free(line);
        ((void (*)(id, SEL))objc_msgSend)(s, sel_registerName("cancel"));
    }
    return 0;
}
