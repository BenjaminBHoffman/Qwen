// The Mac's location for the core (Q-LOC1, Q-LOC2). The exact fix goes only to the core on this Mac; the one thing
// that leaves the Mac from here, the reverse geocoding that names the town, is asked with coordinates rounded to
// two decimal places, about a kilometer, as the core rounds them for the weather (core/location.py).
import Foundation

public struct LocationReport: Equatable {
    public var latitude: Double
    public var longitude: Double
    public var accuracy: Double
    public var place: String

    public init(latitude: Double, longitude: Double, accuracy: Double, place: String) {
        self.latitude = latitude
        self.longitude = longitude
        self.accuracy = accuracy
        self.place = place
    }

    /// The body of `POST /api/app/location`.
    public var body: [String: Any] {
        ["latitude": latitude, "longitude": longitude, "accuracy": max(0, accuracy), "place": place]
    }
}

public enum Coordinates {
    /// About a kilometer: the most that leaves the Mac (Q-LOC2).
    public static func rounded(_ value: Double) -> Double {
        (value * 100).rounded() / 100
    }

    /// A place's name from what reverse geocoding found: "Kennett Square, Pennsylvania, United States".
    public static func placeName(locality: String?, area: String?, country: String?) -> String {
        var parts: [String] = []
        for part in [locality, area, country] {
            if let part = part?.trimmingCharacters(in: .whitespaces), !part.isEmpty, !parts.contains(part) {
                parts.append(part)
            }
        }
        return parts.joined(separator: ", ")
    }

    /// Whether the Mac has moved far enough since the last report to report again (the haversine distance).
    public static func moved(from last: (Double, Double)?, to now: (Double, Double), kilometers: Double = 1) -> Bool {
        guard let last = last else { return true }
        let radians = { (degrees: Double) -> Double in degrees * .pi / 180 }
        let dLat = radians(now.0 - last.0)
        let dLon = radians(now.1 - last.1)
        let chord = sin(dLat / 2) * sin(dLat / 2)
            + cos(radians(last.0)) * cos(radians(now.0)) * sin(dLon / 2) * sin(dLon / 2)
        let distance = 6371.0 * 2 * asin(min(1, chord.squareRoot()))
        return distance >= kilometers
    }
}
