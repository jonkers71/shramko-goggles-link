import AppKit

let identifier = "org.shramko.goggleslink.prototype"
let workspace = NSWorkspace.shared
print("Launch Services preferred: \(workspace.urlForApplication(withBundleIdentifier: identifier)?.path ?? "none")")
for url in workspace.urlsForApplications(withBundleIdentifier: identifier) {
    print("Registered: \(url.path)")
}
for app in NSRunningApplication.runningApplications(withBundleIdentifier: identifier) {
    print("Running PID \(app.processIdentifier): \(app.bundleURL?.path ?? "unknown")")
}
