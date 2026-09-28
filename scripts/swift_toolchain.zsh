# Shared SwiftPM / swiftc compatibility flags.
# The app loads raw asset-catalog files, so SwiftPM keeps its native resource
# layout and stays unsandboxed. swiftc passes swift_frontend_version directly;
# SwiftPM wraps the same frontend pin inside swift_compat. Callers still append
# `--sdk "$SDKROOT"` when that variable is set.
swift_interface_compiler_version=6.3.2
swift_frontend_version=(-Xfrontend -interface-compiler-version -Xfrontend "$swift_interface_compiler_version")
swift_compat=(--build-system native --disable-sandbox -Xswiftc -Xfrontend -Xswiftc -interface-compiler-version -Xswiftc -Xfrontend -Xswiftc "$swift_interface_compiler_version")
