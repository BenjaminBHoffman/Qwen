// The audio stream's protocol (voice/stream.py; Q-APP4, Q-APP6), from the app's side. The app sends a hello with
// its audio's rate, format, and channels, then audio; `played` as each sentence ends, `stop`, `text`, and `ack`.
// The core sends JSON messages, and after each `say` with audio, one binary message: that sentence as WAV.
import Foundation

/// A message from the core on the stream.
public enum StreamEvent: Equatable {
    case ready(rate: Int)
    case state(String)
    case heard(text: String, final: Bool)
    case say(id: Int, text: String, audio: Bool)
    case reply(say: String, show: String)
    case stop
    case done(followUp: Bool)
    case shown(Announced)
    case error(String)
    case unknown(String)
}

/// An announcement as the core shows it: said on the stream now (`spoken`), or only shown (quiet hours, Focus).
public struct Announced: Equatable {
    public var id: Int
    public var say: String
    public var show: String
    public var kind: String
    public var target: String
    public var spoken: Bool
}

/// One sentence to play: its number (for `played`), its text, and its WAV, or `nil` to say it with the Mac's voice.
public struct Sentence: Equatable {
    public var id: Int
    public var text: String
    public var wav: Data?
}

public enum StreamMessages {
    /// The first message: the audio the app will send, exactly as it is (the core never assumes it).
    public static func hello(rate: Int, format: String, channels: Int) -> String {
        encode(["type": "hello", "rate": rate, "format": format, "channels": channels])
    }

    public static func played(_ id: Int) -> String { encode(["type": "played", "id": id]) }

    public static func ack(_ id: Int) -> String { encode(["type": "ack", "id": id]) }

    public static func text(_ text: String) -> String { encode(["type": "text", "text": text]) }

    public static let stop = "{\"type\":\"stop\"}"

    /// A text message from the core; anything unexpected is `.unknown`, never a crash.
    public static func decode(_ text: String) -> StreamEvent {
        guard let data = text.data(using: .utf8),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let type = object["type"] as? String else {
            return .unknown(text)
        }
        switch type {
        case "ready":
            return .ready(rate: object["rate"] as? Int ?? 16_000)
        case "state":
            return .state(object["state"] as? String ?? "")
        case "heard":
            return .heard(text: object["text"] as? String ?? "", final: object["final"] as? Bool ?? false)
        case "say":
            return .say(id: object["id"] as? Int ?? 0, text: object["text"] as? String ?? "",
                        audio: object["audio"] as? Bool ?? false)
        case "reply":
            return .reply(say: object["say"] as? String ?? "", show: object["show"] as? String ?? "")
        case "stop":
            return .stop
        case "done":
            return .done(followUp: object["follow_up"] as? Bool ?? false)
        case "event":
            return .shown(Announced(id: object["id"] as? Int ?? 0, say: object["say"] as? String ?? "",
                                    show: object["show"] as? String ?? "", kind: object["kind"] as? String ?? "",
                                    target: object["target"] as? String ?? "",
                                    spoken: object["spoken"] as? Bool ?? false))
        case "error":
            return .error(object["message"] as? String ?? "The stream refused what the app sent.")
        default:
            return .unknown(type)
        }
    }

    private static func encode(_ object: [String: Any]) -> String {
        guard let data = try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys]),
              let text = String(data: data, encoding: .utf8) else { return "{}" }
        return text
    }
}

/// Pairs each `say` with the WAV that follows it. A `stop` drops a sentence still waiting for its audio.
public struct SentenceAssembler {
    private var waiting: (id: Int, text: String)?

    public init() {}

    /// The sentence a message completes: at once for one the Mac says itself, else `nil` until its audio comes.
    public mutating func take(_ event: StreamEvent) -> Sentence? {
        switch event {
        case .say(let id, let text, let audio):
            if audio {
                waiting = (id, text)
                return nil
            }
            waiting = nil
            return Sentence(id: id, text: text, wav: nil)
        case .stop:
            waiting = nil
            return nil
        default:
            return nil
        }
    }

    /// A binary message: the WAV of the sentence just announced, or `nil` when none was waiting for one.
    public mutating func take(audio: Data) -> Sentence? {
        guard let said = waiting else { return nil }
        waiting = nil
        return Sentence(id: said.id, text: said.text, wav: audio)
    }
}
