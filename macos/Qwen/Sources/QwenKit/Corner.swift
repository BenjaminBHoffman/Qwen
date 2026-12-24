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
