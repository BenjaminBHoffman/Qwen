// Qwen.app: a small floating panel in a corner of the screen, with the orb on top and, when expanded, the Home,
// Plugins, Devices, and Personas tabs. No Dock icon (LSUIElement); a menu bar item shows, hides, and quits it.
// The panel floats over other windows on every Space, can be dragged, and snaps to the nearest corner when dropped.
import AppKit
import QwenKit
import SwiftUI

@main
struct QwenApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate

    var body: some Scene {
        MenuBarExtra("Qwen", systemImage: "circle.hexagongrid.circle") {
            MenuContent(model: delegate.model, panel: delegate.panel)
        }
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    lazy var model = AppModel()
    lazy var panel = CornerPanelController(model: model)

    func applicationDidFinishLaunching(_ notification: Notification) {
        model.start()
        panel.show()
    }

    func applicationWillTerminate(_ notification: Notification) {
        model.quit()
    }
}

struct MenuContent: View {
    @ObservedObject var model: AppModel
    let panel: CornerPanelController

    var body: some View {
        Text(model.statusLine)
        if !model.problem.isEmpty {
            Text(model.problem)
        }
        Divider()
        Button(panel.isVisible ? "Hide Qwen" : "Show Qwen") { panel.toggle() }
        Button("Talk") { model.talk() }
        Menu("Corner") {
            ForEach(Corner.allCases, id: \.self) { corner in
                Button(corner.rawValue.replacingOccurrences(of: "-", with: " ").capitalized) {
                    model.setCorner(corner)
                }
            }
        }
        Toggle("Start at login", isOn: Binding(get: { LoginItem.enabled },
                                               set: { model.problem = LoginItem.set($0) }))
        Divider()
        Button("Quit Qwen") { NSApplication.shared.terminate(nil) }
    }
}

/// A borderless panel that can still take typing (for the tabs' text fields).
final class FloatingPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

@MainActor
final class CornerPanelController: NSObject, NSWindowDelegate {
    static let compact = CGSize(width: 196, height: 196)
    static let expanded = CGSize(width: 390, height: 680)

    private let model: AppModel
    private var panel: FloatingPanel?
    private var snapWork: DispatchWorkItem?
    private var placing = false

    init(model: AppModel) {
        self.model = model
        super.init()
        model.onLayoutChange = { [weak self] in self?.place(animated: true) }
    }

    var isVisible: Bool { panel?.isVisible ?? false }

    func show() {
        if panel == nil {
            let made = FloatingPanel(contentRect: CGRect(origin: .zero, size: Self.compact),
                                     styleMask: [.borderless, .nonactivatingPanel, .fullSizeContentView],
                                     backing: .buffered, defer: false)
            made.isFloatingPanel = true
            made.level = .floating
            made.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
            made.isMovableByWindowBackground = true
            made.backgroundColor = .clear
            made.isOpaque = false
            made.hasShadow = true
            made.appearance = NSAppearance(named: .darkAqua)  // the HUD is dark; system controls should match
            made.hidesOnDeactivate = false
            made.delegate = self
            let host = NSHostingView(rootView: PanelView(model: model))
            host.wantsLayer = true
            made.contentView = host
            panel = made
        }
        place(animated: false)
        panel?.orderFrontRegardless()
    }

    func toggle() {
        if isVisible {
            panel?.orderOut(nil)
        } else {
            show()
        }
    }

    func place(animated: Bool) {
        guard let panel = panel, let screen = panel.screen ?? NSScreen.main else { return }
        let size = model.expanded ? Self.expanded : Self.compact
        let origin = model.corner.origin(for: size, in: screen.visibleFrame)
        placing = true
        panel.setFrame(CGRect(origin: origin, size: size), display: true, animate: animated)
        placing = false
        if model.expanded {
            panel.makeKey()
        }
    }

    func windowDidMove(_ notification: Notification) {
        guard !placing, let panel = panel else { return }
        snapWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self = self, let screen = panel.screen ?? NSScreen.main else { return }
            let corner = Corner.nearest(to: panel.frame, in: screen.visibleFrame)
            self.model.setCorner(corner)
            self.place(animated: true)
        }
        snapWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.35, execute: work)
    }
}
