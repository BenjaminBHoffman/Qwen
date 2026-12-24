// The panel: compact, it's the orb alone (tap to talk, the chevron to open); expanded, the orb sits above the tabs.
import AppKit
import QwenKit
import SwiftUI

struct PanelView: View {
    @ObservedObject var model: AppModel

    var body: some View {
        VStack(spacing: 0) {
            ZStack(alignment: .topTrailing) {
                OrbView(model: model)
                    .frame(width: model.expanded ? 150 : 170, height: model.expanded ? 150 : 170)
                    .contentShape(Circle())
                    .onTapGesture { model.talk() }
                Button {
                    withAnimation(.easeInOut(duration: 0.2)) { model.expanded.toggle() }
                } label: {
                    Image(systemName: model.expanded ? "chevron.down.circle.fill" : "chevron.up.circle.fill")
                        .font(.system(size: 16))
                        .foregroundStyle(.secondary)
                }
                .buttonStyle(.plain)
                .accessibilityLabel(model.expanded ? "Close the tabs" : "Open the tabs")
                .padding(8)
            }
            .frame(maxWidth: .infinity)
            if model.expanded {
                Caption(model: model)
                Picker("", selection: $model.tab) {
                    ForEach(Tab.allCases, id: \.self) { tab in
                        Label(tab.rawValue, systemImage: tab.symbol).tag(tab)
                    }
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .padding(.horizontal, 12)
                .padding(.vertical, 8)
                ScrollView {
                    Group {
                        switch model.tab {
                        case .home: HomeView(model: model)
                        case .plugins: PluginsView(model: model)
                        case .devices: DevicesView(model: model)
                        case .personas: PersonasView(model: model)
                        }
                    }
                    .padding(.horizontal, 14)
                    .padding(.bottom, 14)
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .onChange(of: model.tab) { _, tab in model.refresh(tab) }
                if !model.problem.isEmpty {
                    Text(model.problem)
                        .font(.caption)
                        .foregroundStyle(.orange)
                        .padding(.horizontal, 14)
                        .padding(.bottom, 10)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        }
        .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: model.expanded ? 22 : 98))
        .overlay(RoundedRectangle(cornerRadius: model.expanded ? 22 : 98).strokeBorder(.white.opacity(0.08)))
    }
}

struct Caption: View {
    @ObservedObject var model: AppModel

    var body: some View {
        VStack(spacing: 4) {
            if !model.heard.isEmpty {
                Text(model.heard).font(.callout).foregroundStyle(.secondary).lineLimit(2)
            }
            Text(model.caption.isEmpty ? model.statusLine : model.caption)
                .font(.body)
                .multilineTextAlignment(.center)
                .lineLimit(4)
        }
        .padding(.horizontal, 16)
        .frame(maxWidth: .infinity)
    }
}

struct HomeView: View {
    @ObservedObject var model: AppModel
    @StateObject private var form = HomeForm()  // not @State: see PersonaForm in PersonasView.swift

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack {
                TextField("Type to Qwen", text: $form.typed)
                    .textFieldStyle(.roundedBorder)
                    .onSubmit { model.send(form.typed); form.typed = "" }
                Button("Send") { model.send(form.typed); form.typed = "" }
                    .disabled(form.typed.trimmingCharacters(in: .whitespaces).isEmpty)
            }
            if let summary = model.summary {
                ForEach(summary.approvals) { approval in
                    Card(tint: .orange) {
                        Text(approval.title.prefix(1).capitalized + approval.title.dropFirst()).font(.headline)
                        Text(approval.detail).font(.caption).foregroundStyle(.secondary).textSelection(.enabled)
                        HStack {
                            Button("Approve") { model.decide(approval.id, approved: true) }.keyboardShortcut(.defaultAction)
                            Button("Decline", role: .destructive) { model.decide(approval.id, approved: false) }
                        }
                    }
                }
                ForEach(summary.projects.filter { $0.status == "waiting" }) { project in
                    Card(tint: .yellow) {
                        Text(project.title).font(.headline)
                        Text(project.question).font(.callout)
                        HStack {
                            TextField("Your answer", text: Binding(get: { form.answers[project.id, default: ""] },
                                                                   set: { form.answers[project.id] = $0 }))
                                .textFieldStyle(.roundedBorder)
                            Button("Answer") {
                                model.answer(project.id, form.answers[project.id, default: ""])
                                form.answers[project.id] = ""
                            }
                        }
                    }
                }
                Text("Projects").font(.subheadline.weight(.semibold)).foregroundStyle(.secondary)
                if summary.projects.isEmpty {
                    Text("None yet. Tell Qwen what to build.").font(.callout).foregroundStyle(.secondary)
                }
                ForEach(summary.projects) { project in
                    ProjectRow(model: model, project: project)
                }
                Text("Models").font(.subheadline.weight(.semibold)).foregroundStyle(.secondary)
                ForEach(summary.models.roles.keys.sorted(), id: \.self) { key in
                    if let role = summary.models.roles[key] {
                        RoleRow(role: role)
                    }
                }
                Text("\(summary.models.usedGb, specifier: "%.0f") of \(summary.models.budgetGb, specifier: "%.0f") GB")
                    .font(.caption2).foregroundStyle(.secondary)
            } else {
                Text("Qwen's core is starting...").foregroundStyle(.secondary)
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
                Circle().fill(role.state == "loaded" ? Color.green : role.state == "loading" ? Color.yellow : Color.gray)
                    .frame(width: 8, height: 8)
                Text(role.title).font(.caption)
                Spacer()
                Text(role.engine.map { "\(role.state), \($0)" } ?? role.state).font(.caption).foregroundStyle(.secondary)
            }
            if !role.problem.isEmpty {
                Text(role.problem).font(.caption2).foregroundStyle(.orange)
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
                    Image(systemName: "ellipsis.circle")
                }
                .menuStyle(.borderlessButton)
                .fixedSize()
            }
            if project.total > 0 {
                ProgressView(value: Double(project.done), total: Double(project.total))
            }
            Text(project.paused ? "Paused" : (project.phase.isEmpty ? project.status.capitalized : project.phase))
                .font(.caption).foregroundStyle(.secondary)
        }
        .padding(10)
        .background(RoundedRectangle(cornerRadius: 10).fill(.quaternary.opacity(0.5)))
    }
}

struct Card<Content: View>: View {
    let tint: Color
    @ViewBuilder let content: Content

    var body: some View {
        VStack(alignment: .leading, spacing: 6) { content }
            .padding(10)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(RoundedRectangle(cornerRadius: 10).fill(tint.opacity(0.12)))
            .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(tint.opacity(0.35)))
    }
}
