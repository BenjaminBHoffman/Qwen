// swift-tools-version:5.9
// Qwen.app: the corner panel, the orb, and the Plugins, Devices, and Personas tabs. Built with ./build.sh, which
// uses `swift build` (Apple's command line tools are enough), wraps the executable in an app bundle, and signs it.
// QwenKit holds what tests can check without the Mac's devices; `swift test` runs them (that part needs Xcode).
import PackageDescription

let package = Package(
    name: "Qwen",
    platforms: [.macOS(.v14)],
    products: [
        .executable(name: "Qwen", targets: ["Qwen"]),
        .library(name: "QwenKit", targets: ["QwenKit"]),
    ],
    targets: [
        .target(name: "QwenKit"),
        .executableTarget(name: "Qwen", dependencies: ["QwenKit"]),
        .testTarget(name: "QwenKitTests", dependencies: ["QwenKit"]),
    ]
)
