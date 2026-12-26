// The orb, drawn every frame (Canvas) from OrbDynamics (QwenKit) and from what the core says Qwen is using:
// - its core: a dense sphere of circuit traces with sparks running along them, and rings turning around a white-hot
//   nucleus; never still, brighter and faster as Qwen thinks and speaks, with a beam through it while it thinks;
// - a looser mantle of traces around it, and a ring of data about its middle;
// - an orbiting structure for each capability (web search, orchestration, coding, the Mac, memory, and one for every
//   plugin the owner adds), each on its own tilted orbit;
// - strands from the core to every capability in use, with light running out along them: the brain at work there.
// The pointer brings it closer: the sphere leans toward it, and the structure under it lights up and says its name.
// Click it to open or close the panel; hold it, or drag it, to move it (OrbHitView). Reduce Motion holds it still.
import AppKit
import Foundation
import QwenKit
import SwiftUI

struct OrbView: View {
    @ObservedObject var model: AppModel
    var onClick: () -> Void = {}
    var onMove: (MovePhase) -> Void = { _ in }
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @StateObject private var motion = OrbMotion()  // not @State: see PersonaForm in PersonasView.swift

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30.0, paused: false)) { context in
            let time = context.date.timeIntervalSinceReferenceDate
            let look = model.orbLook  // the active persona's (decision 59)
            let turning = time * look.spin
            Canvas { canvas, size in
                let abilities = model.summary?.capabilities ?? []
                motion.advance(to: time, level: model.level, abilities: abilities, size: size)
                let frame = motion.dynamics.frame(mode: model.orbMode, time: turning, reduceMotion: reduceMotion)
                let painter = OrbPainter(frame: frame, time: turning, still: reduceMotion, abilities: abilities,
                                         motion: motion, labels: look.labels, look: look, mode: model.orbMode)
                painter.paint(&canvas, size: size)
            }
        }
        .overlay(OrbHitArea(onClick: onClick, onMove: onMove, onHover: { point in motion.hover = point }))
        .accessibilityElement()
        .accessibilityLabel("Qwen")
        .accessibilityValue(model.orbMode.rawValue)
        .accessibilityHint("Click to open or close Qwen's panel; hold and drag to move it")
        .accessibilityAddTraits(.isButton)
        .accessibilityAction { onClick() }
    }
}

/// The orb's motion from one frame to the next, kept by @StateObject so it lasts while the view is rebuilt. Nothing is
/// @Published: the timeline redraws the orb every frame anyway, and drawing advances it. Drawing twice at the same
/// time changes nothing.
final class OrbMotion: ObservableObject {
    private(set) var dynamics = OrbDynamics()
    private(set) var levels: [String: Double] = [:]  // each capability's strands: 0 (none) to 1 (in use), eased
    private(set) var lean = CGPoint.zero  // toward the pointer, each axis -1...1, eased
    var hover: CGPoint?  // the pointer over the orb, in its own (top-left) coordinates
    private var lastTime: Double = 0

    /// Strands to these capabilities at once, as if in use: for the app's icon (Icon.swift).
    func light(_ ids: [String]) {
        for id in ids {
            levels[id] = 1.0
        }
    }

    func advance(to time: Double, level: Double, abilities: [CapabilityInfo], size: CGSize) {
        let dt = lastTime == 0 ? 0 : min(0.25, max(0, time - lastTime))
        lastTime = time
        dynamics.feed(level: level, dt: dt)
        let rate = min(1.0, dt * 3.0)
        for ability in abilities {
            let current = levels[ability.id] ?? 0.0
            let target = ability.active ? 1.0 : 0.0
            levels[ability.id] = current + (target - current) * rate
        }
        var target = CGPoint.zero
        if let point = hover, size.width > 0, size.height > 0 {
            target = CGPoint(x: (point.x / size.width - 0.5) * 2, y: (0.5 - point.y / size.height) * 2)
        }
        let follow = CGFloat(min(1.0, dt * 2.5))
        lean = CGPoint(x: lean.x + (target.x - lean.x) * follow, y: lean.y + (target.y - lean.y) * follow)
    }
}

/// A point in the orb's space: x right, y up, z toward the viewer; one unit is the orb's reach.
struct P3 {
    var x: Double
    var y: Double
    var z: Double
}

/// A turn about the vertical axis (yaw), then a tilt toward the viewer (pitch).
struct Turn {
    let cosYaw: Double
    let sinYaw: Double
    let cosPitch: Double
    let sinPitch: Double

    init(yaw: Double, pitch: Double) {
        cosYaw = cos(yaw)
        sinYaw = sin(yaw)
        cosPitch = cos(pitch)
        sinPitch = sin(pitch)
    }

    func apply(_ point: P3) -> P3 {
        let x1 = point.x * cosYaw + point.z * sinYaw
        let z1 = point.z * cosYaw - point.x * sinYaw
        let y2 = point.y * cosPitch - z1 * sinPitch
        let z2 = point.y * sinPitch + z1 * cosPitch
        return P3(x: x1, y: y2, z: z2)
    }
}

/// A circuit trace on the unit sphere: short straight steps that turn by eighths, like the tracks on a board, with a
/// brightness and a twinkle of its own.
struct OrbTrace {
    let points: [P3]
    let weight: Double
    let phase: Double
    let rate: Double
}

enum OrbScene {
    /// The core's dense skin, and the looser mantle around it; seeded, so the orb looks the same at every launch.
    static let core: [OrbTrace] = traces(count: 170, steps: 7, step: 0.075, seed: 0x5DEE_CE66D)
    static let mantle: [OrbTrace] = traces(count: 80, steps: 5, step: 0.11, seed: 0x2545_F491_4F6C_DD1D)

    static func traces(count: Int, steps: Int, step: Double, seed start: UInt64) -> [OrbTrace] {
        var seed = start
        func roll() -> Double {
            seed = seed &* 6_364_136_223_846_793_005 &+ 1_442_695_040_888_963_407
            return Double(seed >> 11) / 9_007_199_254_740_992.0
        }
        var made: [OrbTrace] = []
        made.reserveCapacity(count)
        for _ in 0..<count {
            var latitude = asin(roll() * 1.9 - 0.95)
            var longitude = roll() * 2.0 * Double.pi
            var heading = Double(Int(roll() * 8.0)) * Double.pi / 4.0
            let length = steps + Int(roll() * Double(steps))
            var points: [P3] = [unit(latitude, longitude)]
            for _ in 0..<length {
                if roll() < 0.35 {
                    heading += (roll() < 0.5 ? -1.0 : 1.0) * Double.pi / 4.0
                }
                latitude = min(1.35, max(-1.35, latitude + sin(heading) * step))
                longitude += cos(heading) * step / max(0.3, cos(latitude))
                points.append(unit(latitude, longitude))
            }
            made.append(OrbTrace(points: points, weight: 0.35 + 0.65 * roll(), phase: roll() * 6.283,
                                 rate: 0.5 + 2.0 * roll()))
        }
        return made
    }

    static func unit(_ latitude: Double, _ longitude: Double) -> P3 {
        P3(x: cos(latitude) * cos(longitude), y: sin(latitude), z: cos(latitude) * sin(longitude))
    }
}

/// Where a capability's structure orbits: its own radius, tilt, direction, and speed, spread by the golden angle so
/// that any number of them share the space evenly.
struct OrbOrbit {
    let radius: Double
    let speed: Double
    let phase: Double
    private let cosPitch: Double
    private let sinPitch: Double
    private let cosYaw: Double
    private let sinYaw: Double

    init(index: Int, count: Int) {
        let pitch = -1.0 + 2.0 * (Double(index) * 0.618034 + 0.17).truncatingRemainder(dividingBy: 1.0)
        let yaw = Double(index) * 2.399963
        radius = 0.80 + 0.075 * Double(index % 3)
        speed = (index % 2 == 0 ? 1.0 : -1.0) * (0.14 + 0.035 * Double(index % 4))
        phase = 2.0 * Double.pi * Double(index) / Double(max(1, count))
        cosPitch = cos(pitch)
        sinPitch = sin(pitch)
        cosYaw = cos(yaw)
        sinYaw = sin(yaw)
    }

    /// The point at `angle` along this orbit, `scale` times its radius: the ring tilted about x, then turned about y.
    func point(_ angle: Double, scale: Double = 1.0) -> P3 {
        let r = radius * scale
        let x = cos(angle) * r
        let z = sin(angle) * r
        let y1 = -z * sinPitch
        let z1 = z * cosPitch
        return P3(x: x * cosYaw + z1 * sinYaw, y: y1, z: z1 * cosYaw - x * sinYaw)
    }
}

/// Draws one frame. Light is added (plusLighter), so where it overlaps it brightens, as light does.
struct OrbPainter {
    let frame: OrbFrame
    let time: Double
    let still: Bool
    let abilities: [CapabilityInfo]
    let motion: OrbMotion
    var labels: Bool = true  // the names by the structures in use or under the pointer; not on the icon
    var look = OrbLook()  // the persona's colors, surge, halo, and details (decision 59); Qwen's own by default
    var mode: OrbMode = .idle  // for the attention color

    private struct Layer {
        var soft = Path()
        var bright = Path()
    }

    /// A capability's structure this frame: where it is on its orbit, how much its strands show, and whether the
    /// pointer is on it.
    private struct Placed {
        let ability: CapabilityInfo
        let orbit: OrbOrbit
        let angle: Double
        let node: P3
        let screen: CGPoint
        let level: Double
        let hovered: Bool
    }

    /// How lit the frame is, with the look's surge: what's above idle is scaled, so 0 stays calm and 2 is vivid.
    private var glowLevel: Double {
        let idle = 0.48
        return frame.glow <= idle ? frame.glow : idle + (frame.glow - idle) * look.surgeStrength
    }

    private var energy: Double {
        min(1.3 + 0.3 * max(0.0, look.surgeStrength - 1.0), glowLevel)
    }

    func paint(_ canvas: inout GraphicsContext, size: CGSize) {
        let center = CGPoint(x: size.width / 2, y: size.height / 2)
        let reach = Double(min(size.width, size.height)) / 2 * 0.9
        let palette = OrbPalette(look: look, frame: frame, mode: mode)
        let color = Color(palette.core)
        let hot = Color(palette.center)
        let shellColor = Color(palette.shell)
        let ringColor = Color(palette.rings)
        let nodeColor = Color(palette.nodes)
        let nodeHot = look.nodes.isEmpty ? hot : Color(HSB(hue: palette.nodes.hue,
                                                            saturation: palette.nodes.saturation * 0.45,
                                                            brightness: 1.0))
        let strandColor = Color(palette.strands)
        let surgeColor = Color(palette.surge)
        let leanX = still ? 0.0 : Double(motion.lean.x)
        let leanY = still ? 0.0 : Double(motion.lean.y)
        let view = Turn(yaw: leanX * 0.35, pitch: 0.28 + leanY * 0.25)
        let placed = place(center: center, reach: reach, view: view)
        halo(&canvas, center: center, radius: reach * 0.6, color: color)
        canvas.blendMode = .plusLighter
        for item in placed where item.node.z < 0 {
            structure(&canvas, item, center: center, reach: reach, view: view, color: nodeColor, hot: nodeHot)
        }
        ring(&canvas, center: center, reach: reach, view: view, color: ringColor, front: false)
        let mantleTurn = Turn(yaw: -frame.turn * 0.6 + leanX * 0.35, pitch: 0.42 + leanY * 0.25)
        let mantle = shell(OrbScene.mantle, center: center, radius: reach * 0.64, turn: mantleTurn)
        light(&canvas, mantle.back, color: shellColor, strength: 0.22)
        for item in placed where item.level > 0.02 {
            strands(&canvas, item, center: center, color: strandColor, hot: surgeColor)
        }
        core(&canvas, center: center, reach: reach, color: color, hot: hot, surge: surgeColor, leanX: leanX,
             leanY: leanY)
        light(&canvas, mantle.front, color: shellColor, strength: 0.5)
        ring(&canvas, center: center, reach: reach, view: view, color: ringColor, front: true)
        for item in placed where item.node.z >= 0 {
            structure(&canvas, item, center: center, reach: reach, view: view, color: nodeColor, hot: nodeHot)
        }
        for item in placed where labels && (item.hovered || item.level > 0.5) {
            label(&canvas, item, center: center, reach: reach)
        }
        if frame.ripple > 0 && look.ripples {
            ripples(&canvas, center: center, radius: reach * 0.45, color: ringColor)
        }
    }

    // The capabilities -------------------------------------------------------------------------------------------
    private func place(center: CGPoint, reach: Double, view: Turn) -> [Placed] {
        let shown = Array(abilities.prefix(12))
        let orbits: [OrbOrbit] = shown.indices.map { OrbOrbit(index: $0, count: shown.count) }
        let angles: [Double] = orbits.map { orbit in orbit.phase + (still ? 0.0 : time * orbit.speed) }
        let nodes: [P3] = shown.indices.map { view.apply(orbits[$0].point(angles[$0])) }
        let screens: [CGPoint] = nodes.map { project($0, center: center, reach: reach) }
        var hovered = -1
        if let pointer = motion.hover {
            var best = 16.0 * 16.0
            for (index, screen) in screens.enumerated() {
                let dx = Double(screen.x - pointer.x)
                let dy = Double(screen.y - pointer.y)
                if dx * dx + dy * dy < best {
                    best = dx * dx + dy * dy
                    hovered = index
                }
            }
        }
        var placed: [Placed] = []
        for index in shown.indices {
            placed.append(Placed(ability: shown[index], orbit: orbits[index], angle: angles[index],
                                 node: nodes[index], screen: screens[index],
                                 level: motion.levels[shown[index].id] ?? 0.0, hovered: index == hovered))
        }
        return placed
    }

    /// A capability's structure: a fragment of a shell (three arcs, ticks across them, and circuit teeth), and its
    /// node, where strands arrive.
    private func structure(_ canvas: inout GraphicsContext, _ item: Placed, center: CGPoint, reach: Double, view: Turn,
                           color: Color, hot: Color) {
        let depth = 0.5 + 0.25 * (item.node.z + 1.0)
        let lit = (0.35 + 0.65 * item.level + (item.hovered ? 0.45 : 0.0)) * depth
        let span = 0.85
        var arcs = Path()
        for scale in [0.95, 1.0, 1.05] {
            for step in 0...14 {
                let angle = item.angle - span / 2 + span * Double(step) / 14.0
                let point = project(view.apply(item.orbit.point(angle, scale: scale)), center: center, reach: reach)
                if step == 0 {
                    arcs.move(to: point)
                } else {
                    arcs.addLine(to: point)
                }
            }
        }
        var ticks = Path()
        for step in 0...7 {
            let angle = item.angle - span / 2 + span * Double(step) / 7.0
            ticks.move(to: project(view.apply(item.orbit.point(angle, scale: 0.95)), center: center, reach: reach))
            ticks.addLine(to: project(view.apply(item.orbit.point(angle, scale: 1.05)), center: center, reach: reach))
        }
        var teeth = Path()
        for tooth in 0..<3 {
            var angle = item.angle - span * 0.3 + span * 0.3 * Double(tooth)
            var scale = 1.05
            teeth.move(to: project(view.apply(item.orbit.point(angle, scale: scale)), center: center, reach: reach))
            for zig in 0..<4 {
                scale += 0.025
                angle += zig % 2 == 0 ? 0.04 : -0.025
                teeth.addLine(to: project(view.apply(item.orbit.point(angle, scale: scale)), center: center,
                                          reach: reach))
            }
        }
        canvas.stroke(arcs, with: .color(color.opacity(min(1.0, 0.6 * lit))), lineWidth: 0.8)
        canvas.stroke(ticks, with: .color(color.opacity(min(1.0, 0.4 * lit))), lineWidth: 0.6)
        canvas.stroke(teeth, with: .color(color.opacity(min(1.0, 0.5 * lit))), lineWidth: 0.6)
        let pulse = still ? 0.0 : 0.5 + 0.5 * sin(time * 4.0 + item.orbit.phase)
        let size = 1.8 + 1.4 * item.level * pulse + (item.hovered ? 1.0 : 0.0)
        canvas.fill(circle(item.screen, size), with: .color(hot.opacity(min(1.0, 0.45 + 0.55 * lit))))
        if item.level > 0.05 || item.hovered {
            let strength = max(item.level, item.hovered ? 0.6 : 0.0)
            canvas.stroke(circle(item.screen, size + 2.5 + 2.0 * pulse),
                          with: .color(color.opacity(0.6 * strength)), lineWidth: 0.8)
        }
    }

    /// Strands from the core to a capability in use, swaying, with light running out along them.
    private func strands(_ canvas: inout GraphicsContext, _ item: Placed, center: CGPoint, color: Color, hot: Color) {
        let end = item.screen
        let dx = Double(end.x - center.x)
        let dy = Double(end.y - center.y)
        let length = max(1.0, (dx * dx + dy * dy).squareRoot())
        let normalX = -dy / length
        let normalY = dx / length
        let middleX = Double(center.x) + dx * 0.5
        let middleY = Double(center.y) + dy * 0.5
        var lines = Path()
        var sparks = Path()
        for strand in 0..<4 {
            let offset = Double(strand) - 1.5
            let sway = still ? 0.0 : sin(time * 1.7 + Double(strand) * 1.3 + item.orbit.phase) * 0.12
            let bend = (offset * 0.09 + sway) * length
            let control = CGPoint(x: middleX + normalX * bend, y: middleY + normalY * bend)
            lines.move(to: center)
            lines.addQuadCurve(to: end, control: control)
            for spark in 0..<2 {
                let run = time * 0.8 + Double(strand) * 0.27 + Double(spark) * 0.5
                let along = still ? 0.5 : run.truncatingRemainder(dividingBy: 1.0)
                sparks.addPath(circle(bezier(center, control, end, along), 1.3))
            }
        }
        let level = item.level
        canvas.drawLayer { glow in
            glow.addFilter(.blur(radius: 2.0))
            glow.stroke(lines, with: .color(color.opacity(0.45 * level)), lineWidth: 2.2)
        }
        canvas.stroke(lines, with: .color(color.opacity(0.75 * level)), lineWidth: 0.8)
        if look.sparks {
            canvas.fill(sparks, with: .color(hot.opacity(0.95 * level)))
        }
    }

    private func label(_ canvas: inout GraphicsContext, _ item: Placed, center: CGPoint, reach: Double) {
        let lowest = Double(center.x) - reach * 0.78
        let highest = Double(center.x) + reach * 0.78
        let x = min(highest, max(lowest, Double(item.screen.x)))
        let text = Text(item.ability.name.uppercased())
            .font(.system(size: 7.5, weight: .semibold, design: .monospaced))
            .foregroundColor(item.hovered ? Theme.gold : Theme.amber)
        canvas.draw(text, at: CGPoint(x: x, y: Double(item.screen.y) - 9.0), anchor: .center)
    }

    // The core and its mantle -----------------------------------------------------------------------------------
    private func core(_ canvas: inout GraphicsContext, center: CGPoint, reach: Double, color: Color, hot: Color,
                      surge: Color, leanX: Double, leanY: Double) {
        let radius = reach * 0.42 * frame.radius / 0.74
        let turn = Turn(yaw: frame.turn + leanX * 0.35, pitch: 0.42 + leanY * 0.25)
        let skin = shell(OrbScene.core, center: center, radius: radius, turn: turn)
        light(&canvas, skin.back, color: color, strength: 0.35)
        nucleus(&canvas, center: center, radius: radius, color: color, hot: hot)
        light(&canvas, skin.front, color: color, strength: 1.0)
        sparks(&canvas, center: center, radius: radius, turn: turn, hot: surge)
        glow(&canvas, center: center, radius: radius, color: color, hot: hot)
        if glowLevel > 0.85 && !still {
            beam(&canvas, center: center, radius: radius, hot: surge)
        }
    }

    /// A shell of traces this frame, turned toward the viewer, split into its far half and its near half, and by
    /// brightness.
    private func shell(_ traces: [OrbTrace], center: CGPoint, radius: Double,
                       turn: Turn) -> (back: Layer, front: Layer) {
        var back = Layer()
        var front = Layer()
        let lit = 0.45 + 0.55 * energy
        for trace in traces {
            let twinkle = still ? 0.8 : 0.55 + 0.45 * sin(time * trace.rate + trace.phase)
            let bright = trace.weight * twinkle * lit > 0.5
            var path = Path()
            var depth = 0.0
            for (index, point) in trace.points.enumerated() {
                let turned = turn.apply(point)
                depth += turned.z
                let screen = CGPoint(x: Double(center.x) + turned.x * radius, y: Double(center.y) - turned.y * radius)
                if index == 0 {
                    path.move(to: screen)
                } else {
                    path.addLine(to: screen)
                }
            }
            if depth < 0 {
                if bright {
                    back.bright.addPath(path)
                } else {
                    back.soft.addPath(path)
                }
            } else if bright {
                front.bright.addPath(path)
            } else {
                front.soft.addPath(path)
            }
        }
        return (back: back, front: front)
    }

    /// Bright traces get a blurred glow under them (only where it shows: the near halves), then the faint ones.
    private func light(_ canvas: inout GraphicsContext, _ layer: Layer, color: Color, strength: Double) {
        if strength >= 0.5 {
            let glow = color.opacity(min(1.0, 0.45 * strength * energy))
            canvas.drawLayer { blurred in
                blurred.addFilter(.blur(radius: 2.2))
                blurred.stroke(layer.bright, with: .color(glow), lineWidth: 2.4)
            }
        }
        canvas.stroke(layer.soft, with: .color(color.opacity(min(1.0, 0.42 * strength))), lineWidth: 0.6)
        canvas.stroke(layer.bright, with: .color(color.opacity(min(1.0, 0.95 * strength))), lineWidth: 0.9)
    }

    /// Rings turning inside the core, each on its own slant, the inner ones white-hot.
    private func nucleus(_ canvas: inout GraphicsContext, center: CGPoint, radius: Double, color: Color, hot: Color) {
        let active = frame.ringOpacity
        for index in 0..<7 {
            let step = Double(index)
            let direction = index % 2 == 0 ? 0.6 : -0.45
            var layer = canvas
            layer.translateBy(x: center.x, y: center.y)
            layer.rotate(by: .radians(step * 0.9 + (still ? 0.0 : frame.spin * direction)))
            layer.scaleBy(x: 1, y: CGFloat(0.35 + 0.08 * step))
            let start = step * 1.3 + (still ? 0.0 : time * (0.3 + 0.07 * step))
            var arc = Path()
            arc.addArc(center: .zero, radius: CGFloat(radius * (0.22 + 0.1 * step)), startAngle: .radians(start),
                       endAngle: .radians(start + 4.2), clockwise: false)
            let shade = index < 3 ? hot : color
            let alpha = (0.25 + 0.55 * active) * (1.0 - step * 0.08)
            layer.stroke(arc, with: .color(shade.opacity(alpha)), lineWidth: 0.7)
        }
    }

    /// Sparks running along some of the core's traces, on its near side.
    private func sparks(_ canvas: inout GraphicsContext, center: CGPoint, radius: Double, turn: Turn, hot: Color) {
        guard !still, look.sparks else { return }
        var dots = Path()
        for index in stride(from: 0, to: OrbScene.core.count, by: 7) {
            let trace = OrbScene.core[index]
            let count = trace.points.count
            guard count > 1 else { continue }
            let travel = (time * trace.rate * 0.3 + trace.phase).truncatingRemainder(dividingBy: 1.0)
            let position = travel * Double(count - 1)
            let lower = min(count - 2, Int(position))
            let mix = position - Double(lower)
            let a = turn.apply(trace.points[lower])
            let b = turn.apply(trace.points[lower + 1])
            guard a.z + (b.z - a.z) * mix > 0 else { continue }
            let x = Double(center.x) + (a.x + (b.x - a.x) * mix) * radius
            let y = Double(center.y) - (a.y + (b.y - a.y) * mix) * radius
            dots.addPath(circle(CGPoint(x: x, y: y), 1.1))
        }
        canvas.fill(dots, with: .color(hot.opacity(min(1.0, 0.6 + 0.4 * energy))))
    }

    private func glow(_ canvas: inout GraphicsContext, center: CGPoint, radius: Double, color: Color, hot: Color) {
        let lit = min(1.0, energy)
        let pulse = still ? 0.0 : 0.08 * sin(time * 3.1)
        let size = radius * (0.38 + 0.12 * energy + pulse)
        let gradient = Gradient(colors: [Color.white.opacity(0.85 * lit), hot.opacity(0.6 * lit), color.opacity(0.18),
                                         Color.clear])
        let shading = GraphicsContext.Shading.radialGradient(gradient, center: center, startRadius: 0,
                                                             endRadius: CGFloat(size))
        canvas.fill(circle(center, size), with: shading)
    }

    /// While Qwen thinks hard (or speaks loudly), a flickering beam crosses the core.
    private func beam(_ canvas: inout GraphicsContext, center: CGPoint, radius: Double, hot: Color) {
        let flicker = 0.55 + 0.45 * sin(time * 9.0) * sin(time * 3.7)
        let strength = max(0.0, min(1.0, (glowLevel - 0.85) * 4.0)) * flicker
        let dx = cos(-1.05) * radius * 1.55
        let dy = sin(1.05) * radius * 1.55
        var line = Path()
        line.move(to: CGPoint(x: Double(center.x) - dx, y: Double(center.y) - dy))
        line.addLine(to: CGPoint(x: Double(center.x) + dx, y: Double(center.y) + dy))
        canvas.drawLayer { glow in
            glow.addFilter(.blur(radius: 3))
            glow.stroke(line, with: .color(hot.opacity(0.5 * strength)), lineWidth: 3)
        }
        canvas.stroke(line, with: .color(Color.white.opacity(0.8 * strength)), lineWidth: 0.9)
    }

    /// A ring of data about the orb's middle, its dashes running round; the far half is drawn behind the core.
    private func ring(_ canvas: inout GraphicsContext, center: CGPoint, reach: Double, view: Turn, color: Color,
                      front: Bool) {
        let spin = Turn(yaw: still ? 0.2 : 0.2 + time * 0.07, pitch: 0.0)
        let count = 72
        var dashes = Path()
        for index in 0..<count where index % 3 != 2 {
            let first = Double(index) / Double(count) * 2.0 * Double.pi
            let last = first + 2.0 * Double.pi / Double(count) * (index % 2 == 0 ? 0.9 : 0.5)
            let start = view.apply(spin.apply(P3(x: cos(first) * 0.74, y: 0.0, z: sin(first) * 0.74)))
            let end = view.apply(spin.apply(P3(x: cos(last) * 0.74, y: 0.0, z: sin(last) * 0.74)))
            guard (start.z >= 0) == front else { continue }
            dashes.move(to: project(start, center: center, reach: reach))
            dashes.addLine(to: project(end, center: center, reach: reach))
        }
        let strength = (front ? 0.55 : 0.25) * (0.5 + 0.5 * frame.ringOpacity)
        canvas.stroke(dashes, with: .color(color.opacity(strength)), lineWidth: front ? 1.1 : 0.8)
    }

    private func halo(_ canvas: inout GraphicsContext, center: CGPoint, radius: Double, color: Color) {
        let lit = min(1.0, energy) * look.halo
        let gradient = Gradient(colors: [color.opacity(0.3 * lit), color.opacity(0.07 * lit), Color.clear])
        let shading = GraphicsContext.Shading.radialGradient(gradient, center: center,
                                                             startRadius: CGFloat(radius * 0.2),
                                                             endRadius: CGFloat(radius * 1.6))
        canvas.fill(circle(center, radius * 1.6), with: shading)
    }

    /// Rings spreading outward while it hears you.
    private func ripples(_ canvas: inout GraphicsContext, center: CGPoint, radius: Double, color: Color) {
        for index in 0..<3 {
            let phase = (time * 0.8 + Double(index) / 3.0).truncatingRemainder(dividingBy: 1.0)
            let ring = circle(center, radius * (1.0 + phase * 0.6))
            canvas.stroke(ring, with: .color(color.opacity((1.0 - phase) * 0.5 * frame.ripple)), lineWidth: 1.2)
        }
    }

    // Geometry ---------------------------------------------------------------------------------------------------
    private func project(_ point: P3, center: CGPoint, reach: Double) -> CGPoint {
        CGPoint(x: Double(center.x) + point.x * reach, y: Double(center.y) - point.y * reach)
    }

    private func bezier(_ start: CGPoint, _ control: CGPoint, _ end: CGPoint, _ along: Double) -> CGPoint {
        let rest = 1.0 - along
        let x = rest * rest * Double(start.x) + 2.0 * rest * along * Double(control.x) + along * along * Double(end.x)
        let y = rest * rest * Double(start.y) + 2.0 * rest * along * Double(control.y) + along * along * Double(end.y)
        return CGPoint(x: x, y: y)
    }

    private func circle(_ center: CGPoint, _ radius: Double) -> Path {
        Path(ellipseIn: CGRect(x: Double(center.x) - radius, y: Double(center.y) - radius, width: radius * 2,
                               height: radius * 2))
    }
}

/// The orb's mouse, in AppKit: a click opens or closes the panel; holding it (or dragging it) moves it; the pointer
/// over it is reported, for the orb to lean toward. AppKit rather than SwiftUI gestures, so that a click always
/// lands, even while the panel isn't the key window, and the window never drags itself.
struct OrbHitArea: NSViewRepresentable {
    let onClick: () -> Void
    let onMove: (MovePhase) -> Void
    let onHover: (CGPoint?) -> Void

    func makeNSView(context: Context) -> OrbHitView {
        let view = OrbHitView()
        update(view)
        return view
    }

    func updateNSView(_ view: OrbHitView, context: Context) {
        update(view)
    }

    private func update(_ view: OrbHitView) {
        view.onClick = onClick
        view.onMove = onMove
        view.onHover = onHover
    }
}

final class OrbHitView: NSView {
    var onClick: (() -> Void)?
    var onMove: ((MovePhase) -> Void)?
    var onHover: ((CGPoint?) -> Void)?
    private var tracking: NSTrackingArea?

    override var isFlipped: Bool { true }
    override var mouseDownCanMoveWindow: Bool { false }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool {
        true
    }

    /// Only the round orb takes the mouse; its square's corners let clicks through.
    override func hitTest(_ point: NSPoint) -> NSView? {
        let local = convert(point, from: superview)
        let radius = min(bounds.width, bounds.height) / 2
        let dx = local.x - bounds.midX
        let dy = local.y - bounds.midY
        return dx * dx + dy * dy <= radius * radius ? self : nil
    }

    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        window?.acceptsMouseMovedEvents = true  // for the pointer over the orb, while the panel isn't key
    }

    override func updateTrackingAreas() {
        super.updateTrackingAreas()
        if let old = tracking {
            removeTrackingArea(old)
        }
        let area = NSTrackingArea(rect: bounds, options: [.mouseEnteredAndExited, .mouseMoved, .activeAlways,
                                                          .inVisibleRect], owner: self, userInfo: nil)
        addTrackingArea(area)
        tracking = area
    }

    override func mouseMoved(with event: NSEvent) {
        onHover?(convert(event.locationInWindow, from: nil))
    }

    override func mouseExited(with event: NSEvent) {
        onHover?(nil)
    }

    /// Up within a third of a second, without moving: a click. Held longer, or dragged: a move, until let go.
    override func mouseDown(with event: NSEvent) {
        guard let window = window else { return }
        let start = NSEvent.mouseLocation
        let lift = Date().addingTimeInterval(0.35)
        var moving = false
        while true {
            let until = moving ? Date.distantFuture : lift
            guard let next = window.nextEvent(matching: [.leftMouseUp, .leftMouseDragged], until: until,
                                              inMode: .eventTracking, dequeue: true) else {
                if !moving {
                    moving = true
                    onMove?(.began)
                }
                continue
            }
            if next.type == .leftMouseUp {
                if moving {
                    onMove?(.ended)
                } else {
                    onClick?()
                }
                return
            }
            let now = NSEvent.mouseLocation
            let dx = now.x - start.x
            let dy = now.y - start.y
            if !moving && dx * dx + dy * dy > 16 {
                moving = true
                onMove?(.began)
            }
            if moving {
                onMove?(.changed)
            }
        }
    }
}
