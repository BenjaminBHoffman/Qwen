// The core's answers, as the app reads them (server/api.py). Keys arrive in snake_case and are decoded with
// .convertFromSnakeCase; anything optional is optional here, so an older or newer core never breaks the app.
import Foundation

public struct Summary: Decodable, Equatable {
    public var name: String
    public var presence: String
    public var corner: String
    public var persona: PersonaRef?
    public var working: Bool
    public var current: ProjectInfo?
    public var projects: [ProjectInfo]
    public var approvals: [ApprovalInfo]
    public var notices: [NoticeInfo]
    public var events: [EventInfo]
    public var models: ModelsStatus
    public var voice: VoiceInfo?
    public var capabilities: [CapabilityInfo]?
    public var chatVersion: Int?
}

/// The Chat tab's transcript (chat.py): this session's messages, newest last, held only in the core's memory.
public struct ChatLog: Decodable, Equatable {
    public var version: Int
    public var limit: Int
    public var messages: [ChatMessage]
}

/// The workbench's desktop, ready to watch (noca/desktop.py): the link the workspace window loads (it signs in by
/// itself when ``signedIn``), on this Mac's ``port``, for the workbench VM ``vm``.
public struct DesktopView: Decodable, Equatable {
    public var url: String
    public var signedIn: Bool
    public var port: Int
    public var vm: String
}

/// The workspace window's trail (work/trail.py): what Qwen ran and wrote in the workbench, newest last, this session.
public struct WorkTrail: Decodable, Equatable {
    public var version: Int
    public var entries: [TrailEntry]
    public var project: String?
}

/// One thing done: a "command" (``ok`` is whether it succeeded, ``detail`` the end of its output), a "file" written,
/// a "commit" (``detail`` is its id), or a "note" (an announcement).
public struct TrailEntry: Decodable, Equatable, Identifiable {
    public var id: Int
    public var time: String
    public var kind: String
    public var text: String
    public var detail: String
    public var ok: Bool?
    public var project: String
}

/// One message: who said it ("you" or "qwen"), how ("spoken", "typed", "phone", or "update"), and when (HH:MM).
public struct ChatMessage: Decodable, Equatable, Identifiable {
    public var id: Int
    public var who: String
    public var text: String
    public var kind: String
    public var time: String
}

/// One of Qwen's capabilities (activity.py): the orb draws an orbiting structure for each, with strands to the ones
/// in use.
public struct CapabilityInfo: Decodable, Equatable, Identifiable {
    public var id: String
    public var name: String
    public var active: Bool

    public init(id: String, name: String, active: Bool) {
        self.id = id
        self.name = name
        self.active = active
    }
}

public struct PersonaRef: Decodable, Equatable {
    public var slug: String
    public var name: String
}

public struct ProjectInfo: Decodable, Equatable, Identifiable {
    public var id: String
    public var title: String
    public var status: String
    public var phase: String
    public var paused: Bool
    public var done: Int
    public var total: Int
    public var question: String
    public var deliveredTo: String
}

public struct ApprovalInfo: Decodable, Equatable, Identifiable {
    public var id: String
    public var projectId: String
    public var kind: String
    public var title: String
    public var detail: String
    public var status: String
}

public struct NoticeInfo: Decodable, Equatable, Identifiable {
    public var id: Int
    public var kind: String
    public var text: String
    public var target: String
}

public struct EventInfo: Decodable, Equatable, Identifiable {
    public var id: Int
    public var kind: String
    public var text: String
}

public struct ModelsStatus: Decodable, Equatable {
    public var presence: String
    public var budgetGb: Double
    public var usedGb: Double
    public var roles: [String: RoleStatus]
}

public struct RoleStatus: Decodable, Equatable {
    public var state: String
    public var inUse: Int
    public var sizeGb: Double
    public var title: String
    public var problem: String
    public var engine: String?
}

public struct VoiceIDStatus: Decodable, Equatable {
    public var enrolled: Bool
    public var windows: Int
    public var consistency: Double
    public var threshold: Double
}

public struct CompareStarted: Decodable, Equatable {
    public var group: String
}

public struct VoiceInfo: Decodable, Equatable {
    public var listening: Bool
    public var speaking: Bool
}

public struct PersonaList: Decodable, Equatable {
    public var active: String
    public var voices: [String]
    public var cloning: Bool
    public var personas: [PersonaInfo]
    public var dimensions: [TraitDimension]?
    public var voiceChoices: [VoiceChoice]?
    public var designedAccents: [String]?
}

/// One of the Customize panel's sliders (traits.py): its two ends, its group, and what it's for. Its values arrive in
/// dictionaries keyed by its id, a single lowercase word, so the decoder's snake-case conversion leaves them alone.
public struct TraitDimension: Decodable, Equatable, Identifiable {
    public var id: String
    public var group: String
    public var title: String
    public var low: String
    public var high: String
    public var help: String
}

/// Something Grow learned for a persona (grow.py), in words, with the day; each can be undone.
public struct TraitChange: Decodable, Equatable, Identifiable {
    public var id: String
    public var dimension: String
    public var text: String
    public var source: String
    public var when: String
}

/// A built-in voice, with the accent and voice its name stands for (af_heart: American, female).
public struct VoiceChoice: Decodable, Equatable, Identifiable {
    public var name: String
    public var accent: String
    public var gender: String
    public var id: String { name }
}

public struct PersonaInfo: Decodable, Equatable, Identifiable {
    public var slug: String
    public var name: String
    public var personality: String
    public var replyStyle: String
    public var voice: PersonaVoice
    public var traits: [String: Double]?
    public var effective: [String: Double]?
    public var grow: Bool?
    public var changes: [TraitChange]?
    public var notes: [String: String]?
    public var orb: OrbLook?  // how its orb looks (decision 59); an older core sends none
    public var id: String { slug }
}

public struct PersonaVoice: Decodable, Equatable {
    public var builtin: String
    public var clip: String
    public var transcript: String
    public var rights: String
    public var hasClip: Bool?
    public var speed: Double?
}

public struct PluginInfo: Decodable, Equatable, Identifiable {
    public var name: String
    public var kind: String
    public var enabled: Bool?
    public var problem: String?
    public var detail: String?
    public var command: String?
    public var tools: [PluginTool]?
    public var id: String { "\(kind):\(name)" }
}

public struct PluginTool: Decodable, Equatable, Identifiable {
    public var name: String
    public var description: String
    public var readOnly: Bool
    public var trusted: Bool
    public var id: String { name }
}

public struct DevicesInfo: Decodable, Equatable {
    public var remoteEnabled: Bool
    public var tailscale: TailscaleInfo
    public var address: String
    public var paired: [PairedDevice]
    public var targets: [TargetInfo]
}

public struct TailscaleInfo: Decodable, Equatable {
    public var hostname: String
    public var problem: String
}

public struct PairedDevice: Decodable, Equatable, Identifiable {
    public var name: String
    public var kind: String
    public var created: String
    public var lastSeen: String?
    public var id: String { name }
}

public struct TargetInfo: Decodable, Equatable, Identifiable {
    public var id: String
    public var kind: String
    public var name: String
    public var state: String
    public var detail: String?
    public var desktopUrl: String?
    public var approval: String?
    public var problem: String?
    public var address: String?  // the workbench's address on this Mac's local network, from Multipass
}

/// The workbench booted (``POST /api/targets/workbench/boot``) and where it is, so the app can ask macOS to let it in.
public struct WorkbenchAddress: Decodable, Equatable {
    public var address: String
}

/// The owner's standing rules (the Rules tab), and the facts Qwen remembers (rules.py).
public struct RulesInfo: Decodable, Equatable {
    public var rules: [RuleInfo]
    public var facts: [String]
    public var style: [String]?  // how Qwen has learned to talk to the owner (style.py)
}

public struct RuleInfo: Decodable, Equatable, Identifiable {
    public var id: String
    public var text: String
    public var appliesTo: String
    public var source: String
    public var created: Double
}

public struct PairingCode: Decodable, Equatable {
    public var code: String
    public var minutes: Int
}
