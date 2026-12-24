// The rest of QwenKit: the menu bar's look (Q-APP2), restarting children (Q-APP5), and the location (Q-LOC2).
import XCTest
@testable import QwenKit

final class StateTests: XCTestCase {
    private func summary(_ changes: (inout Summary) -> Void = { _ in }) throws -> Summary {
        var found = try coreDecoder().decode(Summary.self, from: fixture("summary"))
        changes(&found)
        return found
    }

    func testTheMenuBarShowsWhatNeedsTheOwnerFirst() throws {
        XCTAssertEqual(MenuState.look(summary: try summary(), conversation: "").symbol, "exclamationmark.bubble")
        XCTAssertTrue(MenuState.look(summary: try summary(), conversation: "").attention)
        let quiet = try summary { $0.approvals = 0; $0.working = 0 }
        XCTAssertEqual(MenuState.look(summary: quiet, conversation: "").label, "Dozing")
        var asleep = quiet
        asleep.lifecycle?.state = "asleep"
        XCTAssertEqual(MenuState.look(summary: asleep, conversation: "").symbol, "moon.zzz")
        var working = quiet
        working.lifecycle?.state = "working"
        working.working = 2
        let look = MenuState.look(summary: working, conversation: "")
        XCTAssertEqual(look.label, "Working on 2 tasks")
        XCTAssertEqual(look.count, 2)
        var awake = quiet
        awake.lifecycle?.state = "awake"
        XCTAssertEqual(MenuState.look(summary: awake, conversation: "listening").label, "Listening")
        XCTAssertEqual(MenuState.look(summary: awake, conversation: "speaking").label, "Talking")
        XCTAssertEqual(MenuState.look(summary: nil, conversation: "").label, "Qwen isn't running")
        XCTAssertEqual(MenuState.look(summary: nil, conversation: "", starting: true).label, "Qwen is starting")
    }

    func testAChildIsStartedAgainSoonThenLaterThenNotWithoutTheOwner() {
        var policy = RestartPolicy(limit: 3, window: 300)
        XCTAssertEqual(policy.delay(at: 0), 0)
        policy.started(at: 0)
        XCTAssertEqual(policy.delay(at: 1), 1)
        policy.started(at: 2)
        XCTAssertEqual(policy.delay(at: 3), 2)
        policy.started(at: 5)
        XCTAssertNil(policy.delay(at: 6), "three starts in five minutes: ask the owner")
        XCTAssertEqual(policy.delay(at: 400), 0, "long after, it counts afresh")
        policy.reset()
        XCTAssertEqual(policy.delay(at: 7), 0)
    }

    func testTheLocationLeavesTheMacOnlyRounded() {
        XCTAssertEqual(Coordinates.rounded(39.846721), 39.85)
        XCTAssertEqual(Coordinates.rounded(-75.711843), -75.71)
        let place = Coordinates.placeName(locality: "Kennett Square", area: "Pennsylvania", country: "United States")
        XCTAssertEqual(place, "Kennett Square, Pennsylvania, United States")
        XCTAssertEqual(Coordinates.placeName(locality: "Singapore", area: "Singapore", country: nil), "Singapore")
        XCTAssertTrue(Coordinates.moved(from: nil, to: (39.85, -75.71)))
        XCTAssertFalse(Coordinates.moved(from: (39.846, -75.711), to: (39.847, -75.712)), "a hundred meters")
        XCTAssertTrue(Coordinates.moved(from: (39.85, -75.71), to: (40.71, -74.0)))
    }
}
