// swift-tools-version: 5.10
import PackageDescription

let package = Package(
    name: "MikaMicPolicy",
    platforms: [.macOS(.v13), .iOS(.v17)],
    products: [.library(name: "MikaMicPolicy", targets: ["MikaMicPolicy"])],
    targets: [
        .target(name: "MikaMicPolicy"),
        .testTarget(name: "MikaMicPolicyTests", dependencies: ["MikaMicPolicy"]),
    ]
)
