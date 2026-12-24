// Reading a sentence of Qwen's voice (voice/engines.py writes 16-bit mono PCM at 24 kHz) into samples to play.
// 16-bit PCM and 32-bit float are read, mono or more channels (mixed to mono); anything else is refused, so the app
// says the sentence with the Mac's voice instead of playing noise.
import Foundation

public struct PCMClip: Equatable {
    public var rate: Double
    public var samples: [Float]

    public var seconds: Double { rate > 0 ? Double(samples.count) / rate : 0 }
}

public enum WAV {
    /// The clip in `data`, or `nil` when it isn't a WAV this can play.
    public static func read(_ data: Data) -> PCMClip? {
        let bytes = [UInt8](data)
        guard bytes.count >= 12, text(bytes, 0) == "RIFF", text(bytes, 8) == "WAVE" else { return nil }
        var format: (code: UInt16, channels: Int, rate: Double, bits: Int)?
        var offset = 12
        while offset + 8 <= bytes.count {
            let name = text(bytes, offset)
            let size = Int(uint32(bytes, offset + 4))
            let start = offset + 8
            guard size >= 0, start + size <= bytes.count || name == "data" else { return nil }
            if name == "fmt ", size >= 16 {
                format = (uint16(bytes, start), Int(uint16(bytes, start + 2)), Double(uint32(bytes, start + 4)),
                          Int(uint16(bytes, start + 14)))
            } else if name == "data", let found = format {
                let end = min(bytes.count, start + size)
                return decode(bytes, from: start, to: end, format: found)
            }
            offset = start + size + (size % 2)
        }
        return nil
    }

    private static func decode(_ bytes: [UInt8], from start: Int, to end: Int,
                               format: (code: UInt16, channels: Int, rate: Double, bits: Int)) -> PCMClip? {
        let pcm = format.code == 1 || (format.code == 0xFFFE && format.bits == 16)
        let float = format.code == 3 || (format.code == 0xFFFE && format.bits == 32)
        guard format.channels >= 1, format.rate > 0, (pcm && format.bits == 16) || (float && format.bits == 32) else {
            return nil
        }
        let width = format.bits / 8
        let frame = width * format.channels
        let frames = (end - start) / frame
        var samples = [Float](repeating: 0, count: frames)
        for index in 0..<frames {
            var sum: Float = 0
            for channel in 0..<format.channels {
                let at = start + index * frame + channel * width
                if pcm {
                    sum += Float(Int16(bitPattern: uint16(bytes, at))) / 32768
                } else {
                    sum += Float(bitPattern: uint32(bytes, at))
                }
            }
            samples[index] = sum / Float(format.channels)
        }
        return PCMClip(rate: format.rate, samples: samples)
    }

    private static func text(_ bytes: [UInt8], _ at: Int) -> String {
        guard at + 4 <= bytes.count else { return "" }
        return String(decoding: bytes[at..<(at + 4)], as: UTF8.self)
    }

    private static func uint16(_ bytes: [UInt8], _ at: Int) -> UInt16 {
        UInt16(bytes[at]) | UInt16(bytes[at + 1]) << 8
    }

    private static func uint32(_ bytes: [UInt8], _ at: Int) -> UInt32 {
        let low = UInt32(uint16(bytes, at))
        let high = UInt32(uint16(bytes, at + 2))
        return low | (high << 16)
    }
}
