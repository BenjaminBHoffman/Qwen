// The audio stream's protocol (voice/stream.py), from the app's side. The app sends a hello with
// its audio's rate, format, and channels, and the features it handles (`pause`: holding what plays and going on;
// `cue`: short listening sounds), then audio; `played` as each sentence ends, `stop`, `text`, and `ack`.
// The core sends JSON messages, and after each `say` or `cue` with audio, one binary message: its WAV.
import Foundation

/// A message from the core on the stream.
public enum StreamEvent: Equatable {
    case ready(rate: Int)
    case state(String)
    case heard(text: String, final: Bool)
    case say(id: Int, text: String, audio: Bool)
    case reply(say: String, show: String)
    case stop
    /// Hold what plays: the owner is talking over Qwen, and the core decides from their words (decision 45).
    case pause
    /// Go on with what was held.
    case resume
    /// A short listening sound ("uh-huh") while the owner thinks aloud; its WAV follows, and it's not a caption.
    case cue(id: Int)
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
/// A `cue` is a listening sound rather than something Qwen says.
public struct Sentence: Equatable {
    public var id: Int
    public var text: String
    public var wav: Data?
    public var cue: Bool = false
}

public enum StreamMessages {
    /// The first message: the audio the app will send, exactly as it is (the core never assumes it).
    /// `echoCancelled` tells the core whether Qwen's voice is taken out of the microphone (decision 62): without
    /// it, the core starts no turn while Qwen speaks. Left out, the hello is as an older app sent it.
    public static func hello(rate: Int, format: String, channels: Int, echoCancelled: Bool? = nil) -> String {
        var listed = features
        if let echoCancelled = echoCancelled {
            listed.append(echoCancelled ? "echo-cancelled" : "echo-open")
        }
        return encode(["type": "hello", "rate": rate, "format": format, "channels": channels, "features": listed])
    }

    /// What this app handles beyond sentences and stops; the core sends only what's listed (an older app lists
    /// nothing and gets the older behavior).
    public static let features = ["pause", "cue"]

    public static func played(_ id: Int) -> String { encode(["type": "played", "id": id]) }

    public static func ack(_ id: Int) -> String { encode(["type": "ack", "id": id]) }

    public static func text(_ text: String) -> String { encode(["type": "text", "text": text]) }

    public static let stop = "{\"type\":\"stop\"}"
    /// The orb tapped while the conversation is open: it ends (decision 54).
    public static let end = "{\"type\":\"end\"}"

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
        case "pause":
            return .pause
        case "resume":
            return .resume
        case "cue":
            return .cue(id: object["id"] as? Int ?? 0)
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

/// Pairs each `say` (and `cue`) with the WAV that follows it. A `stop` drops one still waiting for its audio.
public struct SentenceAssembler {
    private var waiting: (id: Int, text: String, cue: Bool)?

    public init() {}

    /// The sentence a message completes: at once for one the Mac says itself, else `nil` until its audio comes.
    public mutating func take(_ event: StreamEvent) -> Sentence? {
        switch event {
        case .say(let id, let text, let audio):
            if audio {
                waiting = (id, text, false)
                return nil
            }
            waiting = nil
            return Sentence(id: id, text: text, wav: nil)
        case .cue(let id):
            waiting = (id, "", true)
            return nil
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
        return Sentence(id: said.id, text: said.text, wav: audio, cue: said.cue)
    }
}
