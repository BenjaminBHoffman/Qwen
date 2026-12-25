// The orb, drawn every frame from OrbDynamics (QwenKit): a sphere of amber light made of glowing fragments that
// gather in patches, like cities seen from orbit, turning slowly around a white-hot swirling core, inside a HUD of thin
// rings, ticks, a sweeping scanner, and corner brackets. It always moves. Thinking spins the core and the scanner fast
// and lights everything up; speaking swells it with Qwen's voice; hearing ripples it; something waiting turns it
// red-orange. With Reduce Motion on, it holds still and only its light changes.
import Foundation
import QwenKit
import SwiftUI

struct OrbView: View {
    @ObservedObject var model: AppModel
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @StateObject private var motion = OrbMotion()  // not @State: see PersonaForm in PersonasView.swift

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30.0, paused: false)) { context in
            let time = context.date.timeIntervalSinceReferenceDate
            Canvas { canvas, size in
                motion.advance(to: time, level: model.level)
                let mode = model.orbMode
                let frame = motion.dynamics.frame(mode: mode, time: time, reduceMotion: reduceMotion)
                OrbPainter(frame: frame, time: time, still: reduceMotion).paint(&canvas, size: size)
            }
        }
        .accessibilityElement()
        .accessibilityLabel("Qwen")
        .accessibilityValue(model.orbMode.rawValue)
        .accessibilityHint("Click to open or close Qwen's panel; hold and drag to move it")
        .accessibilityAddTraits(.isButton)
    }
}

/// The orb's motion from one frame to the next, kept by @StateObject so it lasts while the view is rebuilt. Nothing is
/// @Published: the timeline redraws the orb every frame anyway, and the drawing advances it, the way Apple's
/// TimelineView and Canvas samples keep a particle system. Drawing twice at the same time changes nothing.
final class OrbMotion: ObservableObject {
    private(set) var dynamics = OrbDynamics()
    private var lastTime: Double = 0

    func advance(to time: Double, level: Double) {
        let dt = lastTime == 0 ? 0 : time - lastTime
        lastTime = time
        dynamics.feed(level: level, dt: dt)
    }
}

/// One fragment of light on the unit sphere: where it is, how long its streak is, and how it twinkles.
struct OrbParticle {
    let x: Double
    let y: Double
    let z: Double
    let length: Double
    let weight: Double
    let phase: Double
    let rate: Double

    /// The shell: points spread evenly over the sphere (a Fibonacci lattice), thinned and brightened in patches so the
    /// light gathers like cities. Seeded, so the orb looks the same at every launch.
    static let shell: [OrbParticle] = make(count: 900)

    static func make(count: Int) -> [OrbParticle] {
        var seed: UInt64 = 0x2545_F491_4F6C_DD1D
        func roll() -> Double {
            seed = seed &* 6_364_136_223_846_793_005 &+ 1_442_695_040_888_963_407
            return Double(seed >> 11) / 9_007_199_254_740_992.0
        }
        let golden = Double.pi * (3.0 - 5.0.squareRoot())
        var made: [OrbParticle] = []
        made.reserveCapacity(count)
        for index in 0..<count {
            let y = 1.0 - 2.0 * (Double(index) + 0.5) / Double(count)
            let ring = (1.0 - y * y).squareRoot()
            let angle = golden * Double(index)
            let latitude = asin(y)
            let broad = sin(angle * 0.37 + 1.3) * cos(latitude * 2.6)
            let fine = 0.55 * sin(angle * 0.11 - latitude * 3.1)
            let weight = min(1.0, max(0.0, 0.45 + 0.55 * (broad + fine) + 0.25 * (roll() - 0.5)))
            if weight < 0.12 && roll() < 0.7 {
                continue
            }
            let length = 0.015 + 0.06 * roll() * roll()
            made.append(OrbParticle(x: cos(angle) * ring, y: y, z: sin(angle) * ring, length: length,
                                    weight: 0.25 + 0.75 * weight, phase: roll() * 6.283, rate: 0.6 + 2.4 * roll()))
        }
        return made
    }
}

/// Draws one frame of the orb into a Canvas. Light is added (plusLighter), so where it overlaps it brightens.
struct OrbPainter {
    let frame: OrbFrame
    let time: Double
    let still: Bool

    private struct Layer {
        var bright = Path()
        var soft = Path()
    }

    func paint(_ canvas: inout GraphicsContext, size: CGSize) {
        let center = CGPoint(x: size.width / 2, y: size.height / 2)
        let half = Double(min(size.width, size.height)) / 2
        let base = half * 0.56
        let radius = base * frame.radius / 0.74
        let color = Color(hue: frame.hue, saturation: frame.saturation, brightness: frame.brightness)
        let hot = Color(hue: min(1.0, frame.hue + 0.035), saturation: frame.saturation * 0.4, brightness: 1.0)
        halo(&canvas, center: center, radius: radius, color: color)
        canvas.blendMode = .plusLighter
        hud(&canvas, center: center, base: base, color: color)
        var back = Layer()
        var front = Layer()
        shell(center: center, radius: radius, back: &back, front: &front)
        light(&canvas, back, color: color, strength: 0.35)
        swirl(&canvas, center: center, radius: radius, color: color, hot: hot)
        light(&canvas, front, color: color, strength: 1.0)
        core(&canvas, center: center, radius: radius, color: color, hot: hot)
        if frame.ripple > 0 {
            ripples(&canvas, center: center, radius: radius, color: color)
        }
    }

    private var energy: Double {
        min(1.3, frame.glow)
    }

    /// A soft glow behind it all.
    private func halo(_ canvas: inout GraphicsContext, center: CGPoint, radius: Double, color: Color) {
        let reach = radius * 1.7
        let glow = min(1.0, energy)
        let gradient = Gradient(colors: [color.opacity(0.32 * glow), color.opacity(0.08 * glow), Color.clear])
        let shading = GraphicsContext.Shading.radialGradient(gradient, center: center,
                                                             startRadius: CGFloat(radius * 0.2),
                                                             endRadius: CGFloat(reach))
        canvas.fill(circle(center, reach), with: shading)
    }

    /// The HUD: two thin rings, ticks every 6 degrees, a scanner sweeping the outer ring, two short arcs turning the
    /// other way, and corner brackets.
    private func hud(_ canvas: inout GraphicsContext, center: CGPoint, base: Double, color: Color) {
        let active = frame.ringOpacity
        canvas.stroke(circle(center, base * 1.2), with: .color(color.opacity(0.3 * (0.5 + active))), lineWidth: 0.7)
        canvas.stroke(circle(center, base * 1.34), with: .color(color.opacity(0.2 * (0.5 + active))), lineWidth: 0.7)
        var ticks = Path()
        let drift = still ? 0.0 : time * 0.05
        for index in 0..<60 {
            let angle = Double(index) * Double.pi / 30.0 + drift
            let inner = base * (index % 5 == 0 ? 1.24 : 1.28)
            ticks.move(to: point(center, inner, angle))
            ticks.addLine(to: point(center, base * 1.31, angle))
        }
        canvas.stroke(ticks, with: .color(color.opacity(0.3 + 0.4 * active)), lineWidth: 0.8)
        let sweep = still ? 0.0 : frame.spin * 0.6 + time * 0.4
        var scanner = Path()
        scanner.addArc(center: center, radius: CGFloat(base * 1.42), startAngle: .radians(sweep),
                       endAngle: .radians(sweep + 0.9), clockwise: false)
        canvas.stroke(scanner, with: .color(color.opacity(0.35 + 0.6 * active)),
                      style: StrokeStyle(lineWidth: 2, lineCap: .round))
        for offset in [0.0, Double.pi] {
            let start = offset - sweep * 0.7
            var arc = Path()
            arc.addArc(center: center, radius: CGFloat(base * 1.12), startAngle: .radians(start),
                       endAngle: .radians(start + 0.5), clockwise: false)
            canvas.stroke(arc, with: .color(color.opacity(0.25 + 0.5 * active)), lineWidth: 1.2)
        }
        let edge = base * 1.6
        let frameRect = CGRect(x: Double(center.x) - edge, y: Double(center.y) - edge, width: edge * 2,
                               height: edge * 2)
        let corners = Brackets(length: CGFloat(base * 0.3)).path(in: frameRect)
        canvas.stroke(corners, with: .color(color.opacity(0.45 + 0.3 * active)), lineWidth: 1)
    }

    /// The shell's fragments this frame, turned and tilted toward the viewer, split into the far half (drawn behind
    /// the core) and the near half, and by brightness.
    private func shell(center: CGPoint, radius: Double, back: inout Layer, front: inout Layer) {
        let turnCos = cos(frame.turn)
        let turnSin = sin(frame.turn)
        let tilt = 0.42
        let tiltCos = cos(tilt)
        let tiltSin = sin(tilt)
        let lit = 0.45 + 0.55 * energy
        let reach = 0.6 + 0.6 * energy
        let cx = Double(center.x)
        let cy = Double(center.y)
        for particle in OrbParticle.shell {
            let x1 = particle.x * turnCos + particle.z * turnSin
            let z1 = particle.z * turnCos - particle.x * turnSin
            let y2 = particle.y * tiltCos - z1 * tiltSin
            let z2 = particle.y * tiltSin + z1 * tiltCos
            let twinkle = still ? 0.8 : 0.55 + 0.45 * sin(time * particle.rate + particle.phase)
            let depth = 0.3 + 0.35 * (z2 + 1.0)
            let light = particle.weight * twinkle * depth * lit
            if light < 0.1 {
                continue
            }
            let px = cx + x1 * radius
            let py = cy - y2 * radius
            let streak = particle.length * radius * reach * (0.4 + 0.6 * abs(z2))
            let start = CGPoint(x: px - streak / 2, y: py)
            let end = CGPoint(x: px + streak / 2, y: py + streak * 0.12)
            if z2 < 0 {
                if light > 0.45 {
                    add(&back.bright, start, end)
                } else {
                    add(&back.soft, start, end)
                }
            } else if light > 0.45 {
                add(&front.bright, start, end)
            } else {
                add(&front.soft, start, end)
            }
        }
    }

    /// One half of the shell: the bright fragments with a blurred glow under them, then the faint ones.
    private func light(_ canvas: inout GraphicsContext, _ layer: Layer, color: Color, strength: Double) {
        let glow = color.opacity(min(1.0, 0.5 * strength * energy))
        canvas.drawLayer { blurred in
            blurred.addFilter(.blur(radius: 2.5))
            blurred.stroke(layer.bright, with: .color(glow), style: StrokeStyle(lineWidth: 3, lineCap: .round))
        }
        canvas.stroke(layer.soft, with: .color(color.opacity(0.5 * strength)),
                      style: StrokeStyle(lineWidth: 1, lineCap: .round))
        canvas.stroke(layer.bright, with: .color(color.opacity(0.95 * strength)),
                      style: StrokeStyle(lineWidth: 1.4, lineCap: .round))
    }

    /// The core: arcs swirling round the centre in two tilted planes, the inner ones white-hot.
    private func swirl(_ canvas: inout GraphicsContext, center: CGPoint, radius: Double, color: Color, hot: Color) {
        let active = frame.ringOpacity
        let lit = min(1.0, energy)
        for plane in 0..<2 {
            var layer = canvas
            layer.translateBy(x: center.x, y: center.y)
            layer.rotate(by: .radians(plane == 0 ? -0.55 : 0.75))
            layer.scaleBy(x: 1, y: CGFloat(plane == 0 ? 0.55 : 0.4))
            let direction = plane == 0 ? 1.0 : -1.3
            let size = plane == 0 ? 1.0 : 0.8
            for index in 0..<5 {
                let step = Double(index)
                let arcRadius = radius * (0.14 + 0.085 * step) * size
                let start = frame.spin * direction * (1.0 + 0.25 * step) + step * 1.7
                let sweep = still ? 2.0 : 1.6 + 0.9 * sin(time * 0.6 + step + Double(plane))
                var arc = Path()
                arc.addArc(center: .zero, radius: CGFloat(arcRadius), startAngle: .radians(start),
                           endAngle: .radians(start + sweep), clockwise: false)
                let alpha = (0.25 + 0.6 * active) * (1.0 - step * 0.12) * lit
                let shade = index < 2 ? hot : color
                layer.stroke(arc, with: .color(shade.opacity(alpha)),
                             style: StrokeStyle(lineWidth: CGFloat(1.6 - step * 0.18), lineCap: .round))
            }
        }
    }

    /// The white-hot centre, pulsing a little, brighter as it lights up.
    private func core(_ canvas: inout GraphicsContext, center: CGPoint, radius: Double, color: Color, hot: Color) {
        let lit = min(1.0, energy)
        let pulse = still ? 0.0 : 0.06 * sin(time * 3.1)
        let reach = radius * (0.32 + 0.12 * energy + pulse)
        let gradient = Gradient(colors: [Color.white.opacity(0.9 * lit), hot.opacity(0.75 * lit), color.opacity(0.25),
                                         Color.clear])
        let shading = GraphicsContext.Shading.radialGradient(gradient, center: center, startRadius: 0,
                                                             endRadius: CGFloat(reach))
        canvas.fill(circle(center, reach), with: shading)
    }

    /// Rings spreading outward while it hears you.
    private func ripples(_ canvas: inout GraphicsContext, center: CGPoint, radius: Double, color: Color) {
        for index in 0..<3 {
            let phase = (time * 0.8 + Double(index) / 3.0).truncatingRemainder(dividingBy: 1.0)
            let ring = circle(center, radius * (1.0 + phase * 0.45))
            canvas.stroke(ring, with: .color(color.opacity((1.0 - phase) * 0.5 * frame.ripple)), lineWidth: 1.2)
        }
    }

    private func add(_ path: inout Path, _ start: CGPoint, _ end: CGPoint) {
        path.move(to: start)
        path.addLine(to: end)
    }

    private func point(_ center: CGPoint, _ distance: Double, _ angle: Double) -> CGPoint {
        CGPoint(x: Double(center.x) + cos(angle) * distance, y: Double(center.y) + sin(angle) * distance)
    }

    private func circle(_ center: CGPoint, _ radius: Double) -> Path {
        Path(ellipseIn: CGRect(x: Double(center.x) - radius, y: Double(center.y) - radius, width: radius * 2,
                               height: radius * 2))
    }
}
