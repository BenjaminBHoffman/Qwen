// Where the panel sits: one of the screen's four corners, inside the visible frame (clear of the menu bar and the
// Dock), and the nearest corner to wherever the owner drops it after dragging.
import CoreGraphics

public enum Corner: String, CaseIterable, Equatable {
    case topLeft = "top-left"
    case topRight = "top-right"
    case bottomLeft = "bottom-left"
    case bottomRight = "bottom-right"

    /// The window origin (bottom-left, in screen coordinates) for a panel of `size` in this corner.
    public func origin(for size: CGSize, in visible: CGRect, margin: CGFloat = 16) -> CGPoint {
        let left = visible.minX + margin
        let right = visible.maxX - margin - size.width
        let bottom = visible.minY + margin
        let top = visible.maxY - margin - size.height
        switch self {
        case .topLeft: return CGPoint(x: left, y: top)
        case .topRight: return CGPoint(x: right, y: top)
        case .bottomLeft: return CGPoint(x: left, y: bottom)
        case .bottomRight: return CGPoint(x: right, y: bottom)
        }
    }

    /// The panel's frame in this corner: ``wanted``, made smaller where the screen leaves less room, and kept wholly
    /// inside the visible frame, so no part of it (the orb, at a bottom corner) can be off the screen.
    public func frame(for wanted: CGSize, in visible: CGRect, margin: CGFloat = 16) -> CGRect {
        let size = CGSize(width: max(1, min(wanted.width, visible.width - 2 * margin)),
                          height: max(1, min(wanted.height, visible.height - 2 * margin)))
        let origin = self.origin(for: size, in: visible, margin: margin)
        let x = min(max(origin.x, visible.minX), visible.maxX - size.width)
        let y = min(max(origin.y, visible.minY), visible.maxY - size.height)
        return CGRect(x: x, y: y, width: size.width, height: size.height)
    }

    /// The corner whose quarter of the screen holds the frame's center.
    public static func nearest(to frame: CGRect, in visible: CGRect) -> Corner {
        let right = frame.midX >= visible.midX
        let top = frame.midY >= visible.midY
        switch (top, right) {
        case (true, false): return .topLeft
        case (true, true): return .topRight
        case (false, false): return .bottomLeft
        case (false, true): return .bottomRight
        }
    }
}
