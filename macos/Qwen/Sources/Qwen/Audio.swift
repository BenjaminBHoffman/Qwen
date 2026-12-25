// The app's own audio (ported from the old project): the microphone and the speakers through one AVAudioEngine with Apple's
// voice processing, so what Qwen says is taken out of what the microphone hears and the owner can talk over it.
// Verified December 22, 2026 (docs/DESIGN.md): voice processing must be turned on while the engine is stopped, and
// then on both nodes; its microphone format can have 3 to 9 channels, of which channel 0 is the processed one, and a
// converter from that format to mono gives silence, so channel 0 is copied out and converted mono to mono. Other
// audio's ducking is set to its least (macOS 14). The engine runs only while the conversation needs it: never while
// Qwen dozes or sleeps, when nothing is said.
import AVFoundation
import Foundation
import QwenKit

/// Sends the microphone's audio to the stream from the audio queue, dropping it rather than queuing without limit
/// when the core falls behind (a lesson from the owner's Mac, docs/NEW_CHAT.md).
final class AudioSink {
    private let lock = NSLock()
    private var socket: URLSessionWebSocketTask?
    private var inFlight = 0
    private let most = 25

    func attach(_ socket: URLSessionWebSocketTask?) {
        lock.lock()
        self.socket = socket
        inFlight = 0
        lock.unlock()
    }

    func send(_ data: Data) {
        lock.lock()
        guard let socket = socket, inFlight < most else {
            lock.unlock()
            return
        }
        inFlight += 1
        lock.unlock()
        socket.send(.data(data)) { [weak self] _ in
            guard let self = self else { return }
            self.lock.lock()
            self.inFlight = max(0, self.inFlight - 1)
            self.lock.unlock()
        }
    }
}

/// The microphone and the speakers. Methods are called on the main thread; audio arrives on its own queue.
/// The speakers are ready from launch, so Qwen speaks whether or not the microphone is allowed; the microphone, and
/// with it voice processing (echo cancellation), joins once it is (`configure(microphone:)`).
final class AudioIO {
    let sink = AudioSink()
    private let engine = AVAudioEngine()
    private let player = AVAudioPlayerNode()
    private let playFormat = AVAudioFormat(standardFormatWithSampleRate: 24_000, channels: 1)!
    private let queue = DispatchQueue(label: "qwen.audio")
    private let speech = AVSpeechSynthesizer()
    private var micResampler: MonoResampler?
    private var players: [Double: MonoResampler] = [:]
    private var capturing = false
    private var outputReady = false
    private var microphone = false
    private var tapped = false
    private var builtAt = Date.distantPast
    private var pending: Set<Int> = []
    private var generation = 0
    private var idleSince: Date?
    private var observer: NSObjectProtocol?
    private(set) var echoCancelled = false
    /// Whether to use voice processing (echo cancellation) with the microphone: on, unless the owner turned it off
    /// (`defaults write local.qwen.agent echoCancellation -bool NO`, then reopen Qwen).
    var echoWanted = true
    /// Whether voice processing's gain control lifts a quiet or distant voice: on, unless the owner turned it off
    /// (`defaults write local.qwen.agent micBoost -bool NO`, then reopen Qwen).
    var micBoost = true
    private(set) var hello = (rate: 16_000, format: "s16le", channels: 1)
    private(set) var problem = ""
    var onPlayed: (@MainActor (Int) -> Void)?
    var onChanged: (@MainActor () -> Void)?
    /// The loudness of what the microphone hears (`output` false) or of what plays (`output` true), 0...1, about
    /// twenty times a second each: the orb ripples with your voice and swells with Qwen's. The audio threads never
    /// read the main thread's state; the handler, on the main thread, decides which level to show.
    var onLevel: (@MainActor (Double, Bool) -> Void)?
    private let levelLock = NSLock()
    private var lastLevel: [Bool: Date] = [:]

    var playing: Bool { !pending.isEmpty }
    var running: Bool { engine.isRunning }

    /// The speakers, and the microphone too when it's allowed. Called at launch, and again once the microphone is
    /// allowed; anything already set up as asked is left alone.
    func configure(microphone allowed: Bool) {
        if outputReady && (microphone || !allowed) {
            return
        }
        build(microphone: allowed, voiceProcessing: allowed && echoWanted)
        if observer == nil {
            observer = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange,
                                                              object: engine, queue: .main) { [weak self] _ in
                Task { @MainActor in
                    self?.devicesChanged()
                }
            }
        }
        if playing {
            startEngine()
        }
    }

    /// Whether to send what the microphone hears (the conversation takes turns now, and the owner hasn't muted it).
    /// The engine runs while that's so or something plays, and stops three seconds after neither is.
    func set(capture: Bool) {
        guard outputReady else { return }
        let listening = capture && microphone
        queue.async { [weak self] in
            self?.capturing = listening
        }
        if listening || playing {
            idleSince = nil
            startEngine()
        } else if engine.isRunning {
            if let since = idleSince, Date().timeIntervalSince(since) > 3 {
                engine.stop()
                idleSince = nil
            } else if idleSince == nil {
                idleSince = Date()
            }
        }
    }

    /// Play one sentence: Qwen's voice as WAV, or, without it, the Mac's own voice, through the same engine so its
    /// echo is taken out too. `onPlayed` hears its number once it has played.
    func play(_ sentence: Sentence) {
        if !outputReady {
            configure(microphone: false)
        }
        startEngine()
        if let wav = sentence.wav, let clip = WAV.read(wav), let buffer = buffer(clip.samples, rate: clip.rate) {
            let length = String(format: "%.1f s at %.0f Hz", clip.seconds, clip.rate)
            AppLog.shared.write("audio: playing sentence \(sentence.id) (Qwen's voice, \(length))")
            schedule(buffer, id: sentence.id)
        } else {
            let why = sentence.wav == nil ? "no audio came with it" : "its audio couldn't be read"
            AppLog.shared.write("audio: sentence \(sentence.id) in the Mac's voice (\(why))")
            speakWithTheMacsVoice(sentence)
        }
    }

    /// Stop at once: the owner talked over Qwen, or pressed Stop. Nothing scheduled plays.
    func stopPlayback() {
        generation += 1
        player.stop()
        speech.stopSpeaking(at: .immediate)
        let stopped = pending
        pending = []
        if !stopped.isEmpty {
            AppLog.shared.write("audio: stopped (\(stopped.count) sentence(s) cut short)")
        }
        for id in stopped {
            reportPlayed(id)
        }
    }

    // Inside ---------------------------------------------------------------------------------------------------
    /// Build the graph in the order verified on the owner's Mac (December 22, 2026): voice processing first, set
    /// only while the engine is stopped; then the player and the output's tap; then the microphone's tap.
    private func build(microphone allowed: Bool, voiceProcessing: Bool) {
        if engine.isRunning {
            engine.stop()
        }
        if outputReady {
            engine.mainMixerNode.removeTap(onBus: 0)
            engine.disconnectNodeOutput(player)
            engine.detach(player)
            outputReady = false
        }
        if tapped {
            engine.inputNode.removeTap(onBus: 0)
            tapped = false
        }
        microphone = allowed
        echoCancelled = false
        if allowed {
            let input = engine.inputNode
            do {
                try input.setVoiceProcessingEnabled(voiceProcessing)
                if voiceProcessing {
                    echoCancelled = true
                    input.isVoiceProcessingAGCEnabled = micBoost  // lifts a quiet or distant voice
                    input.voiceProcessingOtherAudioDuckingConfiguration =
                        AVAudioVoiceProcessingOtherAudioDuckingConfiguration(enableAdvancedDucking: false,
                                                                            duckingLevel: .min)
                }
            } catch {
                problem = "Echo cancellation isn't available with these speakers and microphone, so Qwen may hear "
                    + "itself; headphones help."
                AppLog.shared.write("audio: no echo cancellation (\(error.localizedDescription))")
            }
        }
        engine.attach(player)
        engine.connect(player, to: engine.mainMixerNode, format: playFormat)
        engine.mainMixerNode.installTap(onBus: 0, bufferSize: 1024, format: nil) { [weak self] buffer, _ in
            self?.report(level: rms(firstChannel(buffer)), output: true)
        }
        outputReady = true
        if allowed {
            tapped = tap()
        }
        engine.prepare()
        builtAt = Date()
        let output = engine.outputNode.outputFormat(forBus: 0)
        let rate = Int(output.sampleRate)
        AppLog.shared.write("audio: speakers ready (\(rate) Hz, \(output.channelCount) channel(s)); microphone "
                            + (allowed ? "on" : "off") + ", echo cancellation " + (echoCancelled ? "on" : "off"))
    }

    /// The microphone's tap; false when the Mac has no microphone Qwen can use.
    private func tap() -> Bool {
        let input = engine.inputNode
        let rate = input.outputFormat(forBus: 0).sampleRate
        queue.sync {
            micResampler = rate > 0 ? MonoResampler(from: rate, to: 16_000, int16: true) : nil
        }
        if micResampler != nil {
            hello = (16_000, "s16le", 1)
        } else if rate > 0 {
            hello = (Int(rate), "f32le", 1)
        }
        guard rate > 0 else {
            problem = "The Mac has no microphone Qwen can use; check System Settings > Sound > Input."
            AppLog.shared.write("audio: no microphone input")
            return false
        }
        input.installTap(onBus: 0, bufferSize: 2048, format: nil) { [weak self] buffer, _ in
            let samples = firstChannel(buffer)
            self?.queue.async {
                self?.captured(samples)
            }
        }
        return true
    }

    private func captured(_ samples: [Float]) {
        guard capturing, !samples.isEmpty else { return }
        report(level: rms(samples), output: false)
        if let resampler = micResampler {
            let data = resampler.data(samples)
            if !data.isEmpty {
                sink.send(data)
            }
        } else {
            sink.send(samples.withUnsafeBufferPointer { Data(buffer: $0) })
        }
    }

    private func startEngine() {
        guard outputReady, !engine.isRunning else { return }
        do {
            try engine.start()
            AppLog.shared.write("audio: started")
        } catch {
            AppLog.shared.write("audio: couldn't start (\(error.localizedDescription))")
            if echoCancelled {
                // Voice processing can refuse some speakers: speak without it rather than not at all.
                build(microphone: microphone, voiceProcessing: false)
                do {
                    try engine.start()
                    AppLog.shared.write("audio: started without echo cancellation")
                    problem = "Echo cancellation didn't start with these speakers, so Qwen may hear itself; "
                        + "headphones help."
                    notify()
                    return
                } catch {
                    AppLog.shared.write("audio: couldn't start without echo cancellation either "
                                        + "(\(error.localizedDescription))")
                }
            }
            problem = "The speakers couldn't start (\(error.localizedDescription))."
            notify()
        }
    }

    private func devicesChanged() {
        // A device came or went: the engine stopped, and the formats may be new. Tap the microphone again and
        // reconnect the player; the stream reconnects with a new hello when the format changed (`onChanged`).
        // Changes in the second after a build are the build's own, and are left alone.
        guard Date().timeIntervalSince(builtAt) > 1 else { return }
        AppLog.shared.write("audio: the devices changed")
        if tapped {
            engine.inputNode.removeTap(onBus: 0)
            tapped = tap()
        }
        engine.connect(player, to: engine.mainMixerNode, format: playFormat)
        if playing {
            startEngine()
        }
        notify()
    }

    private func buffer(_ samples: [Float], rate: Double) -> AVAudioPCMBuffer? {
        var values = samples
        if rate != playFormat.sampleRate {
            if players[rate] == nil {
                players[rate] = MonoResampler(from: rate, to: playFormat.sampleRate, int16: false)
            }
            guard let resampler = players[rate] else { return nil }
            values = resampler.floats(values, flush: true)
        }
        guard !values.isEmpty,
              let buffer = AVAudioPCMBuffer(pcmFormat: playFormat, frameCapacity: AVAudioFrameCount(values.count)),
              let channel = buffer.floatChannelData else { return nil }
        buffer.frameLength = AVAudioFrameCount(values.count)
        values.withUnsafeBufferPointer { source in
            if let base = source.baseAddress {
                channel[0].update(from: base, count: values.count)
            }
        }
        return buffer
    }

    private func schedule(_ buffer: AVAudioPCMBuffer, id: Int) {
        guard engine.isRunning else {
            AppLog.shared.write("audio: sentence \(id) not played: the speakers aren't running")
            reportPlayed(id)
            return
        }
        let current = generation
        pending.insert(id)
        player.scheduleBuffer(buffer, completionCallbackType: .dataPlayedBack) { [weak self] _ in
            Task { @MainActor in
                self?.finish(id, current)
            }
        }
        if !player.isPlaying {
            player.play()
        }
    }

    private func speakWithTheMacsVoice(_ sentence: Sentence) {
        let current = generation
        pending.insert(sentence.id)
        var collected: [Float] = []
        var rate: Double = 0
        speech.write(AVSpeechUtterance(string: sentence.text)) { [weak self] buffer in
            guard let pcm = buffer as? AVAudioPCMBuffer else { return }
            if pcm.frameLength > 0 {
                collected += firstChannel(pcm)
                rate = pcm.format.sampleRate
                return
            }
            let samples = collected
            let sampleRate = rate
            Task { @MainActor in
                guard let self = self, self.generation == current else { return }
                self.pending.remove(sentence.id)
                if sampleRate > 0, let buffer = self.buffer(samples, rate: sampleRate) {
                    self.schedule(buffer, id: sentence.id)
                } else {
                    AppLog.shared.write("audio: sentence \(sentence.id) not played: the Mac's voice made no sound")
                    self.reportPlayed(sentence.id)
                }
            }
        }
        // If the Mac's voice never finishes (no voice installed), the core still hears that it's over.
        DispatchQueue.main.asyncAfter(deadline: .now() + 30) { [weak self] in
            Task { @MainActor in
                self?.giveUp(sentence.id, current)
            }
        }
    }

    private func finish(_ id: Int, _ forGeneration: Int) {
        guard forGeneration == generation, pending.contains(id) else { return }
        pending.remove(id)
        AppLog.shared.write("audio: played sentence \(id)")
        reportPlayed(id)
    }

    private func giveUp(_ id: Int, _ forGeneration: Int) {
        guard forGeneration == generation, pending.contains(id) else { return }
        pending.remove(id)
        AppLog.shared.write("audio: sentence \(id) not played: the Mac's voice didn't finish within 30 seconds")
        reportPlayed(id)
    }

    private func reportPlayed(_ id: Int) {
        let handler = onPlayed
        Task { @MainActor in
            handler?(id)
        }
    }

    private func report(level: Float, output: Bool) {
        let now = Date()
        levelLock.lock()
        let due = now.timeIntervalSince(lastLevel[output] ?? .distantPast) > 0.05
        if due { lastLevel[output] = now }
        levelLock.unlock()
        guard due else { return }
        let scaled = min(1.0, Double(level) * 8.0)
        let handler = onLevel
        Task { @MainActor in
            handler?(scaled, output)
        }
    }

    private func notify() {
        let handler = onChanged
        Task { @MainActor in
            handler?()
        }
    }
}

/// The audio stream to the core (voice/stream.py): connects with the audio's own hello, plays each sentence as it
/// comes, says when each has played, and passes everything else to the app's model.
@MainActor
final class StreamSession {
    let audio: AudioIO
    private let session = URLSession(configuration: .ephemeral)
    private var socket: URLSessionWebSocketTask?
    private var assembler = SentenceAssembler()
    private(set) var connected = false
    private(set) var connecting = false
    private var helloSent = (rate: 0, format: "", channels: 0)
    var onEvent: ((StreamEvent) -> Void)?
    var onClosed: (() -> Void)?

    init(audio: AudioIO) {
        self.audio = audio
    }

    func connect(to address: ServerAddress) {
        guard socket == nil, let url = URL(string: "ws://127.0.0.1:\(address.port)/api/stream") else { return }
        var request = URLRequest(url: url, timeoutInterval: 10)
        request.setValue(address.token, forHTTPHeaderField: "X-Qwen-Token")
        let task = session.webSocketTask(with: request)
        task.maximumMessageSize = 8 * 1024 * 1024
        socket = task
        connecting = true
        task.resume()
        let hello = audio.hello
        AppLog.shared.write("stream: connecting (\(hello.rate) Hz \(hello.format))")
        helloSent = hello
        task.send(.string(StreamMessages.hello(rate: hello.rate, format: hello.format, channels: hello.channels))) {
            _ in
        }
        receive(on: task)
    }

    /// Whether the microphone's format changed since the hello, so the stream must start again to say so.
    var helloIsStale: Bool {
        let now = audio.hello
        return connected && (now.rate != helloSent.rate || now.format != helloSent.format)
    }

    func disconnect() {
        audio.sink.attach(nil)
        socket?.cancel(with: .goingAway, reason: nil)
        socket = nil
        connected = false
        connecting = false
        assembler = SentenceAssembler()
    }

    func type(_ text: String) { send(StreamMessages.text(text)) }

    func stop() {
        audio.stopPlayback()
        send(StreamMessages.stop)
    }

    func ack(_ id: Int) { send(StreamMessages.ack(id)) }

    func played(_ id: Int) { send(StreamMessages.played(id)) }

    private func send(_ text: String) {
        socket?.send(.string(text)) { _ in }
    }

    private func receive(on task: URLSessionWebSocketTask) {
        task.receive { [weak self] result in
            Task { @MainActor in
                guard let self = self, self.socket === task else { return }
                switch result {
                case .failure(let error):
                    AppLog.shared.write("stream: closed (\(error.localizedDescription))")
                    self.disconnect()
                    self.onClosed?()
                case .success(let message):
                    self.take(message)
                    self.receive(on: task)
                }
            }
        }
    }

    private func take(_ message: URLSessionWebSocketTask.Message) {
        switch message {
        case .string(let text):
            let event = StreamMessages.decode(text)
            if case .ready = event {
                connected = true
                connecting = false
                audio.sink.attach(socket)
                AppLog.shared.write("stream: connected")
            }
            if case .stop = event {
                audio.stopPlayback()
            }
            if let sentence = assembler.take(event) {
                audio.play(sentence)
            }
            onEvent?(event)
        case .data(let data):
            if let sentence = assembler.take(audio: data) {
                audio.play(sentence)
            }
        @unknown default:
            break
        }
    }
}
