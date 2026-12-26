// The Personas tab's Orb section (decision 59): a live preview in the state picked, a color for each part (a row of
// swatches, the system color picker, and Own for Qwen's own amber), sliders for its size, surge, spin, and halo,
// and switches for its labels, ripples, and sparks. Saved into the persona's file with the rest of the persona.
import AppKit
import QwenKit
import SwiftUI

/// What the orb editor is editing (an object, not @State: see PersonaForm in PersonasView.swift).
final class OrbForm: ObservableObject {
    @Published var look = OrbLook()
    @Published var showing: OrbMode = .speaking
}

struct OrbEditor: View {
    @ObservedObject var form: OrbForm
    let save: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("Orb").font(.caption.weight(.semibold))
            HStack(alignment: .top, spacing: 10) {
                OrbPreview(look: form.look, mode: form.showing)
                    .frame(width: 118, height: 118)
                VStack(alignment: .leading, spacing: 4) {
                    Picker("As it", selection: $form.showing) {
                        Text("Rests").tag(OrbMode.idle)
                        Text("Listens").tag(OrbMode.listening)
                        Text("Thinks").tag(OrbMode.thinking)
                        Text("Speaks").tag(OrbMode.speaking)
                        Text("Needs you").tag(OrbMode.attention)
                    }
                    .pickerStyle(.menu)
                    .controlSize(.small)
                    slider("Size", \.size, 0.6...1.5)
                    slider("Surge", \.surgeStrength, 0...2)
                    slider("Spin", \.spin, 0.25...2)
                    slider("Halo", \.halo, 0...2)
                }
            }
            ForEach(OrbLook.parts) { part in
                OrbColorRow(title: part.name, hex: Binding(get: { form.look[color: part.key] },
                                                           set: { form.look[color: part.key] = $0 }))
            }
            Toggle("Labels around it", isOn: $form.look.labels)
            Toggle("Ripples while it hears you", isOn: $form.look.ripples)
            Toggle("Sparks", isOn: $form.look.sparks)
            HStack {
                Button("Save orb") { save() }
                Button("Qwen's own look") { form.look = OrbLook() }
            }
            .controlSize(.small)
            Text("Size is the closed orb's; the open panel keeps its own.")
                .font(.caption2).foregroundStyle(Theme.dim)
        }
        .font(.caption)
    }

    private func slider(_ title: String, _ path: WritableKeyPath<OrbLook, Double>,
                        _ range: ClosedRange<Double>) -> some View {
        HStack(spacing: 6) {
            Text(title).font(.caption2).frame(width: 34, alignment: .leading)
            Slider(value: Binding(get: { form.look[keyPath: path] },
                                  set: { form.look[keyPath: path] = ($0 * 100).rounded() / 100 }), in: range)
            Text(String(format: "%.2f", form.look[keyPath: path])).font(.caption2.monospacedDigit())
                .frame(width: 30, alignment: .trailing)
        }
    }
}

/// One part's color: swatches, the system color picker, and Own (Qwen's own amber, which shifts as it works).
struct OrbColorRow: View {
    let title: String
    @Binding var hex: String

    static let swatches = ["#FFB347", "#FFD27A", "#FF6B3D", "#FF4D8D", "#B36BFF", "#5B8CFF", "#3DD6FF", "#3DFFB4",
                           "#9DFF5B", "#FFFFFF"]

    var body: some View {
        HStack(spacing: 5) {
            Text(title).font(.caption2).frame(width: 58, alignment: .leading)
            ForEach(Self.swatches, id: \.self) { swatch in
                Circle()
                    .fill(Color(hexString: swatch))
                    .frame(width: 12, height: 12)
                    .overlay(Circle().strokeBorder(hex == swatch ? Color.white : Color.clear, lineWidth: 1.5))
                    .onTapGesture { hex = swatch }
            }
            ColorPicker("", selection: Binding(get: { hex.isEmpty ? Theme.amber : Color(hexString: hex) },
                                               set: { hex = $0.hexString }), supportsOpacity: false)
                .labelsHidden()
            Button("Own") { hex = "" }
                .buttonStyle(.borderless)
                .font(.caption2)
                .opacity(hex.isEmpty ? 0.4 : 1.0)
                .help("Qwen's own amber, which shifts with what it's doing")
        }
    }
}

/// The orb as a look makes it, in the state picked, with two capabilities in use.
struct OrbPreview: View {
    let look: OrbLook
    let mode: OrbMode
    @StateObject private var motion = OrbMotion()  // not @State: see PersonaForm

    static let abilities = [CapabilityInfo(id: "web", name: "Web", active: true),
                            CapabilityInfo(id: "memory", name: "Memory", active: true),
                            CapabilityInfo(id: "orchestration", name: "Projects", active: false)]

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30.0, paused: false)) { context in
            let time = context.date.timeIntervalSinceReferenceDate
            let turning = time * look.spin
            Canvas { canvas, size in
                let voice = mode == .speaking || mode == .hearing ? 0.45 + 0.35 * sin(time * 5.0) : 0.0
                motion.advance(to: time, level: max(0.0, voice), abilities: Self.abilities, size: size)
                let frame = motion.dynamics.frame(mode: mode, time: turning)
                let painter = OrbPainter(frame: frame, time: turning, still: false, abilities: Self.abilities,
                                         motion: motion, labels: look.labels, look: look, mode: mode)
                painter.paint(&canvas, size: size)
            }
        }
    }
}

extension Color {
    init(_ hsb: HSB) {
        self.init(hue: hsb.hue, saturation: hsb.saturation, brightness: hsb.brightness)
    }

    /// "#RRGGBB" as a color; Qwen's amber for anything else.
    init(hexString: String) {
        self.init(HSB(hex: hexString) ?? HSB(hue: 0.08, saturation: 0.88, brightness: 1.0))
    }

    /// This color as "#RRGGBB" (sRGB).
    var hexString: String {
        guard let color = NSColor(self).usingColorSpace(.sRGB) else { return "" }
        func byte(_ value: CGFloat) -> Int { max(0, min(255, Int((value * 255).rounded()))) }
        return String(format: "#%02X%02X%02X", byte(color.redComponent), byte(color.greenComponent),
                      byte(color.blueComponent))
    }
}
