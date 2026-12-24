// How the menu bar shows Qwen (Q-APP2): asleep, dozing, listening, talking, working with a count, or needing
// approval, from the core's summary and the audio stream's own state. Shown only, never decided here.
import Foundation

public struct MenuLook: Equatable {
    public var symbol: String
    public var label: String
    public var count: Int?
    public var attention: Bool
}

public enum MenuState {
    /// - Parameters:
    ///   - summary: the core's latest summary, `nil` when it hasn't answered.
    ///   - conversation: the stream's state ("listening", "hearing", "thinking", "speaking", ...), "" without one.
    ///   - starting: the app is starting the voice server.
    public static func look(summary: Summary?, conversation: String, starting: Bool = false) -> MenuLook {
        guard let summary = summary else {
            return starting ? MenuLook(symbol: "circle.dashed", label: "Qwen is starting", count: nil, attention: false)
                : MenuLook(symbol: "exclamationmark.triangle", label: "Qwen isn't running", count: nil,
                           attention: true)
        }
        let count = summary.working > 0 ? summary.working : nil
        if summary.approvals > 0 {
            let label = summary.approvals == 1 ? "Needs your approval" : "\(summary.approvals) need your approval"
            return MenuLook(symbol: "exclamationmark.bubble", label: label, count: count, attention: true)
        }
        let state = summary.lifecycle?.state ?? "awake"
        if conversation == "speaking" || summary.speaking {
            return MenuLook(symbol: "waveform", label: "Talking", count: count, attention: false)
        }
        if state == "awake" || ["hearing", "thinking"].contains(conversation) {
            return MenuLook(symbol: "ear", label: "Listening", count: count, attention: false)
        }
        switch state {
        case "working":
            let label = summary.working == 1 ? "Working on one task" : "Working on \(summary.working) tasks"
            return MenuLook(symbol: "gearshape.2", label: summary.working > 0 ? label : "Working", count: count,
                            attention: false)
        case "dozing":
            return MenuLook(symbol: "moon", label: "Dozing", count: count, attention: false)
        case "asleep":
            return MenuLook(symbol: "moon.zzz", label: "Asleep", count: count, attention: false)
        default:
            return MenuLook(symbol: "ear", label: "Listening", count: count, attention: false)
        }
    }
}
