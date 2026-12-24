// What the core's API answers (voice/appapi.py and voice/server.py), as the app reads it. Keys are the core's
// snake_case, read with JSONDecoder's convertFromSnakeCase; unknown keys are ignored, so a newer core still works.
// Tests decode the same fixtures that the Python suite checks against the real API (tests/test_macapp.py).
import Foundation

/// `GET /api/app/summary`: the menu bar's state (Q-APP2), polled about once a second.
public struct Summary: Decodable, Equatable {
    public var name: String
    public var state: String
    public var lifecycle: LifecycleSnapshot?
    public var working: Int
    public var current: String
    public var approvals: Int
    public var speaking: Bool
    public var speech: Bool
    public var voice: Bool
    public var persona: String
    public var wake: WakeNeeds
    public var notifications: [CoreNotification]
    public var last: Int
}

/// What the wake listener needs: the phrase, its threshold, and whether everything for it is in place.
public struct WakeNeeds: Decodable, Equatable {
    public var word: String
    public var threshold: Double
    public var ready: Bool
}

/// A notification the core hands to the app (Q-NOTE3); `kind` "approval" with a `target` gets Approve and Decline.
public struct CoreNotification: Decodable, Equatable, Identifiable {
    public var id: Int
    public var title: String
    public var message: String
    public var urgent: Bool
    public var kind: String
    public var target: String
}

/// `GET /api/lifecycle`, also inside the summary (Q-LIFE1 to Q-LIFE3).
public struct LifecycleSnapshot: Decodable, Equatable {
    public var state: String
    public var since: String
    public var why: String
    public var tasks: [String]
    public var waitingForPower: [String]
    public var resources: [String: ResourceState]
    public var power: PowerState
    public var transitions: [Transition]
}

public struct ResourceState: Decodable, Equatable {
    public var running: Bool
    public var external: Bool
    public var problem: String
}

public struct PowerState: Decodable, Equatable {
    public var held: Bool
    public var onBattery: Bool?
}

public struct Transition: Decodable, Equatable, Hashable {
    public var at: String
    public var before: String
    public var after: String
    public var why: String
}

/// `GET /api/app/tasks` (Q-TASK3).
public struct TaskList: Decodable, Equatable {
    public var tasks: [TaskItem]
    public var actions: [ActionItem]
    public var schedules: [ScheduleItem]
    public var approvals: [Approval]
}

public struct TaskItem: Decodable, Equatable, Identifiable {
    public var id: Int
    public var title: String
    public var goal: String
    public var status: String
    public var priority: Int
    public var progress: String
    public var question: String
    public var note: String
    public var late: String
    public var deferred: Bool
    public var requested: String
    public var say: String
    public var show: String
    public var created: String
    public var updated: String
    public var steps: [StepItem]
}

public struct StepItem: Decodable, Equatable, Hashable {
    public var action: String
    public var why: String
    public var status: String
    public var say: String
}

/// A long action from the conversation (a job run, a report), run in memory rather than in the queue.
public struct ActionItem: Decodable, Equatable, Hashable {
    public var name: String
    public var state: String
    public var say: String
}

public struct ScheduleItem: Decodable, Equatable, Identifiable {
    public var id: Int
    public var title: String
    public var said: String
    public var next: String
    public var last: String
    public var on: Bool
    public var builtin: Bool
}

/// What waits for the owner: an approval ("3") or a waiting task ("task 5"), answered through `/api/decide`.
public struct Approval: Decodable, Equatable, Hashable, Identifiable {
    public var target: String
    public var summary: String
    public var why: String
    public var id: String { target }
}

/// `GET /api/app/personas` (Q-PERS1 to Q-PERS3), with Kokoro's built-in voices for the picker.
public struct PersonaList: Decodable, Equatable {
    public var active: String
    public var running: String
    public var voices: [String]
    public var personas: [PersonaItem]
}

public struct PersonaItem: Decodable, Equatable, Identifiable {
    public var slug: String
    public var name: String
    public var role: String
    public var style: String
    public var voice: String
    public var builtin: String
    public var recording: Bool
    public var rights: String
    public var transcript: String
    public var cloned: Bool
    public var problem: String
    public var outdated: String
    public var id: String { slug }
}

/// `POST /api/app/personas/preview`: a sample of a voice, as WAV.
public struct VoicePreview: Decodable, Equatable {
    public var wav: String
    public var voice: String
    public var cloned: Bool

    public var audio: Data? { Data(base64Encoded: wav) }
}

/// `GET /api/app/setup?name=`: a capability's setup sheet (Q-PLUG2), with its checks.
public struct SetupSheet: Decodable, Equatable, Identifiable {
    public var name: String
    public var title: String
    public var intro: String
    public var fields: [SetupFieldItem]
    public var links: [SetupLink]
    public var checks: [CheckItem]
    public var id: String { name }
}

/// One thing a sheet asks for: `kind` is text, secret, choice, or bool. A secret's value is only "stored" or "".
public struct SetupFieldItem: Decodable, Equatable, Identifiable {
    public var key: String
    public var label: String
    public var kind: String
    public var value: JSONValue
    public var help: String
    public var choices: [String]
    public var id: String { key }
}

public struct SetupLink: Decodable, Equatable, Hashable {
    public var label: String
    public var url: String
}

/// `GET /api/app/capabilities` (Q-PLUG1).
public struct CapabilityList: Decodable, Equatable {
    public var capabilities: [CapabilityItem]
    public var checked: Bool
}

public struct CapabilityItem: Decodable, Equatable, Identifiable {
    public var name: String
    public var title: String
    public var on: Bool
    public var running: Bool
    public var builtin: Bool
    public var problem: String
    public var checks: [CheckItem]
    public var id: String { name }
}

public struct CheckItem: Decodable, Equatable, Hashable {
    public var name: String
    public var ok: Bool
    public var detail: String
    public var fix: String
}

/// `GET /api/app/memory`.
public struct MemoryList: Decodable, Equatable {
    public var enabled: Bool
    public var learning: Bool
    public var notes: [NoteItem]
    public var suggestions: [SuggestionItem]
}

public struct NoteItem: Decodable, Equatable, Identifiable {
    public var id: Int
    public var text: String
    public var source: String
    public var created: String
}

public struct SuggestionItem: Decodable, Equatable, Identifiable {
    public var n: Int
    public var text: String
    public var id: Int { n }
}

/// `GET /api/app/settings`: what the app may change, and the gatekeeper's rules.
public struct SettingsList: Decodable, Equatable {
    public var settings: [SettingItem]
    public var rules: [RuleItem]
    public var home: String
}

public struct SettingItem: Decodable, Equatable, Identifiable {
    public var key: String
    public var label: String
    public var group: String
    public var kind: String
    public var low: Double?
    public var high: Double?
    public var step: Double?
    public var choices: [String]
    public var help: String
    public var value: JSONValue
    public var id: String { key }
}

public struct RuleItem: Decodable, Equatable, Identifiable {
    public var position: Int
    public var text: String
    public var id: Int { position }
}

/// The answer to a change: what to tell the owner, and whether the core asks to be restarted to use it.
public struct Said: Decodable, Equatable {
    public var say: String
    public var restart: Bool?
}

/// A setting's value: text, a number, on or off, or a list of names (the only shapes `EDITABLE` has).
public enum JSONValue: Codable, Equatable {
    case string(String)
    case number(Double)
    case bool(Bool)
    case list([String])
    case null

    public init(from decoder: Decoder) throws {
        let container = try decoder.singleValueContainer()
        if container.decodeNil() {
            self = .null
        } else if let value = try? container.decode(Bool.self) {
            self = .bool(value)
        } else if let value = try? container.decode(Double.self) {
            self = .number(value)
        } else if let value = try? container.decode(String.self) {
            self = .string(value)
        } else if let value = try? container.decode([String].self) {
            self = .list(value)
        } else {
            throw DecodingError.dataCorruptedError(
                in: container, debugDescription: "A setting is text, a number, true or false, or a list of names.")
        }
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        switch self {
        case .string(let value): try container.encode(value)
        case .number(let value): try container.encode(value)
        case .bool(let value): try container.encode(value)
        case .list(let value): try container.encode(value)
        case .null: try container.encodeNil()
        }
    }

    /// The value as JSONSerialization takes it, for a request's body.
    public var object: Any {
        switch self {
        case .string(let value): return value
        case .number(let value): return value
        case .bool(let value): return value
        case .list(let value): return value
        case .null: return NSNull()
        }
    }
}

/// The JSON decoder for every answer from the core.
public func coreDecoder() -> JSONDecoder {
    let decoder = JSONDecoder()
    decoder.keyDecodingStrategy = .convertFromSnakeCase
    return decoder
}
