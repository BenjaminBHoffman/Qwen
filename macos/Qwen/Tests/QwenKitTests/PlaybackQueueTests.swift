import XCTest
@testable import QwenKit

final class PlaybackQueueTests: XCTestCase {
    private func render(_ queue: PlaybackQueue, _ count: Int) -> [Float] {
        var out = [Float](repeating: 9, count: count)
        out.withUnsafeMutableBufferPointer { buffer in
            _ = queue.render(into: buffer.baseAddress!, count: count)
        }
        return out
    }

    func testSentencesPlayBackToBackThenSilenceAndEachIsReportedOnce() {
        let queue = PlaybackQueue(rate: 1_000, fadeSeconds: 0.002)  // a two-sample fade
        queue.append(id: 1, samples: [Float](repeating: 1, count: 10))
        queue.append(id: 2, samples: [Float](repeating: 0.5, count: 10))
        let first = render(queue, 15)
        XCTAssertEqual(first[0], 0, "a sentence fades in")
        XCTAssertEqual(first[5], 1)
        XCTAssertEqual(first[12], 0.5, "the next follows with no gap")
        XCTAssertEqual(queue.drain(), [1])
        let rest = render(queue, 10)
        XCTAssertEqual(rest[9], 0, "silence once it's all played")
        XCTAssertEqual(queue.drain(), [2])
        XCTAssertEqual(queue.drain(), [])
        XCTAssertTrue(queue.pending.isEmpty)
    }

    func testAHoldFadesOutKeepsItsPlaceAndResumesWhereItWas() {
        let queue = PlaybackQueue(rate: 1_000, fadeSeconds: 0.002)
        queue.append(id: 7, samples: [Float](repeating: 1, count: 20))
        _ = render(queue, 5)
        queue.pause()
        let held = render(queue, 6)
        XCTAssertEqual(held[0], 1, accuracy: 0.001)
        XCTAssertEqual(held[1], 0.5, accuracy: 0.001)
        XCTAssertEqual(Array(held[2...]), [0, 0, 0, 0], "silent while held")
        XCTAssertTrue(queue.isPaused)
        queue.resume()
        let after = render(queue, 14)
        XCTAssertEqual(after[0], 0, accuracy: 0.001, "it fades back in")
        XCTAssertEqual(after[5], 1, accuracy: 0.001)
        XCTAssertEqual(queue.drain(), [7], "and plays to its end")
    }

    func testAStopDropsEverythingAndSaysWhatWasCut() {
        let queue = PlaybackQueue(rate: 1_000)
        queue.append(id: 3, samples: [1, 1, 1])
        queue.append(id: 4, samples: [1, 1, 1])
        XCTAssertEqual(queue.clear(), [3, 4])
        XCTAssertEqual(render(queue, 4), [0, 0, 0, 0])
    }

    func testTheOrbShowsLiveModeAsListeningAndTheEndMessage() {
        XCTAssertEqual(OrbDynamics.mode(stream: "live", playing: false, presence: "awake", working: false,
                                        waiting: false), .listening)
        XCTAssertEqual(StreamMessages.end, "{\"type\":\"end\"}")
    }
}

final class EchoHelloTests: XCTestCase {
    func testTheHelloSaysWhetherEchoCancellationIsOnAndAnOlderHelloIsUnchanged() throws {
        func features(_ text: String) throws -> [String] {
            let decoded = try JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any]
            return decoded?["features"] as? [String] ?? []
        }
        XCTAssertEqual(try features(StreamMessages.hello(rate: 16_000, format: "s16le", channels: 1,
                                                         echoCancelled: false)), ["pause", "cue", "echo-open"])
        XCTAssertEqual(try features(StreamMessages.hello(rate: 16_000, format: "s16le", channels: 1,
                                                         echoCancelled: true)), ["pause", "cue", "echo-cancelled"])
        XCTAssertEqual(try features(StreamMessages.hello(rate: 16_000, format: "s16le", channels: 1)), ["pause", "cue"])
    }
}
