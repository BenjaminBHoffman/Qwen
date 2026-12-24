// The audio the app handles itself: Qwen's sentences as WAV (voice/engines.py writes 16-bit mono at 24 kHz), and
// the resampler, measured as the core's own resampler is in tests/test_stream.py.
import AVFoundation
import XCTest
@testable import QwenKit

final class AudioTests: XCTestCase {
    private func wav(rate: UInt32, channels: UInt16, bits: UInt16, format: UInt16, frames: [[Double]]) -> Data {
        var body = Data()
        for frame in frames {
            for value in frame {
                if bits == 16 {
                    var sample = Int16(max(-1, min(1, value)) * 32767).littleEndian
                    body.append(Data(bytes: &sample, count: 2))
                } else {
                    var sample = Float(value).bitPattern.littleEndian
                    body.append(Data(bytes: &sample, count: 4))
                }
            }
        }
        var data = Data("RIFF".utf8)
        func append<T: FixedWidthInteger>(_ value: T) {
            var little = value.littleEndian
            data.append(Data(bytes: &little, count: MemoryLayout<T>.size))
        }
        append(UInt32(36 + body.count))
        data.append(Data("WAVEfmt ".utf8))
        append(UInt32(16))
        append(format)
        append(channels)
        append(rate)
        append(rate * UInt32(channels) * UInt32(bits / 8))
        append(channels * (bits / 8))
        append(bits)
        data.append(Data("data".utf8))
        append(UInt32(body.count))
        data.append(body)
        return data
    }

    func testTheCoresSentencesAreRead() throws {
        let clip = try XCTUnwrap(WAV.read(wav(rate: 24_000, channels: 1, bits: 16, format: 1,
                                              frames: [[0.5], [-0.5], [0.0]])))
        XCTAssertEqual(clip.rate, 24_000)
        XCTAssertEqual(clip.samples.count, 3)
        XCTAssertEqual(clip.samples[0], 0.5, accuracy: 0.001)
        XCTAssertEqual(clip.samples[1], -0.5, accuracy: 0.001)
        let stereo = try XCTUnwrap(WAV.read(wav(rate: 48_000, channels: 2, bits: 32, format: 3,
                                                frames: [[0.25, 0.75]])))
        XCTAssertEqual(stereo.samples, [0.5], "two channels mixed to one")
    }

    func testWhatIsntAWavThisCanPlayIsRefused() {
        XCTAssertNil(WAV.read(Data("not a wav".utf8)))
        XCTAssertNil(WAV.read(wav(rate: 24_000, channels: 1, bits: 8, format: 1, frames: [[0.1]])), "8-bit")
    }

    func testTheMicrophoneBecomes16KHzWithItsPitchKept() throws {
        let rate = 48_000.0
        let tone = (0..<Int(rate / 2)).map { Float(0.25 * sin(2 * Double.pi * 300 * Double($0) / rate)) }
        let resampler = try XCTUnwrap(MonoResampler(from: rate, to: 16_000, int16: true))
        var data = Data()
        for start in stride(from: 0, to: tone.count, by: 4_800) {
            data.append(resampler.data(Array(tone[start..<min(tone.count, start + 4_800)])))
        }
        let samples = data.withUnsafeBytes { Array($0.bindMemory(to: Int16.self)) }
        XCTAssertEqual(Double(samples.count), 8_000, accuracy: 400, "half a second at 16 kHz, in pieces")
        let crossings = zip(samples, samples.dropFirst()).filter { ($0 < 0) != ($1 < 0) }.count
        XCTAssertEqual(Double(crossings) / 2 / (Double(samples.count) / 16_000), 300, accuracy: 15)
        XCTAssertGreaterThan(samples.map { abs(Int($0)) }.max() ?? 0, 4_000, "not silence")
    }

    func testAClipIsConvertedWholeForThePlayer() throws {
        let resampler = try XCTUnwrap(MonoResampler(from: 22_050, to: 24_000, int16: false))
        let out = resampler.floats([Float](repeating: 0.5, count: 22_050))
        XCTAssertEqual(Double(out.count), 24_000, accuracy: 300, "a second in, a second out")
        XCTAssertEqual(Double(out[out.count / 2]), 0.5, accuracy: 0.05)
    }

    func testChannelZeroIsTakenWhateverTheFormat() throws {
        let format = try XCTUnwrap(AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: 48_000, channels: 3,
                                                 interleaved: false))
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 4))
        buffer.frameLength = 4
        for channel in 0..<3 {
            for index in 0..<4 {
                buffer.floatChannelData![channel][index] = Float(channel) + 0.1
            }
        }
        XCTAssertEqual(firstChannel(buffer), [0.1, 0.1, 0.1, 0.1], "voice processing's processed channel")
    }
}
