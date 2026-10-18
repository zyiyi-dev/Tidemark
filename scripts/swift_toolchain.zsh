# Shared SwiftPM compatibility flags.
# The app loads raw asset-catalog files, so SwiftPM keeps its native resource
# layout and stays unsandboxed. Callers still append `--sdk "$SDKROOT"` when
# that variable is set.
swift_interface_compiler_version=6.3.2
swift_compat=(--build-system native --disable-sandbox -Xswiftc -Xfrontend -Xswiftc -interface-compiler-version -Xswiftc -Xfrontend -Xswiftc "$swift_interface_compiler_version")
