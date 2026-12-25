import Foundation

// A check of the rules that decide which session status files count, run by
// scripts/check.sh against the same Models.swift the app is built from. It is
// a plain program, not XCTest, so it runs with the Command Line Tools alone.
//
// With a file name as argument it also reads that file as real output of the
// status script and prints what it finds.

@main
struct StatusParsingCheck {
    static var failures = 0

    static func expect(_ condition: Bool, _ what: String) {
        if !condition {
            failures += 1
            print("FAILED: \(what)")
        }
    }

    /// One record as the status script writes it.
    static func record(
        file pid: String = "4242", stat: String? = nil, state: String = "S", start: String = "9000",
        json: String? = nil, jsonPid: String = "4242", procStart: String = "\"9000\"",
        session: String = "11111111-1111-1111-1111-111111111111",
        kind: String = "interactive", entrypoint: String = "cli", status: String = "busy"
    ) -> Data {
        // Fields 3 to 22 of /proc/<pid>/stat; the start time is the last.
        let line = stat ?? "\(pid) (claude) \(state) " + (1...18).map { _ in "0" }.joined(separator: " ") + " \(start) 0 0\n"
        let body = json ?? """
            {"pid":\(jsonPid),"sessionId":"\(session)","cwd":"/work/project","procStart":\(procStart),\
            "kind":"\(kind)","entrypoint":"\(entrypoint)","status":"\(status)"}
            """
        var data = Data([SessionStatus.recordSeparator])
        data.append(Data(pid.utf8))
        data.append(SessionStatus.fieldSeparator)
        data.append(Data(line.utf8))
        data.append(SessionStatus.fieldSeparator)
        data.append(Data(body.utf8))
        return data
    }

    static func count(_ data: Data) -> Int { SessionStatus.parse(data).count }

    static func main() {
        // A live session is taken, with its state.
        let plain = SessionStatus.parse(record())
        expect(plain.count == 1, "a live interactive session is taken")
        expect(plain.first.map { SessionState($0) } == .working, "busy reads as working")
        expect(SessionStatus.parse(record(status: "idle")).first.map { SessionState($0) } == .idle, "idle reads as idle")
        let waiting = SessionStatus.parse(record(json: """
            {"pid":4242,"sessionId":"s","procStart":"9000","kind":"interactive","status":"waiting","waitingFor":"input needed"}
            """))
        expect(waiting.first.map { SessionState($0) } == .needsUser("input needed"), "waiting reads as needs-user with its reason")

        // The process must be the live one the file was written by.
        for state in ["Z", "X", "x", "T", "t"] {
            expect(count(record(state: state)) == 0, "a process in state \(state) is not live")
        }
        expect(count(record(start: "9001")) == 0, "a reused pid (other start time) is not the session")
        expect(count(record(jsonPid: "4243")) == 0, "a file naming another pid is not taken")
        expect(count(record(file: "4243")) == 0, "a file under another pid's name is not taken")
        expect(count(record(procStart: "9000")) == 1, "a numeric procStart is accepted")
        expect(count(record(json: #"{"pid":4242,"sessionId":"s","kind":"interactive","status":"busy"}"#)) == 0,
               "a file without procStart is not taken")
        expect(count(record(stat: "4242 (claude) S 1 2 3\n")) == 0, "a short stat line is not taken")
        expect(count(record(stat: "garbage")) == 0, "an unreadable stat line is not taken")

        // A program name may contain spaces and ") ".
        let odd = "4242 (a) b) c) S " + (1...18).map { _ in "0" }.joined(separator: " ") + " 9000 0\n"
        expect(count(record(stat: odd)) == 1, "a name containing ') ' does not shift the fields")
        let oddZombie = "4242 (S) R) Z " + (1...18).map { _ in "0" }.joined(separator: " ") + " 9000 0\n"
        expect(count(record(stat: oddZombie)) == 0, "the state is read after the last ') ', not from the name")

        // Only sessions a person sits in front of.
        expect(count(record(kind: "bg")) == 1, "a background session is taken")
        expect(count(record(kind: "sdk")) == 0, "another kind is not taken")
        for entrypoint in ["claude-desktop", "claude-desktop-3p", "local-agent", "local_agent", "remote_desktop"] {
            expect(count(record(entrypoint: entrypoint)) == 0, "entry point \(entrypoint) is not taken")
        }

        // The file may be written on many lines.
        let pretty = """
            {
              "pid": 4242,
              "sessionId": "pretty",
              "procStart": "9000",
              "kind": "interactive",
              "status": "idle"
            }

            """
        expect(SessionStatus.parse(record(json: pretty)).first?.sessionId == "pretty", "JSON written on many lines is read")

        // Several records; a session found twice is taken once; bad ones are skipped.
        var many = record()
        many.append(record())
        many.append(record(file: "5", stat: "5 (claude) S " + (1...18).map { _ in "0" }.joined(separator: " ") + " 77 0\n",
                           jsonPid: "5", procStart: "\"77\"", session: "22222222-2222-2222-2222-222222222222", status: "idle"))
        many.append(record(json: "{ not json"))
        many.append(Data([SessionStatus.recordSeparator]))
        many.append(Data("stray text with no separators".utf8))
        let parsed = SessionStatus.parse(many)
        expect(parsed.count == 2, "two distinct live sessions out of mixed records (got \(parsed.count))")
        expect(count(Data()) == 0, "no output gives no sessions")
        expect(count(Data("cage run: not ready\n".utf8)) == 0, "a message instead of records gives no sessions")

        // An account's name falls back past empty strings.
        func account(_ fields: String) -> Account? {
            let decoder = JSONDecoder()
            decoder.keyDecodingStrategy = .convertFromSnakeCase
            return try? decoder.decode(Account.self, from: Data("{\"id\":\"abc\",\(fields)}".utf8))
        }
        expect(account(#""name":"","label":"","email":"a@b.c""#)?.displayName == "a@b.c", "empty name and label fall back to email")
        expect(account(#""name":"","label":"work""#)?.displayName == "work", "empty name falls back to label")
        expect(account(#""name":"","label":"","email":"""#)?.displayName == "abc", "all empty falls back to the id")
        expect(account(#""name":"mine","label":"work""#)?.displayName == "mine", "a name wins")

        // Timestamps with one to three fractional digits, or none.
        for stamp in ["2026-12-04T09:36:08.891Z", "2026-12-04T06:07:28.07Z", "2026-12-04T06:07:28.1Z", "2026-12-04T06:07:28Z"] {
            expect(parseISODate(stamp) != nil, "timestamp \(stamp) is read")
        }
        expect(parseISODate("yesterday") == nil, "a non-timestamp is refused")

        if CommandLine.arguments.count > 1, let real = FileManager.default.contents(atPath: CommandLine.arguments[1]) {
            let sessions = SessionStatus.parse(real)
            print("real output: \(real.count) bytes, \(sessions.count) live session(s)")
            for session in sessions {
                print("  \(session.sessionId?.prefix(8) ?? "?") \(session.status ?? "?") \(SessionState(session))")
            }
        }

        print(failures == 0 ? "status parsing: all checks passed" : "status parsing: \(failures) check(s) FAILED")
        exit(failures == 0 ? 0 : 1)
    }
}
