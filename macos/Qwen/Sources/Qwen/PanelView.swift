// The panel: closed, it's the orb alone (click it to open the panel, hold it to move it); open, a HUD: the orb
// where it was, Qwen's name, state, and words beside it, and the tabs, on dark glass lit in amber (Theme.swift).
import AppKit
import QwenKit
import SwiftUI

struct PanelView: View {
    @ObservedObject var model: AppModel

    var body: some View {
        if model.expanded {
            ExpandedPanel(model: model)
        } else {
            OrbButton(model: model, side: model.orbSide * 180 / 196)  // the persona's size (decision 59)
                .frame(width: model.orbSide, height: model.orbSide)
        }
    }
}

/// The panel while it's open: the orb stays where it was, in its corner, and the tabs open away from it.
struct ExpandedPanel: View {
    @ObservedObject var model: AppModel
    @StateObject private var chatForm = ChatForm()  // not @State: see PersonaForm in PersonasView.swift

    private var atBottom: Bool { model.corner == .bottomLeft || model.corner == .bottomRight }

    var body: some View {
        VStack(spacing: 0) {
            if !atBottom {
                OrbRow(model: model)
            }
            HUDTabs(model: model)
                .padding(.horizontal, 12)
                .padding(.top, atBottom ? 14 : 2)
            ScrollViewReader { scroller in
                ScrollView {
                    Group {
                        switch model.tab {
                        case .home: HomeView(model: model)
                        case .chat: ChatView(model: model)
                        case .rules: RulesView(model: model)
                        case .plugins: PluginsView(model: model)
                        case .devices: DevicesView(model: model)
                        case .personas: PersonasView(model: model)
                        }
                    }
                    .padding(.horizontal, 14)
                    .padding(.vertical, 12)
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .onChange(of: model.tab) { _, tab in model.refresh(tab) }
                .onChange(of: model.chat?.version) { _, _ in follow(scroller) }  // the newest message in view
                .onChange(of: model.heard) { _, _ in follow(scroller) }
            }
            if model.tab == .chat {  // under the transcript, staying put while it scrolls
                ChatInput(model: model, form: chatForm)
            }
            if !model.problem.isEmpty {
                ProblemLine(text: model.problem)
            }
            if atBottom {
                OrbRow(model: model)
            }
        }
        .buttonStyle(HUDButtonStyle())
        .tint(Theme.amber)
        .foregroundStyle(Theme.ink)
        .environment(\.colorScheme, .dark)
        .frame(maxWidth: .infinity, maxHeight: .infinity)  // exactly the window the controller sized (QwenApp.swift)
        .background(Theme.panel.opacity(0.94), in: RoundedRectangle(cornerRadius: 6))
        .overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(Theme.line, lineWidth: 1))
        .overlay(Brackets(length: 18).stroke(Theme.amber.opacity(0.85), lineWidth: 1.5).padding(3))
    }

    private func follow(_ scroller: ScrollViewProxy) {
        guard model.tab == .chat else { return }
        withAnimation(.easeOut(duration: 0.15)) {
            scroller.scrollTo(ChatView.end, anchor: .bottom)
        }
    }
}

/// The orb on its corner's side, exactly where it sits when the panel is closed, with Qwen's name, state, and words
/// beside it.
struct OrbRow: View {
    @ObservedObject var model: AppModel

    private var atRight: Bool { model.corner == .topRight || model.corner == .bottomRight }

    var body: some View {
        HStack(spacing: 0) {
            if atRight {
                StatusColumn(model: model, trailing: true)
                OrbButton(model: model)
                    .frame(width: 196, height: 196)
            } else {
                OrbButton(model: model)
                    .frame(width: 196, height: 196)
                StatusColumn(model: model, trailing: false)
            }
        }
    }
}

struct StatusColumn: View {
    @ObservedObject var model: AppModel
    let trailing: Bool

    var body: some View {
        VStack(alignment: trailing ? .trailing : .leading, spacing: 6) {
            HStack(spacing: 6) {
                Circle()
                    .fill(model.summary == nil ? Theme.dim : Theme.amber)
                    .frame(width: 6, height: 6)
                    .shadow(color: Theme.amber.opacity(0.9), radius: 4)
                Text("QWEN").font(Theme.mono(12, .bold)).tracking(3).foregroundStyle(Theme.gold)
                Text(model.orbMode.rawValue).font(Theme.mono(9, .semibold)).tracking(1.5).textCase(.uppercase)
                    .foregroundStyle(Theme.dim)
            }
            // What you said, as Qwen heard it, so you can check it came through; Qwen's own words are in the
            // Chat tab only (decision 61).
            if !model.heard.isEmpty {
                Text(model.heard)
                    .font(.system(size: 12))
                    .foregroundStyle(Theme.ink)
                    .multilineTextAlignment(trailing ? .trailing : .leading)
                    .lineLimit(5)
            }
            Text(model.statusLine)
                .font(Theme.mono(10))
                .foregroundStyle(Theme.dim)
                .multilineTextAlignment(trailing ? .trailing : .leading)
                .lineLimit(2)
            Button("Talk") { model.talk() }
                .controlSize(.small)
        }
        .padding(.horizontal, 12)
        .frame(maxWidth: .infinity, alignment: trailing ? .trailing : .leading)
    }
}

/// The orb as a control: click it to open or close the panel; hold it, or drag it, to move it to another corner.
/// The mouse is AppKit's (OrbHitView), so a click lands even while the panel isn't the key window.
struct OrbButton: View {
    @ObservedObject var model: AppModel
    var side: CGFloat = 180

    var body: some View {
        OrbView(model: model, onClick: { toggle() }, onMove: { phase in model.onMove?(phase) })
            .frame(width: side, height: side)
            .background(Circle().fill(Color.black.opacity(0.012)))  // nearly invisible, but it takes the clicks
    }

    private func toggle() {
        withAnimation(.easeInOut(duration: 0.2)) {
            model.expanded.toggle()
        }
    }
}

/// The tabs, as a row of HUD keys: the open one lit, with an amber line under it.
struct HUDTabs: View {
    @ObservedObject var model: AppModel

    var body: some View {
        HStack(spacing: 3) {
            ForEach(Tab.allCases, id: \.self) { tab in
                HUDTab(tab: tab, selected: model.tab == tab) { model.tab = tab }
            }
        }
    }
}

struct HUDTab: View {
    let tab: Tab
    let selected: Bool
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            VStack(spacing: 3) {
                Image(systemName: tab.symbol).font(.system(size: 13, weight: .medium))
                Text(tab.rawValue).font(Theme.mono(8.5, .semibold)).tracking(1).textCase(.uppercase)
            }
            .foregroundStyle(selected ? Theme.gold : Theme.dim)
            .frame(maxWidth: .infinity)
            .padding(.vertical, 6)
            .background(Rectangle().fill(selected ? Theme.amber.opacity(0.14) : Color.clear))
            .overlay(alignment: .bottom) {
                Rectangle().fill(selected ? Theme.amber : Theme.line).frame(height: selected ? 2 : 1)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(tab.rawValue)
    }
}

/// What went wrong, under the tabs, until it's put right.
struct ProblemLine: View {
    let text: String

    var body: some View {
        HStack(alignment: .top, spacing: 6) {
            Image(systemName: "exclamationmark.triangle").font(.system(size: 10, weight: .bold))
            Text(text).font(.caption).fixedSize(horizontal: false, vertical: true)
        }
        .foregroundStyle(Theme.ember)
        .padding(.horizontal, 14)
        .padding(.bottom, 10)
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

struct HomeView: View {
    @ObservedObject var model: AppModel
    @StateObject private var form = HomeForm()  // not @State: see PersonaForm in PersonasView.swift

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            if let summary = model.summary {
                ForEach(summary.approvals) { approval in
                    Card(tint: Theme.gold) {
                        Text(approval.title.prefix(1).capitalized + approval.title.dropFirst()).font(.headline)
                        Text(approval.detail).font(.caption).foregroundStyle(Theme.dim).textSelection(.enabled)
                        HStack {
                            Button("Approve") { model.decide(approval.id, approved: true) }.keyboardShortcut(.defaultAction)
                            Button("Decline", role: .destructive) { model.decide(approval.id, approved: false) }
                        }
                    }
                }
                ForEach(summary.projects.filter { $0.status == "waiting" }) { project in
                    Card(tint: Theme.gold) {
                        Text(project.title).font(.headline)
                        Text(project.question).font(.callout)
                        HStack {
                            TextField("Your answer", text: Binding(get: { form.answers[project.id, default: ""] },
                                                                   set: { form.answers[project.id] = $0 }))
                                .hudField()
                            Button("Answer") {
                                model.answer(project.id, form.answers[project.id, default: ""])
                                form.answers[project.id] = ""
                            }
                        }
                    }
                }
                SectionTitle("Projects")
                if summary.projects.isEmpty {
                    Text("None yet. Tell Qwen what to build.").font(.callout).foregroundStyle(Theme.dim)
                }
                ForEach(summary.projects) { project in
                    ProjectRow(model: model, project: project)
                }
                SectionTitle("Cores")
                ForEach(summary.models.roles.keys.sorted(), id: \.self) { key in
                    if let role = summary.models.roles[key] {
                        RoleRow(role: role)
                    }
                }
                Text("\(summary.models.usedGb, specifier: "%.0f") of \(summary.models.budgetGb, specifier: "%.0f") GB")
                    .font(Theme.mono(9)).foregroundStyle(Theme.dim)
            } else {
                Text("Qwen's core is starting...").foregroundStyle(Theme.dim)
            }
        }
    }
}

/// What's typed in the Home tab: answers to projects' questions (an object, not `@State`: see PersonaForm in
/// PersonasView.swift). Messages to Qwen are typed in the Chat tab (ChatInput).
final class HomeForm: ObservableObject {
    @Published var answers: [String: String] = [:]
}

struct RoleRow: View {
    let role: RoleStatus

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack {
                Circle().fill(role.state == "loaded" ? Theme.amber : role.state == "loading" ? Theme.gold : Theme.dim)
                    .frame(width: 7, height: 7)
                Text(role.title).font(Theme.mono(11))
                Spacer()
                Text(role.engine.map { "\(role.state) · \($0)" } ?? role.state).font(Theme.mono(10))
                    .foregroundStyle(Theme.dim)
            }
            if !role.problem.isEmpty {
                Text(role.problem).font(.caption2).foregroundStyle(Theme.ember)
            }
        }
    }
}

struct ProjectRow: View {
    @ObservedObject var model: AppModel
    let project: ProjectInfo

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack {
                Text(project.title).font(.callout.weight(.medium))
                Spacer()
                Menu {
                    if project.paused {
                        Button("Resume") { model.project(project.id, "resume") }
                    } else if ["queued", "designing", "planning", "building"].contains(project.status) {
                        Button("Pause") { model.project(project.id, "pause") }
                    }
                    if ["designing", "planning", "building"].contains(project.status) {
                        Button("Watch Qwen work") { model.openWorkspace() }
                    }
                    if !["done", "cancelled"].contains(project.status) {
                        Button("Cancel project", role: .destructive) { model.project(project.id, "cancel") }
                    }
                    if !project.deliveredTo.isEmpty {
                        Button("Show in Finder") {
                            NSWorkspace.shared.selectFile(nil, inFileViewerRootedAtPath: project.deliveredTo)
                        }
                    }
                } label: {
                    Image(systemName: "ellipsis.circle").foregroundStyle(Theme.amber)
                }
                .menuStyle(.borderlessButton)
                .fixedSize()
            }
            if project.total > 0 {
                ProgressView(value: Double(project.done), total: Double(project.total))
            }
            Text(project.paused ? "Paused" : (project.phase.isEmpty ? project.status.capitalized : project.phase))
                .font(Theme.mono(10)).foregroundStyle(Theme.dim)
        }
        .padding(10)
        .background(Rectangle().fill(Theme.well))
        .overlay(Rectangle().strokeBorder(Theme.line, lineWidth: 1))
    }
}
