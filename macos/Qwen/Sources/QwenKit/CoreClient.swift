// The core's API, from the app: 127.0.0.1 only, with this launch's token (data/token, chmod 600, written by
// `qwenbot serve`). The token goes only in the X-Qwen-Token header; the app never writes it anywhere. No Origin
// header is sent, which is how the core tells the app from a web page.
import Foundation

public struct ServerAddress: Equatable {
    public let port: Int
    public let token: String

    public init(port: Int, token: String) {
        self.port = port
        self.token = token
    }

    /// Where the core listens and its token, or nil when it hasn't started yet.
    public static func read(home: URL) -> ServerAddress? {
        let data = home.appendingPathComponent("data")
        guard let tokenText = try? String(contentsOf: data.appendingPathComponent("token"), encoding: .utf8),
              let portText = try? String(contentsOf: data.appendingPathComponent("port"), encoding: .utf8),
              let port = Int(portText.trimmingCharacters(in: .whitespacesAndNewlines)), (1...65535).contains(port)
        else { return nil }
        let token = tokenText.trimmingCharacters(in: .whitespacesAndNewlines)
        return token.isEmpty ? nil : ServerAddress(port: port, token: token)
    }

    public var base: URL { URL(string: "http://127.0.0.1:\(port)")! }
}

public enum CoreError: Error, Equatable, LocalizedError {
    case notRunning
    case refused(status: Int, message: String)
    case unreadable(String)
    case unreachable(String)

    public var errorDescription: String? {
        switch self {
        case .notRunning: return "Qwen's core is starting."
        case .refused(_, let message): return message
        case .unreadable(let what): return "Qwen's core answered in a way the app can't read (\(what))."
        case .unreachable(let why): return "Qwen's core didn't answer (\(why))."
        }
    }
}

/// Calls the core. Every call reads the address afresh, so a restarted core's new token is picked up.
public final class CoreClient {
    public let home: URL
    private let session: URLSession
    public let decoder: JSONDecoder = {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return decoder
    }()

    public init(home: URL, session: URLSession = URLSession(configuration: .ephemeral)) {
        self.home = home
        self.session = session
    }

    public func address() throws -> ServerAddress {
        guard let address = ServerAddress.read(home: home) else { throw CoreError.notRunning }
        return address
    }

    public func get<T: Decodable>(_ path: String, as kind: T.Type = T.self) async throws -> T {
        try decode(try await send("GET", path), as: kind)
    }

    public func post<T: Decodable>(_ path: String, _ body: [String: Any] = [:], as kind: T.Type = T.self)
        async throws -> T {
        let data = try JSONSerialization.data(withJSONObject: body)
        return try decode(try await send("POST", path, body: data, type: "application/json"), as: kind)
    }

    /// A raw body (a voice clip) with its details in the query.
    public func upload(_ path: String, data: Data, query: [String: String]) async throws -> Data {
        var parts = URLComponents()
        parts.queryItems = query.map { URLQueryItem(name: $0.key, value: $0.value) }
        let suffix = parts.percentEncodedQuery.map { "?\($0)" } ?? ""
        return try await send("POST", path + suffix, body: data, type: "application/octet-stream")
    }

    public func data(_ path: String) async throws -> Data {
        try await send("GET", path)
    }

    private func send(_ method: String, _ path: String, body: Data? = nil, type: String? = nil) async throws -> Data {
        let address = try address()
        guard let url = URL(string: path, relativeTo: address.base) else { throw CoreError.unreadable(path) }
        var request = URLRequest(url: url, timeoutInterval: method == "GET" ? 15 : 120)
        request.httpMethod = method
        request.setValue(address.token, forHTTPHeaderField: "X-Qwen-Token")
        if let type = type { request.setValue(type, forHTTPHeaderField: "Content-Type") }
        request.httpBody = body
        let data: Data
        let response: URLResponse
        do {
            (data, response) = try await session.data(for: request)
        } catch {
            throw CoreError.unreachable(error.localizedDescription)
        }
        guard let http = response as? HTTPURLResponse else { throw CoreError.unreadable("no HTTP response") }
        guard (200..<300).contains(http.statusCode) else {
            let message = (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["error"] as? String
            throw CoreError.refused(status: http.statusCode, message: message ?? "Qwen's core said \(http.statusCode).")
        }
        return data
    }

    private func decode<T: Decodable>(_ data: Data, as kind: T.Type) throws -> T {
        do {
            return try decoder.decode(kind, from: data)
        } catch {
            throw CoreError.unreadable(String(describing: error).prefix(160).description)
        }
    }
}

/// For calls whose answer the app doesn't read.
public struct Ignored: Decodable {
    public init(from decoder: Decoder) throws {}
}
