// swift-tools-version: 6.0
import Foundation
import PackageDescription

let infoPlist = URL(fileURLWithPath: #filePath)
    .deletingLastPathComponent()
    .appendingPathComponent("Info.plist").path

let package = Package(
    name: "MikaRecorder",
    platforms: [.macOS("14.2")],
    products: [.executable(name: "mika-recorder", targets: ["MikaRecorder"])],
    dependencies: [.package(path: "../mic-policy")],
    targets: [
        .target(name: "RecorderSupport"),
        .executableTarget(
            name: "MikaRecorder",
            dependencies: [
                "RecorderSupport",
                .product(name: "MikaMicPolicy", package: "mic-policy"),
            ],
            linkerSettings: [
                .unsafeFlags([
                    "-Xlinker", "-sectcreate", "-Xlinker", "__TEXT",
                    "-Xlinker", "__info_plist", "-Xlinker", infoPlist,
                ]),
            ]
        ),
        .testTarget(name: "MikaRecorderTests", dependencies: ["MikaRecorder"]),
    ]
)
