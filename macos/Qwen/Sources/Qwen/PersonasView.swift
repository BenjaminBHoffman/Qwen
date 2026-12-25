// The Personas tab: who Qwen sounds and acts like. Pick one to use; edit its personality, reply style, and built-in
// voice; give it a voice to clone from a clip you upload or record (about ten seconds of clear speech), always with a
// statement of who is speaking and why you may use their voice.
import AppKit
import AVFoundation
import QwenKit
import SwiftUI
import UniformTypeIdentifiers

struct PersonasView: View {
    @ObservedObject var model: AppModel
    @StateObject private var form = PersonaForm()  // not @State: see PersonaForm
    @StateObject private var recorder = ClipRecorder()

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
            }
        }
    }

    private func edit(_ persona: PersonaInfo) {
        form.creating = false
        form.selected = persona.slug
        form.name = persona.name
        form.personality = persona.personality
        form.style = persona.replyStyle
        form.builtin = persona.voice.builtin
        form.transcript = persona.voice.transcript
        form.rights = persona.voice.rights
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
