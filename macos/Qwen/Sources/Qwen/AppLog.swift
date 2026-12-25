// The app's own log, ~/qwen-home/data/logs/app.log: what the audio and the stream did, a line each, so
// `qwenbot selftest` (and anyone working out why Qwen can't be heard) can read it. Written on a queue of its own;
// a log over 2 MB is started afresh.
import Foundation

final class AppLog {
    static let shared = AppLog()

    private let queue = DispatchQueue(label: "qwen.app-log")
    private let stamp = ISO8601DateFormatter()
    private var handle: FileHandle?

    /// Open the log in `home`; lines written before this are dropped.
    func start(home: URL) {
        let file = home.appendingPathComponent("data").appendingPathComponent("logs").appendingPathComponent("app.log")
        queue.async {
            let manager = FileManager.default
            try? manager.createDirectory(at: file.deletingLastPathComponent(), withIntermediateDirectories: true)
            if let size = (try? manager.attributesOfItem(atPath: file.path))?[.size] as? Int, size > 2_000_000 {
                try? manager.removeItem(at: file)
            }
            if !manager.fileExists(atPath: file.path) {
                manager.createFile(atPath: file.path, contents: nil)
            }
            self.handle = try? FileHandle(forWritingTo: file)
            _ = try? self.handle?.seekToEnd()
        }
    }

    func write(_ line: String) {
        let now = Date()
        queue.async {
            guard let handle = self.handle else { return }
            let text = "\(self.stamp.string(from: now)) \(line)\n"
            try? handle.write(contentsOf: Data(text.utf8))
        }
    }
}
