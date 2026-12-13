// swift-tools-version: 5.9
import PackageDescription

let package = Package(
    name: "MikaContext",
    platforms: [.macOS(.v14)],
    targets: [
        .target(name: "MikaContextCore"),
        .testTarget(name: "MikaContextCoreTests", dependencies: ["MikaContextCore"]),
    ]
)
#if os(macOS)
package.products.append(.executable(name: "mika-context", targets: ["MikaContext"]))
package.targets.append(.executableTarget(name: "MikaContext", dependencies: ["MikaContextCore"]))
#endif
