// Qwen.app (Q-APP1, Q-APP2): a menu bar item, and a window opened from it. No Dock icon (LSUIElement in
// Info.plist). The window is an AppKit window made on demand, so nothing opens by itself at login; a menu bar app
// isn't frontmost on its own, and verified December 22, 2026, only activate(ignoringOtherApps:) reliably brings
// its window forward on macOS 14 (the newer activate() leaves it behind other apps), so that's what's used.
import AppKit
import QwenKit
import SwiftUI

@main
struct QwenApp: App {
    @NSApplicationDelegateAdaptor(AppDelegate.self) private var delegate

    var body: some Scene {
        MenuBarExtra {
            MenuContent(model: delegate.model)
        } label: {
            MenuLabel(model: delegate.model)
        }
    }
}

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate {
    lazy var model = AppModel()

    func applicationDidFinishLaunching(_ notification: Notification) {
        model.start()
    }

    func applicationWillTerminate(_ notification: Notification) {
        model.quit()
    }
}

@MainActor
final class MainWindow {
    private var window: NSWindow?

    var isVisible: Bool { window?.isVisible ?? false }

    func show(model: AppModel) {
        if window == nil {
            let made = NSWindow(contentViewController: NSHostingController(rootView: MainView(model: model)))
            made.title = "Qwen"
            made.styleMask = [.titled, .closable, .miniaturizable, .resizable]
            made.setContentSize(NSSize(width: 780, height: 580))
            made.isReleasedWhenClosed = false
            made.center()
            window = made
        }
        NSApp.activate(ignoringOtherApps: true)
        window?.makeKeyAndOrderFront(nil)
    }
}

/// The menu bar item's look (Q-APP2): the state's symbol, and the working count beside it.
struct MenuLabel: View {
    @ObservedObject var model: AppModel

    var body: some View {
        let look = model.look
        if let count = look.count {
            Label("\(count)", systemImage: look.symbol)
                .labelStyle(.titleAndIcon)
        } else {
            Image(systemName: look.symbol)
        }
    }
}

/// The menu (Q-APP2): Wake, Doze, Sleep, Talk, the current task, and Open Qwen.
struct MenuContent: View {
    @ObservedObject var model: AppModel

    var body: some View {
        Text(model.look.label)
        if !model.currentTask.isEmpty {
            Text("Working on: \(model.currentTask)")
        }
        if !model.problem.isEmpty {
            Text(model.problem)
        }
        Divider()
        Button("Talk") { model.lifecycle("wake", listen: true) }
        Button("Wake") { model.lifecycle("wake") }
        Button("Doze") { model.lifecycle("doze") }
        Button("Sleep") { model.lifecycle("sleep") }
        if let approvals = model.summary?.approvals, approvals > 0 {
            Divider()
            Button(approvals == 1 ? "One thing needs your approval..." : "\(approvals) things need your approval...") {
                model.openWindow(.tasks)
            }
        }
        Divider()
        Button("Open Qwen") { model.openWindow() }
        Button("Quit Qwen") { NSApplication.shared.terminate(nil) }
    }
}
