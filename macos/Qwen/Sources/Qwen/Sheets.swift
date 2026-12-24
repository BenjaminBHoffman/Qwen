// The persona editor (Q-PERS1, Q-PERS2) and capabilities' setup sheets (Q-PLUG2). The core checks and keeps
// everything; these only gather it. A recording always comes with a statement of the right to use the voice, and a
// secret typed into a sheet goes to the core over this Mac's own connection, and from there only to the Keychain.
import AppKit
import AVFoundation
import QwenKit
import SwiftUI

/// A persona as it's being edited.
struct PersonaDraft: Identifiable, Equatable {
    var isNew: Bool
    var slug = ""
    var name = ""
    var role = ""
    var style = ""
    var builtin = ""
    var recording = false
    var rights = ""
    var transcript = ""

    var id: String { isNew ? "new persona" : slug }

    init(isNew: Bool) {
        self.isNew = isNew
    }

    init(_ persona: PersonaItem) {
        isNew = false
        slug = persona.slug
        name = persona.name
        role = persona.role
        style = persona.style
        builtin = persona.builtin
        recording = persona.recording
        rights = persona.rights
        transcript = persona.transcript
    }

    /// A file name for a new persona's name: "Friday" becomes "friday".
    static func slug(for name: String) -> String {
        let lowered = name.lowercased().map { character -> Character in
            character.isASCII && (character.isLetter || character.isNumber) ? character : "-"
        }
        let joined = String(lowered).split(separator: "-").joined(separator: "-")
        return String(joined.prefix(28))
    }
}

/// Records about ten seconds of guided reading, as 16-bit WAV at 24 kHz, for voice cloning (Q-PERS2).
final class VoiceRecorder {
    /// What the owner reads aloud; it's also the recording's transcript, which steadies the cloned voice.
    static let passage = "I'm recording my voice so my assistant can speak with it. It's a bright, clear morning, "
        + "the coffee is ready, and the day is just getting started. I'll read this slowly, the way I usually talk."

    private var recorder: AVAudioRecorder?
    private let file = FileManager.default.temporaryDirectory.appendingPathComponent("qwen-voice.wav")

    func start() throws {
        try? FileManager.default.removeItem(at: file)
        let settings: [String: Any] = [AVFormatIDKey: Int(kAudioFormatLinearPCM), AVSampleRateKey: 24_000.0,
                                       AVNumberOfChannelsKey: 1, AVLinearPCMBitDepthKey: 16,
                                       AVLinearPCMIsFloatKey: false, AVLinearPCMIsBigEndianKey: false]
        let made = try AVAudioRecorder(url: file, settings: settings)
        guard made.record(forDuration: 30) else { throw RecordingError.couldNotStart }
        recorder = made
    }

    /// The recording, or `nil` when nothing was recorded. The temporary file is the core's to keep or not.
    func stop() -> URL? {
        guard let made = recorder else { return nil }
        made.stop()
        recorder = nil
        return FileManager.default.fileExists(atPath: file.path) ? file : nil
    }

    static func contentType(for url: URL) -> String {
        switch url.pathExtension.lowercased() {
        case "wav": return "audio/wav"
        case "m4a": return "audio/mp4"
        case "mp3": return "audio/mpeg"
        case "aif", "aiff": return "audio/aiff"
        case "flac": return "audio/flac"
        default: return "application/octet-stream"
        }
    }
}

enum RecordingError: LocalizedError {
    case couldNotStart

    var errorDescription: String? {
        "The recording couldn't start; check that Qwen may use the microphone in System Settings."
    }
}

struct PersonaEditor: View {
    @ObservedObject var model: AppModel
    @State var draft: PersonaDraft
    @State private var rights = ""
    @State private var transcript = ""

    var body: some View {
        Form {
            Section(draft.isNew ? "A new persona" : "Editing \(draft.name)") {
                TextField("Name", text: $draft.name)
                VStack(alignment: .leading, spacing: 4) {
                    Text("Personality: who it is, written to it (\"You are Friday, ...\")")
                    TextEditor(text: $draft.role).frame(minHeight: 90)
                }
                TextField("How its replies sound (optional)", text: $draft.style)
                Picker("Built-in voice", selection: $draft.builtin) {
                    Text("The default voice").tag("")
                    ForEach(model.personas?.voices ?? [], id: \.self) { voice in
                        Text(voice).tag(voice)
                    }
                }
                HStack {
                    Spacer()
                    Button("Hear the built-in voice") {
                        model.preview(slug: model.personas?.active ?? "qwen",
                                      builtin: draft.builtin.isEmpty ? "af_heart" : draft.builtin)
                    }
                }
            }
            if !draft.isNew {
                Section("Its own voice") {
                    if draft.recording {
                        LabeledContent("Recorded", value: draft.rights)
                        if !draft.transcript.isEmpty {
                            Text("It says: \(draft.transcript)").font(.caption).foregroundStyle(.secondary)
                        }
                        HStack {
                            Button("Hear it") { model.preview(slug: draft.slug) }
                            Spacer()
                            Button("Delete the recording", role: .destructive) {
                                model.forgetRecording(slug: draft.slug)
                            }
                        }
                    } else {
                        TextField("Whose voice it is, and why you may use it (needed)", text: $rights)
                        Text("Then press Record and read this aloud, at your usual pace:").font(.caption)
                        Text(VoiceRecorder.passage).italic().fixedSize(horizontal: false, vertical: true)
                        HStack {
                            Button(model.recordingNow ? "Stop, and keep it" : "Record") {
                                if model.recordingNow {
                                    model.stopRecording(slug: draft.slug, rights: rights)
                                } else {
                                    model.startRecording()
                                }
                            }
                            .disabled(rights.trimmingCharacters(in: .whitespaces).isEmpty)
                            Spacer()
                            Button("Use a recording from a file...") {
                                model.importRecording(slug: draft.slug, rights: rights, transcript: transcript)
                            }
                            .disabled(rights.trimmingCharacters(in: .whitespaces).isEmpty)
                        }
                        TextField("What the file says (optional; it helps the cloned voice)", text: $transcript)
                    }
                }
            }
        }
        .formStyle(.grouped)
        .toolbar {
            ToolbarItem(placement: .cancellationAction) {
                Button("Cancel") { model.editing = nil }
            }
            ToolbarItem(placement: .confirmationAction) {
                Button("Save") { model.savePersona(draft) }
                    .disabled(draft.name.trimmingCharacters(in: .whitespaces).isEmpty
                              || draft.role.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
        }
        .frame(minWidth: 540, minHeight: 560)
    }
}

struct SetupSheetView: View {
    @ObservedObject var model: AppModel
    let sheet: SetupSheet

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(sheet.title).font(.title2)
            Text(sheet.intro).fixedSize(horizontal: false, vertical: true)
            if !sheet.fields.isEmpty {
                Form {
                    ForEach(sheet.fields) { field in
                        SetupFieldRow(field: field, model: model)
                    }
                }
                .formStyle(.grouped)
            }
            if !sheet.links.isEmpty {
                HStack {
                    ForEach(sheet.links, id: \.self) { link in
                        Button(link.label) {
                            if let url = URL(string: link.url) {
                                NSWorkspace.shared.open(url)
                            }
                        }
                    }
                }
            }
            ForEach(sheet.checks, id: \.self) { check in
                Text(check.ok || check.fix.isEmpty ? "\(check.ok ? "OK" : "Not yet"): \(check.name), \(check.detail)"
                     : "Not yet: \(check.name), \(check.detail). \(check.fix)")
                    .font(.caption).foregroundStyle(check.ok ? Color.secondary : Color.primary)
            }
            Spacer()
            HStack {
                Spacer()
                Button("Close") { model.sheet = nil }
                if !sheet.fields.isEmpty {
                    Button("Save") { model.saveSetup() }
                        .keyboardShortcut(.defaultAction)
                        .disabled(model.sheetDraft.isEmpty)
                }
            }
        }
        .padding()
        .frame(minWidth: 540, minHeight: 380)
    }
}

/// One field of a setup sheet; what's typed waits in the model's draft until Save.
struct SetupFieldRow: View {
    let field: SetupFieldItem
    @ObservedObject var model: AppModel

    private var current: JSONValue { model.sheetDraft[field.key] ?? field.value }

    private var text: Binding<String> {
        Binding(get: {
            if field.kind == "secret", model.sheetDraft[field.key] == nil { return "" }
            if case .string(let value) = current { return value }
            return ""
        }, set: { model.sheetDraft[field.key] = .string($0) })
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 2) {
            switch field.kind {
            case "secret":
                SecureField(field.value == .string("stored") ? "\(field.label) (stored; type a new one to replace it)"
                            : field.label, text: text)
            case "choice":
                Picker(field.label, selection: text) {
                    ForEach(field.choices, id: \.self) { choice in
                        Text(choice).tag(choice)
                    }
                }
            case "bool":
                Toggle(field.label, isOn: Binding(get: {
                    if case .bool(let on) = current { return on }
                    return false
                }, set: { model.sheetDraft[field.key] = .bool($0) }))
            default:
                TextField(field.label, text: text)
            }
            if !field.help.isEmpty {
                Text(field.help).font(.caption).foregroundStyle(.secondary)
            }
        }
    }
}
