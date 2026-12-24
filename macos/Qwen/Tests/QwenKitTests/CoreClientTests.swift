// The client against a stand-in of the core's API (Q-APP6): the token and the server's own Origin on every
// request, the right routes and bodies, the core's own sentences when it refuses, and every answer decoded.
import XCTest
@testable import QwenKit

final class CoreClientTests: XCTestCase {
    override func setUp() {
        super.setUp()
        StubProtocol.seen = []
        StubProtocol.handler = nil
    }

    private func makeClient(answer: @escaping (URLRequest) -> (Int, Data)) throws -> CoreClient {
        StubProtocol.handler = answer
        return CoreClient(home: try homeWithVoiceServer(), session: stubbedSession())
    }

    func testTheSummaryIsAskedWithTheTokenAndTheServersOwnOrigin() async throws {
        let data = try fixture("summary")
        let client = try makeClient { _ in (200, data) }
        let summary = try await client.summary(after: 7, canNotify: true)
        XCTAssertEqual(summary.name, "Qwen")
        XCTAssertEqual(summary.state, "dozing")
        XCTAssertEqual(summary.approvals, 1)
        XCTAssertEqual(summary.lifecycle?.resources["local"]?.running, false)
        XCTAssertEqual(summary.notifications.first?.kind, "approval")
        let request = try XCTUnwrap(StubProtocol.seen.first)
        XCTAssertEqual(request.url?.absoluteString, "http://127.0.0.1:8765/api/app/summary?after=7&notify=1")
        XCTAssertEqual(request.value(forHTTPHeaderField: "X-Assistant-Token"), "launch-token")
        XCTAssertEqual(request.value(forHTTPHeaderField: "Origin"), "http://127.0.0.1:8765")
    }

    func testARefusalCarriesTheCoresOwnSentence() async throws {
        let client = try makeClient { _ in (409, Data("{\"error\": \"Task 3 is done, so it can't be paused.\"}".utf8)) }
        do {
            _ = try await client.act(onTask: 3, "pause")
            XCTFail("a refusal must throw")
        } catch let error as CoreError {
            XCTAssertEqual(error, .refused(status: 409, message: "Task 3 is done, so it can't be paused."))
            XCTAssertEqual(error.localizedDescription, "Task 3 is done, so it can't be paused.")
        }
    }

    func testWithoutAVoiceServerNothingIsAsked() async throws {
        let empty = FileManager.default.temporaryDirectory.appendingPathComponent("qwen-none-\(UUID().uuidString)")
        let client = CoreClient(home: empty, session: stubbedSession())
        do {
            _ = try await client.summary(after: 0, canNotify: false)
            XCTFail("no voice.json, no request")
        } catch let error as CoreError {
            XCTAssertEqual(error, .notRunning)
        }
        XCTAssertTrue(StubProtocol.seen.isEmpty)
    }

    func testChangesSendWhatTheCoreExpects() async throws {
        let client = try makeClient { _ in (200, Data("{\"say\": \"Saved.\", \"restart\": true}".utf8)) }
        let changes: [String: JSONValue] = ["voice.wake_threshold": .number(0.4), "gate.ask": .list(["message.send"]),
                                            "announce.focus": .bool(false)]
        let said = try await client.change(settings: changes)
        XCTAssertEqual(said, Said(say: "Saved.", restart: true))
        _ = try await client.act(onTask: 5, "priority", priority: 10)
        _ = try await client.addRule("always check with me before texting anyone but Mom")
        try await client.report(LocationReport(latitude: 39.846721, longitude: -75.711843, accuracy: 35,
                                               place: "Kennett Square, Pennsylvania"))
        let bodies = StubProtocol.seen.map { StubProtocol.body(of: $0) }
        let values = try XCTUnwrap(bodies[0]["values"] as? [String: Any])
        XCTAssertEqual(values["voice.wake_threshold"] as? Double, 0.4)
        XCTAssertEqual(values["gate.ask"] as? [String], ["message.send"])
        XCTAssertEqual(values["announce.focus"] as? Bool, false)
        XCTAssertEqual(bodies[1]["priority"] as? Int, 10)
        XCTAssertEqual(bodies[2]["text"] as? String, "always check with me before texting anyone but Mom")
        XCTAssertEqual(bodies[3]["latitude"] as? Double, 39.846721, "exact, to the core on this Mac only")
        XCTAssertEqual(StubProtocol.seen.map { $0.url?.path ?? "" },
                       ["/api/app/settings", "/api/app/tasks", "/api/app/rules", "/api/app/location"])
        XCTAssertEqual(Set(StubProtocol.seen.map { $0.httpMethod ?? "" }), ["POST"])
    }

    func testARecordingGoesAsItselfWithItsStatementAndTranscriptIntact() async throws {
        let client = try makeClient { _ in (200, Data("{\"say\": \"Kept the recording for Jarvis.\"}".utf8)) }
        let audio = Data("RIFF....WAVEfmt ".utf8)
        let said = try await client.uploadRecording(audio, type: "audio/wav", slug: "jarvis", rights: "My own voice",
                                                    transcript: "One + one = two, & that's it.")
        XCTAssertEqual(said.say, "Kept the recording for Jarvis.")
        let request = try XCTUnwrap(StubProtocol.seen.first)
        XCTAssertEqual(request.value(forHTTPHeaderField: "Content-Type"), "audio/wav")
        XCTAssertEqual(StubProtocol.raw(of: request), audio, "the audio itself, not JSON")
        let parts = try XCTUnwrap(URLComponents(url: try XCTUnwrap(request.url), resolvingAgainstBaseURL: false))
        XCTAssertEqual(parts.path, "/api/app/personas/recording")
        let query = try XCTUnwrap(parts.percentEncodedQuery)
        XCTAssertTrue(query.contains("%2B") && query.contains("%26") && query.contains("%3D"), query)
        XCTAssertEqual(parts.queryItems?.first { $0.name == "transcript" }?.value, "One + one = two, & that's it.")
        XCTAssertEqual(parts.queryItems?.first { $0.name == "rights" }?.value, "My own voice")
    }

    func testAPreviewIsDecodedToPlay() async throws {
        let wav = Data([82, 73, 70, 70, 1, 2])
        let answer = try JSONSerialization.data(withJSONObject: ["wav": wav.base64EncodedString(), "voice": "bm_george",
                                                                 "cloned": false])
        let client = try makeClient { _ in (200, answer) }
        let sample = try await client.preview(slug: "jarvis", builtin: "bm_george")
        XCTAssertEqual(sample.audio, wav)
        XCTAssertEqual(StubProtocol.body(of: try XCTUnwrap(StubProtocol.seen.first))["builtin"] as? String, "bm_george")
    }

    func testASetupSheetDecodesAndItsSecretIsNeverAnsweredBack() async throws {
        let sheet = try coreDecoder().decode(SetupSheet.self, from: fixture("setup"))
        XCTAssertEqual(sheet.fields.map(\.key), ["user", "name", "password", "permission", "calendar"])
        let password = try XCTUnwrap(sheet.fields.first { $0.key == "password" })
        XCTAssertEqual((password.kind, password.value), ("secret", .string("")))
        XCTAssertEqual(sheet.links.first?.url, "https://myaccount.google.com/apppasswords")
        let client = try makeClient { _ in (200, Data("{\"say\": \"Signed in.\"}".utf8)) }
        _ = try await client.setUp("mail", values: ["user": .string("you@example.com"),
                                                    "password": .string("abcd efgh ijkl mnop")])
        let body = StubProtocol.body(of: try XCTUnwrap(StubProtocol.seen.first))
        XCTAssertEqual(body["name"] as? String, "mail")
        XCTAssertEqual((body["values"] as? [String: Any])?["password"] as? String, "abcd efgh ijkl mnop",
                       "to the core on this Mac, which keeps it only in the Keychain")
    }

    func testEveryAnswerOfTheRealApiDecodes() throws {
        let decoder = coreDecoder()
        let tasks = try decoder.decode(TaskList.self, from: fixture("tasks"))
        XCTAssertEqual(tasks.tasks.map(\.status), ["running", "waiting"])
        XCTAssertEqual(tasks.tasks.first?.steps.first?.why, "see the options")
        XCTAssertEqual(tasks.approvals.first?.why, "Send it to Sam?")
        XCTAssertEqual(tasks.schedules.first?.said, "every day at 8:30 AM")
        let personas = try decoder.decode(PersonaList.self, from: fixture("personas"))
        XCTAssertEqual(personas.active, "qwen")
        XCTAssertTrue(personas.voices.contains("bm_george"))
        XCTAssertEqual(Set(personas.personas.map(\.slug)), ["qwen", "jarvis", "ultron"])
        let capabilities = try decoder.decode(CapabilityList.self, from: fixture("capabilities"))
        XCTAssertTrue(capabilities.capabilities.contains { $0.name == "weather" && !$0.on })
        let memory = try decoder.decode(MemoryList.self, from: fixture("memory"))
        XCTAssertEqual(memory.notes.first?.text, "I prefer aisle seats")
        let settings = try decoder.decode(SettingsList.self, from: fixture("settings"))
        let threshold = try XCTUnwrap(settings.settings.first { $0.key == "voice.wake_threshold" })
        XCTAssertEqual(threshold.value, .number(0.5))
        XCTAssertEqual(threshold.low, 0.05)
        XCTAssertEqual(settings.settings.first { $0.key == "gate.ask" }?.value, .list([]))
        XCTAssertEqual(settings.settings.first { $0.key == "announce.focus" }?.value, .bool(true))
        XCTAssertEqual(settings.rules.first?.text, "Check with you before texting anyone but Mom")
    }
}
