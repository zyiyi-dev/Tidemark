import SwiftUI

/// The vault's folders as a small family tree: each top-level folder with its
/// subfolders hanging under it.  A deeper folder hangs under its top-level
/// folder, named by the rest of its path.
struct CategoryMap: Equatable {
    struct Node: Equatable, Identifiable {
        let name: String
        let path: String
        /// False for a parent that only exists because a subfolder does.
        var exists = true
        /// Not in the vault yet (the organizer's suggestion, or one typed
        /// into the map): created when the note moves here.
        var isNew = false
        var id: String { path }
        var isPickable: Bool { exists || isNew }
    }

    struct Group: Equatable, Identifiable {
        var root: Node
        var children: [Node] = []
        var id: String { root.path }
    }

    private(set) var groups: [Group] = []

    /// `paths` keep their order; `additions` already among them are ignored.
    init(paths: [String], adding additions: [String] = []) {
        for path in paths { add(path, isNew: false) }
        for path in additions where !path.isEmpty { add(path, isNew: true) }
    }

    func node(_ path: String?) -> Node? {
        for group in groups {
            if group.root.path == path { return group.root }
            if let child = group.children.first(where: { $0.path == path }) { return child }
        }
        return nil
    }

    /// A folder name typed into the map, with its spaces tidied; nil when
    /// the vault could not take it.  The worker checks it again on move.
    static func folderName(_ raw: String) -> String? {
        let name = raw.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        guard !name.isEmpty, name.count <= 40, !name.hasPrefix("."),
              !name.contains(where: { $0 == "/" || $0 == "\\" }) else { return nil }
        return name
    }

    private mutating func add(_ path: String, isNew: Bool) {
        let parts = path.split(separator: "/", maxSplits: 1).map(String.init)
        guard let top = parts.first else { return }
        let index = groups.firstIndex { $0.root.path == top } ?? {
            groups.append(Group(root: Node(name: top, path: top, exists: false)))
            return groups.count - 1
        }()
        if parts.count == 1 {
            if !isNew {
                groups[index].root.exists = true
            } else if !groups[index].root.exists {
                groups[index].root.isNew = true
            }
        } else if !groups[index].children.contains(where: { $0.path == path }) {
            groups[index].children.append(Node(name: parts[1], path: path, isNew: isNew))
        }
    }
}

/// "Move to…" as a hand-drawn map of the vault: each top-level folder is a
/// doodled folder with its subfolders on ink twigs beneath it.  "+" sketches
/// a new top-level folder, and right-clicking a folder a subfolder under it;
/// both stay on the map as dashed orange twigs until a note moves there.
/// Picking one rings it in orange pencil; nothing moves until "Move".
struct CategoryMapPicker: View {
    let paths: [String]
    let suggestion: String?
    let current: String?
    let onMove: (_ path: String, _ createNew: Bool) -> Void
    let onCancel: () -> Void
    @Environment(\.appLanguage) private var appLanguage
    @State private var drafts: [String] = []
    @State private var pickedPath: String?
    @State private var editing: Editing?
    @State private var draftName = ""
    @State private var nameRejected = false
    @FocusState private var nameFocused: Bool

    /// Where a new folder is being named.
    private enum Editing: Equatable {
        case topLevel
        case child(of: String)
    }

    static let rowHeight: CGFloat = 28
    /// Under the folder doodle, and the subfolder dots just past the twigs.
    private static let trunkX: CGFloat = 16
    private static let childIndent: CGFloat = 28
    private static let editorID = "category-map-editor"

    private var map: CategoryMap {
        CategoryMap(paths: paths, adding: (suggestion.map { [$0] } ?? []) + drafts)
    }

    private var picked: CategoryMap.Node? { map.node(pickedPath) }

    var body: some View {
        let map = map
        VStack(alignment: .leading, spacing: 0) {
            HStack(alignment: .top) {
                VStack(alignment: .leading, spacing: 4) {
                    Text("移动到…".localizedDisplay(for: appLanguage)).font(.headline)
                    Text("移动保留当前文件内容，不覆盖同名笔记。".localizedDisplay(for: appLanguage))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
                Spacer(minLength: 8)
                newFolderButton
            }
            .padding([.horizontal, .top], 16)
            .padding(.bottom, 10)
            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: 12) {
                        ForEach(Array(map.groups.enumerated()), id: \.element.id) { index, group in
                            branch(group, delay: Double(min(index, 8)) * Theme.inkDrawStagger)
                        }
                        if editing == .topLevel {
                            HStack(spacing: 8) {
                                InkDoodle(kind: .folder, size: 20)
                                nameField
                            }
                            .padding(.horizontal, 6)
                            .frame(height: Self.rowHeight)
                            .id(Self.editorID)
                        } else if map.groups.isEmpty {
                            Text("没有其他目录可移动".localizedDisplay(for: appLanguage))
                                .font(.callout)
                                .foregroundStyle(.secondary)
                        }
                    }
                    .padding(.horizontal, 16)
                    .padding(.vertical, 6)
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(maxHeight: 440)
                .fixedSize(horizontal: false, vertical: true)
                .onChange(of: editing) { _, now in
                    if now != nil { proxy.scrollTo(Self.editorID) }
                }
                .onChange(of: pickedPath) { _, now in
                    if let now { proxy.scrollTo(now) }
                }
            }
            HandDrawnRule().frame(height: 4).padding(.horizontal, 16)
            HStack(spacing: 8) {
                footerNote
                    .font(.callout)
                    .lineLimit(2)
                    .truncationMode(.head)
                Spacer(minLength: 8)
                // While a name is being typed, Return and Esc belong to it.
                Button("取消".localizedDisplay(for: appLanguage), action: onCancel)
                    .keyboardShortcut(editing == nil ? .cancelAction : nil)
                Button("移动".localizedDisplay(for: appLanguage)) {
                    if let picked { onMove(picked.path, picked.isNew) }
                }
                .keyboardShortcut(editing == nil ? .defaultAction : nil)
                .primaryActionStyle()
                .disabled(picked == nil)
            }
            .buttonStyle(.glass)
            .padding(16)
        }
        .frame(width: 360)
    }

    private var footerNote: Text {
        if nameRejected {
            Text("文件夹名不能含斜杠、不能以点开头，最多 40 字".localizedDisplay(for: appLanguage))
                .foregroundStyle(Theme.warning)
        } else if let picked {
            Text(verbatim: picked.path)
        } else {
            Text("在图上选一个目录；右键一级文件夹可新建子文件夹".localizedDisplay(for: appLanguage))
                .foregroundStyle(.secondary)
        }
    }

    /// A pen-drawn plus in a pencil loop.
    private var newFolderButton: some View {
        Button { startEditing(.topLevel) } label: {
            InkSketch(path: { rect in
                let (x, y, arm) = (rect.midX, rect.midY, rect.width * 0.22)
                var path = HandDrawn.loop(center: CGPoint(x: x, y: y), radius: rect.width / 2 - 1.5, seed: 41)
                path.addPath(HandDrawn.line(CGPoint(x: x, y: y - arm), CGPoint(x: x, y: y + arm), wobble: 0.4, seed: 42, spacing: 4))
                path.addPath(HandDrawn.line(CGPoint(x: x - arm, y: y), CGPoint(x: x + arm, y: y), wobble: 0.4, seed: 43, spacing: 4))
                return path
            }, lineWidth: 1.4)
            .frame(width: 24, height: 24)
            .contentShape(Circle())
        }
        .buttonStyle(.plain)
        .help("新建一级文件夹".localizedDisplay(for: appLanguage))
        .accessibilityLabel("新建一级文件夹".localizedDisplay(for: appLanguage))
    }

    /// The name of a new folder, written on an orange pencil line.
    private var nameField: some View {
        TextField("文件夹名称".localizedDisplay(for: appLanguage), text: $draftName)
            .textFieldStyle(.plain)
            .font(.callout)
            .focused($nameFocused)
            .onSubmit(commitDraft)
            .onExitCommand(perform: stopEditing)
            .onChange(of: draftName) { nameRejected = false }
            .onAppear { nameFocused = true }
            .background(alignment: .bottom) {
                InkSketch(
                    path: { rect in
                        HandDrawn.line(CGPoint(x: 0, y: rect.midY), CGPoint(x: rect.maxX, y: rect.midY), wobble: 0.5, seed: 31)
                    },
                    color: nameRejected ? Theme.warning : Theme.claudeOrange,
                    lineWidth: 1.2
                )
                .frame(height: 2)
                .offset(y: 3)
            }
    }

    private func startEditing(_ place: Editing) {
        draftName = ""
        nameRejected = false
        editing = place
    }

    private func stopEditing() {
        editing = nil
        draftName = ""
        nameRejected = false
    }

    /// A new name joins the map and is picked; one already there is picked.
    private func commitDraft() {
        guard let editing else { return }
        if draftName.allSatisfy(\.isWhitespace) { return stopEditing() }
        guard let name = CategoryMap.folderName(draftName) else {
            nameRejected = true
            return
        }
        let path = switch editing {
        case .topLevel: name
        case .child(let parent): "\(parent)/\(name)"
        }
        if map.node(path)?.isPickable != true { drafts.append(path) }
        if path != current { pickedPath = path }
        stopEditing()
    }

    /// One top-level folder and its subfolders, joined by a pen trunk.
    private func branch(_ group: CategoryMap.Group, delay: Double) -> some View {
        let height = Self.rowHeight
        let trunkX = Self.trunkX
        let indent = Self.childIndent
        let editingHere = editing == .child(of: group.root.path)
        let twigs = group.children.count + (editingHere ? 1 : 0)
        // The name being typed hangs on a new twig too.
        let fresh = group.children.enumerated().filter { $0.element.isNew }.map(\.offset)
            + (editingHere ? [group.children.count] : [])
        let seed = group.root.path.unicodeScalars.reduce(0) { $0 &+ Int($1.value) }
        return VStack(alignment: .leading, spacing: 0) {
            row(group.root, isRoot: true)
            ForEach(group.children) { child in
                row(child, isRoot: false).padding(.leading, indent)
            }
            if editingHere {
                HStack(spacing: 8) {
                    Circle().fill(Theme.claudeOrange).frame(width: 4, height: 4)
                    nameField
                }
                .padding(.horizontal, 6)
                .frame(height: height)
                .padding(.leading, indent)
                .id(Self.editorID)
            }
        }
        .background(alignment: .topLeading) {
            if twigs > 0 {
                ZStack(alignment: .topLeading) {
                    InkSketch(
                        path: { _ in
                            var path = HandDrawn.line(
                                CGPoint(x: trunkX, y: height - 3), CGPoint(x: trunkX, y: height * (CGFloat(twigs) + 0.5)),
                                wobble: 0.6, seed: seed
                            )
                            for index in 0..<twigs where !fresh.contains(index) {
                                path.addPath(mapTwig(index, rowHeight: height, from: trunkX, to: indent + 4, seed: seed + index + 1))
                            }
                            return path
                        },
                        color: Theme.ink.opacity(0.45),
                        lineWidth: 1.2,
                        delay: delay
                    )
                    // Not there yet: dashed orange twigs.
                    SketchShape { _ in
                        var path = Path()
                        for index in fresh {
                            path.addPath(mapTwig(index, rowHeight: height, from: trunkX, to: indent + 4, seed: seed + index + 1))
                        }
                        return path
                    }
                    .stroke(Theme.claudeOrange, style: StrokeStyle(lineWidth: 1.2, lineCap: .round, dash: [3, 3]))
                }
                .frame(width: indent + 6, height: height * CGFloat(twigs + 1))
                .allowsHitTesting(false)
            }
        }
    }

    private func row(_ node: CategoryMap.Node, isRoot: Bool) -> some View {
        let isCurrent = node.path == current
        let pickable = node.isPickable && !isCurrent
        return CategoryMapRow(
            node: node,
            isRoot: isRoot,
            isCurrent: isCurrent,
            isPickable: pickable,
            isPicked: pickedPath == node.path
        ) {
            if pickable { pickedPath = node.path }
        }
        // Not `.disabled`: the current folder and a bare parent still take
        // a subfolder from the right-click menu.
        .contextMenu {
            if isRoot {
                Button("新建子文件夹".localizedDisplay(for: appLanguage)) {
                    startEditing(.child(of: node.path))
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .id(node.path)
    }
}

/// The twig from the trunk out to the subfolder in row `index + 1`.
private func mapTwig(_ index: Int, rowHeight: CGFloat, from start: CGFloat, to end: CGFloat, seed: Int) -> Path {
    let y = rowHeight * (CGFloat(index) + 1.5)
    return HandDrawn.line(CGPoint(x: start, y: y), CGPoint(x: end, y: y), wobble: 0.5, seed: seed, spacing: 5)
}

private struct CategoryMapRow: View {
    let node: CategoryMap.Node
    let isRoot: Bool
    let isCurrent: Bool
    let isPickable: Bool
    let isPicked: Bool
    let action: () -> Void
    @Environment(\.appLanguage) private var appLanguage
    @State private var hovering = false

    var body: some View {
        Button(action: action) {
            HStack(spacing: 8) {
                if isRoot {
                    InkDoodle(kind: .folder, size: 20)
                } else {
                    Circle()
                        .fill(node.isNew ? Theme.claudeOrange : Theme.ink.opacity(0.55))
                        .frame(width: 4, height: 4)
                }
                Text(verbatim: node.name)
                    .font(isRoot ? .callout.weight(.semibold) : .callout)
                    .lineLimit(1)
                    .truncationMode(.middle)
                if isCurrent {
                    note("当前", color: .secondary)
                } else if node.isNew {
                    note("新建", color: Theme.claudeOrange)
                }
            }
            .padding(.horizontal, 6)
            .frame(height: CategoryMapPicker.rowHeight)
            .contentShape(Rectangle())
            .opacity(isPickable ? 1 : 0.55)
            .background {
                if isPicked || (hovering && isPickable) {
                    InkSketch(
                        path: { rect in
                            HandDrawn.roundedRect(
                                rect.insetBy(dx: 0.5, dy: 1.5).offsetBy(dx: 0.8, dy: 0.5),
                                radius: 8, wobble: 0.6, seed: isPicked ? 23 : 17
                            )
                        },
                        color: isPicked ? Theme.claudeOrange : Theme.ink.opacity(0.3),
                        lineWidth: isPicked ? 1.4 : 1
                    )
                    .id(isPicked)
                }
            }
        }
        .buttonStyle(.plain)
        .onHover { hovering = $0 }
        .accessibilityLabel(Text(verbatim: node.path))
        .accessibilityAddTraits(isPicked ? .isSelected : [])
    }

    private func note(_ text: String, color: Color) -> some View {
        Text(text.localizedDisplay(for: appLanguage))
            .font(.caption2)
            .foregroundStyle(color)
    }
}
