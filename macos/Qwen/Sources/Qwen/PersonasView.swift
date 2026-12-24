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
    @State private var selected = ""
    @State private var name = ""
    @State private var personality = ""
    @State private var style = ""
    @State private var builtin = "af_heart"
    @State private var transcript = ""
    @State private var rights = ""
    @State private var creating = false
    @State private var describing = ""
    @StateObject private var recorder = ClipRecorder()

    static let passage = "The morning light settled over the quiet harbor, and one by one the little boats began to "
        + "stir as the town woke up around them."

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            if let list = model.personas {
                ForEach(list.personas) { persona in
                    HStack {
                        Image(systemName: persona.slug == list.active ? "largecircle.fill.circle" : "circle")
                            .foregroundStyle(persona.slug == list.active ? Color.accentColor : Color.secondary)
                        VStack(alignment: .leading) {
                            Text(persona.name).font(.callout.weight(.medium))
                            Text(persona.voice.hasClip == true ? "Cloned voice" : "Voice: \(persona.voice.builtin)")
                                .font(.caption2).foregroundStyle(.secondary)
                        }
                        Spacer()
                        if persona.slug != list.active {
                            Button("Use") { model.usePersona(persona.slug) }.controlSize(.small)
                        }
                        Button("Edit") { edit(persona) }.controlSize(.small)
                    }
                }
                Button("New persona") { startNew() }
                if creating || !selected.isEmpty {
                    editor(list)
                }
            } else {
                Text("Loading...").foregroundStyle(.secondary)
            }
        }
        .onAppear { model.refresh(.personas) }
    }

    @ViewBuilder
    private func editor(_ list: PersonaList) -> some View {
        Card(tint: .purple) {
            Text(creating ? "New persona" : "Edit \(name)").font(.headline)
            TextField("Name", text: $name).textFieldStyle(.roundedBorder)
            Text("Personality").font(.caption).foregroundStyle(.secondary)
            TextEditor(text: $personality).frame(height: 70).font(.callout)
                .overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(.quaternary))
            TextField("Reply style (for example: brief and dry)", text: $style).textFieldStyle(.roundedBorder)
            Picker("Built-in voice", selection: $builtin) {
                ForEach(list.voices, id: \.self) { Text($0).tag($0) }
            }
            HStack {
                Button(creating ? "Create" : "Save") {
                    model.savePersona(["name": name, "slug": creating ? "" : selected, "personality": personality,
                                       "reply_style": style, "voice": ["builtin": builtin]], new: creating)
                    creating = false
                }
                .disabled(name.trimmingCharacters(in: .whitespaces).isEmpty)
                if !creating {
                    Button("Hear") { model.preview(selected, voice: builtin) }
                    Button("Duplicate") { model.personaAction(selected, "duplicate", ["name": "\(name) copy"]) }
                    Button("Delete", role: .destructive) {
                        model.personaAction(selected, "delete")
                        selected = ""
                    }
                }
            }
            .controlSize(.small)
            if !creating {
                Divider()
                Text("Voice to clone").font(.caption.weight(.semibold))
                Text("Use your own voice, or the voice of someone who has agreed to it.")
                    .font(.caption2).foregroundStyle(.secondary)
                TextField("Who is speaking, and why you may use their voice", text: $rights)
                    .textFieldStyle(.roundedBorder)
                TextField("What the clip says (helps the clone)", text: $transcript).textFieldStyle(.roundedBorder)
                HStack {
                    Button("Upload a clip...") { chooseClip() }
                    Button(recorder.recording ? "Recording... \(recorder.secondsLeft)" : "Record 10 seconds") {
                        transcript = Self.passage
                        recorder.record(seconds: 10) { url in
                            model.uploadClip(selected, file: url, transcript: Self.passage, rights: rights)
                        }
                    }
                    .disabled(recorder.recording || rights.count < 8)
                }
                .controlSize(.small)
                if recorder.recording {
                    Text("Read aloud: \(Self.passage)").font(.callout)
                }
                if rights.count < 8 {
                    Text("Fill in who is speaking first.").font(.caption2).foregroundStyle(.secondary)
                }
                Divider()
                Text("Or describe a voice").font(.caption.weight(.semibold))
                TextField("For example: a warm, low, unhurried voice with a slight smile", text: $describing)
                    .textFieldStyle(.roundedBorder)
                Button("Design this voice") {
                    model.designVoice(selected, description: describing)
                }
                .controlSize(.small)
                .disabled(describing.count < 8 || model.busy)
                Text("Qwen makes a sample in that voice once (about half a minute) and keeps it as this persona's voice.")
                    .font(.caption2).foregroundStyle(.secondary)
                if !recorder.problem.isEmpty {
                    Text(recorder.problem).font(.caption2).foregroundStyle(.orange)
                }
            }
        }
    }

    private func edit(_ persona: PersonaInfo) {
        creating = false
        selected = persona.slug
        name = persona.name
        personality = persona.personality
        style = persona.replyStyle
        builtin = persona.voice.builtin
        transcript = persona.voice.transcript
        rights = persona.voice.rights
    }

    private func startNew() {
        creating = true
        selected = ""
        name = ""
        personality = ""
        style = ""
        builtin = "af_heart"
    }

    private func chooseClip() {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.audio]
        panel.allowsMultipleSelection = false
        NSApp.activate(ignoringOtherApps: true)
        guard panel.runModal() == .OK, let url = panel.url else { return }
        model.uploadClip(selected, file: url, transcript: transcript, rights: rights)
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
