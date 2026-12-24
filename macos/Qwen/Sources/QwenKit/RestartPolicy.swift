// When the app starts a child again after it exits (Q-APP5): soon, then later, and at most `limit` times in
// `window` seconds, so a child that can't run (a missing model, a typo in a setting) doesn't loop; the app then
// shows its reason and a Start button. A restart the app asked for (to apply a setting) doesn't count.
import Foundation

public struct RestartPolicy: Equatable {
    public let limit: Int
    public let window: TimeInterval
    public private(set) var starts: [TimeInterval] = []

    public init(limit: Int = 3, window: TimeInterval = 300) {
        self.limit = limit
        self.window = window
    }

    /// A start, at `time` (seconds on any steady clock).
    public mutating func started(at time: TimeInterval) {
        starts = starts.filter { time - $0 < window } + [time]
    }

    /// How long to wait before starting again after an exit at `time`, or `nil` to give up and ask the owner.
    public func delay(at time: TimeInterval) -> TimeInterval? {
        let recent = starts.filter { time - $0 < window }.count
        guard recent < limit else { return nil }
        return recent == 0 ? 0 : pow(2, Double(recent - 1))
    }

    /// The owner pressed Start, or the child ran fine for a while: count afresh.
    public mutating func reset() {
        starts = []
    }
}
