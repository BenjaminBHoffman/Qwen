// The orb, drawn every frame from OrbDynamics (QwenKit): a soft sphere of light with a bright core, an outer glow,
// thin orbiting rings when it thinks or works, and ripples when it hears you. With Reduce Motion on, it changes colour
// and brightness only.
import QwenKit
import SwiftUI

struct OrbView: View {
    @ObservedObject var model: AppModel
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @State private var dynamics = OrbDynamics()
    @State private var lastTime: Double = 0

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30.0, paused: false)) { context in
            let time = context.date.timeIntervalSinceReferenceDate
            Canvas { canvas, size in
                draw(in: &canvas, size: size, time: time)
            }
            .onChange(of: time) { _, now in
                let dt = lastTime == 0 ? 0 : now - lastTime
                lastTime = now
                dynamics.feed(level: model.level, dt: dt)
            }
        }
        .accessibilityElement()
        .accessibilityLabel("Qwen")
        .accessibilityValue(model.orbMode.rawValue)
        .accessibilityHint("Tap to talk")
        .accessibilityAddTraits(.isButton)
    }

    private func draw(in canvas: inout GraphicsContext, size: CGSize, time: Double) {
        let frame = dynamics.frame(mode: model.orbMode, time: time, reduceMotion: reduceMotion)
        let center = CGPoint(x: size.width / 2, y: size.height / 2)
        let full = min(size.width, size.height) / 2 * 0.82
        let radius = full * frame.radius
        let color = Color(hue: frame.hue, saturation: frame.saturation, brightness: frame.brightness)
        let pale = Color(hue: frame.hue, saturation: frame.saturation * 0.35, brightness: 1)

        // The glow around it.
        let halo = Path(ellipseIn: CGRect(x: center.x - radius * 1.45, y: center.y - radius * 1.45,
                                          width: radius * 2.9, height: radius * 2.9))
        canvas.fill(halo, with: .radialGradient(Gradient(colors: [color.opacity(0.55 * frame.glow), .clear]),
                                                center: center, startRadius: radius * 0.6, endRadius: radius * 1.45))

        // Ripples while it hears you.
        if frame.ripple > 0 {
            for index in 0..<3 {
                let phase = (time * 0.8 + Double(index) / 3).truncatingRemainder(dividingBy: 1)
                let r = radius * (1.0 + phase * 0.45)
                let ring = Path(ellipseIn: CGRect(x: center.x - r, y: center.y - r, width: r * 2, height: r * 2))
                canvas.stroke(ring, with: .color(color.opacity((1 - phase) * 0.5 * frame.ripple)), lineWidth: 1.5)
            }
        }

        // The sphere: a bright core fading to its colour, then to the edge.
        let body = Path(ellipseIn: CGRect(x: center.x - radius, y: center.y - radius, width: radius * 2,
                                          height: radius * 2))
        let lit = CGPoint(x: center.x - radius * 0.25, y: center.y - radius * 0.3)
        canvas.fill(body, with: .radialGradient(Gradient(stops: [
            .init(color: pale, location: 0),
            .init(color: color.opacity(0.95), location: 0.45),
            .init(color: color.opacity(0.55), location: 0.85),
            .init(color: color.opacity(0.15), location: 1),
        ]), center: lit, startRadius: 0, endRadius: radius * 1.15))

        // Orbiting rings while it thinks or works.
        if frame.ringOpacity > 0 {
            for index in 0..<2 {
                let r = radius * (1.12 + Double(index) * 0.12)
                let startRadians = frame.spin * (index == 0 ? 1 : -0.7) + Double(index)
                var arc = Path()
                arc.addArc(center: center, radius: r, startAngle: Angle(radians: startRadians),
                           endAngle: Angle(radians: startRadians + .pi * 110 / 180), clockwise: false)
                canvas.stroke(arc, with: .color(pale.opacity(frame.ringOpacity)),
                              style: StrokeStyle(lineWidth: 2, lineCap: .round))
            }
        }
    }
}
