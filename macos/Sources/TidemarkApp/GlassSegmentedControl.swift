import SwiftUI

/// A segmented selection whose highlight is Liquid Glass rather than a painted
/// fill.  The glass belongs to the control layer, so it refracts whatever the
/// window shows behind it, and there is exactly one piece of it: changing the
/// selection slides that same view onto the new option — stretching along the
/// way like a droplet being dragged — instead of cross-fading between two
/// rectangles.
///
/// `label` supplies the option's content (text, or icon over text for a tab
/// bar); the control owns the selected/unselected treatment so every place that
/// uses it reads the same.
struct GlassSegmentedControl<Value: Hashable, Label: View>: View {
    enum SelectionShape {
        case capsule
        case rounded
    }

    let values: [Value]
    @Binding var selection: Value
    var shape: SelectionShape = .capsule
    var equalWidths: Bool = true
    var showsTrack: Bool = true
    var horizontalPadding: CGFloat = Theme.segmentLabelPadding
    var verticalPadding: CGFloat = Theme.segmentLabelVerticalPadding
    @ViewBuilder var label: (Value) -> Label

    @Namespace private var glassNamespace
    @Namespace private var slotNamespace
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency
    @Environment(\.isEnabled) private var isEnabled
    @State private var hovered: Value?
    @State private var stretch: CGFloat = 0

    var body: some View {
        HStack(spacing: Theme.segmentSpacing) {
            ForEach(values, id: \.self) { value in
                segment(value)
            }
        }
        .padding(Theme.segmentTrackPadding)
        // The glass sits in a container of its own, *behind* the labels rather
        // than around them.  `GlassEffectContainer` composites the glass of
        // everything inside it into a single layer that covers that container's
        // own content, so a label sharing the container with the highlight gets
        // buried no matter how it is stacked.  Keeping the labels outside also
        // keeps the control sized by the labels: the highlight is a flexible
        // shape, and in a ZStack it would stretch the control to fill whatever
        // space was offered.
        .background(alignment: .topLeading) {
            GlassEffectContainer(spacing: Theme.segmentGlassSpacing) {
                selectionHighlight
            }
        }
        .background {
            if showsTrack {
                trackShape.fill(Theme.cardFill)
                    .overlay(trackShape.strokeBorder(Theme.cardStroke, lineWidth: 1))
            }
        }
        .animation(Theme.motion(reduceMotion, Theme.glassMorph), value: selection)
        .animation(Theme.motion(reduceMotion, Theme.hover), value: hovered)
        .opacity(isEnabled ? 1 : Theme.segmentDisabledOpacity)
        .onChange(of: selection) { previous, current in
            playTravel(from: previous, to: current)
        }
        .accessibilityElement(children: .contain)
    }

    private func segment(_ value: Value) -> some View {
        let selected = value == selection
        return Button {
            selection = value
        } label: {
            label(value)
                .lineLimit(1)
                .minimumScaleFactor(Theme.segmentLabelMinimumScale)
                .padding(.horizontal, horizontalPadding)
                .padding(.vertical, verticalPadding)
                .frame(maxWidth: equalWidths ? .infinity : nil)
                .foregroundStyle(selected ? AnyShapeStyle(.primary) : AnyShapeStyle(.secondary))
                .contentShape(selectionShape)
        }
        .buttonStyle(SegmentButtonStyle(reduceMotion: reduceMotion))
        .background {
            // Unselected options have no fill of their own; hover is the only
            // hint, so the glass stays the single mark of what is selected.
            if !selected, hovered == value {
                selectionShape.fill(Theme.calloutFill)
            }
        }
        .matchedGeometryEffect(id: value, in: slotNamespace, isSource: true)
        .onHover { hovering in
            hovered = hovering ? value : (hovered == value ? nil : hovered)
        }
        .accessibilityAddTraits(selected ? [.isButton, .isSelected] : .isButton)
    }

    /// One view, always present while the selection is one of `values`, moved
    /// onto the selected slot by `matchedGeometryEffect`.  Because the view is
    /// never inserted or removed, SwiftUI animates its geometry rather than
    /// running a fade, which is what makes the glass read as flowing.
    @ViewBuilder private var selectionHighlight: some View {
        if values.contains(selection) {
            let scale = GlassSegmentMetrics.stretchScale(stretch)
            highlightBody
                .scaleEffect(x: scale.width, y: scale.height)
                .matchedGeometryEffect(id: selection, in: slotNamespace, isSource: false)
        }
    }

    @ViewBuilder private var highlightBody: some View {
        switch GlassSegmentSelectionStyle.resolved(reduceTransparency: reduceTransparency) {
        case .glass:
            selectionShape
                .fill(.clear)
                .glassEffect(.regular.interactive(), in: selectionShape)
                .glassEffectID(Theme.segmentSelectionGlassID, in: glassNamespace)
                .overlay {
                    // `.interactive()` cannot light up from down here, so the
                    // pointer feedback on the selected option is painted.
                    if hovered == selection {
                        selectionShape.fill(Theme.segmentGlassHoverTint)
                    }
                }
        case .solid:
            selectionShape
                .fill(Theme.segmentSolidSelectionFill)
                .overlay(selectionShape.strokeBorder(Theme.cardStroke, lineWidth: 1))
        }
    }

    /// Leads the travel with a horizontal stretch, then lets it relax on the
    /// same spring the move rides, so the glass arrives and settles as one
    /// gesture.
    private func playTravel(from previous: Value, to current: Value) {
        let peak = GlassSegmentMetrics.stretch(
            from: previous,
            to: current,
            in: values,
            reduceMotion: reduceMotion
        )
        guard peak > 0 else {
            stretch = 0
            return
        }
        withAnimation(Theme.segmentStretchRise) {
            stretch = peak
        } completion: {
            withAnimation(Theme.glassMorph) {
                stretch = 0
            }
        }
    }

    private var selectionShape: AnyInsettableShape { outline(cornerRadius: Theme.segmentCornerRadius) }

    private var trackShape: AnyInsettableShape { outline(cornerRadius: Theme.segmentTrackCornerRadius) }

    /// `cornerRadius` only applies to the rounded style; a capsule has none.
    private func outline(cornerRadius: CGFloat) -> AnyInsettableShape {
        switch shape {
        case .capsule:
            AnyInsettableShape(Capsule(style: .continuous))
        case .rounded:
            AnyInsettableShape(RoundedRectangle(cornerRadius: cornerRadius, style: .continuous))
        }
    }
}

/// How the selected option is painted.  Glass disappears under reduced
/// transparency, so that setting is the one thing that changes the treatment.
enum GlassSegmentSelectionStyle: Equatable {
    case glass
    case solid

    static func resolved(reduceTransparency: Bool) -> GlassSegmentSelectionStyle {
        reduceTransparency ? .solid : .glass
    }
}

/// Pure geometry behind the droplet feel, kept out of the view so it can be
/// checked without a running UI.
enum GlassSegmentMetrics {
    /// Whether a selection change should animate at all.
    static func travels<V: Equatable>(from previous: V, to current: V, reduceMotion: Bool) -> Bool {
        Theme.allowsDisplacement(reduceMotion) && previous != current
    }

    /// Peak stretch for a move that crosses `steps` options.  One step is the
    /// restrained base; every extra option crossed adds a little, up to the
    /// ceiling.
    static func stretch(steps: Int) -> CGFloat {
        guard steps > 0 else { return 0 }
        let extra = CGFloat(steps - 1) * Theme.segmentStretchPerStep
        return min(Theme.segmentStretch + extra, Theme.segmentStretchCeiling)
    }

    /// Peak stretch for one selection change: how far the glass is being
    /// dragged decides how far it pulls.  Zero whenever nothing should move.
    static func stretch<V: Equatable>(from previous: V, to current: V, in values: [V], reduceMotion: Bool) -> CGFloat {
        guard travels(from: previous, to: current, reduceMotion: reduceMotion) else { return 0 }
        guard let start = values.firstIndex(of: previous),
              let end = values.firstIndex(of: current) else {
            // Selection set out from under us; a plain neighbour pull still
            // beats no motion at all.
            return Theme.segmentStretch
        }
        return stretch(steps: abs(end - start))
    }

    /// Volume-preserving-ish squash & stretch: what the glass gains across the
    /// direction of travel it gives back in height.
    static func stretchScale(_ stretch: CGFloat) -> CGSize {
        let clamped = min(max(stretch, 0), Theme.segmentStretchCeiling)
        return CGSize(width: 1 + clamped, height: 1 - clamped * Theme.segmentSquash)
    }
}

/// Short compression on click.  The glass supplies the pointer highlight, so
/// the button only has to answer the press itself.
private struct SegmentButtonStyle: ButtonStyle {
    let reduceMotion: Bool

    func makeBody(configuration: Configuration) -> some View {
        let pressed = configuration.isPressed && Theme.allowsDisplacement(reduceMotion)
        return configuration.label
            .scaleEffect(pressed ? Theme.segmentPressScale : 1)
            .animation(Theme.motion(reduceMotion, Theme.segmentPress), value: configuration.isPressed)
    }
}

/// Type eraser so the control can hand the same shape to `fill`, `strokeBorder`,
/// `contentShape` and `glassEffect(in:)`.
struct AnyInsettableShape: InsettableShape {
    private let pathBuilder: @Sendable (CGRect) -> Path
    private let insetBuilder: @Sendable (CGFloat) -> AnyInsettableShape

    init<S: InsettableShape>(_ shape: S) {
        pathBuilder = { shape.path(in: $0) }
        insetBuilder = { AnyInsettableShape(shape.inset(by: $0)) }
    }

    func path(in rect: CGRect) -> Path { pathBuilder(rect) }

    func inset(by amount: CGFloat) -> AnyInsettableShape { insetBuilder(amount) }
}
