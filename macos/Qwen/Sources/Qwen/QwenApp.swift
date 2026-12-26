// Qwen.app: the living orb, floating in a corner of the screen; click it for the Home, Rules, Plugins, Devices, and
// Personas tabs. No Dock icon (LSUIElement); a menu bar item shows, hides, and quits it, and opening the app again
// (the Desktop launcher, Spotlight) brings the orb back. `Qwen --render-icon PATH` draws the app's icon (Icon.swift).
// The panel floats over other windows on every Space, can be dragged, and snaps to the nearest corner when dropped.
import AppKit
import QwenKit
import SwiftUI

@main
struct QwenApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate

    init() {
        // build.sh draws the icon with the orb's own painter this way, before the app has started anything.
        if let path = IconRenderer.requestedPath(CommandLine.arguments) {
            let drawn = MainActor.assumeIsolated { IconRenderer.render(to: path) }
            exit(drawn ? 0 : 1)
        }
    }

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
    lazy var workspace = WorkspaceController()

    func applicationDidFinishLaunching(_ notification: Notification) {
        model.onWorkspace = { [weak self] view in
            guard let self = self else { return }
            self.workspace.show(view, model: self.model)
        }
        model.start()
        panel.show()
    }

    func applicationWillTerminate(_ notification: Notification) {
        model.quit()
    }

    /// Opened again while running (the Desktop launcher, Spotlight, Finder): the orb comes back if it was hidden.
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        panel.show()
        return false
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
    private var dragStart: (mouse: NSPoint, origin: NSPoint)?
    private var screensObserver: NSObjectProtocol?

    init(model: AppModel) {
        self.model = model
        super.init()
        model.onLayoutChange = { [weak self] in self?.place(animated: true) }
        model.onMove = { [weak self] phase in self?.move(phase) }
    }

    var isVisible: Bool { panel?.isVisible ?? false }

    /// The closed orb's window: the persona's orb size (decision 59), 196 points at its usual size.
    private var compactSize: CGSize { CGSize(width: model.orbSide, height: model.orbSide) }

    func show() {
        if panel == nil {
            let made = FloatingPanel(contentRect: CGRect(origin: .zero, size: compactSize),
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
            // The controller alone sizes the window. Found live (December 2026): with SwiftUI's sizes reaching the
            // window, opening the panel at a bottom corner sometimes grew it past the screen's bottom edge, taking
            // the orb with it, as the content's size and the frame set here raced.
            host.sizingOptions = []
            made.contentView = host
            panel = made
        }
        if screensObserver == nil {  // a display added, removed, or rearranged, or the Dock moved: placed again
            let changed = NSApplication.didChangeScreenParametersNotification
            screensObserver = NotificationCenter.default.addObserver(forName: changed, object: nil,
                                                                     queue: .main) { [weak self] _ in
                Task { @MainActor in
                    self?.place(animated: false)
                }
            }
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

    /// The screen the panel is on: the one holding its center, else the one AppKit says, else the main one.
    private func display(of panel: NSWindow) -> NSScreen? {
        let center = CGPoint(x: panel.frame.midX, y: panel.frame.midY)
        return NSScreen.screens.first { $0.frame.contains(center) } ?? panel.screen ?? NSScreen.main
    }

    func place(animated: Bool) {
        guard let panel = panel, let screen = display(of: panel) else { return }
        let wanted = model.expanded ? Self.expanded : compactSize
        let frame = model.corner.frame(for: wanted, in: screen.visibleFrame)  // never past the screen's edges
        placing = true
        panel.hasShadow = model.expanded  // closed, it's the orb alone: no window, so no shadow
        panel.setFrame(frame, display: true, animate: animated)
        panel.invalidateShadow()
        placing = false
        if model.expanded {
            panel.makeKey()
        }
    }

    /// The orb held and dragged: the panel follows the pointer (in screen coordinates, so moving the window doesn't
    /// move what's measured), then settles in the nearest corner when it's let go.
    func move(_ phase: MovePhase) {
        guard let panel = panel else { return }
        switch phase {
        case .began:
            snapWork?.cancel()
            dragStart = (NSEvent.mouseLocation, panel.frame.origin)
        case .changed:
            guard let start = dragStart else { return }
            let mouse = NSEvent.mouseLocation
            placing = true
            panel.setFrameOrigin(NSPoint(x: start.origin.x + mouse.x - start.mouse.x,
                                         y: start.origin.y + mouse.y - start.mouse.y))
            placing = false
        case .ended:
            dragStart = nil
            guard let screen = display(of: panel) else { return }
            model.setCorner(Corner.nearest(to: panel.frame, in: screen.visibleFrame))  // and placed there
        }
    }

    func windowDidMove(_ notification: Notification) {
        guard !placing, let panel = panel else { return }
        snapWork?.cancel()
        let work = DispatchWorkItem { [weak self] in
            guard let self = self, let screen = self.display(of: panel) else { return }
            let corner = Corner.nearest(to: panel.frame, in: screen.visibleFrame)
            self.model.setCorner(corner)
            self.place(animated: true)
        }
        snapWork = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.35, execute: work)
    }
}
