import XCTest
@testable import QwenKit

final class OrbLookTests: XCTestCase {
    private let idle = OrbDynamics().frame(mode: .idle, time: 0, reduceMotion: true)

    func testALookComesFromTheCoreInItsOwnNamesAndMissingPartsAreQwensOwn() throws {
        let json = #"{"core": "#3DD6FF", "surge_strength": 1.6, "labels": false}"#
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let look = try decoder.decode(OrbLook.self, from: Data(json.utf8))
        XCTAssertEqual(look.core, "#3DD6FF")
        XCTAssertEqual(look.surgeStrength, 1.6)
        XCTAssertFalse(look.labels)
        XCTAssertEqual(look.shell, "")
        XCTAssertEqual(look.size, 1.0)
        XCTAssertEqual(look.payload["surge_strength"] as? Double, 1.6)
        var changed = look
        changed[color: "rings"] = "#FF4D8D"
        XCTAssertEqual(changed.rings, "#FF4D8D")
        XCTAssertEqual(OrbLook.parts.count, 8)
    }

    func testHexColorsBecomeHueSaturationAndBrightness() {
        XCTAssertEqual(HSB(hex: "#FF0000"), HSB(hue: 0, saturation: 1, brightness: 1))
        XCTAssertEqual(HSB(hex: "00FF00")?.hue ?? 0, 1.0 / 3.0, accuracy: 0.0001)
        XCTAssertEqual(HSB(hex: "#0000FF")?.hue ?? 0, 2.0 / 3.0, accuracy: 0.0001)
        XCTAssertNil(HSB(hex: "blue"))
        XCTAssertNil(HSB(hex: ""))
    }

    func testQwensOwnLookIsExactlyAsBeforeAndAChosenColorKeepsItsHue() {
        let own = OrbPalette.own(idle)
        let plain = OrbPalette(look: OrbLook(), frame: idle, mode: .idle)
        XCTAssertEqual(plain.core, own.color)
        XCTAssertEqual(plain.center, own.hot)
        var look = OrbLook()
        look.core = "#0000FF"
        let blue = OrbPalette(look: look, frame: idle, mode: .idle)
        XCTAssertEqual(blue.core.hue, 2.0 / 3.0, accuracy: 0.0001)
        XCTAssertEqual(blue.shell, own.color, "parts left alone stay Qwen's own")
        let dozing = OrbDynamics().frame(mode: .dozing, time: 0, reduceMotion: true)
        XCTAssertLessThan(OrbPalette(look: look, frame: dozing, mode: .dozing).core.brightness, blue.core.brightness)
    }

    func testWhenSomethingNeedsYouAChosenColorLeansToTheAttentionColor() {
        var look = OrbLook()
        look.core = "#0000FF"
        look.attention = "#FF0000"
        let calling = OrbDynamics().frame(mode: .attention, time: 0, reduceMotion: true)
        let leaned = OrbPalette(look: look, frame: calling, mode: .attention).core.hue
        XCTAssertTrue(leaned > 0.66 || leaned < 0.05, "blue moved toward red the short way round: \(leaned)")
        let wrapped = OrbPalette.lean(HSB(hue: 0.95, saturation: 1, brightness: 1),
                                      toward: HSB(hue: 0.05, saturation: 1, brightness: 1), by: 0.5)
        XCTAssertEqual(wrapped.hue, 0.0, accuracy: 0.0001)
    }
}
