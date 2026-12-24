// The app's state and actions, on the main actor. It keeps nothing of Qwen's own: the state, tasks, personas,
// capabilities, memory, and settings come from the core's API each time (Q-APP3, Q-APP6), and every change goes back
// to it. What's here is what only the app can do: run the core's processes (Q-APP5), the audio (Q-APP4), the
// notifications, the location, and starting at login.
import AppKit
import AVFoundation
import Foundation
import QwenKit
import UniformTypeIdentifiers

enum Tab: String, CaseIterable, Identifiable {
    case now, tasks, personas, capabilities, memory, settings

    var id: String { rawValue }
}

/// A line of the conversation in the Now tab.
struct Line: Identifiable, Equatable {
    let id = UUID()
    var who: String
    var text: String
    var detail = ""
    var announcement = 0
}

@MainActor
final class AppModel: ObservableObject {
    @Published var tab: Tab = .now
    @Published private(set) var summary: Summary?
    @Published private(set) var conversation = ""
    @Published private(set) var transcript: [Line] = []
    @Published private(set) var tasks: TaskList?
    @Published private(set) var personas: PersonaList?
    @Published private(set) var capabilities: CapabilityList?
    @Published private(set) var memory: MemoryList?
    @Published private(set) var settings: SettingsList?
    @Published var draft: [String: JSONValue] = [:]
    @Published var message = ""
    @Published private(set) var problem = ""
    @Published private(set) var starting = false
    @Published private(set) var microphone = "not asked yet"
    @Published var micOn = true
    @Published var editing: PersonaDraft?
    @Published var sheet: SetupSheet?
    @Published var sheetDraft: [String: JSONValue] = [:]
    @Published private(set) var recordingNow = false

    private(set) var paths: Paths
    private(set) var client: CoreClient
    let audio = AudioIO()
    private(set) lazy var stream = StreamSession(audio: audio)
    let notifications = Notifications()
    let location = LocationReporter()
    private let window = MainWindow()
    private var voiceServer: ChildProcess?
    private var listener: ChildProcess?
    private var ticker: Timer?
    private var lastNotice = -1
    private var polling = false
    private var stoppedByOwner = false
    private var unhealthy = 0
    private var micAllowed = false
    private var lastRefresh = Date.distantPast
    private var qwenLine: UUID?
    private let recorder = VoiceRecorder()
    private var player: AVAudioPlayer?

    init() {
        paths = Paths.current()
        client = CoreClient(home: paths.home)
    }

    var look: MenuLook { MenuState.look(summary: summary, conversation: conversation, starting: starting) }

    var currentTask: String { summary?.current ?? "" }

    /// The lifecycle's state, in words, for the Now tab.
    var stateDetail: String {
        guard let life = summary?.lifecycle else { return summary == nil ? problem : "" }
        return life.why.isEmpty ? "Since \(life.since)." : "\(life.why.prefix(1).uppercased())\(life.why.dropFirst())."
    }

    var voiceServerProblem: String { voiceServer?.gaveUp ?? "" }

    var permissionsSummary: [(String, String)] {
        [("Microphone", microphone), ("Location", location.state),
         ("Notifications", notifications.available ? (notifications.allowed ? "on" : "off") : "needs the app bundle"),
         ("Starting at login", LoginItem.state),
         ("Echo cancellation", audio.echoCancelled ? "on" : "off")]
    }

    // Starting and stopping ------------------------------------------------------------------------------------
    func start() {
        notifications.onAnswer = { [weak self] target, approve in self?.decide(target, approve: approve) }
        notifications.onOpen = { [weak self] in self?.openWindow(.tasks) }
        notifications.setUp()
        location.onFix = { [weak self] fix in self?.report(fix) }
        location.start()
        audio.onPlayed = { [weak self] id in self?.stream.played(id) }
        audio.onChanged = { [weak self] in self?.audioChanged() }
        stream.onEvent = { [weak self] event in self?.handle(event) }
        stream.onClosed = { [weak self] in self?.conversation = "" }
        askForTheMicrophone()
        ticker = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in
            Task { @MainActor in
                await self?.tick()
            }
        }
        Task { await tick() }
    }

    /// The app is quitting: the stream closes, and the processes the app started stop (the voice server stops the
    /// local models it started); one run by launchd is left running.
    func quit() {
        ticker?.invalidate()
        stream.disconnect()
        listener?.stop(grace: 1)
        voiceServer?.stop()
    }

    func openWindow(_ tab: Tab? = nil) {
        if let tab = tab {
            self.tab = tab
        }
        window.show(model: self)
        refresh(force: true)
    }

    /// The core changed settings, the persona, or capabilities, which it applies after a restart.
    func restartCore() {
        message = "Qwen is restarting to use that."
        voiceServer?.willRestart()
        stream.disconnect()
        Task {
            do {
                try await client.restart()
            } catch {
                message = "Qwen couldn't restart itself: \(error.localizedDescription)"
            }
        }
    }

    func startAgain() {
        stoppedByOwner = false
        problem = ""
        if let server = voiceServer {
            server.startAgain()
        } else {
            startVoiceServer()
        }
    }

    /// The home folder or the `assistant` command changed in Settings (kept in the app's own defaults).
    func usePaths(home: String, assistant: String) {
        UserDefaults.standard.set(home, forKey: "home")
        UserDefaults.standard.set(assistant, forKey: "assistant")
        let wanted = Paths.current()
        if wanted != paths {
            quit()
            paths = wanted
            client = CoreClient(home: paths.home)
            voiceServer = nil
            listener = nil
            summary = nil
            start()
        }
    }

    // The poll ---------------------------------------------------------------------------------------------------
    func tick() async {
        guard !polling else { return }
        polling = true
        defer { polling = false }
        do {
            let found = try await client.summary(after: max(lastNotice, 0), canNotify: notifications.allowed)
            unhealthy = 0
            arrived(found)
        } catch CoreError.refused(let status, let text) where status == 404 {
            summary = nil
            problem = "The voice server is older than this app (\(text)). Update the repository, then restart it."
        } catch {
            summary = nil
            await coreIsMissing(error)
        }
        audio.set(capture: wantsTheMicrophone)
        if Date().timeIntervalSince(lastRefresh) > 3 {
            refresh()
        }
    }

    private func arrived(_ found: Summary) {
        summary = found
        starting = false
        problem = ""
        if lastNotice < 0 {
            lastNotice = found.last
        } else {
            for note in found.notifications where note.id > lastNotice {
                notifications.post(note)
            }
            lastNotice = max(lastNotice, found.last)
        }
        if let address = ServerAddress.read(home: paths.home) {
            if stream.helloIsStale {
                stream.disconnect()
            }
            if found.speech && !stream.connected && !stream.connecting && micAllowed {
                stream.connect(to: address)
            }
        }
        updateListener(found)
        notifications.refresh()
    }

    private func coreIsMissing(_ error: Error) async {
        if stream.connected || stream.connecting {
            stream.disconnect()
            conversation = ""
        }
        if let server = voiceServer, server.isActive {
            starting = true
            return
        }
        if let address = ServerAddress.read(home: paths.home) {
            let answers = await client.healthy(address)
            unhealthy = answers ? 0 : unhealthy + 1
            if unhealthy < 5 {
                problem = "The voice server isn't answering yet."
                return
            }
        }
        if !voiceServerProblem.isEmpty {
            problem = voiceServerProblem
            starting = false
        } else if !stoppedByOwner {
            startVoiceServer()
        }
    }

    private func startVoiceServer() {
        guard let assistant = paths.assistant else {
            problem = "Qwen doesn't know where the assistant command is. Run macos/Qwen/build.sh from the repository "
                + "with its .venv active, or set it in Settings."
            return
        }
        if voiceServer == nil {
            let server = ChildProcess(name: "the voice server", executable: assistant, arguments: ["voice", "--serve"],
                                      environment: paths.environment, log: paths.log("voice"))
            server.onChange = { [weak self] in self?.objectWillChange.send() }
            voiceServer = server
        }
        starting = true
        voiceServer?.start()
    }

    /// The wake listener runs while the phrase is set and trained, and the microphone is allowed (Q-WAKE1, Q-WAKE2).
    private func updateListener(_ found: Summary) {
        guard let assistant = paths.assistant else { return }
        let wanted = found.wake.ready && micAllowed
        if wanted && listener == nil {
            listener = ChildProcess(name: "the wake listener", executable: assistant,
                                    arguments: ["wakeword", "listen", "--parent", String(getpid())],
                                    environment: paths.environment, log: paths.log("wake"))
        }
        guard let listener = listener else { return }
        if wanted && !listener.isActive && listener.gaveUp.isEmpty {
            listener.start()
        } else if !wanted && listener.isActive {
            listener.stop(grace: 1)
        }
    }

    // The conversation -----------------------------------------------------------------------------------------
    private var wantsTheMicrophone: Bool {
        let taking = ["listening", "hearing", "thinking", "speaking"].contains(conversation)
        return micOn && micAllowed && stream.connected && taking
    }

    private func handle(_ event: StreamEvent) {
        switch event {
        case .state(let state):
            conversation = state
            audio.set(capture: wantsTheMicrophone)
        case .heard(let text, let final):
            if final && !text.isEmpty {
                add(Line(who: "You", text: text))
                qwenLine = nil
            }
        case .say(_, let text, _):
            if let id = qwenLine, let index = transcript.firstIndex(where: { $0.id == id }) {
                transcript[index].text += " " + text
            } else {
                let line = Line(who: summary?.name ?? "Qwen", text: text)
                qwenLine = line.id
                add(line)
            }
        case .reply(_, let show):
            if !show.isEmpty, let id = qwenLine, let index = transcript.firstIndex(where: { $0.id == id }) {
                transcript[index].detail = show
            }
        case .done:
            qwenLine = nil
            refresh(force: true)
        case .shown(let note):
            add(Line(who: summary?.name ?? "Qwen", text: note.say, detail: note.show,
                     announcement: note.kind.isEmpty ? 0 : note.id))
            qwenLine = nil
        case .error(let text):
            problem = text
        default:
            break
        }
    }

    private func add(_ line: Line) {
        transcript.append(line)
        if transcript.count > 200 {
            transcript.removeFirst(transcript.count - 200)
        }
    }

    func type(_ text: String) {
        let request = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !request.isEmpty else { return }
        add(Line(who: "You", text: request))
        qwenLine = nil
        if stream.connected {
            stream.type(request)
            return
        }
        Task {
            do {
                for reply in try await client.say(request) {
                    add(Line(who: summary?.name ?? "Qwen", text: reply))
                }
            } catch {
                message = error.localizedDescription
            }
        }
    }

    func stopSpeaking() {
        stream.stop()
    }

    func gotIt(_ line: Line) {
        guard line.announcement > 0 else { return }
        stream.ack(line.announcement)
        if let index = transcript.firstIndex(of: line) {
            transcript[index].announcement = 0
        }
    }

    private func audioChanged() {
        if !audio.problem.isEmpty {
            message = audio.problem
        }
        if stream.helloIsStale {
            stream.disconnect()
        }
    }

    private func askForTheMicrophone() {
        switch AVCaptureDevice.authorizationStatus(for: .audio) {
        case .authorized:
            microphoneAllowed(true)
        case .notDetermined:
            microphone = "waiting for your answer"
            AVCaptureDevice.requestAccess(for: .audio) { granted in
                Task { @MainActor [weak self] in
                    self?.microphoneAllowed(granted)
                }
            }
        default:
            microphoneAllowed(false)
        }
    }

    private func microphoneAllowed(_ granted: Bool) {
        micAllowed = granted
        microphone = granted ? "on" : "off: allow Qwen in System Settings > Privacy & Security > Microphone"
        if granted {
            audio.configure()
            if !audio.problem.isEmpty {
                message = audio.problem
            }
        }
    }

    // The lifecycle and approvals ------------------------------------------------------------------------------
    func lifecycle(_ action: String, listen: Bool = false) {
        Task {
            do {
                try await client.lifecycle(action, listen: listen)
                await tick()
            } catch {
                message = error.localizedDescription
            }
        }
    }

    func decide(_ target: String, approve: Bool) {
        Task {
            do {
                let said = try await client.decide(target: target, approve: approve)
                message = said.isEmpty ? (approve ? "Approved." : "Declined.") : said
                refresh(force: true)
            } catch {
                message = error.localizedDescription
            }
        }
    }

    private func report(_ fix: LocationReport) {
        Task {
            try? await client.report(fix)
        }
    }

    // The tabs -------------------------------------------------------------------------------------------------
    /// Fetch what the open tab shows (every few seconds while the window is open, and after every change).
    func refresh(force: Bool = false) {
        guard window.isVisible || force, summary != nil else { return }
        lastRefresh = Date()
        let shown = tab
        Task {
            do {
                switch shown {
                case .now: break
                case .tasks: tasks = try await client.tasks()
                case .personas: personas = try await client.personas()
                case .capabilities:
                    if capabilities == nil || force {
                        capabilities = try await client.capabilities()
                    }
                case .memory: memory = try await client.memory()
                case .settings:
                    if settings == nil || force {
                        settings = try await client.settings()
                        draft = [:]
                    }
                }
            } catch {
                message = error.localizedDescription
            }
        }
    }

    /// Run a change on the core, show what it says, refresh the tab, and restart the core when it asks.
    func change(_ work: @escaping () async throws -> Said) {
        Task {
            do {
                let said = try await work()
                message = said.say
                if said.restart == true {
                    restartCore()
                }
                refresh(force: true)
            } catch {
                message = error.localizedDescription
            }
        }
    }

    func checkCapabilities() {
        Task {
            do {
                message = "Checking each capability..."
                capabilities = try await client.capabilities(check: true)
                message = ""
            } catch {
                message = error.localizedDescription
            }
        }
    }

    func saveSettings() {
        var values = draft
        guard !values.isEmpty else { return }
        for item in settings?.settings ?? [] where item.kind == "list" {
            if case .string(let typed) = values[item.key] ?? .null {
                values[item.key] = .list(typed.split(separator: ",").map {
                    $0.trimmingCharacters(in: .whitespaces)
                }.filter { !$0.isEmpty })
            }
        }
        change { [client] in try await client.change(settings: values) }
    }

    func setLoginItem(_ on: Bool) {
        let said = LoginItem.set(on)
        message = said.isEmpty ? "Starting at login is \(on ? "on" : "off")." : said
        objectWillChange.send()
    }

    func openPrivacy(_ pane: String) {
        if let url = URL(string: "x-apple.systempreferences:com.apple.preference.security?\(pane)") {
            NSWorkspace.shared.open(url)
        }
    }

    // Personas (Q-PERS1, Q-PERS2) ------------------------------------------------------------------------------
    func newPersona() {
        editing = PersonaDraft(isNew: true)
    }

    func edit(_ persona: PersonaItem) {
        editing = PersonaDraft(persona)
    }

    func savePersona(_ draft: PersonaDraft) {
        let slug = draft.isNew ? uniqueSlug(PersonaDraft.slug(for: draft.name)) : draft.slug
        editing = nil
        change { [client] in
            try await client.savePersona(slug: slug, name: draft.name, role: draft.role, style: draft.style,
                                         builtin: draft.builtin, new: draft.isNew)
        }
    }

    func duplicate(_ persona: PersonaItem) {
        let slug = uniqueSlug("\(persona.slug)-copy")
        change { [client] in
            try await client.duplicatePersona(from: persona.slug, slug: slug, name: "\(persona.name) (copy)")
        }
    }

    /// Play a sample: a persona's own voice, or a built-in one.
    func preview(slug: String, builtin: String = "") {
        Task {
            do {
                let sample = try await client.preview(slug: slug, builtin: builtin)
                guard let audio = sample.audio else { return }
                player = try AVAudioPlayer(data: audio)
                player?.play()
                message = sample.cloned ? "That's the cloned voice." : "That's the built-in voice \(sample.voice)."
            } catch {
                message = error.localizedDescription
            }
        }
    }

    func startRecording() {
        do {
            try recorder.start()
            recordingNow = true
        } catch {
            message = error.localizedDescription
        }
    }

    /// Stop the guided reading and keep it for `slug`, with what was read as its transcript.
    func stopRecording(slug: String, rights: String) {
        recordingNow = false
        guard let file = recorder.stop(), let audio = try? Data(contentsOf: file) else {
            message = "Nothing was recorded; check the microphone in System Settings."
            return
        }
        keep(audio, type: "audio/wav", slug: slug, rights: rights, transcript: VoiceRecorder.passage)
    }

    func importRecording(slug: String, rights: String, transcript: String) {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.audio]
        panel.allowsMultipleSelection = false
        NSApp.activate(ignoringOtherApps: true)
        guard panel.runModal() == .OK, let url = panel.url, let audio = try? Data(contentsOf: url) else { return }
        keep(audio, type: VoiceRecorder.contentType(for: url), slug: slug, rights: rights, transcript: transcript)
    }

    func forgetRecording(slug: String) {
        editing = nil
        change { [client] in try await client.forgetRecording(slug: slug) }
    }

    private func keep(_ audio: Data, type: String, slug: String, rights: String, transcript: String) {
        editing = nil
        change { [client] in
            try await client.uploadRecording(audio, type: type, slug: slug, rights: rights, transcript: transcript)
        }
    }

    private func uniqueSlug(_ base: String) -> String {
        let taken = Set(personas?.personas.map(\.slug) ?? [])
        let root = String((base.isEmpty ? "persona" : base).prefix(28))
        var slug = root
        var number = 2
        while taken.contains(slug) {
            slug = "\(root)-\(number)"
            number += 1
        }
        return slug
    }

    // Setup sheets (Q-PLUG2) -----------------------------------------------------------------------------------
    func openSetup(_ name: String) {
        Task {
            do {
                sheetDraft = [:]
                sheet = try await client.setupSheet(name)
            } catch {
                message = error.localizedDescription
            }
        }
    }

    func saveSetup() {
        guard let name = sheet?.name else { return }
        let values = sheetDraft
        Task {
            do {
                let said = try await client.setUp(name, values: values)
                message = said.say
                sheetDraft = [:]
                sheet = try await client.setupSheet(name)
                capabilities = try await client.capabilities()
            } catch {
                message = error.localizedDescription
            }
        }
    }
}
