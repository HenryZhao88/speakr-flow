// swift-tools-version: 5.10
import PackageDescription

let package = Package(
    name: "SpeakrWhisper",
    platforms: [.macOS(.v14)],
    dependencies: [
        .package(url: "https://github.com/argmaxinc/argmax-oss-swift.git", exact: "1.1.1"),
        .package(url: "https://github.com/vapor/vapor.git", from: "4.115.1"),
    ],
    targets: [
        .executableTarget(name: "SpeakrWhisper", dependencies: [
            .product(name: "WhisperKit", package: "argmax-oss-swift"),
            .product(name: "Vapor", package: "vapor"),
        ]),
    ]
)
