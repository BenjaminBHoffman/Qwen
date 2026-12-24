// A stand-in for the core's HTTP API (no network): a URLProtocol that answers from the test's handler and keeps every
// request, and the fixtures, which tests/test_macapp.py checks against the real API's answers.
import Foundation
import XCTest
@testable import QwenKit

final class StubProtocol: URLProtocol {
    static var handler: ((URLRequest) -> (Int, Data))?
    static var seen: [URLRequest] = []

    override class func canInit(with request: URLRequest) -> Bool { true }

    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        StubProtocol.seen.append(request)
        let missing = (404, Data("{\"error\": \"There's nothing here.\"}".utf8))
        let (status, data) = StubProtocol.handler?(request) ?? missing
        let response = HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: "HTTP/1.1",
                                       headerFields: ["Content-Type": "application/json"])!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: data)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}

    /// A request's body as JSON.
    static func body(of request: URLRequest) -> [String: Any] {
        (try? JSONSerialization.jsonObject(with: raw(of: request)) as? [String: Any]) ?? [:]
    }

    /// A request's body as bytes: URLSession hands it to a URLProtocol as a stream.
    static func raw(of request: URLRequest) -> Data {
        var data = request.httpBody ?? Data()
        if data.isEmpty, let stream = request.httpBodyStream {
            stream.open()
            defer { stream.close() }
            let size = 4096
            var buffer = [UInt8](repeating: 0, count: size)
            while stream.hasBytesAvailable {
                let read = stream.read(&buffer, maxLength: size)
                if read <= 0 { break }
                data.append(buffer, count: read)
            }
        }
        return data
    }
}

func fixture(_ name: String) throws -> Data {
    let url = try XCTUnwrap(Bundle.module.url(forResource: name, withExtension: "json", subdirectory: "Fixtures"),
                            "Fixtures/\(name).json")
    return try Data(contentsOf: url)
}

/// A home folder whose data/voice.json says a voice server runs on `port` with `token`.
func homeWithVoiceServer(port: Int = 8765, token: String = "launch-token") throws -> URL {
    let home = FileManager.default.temporaryDirectory.appendingPathComponent("qwen-tests-\(UUID().uuidString)")
    let data = home.appendingPathComponent("data")
    try FileManager.default.createDirectory(at: data, withIntermediateDirectories: true)
    let file = try JSONSerialization.data(withJSONObject: ["port": port, "token": token])
    try file.write(to: data.appendingPathComponent("voice.json"))
    return home
}

func stubbedSession() -> URLSession {
    let configuration = URLSessionConfiguration.ephemeral
    configuration.protocolClasses = [StubProtocol.self]
    return URLSession(configuration: configuration)
}
