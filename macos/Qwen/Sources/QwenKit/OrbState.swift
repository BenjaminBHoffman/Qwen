// The orb's behaviour, as numbers: what each state looks like, and how the audio level moves it. Pure, so it can be
// tested without drawing. The look is Qwen's own: a soft, glowing sphere that breathes while idle, ripples with your
// voice while it listens, swirls while it thinks, swells with its own voice as it speaks, circles while it works in
// the background, and warms to amber when something needs you.
import Foundation

public enum OrbMode: String, Equatable, CaseIterable {
    case asleep, dozing, idle, listening, hearing, thinking, speaking, working, attention
}

/// One drawn frame: sizes are fractions of the orb's full radius; hue is 0...1 (HSB).
public struct OrbFrame: Equatable {
    public var radius: Double
    public var glow: Double
    public var hue: Double
    public var saturation: Double
    public var brightness: Double
    public var ringOpacity: Double
    public var spin: Double
    public var ripple: Double
}

public struct OrbDynamics: Equatable {
    /// The smoothed audio level, 0...1: quick to rise, slower to fall, so speech reads as a pulse, not a flicker.
    public private(set) var level: Double = 0

    public init() {}

    public mutating func feed(level raw: Double, dt: Double) {
        let target = min(1, max(0, raw))
        let rate = target > level ? 18.0 : 5.0
        let step = min(1, max(0, dt) * rate)
        level += (target - level) * step
    }

    public func frame(mode: OrbMode, time: Double, reduceMotion: Bool = false) -> OrbFrame {
        let breathe = reduceMotion ? 0 : sin(time * 2 * .pi / 4.5) * 0.025
        switch mode {
        case .asleep:
            return OrbFrame(radius: 0.62, glow: 0.15, hue: 0.62, saturation: 0.35, brightness: 0.45,
                            ringOpacity: 0, spin: 0, ripple: 0)
        case .dozing:
            return OrbFrame(radius: 0.68 + breathe, glow: 0.3, hue: 0.6, saturation: 0.5, brightness: 0.65,
                            ringOpacity: 0, spin: 0, ripple: 0)
        case .idle:
            return OrbFrame(radius: 0.74 + breathe, glow: 0.45, hue: 0.56, saturation: 0.65, brightness: 0.85,
                            ringOpacity: 0, spin: 0, ripple: 0)
        case .listening, .hearing:
            let lift = mode == .hearing ? level * 0.12 : 0
            return OrbFrame(radius: 0.76 + breathe + lift, glow: 0.6 + level * 0.3, hue: 0.53, saturation: 0.7,
                            brightness: 0.95, ringOpacity: 0.35, spin: 0,
                            ripple: reduceMotion ? 0 : (mode == .hearing ? 0.4 + level * 0.6 : 0.25))
        case .thinking:
            return OrbFrame(radius: 0.72 + breathe, glow: 0.55, hue: 0.72, saturation: 0.6, brightness: 0.9,
                            ringOpacity: 0.6, spin: reduceMotion ? 0 : time * 1.6, ripple: 0)
        case .speaking:
            return OrbFrame(radius: 0.78 + level * 0.2, glow: 0.7 + level * 0.3, hue: 0.58, saturation: 0.45,
                            brightness: 1.0, ringOpacity: 0.25 + level * 0.3, spin: 0, ripple: 0)
        case .working:
            return OrbFrame(radius: 0.7 + breathe, glow: 0.45, hue: 0.47, saturation: 0.6, brightness: 0.85,
                            ringOpacity: 0.5, spin: reduceMotion ? 0 : time * 0.6, ripple: 0)
        case .attention:
            let pulse = reduceMotion ? 0 : (sin(time * 2 * .pi / 1.6) + 1) * 0.05
            return OrbFrame(radius: 0.74 + pulse, glow: 0.6 + pulse, hue: 0.1, saturation: 0.75, brightness: 1.0,
                            ringOpacity: 0.4, spin: 0, ripple: 0)
        }
    }

    /// The mode from what the core says: the stream's conversation state wins, then an approval waiting, then
    /// background work, then presence.
    public static func mode(stream: String, playing: Bool, presence: String, working: Bool,
                            waiting: Bool) -> OrbMode {
        if playing || stream == "speaking" { return .speaking }
        switch stream {
        case "hearing": return .hearing
        case "thinking": return .thinking
        case "listening": return waiting ? .attention : .listening
        default: break
        }
        if waiting { return .attention }
        if working { return .working }
        switch presence {
        case "asleep": return .asleep
        case "awake": return .idle
        default: return .dozing
        }
    }
}
