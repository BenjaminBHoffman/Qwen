// The Rules tab: how Qwen behaves from now on, in the owner's words. Say "from now on..." (or "always", "never") and
// Qwen saves the rule itself; or add one here. Rules for projects reach the orchestrator and the coder too. Below
// them, the facts Qwen remembers ("remember that..."), each of which can be forgotten.
import QwenKit
import SwiftUI

struct RulesView: View {
    @ObservedObject var model: AppModel
    @StateObject private var form = RuleForm()  // not @State: see PersonaForm in PersonasView.swift

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            SectionTitle("Rules Qwen follows")
            Text("Say \"from now on...\" and Qwen keeps it, or add one below. It follows them every time.")
                .font(.caption).foregroundStyle(Theme.dim)
            if let info = model.rules {
                if info.rules.isEmpty {
                    Text("None yet.").font(.callout).foregroundStyle(Theme.dim)
                }
                ForEach(info.rules) { rule in
                    RuleRow(model: model, rule: rule)
                }
                SectionTitle("Add a rule")
                TextField("For example: never use emoji", text: $form.text)
                    .hudField()
                    .onSubmit { add() }
                HStack {
                    Picker("Applies to", selection: $form.appliesTo) {
                        Text("Everything").tag("everything")
                        Text("Conversation").tag("conversation")
                        Text("Projects").tag("projects")
                    }
                    .pickerStyle(.menu)
                    .labelsHidden()
                    .frame(width: 150)
                    Spacer()
                    Button("Add rule") { add() }
                        .disabled(form.text.trimmingCharacters(in: .whitespaces).count < 3)
                }
                if let style = info.style, !style.isEmpty {
                    SectionTitle("How Qwen talks to you")
                    ForEach(style, id: \.self) { line in
                        Text(line).font(.callout).fixedSize(horizontal: false, vertical: true)
                    }
                    Button("Back to the persona's own way", role: .destructive) { model.resetStyle() }
                        .controlSize(.small)
                }
                SectionTitle("Things Qwen remembers")
                if info.facts.isEmpty {
                    Text("Nothing yet. Say \"remember that...\"").font(.callout).foregroundStyle(Theme.dim)
                }
                ForEach(Array(info.facts.enumerated()), id: \.offset) { item in
                    HStack(alignment: .top) {
                        Text(item.element).font(.callout).fixedSize(horizontal: false, vertical: true)
                        Spacer()
                        Button("Forget", role: .destructive) { model.forgetFact(item.element) }
                            .controlSize(.small)
                    }
                }
            } else {
                Text("Loading...").foregroundStyle(Theme.dim)
            }
        }
        .onAppear { model.refresh(.rules) }
    }

    private func add() {
        model.addRule(form.text, appliesTo: form.appliesTo)
        form.text = ""
    }
}

struct RuleRow: View {
    @ObservedObject var model: AppModel
    let rule: RuleInfo

    var body: some View {
        Card(tint: Theme.amber) {
            HStack(alignment: .top, spacing: 8) {
                Text(rule.text).font(.callout).fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: 4)
                Button("Delete", role: .destructive) { model.removeRule(rule.id) }
                    .controlSize(.small)
            }
            HStack(spacing: 6) {
                HUDTag(text: RuleRow.scope(rule.appliesTo))
                HUDTag(text: RuleRow.origin(rule.source), tint: Theme.dim)
            }
        }
    }

    static func scope(_ value: String) -> String {
        switch value {
        case "conversation": return "Conversation"
        case "projects": return "Projects"
        default: return "Everything"
        }
    }

    static func origin(_ value: String) -> String {
        switch value {
        case "voice": return "Said aloud"
        case "typed": return "Typed"
        default: return "Added here"
        }
    }
}

/// The rule being typed in the Rules tab, and what it applies to.
final class RuleForm: ObservableObject {
    @Published var text = ""
    @Published var appliesTo = "everything"
}
