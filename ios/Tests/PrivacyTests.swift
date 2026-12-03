import EchoCore
import Speech
import XCTest
@testable import Echo

/// Promises the app makes about where audio and personal terms go.
final class PrivacyTests: XCTestCase {
    private func makeFolder() -> URL {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("echo-library-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: dir) }
        return dir
    }

    // MARK: Audio never leaves the phone

    func testLegacyRecogniserRequestRequiresOnDevice() {
        let request = AppleSpeechEngine.onDeviceRequest(url: URL(fileURLWithPath: "/tmp/echo-test.wav"))
        XCTAssertTrue(request.requiresOnDeviceRecognition)
    }

    // MARK: One account's terms never reach the next account

    @MainActor
    func testSignOutSetsTermsAsideAndTheNextAccountStartsEmpty() {
        let dir = makeFolder()
        let library = VocabularyLibrary(directory: dir)
        library.use(owner: "account-a")
        library.saveTerm(VocabularyEntry(term: "Syston"))
        library.saveSnippet(Snippet(name: "Address", trigger: "my address", body: "1 Example Street"))

        library.use(owner: nil)
        XCTAssertTrue(library.vocabulary.isEmpty)
        XCTAssertTrue(library.snippets.isEmpty)

        library.use(owner: "account-b")
        XCTAssertTrue(library.vocabulary.isEmpty)
        XCTAssertTrue(library.snippets.isEmpty)
        // A fresh launch as account B reads nothing of account A's either.
        let relaunched = VocabularyLibrary(directory: dir)
        XCTAssertEqual(relaunched.owner, "account-b")
        XCTAssertTrue(relaunched.vocabulary.isEmpty)
        XCTAssertTrue(relaunched.snippets.isEmpty)
    }

    @MainActor
    func testTheSameAccountGetsItsTermsBack() {
        let library = VocabularyLibrary(directory: makeFolder())
        library.use(owner: "account-a")
        library.saveTerm(VocabularyEntry(term: "Syston"))
        library.use(owner: nil)
        library.use(owner: "account-a")
        XCTAssertEqual(library.activeVocabulary.map(\.term), ["Syston"])
    }

    @MainActor
    func testTermsAddedWhileSignedOutJoinTheAccountThatSignsIn() {
        let library = VocabularyLibrary(directory: makeFolder())
        library.saveTerm(VocabularyEntry(term: "Leicester"))
        library.use(owner: "account-a")
        XCTAssertEqual(library.activeVocabulary.map(\.term), ["Leicester"])
    }

    func testAnAccountIDCannotNameAFileOutsideTheFolder() {
        let dir = makeFolder()
        let url = LibraryFiles(directory: dir).aside(for: "../../other/..")
        XCTAssertEqual(url.lastPathComponent, "library-other.json")
        XCTAssertEqual(url.deletingLastPathComponent().standardizedFileURL.path,
                       dir.standardizedFileURL.path)
    }

    // MARK: A reinstall does not sign in the last person

    @MainActor
    func testFreshInstallForgetsASavedSessionOnce() {
        XCTAssertTrue(AccountStore.shouldForgetSavedSession(launchedBefore: false, hasOnboarded: false))
        XCTAssertFalse(AccountStore.shouldForgetSavedSession(launchedBefore: true, hasOnboarded: false))
        // An update of a copy that was already set up keeps its sign-in.
        XCTAssertFalse(AccountStore.shouldForgetSavedSession(launchedBefore: false, hasOnboarded: true))
    }
}
