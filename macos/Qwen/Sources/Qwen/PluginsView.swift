// The Plugins tab: what Qwen can use. Its own cores and services first, with their status; then MCP servers you've
// added, each with its tools. Read-only tools are available to Qwen at once; any other tool only once you trust it.
import QwenKit
import SwiftUI

struct PluginsView: View {
    @ObservedObject var model: AppModel
    @StateObject private var form = PluginForm()  // not @State: see PersonaForm in PersonasView.swift

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            SectionTitle("Built in")
            ForEach(model.plugins.filter { $0.kind == "core" }) { plugin in
                HStack(alignment: .top) {
                    Image(systemName: plugin.enabled == true ? "checkmark.circle.fill" : "circle")
                        .foregroundStyle(plugin.enabled == true ? Theme.amber : Theme.dim)
                    VStack(alignment: .leading) {
                        Text(plugin.name).font(.callout)
                        Text(plugin.detail ?? "").font(.caption).foregroundStyle(Theme.dim)
                        if let problem = plugin.problem, !problem.isEmpty {
                            Text(problem).font(.caption2).foregroundStyle(Theme.ember)
                        }
                    }
                }
            }
            SectionTitle("MCP servers")
            let servers = model.plugins.filter { $0.kind == "mcp" }
            if servers.isEmpty {
                Text("None yet. An MCP server gives Qwen new tools, such as reading your notes or a calendar.")
                    .font(.caption).foregroundStyle(Theme.dim)
            }
            ForEach(servers) { plugin in
                Card(tint: Theme.amber) {
                    HStack {
                        Text(plugin.name).font(.headline)
                        Spacer()
                        Toggle("", isOn: Binding(get: { plugin.enabled ?? false },
                                                 set: { model.pluginAction(plugin.name, "enable", ["enabled": $0]) }))
                            .labelsHidden().toggleStyle(.switch).controlSize(.small)
                    }
                    Text(plugin.command ?? "").font(.caption.monospaced()).foregroundStyle(Theme.dim)
                    if let problem = plugin.problem, !problem.isEmpty {
                        Text(problem).font(.caption2).foregroundStyle(Theme.ember)
                    }
                    ForEach(plugin.tools ?? []) { tool in
                        HStack {
                            VStack(alignment: .leading) {
                                Text(tool.name).font(.caption.weight(.medium))
                                Text(tool.description).font(.caption2).foregroundStyle(Theme.dim).lineLimit(2)
                            }
                            Spacer()
                            if tool.readOnly {
                                Text("reads only").font(.caption2).foregroundStyle(Theme.dim)
                            } else {
                                Toggle("Trusted", isOn: Binding(get: { tool.trusted }, set: {
                                    model.pluginAction(plugin.name, "trust", ["tool": tool.name, "trusted": $0])
                                })).toggleStyle(.checkbox).font(.caption2)
                            }
                        }
                    }
                    HStack {
                        Button("Check") { model.pluginAction(plugin.name, "check") }
                        Button("Remove", role: .destructive) { model.pluginAction(plugin.name, "remove") }
                    }
                    .controlSize(.small)
                }
            }
            SectionTitle("Add an MCP server")
            TextField("Name (for example notes)", text: $form.name).hudField()
            TextField("Command (for example npx -y @modelcontextprotocol/server-filesystem ~/Notes)",
                      text: $form.command)
                .hudField()
            Button("Add") {
                model.addPlugin(name: form.name, command: form.command)
                form.name = ""
                form.command = ""
            }
            .disabled(form.name.isEmpty || form.command.isEmpty)
        }
        .onAppear { model.refresh(.plugins) }
    }
}

/// The new MCP server being typed in (an object, not `@State`: see PersonaForm in PersonasView.swift).
final class PluginForm: ObservableObject {
    @Published var name = ""
    @Published var command = ""
}
