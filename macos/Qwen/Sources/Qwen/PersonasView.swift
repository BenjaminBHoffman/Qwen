// The Personas tab: who Qwen sounds and acts like. Pick one to use; edit its personality, reply style, and built-in
// voice; give it a voice to clone from a clip you upload or record (about ten seconds of clear speech), always with a
// statement of who is speaking and why you may use their voice. Under the list, Customize: a persona's sliders, each
// between two ways of talking, with Grow, which learns from what the owner asks for and how they talk (decision 39).
import AppKit
import AVFoundation
import QwenKit
import SwiftUI
import UniformTypeIdentifiers

struct PersonasView: View {
    @ObservedObject var model: AppModel
    @StateObject private var form = PersonaForm()  // not @State: see PersonaForm
    @StateObject private var recorder = ClipRecorder()
    @StateObject private var tune = TuneForm()
    @StateObject private var orbForm = OrbForm()  // the editor's Orb section (decision 59)

    static let passage = "The morning light settled over the quiet harbor, and one by one the little boats began to "
        + "stir as the town woke up around them."

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            if let list = model.personas {
                ForEach(list.personas) { persona in
                    HStack {
                        Image(systemName: persona.slug == list.active ? "largecircle.fill.circle" : "circle")
                            .foregroundStyle(persona.slug == list.active ? Theme.amber : Theme.dim)
                        VStack(alignment: .leading) {
                            Text(persona.name).font(.callout.weight(.medium))
                            Text(persona.voice.hasClip == true ? "Cloned voice" : "Voice: \(persona.voice.builtin)")
                                .font(.caption2).foregroundStyle(Theme.dim)
                        }
                        Spacer()
                        if persona.slug != list.active {
                            Button("Use") { model.usePersona(persona.slug) }.controlSize(.small)
                        }
                        Button("Edit") { edit(persona) }.controlSize(.small)
                    }
                }
                Button("New persona") { startNew() }
                if !(list.dimensions ?? []).isEmpty {
                    CustomizeCard(model: model, list: list, tune: tune)
                }
                if form.creating || !form.selected.isEmpty {
                    editor(list)
                }
            } else {
                Text("Loading...").foregroundStyle(Theme.dim)
            }
        }
        .onAppear { model.refresh(.personas) }
    }

    @ViewBuilder
    private func editor(_ list: PersonaList) -> some View {
        Card(tint: Theme.amber) {
            Text(form.creating ? "New persona" : "Edit \(form.name)").font(.headline)
            TextField("Name", text: $form.name).hudField()
            Text("Personality").font(.caption).foregroundStyle(Theme.dim)
            TextEditor(text: $form.personality).frame(height: 70).font(.callout)
                .scrollContentBackground(.hidden)
                .background(Rectangle().fill(Color.black.opacity(0.45)))
                .overlay(Rectangle().strokeBorder(Theme.line, lineWidth: 1))
            TextField("Reply style (for example: brief and dry)", text: $form.style)
                .hudField()
            Picker("Built-in voice", selection: $form.builtin) {
                ForEach(list.voices, id: \.self) { Text($0).tag($0) }
            }
            HStack {
                Button(form.creating ? "Create" : "Save") {
                    model.savePersona(["name": form.name, "slug": form.creating ? "" : form.selected,
                                       "personality": form.personality, "reply_style": form.style,
                                       "voice": ["builtin": form.builtin]], new: form.creating)
                    form.creating = false
                }
                .disabled(form.name.trimmingCharacters(in: .whitespaces).isEmpty)
                if !form.creating {
                    Button("Hear") { model.preview(form.selected, voice: form.builtin) }
                    Button("Duplicate") {
                        model.personaAction(form.selected, "duplicate", ["name": "\(form.name) copy"])
                    }
                    Button("Delete", role: .destructive) {
                        model.personaAction(form.selected, "delete")
                        form.selected = ""
                    }
                }
            }
            .controlSize(.small)
            if !form.creating {
                Divider()
                Text("Voice to clone").font(.caption.weight(.semibold))
                Text("Use your own voice, or the voice of someone who has agreed to it.")
                    .font(.caption2).foregroundStyle(Theme.dim)
                TextField("Who is speaking, and why you may use their voice", text: $form.rights)
                    .hudField()
                TextField("What the clip says (helps the clone)", text: $form.transcript)
                    .hudField()
                HStack {
                    Button("Upload a clip...") { chooseClip() }
                    Button(recorder.recording ? "Recording... \(recorder.secondsLeft)" : "Record 10 seconds") {
                        form.transcript = Self.passage
                        recorder.record(seconds: 10) { url in
                            model.uploadClip(form.selected, file: url, transcript: Self.passage, rights: form.rights)
                        }
                    }
                    .disabled(recorder.recording || form.rights.count < 8)
                }
                .controlSize(.small)
                if recorder.recording {
                    Text("Read aloud: \(Self.passage)").font(.callout)
                }
                if form.rights.count < 8 {
                    Text("Fill in who is speaking first.").font(.caption2).foregroundStyle(Theme.dim)
                }
                Divider()
                Text("Or describe a voice").font(.caption.weight(.semibold))
                TextField("For example: a warm, low, unhurried voice with a slight smile", text: $form.describing)
                    .hudField()
                Button("Design this voice") {
                    model.designVoice(form.selected, description: form.describing)
                }
                .controlSize(.small)
                .disabled(form.describing.count < 8 || model.busy)
                Text("Qwen makes a sample in that voice once (about half a minute) and keeps it as this persona's voice.")
                    .font(.caption2).foregroundStyle(Theme.dim)
                if !recorder.problem.isEmpty {
                    Text(recorder.problem).font(.caption2).foregroundStyle(Theme.ember)
                }
                Divider()
                OrbEditor(form: orbForm) {
                    model.savePersona(["slug": form.selected, "name": form.name, "orb": orbForm.look.payload],
                                      new: false)
                }
            }
        }
    }

    private func edit(_ persona: PersonaInfo) {
        tune.choose(persona.slug)  // Customize follows the persona being edited
        form.creating = false
        form.selected = persona.slug
        form.name = persona.name
        form.personality = persona.personality
        form.style = persona.replyStyle
        form.builtin = persona.voice.builtin
        form.transcript = persona.voice.transcript
        form.rights = persona.voice.rights
        orbForm.look = persona.orb ?? OrbLook()
    }

    private func startNew() {
        form.creating = true
        form.selected = ""
        form.name = ""
        form.personality = ""
        form.style = ""
        form.builtin = "af_heart"
    }

    private func chooseClip() {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.audio]
        panel.allowsMultipleSelection = false
        NSApp.activate(ignoringOtherApps: true)
        guard panel.runModal() == .OK, let url = panel.url else { return }
        model.uploadClip(form.selected, file: url, transcript: form.transcript, rights: form.rights)
    }
}

/// What the persona editor is editing. Why an object and not `@State`: in the macOS 27 SDK, SwiftUI's `@State` is a
/// macro whose plugin (SwiftUIMacros) ships only with Xcode, so with Apple's command line tools alone every `@State`
/// fails to build ("plugin for module 'SwiftUIMacros' not found"). `@StateObject` and `@ObservedObject` are still
/// plain property wrappers, so a view keeps its own state in a small ObservableObject like this one. Don't add
/// `@State`, `@Entry`, `@Previewable`, or `#Preview` to this app; tests/test_swift_sources.py checks.
final class PersonaForm: ObservableObject {
    @Published var selected = ""
    @Published var name = ""
    @Published var personality = ""
    @Published var style = ""
    @Published var builtin = "af_heart"
    @Published var transcript = ""
    @Published var rights = ""
    @Published var creating = false
    @Published var describing = ""
}

/// Customize: one persona's sliders, the Grow toggle, its voice's accent and voice, and what Grow learned. The sliders,
/// their ends, and the voices all come from the core (/api/personas), so a new slider needs no change here; the
/// core keeps the values, learns, and writes every line of explanation shown.
struct CustomizeCard: View {
    @ObservedObject var model: AppModel
    let list: PersonaList
    @ObservedObject var tune: TuneForm

    private var persona: PersonaInfo? {
        list.personas.first { $0.slug == tune.slug } ?? list.personas.first { $0.slug == list.active }
            ?? list.personas.first
    }

    private var groups: [String] {
        var seen: [String] = []
        for dimension in list.dimensions ?? [] where !seen.contains(dimension.group) {
            seen.append(dimension.group)
        }
        return seen
    }

    var body: some View {
        if let persona = persona {
            Card(tint: Theme.amber) {
                CustomizeHeader(list: list, persona: persona, tune: tune)
                GrowToggle(model: model, persona: persona)
                ForEach(groups, id: \.self) { group in
                    Text(group).font(.caption.weight(.semibold)).padding(.top, 4)
                    ForEach((list.dimensions ?? []).filter { $0.group == group }) { dimension in
                        TraitSlider(dimension: dimension,
                                    value: Binding(get: { tune.values[dimension.id] ?? 0 },
                                                   set: { tune.set(dimension.id, $0) }),
                                    note: persona.notes?[dimension.id])
                    }
                    if group == "Voice" {
                        VoiceChooser(model: model, list: list, persona: persona, tune: tune)
                    }
                }
                HStack {
                    Button("Hear") { model.preview(persona.slug, voice: persona.voice.builtin) }
                    Button("Center all sliders") { tune.center((list.dimensions ?? []).map { $0.id }) }
                }
                .controlSize(.small)
                GrowChanges(model: model, persona: persona)
            }
            .onAppear {
                tune.model = model
                tune.load(persona)
            }
            .onChange(of: persona) { _, fresh in tune.load(fresh) }
        }
    }
}

struct CustomizeHeader: View {
    let list: PersonaList
    let persona: PersonaInfo
    @ObservedObject var tune: TuneForm

    var body: some View {
        HStack {
            Text("Customize").font(.headline)
            Spacer()
            Picker("Persona", selection: Binding(get: { persona.slug }, set: { tune.choose($0) })) {
                ForEach(list.personas) { Text($0.name).tag($0.slug) }
            }
            .pickerStyle(.menu)
            .labelsHidden()
            .fixedSize()
        }
        Text("Each slider runs between two ways of talking. The middle is \(persona.name)'s own way.")
            .font(.caption2).foregroundStyle(Theme.dim)
    }
}

struct GrowToggle: View {
    @ObservedObject var model: AppModel
    let persona: PersonaInfo

    private var on: Bool { persona.grow ?? true }

    var body: some View {
        Toggle("Grow", isOn: Binding(get: { on }, set: { model.setGrow(persona.slug, $0) }))
            .toggleStyle(.switch)
            .controlSize(.small)
        Text(on ? "Learns from what you ask for and how you talk. Each change is listed below, with Undo."
             : "Off: the sliders stay where you put them, and what you ask for lasts until the conversation ends.")
            .font(.caption2).foregroundStyle(Theme.dim).fixedSize(horizontal: false, vertical: true)
    }
}

/// One slider: its two ends above it, and a line under it when Grow has moved it, saying how far and why.
struct TraitSlider: View {
    let dimension: TraitDimension
    let value: Binding<Double>
    let note: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            HStack {
                Text(dimension.low)
                Spacer()
                Text(dimension.high)
            }
            .font(Theme.mono(9, .semibold))
            .foregroundStyle(Theme.dim)
            Slider(value: value, in: -1...1, step: 0.25) {
                Text(dimension.title)
            }
            .labelsHidden()
            .controlSize(.small)
            .accessibilityLabel("\(dimension.title), from \(dimension.low) to \(dimension.high)")
            if let note = note, !note.isEmpty {
                Text(note).font(.caption2).foregroundStyle(Theme.gold).fixedSize(horizontal: false, vertical: true)
            }
        }
        .help(dimension.help)
    }
}

/// The voice: its accent and whether it's female or male, which pick among the built-in voices; any other accent is
/// designed once from a description the core writes from these settings.
struct VoiceChooser: View {
    @ObservedObject var model: AppModel
    let list: PersonaList
    let persona: PersonaInfo
    @ObservedObject var tune: TuneForm

    private var choices: [VoiceChoice] { list.voiceChoices ?? [] }
    private var current: VoiceChoice? { choices.first { $0.name == persona.voice.builtin } }
    private var accents: [String] {
        var seen: [String] = []
        for choice in choices where !seen.contains(choice.accent) {
            seen.append(choice.accent)
        }
        return seen
    }

    var body: some View {
        if !choices.isEmpty {
            HStack {
                Picker("Accent", selection: Binding(get: { current?.accent ?? "" },
                                                    set: { pick(accent: $0, gender: current?.gender ?? "Female") })) {
                    ForEach(accents, id: \.self) { Text($0).tag($0) }
                }
                .fixedSize()
                Picker("Voice", selection: Binding(get: { current?.gender ?? "" },
                                                   set: { pick(accent: current?.accent ?? "American", gender: $0) })) {
                    Text("Female").tag("Female")
                    Text("Male").tag("Male")
                }
                .pickerStyle(.segmented)
                .labelsHidden()
            }
            .controlSize(.small)
            Picker("Built-in voice", selection: Binding(get: { persona.voice.builtin },
                                                        set: { model.setVoice(persona.slug, builtin: $0) })) {
                ForEach(choices.filter { $0.accent == current?.accent && $0.gender == current?.gender }) {
                    Text($0.name).tag($0.name)
                }
            }
            .controlSize(.small)
        }
        if persona.voice.hasClip == true {
            Text("It speaks in its own recorded or designed voice; these pick the built-in voice it falls back to. "
                 + "The pace slider changes built-in voices only.")
                .font(.caption2).foregroundStyle(Theme.dim).fixedSize(horizontal: false, vertical: true)
        }
        if let designed = list.designedAccents, !designed.isEmpty {
            HStack {
                Picker("Another accent", selection: $tune.designAccent) {
                    Text("None").tag("")
                    ForEach(designed, id: \.self) { Text($0).tag($0) }
                }
                .fixedSize()
                Picker("Voice", selection: $tune.designGender) {
                    Text("Female").tag("Female")
                    Text("Male").tag("Male")
                }
                .pickerStyle(.segmented)
                .labelsHidden()
            }
            .controlSize(.small)
            if !tune.designAccent.isEmpty {
                Button("Design the voice") {
                    model.designAccent(persona.slug, accent: tune.designAccent, gender: tune.designGender)
                }
                .controlSize(.small)
                .disabled(model.busy)
                Text("Made once, in about half a minute, and kept as \(persona.name)'s voice. Designed voices run on "
                     + "the GPU like cloned ones, so first words come a little later.")
                    .font(.caption2).foregroundStyle(Theme.dim).fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    /// The first built-in voice with that accent and voice, unless it's the one in use.
    private func pick(accent: String, gender: String) {
        guard let voice = choices.first(where: { $0.accent == accent && $0.gender == gender }),
              voice.name != persona.voice.builtin else { return }
        model.setVoice(persona.slug, builtin: voice.name)
    }
}

/// What Grow learned for the persona, newest first, each with Undo; Keep makes them the sliders' own settings.
struct GrowChanges: View {
    @ObservedObject var model: AppModel
    let persona: PersonaInfo

    var body: some View {
        if let changes = persona.changes, !changes.isEmpty {
            Divider()
            Text("What Grow learned").font(.caption.weight(.semibold))
            ForEach(changes) { change in
                HStack(alignment: .top, spacing: 6) {
                    Text(change.text).font(.caption).fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 4)
                    Text(change.when).font(Theme.mono(9)).foregroundStyle(Theme.dim)
                    Button("Undo") { model.undoChange(persona.slug, change.id) }
                        .controlSize(.small)
                }
            }
            HStack {
                Button("Keep all") { model.keepChanges(persona.slug) }
                Button("Reset learned", role: .destructive) { model.resetChanges(persona.slug) }
            }
            .controlSize(.small)
            Text("Keep makes these your own slider settings. Undo takes one back, and Grow won't learn it again for "
                 + "30 days.")
                .font(.caption2).foregroundStyle(Theme.dim).fixedSize(horizontal: false, vertical: true)
        }
    }
}

/// What Customize shows and moves (an object, not `@State`: see PersonaForm). A slider sends its value to the core
/// once it has been still for a moment, so a drag sends one change rather than dozens; only the sliders moved are
/// sent, and what the core answers is shown again, unless the owner is moving one right then.
@MainActor
final class TuneForm: ObservableObject {
    @Published var slug = ""
    @Published var values: [String: Double] = [:]
    @Published var designAccent = ""
    @Published var designGender = "Female"
    weak var model: AppModel?
    private var dirty = Set<String>()
    private var pending: Task<Void, Never>?

    func load(_ persona: PersonaInfo) {
        if slug.isEmpty {
            slug = persona.slug
        }
        guard persona.slug == slug, pending == nil, dirty.isEmpty else { return }
        values = persona.traits ?? [:]
    }

    func set(_ id: String, _ value: Double) {
        values[id] = value
        dirty.insert(id)
        pending?.cancel()
        pending = Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: 600_000_000)
            guard !Task.isCancelled else { return }
            self?.commit()
        }
    }

    /// Every slider back to the middle, the persona's own way, at once.
    func center(_ ids: [String]) {
        for id in ids {
            values[id] = 0
            dirty.insert(id)
        }
        commit()
    }

    /// Another persona to customize: what was moved goes to the one it was moved for first.
    func choose(_ newSlug: String) {
        guard newSlug != slug else { return }
        commit()
        slug = newSlug
        values = [:]
        designAccent = ""
    }

    func commit() {
        pending?.cancel()
        pending = nil
        guard !dirty.isEmpty, !slug.isEmpty else { return }
        let moved = values.filter { dirty.contains($0.key) }
        dirty.removeAll()
        model?.setTraits(slug, moved)
    }
}

/// Ten seconds of the microphone, as 16-bit 24 kHz mono WAV.
@MainActor
final class ClipRecorder: ObservableObject {
    @Published var recording = false
    @Published var secondsLeft = 10
    @Published var problem = ""
    private var recorder: AVAudioRecorder?
    private var timer: Timer?

    func record(seconds: Int = 10, done: @escaping (URL) -> Void) {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("qwen-clip-\(UUID().uuidString).wav")
        let settings: [String: Any] = [AVFormatIDKey: Int(kAudioFormatLinearPCM), AVSampleRateKey: 24_000,
                                       AVNumberOfChannelsKey: 1, AVLinearPCMBitDepthKey: 16,
                                       AVLinearPCMIsFloatKey: false, AVLinearPCMIsBigEndianKey: false]
        do {
            let made = try AVAudioRecorder(url: url, settings: settings)
            guard made.record(forDuration: TimeInterval(seconds)) else {
                problem = "The microphone didn't start; check System Settings > Privacy & Security > Microphone."
                return
            }
            recorder = made
            recording = true
            secondsLeft = seconds
            problem = ""
            timer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in
                Task { @MainActor in
                    guard let self = self else { return }
                    self.secondsLeft -= 1
                    if self.secondsLeft <= 0 {
                        self.timer?.invalidate()
                        self.recorder?.stop()
                        self.recording = false
                        done(url)
                    }
                }
            }
        } catch {
            problem = "Recording couldn't start (\(error.localizedDescription))."
        }
    }
}
