// Local Network permission (macOS 15 and later; decision 43). Qwen's workbench is a virtual machine on this Mac's local
// network, and macOS lets a program an app starts connect there only once the owner has allowed the app under System
// Settings > Privacy & Security > Local Network. Refused, the program's connection fails with "no route to host", and
// macOS doesn't always ask: it asks when the app itself connects through the Network framework. Found live (December
// 2026): the tunnel to the workbench's desktop, started by the core the app runs, failed that way. So before the
// workspace window opens, the app connects to the workbench itself, here. The first time, macOS asks; once allowed,
// what the core starts gets through too. (After a new build, an ad hoc signed app may be asked again.)
import Foundation
import Network

enum LocalNetwork {
    enum Answer: Equatable {
        case allowed
        case denied
        case unreachable(String)
    }

    static let advice = "macOS is keeping Qwen off the local network, where its workbench is. Allow Qwen in System "
        + "Settings > Privacy & Security > Local Network, then click View workspace again."

    /// Connect to ``host`` (the workbench's address) on ``port``, waiting up to ``timeout`` for the owner to answer
    /// macOS's question if it asks.
    static func ask(host: String, port: UInt16 = 22, timeout: TimeInterval = 90) async -> Answer {
        guard let endpoint = NWEndpoint.Port(rawValue: port) else { return .unreachable("no such port") }
        let connection = NWConnection(host: NWEndpoint.Host(host), port: endpoint, using: .tcp)
        let queue = DispatchQueue(label: "qwen.local-network")
        let answer = await withCheckedContinuation { (continuation: CheckedContinuation<Answer, Never>) in
            let once = Once(continuation)
            connection.stateUpdateHandler = { state in
                switch state {
                case .ready:
                    once.finish(.allowed)
                case .waiting(let error):
                    if policyDenied(error) {
                        once.finish(.denied)
                    } else if unreachable(error) {  // refused without a question, or the network not up yet
                        queue.asyncAfter(deadline: .now() + 10) {
                            if case .waiting = connection.state {
                                once.finish(.denied)
                            }
                        }
                    }
                case .failed(let error):
                    once.finish(policyDenied(error) || unreachable(error) ? .denied
                                : .unreachable(error.localizedDescription))
                default:
                    break
                }
            }
            connection.start(queue: queue)
            queue.asyncAfter(deadline: .now() + timeout) {
                once.finish(.unreachable("macOS gave no answer"))
            }
        }
        connection.stateUpdateHandler = nil
        connection.cancel()
        return answer
    }

    /// The Network framework's own word for a refusal: DNS-SD's policy-denied error.
    private static func policyDenied(_ error: NWError) -> Bool {
        if case .dns(let code) = error {
            return code == -65570  // kDNSServiceErr_PolicyDenied
        }
        return false
    }

    /// A host that can't be reached: what a refusal looks like to sockets, the workbench being up.
    private static func unreachable(_ error: NWError) -> Bool {
        if case .posix(let code) = error {
            return code == .EHOSTUNREACH
        }
        return false
    }
}

/// Resumes the continuation once, whichever comes first: an answer, or the time running out. Safe across threads (its
/// lock guards it), hence @unchecked Sendable, which the closures that capture it need.
private final class Once: @unchecked Sendable {
    private let lock = NSLock()
    private var resumed = false
    private let continuation: CheckedContinuation<LocalNetwork.Answer, Never>

    init(_ continuation: CheckedContinuation<LocalNetwork.Answer, Never>) {
        self.continuation = continuation
    }

    func finish(_ answer: LocalNetwork.Answer) {
        lock.lock()
        defer { lock.unlock() }
        guard !resumed else { return }
        resumed = true
        continuation.resume(returning: answer)
    }
}
