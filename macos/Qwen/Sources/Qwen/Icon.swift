// The app's icon, and so the Desktop launcher's: one still frame of the living orb, drawn by its own painter
// (OrbView.swift), on a dark plate the shape of a macOS icon. `Qwen --render-icon PATH` writes it as a 1024-pixel PNG,
// and build.sh makes AppIcon.icns from it. Finder shows icons as still images, so this is the orb mid-thought, with
// strands out to web search and coding; it comes alive when Qwen opens.
import AppKit
import QwenKit
import SwiftUI

enum IconRenderer {
    /// The path after `--render-icon`, when the app was started only to draw its icon.
    static func requestedPath(_ arguments: [String]) -> String? {
        guard let index = arguments.firstIndex(of: "--render-icon"), index + 1 < arguments.count else { return nil }
        return arguments[index + 1]
    }

    /// Draw the icon at 1024 pixels and write it to `path` as PNG; false when it couldn't be.
    @MainActor
    static func render(to path: String) -> Bool {
        let renderer = ImageRenderer(content: OrbIcon())
        renderer.scale = 1024.0 / OrbIcon.side
        guard let image = renderer.cgImage,
              let data = NSBitmapImageRep(cgImage: image).representation(using: .png, properties: [:]) else {
            return false
        }
        return (try? data.write(to: URL(fileURLWithPath: path))) != nil
    }
}

struct OrbIcon: View {
    static let side: CGFloat = 200
    static let abilities = [CapabilityInfo(id: "web", name: "Web search", active: true),
                            CapabilityInfo(id: "orchestration", name: "Orchestration", active: false),
                            CapabilityInfo(id: "coding", name: "Coding", active: true),
                            CapabilityInfo(id: "mac", name: "Your Mac", active: false),
                            CapabilityInfo(id: "memory", name: "Memory", active: false)]

    var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: 37, style: .continuous)
                .fill(LinearGradient(colors: [Color(red: 0.10, green: 0.07, blue: 0.045),
                                              Color(red: 0.012, green: 0.01, blue: 0.008)],
                                     startPoint: .top, endPoint: .bottom))
                .overlay(RoundedRectangle(cornerRadius: 37, style: .continuous)
                    .strokeBorder(Theme.amber.opacity(0.35), lineWidth: 1))
                .frame(width: 164, height: 164)
            Canvas { canvas, size in
                OrbIcon.paint(&canvas, size: size)
            }
            .frame(width: 176, height: 176)
        }
        .frame(width: OrbIcon.side, height: OrbIcon.side)
    }

    /// The orb as it looks mid-thought, a moment into a project.
    static func paint(_ canvas: inout GraphicsContext, size: CGSize) {
        let motion = OrbMotion()
        motion.light(abilities.filter { $0.active }.map { $0.id })
        let time = 14.0
        let frame = OrbDynamics().frame(mode: .thinking, time: time)
        OrbPainter(frame: frame, time: time, still: false, abilities: abilities, motion: motion, labels: false)
            .paint(&canvas, size: size)
    }
}
