import SwiftUI

/// The vault's folders as a family tree: each top-level folder with its
/// subfolders hanging under it, and theirs under them.
struct CategoryMap: Equatable {
    struct Node: Equatable, Identifiable {
        let name: String
        let path: String
        /// False for a parent that only exists because a subfolder does.
        var exists = true
        /// Not in the vault yet (the organizer's suggestion, or one typed
        /// into the map): created when the note moves here.
        var isNew = false
        var children: [Node] = []
        var id: String { path }
        var isPickable: Bool { exists || isNew }
        /// Every folder below this one, at any depth.
        var descendants: [Node] { children.flatMap { [$0] + $0.descendants } }

        /// This folder's rows in the drawn tree, itself first: a top-level
        /// folder always shows its subfolders, a deeper one only once in
        /// `opened`.
        func rows(opened: Set<String>, depth: Int = 0) -> [(node: Node, depth: Int)] {
            let showsChildren = depth == 0 || opened.contains(path)
            return [(self, depth)] + (showsChildren ? children.flatMap { $0.rows(opened: opened, depth: depth + 1) } : [])
        }
    }

    private(set) var roots: [Node] = []

    /// `paths` keep their order; `additions` already among them are ignored.
    init(paths: [String], adding additions: [String] = []) {
        for path in paths { add(path, isNew: false) }
        for path in additions where !path.isEmpty { add(path, isNew: true) }
    }

    func node(_ path: String?) -> Node? {
        roots.flatMap { [$0] + $0.descendants }.first { $0.path == path }
    }

    /// The folders above `path`, which have to be open for it to show.
    static func ancestors(of path: String?) -> Set<String> {
        let names = (path ?? "").split(separator: "/").dropLast()
        return Set(names.indices.map { names[...$0].joined(separator: "/") })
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
        let names = path.split(separator: "/").map(String.init)
        Self.add(names[...], under: nil, to: &roots, isNew: isNew)
    }

    /// Files the folder `names` spell out under `parent`, making the folders
    /// on the way as bare parents.
    private static func add(_ names: ArraySlice<String>, under parent: String?, to nodes: inout [Node], isNew: Bool) {
        guard let name = names.first else { return }
        let path = parent.map { "\($0)/\(name)" } ?? name
        let index = nodes.firstIndex { $0.path == path } ?? {
            nodes.append(Node(name: name, path: path, exists: false))
            return nodes.count - 1
        }()
        if names.count > 1 {
            add(names.dropFirst(), under: path, to: &nodes[index].children, isNew: isNew)
        } else if !isNew {
            nodes[index].exists = true
        } else if !nodes[index].exists {
            nodes[index].isNew = true
        }
    }
}

/// "Move to…" as a hand-drawn map of the vault: each top-level folder is a
/// doodled folder with its subfolders on ink twigs beneath it, and deeper
/// folders folded under theirs.  "+" sketches a new top-level folder, and
/// right-clicking a folder a subfolder under it; both stay on the map as
/// dashed orange twigs until a note moves there.  Picking one rings it in
/// orange pencil; nothing moves until "Move".
struct CategoryMapPicker: View {
    let paths: [String]
    let suggestion: String?
    let current: String?
    let onMove: (_ path: String, _ createNew: Bool) -> Void
    let onCancel: () -> Void
    @Environment(\.appLanguage) private var appLanguage
    @State private var drafts: [String] = []
    @State private var opened: Set<String>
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
    static let trunkX: CGFloat = 16
    static let childIndent: CGFloat = 28
    private static let editorID = "category-map-editor"

    init(
        paths: [String],
        suggestion: String?,
        current: String?,
        onMove: @escaping (_ path: String, _ createNew: Bool) -> Void,
        onCancel: @escaping () -> Void
    ) {
        self.paths = paths
        self.suggestion = suggestion
        self.current = current
        self.onMove = onMove
        self.onCancel = onCancel
        // The current folder shows even when it sits deep in the tree.
        _opened = State(initialValue: CategoryMap.ancestors(of: current))
    }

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
                        ForEach(Array(map.roots.enumerated()), id: \.element.id) { index, root in
                            branch(root, delay: Double(min(index, 8)) * Theme.inkDrawStagger)
                        }
                        if editing == .topLevel {
                            HStack(spacing: 8) {
                                InkDoodle(kind: .folder, size: 20)
                                nameField
                            }
                            .padding(.horizontal, 6)
                            .frame(height: Self.rowHeight)
                            .id(Self.editorID)
                        } else if map.roots.isEmpty {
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
                    color: nameRejected ? Theme.warning : Theme.handDrawnOrange,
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

    /// One top-level folder and the folders showing under it, joined by pen
    /// lines.
    private func branch(_ root: CategoryMap.Node, delay: Double) -> some View {
        let editingHere = editing == .child(of: root.path)
        let rows = root.rows(opened: opened)
        // The name being typed hangs on a new twig too.
        let fresh = Set(rows.indices.filter { rows[$0].node.isNew } + (editingHere ? [rows.count] : []))
        return VStack(alignment: .leading, spacing: 0) {
            ForEach(rows, id: \.node.id) { item in
                row(item.node, isRoot: item.depth == 0).padding(.leading, CGFloat(item.depth) * Self.childIndent)
            }
            if editingHere {
                HStack(spacing: 8) {
                    Circle().fill(Theme.handDrawnOrange).frame(width: 4, height: 4)
                    nameField
                }
                .padding(.horizontal, 6)
                .frame(height: Self.rowHeight)
                .padding(.leading, Self.childIndent)
                .id(Self.editorID)
            }
        }
        .background(alignment: .topLeading) {
            CategoryBranchLines(
                root: root.path,
                depths: rows.map(\.depth) + (editingHere ? [1] : []),
                fresh: fresh,
                delay: delay
            )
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
            isPicked: pickedPath == node.path,
            opened: $opened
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

/// The pen lines of one top-level folder's branch, whose rows sit `depths`
/// deep: a trunk down from each folder showing its subfolders, with a twig
/// out to each of them.  The rows in `fresh` are not in the vault yet and
/// hang on dashed orange twigs.
struct CategoryBranchLines: View {
    let root: String
    let depths: [Int]
    var fresh: Set<Int> = []
    var delay: Double = 0

    var body: some View {
        let (depths, fresh) = (depths, fresh)
        let height = CategoryMapPicker.rowHeight
        let trunkX = CategoryMapPicker.trunkX
        let indent = CategoryMapPicker.childIndent
        let seed = root.unicodeScalars.reduce(0) { $0 &+ Int($1.value) }
        if depths.count > 1 {
            ZStack(alignment: .topLeading) {
                InkSketch(
                    path: { _ in
                        branchLines(depths, fresh: fresh, rowHeight: height, trunkX: trunkX, indent: indent, seed: seed).ink
                    },
                    color: Theme.ink.opacity(0.45),
                    lineWidth: 1.2,
                    delay: delay
                )
                // Not there yet: dashed orange twigs.
                SketchShape { _ in
                    branchLines(depths, fresh: fresh, rowHeight: height, trunkX: trunkX, indent: indent, seed: seed).fresh
                }
                .stroke(Theme.handDrawnOrange, style: StrokeStyle(lineWidth: 1.2, lineCap: .round, dash: [3, 3]))
            }
            .frame(width: CGFloat(depths.max() ?? 1) * indent + 6, height: height * CGFloat(depths.count))
            .allowsHitTesting(false)
        }
    }
}

/// The trunks and twigs of a branch whose rows sit `depths` deep, with the
/// twigs out to the `fresh` rows kept apart.  Each row hangs off the last
/// row above it one level up: its twig leaves that row's trunk, which runs
/// down from the folder doodle (top level) or dot (deeper).
private func branchLines(
    _ depths: [Int], fresh: Set<Int>, rowHeight: CGFloat, trunkX: CGFloat, indent: CGFloat, seed: Int
) -> (ink: Path, fresh: Path) {
    let parents = depths.indices.map { row in depths[..<row].lastIndex(of: depths[row] - 1) }
    let x = { (depth: Int) in depth == 0 ? trunkX : CGFloat(depth) * indent + 8 }
    let midY = { (row: Int) in rowHeight * (CGFloat(row) + 0.5) }
    var ink = Path()
    var dashed = Path()
    for parent in Set(parents.compactMap { $0 }).sorted() {
        let last = parents.lastIndex(of: parent)!
        let top = depths[parent] == 0 ? rowHeight * CGFloat(parent + 1) - 3 : midY(parent) + 5
        let trunk = x(depths[parent])
        ink.addPath(HandDrawn.line(CGPoint(x: trunk, y: top), CGPoint(x: trunk, y: midY(last)), wobble: 0.6, seed: seed &+ parent))
    }
    for (row, parent) in zip(depths.indices, parents) {
        guard let parent else { continue }
        let twig = HandDrawn.line(
            CGPoint(x: x(depths[parent]), y: midY(row)), CGPoint(x: CGFloat(depths[row]) * indent + 4, y: midY(row)),
            wobble: 0.5, seed: seed &+ row, spacing: 5
        )
        if fresh.contains(row) { dashed.addPath(twig) } else { ink.addPath(twig) }
    }
    return (ink, dashed)
}

private struct CategoryMapRow: View {
    let node: CategoryMap.Node
    let isRoot: Bool
    let isCurrent: Bool
    let isPickable: Bool
    let isPicked: Bool
    @Binding var opened: Set<String>
    let action: () -> Void
    @Environment(\.appLanguage) private var appLanguage
    @State private var hovering = false

    var body: some View {
        HStack(spacing: 0) {
            folder
            if !isRoot && !node.children.isEmpty {
                FolderDisclosure(node: node, opened: $opened)
            }
        }
    }

    private var folder: some View {
        Button(action: action) {
            HStack(spacing: 8) {
                if isRoot {
                    InkDoodle(kind: .folder, size: 20)
                } else {
                    Circle()
                        .fill(node.isNew ? Theme.handDrawnOrange : Theme.ink.opacity(0.55))
                        .frame(width: 4, height: 4)
                }
                Text(verbatim: node.name)
                    .font(isRoot ? .callout.weight(.semibold) : .callout)
                    .lineLimit(1)
                    .truncationMode(.middle)
                if isCurrent {
                    note("当前", color: .secondary)
                } else if node.isNew {
                    note("新建", color: Theme.handDrawnOrange)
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
                        color: isPicked ? Theme.handDrawnOrange : Theme.ink.opacity(0.3),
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

/// The pen chevron after a folder below the top level that has folders of
/// its own, opening and closing them.  While they are closed it says how
/// many there are, or, given `ticked` and not all of them are, "ticked/all".
struct FolderDisclosure: View {
    let node: CategoryMap.Node
    @Binding var opened: Set<String>
    var ticked: Int?
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        let isOpen = opened.contains(node.path)
        let total = node.descendants.count
        let hint = (isOpen ? "收起下级目录" : "展开下级目录").localizedDisplay(for: appLanguage)
        Button {
            if isOpen { opened.remove(node.path) } else { opened.insert(node.path) }
        } label: {
            HStack(spacing: 4) {
                SketchShape { rect in
                    HandDrawn.polyline(
                        [CGPoint(x: rect.minX, y: rect.minY), CGPoint(x: rect.maxX, y: rect.midY), CGPoint(x: rect.minX, y: rect.maxY)],
                        wobble: 0.3, seed: 61, spacing: 2
                    )
                }
                .stroke(Theme.ink.opacity(0.55), style: StrokeStyle(lineWidth: 1.2, lineCap: .round, lineJoin: .round))
                .frame(width: 4, height: 8)
                .rotationEffect(.degrees(isOpen ? 90 : 0))
                if !isOpen {
                    Text(verbatim: ticked.flatMap { $0 < total ? "\($0)/\(total)" : nil } ?? "\(total)")
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.secondary)
                }
            }
            .padding(.horizontal, 6)
            .frame(height: CategoryMapPicker.rowHeight)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(hint)
        .accessibilityLabel(Text(verbatim: hint))
    }
}

/// A category map laid out as ink trees, one `row` per folder showing: each
/// top-level folder with its subfolders on twigs beneath it, and under a
/// deeper folder its own once it is in `opened`.
struct CategoryTree<Row: View>: View {
    let map: CategoryMap
    let opened: Set<String>
    @ViewBuilder let row: (_ node: CategoryMap.Node, _ isRoot: Bool) -> Row

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            ForEach(Array(map.roots.enumerated()), id: \.element.id) { index, root in
                let rows = root.rows(opened: opened)
                VStack(alignment: .leading, spacing: 0) {
                    ForEach(rows, id: \.node.id) { item in
                        row(item.node, item.depth == 0).padding(.leading, CGFloat(item.depth) * CategoryMapPicker.childIndent)
                    }
                }
                .background(alignment: .topLeading) {
                    CategoryBranchLines(
                        root: root.path,
                        depths: rows.map(\.depth),
                        delay: Double(min(index, 8)) * Theme.inkDrawStagger
                    )
                }
            }
        }
    }
}

/// The folders a workspace may file notes into, drawn as the same ink tree
/// as "Move to…": each top-level folder a doodled folder, its subfolders on
/// twigs beneath it, deeper folders folded under theirs, and a pencil box
/// at the end of every row.  Each folder is ticked on its own; ticking a
/// parent leaves its subfolders as they are.
struct CategoryChecklist: View {
    let paths: [String]
    let isOn: (String) -> Binding<Bool>
    /// Where low-confidence notes go, which stays ticked.
    let fallbackPath: String
    @Environment(\.appLanguage) private var appLanguage
    @State private var opened: Set<String> = []

    var body: some View {
        CategoryTree(map: CategoryMap(paths: paths), opened: opened) { node, isRoot in
            row(node, isRoot: isRoot)
        }
        .padding(.vertical, 4)
    }

    @ViewBuilder
    private func row(_ node: CategoryMap.Node, isRoot: Bool) -> some View {
        if !node.exists {
            // A parent only there because a subfolder is: a label, no box.
            label(node, isRoot: isRoot).opacity(0.55)
        } else if node.path == fallbackPath {
            HStack(spacing: 8) {
                label(node, isRoot: isRoot)
                Text("低置信度内容写入这里，不能取消".localizedDisplay(for: appLanguage))
                    .font(.caption2)
                    .foregroundStyle(.secondary)
                Spacer(minLength: 8)
                InkCheckbox(isOn: true).opacity(0.55)
            }
        } else {
            Toggle(isOn: isOn(node.path)) { label(node, isRoot: isRoot) }
                .toggleStyle(InkCheckboxToggleStyle())
                .accessibilityLabel(Text(verbatim: node.path))
        }
    }

    private func label(_ node: CategoryMap.Node, isRoot: Bool) -> some View {
        HStack(spacing: 8) {
            if isRoot {
                InkDoodle(kind: .folder, size: 20)
            } else {
                Circle().fill(Theme.ink.opacity(0.55)).frame(width: 4, height: 4)
            }
            Text(verbatim: node.name)
                .font(isRoot ? .callout.weight(.semibold) : .callout)
                .lineLimit(1)
                .truncationMode(.middle)
            if !isRoot && !node.children.isEmpty {
                // Folded away, an unticked folder would go unseen.
                let ticked = node.descendants.filter { $0.path == fallbackPath || ($0.exists && isOn($0.path).wrappedValue) }
                FolderDisclosure(node: node, opened: $opened, ticked: ticked.count)
            }
        }
        .padding(.horizontal, 6)
        .frame(height: CategoryMapPicker.rowHeight)
    }
}

/// Where low-confidence notes go: a button naming the folder, which opens
/// the folder tree in a popover.
struct FallbackFolderPicker: View {
    let paths: [String]
    @Binding var selection: String
    @Environment(\.appLanguage) private var appLanguage
    @State private var showing = false

    var body: some View {
        Button { showing = true } label: {
            HStack(spacing: 6) {
                Text(verbatim: selectionLabel).lineLimit(1).truncationMode(.middle)
                Image(systemName: "chevron.up.chevron.down").font(.caption)
            }
        }
        .popover(isPresented: $showing, arrowEdge: .trailing) {
            FallbackFolderTree(paths: paths, selection: selection) { path in
                selection = path
                showing = false
            }
        }
    }

    private var selectionLabel: String {
        guard selection == FallbackFolderTree.inbox else { return selection }
        return (paths.contains(FallbackFolderTree.inbox) ? "待归类" : "新建“待归类”").localizedDisplay(for: appLanguage)
    }
}

/// The folders low-confidence notes may go to, as the same ink tree as
/// "Move to…".  待归类 leads, marked new while setup has yet to create it;
/// the current pick is ringed in orange pencil, and one click takes a folder.
struct FallbackFolderTree: View {
    let paths: [String]
    let selection: String
    let onPick: (String) -> Void
    @Environment(\.appLanguage) private var appLanguage
    @State private var opened: Set<String>

    static let inbox = "待归类"

    init(paths: [String], selection: String, onPick: @escaping (String) -> Void) {
        self.paths = paths
        self.selection = selection
        self.onPick = onPick
        // The pick shows ringed even when it sits deep in the tree.
        _opened = State(initialValue: CategoryMap.ancestors(of: selection))
    }

    var body: some View {
        let isInbox = { (path: String) in path == Self.inbox || path.hasPrefix(Self.inbox + "/") }
        VStack(alignment: .leading, spacing: 0) {
            VStack(alignment: .leading, spacing: 4) {
                Text("低置信度内容写入".localizedDisplay(for: appLanguage)).font(.headline)
                Text("模型拿不准该归到哪个目录时，笔记写到这里。".localizedDisplay(for: appLanguage))
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
            .padding([.horizontal, .top], 16)
            .padding(.bottom, 10)
            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: 12) {
                        if !paths.contains(Self.inbox) {
                            row(CategoryMap.Node(name: Self.inbox, path: Self.inbox, exists: false, isNew: true), isRoot: true)
                        }
                        CategoryTree(map: CategoryMap(paths: paths.filter(isInbox) + paths.filter { !isInbox($0) }), opened: opened) { node, isRoot in
                            row(node, isRoot: isRoot)
                        }
                    }
                    .padding(.horizontal, 16)
                    .padding(.vertical, 6)
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .frame(maxHeight: 440)
                .fixedSize(horizontal: false, vertical: true)
                .onAppear { proxy.scrollTo(selection, anchor: .center) }
            }
            .padding(.bottom, 10)
        }
        .frame(width: 360)
    }

    private func row(_ node: CategoryMap.Node, isRoot: Bool) -> some View {
        CategoryMapRow(
            node: node,
            isRoot: isRoot,
            isCurrent: false,
            isPickable: node.isPickable,
            isPicked: node.path == selection,
            opened: $opened
        ) {
            if node.isPickable { onPick(node.path) }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .id(node.path)
    }
}

/// The whole row ticks a pencil box at its end; an unticked row fades.
struct InkCheckboxToggleStyle: ToggleStyle {
    func makeBody(configuration: Configuration) -> some View {
        Button { configuration.isOn.toggle() } label: {
            HStack(spacing: 8) {
                configuration.label.opacity(configuration.isOn ? 1 : 0.55)
                Spacer(minLength: 8)
                InkCheckbox(isOn: configuration.isOn)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityAddTraits(configuration.isOn ? .isSelected : [])
    }
}

/// A small pencil box with an ink tick that draws itself in when ticked,
/// running a little past the box the way a quick hand does.
struct InkCheckbox: View {
    let isOn: Bool
    var size: CGFloat = 14

    var body: some View {
        ZStack {
            SketchShape { rect in
                HandDrawn.roundedRect(rect.insetBy(dx: 1, dy: 1), radius: 3, wobble: 0.4, seed: 51, spacing: 4)
            }
            .stroke(Theme.ink.opacity(0.45), style: StrokeStyle(lineWidth: 1.2, lineCap: .round, lineJoin: .round))
            if isOn {
                InkSketch(
                    path: { InkGlyph.mark(.success, in: $0.insetBy(dx: -2, dy: -2).offsetBy(dx: 2, dy: -2)) },
                    lineWidth: 1.6
                )
            }
        }
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }
}
