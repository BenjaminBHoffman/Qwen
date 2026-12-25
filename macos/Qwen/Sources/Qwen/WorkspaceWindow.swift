// Qwen's workspace window (decision 43): the workbench's desktop, shown here rather than in a browser, beside the
// trail of what Qwen runs and writes there. The core keeps the tunnel to the desktop open and signs the page in
// (noca/desktop.py); the window shows what the core gives it. Watching is the default, so a stray click can't disturb
// Qwen's work; "Use it" lets the mouse and keyboard through. Nothing of the page is kept on disk.
import AppKit
import QwenKit
import SwiftUI
import WebKit

@MainActor
final class WorkspaceController: NSObject, NSWindowDelegate {
    private var window: NSWindow?
    private var state: WorkspaceState?

    func show(_ view: DesktopView, model: AppModel) {
        if let window = window, let state = state {
            state.view = view
            state.viewOnly = WorkspaceState.watching(view)
            state.start()
            NSApp.activate(ignoringOtherApps: true)
            window.makeKeyAndOrderFront(nil)
            return
        }
        let made = WorkspaceState(view: view, model: model)
        let shown = NSWindow(contentRect: CGRect(x: 0, y: 0, width: 1180, height: 760),
                             styleMask: [.titled, .closable, .miniaturizable, .resizable],
                             backing: .buffered, defer: false)
        shown.title = "Qwen's workspace"
        shown.contentView = NSHostingView(rootView: WorkspaceView(state: made))
        shown.contentMinSize = CGSize(width: 720, height: 460)
        shown.isReleasedWhenClosed = false
        shown.appearance = NSAppearance(named: .darkAqua)
        shown.delegate = self
        shown.center()
        shown.setFrameAutosaveName("QwenWorkspace")  // where the owner last put it
        window = shown
        state = made
        made.start()
        NSApp.activate(ignoringOtherApps: true)
        shown.makeKeyAndOrderFront(nil)
    }

    func windowWillClose(_ notification: Notification) {
        state?.stop()
    }
}

/// What the window shows: the desktop's link, watching or using it, and the trail, asked for each second while open.
@MainActor
final class WorkspaceState: ObservableObject {
    @Published var view: DesktopView
    @Published var viewOnly: Bool
    @Published var trail: WorkTrail?
    @Published var problem = ""
    @Published var reloads = 0  // counted up to load the desktop afresh
    weak var model: AppModel?
    private var polling: Task<Void, Never>?

    init(view: DesktopView, model: AppModel) {
        self.view = view
        self.viewOnly = WorkspaceState.watching(view)
        self.model = model
    }

    static func watching(_ view: DesktopView) -> Bool {
        !view.url.contains("view_only=0")
    }

    func start() {
        guard polling == nil else { return }
        polling = Task { @MainActor [weak self] in
            while !Task.isCancelled {
                guard let self = self, let model = self.model else { return }
                if let fresh = await model.loadTrail(), fresh != self.trail {
                    self.trail = fresh
                }
                try? await Task.sleep(nanoseconds: 1_000_000_000)
            }
        }
    }

    func stop() {
        polling?.cancel()
        polling = nil
    }

    /// Watching only, or with the mouse and keyboard: the core gives the matching link (and opens the tunnel again
    /// if it had closed), which the page loads afresh.
    func setViewOnly(_ watching: Bool) {
        viewOnly = watching
        Task { @MainActor in
            guard let model = model else { return }
            do {
                view = try await model.desktopView(viewOnly: watching)
                problem = ""
                reloads += 1
            } catch {
                problem = error.localizedDescription
            }
        }
    }

    /// The page without its password, for a browser: a browser would keep the whole link in its history.
    var browserLink: URL? {
        URL(string: String(view.url.split(separator: "#", maxSplits: 1).first ?? ""))
    }
}

struct WorkspaceView: View {
    @ObservedObject var state: WorkspaceState

    var body: some View {
        VStack(spacing: 0) {
            WorkspaceBar(state: state)
            HSplitView {
                DesktopWebView(url: state.view.url, reloads: state.reloads)
                    .frame(minWidth: 480, maxWidth: .infinity, maxHeight: .infinity)
                TrailPanel(trail: state.trail)
                    .frame(minWidth: 260, idealWidth: 340, maxWidth: 520, maxHeight: .infinity)
            }
        }
        .foregroundStyle(Theme.ink)
        .environment(\.colorScheme, .dark)
        .background(Theme.panel)
    }
}

struct WorkspaceBar: View {
    @ObservedObject var state: WorkspaceState

    var body: some View {
        HStack(spacing: 10) {
            Text("QWEN'S WORKSPACE").font(Theme.mono(11, .bold)).tracking(2).foregroundStyle(Theme.gold)
            Text(state.view.vm).font(Theme.mono(10)).foregroundStyle(Theme.dim)
            if let project = state.trail?.project, !project.isEmpty {
                HUDTag(text: "Building \(project)")
            }
            Spacer(minLength: 8)
            if !state.problem.isEmpty {
                Text(state.problem).font(.caption).foregroundStyle(Theme.ember).lineLimit(2)
            } else if !state.view.signedIn {
                Text("If it asks for a password, `noca vm credentials \(state.view.vm)` in Terminal shows it.")
                    .font(.caption).foregroundStyle(Theme.dim).lineLimit(2)
            }
            Picker("Mouse and keyboard", selection: Binding(get: { state.viewOnly },
                                                             set: { state.setViewOnly($0) })) {
                Text("Watch").tag(true)
                Text("Use it").tag(false)
            }
            .pickerStyle(.segmented)
            .labelsHidden()
            .fixedSize()
            .help("Watch keeps your mouse and keyboard out of the workbench, so a stray click can't disturb Qwen.")
            Button("Reload") { state.setViewOnly(state.viewOnly) }
            Button("Open in browser") {
                if let link = state.browserLink {
                    NSWorkspace.shared.open(link)
                }
            }
        }
        .controlSize(.small)
        .buttonStyle(HUDButtonStyle())
        .padding(.horizontal, 12)
        .padding(.vertical, 8)
        .background(Theme.well)
    }
}

/// The workbench's desktop: noVNC's page, from the tunnel on this Mac, in a web view that keeps nothing on disk.
struct DesktopWebView: NSViewRepresentable {
    let url: String
    let reloads: Int

    final class Coordinator {
        var loaded = ""
        var reloads = 0
    }

    func makeCoordinator() -> Coordinator {
        Coordinator()
    }

    func makeNSView(context: Context) -> WKWebView {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        let web = WKWebView(frame: .zero, configuration: configuration)
        load(web, context.coordinator)
        return web
    }

    func updateNSView(_ web: WKWebView, context: Context) {
        if context.coordinator.loaded != url {
            load(web, context.coordinator)
        } else if context.coordinator.reloads != reloads {  // the same link: the page itself again
            context.coordinator.reloads = reloads
            web.reloadFromOrigin()
        }
    }

    private func load(_ web: WKWebView, _ coordinator: Coordinator) {
        coordinator.loaded = url
        coordinator.reloads = reloads
        if let target = URL(string: url) {
            web.load(URLRequest(url: target))
        }
    }
}

/// What Qwen is doing: each command with whether it worked and the end of what it printed, each file written, each
/// checkpoint, and the project's announcements, newest at the bottom.
struct TrailPanel: View {
    let trail: WorkTrail?

    private var entries: [TrailEntry] { trail?.entries ?? [] }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            SectionTitle("What Qwen is doing")
                .padding(.horizontal, 12)
                .padding(.top, 10)
            ScrollViewReader { scroller in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 9) {
                        if entries.isEmpty {
                            Text("Nothing yet. When Qwen builds a project, each command it runs, each file it writes, "
                                 + "and each checkpoint shows here.")
                                .font(.caption).foregroundStyle(Theme.dim).fixedSize(horizontal: false, vertical: true)
                        }
                        ForEach(entries) { entry in
                            TrailRow(entry: entry)
                        }
                        Color.clear.frame(height: 1).id(TrailPanel.end)
                    }
                    .padding(12)
                }
                .onChange(of: trail?.version) { _, _ in
                    scroller.scrollTo(TrailPanel.end, anchor: .bottom)
                }
                .onAppear { scroller.scrollTo(TrailPanel.end, anchor: .bottom) }
            }
        }
        .background(Theme.panel)
    }

    static let end = "trail-end"
}

struct TrailRow: View {
    let entry: TrailEntry

    private var mark: String {
        switch entry.kind {
        case "command": return entry.ok == false ? "✗" : "$"
        case "file": return "✎"
        case "commit": return "◆"
        default: return "•"
        }
    }

    private var tint: Color {
        if entry.kind == "command" && entry.ok == false {
            return Theme.ember
        }
        return entry.kind == "commit" ? Theme.gold : Theme.amber
    }

    private var shown: String {
        guard entry.kind == "command" else { return entry.detail }
        return entry.detail.split(separator: "\n", omittingEmptySubsequences: false).suffix(6).joined(separator: "\n")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            HStack(alignment: .firstTextBaseline, spacing: 6) {
                Text(mark).font(Theme.mono(11, .bold)).foregroundStyle(tint)
                Text(entry.text)
                    .font(Theme.mono(11))
                    .foregroundStyle(Theme.ink)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
                Spacer(minLength: 4)
                Text(entry.time).font(Theme.mono(9)).foregroundStyle(Theme.dim)
            }
            if !shown.isEmpty {
                Text(shown)
                    .font(Theme.mono(9.5))
                    .foregroundStyle(Theme.dim)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.leading, 17)
            }
        }
    }
}
