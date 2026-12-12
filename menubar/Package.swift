// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "MikaMenu",
    platforms: [.macOS("14.2")],
    targets: [
        .target(name: "MikaMenuCore"),
        .executableTarget(name: "MikaMenu", dependencies: ["MikaMenuCore"]),
        .testTarget(name: "MikaMenuCoreTests", dependencies: ["MikaMenuCore"]),
    ]
)
