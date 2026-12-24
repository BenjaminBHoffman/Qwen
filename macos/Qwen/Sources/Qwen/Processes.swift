// The processes the app runs for Qwen (ported from the old project): the core (`qwenbot serve`, which starts and
// stops the model servers itself) and the wake listener (`qwenbot wakeword listen --parent <the app>`). Both are the
// app's own children, started with Process (posix_spawn), so macOS counts their microphone use as the app's. A child
// that exits is started again, soon and then later, at most three times in five minutes; after that the app shows
// the last line of its log and waits for the owner.
import Foundation
import QwenKit  // RestartPolicy
import ServiceManagement

/// The home folder and the `qwenbot` command: the app's own setting, else what build.sh wrote into Info.plist.
struct Paths: Equatable {
    var home: URL
    var command: URL?

    /// The children's PATH: Homebrew, NOCA's ~/.local/bin, then the system's.
    static var searchPath: String {
        "/opt/homebrew/bin:/usr/local/bin:\(NSHomeDirectory())/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    }

    static func current(defaults: UserDefaults = .standard, info: [String: Any] = Bundle.main.infoDictionary ?? [:])
        -> Paths {
        let homeText = defaults.string(forKey: "home") ?? (info["QwenHome"] as? String) ?? "~/qwen-home"
        var commandText = defaults.string(forKey: "command") ?? (info["QwenCommand"] as? String) ?? ""
        let home = URL(fileURLWithPath: (homeText as NSString).expandingTildeInPath)
        if commandText.isEmpty {
            commandText = home.appendingPathComponent("venv/bin/qwenbot").path
        }
        var command: URL?
        let path = (commandText as NSString).expandingTildeInPath
        if FileManager.default.isExecutableFile(atPath: path) {
            command = URL(fileURLWithPath: path)
        }
        return Paths(home: home, command: command)
    }

    /// The children's environment: the app's, with launchd's PATH, the home folder, and unbuffered output, so each
    /// line reaches the log as it's written.
    var environment: [String: String] {
        var values = ProcessInfo.processInfo.environment
        values["PATH"] = Paths.searchPath
        values["QWEN_HOME"] = home.path
        values["DOCKER_HOST"] = "unix://\(NSHomeDirectory())/.colima/default/docker.sock"
        values["PYTHONUNBUFFERED"] = "1"
        return values
    }

    func log(_ name: String) -> URL {
        home.appendingPathComponent("data").appendingPathComponent("logs").appendingPathComponent("app-\(name).log")
    }
}

/// One child process, started again when it exits, within its RestartPolicy.
@MainActor
final class ChildProcess {
    let name: String
    private let executable: URL
    private let arguments: [String]
    private let environment: [String: String]
    private let logFile: URL
    private var process: Process?
    private var policy = RestartPolicy()
    private var stopping = false
    private var expectRestart = false
    private var scheduled = false
    private(set) var gaveUp = ""
    var onChange: (() -> Void)?

    init(name: String, executable: URL, arguments: [String], environment: [String: String], log: URL) {
        self.name = name
        self.executable = executable
        self.arguments = arguments
        self.environment = environment
        self.logFile = log
    }

    var isRunning: Bool { process?.isRunning ?? false }

    /// Running, or about to be started again.
    var isActive: Bool { isRunning || scheduled }

    func start() {
        guard !isRunning else { return }
        stopping = false
        scheduled = false
        gaveUp = ""
        policy.started(at: ProcessInfo.processInfo.systemUptime)
        do {
            let child = Process()
            child.executableURL = executable
            child.arguments = arguments
            child.environment = environment
            let output = try logHandle()
            child.standardOutput = output
            child.standardError = output
            child.terminationHandler = { [weak self] finished in
                let status = finished.terminationStatus
                Task { @MainActor in
                    self?.exited(status: status)
                }
            }
            try child.run()
            process = child
        } catch {
            gaveUp = "Couldn't start \(name): \(error.localizedDescription)"
        }
        onChange?()
    }

    /// The owner pressed Start: count afresh.
    func startAgain() {
        policy.reset()
        start()
    }

    /// The next exit is one the app asked for (to apply a setting), so it's started again at once, uncounted.
    func willRestart() {
        expectRestart = true
    }

    /// Stop for good (the app is quitting, or the child isn't needed): SIGTERM, then SIGKILL after `grace`.
    func stop(grace: TimeInterval = 3) {
        stopping = true
        scheduled = false
        guard let child = process, child.isRunning else { return }
        child.terminate()
        let deadline = Date().addingTimeInterval(grace)
        while child.isRunning && Date() < deadline {
            Thread.sleep(forTimeInterval: 0.05)
        }
        if child.isRunning {
            kill(child.processIdentifier, SIGKILL)
        }
    }

    /// The last thing it wrote, for the owner: usually why it stopped.
    func lastLine() -> String {
        guard let handle = try? FileHandle(forReadingFrom: logFile) else { return "" }
        defer { try? handle.close() }
        let size = (try? handle.seekToEnd()) ?? 0
        try? handle.seek(toOffset: size > 4096 ? size - 4096 : 0)
        let data = (try? handle.readToEnd()) ?? Data()
        let lines = String(decoding: data, as: UTF8.self).split(whereSeparator: \.isNewline)
        return lines.last.map { String($0).trimmingCharacters(in: .whitespaces) } ?? ""
    }

    private func exited(status: Int32) {
        process = nil
        defer { onChange?() }
        if stopping {
            return
        }
        if expectRestart {
            expectRestart = false
            policy.reset()
            start()
            return
        }
        let now = ProcessInfo.processInfo.systemUptime
        guard let delay = policy.delay(at: now) else {
            let line = lastLine()
            gaveUp = "\(name.prefix(1).uppercased())\(name.dropFirst()) keeps stopping (exit \(status))"
                + (line.isEmpty ? "." : ": \(line)")
            return
        }
        scheduled = true
        DispatchQueue.main.asyncAfter(deadline: .now() + delay) { [weak self] in
            Task { @MainActor in
                guard let self = self, self.scheduled, !self.stopping else { return }
                self.start()
            }
        }
    }

    /// The log, appended to; one over 2 MB is kept as `.1` and started afresh.
    private func logHandle() throws -> FileHandle {
        let manager = FileManager.default
        try manager.createDirectory(at: logFile.deletingLastPathComponent(), withIntermediateDirectories: true)
        if let size = (try? manager.attributesOfItem(atPath: logFile.path))?[.size] as? Int, size > 2_000_000 {
            let older = logFile.appendingPathExtension("1")
            try? manager.removeItem(at: older)
            try? manager.moveItem(at: logFile, to: older)
        }
        if !manager.fileExists(atPath: logFile.path) {
            manager.createFile(atPath: logFile.path, contents: nil)
        }
        let handle = try FileHandle(forWritingTo: logFile)
        _ = try? handle.seekToEnd()
        return handle
    }
}

/// Starting Qwen at login, through ServiceManagement's main-app service (macOS 13 and later). Verified
/// December 22, 2026: `register()` can report an error even when the item ends up registered, so the status is
/// read again after it, and "requires approval" sends the owner to System Settings.
enum LoginItem {
    static var state: String {
        switch SMAppService.mainApp.status {
        case .enabled: return "on"
        case .requiresApproval: return "waiting for your approval in System Settings > General > Login Items"
        default: return "off"
        }
    }

    static var enabled: Bool { SMAppService.mainApp.status == .enabled }

    /// Turn it on or off; returns what the owner needs to do, or "" when it's done.
    static func set(_ on: Bool) -> String {
        do {
            if on {
                try SMAppService.mainApp.register()
            } else {
                try SMAppService.mainApp.unregister()
            }
        } catch {
            let now = SMAppService.mainApp.status
            let done = on ? (now == .enabled || now == .requiresApproval) : now != .enabled
            if !done {
                return "Couldn't change starting at login: \(error.localizedDescription)"
            }
        }
        if on && SMAppService.mainApp.status == .requiresApproval {
            SMAppService.openSystemSettingsLoginItems()
            return "Allow Qwen in System Settings > General > Login Items."
        }
        return ""
    }
}
