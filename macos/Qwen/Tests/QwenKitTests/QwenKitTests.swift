// QwenKit's own checks: corners, the orb's states, and reading the core's answers. They need no devices.
import CoreGraphics
import XCTest
@testable import QwenKit

final class CornerTests: XCTestCase {
    let screen = CGRect(x: 0, y: 0, width: 1440, height: 875)

    func testEachCornerSitsInsideTheVisibleFrame() {
        let size = CGSize(width: 196, height: 196)
        XCTAssertEqual(Corner.bottomRight.origin(for: size, in: screen), CGPoint(x: 1228, y: 16))
        XCTAssertEqual(Corner.topLeft.origin(for: size, in: screen), CGPoint(x: 16, y: 663))
    }

    func testTheOpenPanelFitsAShortScreenAndStaysOnIt() {
        let short = CGRect(x: 0, y: 0, width: 1280, height: 600)
        let frame = Corner.bottomRight.frame(for: CGSize(width: 390, height: 680), in: short)
        XCTAssertEqual(frame, CGRect(x: 874, y: 16, width: 390, height: 568))
        XCTAssertTrue(short.contains(frame))
        let lower = CGRect(x: 0, y: -900, width: 1440, height: 875)  // a second screen, below the first
        XCTAssertTrue(lower.contains(Corner.bottomRight.frame(for: CGSize(width: 390, height: 680), in: lower)))
    }

    func testADroppedPanelSnapsToTheNearestCorner() {
        XCTAssertEqual(Corner.nearest(to: CGRect(x: 1000, y: 600, width: 196, height: 196), in: screen), .topRight)
        XCTAssertEqual(Corner.nearest(to: CGRect(x: 100, y: 50, width: 196, height: 196), in: screen), .bottomLeft)
    }
}

final class OrbTests: XCTestCase {
    func testTheVoiceLevelRisesQuicklyAndFallsSlowly() {
        var orb = OrbDynamics()
        orb.feed(level: 1, dt: 0.05)
        let risen = orb.level
        XCTAssertGreaterThan(risen, 0.5)
        orb.feed(level: 0, dt: 0.05)
        XCTAssertGreaterThan(orb.level, risen * 0.6)
    }

    func testSpeakingSwellsWithTheVoice() {
        var loud = OrbDynamics()
        for _ in 0..<20 { loud.feed(level: 1, dt: 0.05) }
        let quiet = OrbDynamics().frame(mode: .speaking, time: 0)
        XCTAssertGreaterThan(loud.frame(mode: .speaking, time: 0).radius, quiet.radius)
    }

    func testReduceMotionStopsSpinAndRipples() {
        let frame = OrbDynamics().frame(mode: .thinking, time: 3, reduceMotion: true)
        XCTAssertEqual(frame.spin, 0)
        XCTAssertEqual(OrbDynamics().frame(mode: .hearing, time: 3, reduceMotion: true).ripple, 0)
    }

    func testTheStreamWinsThenApprovalsThenWork() {
        XCTAssertEqual(OrbDynamics.mode(stream: "thinking", playing: false, presence: "awake", working: true,
                                        waiting: true), .thinking)
        XCTAssertEqual(OrbDynamics.mode(stream: "", playing: false, presence: "dozing", working: true,
                                        waiting: true), .attention)
        XCTAssertEqual(OrbDynamics.mode(stream: "", playing: false, presence: "dozing", working: true,
                                        waiting: false), .working)
        XCTAssertEqual(OrbDynamics.mode(stream: "", playing: true, presence: "asleep", working: false,
                                        waiting: false), .speaking)
    }
}

final class ModelTests: XCTestCase {
    func testASummaryFromTheCoreDecodes() throws {
        let json = """
        {"name": "Qwen", "presence": "awake", "corner": "top-left", "persona": {"slug": "qwen", "name": "Qwen"},
         "working": true, "current": {"id": "ab12", "title": "Recipe scaler", "status": "building",
         "phase": "Milestone 2: Scaling", "paused": false, "done": 1, "total": 3, "question": "",
         "delivered_to": "", "updated": 1.0},
         "projects": [], "approvals": [{"id": "f00d", "project_id": "ab12", "kind": "deliver", "title": "copy it",
         "detail": "d", "status": "pending", "created": 1.0, "decided_by": ""}], "notices": [],
         "events": [{"id": 3, "kind": "progress", "text": "Done.", "at": 2.0}],
         "models": {"presence": "awake", "budget_gb": 46, "used_gb": 42.5,
                    "roles": {"brain": {"state": "loaded", "in_use": 1, "size_gb": 24, "title": "Brain core",
                                        "problem": ""}}},
         "voice": {"listening": true, "speaking": true}}
        """
        let client = CoreClient(home: URL(fileURLWithPath: "/tmp"))
        let summary = try client.decoder.decode(Summary.self, from: Data(json.utf8))
        XCTAssertEqual(summary.current?.phase, "Milestone 2: Scaling")
        XCTAssertEqual(summary.approvals.first?.projectId, "ab12")
        XCTAssertEqual(summary.models.roles["brain"]?.sizeGb, 24)
    }

    func testAPersonaListWithSlidersAndGrowDecodes() throws {
        let json = """
        {"active": "qwen", "voices": ["af_heart"], "cloning": true,
         "personas": [{"slug": "qwen", "name": "Qwen", "personality": "Calm.", "reply_style": "",
                       "voice": {"builtin": "af_heart", "clip": "", "transcript": "", "rights": "", "speed": 1.0,
                                 "has_clip": false},
                       "traits": {"formality": 0.5, "pace": -0.25}, "effective": {"formality": 0.75, "pace": -0.25},
                       "grow": true, "notes": {"formality": "Grow moved it a notch toward Informal."},
                       "changes": [{"id": "a1b2", "dimension": "formality", "source": "noticed",
                                    "text": "A notch toward Informal: you swear now and then", "when": "Dec 22"}]}],
         "dimensions": [{"id": "formality", "group": "Manner", "title": "Formality", "low": "Formal",
                         "high": "Informal", "help": "How polished or relaxed its words are."}],
         "voice_choices": [{"name": "af_heart", "accent": "American", "gender": "Female"}],
         "designed_accents": ["Irish"]}
        """
        let client = CoreClient(home: URL(fileURLWithPath: "/tmp"))
        let list = try client.decoder.decode(PersonaList.self, from: Data(json.utf8))
        let qwen = try XCTUnwrap(list.personas.first)
        XCTAssertEqual(qwen.traits?["formality"], 0.5)  // the sliders' ids are single words: keys stay as they are
        XCTAssertEqual(qwen.effective?["formality"], 0.75)
        XCTAssertEqual(qwen.changes?.first?.when, "Dec 22")
        XCTAssertEqual(list.dimensions?.first?.high, "Informal")
        XCTAssertEqual(list.voiceChoices?.first?.accent, "American")
        XCTAssertEqual(list.designedAccents, ["Irish"])
    }

    func testTheChatTranscriptDecodes() throws {
        let json = """
        {"version": 4, "limit": 200, "messages": [
          {"id": 1, "who": "you", "text": "Qwen, what's the weather?", "kind": "spoken", "time": "14:05"},
          {"id": 2, "who": "qwen", "text": "Sunny.", "kind": "spoken", "time": "14:05"}]}
        """
        let client = CoreClient(home: URL(fileURLWithPath: "/tmp"))
        let chat = try client.decoder.decode(ChatLog.self, from: Data(json.utf8))
        XCTAssertEqual(chat.messages.map(\.who), ["you", "qwen"])
        XCTAssertEqual(chat.messages.last?.text, "Sunny.")
    }

    func testRMSOfSilenceAndASquareWave() {
        XCTAssertEqual(rms([0, 0, 0]), 0)
        XCTAssertEqual(rms([0.5, -0.5, 0.5, -0.5]), 0.5, accuracy: 1e-6)
    }
}
