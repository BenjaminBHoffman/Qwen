// Qwen's look: a dark glass panel lit in amber, with thin lines, corner brackets, and monospaced labels, like the HUD
// around the orb. Every view takes its colours, type, and controls from here.
import SwiftUI

enum Theme {
    static let amber = Color(red: 1.0, green: 0.60, blue: 0.16)
    static let gold = Color(red: 1.0, green: 0.80, blue: 0.42)
    static let ember = Color(red: 1.0, green: 0.34, blue: 0.16)
    static let ink = Color(red: 0.97, green: 0.93, blue: 0.87)
    static let dim = Color(red: 0.70, green: 0.60, blue: 0.48)
    static let panel = Color(red: 0.030, green: 0.024, blue: 0.020)
    static let well = Color(red: 0.075, green: 0.058, blue: 0.042)
    static let line = Color(red: 1.0, green: 0.60, blue: 0.16).opacity(0.28)

    static func mono(_ size: CGFloat, _ weight: Font.Weight = .regular) -> Font {
        .system(size: size, weight: weight, design: .monospaced)
    }
}

/// Corner brackets, the HUD's frame: four short L-shapes at the corners of a rectangle.
struct Brackets: Shape {
    var length: CGFloat = 8

    func path(in rect: CGRect) -> Path {
        let size = min(length, rect.width / 2, rect.height / 2)
        var path = Path()
        path.move(to: CGPoint(x: rect.minX, y: rect.minY + size))
        path.addLine(to: CGPoint(x: rect.minX, y: rect.minY))
        path.addLine(to: CGPoint(x: rect.minX + size, y: rect.minY))
        path.move(to: CGPoint(x: rect.maxX - size, y: rect.minY))
        path.addLine(to: CGPoint(x: rect.maxX, y: rect.minY))
        path.addLine(to: CGPoint(x: rect.maxX, y: rect.minY + size))
        path.move(to: CGPoint(x: rect.maxX, y: rect.maxY - size))
        path.addLine(to: CGPoint(x: rect.maxX, y: rect.maxY))
        path.addLine(to: CGPoint(x: rect.maxX - size, y: rect.maxY))
        path.move(to: CGPoint(x: rect.minX + size, y: rect.maxY))
        path.addLine(to: CGPoint(x: rect.minX, y: rect.maxY))
        path.addLine(to: CGPoint(x: rect.minX, y: rect.maxY - size))
        return path
    }
}

/// Buttons as HUD keys: uppercase monospaced labels in a thin amber frame, filled while pressed; red-orange for
/// destructive ones, dimmed when disabled.
struct HUDButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        HUDButtonLabel(configuration: configuration)
    }
}

private struct HUDButtonLabel: View {
    let configuration: ButtonStyleConfiguration
    @Environment(\.isEnabled) private var isEnabled

    var body: some View {
        let tint = configuration.role == .destructive ? Theme.ember : Theme.amber
        let pressed = configuration.isPressed
        return configuration.label
            .font(Theme.mono(11, .semibold))
            .textCase(.uppercase)
            .foregroundStyle(pressed ? Theme.panel : tint)
            .padding(.horizontal, 10)
            .padding(.vertical, 5)
            .background(Rectangle().fill(tint.opacity(pressed ? 0.95 : 0.10)))
            .overlay(Rectangle().strokeBorder(tint.opacity(0.65), lineWidth: 1))
            .opacity(isEnabled ? 1 : 0.4)
            .contentShape(Rectangle())
    }
}

/// Text fields as HUD inputs: monospaced, on a dark well, in a thin amber frame.
struct HUDField: ViewModifier {
    func body(content: Content) -> some View {
        content
            .textFieldStyle(.plain)
            .font(Theme.mono(12))
            .foregroundStyle(Theme.ink)
            .padding(.horizontal, 8)
            .padding(.vertical, 6)
            .background(Rectangle().fill(Color.black.opacity(0.45)))
            .overlay(Rectangle().strokeBorder(Theme.line, lineWidth: 1))
    }
}

extension View {
    func hudField() -> some View {
        modifier(HUDField())
    }
}

/// A section's heading: an amber tick, the title in spaced capitals, and a rule to the edge.
struct SectionTitle: View {
    let text: String

    init(_ text: String) {
        self.text = text
    }

    var body: some View {
        HStack(spacing: 6) {
            Rectangle().fill(Theme.amber).frame(width: 3, height: 10)
            Text(text).font(Theme.mono(10, .semibold)).tracking(1.6).textCase(.uppercase).foregroundStyle(Theme.amber)
            Rectangle().fill(Theme.line).frame(height: 1)
        }
        .padding(.top, 4)
    }
}

/// A small uppercase label in a frame: a rule's scope, a state.
struct HUDTag: View {
    let text: String
    var tint: Color = Theme.amber

    var body: some View {
        Text(text).font(Theme.mono(9, .semibold)).tracking(1).textCase(.uppercase)
            .foregroundStyle(tint)
            .padding(.horizontal, 5)
            .padding(.vertical, 2)
            .overlay(Rectangle().strokeBorder(tint.opacity(0.5), lineWidth: 1))
    }
}

/// A panel within the panel: a dark well, a faint frame in its tint, and bright corner brackets.
struct Card<Content: View>: View {
    let tint: Color
    @ViewBuilder let content: Content

    var body: some View {
        VStack(alignment: .leading, spacing: 6) { content }
            .padding(10)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(Rectangle().fill(Theme.well.opacity(0.85)))
            .overlay(Rectangle().strokeBorder(tint.opacity(0.28), lineWidth: 1))
            .overlay(Brackets(length: 7).stroke(tint.opacity(0.9), lineWidth: 1.5))
    }
}
