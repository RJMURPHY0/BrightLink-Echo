import XCTest
@testable import Echo

final class BridgeTests: XCTestCase {
    func testDeadAppReadsAsOff() {
        var state = BridgeState()
        state.phase = .ready
        state.heartbeat = Date().addingTimeInterval(-10)
        XCTAssertEqual(state.effectivePhase(), .off)
        state.heartbeat = Date()
        XCTAssertEqual(state.effectivePhase(), .ready)
    }

    func testCommandRoundTripsThroughJSON() throws {
        let command = BridgeCommand(kind: .start, style: .excited)
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .millisecondsSince1970
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .millisecondsSince1970
        let back = try decoder.decode(BridgeCommand.self, from: encoder.encode(command))
        XCTAssertEqual(back.id, command.id)
        XCTAssertEqual(back.style, .excited)
        XCTAssertEqual(back.kind, .start)
    }

    @MainActor
    func testSilenceIsNeverTranscribed() {
        XCTAssertFalse(DictationController.hasSpeech([Float](repeating: 0, count: 16_000)))
        XCTAssertFalse(DictationController.hasSpeech([Float](repeating: 0.5, count: 100)))
        let tone = (0..<16_000).map { Float(sin(Double($0) * 0.05) * 0.1) }
        XCTAssertTrue(DictationController.hasSpeech(tone))
    }

    // MARK: Result claim (a dictation lands only in the keyboard that asked)

    private func makeBridge() -> Bridge {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("echo-bridge-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: dir) }
        return Bridge(directory: dir)
    }

    private func result(_ id: UUID, age: TimeInterval = 1) -> DictationResult {
        DictationResult(requestID: id, text: "hello", createdAt: Date().addingTimeInterval(-age))
    }

    func testFreshResultWithOtherRequestIDIsNotInserted() {
        let bridge = makeBridge()
        bridge.setPending(UUID())
        XCTAssertFalse(bridge.claim(result(UUID())))
        // And with no request at all, a fresh result is still refused.
        let other = makeBridge()
        XCTAssertFalse(other.claim(result(UUID())))
    }

    func testRecreatedKeyboardClaimsItsOwnResultExactlyOnce() {
        let bridge = makeBridge()
        let id = UUID()
        bridge.setPending(id)
        // A recreated keyboard has no memory of the ID, only the shared folder.
        XCTAssertEqual(bridge.readPending()?.requestID, id)
        XCTAssertTrue(bridge.claim(result(id), memoryID: nil))
        XCTAssertFalse(bridge.claim(result(id), memoryID: nil))
    }

    func testStaleResultIsNotInserted() {
        let bridge = makeBridge()
        let id = UUID()
        bridge.setPending(id)
        XCTAssertFalse(bridge.claim(result(id, age: ResultClaim.freshness + 1)))
    }

    func testSecondKeyboardAfterClaimGetsNothing() {
        let bridge = makeBridge()
        let id = UUID()
        bridge.setPending(id)
        XCTAssertTrue(bridge.claim(result(id)))
        XCTAssertNil(bridge.readPending())
        // Another keyboard instance, even one that still remembers the ID.
        XCTAssertFalse(bridge.claim(result(id), memoryID: id))
        XCTAssertFalse(bridge.claim(result(id), memoryID: nil))
    }

    func testPendingRequestExpires() {
        let bridge = makeBridge()
        let id = UUID()
        bridge.setPending(id, now: Date().addingTimeInterval(-(ResultClaim.pendingLifetime + 1)))
        XCTAssertNil(bridge.readPending())
        XCTAssertFalse(bridge.claim(result(id)))
    }

    func testSecondStepCodeCleaning() {
        let app = SecondStepMethod(factorID: "f", kind: "app")
        XCTAssertEqual(app.clean("12 34-56789"), "123456")
        XCTAssertTrue(app.ready("123456"))
        let backup = SecondStepMethod(factorID: "f", kind: "backup")
        XCTAssertEqual(backup.clean("abcd-efgh!"), "ABCD-EFGH")
        XCTAssertTrue(backup.ready("ABCD-EFGH"))
    }
}
