// The audio stream's protocol (voice/stream.py), as the app speaks it: what it sends, what it reads, and each
// sentence paired with its WAV.
import XCTest
@testable import QwenKit

final class StreamMessagesTests: XCTestCase {
    private func object(_ text: String) throws -> [String: Any] {
        try XCTUnwrap(JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any])
    }

    func testWhatTheAppSends() throws {
        let hello = try object(StreamMessages.hello(rate: 16_000, format: "s16le", channels: 1))
        XCTAssertEqual(hello["type"] as? String, "hello")
        XCTAssertEqual(hello["rate"] as? Int, 16_000)
        XCTAssertEqual(hello["format"] as? String, "s16le")
        XCTAssertEqual(hello["channels"] as? Int, 1)
        XCTAssertEqual(hello["features"] as? [String], ["pause", "cue"], "what the core may send this app")
        XCTAssertEqual(try object(StreamMessages.played(3))["id"] as? Int, 3)
        XCTAssertEqual(try object(StreamMessages.ack(12))["type"] as? String, "ack")
        XCTAssertEqual(try object(StreamMessages.text("what's the weather"))["text"] as? String, "what's the weather")
        XCTAssertEqual(try object(StreamMessages.stop)["type"] as? String, "stop")
    }

    func testWhatTheCoreSendsIsRead() {
        XCTAssertEqual(StreamMessages.decode("{\"type\": \"ready\", \"rate\": 16000}"), .ready(rate: 16_000))
        XCTAssertEqual(StreamMessages.decode("{\"type\": \"state\", \"state\": \"dozing\"}"), .state("dozing"))
        XCTAssertEqual(StreamMessages.decode("{\"type\": \"heard\", \"text\": \"hi\", \"final\": true}"),
                       .heard(text: "hi", final: true))
        XCTAssertEqual(StreamMessages.decode("{\"type\": \"say\", \"id\": 2, \"text\": \"Hi.\", \"audio\": true}"),
                       .say(id: 2, text: "Hi.", audio: true))
        XCTAssertEqual(StreamMessages.decode("{\"type\": \"reply\", \"say\": \"a\", \"show\": \"b\"}"),
                       .reply(say: "a", show: "b"))
        XCTAssertEqual(StreamMessages.decode("{\"type\": \"stop\"}"), .stop)
        XCTAssertEqual(StreamMessages.decode("{\"type\": \"pause\"}"), .pause)
        XCTAssertEqual(StreamMessages.decode("{\"type\": \"resume\"}"), .resume)
        XCTAssertEqual(StreamMessages.decode("{\"type\": \"cue\", \"id\": 0, \"audio\": true}"), .cue(id: 0))
        XCTAssertEqual(StreamMessages.decode("{\"type\": \"done\", \"timing\": {}, \"follow_up\": true}"),
                       .done(followUp: true))
        let event = "{\"type\": \"event\", \"id\": 9, \"say\": \"Rain at 4.\", \"show\": \"\", \"kind\": \"done\", "
            + "\"target\": \"\", \"spoken\": false}"
        XCTAssertEqual(StreamMessages.decode(event),
                       .shown(Announced(id: 9, say: "Rain at 4.", show: "", kind: "done", target: "", spoken: false)))
        XCTAssertEqual(StreamMessages.decode("{\"type\": \"error\", \"message\": \"Send a hello first.\"}"),
                       .error("Send a hello first."))
        XCTAssertEqual(StreamMessages.decode("not json"), .unknown("not json"))
        XCTAssertEqual(StreamMessages.decode("{\"type\": \"later\"}"), .unknown("later"))
    }

    func testEachSentenceIsPairedWithTheWavAfterIt() {
        var assembler = SentenceAssembler()
        XCTAssertNil(assembler.take(.say(id: 1, text: "One.", audio: true)))
        XCTAssertEqual(assembler.take(audio: Data([1, 2])), Sentence(id: 1, text: "One.", wav: Data([1, 2])))
        XCTAssertNil(assembler.take(audio: Data([3])), "audio with no sentence waiting is dropped")
        XCTAssertEqual(assembler.take(.say(id: 2, text: "Two.", audio: false)), Sentence(id: 2, text: "Two.", wav: nil),
                       "no natural voice: the Mac says it at once")
        XCTAssertNil(assembler.take(.say(id: 3, text: "Three.", audio: true)))
        XCTAssertNil(assembler.take(.stop))
        XCTAssertNil(assembler.take(audio: Data([4])), "a stop drops the sentence still waiting for its audio")
    }

    func testAListeningSoundIsPairedWithItsWavAndMarked() {
        var assembler = SentenceAssembler()
        XCTAssertNil(assembler.take(.cue(id: 0)))
        XCTAssertEqual(assembler.take(audio: Data([5])), Sentence(id: 0, text: "", wav: Data([5]), cue: true))
        XCTAssertNil(assembler.take(.say(id: 4, text: "Four.", audio: true)))
        XCTAssertEqual(assembler.take(audio: Data([6]))?.cue, false, "a sentence is never taken for a cue")
    }
}
