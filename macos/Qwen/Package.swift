// swift-tools-version:5.9
// Qwen.app (Q-APP1 to Q-APP6, Q-LOC1, Q-LOC2; phase Q7). Built with `./build.sh` (xcodebuild), which wraps the
// executable in an app bundle and signs it; `swift test` (or `./build.sh --test`) runs QwenKit's tests.
// Swift 5 language mode: the tools version keeps it, so newer compilers don't apply Swift 6's checks here.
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
        .testTarget(name: "QwenKitTests", dependencies: ["QwenKit"], resources: [.copy("Fixtures")]),
    ]
)
