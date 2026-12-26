// The orb's behaviour, as numbers: what each state looks like, and how the audio level moves it. Pure, so it can be
// tested without drawing. The look is Qwen's own: a sphere of amber light, made of glowing fragments, that always
// turns, around a swirling white-hot core inside a HUD of rings. It breathes while idle, ripples with your voice while
// it listens, swirls fast and lights up while it thinks, swells with its own voice as it speaks, circles while it
// works in the background, and turns red-orange when something needs you. Reduce Motion holds it still.
import Foundation

public enum OrbMode: String, Equatable, CaseIterable {
    case asleep, dozing, idle, listening, hearing, thinking, speaking, working, attention
}

/// One drawn frame: sizes are fractions of the orb's full radius; hue is 0...1 (HSB); `glow` is how brightly it's
/// lit (up to about 1.3); `spin` turns the swirl at its core and `turn` the shell of light, both in radians.
public struct OrbFrame: Equatable {
    public var radius: Double
    public var glow: Double
    public var hue: Double
    public var saturation: Double
    public var brightness: Double
    public var ringOpacity: Double
    public var spin: Double
    public var ripple: Double
    public var turn: Double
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
        let moving = reduceMotion ? 0.0 : time
        switch mode {
        case .asleep:
            return OrbFrame(radius: 0.66, glow: 0.18, hue: 0.06, saturation: 0.9, brightness: 0.45,
                            ringOpacity: 0.12, spin: moving * 0.1, ripple: 0, turn: moving * 0.03)
        case .dozing:
            return OrbFrame(radius: 0.7 + breathe, glow: 0.32, hue: 0.07, saturation: 0.9, brightness: 0.62,
                            ringOpacity: 0.22, spin: moving * 0.18, ripple: 0, turn: moving * 0.05)
        case .idle:
            return OrbFrame(radius: 0.74 + breathe, glow: 0.48, hue: 0.08, saturation: 0.88, brightness: 0.85,
                            ringOpacity: 0.32, spin: moving * 0.3, ripple: 0, turn: moving * 0.08)
        case .listening, .hearing:
            let lift = mode == .hearing ? level * 0.12 : 0
            let ripple = reduceMotion ? 0 : (mode == .hearing ? 0.4 + level * 0.6 : 0.25)
            return OrbFrame(radius: 0.76 + breathe + lift, glow: 0.62 + level * 0.35, hue: 0.1, saturation: 0.8,
                            brightness: 0.95, ringOpacity: 0.45, spin: moving * 0.45, ripple: ripple,
                            turn: moving * 0.1)
        case .thinking:
            return OrbFrame(radius: 0.74 + breathe, glow: 0.95, hue: 0.075, saturation: 0.92, brightness: 1.0,
                            ringOpacity: 0.95, spin: moving * 1.6, ripple: 0, turn: moving * 0.32)
        case .speaking:
            return OrbFrame(radius: 0.78 + level * 0.2, glow: 0.8 + level * 0.45, hue: 0.085, saturation: 0.78,
                            brightness: 1.0, ringOpacity: 0.55 + level * 0.35, spin: moving * 0.8, ripple: 0,
                            turn: moving * 0.16)
        case .working:
            return OrbFrame(radius: 0.72 + breathe, glow: 0.6, hue: 0.07, saturation: 0.9, brightness: 0.9,
                            ringOpacity: 0.7, spin: moving * 0.6, ripple: 0, turn: moving * 0.12)
        case .attention:
            let pulse = reduceMotion ? 0 : (sin(time * 2 * .pi / 1.6) + 1) * 0.05
            return OrbFrame(radius: 0.74 + pulse, glow: 0.7 + pulse * 2, hue: 0.025, saturation: 0.92,
                            brightness: 1.0, ringOpacity: 0.6, spin: moving * 0.5, ripple: 0, turn: moving * 0.08)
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
        case "live": return .listening  // Live mode has the conversation (decision 55)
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
