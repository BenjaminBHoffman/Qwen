// The window (Q-APP3): Now, Tasks, Personas, Capabilities, Memory, and Settings. Every list comes from the core and
// every button asks the core; the views only lay it out.
import QwenKit
import SwiftUI

struct MainView: View {
    @ObservedObject var model: AppModel

    var body: some View {
        VStack(spacing: 8) {
            TabView(selection: $model.tab) {
                NowView(model: model).tabItem { Label("Now", systemImage: "waveform") }.tag(Tab.now)
                TasksView(model: model).tabItem { Label("Tasks", systemImage: "checklist") }.tag(Tab.tasks)
                PersonasView(model: model).tabItem { Label("Personas", systemImage: "person.2") }.tag(Tab.personas)
                CapabilitiesView(model: model)
                    .tabItem { Label("Capabilities", systemImage: "puzzlepiece.extension") }.tag(Tab.capabilities)
                MemoryView(model: model).tabItem { Label("Memory", systemImage: "brain") }.tag(Tab.memory)
                SettingsView(model: model).tabItem { Label("Settings", systemImage: "gearshape") }.tag(Tab.settings)
            }
            if !model.message.isEmpty {
                HStack {
                    Text(model.message).font(.callout)
                    Spacer()
                    Button("Dismiss") { model.message = "" }.buttonStyle(.borderless)
                }
                .padding(.horizontal)
            }
        }
        .padding()
        .frame(minWidth: 680, minHeight: 480)
        .onChange(of: model.tab) {
            model.refresh(force: true)
        }
    }
}

// Now: the state, the conversation, and the controls ---------------------------------------------------------------
struct NowView: View {
    @ObservedObject var model: AppModel
    @State private var typed = ""

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .top) {
                Image(systemName: model.look.symbol).font(.largeTitle)
                VStack(alignment: .leading, spacing: 2) {
                    Text(model.look.label).font(.title2)
                    Text(model.stateDetail).foregroundStyle(.secondary)
                    if !model.currentTask.isEmpty {
                        Text("Working on: \(model.currentTask)").foregroundStyle(.secondary)
                    }
                }
                Spacer()
                Button("Wake") { model.lifecycle("wake") }
                Button("Doze") { model.lifecycle("doze") }
                Button("Sleep") { model.lifecycle("sleep") }
            }
            if !model.problem.isEmpty {
                HStack {
                    Text(model.problem).foregroundStyle(.red)
                    Spacer()
                    if !model.voiceServerProblem.isEmpty {
                        Button("Start again") { model.startAgain() }
                    }
                }
            }
            HStack {
                Toggle("Microphone", isOn: $model.micOn)
                Button("Stop speaking") { model.stopSpeaking() }
                Spacer()
                Text(model.conversation.isEmpty ? "No audio stream" : "Conversation: \(model.conversation)")
                    .foregroundStyle(.secondary)
            }
            ScrollViewReader { reader in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 8) {
                        ForEach(model.transcript) { line in
                            LineView(line: line, model: model).id(line.id)
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .onChange(of: model.transcript.count) {
                    if let last = model.transcript.last {
                        reader.scrollTo(last.id, anchor: .bottom)
                    }
                }
            }
            HStack {
                TextField("Type to Qwen", text: $typed)
                    .onSubmit(send)
                Button("Send", action: send)
            }
        }
    }

    private func send() {
        model.type(typed)
        typed = ""
    }
}

struct LineView: View {
    let line: Line
    @ObservedObject var model: AppModel

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(alignment: .firstTextBaseline) {
                Text(line.who).bold()
                Text(line.text).textSelection(.enabled)
                Spacer()
                if line.announcement > 0 {
                    Button("Got it") { model.gotIt(line) }
                }
            }
            if !line.detail.isEmpty && line.detail != line.text {
                Text(LocalizedStringKey(line.detail)).foregroundStyle(.secondary).textSelection(.enabled)
            }
        }
    }
}

// Tasks: what Qwen is doing, what waits, and the schedules (Q-TASK3, Q-TASK4) ---------------------------------------
struct TasksView: View {
    @ObservedObject var model: AppModel

    var body: some View {
        if let list = model.tasks {
            List {
                if !list.approvals.isEmpty {
                    Section("Waiting for you") {
                        ForEach(list.approvals) { item in
                            HStack {
                                VStack(alignment: .leading) {
                                    Text(item.summary)
                                    if !item.why.isEmpty {
                                        Text(item.why).font(.caption).foregroundStyle(.secondary)
                                    }
                                }
                                Spacer()
                                Button("Approve") { model.decide(item.target, approve: true) }
                                Button("Decline") { model.decide(item.target, approve: false) }
                            }
                        }
                    }
                }
                Section("Tasks") {
                    if list.tasks.isEmpty {
                        Text("No tasks yet. Ask Qwen for something that takes a while.").foregroundStyle(.secondary)
                    }
                    ForEach(list.tasks) { task in
                        TaskRow(task: task, model: model)
                    }
                }
                if !list.actions.isEmpty {
                    Section("Long actions") {
                        ForEach(list.actions, id: \.self) { action in
                            Text("\(action.name): \(action.state)\(action.say.isEmpty ? "" : ", \(action.say)")")
                        }
                    }
                }
                Section("Schedules") {
                    if list.schedules.isEmpty {
                        Text("Nothing is scheduled.").foregroundStyle(.secondary)
                    }
                    ForEach(list.schedules) { item in
                        HStack {
                            VStack(alignment: .leading) {
                                Text(item.title)
                                Text(item.on && !item.next.isEmpty ? "\(item.said); next \(item.next)" : item.said)
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                            Spacer()
                            Button(item.on ? "Cancel" : "Resume") {
                                model.change { [client = model.client] in
                                    try await client.act(onSchedule: item.id, item.on ? "cancel" : "resume")
                                }
                            }
                        }
                    }
                }
            }
        } else {
            Text("Loading...").foregroundStyle(.secondary)
        }
    }
}

struct TaskRow: View {
    let task: TaskItem
    @ObservedObject var model: AppModel

    var body: some View {
        DisclosureGroup {
            VStack(alignment: .leading, spacing: 4) {
                Text(task.goal).font(.callout)
                ForEach(Array(task.steps.enumerated()), id: \.offset) { index, step in
                    Text("\(index + 1). \(step.action) (\(step.status))\(step.say.isEmpty ? "" : ": \(step.say)")")
                        .font(.caption)
                }
                if !task.say.isEmpty {
                    Text(task.say).font(.caption).foregroundStyle(.secondary)
                }
            }
        } label: {
            HStack {
                VStack(alignment: .leading) {
                    Text("\(task.id). \(task.title)")
                    Text(task.status == "waiting" ? task.question : "\(task.status), \(task.progress)")
                        .font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                ForEach(buttons, id: \.0) { title, action in
                    Button(title) { act(action) }
                }
            }
        }
    }

    private var buttons: [(String, String)] {
        switch task.status {
        case "queued": return [("Start now", "start"), ("First", "priority"), ("Pause", "pause"), ("Cancel", "cancel")]
        case "running": return [("Pause", "pause"), ("Cancel", "cancel")]
        case "paused": return [("Resume", "resume"), ("Cancel", "cancel")]
        case "waiting": return [("Approve", "approve"), ("Decline", "decline")]
        default: return []
        }
    }

    private func act(_ action: String) {
        let id = task.id
        model.change { [client = model.client] in
            try await client.act(onTask: id, action, priority: action == "priority" ? 10 : nil)
        }
    }
}

// Personas (Q-PERS1 to Q-PERS3): switch, edit, duplicate, hear, and give one its own voice -------------------------
struct PersonasView: View {
    @ObservedObject var model: AppModel

    var body: some View {
        VStack(alignment: .leading) {
            HStack {
                Text("Switching applies from the next sentence.").foregroundStyle(.secondary)
                Spacer()
                Button("New persona...") { model.newPersona() }
            }
            if let list = model.personas {
                List(list.personas) { persona in
                    HStack(alignment: .top) {
                        Image(systemName: persona.slug == list.active ? "checkmark.circle.fill" : "circle")
                        VStack(alignment: .leading, spacing: 2) {
                            Text(persona.name).bold()
                            Text(persona.problem.isEmpty ? persona.role : persona.problem)
                                .font(.caption)
                                .foregroundStyle(persona.problem.isEmpty ? Color.secondary : Color.primary)
                                .lineLimit(3)
                            Text(voiceLine(persona)).font(.caption).foregroundStyle(.secondary)
                        }
                        Spacer()
                        if persona.problem.isEmpty {
                            Button("Hear") { model.preview(slug: persona.slug) }
                            Button("Edit") { model.edit(persona) }
                            Button("Duplicate") { model.duplicate(persona) }
                            if persona.slug != list.active {
                                Button("Use") {
                                    model.change { [client = model.client] in
                                        try await client.usePersona(persona.slug)
                                    }
                                }
                            }
                        }
                    }
                }
            } else {
                Text("Loading...").foregroundStyle(.secondary)
            }
        }
        .sheet(item: $model.editing) { draft in
            PersonaEditor(model: model, draft: draft)
        }
    }

    private func voiceLine(_ persona: PersonaItem) -> String {
        if persona.recording {
            return persona.cloned ? "Its own voice (cloned from its recording)"
                : "Its recording waits for voice cloning; speaking with \(persona.voice) meanwhile"
        }
        return "Voice: \(persona.voice)"
    }
}

// Capabilities (Q-PLUG1, Q-PLUG2): on or off, their checks, and their setup sheets ----------------------------------
struct CapabilitiesView: View {
    @ObservedObject var model: AppModel

    var body: some View {
        VStack(alignment: .leading) {
            HStack {
                Text("Turning one on or off restarts Qwen.").foregroundStyle(.secondary)
                Spacer()
                Button("Check them") { model.checkCapabilities() }
            }
            if let list = model.capabilities {
                List(list.capabilities) { item in
                    VStack(alignment: .leading, spacing: 2) {
                        HStack {
                            Toggle(isOn: Binding(get: { item.on }, set: { on in
                                model.change { [client = model.client] in
                                    try await client.setCapability(item.name, on: on)
                                }
                            })) {
                                Text(item.title).bold()
                            }
                            Spacer()
                            Button("Set up...") { model.openSetup(item.name) }
                        }
                        if !item.problem.isEmpty {
                            Text(item.problem).font(.caption).foregroundStyle(.red)
                        } else if item.on && !item.running {
                            Text("Starts when Qwen restarts.").font(.caption).foregroundStyle(.secondary)
                        }
                        ForEach(item.checks, id: \.self) { check in
                            Text(check.ok || check.fix.isEmpty ? "\(check.ok ? "OK" : "Not yet"): \(check.detail)"
                                 : "Not yet: \(check.detail) \(check.fix)")
                                .font(.caption).foregroundStyle(check.ok ? Color.secondary : Color.primary)
                        }
                    }
                }
            } else {
                Text("Loading...").foregroundStyle(.secondary)
            }
        }
        .sheet(item: $model.sheet) { sheet in
            SetupSheetView(model: model, sheet: sheet)
        }
    }
}

// Memory: what Qwen remembers and what it has learned --------------------------------------------------------------
struct MemoryView: View {
    @ObservedObject var model: AppModel

    var body: some View {
        if let list = model.memory {
            List {
                Section("What Qwen remembers") {
                    if !list.enabled {
                        Text("Memory is off (memory.enabled in assistant.yaml).").foregroundStyle(.secondary)
                    } else if list.notes.isEmpty {
                        Text("Nothing yet. Say \"remember that...\".").foregroundStyle(.secondary)
                    }
                    ForEach(list.notes) { note in
                        HStack {
                            VStack(alignment: .leading) {
                                Text(note.text)
                                Text(note.source == "autolearn" ? "learned on its own" : "from you, \(note.created)")
                                    .font(.caption).foregroundStyle(.secondary)
                            }
                            Spacer()
                            Button("Forget") {
                                model.change { [client = model.client] in try await client.forget(note: note.id) }
                            }
                        }
                    }
                }
                if list.learning {
                    Section("Suggestions from learning") {
                        if list.suggestions.isEmpty {
                            Text("No suggestions waiting.").foregroundStyle(.secondary)
                        }
                        ForEach(list.suggestions) { item in
                            HStack {
                                Text(item.text)
                                Spacer()
                                Button("Accept") {
                                    model.change { [client = model.client] in
                                        try await client.decide(suggestion: item.n, accept: true)
                                    }
                                }
                                Button("Dismiss") {
                                    model.change { [client = model.client] in
                                        try await client.decide(suggestion: item.n, accept: false)
                                    }
                                }
                            }
                        }
                    }
                }
            }
        } else {
            Text("Loading...").foregroundStyle(.secondary)
        }
    }
}

// Settings: the core's (EDITABLE in voice/appapi.py), the gatekeeper's rules, and the app's own ---------------------
struct SettingsView: View {
    @ObservedObject var model: AppModel
    @State private var rule = ""
    @State private var home = ""
    @State private var assistant = ""

    var body: some View {
        Form {
            if let list = model.settings {
                ForEach(groups(list.settings), id: \.0) { group, items in
                    Section(group) {
                        ForEach(items) { item in
                            SettingRow(item: item, model: model)
                        }
                    }
                }
                Section {
                    HStack {
                        Spacer()
                        Button("Save and restart Qwen") { model.saveSettings() }.disabled(model.draft.isEmpty)
                    }
                }
                Section("When Qwen checks with you first") {
                    ForEach(list.rules) { item in
                        HStack {
                            Text(item.text)
                            Spacer()
                            Button("Remove") {
                                model.change { [client = model.client] in
                                    try await client.removeRule(at: item.position)
                                }
                            }
                        }
                    }
                    HStack {
                        TextField("In your words: always check with me before texting anyone but Mom", text: $rule)
                        Button("Add") {
                            let text = rule
                            rule = ""
                            model.change { [client = model.client] in try await client.addRule(text) }
                        }
                        .disabled(rule.trimmingCharacters(in: .whitespaces).isEmpty)
                    }
                }
            } else {
                Text("Loading...").foregroundStyle(.secondary)
            }
            Section("This app") {
                Toggle("Start Qwen at login", isOn: Binding(get: { LoginItem.enabled },
                                                            set: { on in model.setLoginItem(on) }))
                ForEach(model.permissionsSummary, id: \.0) { name, state in
                    LabeledContent(name, value: state)
                }
                HStack {
                    Button("Microphone settings") { model.openPrivacy("Privacy_Microphone") }
                    Button("Full Disk Access (Messages, Focus)") { model.openPrivacy("Privacy_AllFiles") }
                    Button("Restart Qwen") { model.restartCore() }
                }
                TextField("Home folder", text: $home)
                TextField("The assistant command", text: $assistant)
                Button("Use these") { model.usePaths(home: home, assistant: assistant) }
            }
        }
        .formStyle(.grouped)
        .onAppear {
            home = model.paths.home.path
            assistant = model.paths.assistant?.path ?? ""
        }
    }

    private func groups(_ items: [SettingItem]) -> [(String, [SettingItem])] {
        var order: [String] = []
        var found: [String: [SettingItem]] = [:]
        for item in items {
            if found[item.group] == nil {
                order.append(item.group)
            }
            found[item.group, default: []].append(item)
        }
        return order.map { ($0, found[$0] ?? []) }
    }
}

/// One setting, with the control its kind needs; edits go into the model's draft until Save.
struct SettingRow: View {
    let item: SettingItem
    @ObservedObject var model: AppModel

    private var value: JSONValue { model.draft[item.key] ?? item.value }

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            control
            if !item.help.isEmpty {
                Text(item.help).font(.caption).foregroundStyle(.secondary)
            }
        }
    }

    @ViewBuilder private var control: some View {
        switch item.kind {
        case "bool":
            Toggle(item.label, isOn: Binding(get: {
                if case .bool(let on) = value { return on }
                return false
            }, set: { model.draft[item.key] = .bool($0) }))
        case "number":
            Stepper(value: Binding(get: {
                if case .number(let amount) = value { return amount }
                return item.low ?? 0
            }, set: { model.draft[item.key] = .number($0) }), in: (item.low ?? 0)...(item.high ?? 1_000),
                    step: item.step ?? 1) {
                LabeledContent(item.label, value: number(value))
            }
        case "choice":
            Picker(item.label, selection: Binding(get: { text(value) }, set: { model.draft[item.key] = .string($0) })) {
                ForEach(choices, id: \.self) { choice in
                    Text(choice).tag(choice)
                }
            }
        case "list":
            // Kept as typed while editing (so a comma can be typed), and made a list when saved.
            TextField(item.label, text: Binding(get: {
                if case .string(let typed) = value { return typed }
                if case .list(let names) = value { return names.joined(separator: ", ") }
                return ""
            }, set: { model.draft[item.key] = .string($0) }))
        default:
            TextField(item.label, text: Binding(get: { text(value) }, set: { model.draft[item.key] = .string($0) }))
        }
    }

    private var choices: [String] {
        let now = text(value)
        return item.choices.contains(now) || now.isEmpty ? item.choices : item.choices + [now]
    }

    private func text(_ value: JSONValue) -> String {
        if case .string(let text) = value { return text }
        return ""
    }

    private func number(_ value: JSONValue) -> String {
        guard case .number(let amount) = value else { return "" }
        return amount == amount.rounded() ? String(Int(amount)) : String(format: "%.2f", amount)
    }
}
