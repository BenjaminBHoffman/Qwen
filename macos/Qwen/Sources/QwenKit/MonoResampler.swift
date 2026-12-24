// Mono audio from one rate to another with AVAudioConverter (Q-APP4): the microphone's channel 0 to the core's 16 kHz
// 16-bit, and a sentence of Qwen's voice, or of the Mac's own, to the player's rate. Mono in, mono out, always:
// verified December 22, 2026, that a converter from voice processing's many-channel format to mono gives silence,
// while channel 0 alone (the echo-cancelled one) converts correctly (docs/DESIGN.md, verification log).
import AVFoundation

public final class MonoResampler {
    public let inputRate: Double
    public let outputRate: Double
    public let int16: Bool
    private let input: AVAudioFormat
    private let output: AVAudioFormat
    private let converter: AVAudioConverter

    /// `int16` true gives 16-bit samples (for the core); false gives 32-bit floats (for the player).
    public init?(from inputRate: Double, to outputRate: Double, int16: Bool) {
        guard inputRate > 0, outputRate > 0,
              let input = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: inputRate, channels: 1,
                                        interleaved: false),
              let output = AVAudioFormat(commonFormat: int16 ? .pcmFormatInt16 : .pcmFormatFloat32,
                                         sampleRate: outputRate, channels: 1, interleaved: false),
              let converter = AVAudioConverter(from: input, to: output) else {
            return nil
        }
        self.inputRate = inputRate
        self.outputRate = outputRate
        self.int16 = int16
        self.input = input
        self.output = output
        self.converter = converter
    }

    /// Convert the next stretch of a continuous stream (`flush` false keeps the converter's state for the next
    /// call, so the microphone's audio joins up), or a whole clip (`flush` true, the converter starts afresh).
    public func convert(_ samples: [Float], flush: Bool) -> AVAudioPCMBuffer? {
        if flush {
            converter.reset()
        }
        guard !samples.isEmpty, let source = AVAudioPCMBuffer(pcmFormat: input,
                                                              frameCapacity: AVAudioFrameCount(samples.count)),
              let channel = source.floatChannelData else {
            return nil
        }
        source.frameLength = AVAudioFrameCount(samples.count)
        samples.withUnsafeBufferPointer { values in
            if let base = values.baseAddress {
                channel[0].update(from: base, count: samples.count)
            }
        }
        let ratio = outputRate / inputRate
        let capacity = AVAudioFrameCount(Double(samples.count) * ratio) + 1024
        guard let result = AVAudioPCMBuffer(pcmFormat: output, frameCapacity: capacity) else { return nil }
        var given = false
        var problem: NSError?
        let status = converter.convert(to: result, error: &problem) { _, state in
            if given {
                state.pointee = flush ? .endOfStream : .noDataNow
                return nil
            }
            given = true
            state.pointee = .haveData
            return source
        }
        guard status != .error, problem == nil else { return nil }
        return result
    }

    /// `convert` as the core's stream takes it: 16-bit little-endian bytes.
    public func data(_ samples: [Float]) -> Data {
        guard int16, let buffer = convert(samples, flush: false), let channel = buffer.int16ChannelData else {
            return Data()
        }
        return Data(bytes: channel[0], count: Int(buffer.frameLength) * 2)
    }

    /// `convert` as floats, for playing or for a test to measure.
    public func floats(_ samples: [Float], flush: Bool = true) -> [Float] {
        guard !int16, let buffer = convert(samples, flush: flush), let channel = buffer.floatChannelData else {
            return []
        }
        return Array(UnsafeBufferPointer(start: channel[0], count: Int(buffer.frameLength)))
    }
}

/// Channel 0 of a buffer as floats, whatever its sample format: the microphone with voice processing (channel 0 is
/// the processed one), or the Mac's voice from AVSpeechSynthesizer (16- or 32-bit integers, or floats).
public func firstChannel(_ buffer: AVAudioPCMBuffer) -> [Float] {
    let count = Int(buffer.frameLength)
    guard count > 0 else { return [] }
    if let floats = buffer.floatChannelData {
        return Array(UnsafeBufferPointer(start: floats[0], count: count))
    }
    if let shorts = buffer.int16ChannelData {
        return UnsafeBufferPointer(start: shorts[0], count: count).map { Float($0) / 32768 }
    }
    if let longs = buffer.int32ChannelData {
        return UnsafeBufferPointer(start: longs[0], count: count).map { Float($0) / 2_147_483_648 }
    }
    return []
}
