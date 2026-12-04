import Foundation

enum CageError: Error {
    /// The agent interface answered with `status: error`.
    case service(code: String, message: String)
    case failed(String)
}

/// Reads Cage state through `cage agent`, its versioned JSON interface.
/// Everything is a read except `startQuotaCheck`, which asks Cage to re-read
/// quota the same way opening its own account panel does. Session state comes
/// from two places the interface does not cover: Claude Code's status files
/// in the environment, and Cage's local session records.
struct CageClient {
    let binary: URL

    static func locate() -> CageClient? {
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        var candidates: [String] = []
        if let override = ProcessInfo.processInfo.environment["CAGE_BIN"] { candidates.append(override) }
        candidates += [
            "/Applications/Cage.app/Contents/Resources/cage",
            "\(home)/Applications/Cage.app/Contents/Resources/cage",
            "\(home)/.local/bin/cage",
            "/usr/local/bin/cage",
            "/opt/homebrew/bin/cage",
        ]
        for path in candidates where FileManager.default.isExecutableFile(atPath: path) {
            return CageClient(binary: URL(fileURLWithPath: path))
        }
        return nil
    }

    /// The Cage.app bundle that owns the binary, when it lives inside one.
    var appBundle: URL? {
        var url = binary.resolvingSymlinksInPath()
        while url.path != "/" {
            if url.pathExtension == "app" { return url }
            url.deleteLastPathComponent()
        }
        return nil
    }

    func accounts() async throws -> AccountsData {
        try await agent(["call", "claude-accounts.get"])
    }

    /// The same roster, read the way Cage's open account panel reads it. Cage
    /// checks accounts one after another and stops when no panel has read for
    /// 30 seconds, so a running check needs these reads to reach every account.
    func accountsKeepingCheckAlive() async throws -> AccountsData {
        let result: HTTPResult<AccountsData> = try await agent(["request", "GET", "/api/claude-accounts?panel=visible"])
        guard let body = result.body, (200..<300).contains(result.httpStatus ?? 200) else {
            throw CageError.failed("HTTP \(result.httpStatus ?? 0)")
        }
        return body
    }

    /// Cage only refreshes quota when asked. This sends what its account panel
    /// sends on opening: Claude Code in the environment reports the current
    /// five-hour and seven-day usage, without spending a model message. The
    /// check runs in the background; `usagePanelRunning` turns false when done.
    func startQuotaCheck() async throws -> AccountsData {
        let input = FileManager.default.temporaryDirectory
            .appendingPathComponent("cagebar-\(UUID().uuidString).json")
        try Data(#"{"action":"usage_panel"}"#.utf8).write(to: input)
        defer { try? FileManager.default.removeItem(at: input) }
        return try await agent(["call", "claude-accounts.change", "--input", input.path])
    }

    func sessions() async throws -> [CLISession] {
        let result: HTTPResult<SessionsBody> = try await agent(["request", "GET", "/api/cli/sessions"])
        if let code = result.httpStatus, !(200..<300).contains(code) {
            throw CageError.failed("HTTP \(code)")
        }
        return result.body?.sessions ?? []
    }

    /// The status file of every live Claude Code session in the environment,
    /// one JSON object per line. Files left by ended sessions are skipped by
    /// checking that the process they are named after still exists. Returns
    /// nothing when the environment cannot be reached: sessions then show
    /// without a state, which is better than failing the whole refresh.
    func sessionStatuses() async -> [SessionStatus] {
        let script = #"for f in "$HOME"/.local/share/cage/claude-accounts/*/config/sessions/*.json; do "#
            + #"p=${f##*/}; p=${p%.json}; [ -d "/proc/$p" ] && { cat "$f"; echo; }; done"#
        guard let output = try? await run(["run", "--workdir", "/tmp", "sh", "-c", script]) else { return [] }
        let decoder = JSONDecoder()
        return output.split(separator: UInt8(ascii: "\n")).compactMap {
            try? decoder.decode(SessionStatus.self, from: Data($0))
        }
    }

    /// The Claude Code session behind each Cage session, read from Cage's
    /// local session records. The agent interface does not report this.
    func claudeSessionIDs(for cageSessionIDs: [String]) async -> [String: String] {
        let folder = Self.configFolder.appendingPathComponent("mobile-cli-sessions")
        return await withCheckedContinuation { continuation in
            DispatchQueue.global(qos: .utility).async {
                let decoder = JSONDecoder()
                decoder.keyDecodingStrategy = .convertFromSnakeCase
                var found: [String: String] = [:]
                for id in cageSessionIDs where !id.contains("/") && !id.hasPrefix(".") {
                    let file = folder.appendingPathComponent(id + ".json")
                    guard let data = try? Data(contentsOf: file),
                          let link = try? decoder.decode(SessionLink.self, from: data),
                          let cliID = link.cliId, !cliID.isEmpty else { continue }
                    found[id] = cliID
                }
                continuation.resume(returning: found)
            }
        }
    }

    private static var configFolder: URL {
        if let config = ProcessInfo.processInfo.environment["CLAUDE_CAGE_CONFIG"], !config.isEmpty {
            return URL(fileURLWithPath: config).deletingLastPathComponent()
        }
        return FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".claude-cage")
    }

    private func agent<T: Decodable>(_ arguments: [String]) async throws -> T {
        let output = try await run(["agent"] + arguments)
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        // The envelope is one JSON line on stdout, for errors too.
        for line in output.split(separator: UInt8(ascii: "\n")) where line.first == UInt8(ascii: "{") {
            guard let envelope = try? decoder.decode(Envelope<T>.self, from: Data(line)) else { continue }
            if let error = envelope.error {
                throw CageError.service(code: error.code ?? "", message: error.message ?? "")
            }
            if let data = envelope.data { return data }
        }
        throw CageError.failed(L("无法解析 Cage 的返回内容", "Could not read Cage's reply"))
    }

    /// Output goes to a file, not a pipe, and a hung command is killed: a
    /// pipe stays open as long as any descendant holds it, which would let one
    /// stuck command stall every later refresh.
    private func run(_ arguments: [String], timeout: TimeInterval = 20) async throws -> Data {
        try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global(qos: .utility).async {
                let capture = FileManager.default.temporaryDirectory
                    .appendingPathComponent("cagebar-\(UUID().uuidString).out")
                defer { try? FileManager.default.removeItem(at: capture) }
                guard FileManager.default.createFile(atPath: capture.path, contents: nil),
                      let output = try? FileHandle(forWritingTo: capture) else {
                    continuation.resume(throwing: CageError.failed("Could not create \(capture.path)"))
                    return
                }
                defer { try? output.close() }

                let process = Process()
                process.executableURL = binary
                process.arguments = arguments
                process.standardInput = FileHandle.nullDevice
                process.standardOutput = output
                process.standardError = FileHandle.nullDevice
                do {
                    try process.run()
                } catch {
                    continuation.resume(throwing: CageError.failed(error.localizedDescription))
                    return
                }
                let watchdog = DispatchWorkItem {
                    guard process.isRunning else { return }
                    process.terminate()
                    DispatchQueue.global().asyncAfter(deadline: .now() + 2) {
                        if process.isRunning { kill(process.processIdentifier, SIGKILL) }
                    }
                }
                DispatchQueue.global().asyncAfter(deadline: .now() + timeout, execute: watchdog)
                process.waitUntilExit()
                watchdog.cancel()
                continuation.resume(returning: (try? Data(contentsOf: capture)) ?? Data())
            }
        }
    }
}
