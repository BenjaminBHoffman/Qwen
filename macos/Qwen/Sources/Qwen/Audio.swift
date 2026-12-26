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
    private var engine = AVAudioEngine()  // made again when echo cancellation can't be turned on in it (decision 62)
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
    /// Qwen's voice as one continuous stream (decision 56): on, unless the owner turned it off (`defaults write
    /// local.qwen.agent continuousPlayback -bool NO`, then reopen Qwen), which goes back to a clip per sentence.
    private let continuous = UserDefaults.standard.object(forKey: "continuousPlayback") as? Bool ?? true
    private let playback = PlaybackQueue(rate: 24_000)
    private var source: AVAudioSourceNode?
    private var drainTimer: Timer?
    private var clips: [Int: AVAudioPCMBuffer] = [:]  // a clip per sentence: kept to play again after a device change
    private var paused = false
    private var pauseToken = 0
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
    /// Echo cancellation is on for the microphone: the core needn't guard against Qwen hearing itself.
    var echoCancellationOn: Bool { microphone && echoCancelled }
    var running: Bool { engine.isRunning }

    /// The speakers, and the microphone too when it's allowed. Called at launch, and again once the microphone is
    /// allowed; anything already set up as asked is left alone.
    func configure(microphone allowed: Bool) {
        if outputReady && (microphone || !allowed) {
            return
        }
        build(microphone: allowed, voiceProcessing: allowed && echoWanted)
        if observer == nil {
            watchEngine()
        }
        // Found in the owner's log: the stream connects a moment before the microphone is allowed, so its hello
        // said "echo cancellation off" and stayed that way. Saying it changed lets the app greet the core again.
        notify()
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
        if let wav = sentence.wav, let clip = WAV.read(wav) {
            let length = String(format: "%.1f s at %.0f Hz", clip.seconds, clip.rate)
            let what = sentence.cue ? "a listening sound" : "sentence \(sentence.id)"
            if continuous, let samples = resampled(clip.samples, rate: clip.rate) {
                AppLog.shared.write("audio: playing \(what) (Qwen's voice, \(length))")
                enqueue(samples, id: sentence.id)
                return
            }
            if !continuous, let buffer = buffer(clip.samples, rate: clip.rate) {
                AppLog.shared.write("audio: playing \(what) (Qwen's voice, \(length))")
                schedule(buffer, id: sentence.id)
                return
            }
        }
        let why = sentence.wav == nil ? "no audio came with it" : "its audio couldn't be read"
        AppLog.shared.write("audio: sentence \(sentence.id) in the Mac's voice (\(why))")
        speakWithTheMacsVoice(sentence)
    }

    /// Stop at once: the owner talked over Qwen, or pressed Stop. Nothing scheduled plays.
    func stopPlayback() {
        generation += 1
        paused = false
        if continuous {
            playback.clear()
        } else {
            player.stop()
        }
        clips = [:]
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

    /// Hold Qwen's voice where it is: the owner started talking over it, and the core decides from their words
    /// whether it goes on (`resumePlayback`) or stops (`stopPlayback`), as a person stops mid-word to listen
    /// (decision 45). Sentences that arrive meanwhile wait behind it. If the core never says, it goes on after 15 s.
    func pausePlayback() {
        guard playing, !paused else { return }
        paused = true
        if continuous {
            playback.pause()
        } else {
            player.pause()
        }
        pauseToken += 1
        let token = pauseToken
        let current = generation
        AppLog.shared.write("audio: held (the owner is talking over Qwen)")
        DispatchQueue.main.asyncAfter(deadline: .now() + 15) { [weak self] in
            Task { @MainActor in
                guard let self = self, self.paused, self.pauseToken == token, self.generation == current else { return }
                AppLog.shared.write("audio: going on by itself (the core didn't decide within 15 s)")
                self.resumePlayback()
            }
        }
    }

    /// Go on with what was held.
    func resumePlayback() {
        guard paused else { return }
        paused = false
        if continuous {
            playback.resume()
        } else if !pending.isEmpty {
            player.play()
        }
        AppLog.shared.write("audio: going on")
    }

    // Inside ---------------------------------------------------------------------------------------------------
    /// Build the graph in the order verified on the owner's Mac (December 22, 2026): voice processing first, set
    /// only while the engine is stopped; then the player and the output's tap; then the microphone's tap.
    private func build(microphone allowed: Bool, voiceProcessing: Bool) {
        // Stopped even when it isn't running: stop() also lets go of what prepare() set up, and voice processing
        // can't be changed while it's set up. Found in the owner's log (decision 62): echo cancellation never
        // turned on, failing with -10849 (already initialized), because the engine was prepared for the speakers
        // before the microphone was allowed; so Qwen heard itself.
        engine.stop()
        if outputReady {
            engine.mainMixerNode.removeTap(onBus: 0)
            if let node = source {
                engine.disconnectNodeOutput(node)
                engine.detach(node)
            } else {
                engine.disconnectNodeOutput(player)
                engine.detach(player)
            }
            outputReady = false
        }
        if tapped {
            engine.inputNode.removeTap(onBus: 0)
            tapped = false
        }
        microphone = allowed
        echoCancelled = false
        if allowed {
            var renewed = false
            while true {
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
                    break
                } catch {
                    if voiceProcessing && !renewed && (error as NSError).code == -10849 {
                        // Still set up from before: a new engine, where voice processing comes first.
                        AppLog.shared.write("audio: echo cancellation needs a new engine (-10849); making one")
                        renewed = true
                        renewEngine()
                        continue
                    }
                    problem = "Echo cancellation isn't available with these speakers and microphone, so Qwen may "
                        + "hear itself; headphones help."
                    AppLog.shared.write("audio: no echo cancellation (\(error.localizedDescription))")
                    break
                }
            }
        }
        if continuous {
            let node = source ?? makeSource()
            source = node
            engine.attach(node)
            engine.connect(node, to: engine.mainMixerNode, format: playFormat)
        } else {
            engine.attach(player)
            engine.connect(player, to: engine.mainMixerNode, format: playFormat)
        }
        if echoCancelled {
            // With voice processing the speakers' format can read 0 Hz until the engine starts, and the mixer's
            // own connection to them then fails to start (-10875, in the owner's log): connect it in a format
            // that's real, the speakers' own or the microphone's rate.
            let speakers = engine.outputNode.outputFormat(forBus: 0)
            let heard = engine.inputNode.outputFormat(forBus: 0)
            let rate = speakers.sampleRate > 0 ? speakers.sampleRate : heard.sampleRate
            let channels: AVAudioChannelCount = speakers.channelCount > 0 ? speakers.channelCount : 1
            if rate > 0, let format = AVAudioFormat(standardFormatWithSampleRate: rate, channels: channels) {
                engine.connect(engine.mainMixerNode, to: engine.outputNode, format: format)
            }
            AppLog.shared.write("audio: echo cancellation formats: microphone \(Int(heard.sampleRate)) Hz x "
                                + "\(heard.channelCount), speakers \(Int(speakers.sampleRate)) Hz x "
                                + "\(speakers.channelCount), mixer to speakers at \(Int(rate)) Hz x \(channels)")
        }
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
        if continuous, let node = source {
            engine.connect(node, to: engine.mainMixerNode, format: playFormat)
            if playing {
                startEngine()
                AppLog.shared.write("audio: Qwen's voice goes on where it was")
            }
        } else {
            engine.connect(player, to: engine.mainMixerNode, format: playFormat)
            if playing {
                startEngine()
                replayClips()
            }
        }
        notify()
    }

    /// Watch the engine for devices coming and going.
    private func watchEngine() {
        if let old = observer {
            NotificationCenter.default.removeObserver(old)
        }
        observer = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange,
                                                          object: engine, queue: .main) { [weak self] _ in
            Task { @MainActor in
                self?.devicesChanged()
            }
        }
    }

    /// A new engine, for voice processing to be turned on before anything is set up in it. What was attached to
    /// the old one was detached already (build); the speakers' source node is made again for the new one.
    private func renewEngine() {
        engine.stop()
        engine = AVAudioEngine()
        source = nil
        watchEngine()
    }

    /// The speakers' side of the continuous stream: they pull what plays from the queue, on the audio thread.
    private func makeSource() -> AVAudioSourceNode {
        let voice = playback  // the queue alone is captured: the audio thread never touches the rest of this class
        return AVAudioSourceNode(format: playFormat) { silence, _, frames, buffers in
            let list = UnsafeMutableAudioBufferListPointer(buffers)
            guard list.count > 0, let data = list[0].mData else { return noErr }
            let count = Int(frames)
            let sound = voice.render(into: data.assumingMemoryBound(to: Float.self), count: count)
            if list.count > 1 {
                for index in 1..<list.count {
                    if let more = list[index].mData {
                        memcpy(more, data, count * MemoryLayout<Float>.size)
                    }
                }
            }
            silence.pointee = ObjCBool(!sound)
            return noErr
        }
    }

    private func enqueue(_ samples: [Float], id: Int) {
        guard engine.isRunning else {
            AppLog.shared.write("audio: sentence \(id) not played: the speakers aren't running")
            reportPlayed(id)
            return
        }
        pending.insert(id)
        playback.append(id: id, samples: samples)
        if drainTimer == nil {
            drainTimer = Timer.scheduledTimer(withTimeInterval: 0.05, repeats: true) { [weak self] _ in
                Task { @MainActor in
                    self?.drainPlayed()
                }
            }
        }
    }

    /// Report the sentences the speakers have played to the end, as the clip path's callbacks did.
    private func drainPlayed() {
        for id in playback.drain() where pending.contains(id) {
            pending.remove(id)
            AppLog.shared.write("audio: played sentence \(id)")
            reportPlayed(id)
        }
        if pending.isEmpty {
            drainTimer?.invalidate()
            drainTimer = nil
        }
    }

    /// The clip path after a device change: the engine stopped and dropped what was scheduled, so the sentences
    /// not yet played play again, from the start of the one that was cut.
    private func replayClips() {
        let waiting = pending.sorted().compactMap { id in clips[id].map { (id, $0) } }
        guard !waiting.isEmpty, engine.isRunning else { return }
        generation += 1  // the dropped schedule's callbacks aren't reports
        player.stop()
        let current = generation
        for (id, clip) in waiting {
            player.scheduleBuffer(clip, completionCallbackType: .dataPlayedBack) { [weak self] _ in
                Task { @MainActor in
                    self?.finish(id, current)
                }
            }
        }
        if !paused {
            player.play()
        }
        AppLog.shared.write("audio: the devices changed; \(waiting.count) sentence(s) play again from the one cut")
    }

    private func resampled(_ samples: [Float], rate: Double) -> [Float]? {
        if rate == playFormat.sampleRate {
            return samples.isEmpty ? nil : samples
        }
        if players[rate] == nil {
            players[rate] = MonoResampler(from: rate, to: playFormat.sampleRate, int16: false)
        }
        guard let resampler = players[rate] else { return nil }
        let values = resampler.floats(samples, flush: true)
        return values.isEmpty ? nil : values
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
        clips[id] = buffer
        player.scheduleBuffer(buffer, completionCallbackType: .dataPlayedBack) { [weak self] _ in
            Task { @MainActor in
                self?.finish(id, current)
            }
        }
        if !player.isPlaying && !paused {  // a sentence arriving while Qwen is held waits behind it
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
                if sampleRate > 0, self.continuous, let values = self.resampled(samples, rate: sampleRate) {
                    self.enqueue(values, id: sentence.id)
                } else if sampleRate > 0, !self.continuous, let buffer = self.buffer(samples, rate: sampleRate) {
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
        clips[id] = nil
        AppLog.shared.write("audio: played sentence \(id)")
        reportPlayed(id)
    }

    private func giveUp(_ id: Int, _ forGeneration: Int) {
        guard forGeneration == generation, pending.contains(id) else { return }
        pending.remove(id)
        clips[id] = nil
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
    private var echoSent = false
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
        let echo = audio.echoCancellationOn
        AppLog.shared.write("stream: connecting (\(hello.rate) Hz \(hello.format), echo cancellation "
                            + (echo ? "on" : "off") + ")")
        helloSent = hello
        echoSent = echo
        task.send(.string(StreamMessages.hello(rate: hello.rate, format: hello.format, channels: hello.channels,
                                               echoCancelled: echo))) { _ in
        }
        receive(on: task)
    }

    /// Whether the microphone's format changed since the hello, so the stream must start again to say so.
    var helloIsStale: Bool {
        let now = audio.hello
        return connected && (now.rate != helloSent.rate || now.format != helloSent.format
                             || audio.echoCancellationOn != echoSent)  // the core guards differently without it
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

    /// End the open conversation (the orb tapped while listening, decision 54).
    func end() { send(StreamMessages.end) }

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
            if case .pause = event {
                audio.pausePlayback()
            }
            if case .resume = event {
                audio.resumePlayback()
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
