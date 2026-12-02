// swift-tools-version:6.0
import PackageDescription

let package = Package(
    name: "SharedWindowsAgent",
    platforms: [.macOS(.v14)],
    targets: [.executableTarget(name: "SharedWindowsAgent")],
    // capture/encode callbacks are thread-hopping C APIs; strict Swift 6 concurrency adds noise, not safety, here
    swiftLanguageModes: [.v5]
)
