import AppKit
import SwiftUI

extension View {
    /// Backdrop of the workbench window, which Settings is drawn inside.
    ///
    /// Bottom to top: a system behind-window blur blended according to `blur`
    /// (0 sharp desktop → 1 full system blur; hidden entirely at 0), then a
    /// solid tint whose opacity follows `solidness` (0 glass → 1 solid).
    /// `darkTone` picks the grey or black solid end in dark appearance; light
    /// is always white. Reduce Transparency drops the backdrop view and makes
    /// the window opaque.  So does full screen, where there is no desktop
    /// behind the window to see through, only black.  There the page takes
    /// the system window colour whatever the dark tone, because AppKit fills
    /// the full-screen toolbar with that colour and nothing public turns it
    /// off; matching it is what joins toolbar and page.  There the page also
    /// gets a pencil dot grid, like a notebook opened flat.
    func windowGlass(solidness: Double, blur: Double, darkTone: WindowDarkTone) -> some View {
        modifier(WindowGlassModifier(solidness: solidness, blur: blur, darkTone: darkTone))
    }
}

private struct WindowGlassModifier: ViewModifier {
    let solidness: Double
    let blur: Double
    let darkTone: WindowDarkTone
    @Environment(\.colorScheme) private var colorScheme
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency
    @State private var fullScreen = false

    func body(content: Content) -> some View {
        let opaque = reduceTransparency || fullScreen
        content
            .environment(\.windowIsFullScreen, fullScreen)
            .containerBackground(.clear, for: .window)
            .background {
                if fullScreen {
                    NotebookDots()
                        .ignoresSafeArea()
                        .allowsHitTesting(false)
                }
            }
            .background {
                (fullScreen ? Theme.fullScreenPageFill : Theme.windowSolidFill(darkTone: darkTone))
                    .opacity(
                        Theme.windowOverlayOpacity(
                            solidness: solidness,
                            isDark: colorScheme == .dark,
                            darkTone: darkTone,
                            reduceTransparency: opaque
                        )
                    )
                    .ignoresSafeArea()
                    .allowsHitTesting(false)
            }
            .background {
                if !opaque {
                    WindowBackdropView(strength: Theme.windowBlurBlendOpacity(blur: blur))
                        .ignoresSafeArea()
                        .allowsHitTesting(false)
                }
            }
            .background(
                HostWindowConfigurator(reduceTransparency: reduceTransparency, darkTone: darkTone) {
                    fullScreen = $0
                }
            )
    }
}

extension EnvironmentValues {
    /// The window is full screen, and its page a solid, dotted notebook.
    @Entry var windowIsFullScreen = false
}

/// A notebook's dot grid in pencil, each dot a touch off the grid as if
/// placed by hand.  With `spreads`, it spreads out from the middle like ink
/// into paper when it appears: as full screen opens, or the Settings card.
struct NotebookDots: View {
    var spreads = true
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var spread: CGFloat = 0

    var body: some View {
        Canvas { context, size in
            let gap = Theme.notebookDotSpacing
            let radius = Theme.notebookDotRadius
            let columns = Int(size.width / gap) + 1
            let rows = Int(size.height / gap) + 1
            for row in 0...rows {
                for column in 0...columns {
                    let index = row * (columns + 1) + column
                    let x = CGFloat(column) * gap + HandDrawn.noise(index, 1) * 1.4
                    let y = CGFloat(row) * gap + HandDrawn.noise(index, 2) * 1.4
                    let r = radius * (1 + HandDrawn.noise(index, 3) * 0.3)
                    context.fill(
                        Path(ellipseIn: CGRect(x: x - r, y: y - r, width: r * 2, height: r * 2)),
                        with: .color(Theme.notebookDot)
                    )
                }
            }
        }
        .mask {
            GeometryReader { geo in
                let reach = hypot(geo.size.width, geo.size.height)
                Circle()
                    .frame(width: reach, height: reach)
                    .scaleEffect(Theme.allowsDisplacement(reduceMotion) ? spread : 1)
                    .position(x: geo.size.width / 2, y: geo.size.height / 2)
            }
        }
        .onAppear {
            guard spreads else {
                spread = 1
                return
            }
            withAnimation(Theme.motion(reduceMotion, Theme.pageReveal)) { spread = 1 }
        }
    }
}

/// AppKit exposes no public continuous blur-radius control, so the slider
/// intentionally blends a public system effect instead of editing its backing
/// layer tree. Editing the private layers exposes compositor tile seams on
/// large Retina windows, with local mouse redraws briefly masking parts of
/// the seam. Keep this view on public material and blending APIs.
private struct WindowBackdropView: NSViewRepresentable {
    var strength: CGFloat

    func makeNSView(context: Context) -> NSVisualEffectView {
        let view = NSVisualEffectView(frame: .zero)
        view.blendingMode = .behindWindow
        view.material = .underWindowBackground
        view.state = .active
        updateNSView(view, context: context)
        return view
    }

    func updateNSView(_ view: NSVisualEffectView, context: Context) {
        view.alphaValue = strength
        view.isHidden = strength <= 0
    }
}

private struct HostWindowConfigurator: NSViewRepresentable {
    var reduceTransparency: Bool
    var darkTone: WindowDarkTone
    var onFullScreenChange: (Bool) -> Void

    func makeNSView(context: Context) -> NSView {
        let view = WindowAccessView()
        view.reduceTransparency = reduceTransparency
        view.darkTone = darkTone
        view.onFullScreenChange = onFullScreenChange
        return view
    }

    func updateNSView(_ view: NSView, context: Context) {
        guard let view = view as? WindowAccessView else { return }
        view.reduceTransparency = reduceTransparency
        view.darkTone = darkTone
        view.onFullScreenChange = onFullScreenChange
        view.apply()
    }
}

private final class WindowAccessView: NSView {
    var reduceTransparency = false
    var darkTone: WindowDarkTone = .gray
    var onFullScreenChange: ((Bool) -> Void)?
    private var fullScreen = false
    private var observers: [NSObjectProtocol] = []

    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        observeFullScreen()
        apply()
    }

    /// Turns solid as the window starts into full screen, so the transition
    /// never flashes the black behind it, and back to glass as it starts out.
    private func observeFullScreen() {
        observers.forEach(NotificationCenter.default.removeObserver)
        observers = []
        guard let window else { return }
        let changes: [(Notification.Name, Bool?)] = [
            (NSWindow.willEnterFullScreenNotification, true),
            (NSWindow.willExitFullScreenNotification, false),
            (NSWindow.didEnterFullScreenNotification, nil),
            (NSWindow.didExitFullScreenNotification, nil),
        ]
        observers = changes.map { name, entering in
            NotificationCenter.default.addObserver(forName: name, object: window, queue: .main) { [weak self] _ in
                MainActor.assumeIsolated { self?.setFullScreen(entering) }
            }
        }
        setFullScreen(nil)
    }

    /// `nil` reads the window's settled state.
    private func setFullScreen(_ entering: Bool?) {
        let next = entering ?? window?.styleMask.contains(.fullScreen) ?? false
        guard next != fullScreen else { return }
        fullScreen = next
        apply()
        let report = onFullScreenChange
        // Never publish into SwiftUI from inside its own view update.
        DispatchQueue.main.async { report?(next) }
    }

    func apply() {
        guard let window else { return }
        let opaque = reduceTransparency || fullScreen
        window.isOpaque = opaque
        window.backgroundColor = if fullScreen {
            Theme.fullScreenPageFillNSColor
        } else if reduceTransparency {
            Theme.windowSolidFillNSColor(darkTone: darkTone)
        } else {
            .clear
        }
        window.titlebarAppearsTransparent = true
        window.titlebarSeparatorStyle = .none
        if !window.styleMask.contains(.fullSizeContentView) {
            window.styleMask.insert(.fullSizeContentView)
        }
    }
}
