// Everything the panel shows, and every action it takes. The app holds no logic of its own: state comes from the
// core's API (server/api.py), changes go through it, and the conversation runs over the core's audio stream.
import AppKit
import AVFoundation
import QwenKit
import SwiftUI

/// Moving the orb: held (began), dragged (changed), and let go (ended).
enum MovePhase {
    case began, changed, ended
}

enum Tab: String, CaseIterable {
    case home = "Home"
    case chat = "Chat"
    case rules = "Rules"
    case plugins = "Plugins"
    case devices = "Devices"
    case personas = "Personas"

    var symbol: String {
        switch self {
        case .home: return "circle.circle"
        case .chat: return "bubble.left.and.bubble.right"
        case .rules: return "checklist"
        case .plugins: return "puzzlepiece.extension"
        case .devices: return "laptopcomputer.and.iphone"
        case .personas: return "person.2.wave.2"
        }
    }
}

@MainActor
final class AppModel: ObservableObject {
    @Published var summary: Summary?
    @Published var streamState = ""
    @Published var level: Double = 0
    @Published var heard = ""
    @Published var caption = ""
    private var napGuard: NSObjectProtocol?  // held for the app's life: no App Nap
    @Published var problem = ""
    @Published var tab: Tab = .home
    @Published var expanded = false { didSet { onLayoutChange?() } }
    @Published var corner: Corner = .bottomRight { didSet { onLayoutChange?() } }
    @Published var personas: PersonaList? {
        didSet { orbMayHaveResized() }
    }
    @Published var plugins: [PluginInfo] = []
    @Published var devices: DevicesInfo?
    @Published var pairing: PairingCode?
    @Published var voiceID: VoiceIDStatus?
    @Published var rules: RulesInfo?
    @Published var chat: ChatLog?  // this session's transcript, as the core holds it (never saved; decision 41)
    @Published var busy = false

    var onLayoutChange: (() -> Void)?
    var onWorkspace: ((DesktopView) -> Void)?  // the workspace window shows the workbench (WorkspaceWindow.swift)
    var onMove: ((MovePhase) -> Void)?  // the orb held and dragged (OrbButton); the panel controller moves it
    let paths = Paths.current()
    lazy var client = CoreClient(home: paths.home)
    let audio = AudioIO()
    lazy var stream = StreamSession(audio: audio)
    private var core: ChildProcess?
    private var listener: ChildProcess?
    private var timer: Timer?
    private var micAllowed = false
    private var previewPlayer: AVAudioPlayer?
    private var announcedNotices: Set<Int> = []
    let notifications = Notifications()

    // The orb ------------------------------------------------------------------------------------------------------
    var orbMode: OrbMode {
        OrbDynamics.mode(stream: streamState, playing: audio.playing, presence: summary?.presence ?? "dozing",
                         working: summary?.working ?? false, waiting: !(summary?.approvals.isEmpty ?? true))
    }

    var statusLine: String {
        guard let summary = summary else { return core?.gaveUp.isEmpty == false ? core!.gaveUp : "Starting..." }
        if streamState == "live" {
            return "Live mode: say goodbye, or tap the orb, to come back"
        }
        if let current = summary.current {
            return "\(summary.name) is working on \(current.title) (\(current.done) of \(current.total))"
        }
        return "\(summary.name) is \(summary.presence)"
    }

    // Lifecycle ----------------------------------------------------------------------------------------------------
    func start() {
        AppLog.shared.start(home: paths.home)
        AppLog.shared.write("app: started")
        // No App Nap (decision 62): with the display asleep macOS slowed the app's timers, and a sentence was
        // reported played eight hours late; Qwen listens and speaks, so its timing has to hold.
        napGuard = ProcessInfo.processInfo.beginActivity(
            options: [.userInitiatedAllowingIdleSystemSleep, .latencyCritical], reason: "Qwen listens and speaks")
        notifications.onDecision = { [weak self] id, approved in self?.decide(id, approved: approved) }
        notifications.start()
        startChildren()
        audio.onPlayed = { [weak self] id in self?.stream.played(id) }
        audio.onLevel = { [weak self] value, output in
            guard let self = self, output == self.audio.playing else { return }
            self.level = value
        }
        audio.onChanged = { [weak self] in
            guard let self = self else { return }
            if self.stream.helloIsStale { self.stream.disconnect() }
            if !self.audio.problem.isEmpty { self.problem = self.audio.problem }
        }
        stream.onEvent = { [weak self] event in self?.take(event) }
        stream.onClosed = { [weak self] in self?.streamState = "" }
        startAudio()
        timer = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in
            Task { @MainActor in await self?.tick() }
        }
    }

    /// The speakers at once, so Qwen speaks whether or not the microphone is allowed; the microphone once it is.
    private func startAudio() {
        audio.echoWanted = UserDefaults.standard.object(forKey: "echoCancellation") as? Bool ?? true
        audio.micBoost = UserDefaults.standard.object(forKey: "micBoost") as? Bool ?? true
        if !audio.echoWanted {
            AppLog.shared.write("audio: echo cancellation is turned off in the app's settings")
        }
        let status = AVCaptureDevice.authorizationStatus(for: .audio)
        AppLog.shared.write("audio: the microphone is " + Self.describe(status))
        guard status != .authorized else {
            micAllowed = true
            audio.configure(microphone: true)
            if !audio.problem.isEmpty { problem = audio.problem }
            return
        }
        audio.configure(microphone: false)
        AVCaptureDevice.requestAccess(for: .audio) { granted in
            Task { @MainActor in
                AppLog.shared.write("audio: the microphone was " + (granted ? "allowed" : "not allowed"))
                self.micAllowed = granted
                if granted {
                    self.audio.configure(microphone: true)
                    self.problem = self.audio.problem
                } else {
                    self.problem = "Qwen can't hear you: allow the microphone in System Settings > Privacy & "
                        + "Security > Microphone. You can still type, and Qwen still speaks."
                }
            }
        }
    }

    private static func describe(_ status: AVAuthorizationStatus) -> String {
        switch status {
        case .authorized: return "allowed"
        case .notDetermined: return "not asked yet"
        case .denied: return "not allowed (System Settings > Privacy & Security > Microphone)"
        case .restricted: return "restricted"
        @unknown default: return "in an unknown state"
        }
    }

    func quit() {
        stream.disconnect()
        listener?.stop()
        core?.stop(grace: 8)
    }

    private func startChildren() {
        guard let command = paths.command else {
            problem = "The qwenbot command wasn't found; run Install.command again."
            return
        }
        let environment = paths.environment
        let made = ChildProcess(name: "core", executable: command, arguments: ["serve"], environment: environment,
                                log: paths.log("core"))
        made.onChange = { [weak self] in self?.objectWillChange.send() }
        made.start()
        core = made
        let wake = ChildProcess(name: "wake listener", executable: command,
                                arguments: ["wakeword", "listen", "--parent", String(getpid())],
                                environment: environment, log: paths.log("wake"))
        wake.start()
        listener = wake
    }

    private func tick() async {
        do {
            let fresh: Summary = try await client.get("/api/summary")
            summary = fresh
            if let active = fresh.persona?.slug, personas?.active != active,  // the orb follows the persona
               let list: PersonaList = try? await client.get("/api/personas") {
                personas = list
            }
            orbMayHaveResized()
            if let wanted = Corner(rawValue: fresh.corner), wanted != corner { corner = wanted }
            if let version = fresh.chatVersion, version != chat?.version, expanded, tab == .chat {
                await loadChat()
            }
            for notice in fresh.notices where !announcedNotices.contains(notice.id) {
                announcedNotices.insert(notice.id)
                notifications.post(notice, approval: fresh.approvals.first { $0.id == notice.target })
            }
            if !stream.connected && !stream.connecting, let address = try? client.address() {
                stream.connect(to: address)
            }
            // Always listening while the stream is up: the core answers only its name, an open conversation, and
            // its own updates, and drops the rest unheard (voice/address.py).
            // Live mode has its own microphone (decision 55): the app lets go of it meanwhile.
            audio.set(capture: micAllowed && stream.connected && streamState != "live")
            if !problem.isEmpty && problem.hasPrefix("Qwen's core") { problem = "" }
        } catch CoreError.notRunning {
            summary = nil
        } catch {
            if let core = core, !core.gaveUp.isEmpty {
                problem = core.gaveUp
            }
        }
    }

    private func take(_ event: StreamEvent) {
        switch event {
        case .state(let state):
            streamState = state
            if state == "live" {
                audio.set(capture: false)
            }
        case .heard(let text, _):
            heard = text
        case .say(_, let text, _):
            caption = caption.isEmpty || streamState != "speaking" ? text : caption + " " + text
            chatSoon()
        case .reply(let say, _):
            caption = say
        case .shown(let announced):
            caption = announced.show
        case .done:
            chatSoon()
        case .error(let message):
            problem = message
        default:
            break
        }
    }

    // Conversation -------------------------------------------------------------------------------------------------
    /// The orb was tapped: wake and listen, or stop talking if Qwen is speaking.
    /// The orb's look: the active persona's (decision 59), or Qwen's own.
    var orbLook: OrbLook {
        let active = summary?.persona?.slug ?? personas?.active
        return personas?.personas.first { $0.slug == active }?.orb ?? OrbLook()
    }

    /// The closed orb's side, in points: 196 at its usual size.
    var orbSide: CGFloat {
        CGFloat(196.0 * min(1.5, max(0.6, orbLook.size)))
    }

    private var placedSide: CGFloat = 196

    private func orbMayHaveResized() {
        let side = orbSide
        if side != placedSide {
            placedSide = side
            onLayoutChange?()
        }
    }

    func talk() {
        if streamState == "live" {  // back from Live mode (decision 55)
            Task { _ = try? await client.post("/api/live", ["on": false], as: Ignored.self) }
            return
        }
        if orbMode == .speaking {
            stream.stop()
            return
        }
        if streamState == "listening" {  // the conversation is open: a tap ends it (decision 54)
            stream.end()
            heard = ""
            return
        }
        caption = ""
        heard = ""
        Task { _ = try? await client.post("/api/wake", ["listen": true], as: Ignored.self) }
    }

    func send(_ text: String) {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        heard = trimmed
        caption = ""
        if stream.connected {
            stream.type(trimmed)
        } else {
            act {
                _ = try await self.client.post("/api/say", ["text": trimmed], as: Ignored.self)
                await self.loadChat()  // the answer, in the Chat tab at once
            }
        }
        chatSoon()
    }

    func decide(_ id: String, approved: Bool) {
        act { _ = try await self.client.post("/api/approvals/\(id)", ["approved": approved], as: Ignored.self) }
    }

    func answer(_ project: String, _ text: String) {
        act {
            _ = try await self.client.post("/api/projects/\(project)/answer", ["answer": text], as: Ignored.self)
        }
    }

    func project(_ id: String, _ action: String) {
        act { _ = try await self.client.post("/api/projects/\(id)/\(action)", as: Ignored.self) }
    }

    func setCorner(_ corner: Corner) {
        self.corner = corner
        act { _ = try await self.client.post("/api/settings", ["changes": ["corner": corner.rawValue]], as: Ignored.self) }
    }

    // Tabs ---------------------------------------------------------------------------------------------------------
    func refresh(_ tab: Tab) {
        act {
            switch tab {
            case .plugins: self.plugins = try await self.client.get("/api/plugins")
            case .devices:
                self.devices = try await self.client.get("/api/devices")
                self.voiceID = try await self.client.get("/api/voiceid")
            case .personas: self.personas = try await self.client.get("/api/personas")
            case .rules: self.rules = try await self.client.get("/api/rules")
            case .chat: self.chat = try await self.client.get("/api/chat")
            case .home: break
            }
        }
    }

    /// The transcript again, without the busy spinner: it changes with every sentence Qwen says.
    func loadChat() async {
        if let fresh: ChatLog = try? await client.get("/api/chat") {
            chat = fresh
        }
    }

    /// While the Chat tab is open, a sentence said or a turn done shows there at once, not at the next tick.
    private func chatSoon() {
        guard expanded, tab == .chat else { return }
        Task { await self.loadChat() }
    }

    func clearChat() {
        act { self.chat = try await self.client.post("/api/chat/clear", as: ChatLog.self) }
    }

    func addRule(_ text: String, appliesTo: String) {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        act {
            _ = try await self.client.post("/api/rules", ["text": trimmed, "applies_to": appliesTo], as: Ignored.self)
            self.rules = try await self.client.get("/api/rules")
        }
    }

    func removeRule(_ id: String) {
        act {
            _ = try await self.client.post("/api/rules/\(id)/delete", as: Ignored.self)
            self.rules = try await self.client.get("/api/rules")
        }
    }

    func resetStyle() {
        act {
            _ = try await self.client.post("/api/style/reset", as: Ignored.self)
            self.rules = try await self.client.get("/api/rules")
        }
    }

    func forgetFact(_ fact: String) {
        act {
            _ = try await self.client.post("/api/memory/forget", ["fact": fact], as: Ignored.self)
            self.rules = try await self.client.get("/api/rules")
        }
    }

    func usePersona(_ slug: String) {
        act {
            _ = try await self.client.post("/api/personas/\(slug)/use", as: Ignored.self)
            self.personas = try await self.client.get("/api/personas")
        }
    }

    func savePersona(_ fields: [String: Any], new: Bool) {
        var body = fields
        body["new"] = new
        act {
            _ = try await self.client.post("/api/personas", body, as: Ignored.self)
            self.personas = try await self.client.get("/api/personas")
        }
    }

    func personaAction(_ slug: String, _ action: String, _ body: [String: Any] = [:]) {
        act {
            _ = try await self.client.post("/api/personas/\(slug)/\(action)", body, as: Ignored.self)
            self.personas = try await self.client.get("/api/personas")
        }
    }

    func uploadClip(_ slug: String, file: URL, transcript: String, rights: String) {
        act {
            let data = try Data(contentsOf: file)
            _ = try await self.client.upload("/api/personas/\(slug)/clip", data: data,
                                             query: ["type": file.pathExtension.lowercased(),
                                                     "transcript": transcript, "rights": rights])
            self.personas = try await self.client.get("/api/personas")
        }
    }

    func preview(_ slug: String, voice: String) {
        act {
            var parts = URLComponents()
            parts.queryItems = [URLQueryItem(name: "voice", value: voice)]
            let data = try await self.client.data("/api/personas/\(slug)/preview?\(parts.percentEncodedQuery ?? "")")
            self.previewPlayer = try AVAudioPlayer(data: data)
            self.previewPlayer?.play()
        }
    }

    func designVoice(_ slug: String, description: String) {
        act {
            _ = try await self.client.post("/api/personas/\(slug)/design", ["description": description],
                                           as: Ignored.self)
            self.personas = try await self.client.get("/api/personas")
        }
    }

    // The Customize panel (decision 39): the core keeps the sliders, learns, and says what changed.
    func setTraits(_ slug: String, _ values: [String: Double]) {
        personaAction(slug, "traits", ["values": values])
    }

    func setGrow(_ slug: String, _ enabled: Bool) {
        personaAction(slug, "grow", ["enabled": enabled])
    }

    func undoChange(_ slug: String, _ id: String) {
        personaAction(slug, "changes/\(id)/undo")
    }

    func keepChanges(_ slug: String) {
        personaAction(slug, "changes/keep")
    }

    func resetChanges(_ slug: String) {
        personaAction(slug, "changes/reset")
    }

    /// Only the built-in voice: the core keeps everything else about the persona as it was.
    func setVoice(_ slug: String, builtin: String) {
        act {
            _ = try await self.client.post("/api/personas", ["slug": slug, "voice": ["builtin": builtin]],
                                           as: Ignored.self)
            self.personas = try await self.client.get("/api/personas")
        }
    }

    /// A voice with an accent the built-in voices don't have, designed from the persona's settings by the core.
    func designAccent(_ slug: String, accent: String, gender: String) {
        act {
            _ = try await self.client.post("/api/personas/\(slug)/design", ["accent": accent, "gender": gender],
                                           as: Ignored.self)
            self.personas = try await self.client.get("/api/personas")
        }
    }

    func enrollVoice(file: URL) {
        act {
            let data = try Data(contentsOf: file)
            _ = try await self.client.upload("/api/voiceid/enroll", data: data, query: [:])
            self.voiceID = try await self.client.get("/api/voiceid")
        }
    }

    func deleteVoiceprint() {
        act { self.voiceID = try await self.client.post("/api/voiceid/delete", as: VoiceIDStatus.self) }
    }

    func pluginAction(_ name: String, _ action: String, _ body: [String: Any] = [:]) {
        act {
            _ = try await self.client.post("/api/plugins/\(name)/\(action)", body, as: Ignored.self)
            self.plugins = try await self.client.get("/api/plugins")
        }
    }

    func addPlugin(name: String, command: String) {
        act {
            _ = try await self.client.post("/api/plugins", ["name": name, "command": command], as: Ignored.self)
            self.plugins = try await self.client.get("/api/plugins")
        }
    }

    func pair() {
        act { self.pairing = try await self.client.post("/api/devices/pair", as: PairingCode.self) }
    }

    func removeDevice(_ name: String) {
        act {
            let escaped = name.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? name
            _ = try await self.client.post("/api/devices/\(escaped)/remove", as: Ignored.self)
            self.devices = try await self.client.get("/api/devices")
        }
    }

    func setRemote(_ enabled: Bool) {
        act {
            _ = try await self.client.post("/api/devices/remote", ["enabled": enabled], as: Ignored.self)
            self.devices = try await self.client.get("/api/devices")
        }
    }

    func target(_ id: String, _ action: String) {
        act {
            _ = try await self.client.post("/api/targets/\(id)/\(action)", as: Ignored.self)
            self.devices = try await self.client.get("/api/devices")
        }
    }

    /// Qwen's workspace window (decision 43): the core boots the workbench if it must, opens the tunnel to its
    /// desktop, and answers with the link; the window shows it beside the trail of what Qwen does there.
    func openWorkspace(viewOnly: Bool = true) {
        act {
            // The workbench running and where it is; then the app itself connects there, which is what makes macOS
            // ask for Local Network permission (LocalNetwork.swift): refused, the core's tunnel can't get through.
            let booted = try await self.client.post("/api/targets/workbench/boot", as: WorkbenchAddress.self)
            if !booted.address.isEmpty, await LocalNetwork.ask(host: booted.address) == .denied {
                throw CoreError.refused(status: 403, message: LocalNetwork.advice)
            }
            let view = try await self.desktopView(viewOnly: viewOnly)
            self.onWorkspace?(view)
        }
    }

    /// The link to the workbench's desktop: watching only, or with the mouse and keyboard.
    func desktopView(viewOnly: Bool) async throws -> DesktopView {
        try await client.post("/api/targets/workbench/desktop", ["view_only": viewOnly], as: DesktopView.self)
    }

    /// What Qwen has run and written in the workbench this session, for the workspace window.
    func loadTrail() async -> WorkTrail? {
        try? await client.get("/api/workspace")
    }

    func setMacApproval(_ mode: String) {
        act {
            _ = try await self.client.post("/api/settings", ["changes": ["noca.mac_approval": mode]], as: Ignored.self)
            self.devices = try await self.client.get("/api/devices")
        }
    }

    /// Run an action, show its error in words, and never leave the spinner on.
    private func act(_ work: @escaping () async throws -> Void) {
        busy = true
        Task {
            do {
                try await work()
                self.problem = ""
            } catch {
                self.problem = error.localizedDescription
            }
            self.busy = false
        }
    }
}
