// The panel: compact, it's the orb alone (tap to talk, the chevron to open); expanded, a HUD: Qwen's name and state,
// the orb, what was said, and the tabs, on dark glass lit in amber (Theme.swift).
import AppKit
import QwenKit
import SwiftUI

struct PanelView: View {
    @ObservedObject var model: AppModel

    var body: some View {
        VStack(spacing: 0) {
            if model.expanded {
                PanelHeader(model: model)
            }
            ZStack(alignment: .topTrailing) {
                OrbView(model: model)
                    .frame(width: model.expanded ? 168 : 180, height: model.expanded ? 168 : 180)
                    .contentShape(Circle())
                    .onTapGesture { model.talk() }
                if !model.expanded {
                    ExpandButton(model: model)
                        .padding(4)
                }
            }
            .frame(maxWidth: .infinity)
            if model.expanded {
                Caption(model: model)
                HUDTabs(model: model)
                    .padding(.horizontal, 12)
                    .padding(.top, 10)
                ScrollView {
                    Group {
                        switch model.tab {
                        case .home: HomeView(model: model)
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
                if !model.problem.isEmpty {
                    ProblemLine(text: model.problem)
                }
            }
        }
        .buttonStyle(HUDButtonStyle())
        .tint(Theme.amber)
        .foregroundStyle(Theme.ink)
        .environment(\.colorScheme, .dark)
        .background(Theme.panel.opacity(0.94), in: RoundedRectangle(cornerRadius: model.expanded ? 6 : 98))
        .overlay(RoundedRectangle(cornerRadius: model.expanded ? 6 : 98).strokeBorder(Theme.line, lineWidth: 1))
        .overlay {
            if model.expanded {
                Brackets(length: 18).stroke(Theme.amber.opacity(0.85), lineWidth: 1.5).padding(3)
            }
        }
    }
}

/// The top line while the panel is open: a status light, Qwen's name, its state, and the chevron.
struct PanelHeader: View {
    @ObservedObject var model: AppModel

    var body: some View {
        HStack(spacing: 8) {
            Circle()
                .fill(model.summary == nil ? Theme.dim : Theme.amber)
                .frame(width: 6, height: 6)
                .shadow(color: Theme.amber.opacity(0.9), radius: 4)
            Text("QWEN").font(Theme.mono(12, .bold)).tracking(3).foregroundStyle(Theme.gold)
            Text(model.orbMode.rawValue).font(Theme.mono(9, .semibold)).tracking(1.5).textCase(.uppercase)
                .foregroundStyle(Theme.dim)
            Spacer()
            ExpandButton(model: model)
        }
        .padding(.horizontal, 14)
        .padding(.top, 12)
    }
}

/// The chevron that opens and closes the tabs.
struct ExpandButton: View {
    @ObservedObject var model: AppModel

    var body: some View {
        Button {
            withAnimation(.easeInOut(duration: 0.2)) { model.expanded.toggle() }
        } label: {
            Image(systemName: model.expanded ? "chevron.down" : "chevron.up")
                .font(.system(size: 11, weight: .bold))
                .foregroundStyle(Theme.amber)
                .frame(width: 22, height: 22)
                .background(Rectangle().fill(Theme.panel.opacity(0.6)))
                .overlay(Rectangle().strokeBorder(Theme.line, lineWidth: 1))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(model.expanded ? "Close the tabs" : "Open the tabs")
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

struct Caption: View {
    @ObservedObject var model: AppModel

    var body: some View {
        VStack(spacing: 4) {
            if !model.heard.isEmpty {
                Text(model.heard).font(Theme.mono(11)).foregroundStyle(Theme.dim).lineLimit(2)
            }
            Text(model.caption.isEmpty ? model.statusLine : model.caption)
                .font(.system(size: 13))
                .foregroundStyle(Theme.ink)
                .multilineTextAlignment(.center)
                .lineLimit(4)
        }
        .padding(.horizontal, 16)
        .frame(maxWidth: .infinity)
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
            HStack {
                TextField("Type to Qwen", text: $form.typed)
                    .hudField()
                    .onSubmit { model.send(form.typed); form.typed = "" }
                Button("Send") { model.send(form.typed); form.typed = "" }
                    .disabled(form.typed.trimmingCharacters(in: .whitespaces).isEmpty)
            }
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

/// What's typed in the Home tab: a message, and answers to projects' questions (an object, not `@State`: see
/// PersonaForm in PersonasView.swift).
final class HomeForm: ObservableObject {
    @Published var typed = ""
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
