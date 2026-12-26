// Qwen's voice as one continuous stream (decision 56). Each sentence used to be a clip of its own on a player node:
// a device change stopped the engine and lost the clip that was playing, and a hold or a stop cut the sound off
// mid-wave, which clicks. Now sentences join one queue that the speakers pull from at their own pace (an
// AVAudioSourceNode in the app). The queue outlives the engine, so after a device change the sentence goes on where
// it was; a hold and a resume fade over a few milliseconds; and each sentence's ends are faded as it's added, so
// back-to-back sentences never click. Nothing here touches a device, so the tests run it as it is.
import Foundation

public final class PlaybackQueue {
    public let rate: Double
    private let fade: Int
    private let lock = NSLock()
    private var items: [(id: Int, samples: [Float])] = []
    private var head = 0  // the sentence playing
    private var offset = 0  // how much of it has played
    private var finished: [Int] = []  // played to the end, for the main thread to report (`drain`)
    private var paused = false
    private var ramp = 0  // samples left in the fade after a hold (down) or a resume (up)

    public init(rate: Double, fadeSeconds: Double = 0.004) {
        self.rate = rate
        fade = max(1, Int(rate * fadeSeconds))
        finished.reserveCapacity(256)
    }

    /// Add a sentence after what's queued; its first and last few milliseconds are faded in and out.
    public func append(id: Int, samples: [Float]) {
        guard !samples.isEmpty else { return }
        var faded = samples
        let edge = min(fade, faded.count / 2)
        var index = 0
        while index < edge {
            let gain = Float(index) / Float(edge)
            faded[index] *= gain
            faded[faded.count - 1 - index] *= gain
            index += 1
        }
        lock.lock()
        items.append((id: id, samples: faded))
        lock.unlock()
    }

    /// Fill `count` samples for the speakers, on the audio thread: what's queued, then silence; true when any of
    /// it was sound. It allocates nothing: a finished sentence is only noted here, and `drain` lets it go.
    @discardableResult
    public func render(into out: UnsafeMutablePointer<Float>, count: Int) -> Bool {
        lock.lock()
        defer { lock.unlock() }
        var written = 0
        while written < count && head < items.count && !(paused && ramp == 0) {
            let samples = items[head].samples
            if offset >= samples.count {
                if finished.count < finished.capacity {
                    finished.append(items[head].id)
                }
                head += 1
                offset = 0
                continue
            }
            let take = min(samples.count - offset, count - written)
            var step = 0
            samples.withUnsafeBufferPointer { source in
                while step < take && !(paused && ramp == 0) {
                    var value = source[offset + step]
                    if ramp > 0 {
                        let level = Float(ramp) / Float(fade)
                        value *= paused ? level : 1 - level
                        ramp -= 1
                    }
                    out[written + step] = value
                    step += 1
                }
            }
            offset += step
            written += step
        }
        let sound = written > 0
        while written < count {
            out[written] = 0
            written += 1
        }
        return sound
    }

    /// The sentences played to the end since the last call, in order; they're let go here, off the audio thread.
    public func drain() -> [Int] {
        var gone: [(id: Int, samples: [Float])] = []
        lock.lock()
        let done = finished
        finished.removeAll(keepingCapacity: true)
        if head > 0 {
            gone = Array(items[..<head])
            items.removeFirst(head)
            head = 0
        }
        lock.unlock()
        gone.removeAll()  // their audio is freed here, off the lock, so the speakers never wait on it
        return done
    }

    /// Hold what plays, fading out over a few milliseconds; `resume` fades it back in where it was.
    public func pause() {
        lock.lock()
        if !paused {
            paused = true
            ramp = fade
        }
        lock.unlock()
    }

    public func resume() {
        lock.lock()
        if paused {
            paused = false
            ramp = fade
        }
        lock.unlock()
    }

    /// Drop everything (a stop); the sentences that hadn't finished, in order.
    @discardableResult
    public func clear() -> [Int] {
        lock.lock()
        let cut = items[head...].map { $0.id }
        var gone = items  // freed below, off the lock
        items = []
        head = 0
        offset = 0
        paused = false
        ramp = 0
        lock.unlock()
        gone.removeAll()
        return cut
    }

    /// The sentences still to play, the one playing first.
    public var pending: [Int] {
        lock.lock()
        defer { lock.unlock() }
        return items[head...].map { $0.id }
    }

    public var isPaused: Bool {
        lock.lock()
        defer { lock.unlock() }
        return paused
    }
}
