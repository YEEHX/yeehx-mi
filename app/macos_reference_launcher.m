#import <AppKit/AppKit.h>
#include <Python.h>
#include <errno.h>
#include <unistd.h>

// Keep this Mach-O as the app process so LaunchServices and NSBundle retain the
// app's identity. Link the existing interpreter; do not exec Python.app.
int main(int argc, char **argv) {
    char *pythonPath = NULL;
    BOOL referenceMode = NO;
    // This pool must end BEFORE Python creates any PyObjC objects. Draining it
    // after Py_BytesMain finalizes Python invokes dealloc callbacks too late.
    @autoreleasepool {
        NSBundle *bundle = NSBundle.mainBundle;
        NSString *root = [bundle objectForInfoDictionaryKey:@"YEEHXProjectRoot"];
        NSString *mode = [bundle objectForInfoDictionaryKey:@"YEEHXLaunchMode"] ?: @"reference";
        NSString *python = [root stringByAppendingPathComponent:@"app/.venv/bin/python"];
        referenceMode = [mode isEqualToString:@"reference"];
        BOOL validMode = referenceMode || [mode isEqualToString:@"library"];
        BOOL ready = validMode && root.length && [NSFileManager.defaultManager isExecutableFileAtPath:python];
        if (argc == 2 && strcmp(argv[1], "--diagnose") == 0) {
            NSDictionary *state = @{@"project_root": root ?: @"", @"python": python ?: @"",
                                    @"ready": @(ready), @"mode": mode,
                                    @"tool": referenceMode ? @"ai-reference" : @"library"};
            NSData *data = [NSJSONSerialization dataWithJSONObject:state options:0 error:nil];
            fwrite(data.bytes, 1, data.length, stdout); fputc('\n', stdout);
            return ready ? 0 : 1;
        }
        if (ready && chdir(root.fileSystemRepresentation) == 0) {
            setenv("YEEHX_APP_BUNDLE", bundle.bundlePath.fileSystemRepresentation, 1);
            pythonPath = strdup(python.fileSystemRepresentation);
        }
        if (!pythonPath) {
            [NSApplication sharedApplication];
            [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
            [NSApp activateIgnoringOtherApps:YES];
            NSAlert *alert = [NSAlert new];
            NSString *name = [bundle objectForInfoDictionaryKey:@"CFBundleDisplayName"] ?: @"觅影";
            alert.messageText = [@"暂时无法打开 " stringByAppendingString:name];
            alert.informativeText = @"请确认觅影项目和本地运行环境仍在原位置。如果移动了项目目录，请重新生成这个 APP。";
            [alert addButtonWithTitle:@"知道了"];
            [alert runModal];
            return 1;
        }
    }
    char *args[] = {pythonPath, "-m", "app.desktop", "--tool", "ai-reference", NULL};
    int result = Py_BytesMain(referenceMode ? 5 : 3, args);
    free(pythonPath);
    return result;
}
