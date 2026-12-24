// Loudness, for the orb: the root mean square of a block of samples (0 for silence, about 0.7 for a full-scale
// sine). The audio engine scales it before the orb uses it.
import Foundation

public func rms(_ samples: [Float]) -> Float {
    guard !samples.isEmpty else { return 0 }
    var sum: Float = 0
    for sample in samples {
        sum += sample * sample
    }
    return (sum / Float(samples.count)).squareRoot()
}
