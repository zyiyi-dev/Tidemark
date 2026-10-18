import SwiftUI

struct DraftReviewView: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.appLanguage) private var appLanguage
    @State private var editing = false
    let job: Job

    private func binding(_ key: WritableKeyPath<DraftEdits, String>) -> Binding<String> {
        Binding(
            get: { state.draftEdits[job.id]?[keyPath: key] ?? "" },
            set: { state.draftEdits[job.id]?[keyPath: key] = $0 }
        )
    }

    private var draft: JobDraft? { state.jobDrafts[job.id] }
    private var edits: DraftEdits? { state.draftEdits[job.id] }
    private var existingCategoryPaths: Set<String> {
        Set(state.activeWorkspace?.categories.map(\.path) ?? [])
    }
    private var suggestedCategory: String {
        job.details?.categoryCandidate ?? ""
    }
    private var categoryOptions: [String] {
        var paths = existingCategoryPaths
        if let current = edits?.category, !current.isEmpty { paths.insert(current) }
        if !suggestedCategory.isEmpty { paths.insert(suggestedCategory) }
        return paths.sorted()
    }
    private var selectedCreatesSuggested: Bool {
        let selected = edits?.category ?? ""
        return !suggestedCategory.isEmpty
            && selected == suggestedCategory
            && !existingCategoryPaths.contains(suggestedCategory)
    }
    private var contentHints: [String] {
        let fromDraft = draft?.unresolved ?? []
        if !fromDraft.isEmpty { return fromDraft }
        return job.unresolvedWarnings
    }
    private var canSave: Bool {
        job.canCommit && edits != nil && !(edits?.category ?? "").isEmpty && state.canChangeJobs
    }

    private var findings: [ResearchFinding] {
        job.liveResearchFindings(draft: draft)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            if !findings.isEmpty || job.researchState.hasContent {
                ResearchFindingsCard(findings: findings)
            }
            if let edits {
                TextField("笔记标题".localizedDisplay(for: appLanguage), text: binding(\.title))
                    .textFieldStyle(.roundedBorder)
                VStack(alignment: .leading, spacing: 6) {
                    Picker("归档目录".localizedDisplay(for: appLanguage), selection: binding(\.category)) {
                        ForEach(categoryOptions, id: \.self) { path in
                            if path == suggestedCategory && !existingCategoryPaths.contains(path) {
                                Text("创建「{category}」".localizedDisplay(for: appLanguage, ["category": .verbatim(path)])).tag(path)
                            } else {
                                Text(path).tag(path)
                            }
                        }
                    }
                    .pickerStyle(.menu)
                    if selectedCreatesSuggested {
                        Text("保存时将创建该目录。分类提示只出现在这里，不会写入笔记正文。".localizedDisplay(for: appLanguage))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                    }
                }
                if !contentHints.isEmpty {
                    WarningList(title: "内容提示", warnings: contentHints)
                        .contentCard(padding: 10)
                }
                GlassSegmentedControl(values: [false, true], selection: $editing) { isEditing in
                    Text((isEditing ? "编辑正文" : "阅读预览").localizedDisplay(for: appLanguage))
                }
                .accessibilityLabel("草稿显示方式".localizedDisplay(for: appLanguage))
                if editing {
                    TextEditor(text: binding(\.body))
                        .font(.system(.body, design: .monospaced))
                        .frame(minHeight: 380)
                        .accessibilityLabel("草稿正文".localizedDisplay(for: appLanguage))
                    Text("修改仅用于尚未写入的草稿；来源和证据属性由系统保留。".localizedDisplay(for: appLanguage))
                        .font(.caption).foregroundStyle(.secondary)
                } else {
                    DraftMarkdownPreview(markdown: edits.body)
                }
                HStack {
                    Spacer()
                    Button {
                        Task { await saveDraft() }
                    } label: {
                        Text(saveLabel.resolved(appLanguage))
                    }
                    .primaryActionStyle()
                    .disabled(!canSave)
                }
            } else {
                HStack(spacing: 8) {
                    InkSpinner().frame(width: 14, height: 14)
                    Text("正在读取草稿".localizedDisplay(for: appLanguage))
                        .foregroundStyle(.secondary)
                }
                Button("重新读取草稿".localizedDisplay(for: appLanguage)) {
                    Task { await state.loadDraft(job) }
                }
            }
        }
        .contentCard(padding: 14)
        // Clipped to the page like a draft handed over for a look.
        .overlay(alignment: .topTrailing) {
            PaperClip().offset(x: -28, y: -14)
        }
        .disabled(state.committingJobIDs.contains(job.id))
    }

    private var saveLabel: AppText {
        if selectedCreatesSuggested {
            return .localized("创建“{category}”并保存", ["category": .verbatim(suggestedCategory)])
        }
        return "保存笔记"
    }

    private func saveDraft() async {
        guard let edits else { return }
        if selectedCreatesSuggested {
            await state.commitDraftWithSuggestedCategory(job, title: edits.title)
        } else {
            await state.commitDraft(job, title: edits.title, category: edits.category)
        }
    }
}

/// Caption-titled list of unresolved warnings.
struct WarningList: View {
    let title: String
    let warnings: [String]
    @Environment(\.appLanguage) private var appLanguage

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title.localizedDisplay(for: appLanguage))
                .font(.caption)
                .foregroundStyle(.secondary)
            ForEach(Array(warnings.enumerated()), id: \.offset) { _, warning in
                InkLabel(warning.localizedDisplay(for: appLanguage), kind: .problem, size: 14)
                    .font(.callout)
                    .foregroundStyle(Theme.warning)
                    .textSelection(.enabled)
            }
        }
    }
}

/// Buttons side by side when they fit, stacked otherwise.
struct GlassButtonRow<Content: View>: View {
    @ViewBuilder let content: Content

    var body: some View {
        ViewThatFits(in: .horizontal) {
            HStack(spacing: 9) { content }
            VStack(alignment: .leading, spacing: 9) { content }
        }
        .buttonStyle(.glass)
    }
}

struct ResearchStatusCard: View {
    @Environment(\.appLanguage) private var appLanguage
    let state: ResearchState

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                SearchingDoodle(isLive: state.isActiveResearch)
                if !state.providerLabel.isEmpty {
                    Text(state.providerLabel.localizedDisplay(for: appLanguage))
                }
                if !state.statusLabel.isEmpty {
                    Text(state.statusLabel.localizedDisplay(for: appLanguage))
                }
                Spacer(minLength: 8)
            }
            .font(.caption.weight(.semibold))
            HStack(spacing: 10) {
                Text("搜索 {count}".localizedDisplay(for: appLanguage, ["count": .number(state.searchCount)]))
                Text("读页 {count}".localizedDisplay(for: appLanguage, ["count": .number(state.readCount)]))
                if state.elapsedSeconds > 0 {
                    Text("检索耗时 {duration}".localizedDisplay(
                        for: appLanguage, ["duration": .verbatim(AppLocalization.duration(state.elapsedSeconds, language: appLanguage))]
                    ))
                }
            }
            .font(Theme.numeric())
            .foregroundStyle(.secondary)
            if !state.currentQuery.isEmpty {
                Text("当前：{query}".localizedDisplay(for: appLanguage, ["query": .verbatim(state.currentQuery)]))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .textSelection(.enabled)
            }
            if let stopReason = state.stopReason {
                Text("原因：{reason}".localizedDisplay(for: appLanguage, ["reason": stopReason]))
                    .font(.caption)
                    .foregroundStyle(Theme.warning)
                    .textSelection(.enabled)
            }
        }
        .contentCard()
        .accessibilityElement(children: .combine)
        .accessibilityLabel("检索状态".localizedDisplay(for: appLanguage))
    }
}

struct ResearchActionBar: View {
    @EnvironmentObject private var state: AppState
    @Environment(\.appLanguage) private var appLanguage
    let job: Job

    var body: some View {
        if job.canStopResearch || job.canControlPausedResearch || job.canRefreshResearch {
            GlassButtonRow { buttons }
        }
    }

    @ViewBuilder private var buttons: some View {
        if job.canStopResearch {
            Button(
                (state.hasDraft(for: job)
                    ? "停止检索并保留草稿"
                    : "停止检索并生成草稿"
                ).localizedDisplay(for: appLanguage)
            ) {
                Task { await state.controlResearch(job, action: .finish) }
            }
        }
        if job.canControlPausedResearch {
            Menu("继续检索".localizedDisplay(for: appLanguage)) {
                Button("继续当前服务".localizedDisplay(for: appLanguage)) {
                    Task { await state.controlResearch(job, action: .resume) }
                }
                Button("使用百炼搜索继续".localizedDisplay(for: appLanguage)) {
                    Task { await state.controlResearch(job, action: .resume, provider: .bailian) }
                }
                if state.savedCredentials.firecrawlKey {
                    Button("使用 Firecrawl 继续".localizedDisplay(for: appLanguage)) {
                        Task { await state.controlResearch(job, action: .resume, provider: .firecrawl) }
                    }
                }
            }
            Button(
                (state.hasDraft(for: job)
                    ? "结束检索并保留草稿"
                    : "生成草稿"
                ).localizedDisplay(for: appLanguage)
            ) {
                Task { await state.controlResearch(job, action: .finish) }
            }
        }
        if job.canRefreshResearch {
            Button("重新核实".localizedDisplay(for: appLanguage)) {
                Task { await state.controlResearch(job, action: .refresh) }
            }
        }
    }
}

struct ResearchFindingsCard: View {
    @Environment(\.appLanguage) private var appLanguage
    let findings: [ResearchFinding]
    @State private var expanded = false

    var body: some View {
        DisclosureGroup(isExpanded: $expanded) {
            if findings.isEmpty {
                Text("暂无检索证据".localizedDisplay(for: appLanguage))
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .padding(.top, 4)
            } else {
                VStack(alignment: .leading, spacing: 10) {
                    ForEach(Array(findings.enumerated()), id: \.offset) { _, item in
                        VStack(alignment: .leading, spacing: 4) {
                            HStack(alignment: .firstTextBaseline, spacing: 8) {
                                Text(item.query.isEmpty ? "核实项".localizedDisplay(for: appLanguage) : item.query)
                                    .font(.callout.weight(.medium))
                                    .textSelection(.enabled)
                                Spacer(minLength: 8)
                                if !item.statusLabel.isEmpty {
                                    Text(item.statusLabel.localizedDisplay(for: appLanguage))
                                        .font(.caption)
                                        .foregroundStyle(statusColor(item.status))
                                        .inkStamp(statusColor(item.status))
                                }
                            }
                            if !item.summary.isEmpty {
                                Text(item.summary)
                                    .font(.callout)
                                    .foregroundStyle(.secondary)
                                    .textSelection(.enabled)
                            }
                            ForEach(Array(item.sources.enumerated()), id: \.offset) { _, source in
                                if let url = source.link {
                                    Link(destination: url) {
                                        InkLinkLabel(title: source.displayTitle)
                                            .font(.caption)
                                            .lineLimit(1)
                                    }
                                } else if !source.displayTitle.isEmpty {
                                    Text(source.displayTitle)
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                        .textSelection(.enabled)
                                }
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                    }
                }
                .padding(.top, 6)
            }
        } label: {
            Text(
                findings.isEmpty
                    ? "检索证据".localizedDisplay(for: appLanguage)
                    : "检索证据（{count}）".localizedDisplay(for: appLanguage, ["count": .number(findings.count)])
            )
            .font(.caption.weight(.semibold))
        }
        .contentCard()
        .accessibilityElement(children: .contain)
        .accessibilityLabel("检索证据".localizedDisplay(for: appLanguage))
    }

    private func statusColor(_ status: String) -> Color {
        switch status {
        case "verified": Theme.positive
        case "conflicted": Theme.warning
        default: Theme.muted
        }
    }
}

struct DraftMarkdownPreview: View {
    let markdown: String
    @Environment(\.appLanguage) private var appLanguage

    private enum Kind {
        case prose
        case code
        case mermaid
        case table
        case callout
    }

    private struct Block: Identifiable {
        let id: Int
        let kind: Kind
        let text: String
    }

    private var blocks: [Block] {
        var result: [Block] = []
        var lines: [String] = []
        var fence: String?
        var fenceLanguage = ""
        func flush(as kind: Kind) {
            guard !lines.isEmpty else { return }
            result.append(Block(id: result.count, kind: kind, text: lines.joined(separator: "\n")))
            lines.removeAll()
        }
        func flushProse() {
            guard !lines.isEmpty else { return }
            let trimmedLines = lines.map { $0.trimmingCharacters(in: .whitespaces) }
            if trimmedLines.allSatisfy({ $0.hasPrefix(">") }) {
                flush(as: .callout)
            } else if trimmedLines.contains(where: { $0.hasPrefix("|") }) {
                flush(as: .table)
            } else {
                flush(as: .prose)
            }
        }
        for line in markdown.components(separatedBy: "\n") {
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.hasPrefix("```") || trimmed.hasPrefix("~~~") {
                if let opening = fence {
                    if trimmed.hasPrefix(opening) {
                        flush(as: fenceLanguage == "mermaid" ? .mermaid : .code)
                        fence = nil
                    } else { lines.append(line) }
                } else {
                    flushProse()
                    fence = String(trimmed.prefix(3))
                    fenceLanguage = trimmed.dropFirst(3).split(separator: " ").first?.lowercased() ?? ""
                }
            } else if fence != nil {
                lines.append(line)
            } else if trimmed.isEmpty {
                flushProse()
            } else {
                lines.append(line)
            }
        }
        if fence != nil { flush(as: .code) } else { flushProse() }
        return result
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            ForEach(blocks) { block in
                switch block.kind {
                case .code:
                    codeWell(block.text)
                case .mermaid:
                    MermaidCard(source: block.text)
                case .table:
                    if let table = Self.table(block.text) {
                        tableView(table, seed: block.id)
                    } else {
                        codeWell(block.text)
                    }
                case .callout:
                    callout(Self.parsedCallout(block.text))
                case .prose:
                    prose(block.text)
                }
            }
        }
        .textSelection(.enabled)
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func codeWell(_ text: String) -> some View {
        Text(text)
            .font(.system(.callout, design: .monospaced))
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(10)
            .background(Theme.codeFill, in: RoundedRectangle(cornerRadius: Theme.insetCornerRadius, style: .continuous))
    }

    // MARK: Tables

    struct Table: Equatable {
        enum Alignment: Equatable { case leading, center, trailing }
        var header: [String]
        var alignments: [Alignment]
        var rows: [[String]]
    }

    /// A pipe table: header row, `|---|` delimiter row, then body rows padded
    /// or cut to the header's width. Nil when the block is not one, so it
    /// falls back to showing the raw text.
    static func table(_ text: String) -> Table? {
        let lines = text.components(separatedBy: "\n")
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .filter { !$0.isEmpty }
        guard lines.count >= 2, lines.allSatisfy({ $0.contains("|") }) else { return nil }
        let header = tableCells(lines[0])
        let delimiter = tableCells(lines[1])
        guard delimiter.count == header.count else { return nil }
        var alignments: [Table.Alignment] = []
        for cell in delimiter {
            let dashes = cell.trimmingCharacters(in: CharacterSet(charactersIn: ":"))
            guard !dashes.isEmpty, dashes.allSatisfy({ $0 == "-" }) else { return nil }
            switch (cell.hasPrefix(":"), cell.hasSuffix(":")) {
            case (true, true): alignments.append(.center)
            case (false, true): alignments.append(.trailing)
            default: alignments.append(.leading)
            }
        }
        let rows = lines.dropFirst(2).map { line in
            let cells = tableCells(line).prefix(header.count)
            return Array(cells) + Array(repeating: "", count: header.count - cells.count)
        }
        return Table(header: header, alignments: alignments, rows: rows)
    }

    /// The cells of one table row; outer pipes are optional and `\|` stays
    /// inside its cell as a literal pipe.
    static func tableCells(_ line: String) -> [String] {
        var row = Substring(line.trimmingCharacters(in: .whitespaces))
        if row.hasPrefix("|") { row = row.dropFirst() }
        if row.hasSuffix("|"), !row.hasSuffix("\\|") { row = row.dropLast() }
        var cells: [String] = []
        var cell = ""
        for character in row {
            if character == "|", cell.hasSuffix("\\") {
                cell.removeLast()
                cell.append(character)
            } else if character == "|" {
                cells.append(cell)
                cell = ""
            } else {
                cell.append(character)
            }
        }
        cells.append(cell)
        return cells.map { $0.trimmingCharacters(in: .whitespaces) }
    }

    /// Fits the reading column when it can; a wider table scrolls sideways
    /// instead of pushing the column out.
    private func tableView(_ table: Table, seed: Int) -> some View {
        ViewThatFits(in: .horizontal) {
            tableGrid(table, seed: seed)
            ScrollView(.horizontal) { tableGrid(table, seed: seed) }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func tableGrid(_ table: Table, seed: Int) -> some View {
        Grid(alignment: .leading, horizontalSpacing: 18, verticalSpacing: 6) {
            GridRow {
                ForEach(Array(table.header.enumerated()), id: \.offset) { column, text in
                    tableCell(text, alignment: table.alignments[column], header: true)
                        .gridColumnAlignment(horizontalAlignment(table.alignments[column]))
                }
            }
            HandDrawnRule(color: Theme.ink.opacity(0.4), seed: seed * 31)
                .frame(height: 4)
            ForEach(Array(table.rows.enumerated()), id: \.offset) { index, row in
                GridRow {
                    ForEach(Array(row.enumerated()), id: \.offset) { column, text in
                        tableCell(text, alignment: table.alignments[column], header: false)
                    }
                }
                if index < table.rows.count - 1 {
                    HandDrawnRule(seed: seed * 31 + index + 1)
                        .frame(height: 4)
                }
            }
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 10)
        .background(Theme.codeFill, in: RoundedRectangle(cornerRadius: Theme.insetCornerRadius, style: .continuous))
    }

    private func tableCell(_ text: String, alignment: Table.Alignment, header: Bool) -> some View {
        Text(markdownText(text))
            .font(header ? .callout.weight(.semibold) : .callout)
            .multilineTextAlignment(textAlignment(alignment))
            .fixedSize(horizontal: false, vertical: true)
            .frame(maxWidth: Theme.tableCellMaxWidth, alignment: Alignment(horizontal: horizontalAlignment(alignment), vertical: .center))
    }

    private func horizontalAlignment(_ alignment: Table.Alignment) -> HorizontalAlignment {
        switch alignment {
        case .leading: .leading
        case .center: .center
        case .trailing: .trailing
        }
    }

    private func textAlignment(_ alignment: Table.Alignment) -> TextAlignment {
        switch alignment {
        case .leading: .leading
        case .center: .center
        case .trailing: .trailing
        }
    }

    // MARK: Mermaid

    enum MermaidKind: Equatable { case flowchart, mindmap, sequence, timeline, other }

    /// Named from the diagram's opening keyword, skipping `%%` comments and
    /// directives.
    static func mermaidKind(_ source: String) -> MermaidKind {
        let opening = source.components(separatedBy: "\n")
            .map { $0.trimmingCharacters(in: .whitespaces) }
            .first { !$0.isEmpty && !$0.hasPrefix("%%") } ?? ""
        switch opening.split(whereSeparator: \.isWhitespace).first ?? "" {
        case "flowchart", "graph": return .flowchart
        case "mindmap": return .mindmap
        case "sequenceDiagram": return .sequence
        case "timeline": return .timeline
        default: return .other
        }
    }

    /// A diagram the preview cannot draw: named for what Obsidian will show,
    /// with its source kept faint and folded to a few lines.
    private struct MermaidCard: View {
        let source: String
        @Environment(\.appLanguage) private var appLanguage
        @State private var showsSource = false
        private static let foldedLines = 3

        private var title: String {
            switch DraftMarkdownPreview.mermaidKind(source) {
            case .flowchart: "流程图 · 在 Obsidian 中显示为图"
            case .mindmap: "思维导图 · 在 Obsidian 中显示为图"
            case .sequence: "时序图 · 在 Obsidian 中显示为图"
            case .timeline: "时间线 · 在 Obsidian 中显示为图"
            case .other: "图表 · 在 Obsidian 中显示为图"
            }
        }

        var body: some View {
            VStack(alignment: .leading, spacing: 8) {
                HStack(alignment: .firstTextBaseline) {
                    Text(title.localizedDisplay(for: appLanguage))
                        .font(.caption.weight(.semibold))
                        .foregroundStyle(.secondary)
                    Spacer(minLength: 8)
                    if source.components(separatedBy: "\n").count > Self.foldedLines {
                        Button((showsSource ? "收起源码" : "查看源码").localizedDisplay(for: appLanguage)) {
                            showsSource.toggle()
                        }
                        .buttonStyle(.plain)
                        .font(.caption)
                        .foregroundStyle(Theme.muted)
                    }
                }
                HandDrawnRule(seed: source.count)
                    .frame(height: 4)
                Text(source)
                    .font(.system(.caption, design: .monospaced))
                    .foregroundStyle(.tertiary)
                    .lineLimit(showsSource ? nil : Self.foldedLines)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(10)
            .background(Theme.codeFill, in: RoundedRectangle(cornerRadius: Theme.insetCornerRadius, style: .continuous))
        }
    }

    // MARK: Callouts

    struct ParsedCallout: Equatable {
        var kind: String
        var title: String
        var body: String
    }

    /// Unverified claims and quality notes (`warning`, `caution`) are set
    /// apart in the warning colour; every other kind stays in ink.
    enum CalloutTone: Equatable { case ink, warning }

    static func calloutTone(_ kind: String) -> CalloutTone {
        switch kind.lowercased() {
        case "warning", "caution", "attention": .warning
        default: .ink
        }
    }

    private func callout(_ parsed: ParsedCallout) -> some View {
        let header = parsed.title.isEmpty ? localizedCalloutKind(parsed.kind) : parsed.title
        let tint = Self.calloutTone(parsed.kind) == .warning ? Theme.warning : Theme.running
        return VStack(alignment: .leading, spacing: 6) {
            if !header.isEmpty {
                Text(header)
                    .font(.caption.weight(.semibold))
                    .foregroundStyle(Self.calloutTone(parsed.kind) == .warning ? Theme.warning : Theme.muted)
            }
            if !parsed.body.isEmpty {
                Text(markdownText(parsed.body))
                    .font(.body)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.vertical, 10)
        .padding(.leading, 14)
        .padding(.trailing, 10)
        .background(Theme.calloutFill, in: RoundedRectangle(cornerRadius: Theme.insetCornerRadius, style: .continuous))
        .overlay(alignment: .leading) {
            RoundedRectangle(cornerRadius: 1.5)
                .fill(tint)
                .frame(width: 3)
                .padding(.vertical, 8)
                .padding(.leading, 5)
        }
    }

    private func prose(_ text: String) -> some View {
        VStack(alignment: .leading, spacing: 5) {
            ForEach(Array(proseSegments(text).enumerated()), id: \.offset) { _, segment in
                Text(markdownText(segment.text))
                    .font(headingFont(segment.heading))
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.top, segment.heading == 0 ? 0 : segment.heading <= 2 ? 10 : 5)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
    }

    private func headingFont(_ level: Int) -> Font {
        switch level {
        case 0: .body
        case 1: .title2.weight(.semibold)
        case 2: .title3.weight(.semibold)
        default: .headline
        }
    }

    private struct ProseSegment {
        var heading: Int
        var text: String
    }

    private func proseSegments(_ text: String) -> [ProseSegment] {
        var segments: [ProseSegment] = []
        var body: [String] = []
        func flushBody() {
            guard !body.isEmpty else { return }
            segments.append(ProseSegment(heading: 0, text: body.joined(separator: "\n")))
            body.removeAll()
        }
        for line in text.components(separatedBy: "\n") {
            let level = line.prefix(while: { $0 == "#" }).count
            if (1...6).contains(level), line.dropFirst(level).hasPrefix(" ") {
                flushBody()
                segments.append(ProseSegment(heading: level, text: String(line.dropFirst(level + 1))))
            } else {
                body.append(line)
            }
        }
        flushBody()
        return segments
    }

    private func markdownText(_ text: String) -> AttributedString {
        let bulleted = text.components(separatedBy: "\n").map(Self.bulletLine).joined(separator: "\n")
        return (try? AttributedString(
            markdown: bulleted,
            options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace)
        )) ?? AttributedString(bulleted)
    }

    /// Inline-only parsing leaves list markers as typed; "- item" becomes
    /// "• item", keeping its indent so nested items still step in.
    static func bulletLine(_ line: String) -> String {
        let indent = line.prefix(while: { $0 == " " || $0 == "\t" })
        let rest = line.dropFirst(indent.count)
        guard let marker = rest.first, "-*+".contains(marker), rest.dropFirst().hasPrefix(" ") else { return line }
        return indent + "• " + rest.dropFirst(2)
    }

    /// The `[!kind]` marker of an Obsidian callout line, and what follows it.
    private static func calloutMarker(in line: String) -> (kind: String, rest: String)? {
        guard let start = line.range(of: "[!"),
              let end = line[start.upperBound...].firstIndex(of: "]") else { return nil }
        return (String(line[start.upperBound..<end]), String(line[line.index(after: end)...]))
    }

    /// A quoted callout block split into its kind, the title written after
    /// the marker (such as "补充") and its body.
    static func parsedCallout(_ text: String) -> ParsedCallout {
        let lines = text.components(separatedBy: "\n").map { line in
            var trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.hasPrefix(">") {
                trimmed = String(trimmed.dropFirst()).trimmingCharacters(in: .whitespaces)
            }
            return trimmed
        }
        let marker = calloutMarker(in: lines.first ?? "")
        let title = marker.map { $0.rest.trimmingCharacters(in: .whitespaces) } ?? lines.first ?? ""
        let body = lines.dropFirst().joined(separator: "\n")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return ParsedCallout(kind: marker?.kind ?? "", title: title, body: body)
    }

    private func localizedCalloutKind(_ kind: String) -> String {
        let key: String
        switch kind.lowercased() {
        case "abstract": key = "摘要"
        case "note": key = "注记"
        case "tip": key = "提示"
        case "warning", "caution": key = "警告"
        case "info": key = "说明"
        case "example": key = "示例"
        case "quote": key = "引用"
        case "success": key = "成功"
        case "failure", "error", "danger": key = "错误"
        case "question": key = "问题"
        case "todo": key = "待办"
        default: return kind
        }
        return key.localizedDisplay(for: appLanguage)
    }
}
