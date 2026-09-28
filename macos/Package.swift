// swift-tools-version: 6.3
import PackageDescription

let package = Package(
    name: "Tidemark",
    defaultLocalization: "zh-Hans",
    platforms: [.macOS(.v26)],
    products: [
        .executable(name: "TidemarkApp", targets: ["TidemarkApp"])
    ],
    targets: [
        .executableTarget(
            name: "TidemarkApp",
            // Build input for Tidemark.icns only; scripts/build_app.zsh reads it in place.
            exclude: ["Resources/Images/AppIconSource.png"],
            resources: [.process("Resources")]
        )
    ],
    swiftLanguageModes: [.v6]
)
