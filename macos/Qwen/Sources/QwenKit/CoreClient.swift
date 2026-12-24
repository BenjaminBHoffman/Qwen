// The core's HTTP API, from the app (Q-APP6): 127.0.0.1 only, with the per-launch token from data/voice.json in the
// home folder (chmod 600, written by the voice server, removed when it stops). The token goes only in the
// X-Assistant-Token header and is never written anywhere by the app. Every request carries the server's own Origin,
// which the core requires on POSTs from a browser and accepts from the app.
import Foundation

/// Where the running voice server listens, and its token, from `data/voice.json`.
public struct ServerAddress: Equatable {
    public let port: Int
    public let token: String

    public init(port: Int, token: String) {
        self.port = port
        self.token = token
    }

    /// The voice server's address and token, or `nil` when no voice server is running (no file, or not readable).
    public static func read(home: URL) -> ServerAddress? {
        let file = home.appendingPathComponent("data").appendingPathComponent("voice.json")
        guard let data = try? Data(contentsOf: file),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let port = object["port"] as? Int, let token = object["token"] as? String,
              (1...65535).contains(port), !token.isEmpty else {
            return nil
        }
        return ServerAddress(port: port, token: token)
    }

    public var base: URL { URL(string: "http://127.0.0.1:\(port)")! }
    public var origin: String { "http://127.0.0.1:\(port)" }
}

/// A problem talking to the core, in a sentence that says what to do.
public enum CoreError: Error, Equatable, LocalizedError {
    case notRunning
    case refused(status: Int, message: String)
    case unreadable(String)
    case unreachable(String)

    public var errorDescription: String? {
        switch self {
        case .notRunning: return "The voice server isn't running yet."
        case .refused(_, let message): return message
        case .unreadable(let what): return "The voice server answered in a way the app can't read (\(what))."
        case .unreachable(let why): return "The voice server didn't answer (\(why))."
        }
    }
}

/// Calls the core's API. Thread-safe: every call reads the address afresh, so a restarted server's new token is used.
public final class CoreClient {
    public let home: URL
    private let session: URLSession

    public init(home: URL, session: URLSession = URLSession(configuration: .ephemeral)) {
        self.home = home
        self.session = session
    }

    public func address() throws -> ServerAddress {
        guard let address = ServerAddress.read(home: home) else { throw CoreError.notRunning }
        return address
    }

    // The app's own API (voice/appapi.py) ------------------------------------------------------------------------
    public func summary(after: Int, canNotify: Bool) async throws -> Summary {
        try await get("/api/app/summary?after=\(after)&notify=\(canNotify ? 1 : 0)", timeout: 5)
    }

    public func tasks() async throws -> TaskList { try await get("/api/app/tasks") }

    public func act(onTask id: Int, _ action: String, priority: Int? = nil) async throws -> Said {
        var body: [String: Any] = ["id": id, "action": action]
        if let priority = priority { body["priority"] = priority }
        return try await post("/api/app/tasks", body)
    }

    public func act(onSchedule id: Int, _ action: String) async throws -> Said {
        try await post("/api/app/schedules", ["id": id, "action": action])
    }

    public func personas() async throws -> PersonaList { try await get("/api/app/personas") }

    public func usePersona(_ slug: String) async throws -> Said { try await post("/api/app/personas", ["slug": slug]) }

    /// Create (`new`) or edit a persona's words and built-in voice ("" for the default).
    public func savePersona(slug: String, name: String, role: String, style: String, builtin: String,
                            new: Bool) async throws -> Said {
        try await post("/api/app/personas/save", ["slug": slug, "name": name, "role": role, "style": style,
                                                  "builtin": builtin, "new": new])
    }

    public func duplicatePersona(from source: String, slug: String, name: String) async throws -> Said {
        try await post("/api/app/personas/duplicate", ["from": source, "slug": slug, "name": name])
    }

    /// Keep a recording of a voice for a persona (Q-PERS2): the audio itself, of `type` ("audio/wav"), with the
    /// statement of the right to use it, and what it says.
    public func uploadRecording(_ audio: Data, type: String, slug: String, rights: String,
                                transcript: String) async throws -> Said {
        // Every character but unreserved ASCII is percent-encoded, so "&", "=", and "+" in a statement or a
        // transcript reach the core as written (it reads "+" as a space).
        let unreserved = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyz"
                                      + "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~")
        let encode = { (text: String) -> String in text.addingPercentEncoding(withAllowedCharacters: unreserved) ?? "" }
        let query = "slug=\(encode(slug))&rights=\(encode(rights))&transcript=\(encode(transcript))"
        let data = try await send("POST", "/api/app/personas/recording?\(query)", raw: audio, type: type, timeout: 60)
        return try decode(data, "/api/app/personas/recording")
    }

    public func forgetRecording(slug: String) async throws -> Said {
        try await post("/api/app/personas/forget", ["slug": slug])
    }

    /// A sample of a persona's voice, or of a built-in voice (`builtin`), as WAV to play.
    public func preview(slug: String, builtin: String = "") async throws -> VoicePreview {
        let body: [String: Any] = builtin.isEmpty ? ["slug": slug] : ["slug": slug, "builtin": builtin]
        return try await post("/api/app/personas/preview", body)
    }

    public func setupSheet(_ name: String) async throws -> SetupSheet {
        let escaped = name.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? name
        return try await get("/api/app/setup?name=\(escaped)", timeout: 30)
    }

    /// Apply a setup sheet; a secret goes to the core over this Mac's own connection, and from there only to the
    /// Keychain.
    public func setUp(_ name: String, values: [String: JSONValue]) async throws -> Said {
        try await post("/api/app/setup", ["name": name, "values": values.mapValues { $0.object }])
    }

    public func capabilities(check: Bool = false) async throws -> CapabilityList {
        try await get(check ? "/api/app/capabilities?check=1" : "/api/app/capabilities", timeout: check ? 30 : 15)
    }

    public func setCapability(_ name: String, on: Bool) async throws -> Said {
        try await post("/api/app/capabilities", ["name": name, "on": on])
    }

    public func memory() async throws -> MemoryList { try await get("/api/app/memory") }

    public func forget(note id: Int) async throws -> Said { try await post("/api/app/memory", ["forget": id]) }

    public func decide(suggestion number: Int, accept: Bool) async throws -> Said {
        try await post("/api/app/memory", ["suggestion": number, "accept": accept])
    }

    public func settings() async throws -> SettingsList { try await get("/api/app/settings") }

    public func change(settings values: [String: JSONValue]) async throws -> Said {
        try await post("/api/app/settings", ["values": values.mapValues { $0.object }])
    }

    public func addRule(_ text: String) async throws -> Said { try await post("/api/app/rules", ["text": text]) }

    public func removeRule(at position: Int) async throws -> Said {
        try await post("/api/app/rules", ["remove": position])
    }

    public func report(_ fix: LocationReport) async throws {
        let _: Data = try await send("POST", "/api/app/location", body: fix.body, timeout: 10)
    }

    public func restart() async throws {
        let _: Data = try await send("POST", "/api/app/restart", body: [:], timeout: 10)
    }

    // The voice server's own endpoints ---------------------------------------------------------------------------
    /// Wake, doze, or sleep (Q-LIFE3); `listen` makes Qwen say it's listening, and listen (the menu's Talk).
    public func lifecycle(_ action: String, listen: Bool = false) async throws {
        var body: [String: Any] = ["action": action]
        if listen { body["listen"] = true }
        let _: Data = try await send("POST", "/api/lifecycle", body: body, timeout: 30)
    }

    /// Approve or decline what waits ("3", "task 5"): a notification's button, or a tap in the window (Q-SAFE3).
    public func decide(target: String, approve: Bool) async throws -> String {
        let data: Data = try await send("POST", "/api/decide", body: ["target": target,
                                                                      "answer": approve ? "approve" : "decline"],
                                        timeout: 30)
        let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        let replies = object?["replies"] as? [[String: Any]] ?? []
        return replies.compactMap { $0["say"] as? String }.joined(separator: " ")
    }

    /// A typed request without the audio stream (speech isn't set up): the whole answer at once.
    public func say(_ text: String) async throws -> [String] {
        let data: Data = try await send("POST", "/api/say", body: ["text": text], timeout: 120)
        let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        let replies = object?["replies"] as? [[String: Any]] ?? []
        return replies.compactMap { reply in
            let said = reply["say"] as? String ?? ""
            let shown = reply["show"] as? String ?? ""
            let text = shown.isEmpty || shown == said ? said : "\(said)\n\n\(shown)"
            return text.isEmpty ? nil : text
        }
    }

    /// Whether a voice server answers at `address` (used before adopting one that's already running).
    public func healthy(_ address: ServerAddress) async -> Bool {
        var request = URLRequest(url: address.base.appendingPathComponent("health"), timeoutInterval: 3)
        request.httpMethod = "GET"
        guard let answer = try? await session.data(for: request),
              let http = answer.1 as? HTTPURLResponse else { return false }
        return http.statusCode == 200
    }

    // Inside -----------------------------------------------------------------------------------------------------
    private func get<Value: Decodable>(_ path: String, timeout: TimeInterval = 15) async throws -> Value {
        let data: Data = try await send("GET", path, body: nil, timeout: timeout)
        return try decode(data, path)
    }

    private func post<Value: Decodable>(_ path: String, _ body: [String: Any]) async throws -> Value {
        let data: Data = try await send("POST", path, body: body, timeout: 30)
        return try decode(data, path)
    }

    private func decode<Value: Decodable>(_ data: Data, _ path: String) throws -> Value {
        do {
            return try coreDecoder().decode(Value.self, from: data)
        } catch {
            throw CoreError.unreadable("\(path): \(error)")
        }
    }

    /// One request, with the token and the server's own Origin; a refusal becomes `CoreError.refused` with the
    /// core's own sentence. The body is JSON, or `raw` bytes of the content `type` (a recording).
    public func send(_ method: String, _ path: String, body: [String: Any]? = nil, raw: Data? = nil,
                     type: String = "", timeout: TimeInterval) async throws -> Data {
        let address = try address()
        guard let url = URL(string: path, relativeTo: address.base) else {
            throw CoreError.unreadable("the address \(path)")
        }
        var request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: timeout)
        request.httpMethod = method
        request.setValue(address.token, forHTTPHeaderField: "X-Assistant-Token")
        request.setValue(address.origin, forHTTPHeaderField: "Origin")
        if let raw = raw {
            request.setValue(type, forHTTPHeaderField: "Content-Type")
            request.httpBody = raw
        } else if let body = body {
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.httpBody = try JSONSerialization.data(withJSONObject: body)
        }
        let answer: (Data, URLResponse)
        do {
            answer = try await session.data(for: request)
        } catch {
            throw CoreError.unreachable(error.localizedDescription)
        }
        let data = answer.0
        guard let http = answer.1 as? HTTPURLResponse else { throw CoreError.unreadable("not HTTP") }
        guard http.statusCode == 200 else {
            let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
            let message = object?["error"] as? String ?? "The voice server answered \(http.statusCode)."
            throw CoreError.refused(status: http.statusCode, message: message)
        }
        return data
    }
}
