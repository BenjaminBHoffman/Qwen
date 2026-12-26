// How a persona's orb looks (decision 59): a color for each of its parts, its size, how strongly it surges with
// energy while Qwen thinks and speaks, how fast it turns, the glow around it, and which details it shows. The core
// keeps it in the persona's file (personas.py); a color left empty is Qwen's own amber, which shifts with what it's
// doing. OrbPalette turns a look and a frame into the colors to draw: a chosen color keeps its hue and is lit as the
// frame is, so it still dims as Qwen dozes and brightens as it speaks, and it leans toward the attention color when
// something needs the owner. Pure, so the tests check it without drawing.
import Foundation

/// A part of the orb that takes a color, with the name the Personas tab shows for it.
public struct OrbPart: Identifiable, Equatable {
    public let key: String
    public let name: String
    public var id: String { key }
}

public struct OrbLook: Decodable, Equatable {
    public var core = ""
    public var center = ""
    public var shell = ""
    public var rings = ""
    public var nodes = ""
    public var strands = ""
    public var surge = ""
    public var attention = ""
    public var size = 1.0
    public var surgeStrength = 1.0
    public var spin = 1.0
    public var halo = 1.0
    public var labels = true
    public var ripples = true
    public var sparks = true

    public static let parts: [OrbPart] = [
        OrbPart(key: "core", name: "Core"), OrbPart(key: "center", name: "Center"),
        OrbPart(key: "shell", name: "Shell"), OrbPart(key: "rings", name: "Rings"),
        OrbPart(key: "nodes", name: "Nodes"), OrbPart(key: "strands", name: "Strands"),
        OrbPart(key: "surge", name: "Surge"), OrbPart(key: "attention", name: "Needs you"),
    ]

    public init() {}

    private enum CodingKeys: String, CodingKey {
        case core, center, shell, rings, nodes, strands, surge, attention, size, surgeStrength, spin, halo, labels,
             ripples, sparks
    }

    public init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        core = try values.decodeIfPresent(String.self, forKey: .core) ?? ""
        center = try values.decodeIfPresent(String.self, forKey: .center) ?? ""
        shell = try values.decodeIfPresent(String.self, forKey: .shell) ?? ""
        rings = try values.decodeIfPresent(String.self, forKey: .rings) ?? ""
        nodes = try values.decodeIfPresent(String.self, forKey: .nodes) ?? ""
        strands = try values.decodeIfPresent(String.self, forKey: .strands) ?? ""
        surge = try values.decodeIfPresent(String.self, forKey: .surge) ?? ""
        attention = try values.decodeIfPresent(String.self, forKey: .attention) ?? ""
        size = try values.decodeIfPresent(Double.self, forKey: .size) ?? 1.0
        surgeStrength = try values.decodeIfPresent(Double.self, forKey: .surgeStrength) ?? 1.0
        spin = try values.decodeIfPresent(Double.self, forKey: .spin) ?? 1.0
        halo = try values.decodeIfPresent(Double.self, forKey: .halo) ?? 1.0
        labels = try values.decodeIfPresent(Bool.self, forKey: .labels) ?? true
        ripples = try values.decodeIfPresent(Bool.self, forKey: .ripples) ?? true
        sparks = try values.decodeIfPresent(Bool.self, forKey: .sparks) ?? true
    }

    /// A part's color by its key ("core", "rings", ...): "#RRGGBB", or "" for Qwen's own.
    public subscript(color key: String) -> String {
        get {
            switch key {
            case "core": return core
            case "center": return center
            case "shell": return shell
            case "rings": return rings
            case "nodes": return nodes
            case "strands": return strands
            case "surge": return surge
            case "attention": return attention
            default: return ""
            }
        }
        set {
            switch key {
            case "core": core = newValue
            case "center": center = newValue
            case "shell": shell = newValue
            case "rings": rings = newValue
            case "nodes": nodes = newValue
            case "strands": strands = newValue
            case "surge": surge = newValue
            case "attention": attention = newValue
            default: break
            }
        }
    }

    /// What the core keeps (personas.py), in its own names.
    public var payload: [String: Any] {
        ["core": core, "center": center, "shell": shell, "rings": rings, "nodes": nodes, "strands": strands,
         "surge": surge, "attention": attention, "size": size, "surge_strength": surgeStrength, "spin": spin,
         "halo": halo, "labels": labels, "ripples": ripples, "sparks": sparks]
    }
}

/// A color as hue, saturation, and brightness, each 0...1.
public struct HSB: Equatable {
    public var hue: Double
    public var saturation: Double
    public var brightness: Double

    public init(hue: Double, saturation: Double, brightness: Double) {
        self.hue = hue
        self.saturation = saturation
        self.brightness = brightness
    }

    /// "#RRGGBB" (the "#" may be left out) as HSB; nil for anything else.
    public init?(hex: String) {
        let digits = hex.hasPrefix("#") ? String(hex.dropFirst()) : hex
        guard digits.count == 6, let value = Int(digits, radix: 16) else { return nil }
        let red = Double((value >> 16) & 0xFF) / 255.0
        let green = Double((value >> 8) & 0xFF) / 255.0
        let blue = Double(value & 0xFF) / 255.0
        let highest = max(red, max(green, blue))
        let lowest = min(red, min(green, blue))
        let spread = highest - lowest
        var hue = 0.0
        if spread > 0 {
            if highest == red {
                hue = (green - blue) / spread
            } else if highest == green {
                hue = (blue - red) / spread + 2.0
            } else {
                hue = (red - green) / spread + 4.0
            }
            hue /= 6.0
            if hue < 0 {
                hue += 1.0
            }
        }
        self.init(hue: hue, saturation: highest == 0 ? 0 : spread / highest, brightness: highest)
    }
}

/// The colors to draw one frame with.
public struct OrbPalette: Equatable {
    public var core: HSB
    public var center: HSB
    public var shell: HSB
    public var rings: HSB
    public var nodes: HSB
    public var strands: HSB
    public var surge: HSB

    /// Qwen's own colors for a frame: its amber, and the white-hot amber at its center.
    public static func own(_ frame: OrbFrame) -> (color: HSB, hot: HSB) {
        (HSB(hue: frame.hue, saturation: frame.saturation, brightness: frame.brightness),
         HSB(hue: min(1.0, frame.hue + 0.035), saturation: frame.saturation * 0.4, brightness: 1.0))
    }

    public init(look: OrbLook, frame: OrbFrame, mode: OrbMode) {
        let own = OrbPalette.own(frame)
        let lift = frame.brightness / 0.85  // its idle brightness: dimmer dozing, brighter speaking
        let tint = frame.saturation / 0.88
        let calling = mode == .attention
        let target = HSB(hex: look.attention) ?? HSB(hue: 0.025, saturation: 0.92, brightness: 1.0)
        func part(_ hex: String, _ fallback: HSB) -> HSB {
            guard var chosen = HSB(hex: hex) else { return fallback }  // Qwen's own: red-orange already when called
            chosen.saturation = min(1.0, chosen.saturation * tint)
            chosen.brightness = min(1.0, chosen.brightness * lift)
            return calling ? OrbPalette.lean(chosen, toward: target, by: 0.65) : chosen
        }
        core = part(look.core, own.color)
        center = part(look.center, own.hot)
        shell = part(look.shell, own.color)
        rings = part(look.rings, own.color)
        nodes = part(look.nodes, own.color)
        strands = part(look.strands, own.color)
        surge = part(look.surge, own.hot)
    }

    /// `color` moved `amount` of the way to `target`, around the hue circle the short way.
    public static func lean(_ color: HSB, toward target: HSB, by amount: Double) -> HSB {
        var difference = target.hue - color.hue
        if difference > 0.5 {
            difference -= 1.0
        } else if difference < -0.5 {
            difference += 1.0
        }
        var hue = color.hue + difference * amount
        if hue < 0 {
            hue += 1.0
        } else if hue >= 1 {
            hue -= 1.0
        }
        return HSB(hue: hue, saturation: color.saturation + (target.saturation - color.saturation) * amount,
                   brightness: color.brightness + (target.brightness - color.brightness) * amount)
    }
}
