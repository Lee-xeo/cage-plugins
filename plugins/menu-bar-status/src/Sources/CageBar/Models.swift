import Foundation

// Shapes returned by `cage agent` (protocol 1). Every field is optional so a
// newer or older Cage build that adds or drops a field still decodes.

struct Envelope<T: Decodable>: Decodable {
    let status: String?
    let version: String?
    let data: T?
    let error: AgentError?
}

struct AgentError: Decodable {
    let code: String?
    let message: String?
}

/// `cage agent request` wraps the HTTP response of the local controller.
struct HTTPResult<T: Decodable>: Decodable {
    let httpStatus: Int?
    let body: T?
}

// MARK: - Accounts and quota

struct AccountsData: Decodable {
    let accounts: [Account]?
    /// True while Cage is still asking Claude Code for fresh quota numbers.
    let usagePanelRunning: Bool?
}

struct Account: Decodable, Identifiable {
    let id: String
    let number: Int?
    let name: String?
    let label: String?
    let email: String?
    let plan: String?
    let status: String?
    let enabled: Bool?
    let quota: Quota?

    /// Cage writes an unset name or label as "", not null, so empty counts as missing.
    var displayName: String { [name, label, email].compactMap { $0 }.first { !$0.isEmpty } ?? id }
    var isEnabled: Bool { enabled ?? true }
    var isReady: Bool { status == "ready" }
}

struct Quota: Decodable {
    let fiveHour: QuotaWindow?
    let sevenDay: QuotaWindow?
    let observedAt: Double?
}

struct QuotaWindow: Decodable {
    let usedPercentage: Double?
    let resetsAt: Double?
    let observedAt: Double?

    /// A reading taken before the window's reset time says nothing about the
    /// window that started afterwards, so it has no percentage once that time
    /// passes.
    func reading(at now: Date) -> QuotaReading {
        let reset = (resetsAt ?? 0) > 0 ? Date(timeIntervalSince1970: resetsAt!) : nil
        let observed = (observedAt ?? 0) > 0 ? Date(timeIntervalSince1970: observedAt!) : nil
        if let reset, reset <= now {
            return QuotaReading(percent: nil, resetsAt: nil, observedAt: observed, hasReset: true)
        }
        return QuotaReading(percent: usedPercentage, resetsAt: reset, observedAt: observed, hasReset: false)
    }
}

struct QuotaReading {
    let percent: Double?
    let resetsAt: Date?
    let observedAt: Date?
    let hasReset: Bool
}

// MARK: - Sessions

struct SessionsBody: Decodable {
    let sessions: [CLISession]?
}

struct CLISession: Decodable, Identifiable {
    let id: String
    let title: String?
    let customTitle: String?
    let workspace: String?
    let accountId: String?
    let accountLabel: String?
    let running: Bool?
    let updatedAt: String?

    var displayTitle: String {
        if let customTitle, !customTitle.isEmpty { return customTitle }
        if let title, !title.isEmpty { return title }
        return L("未命名会话", "Untitled session")
    }

    var projectName: String? {
        guard let workspace, !workspace.isEmpty else { return nil }
        return (workspace as NSString).lastPathComponent
    }

    var updatedDate: Date? { updatedAt.flatMap(parseISODate) }
}

// MARK: - Session state

/// What `cage agent call status` says about the environment itself.
struct EnvironmentStatus: Decodable {
    let vmRunning: Bool?
    let ready: Bool?
}

/// What Claude Code records about one of its own live sessions, in a small
/// status file it keeps up to date. This is the only place that says whether
/// a session is working, finished, or stopped on a question.
struct SessionStatus: Decodable {
    let sessionId: String?
    let cwd: String?
    let status: String?
    let waitingFor: String?
    let pid: Int?
    /// When the process started, as `/proc/<pid>/stat` counts it. Together
    /// with the pid it says the file still belongs to the process that wrote it.
    let procStart: String?
    let kind: String?
    let entrypoint: String?

    private enum CodingKeys: String, CodingKey {
        case sessionId, cwd, status, waitingFor, pid, procStart, kind, entrypoint
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        sessionId = try? values.decode(String.self, forKey: .sessionId)
        cwd = try? values.decode(String.self, forKey: .cwd)
        status = try? values.decode(String.self, forKey: .status)
        waitingFor = try? values.decode(String.self, forKey: .waitingFor)
        pid = try? values.decode(Int.self, forKey: .pid)
        procStart = (try? values.decode(String.self, forKey: .procStart))
            ?? (try? values.decode(Int.self, forKey: .procStart)).map(String.init)
        kind = try? values.decode(String.self, forKey: .kind)
        entrypoint = try? values.decode(String.self, forKey: .entrypoint)
    }

    /// Separators the status script puts around each record and inside it.
    /// Neither byte can occur unescaped in JSON, so a status file may be
    /// written on one line or many.
    static let recordSeparator: UInt8 = 0x1E
    static let fieldSeparator: UInt8 = 0x1D

    /// Sessions run by Claude's desktop app or by an agent runner have these
    /// entry points; they are not sessions the user sits in front of.
    private static let otherEntrypoints: Set<String> = [
        "claude-desktop", "claude-desktop-3p", "local-agent", "local_agent", "remote_desktop",
    ]

    /// Reads the status script's output: for each status file, the pid it is
    /// named after, that process's `/proc/<pid>/stat`, and the file itself.
    /// A record counts only while its file still describes a live process,
    /// by the same rules Cage applies (its `agent_activity.py`): the process
    /// is not a zombie or stopped, and its pid and start time are the ones
    /// the file names, so a pid reused by another program is not mistaken
    /// for the session. A session found in two places is taken once.
    static func parse(_ output: Data) -> [SessionStatus] {
        let decoder = JSONDecoder()
        var seen = Set<String>()
        var live: [SessionStatus] = []
        for record in output.split(separator: recordSeparator) {
            let parts = record.split(separator: fieldSeparator, maxSplits: 2, omittingEmptySubsequences: false)
            guard parts.count == 3,
                  let pid = Int(String(decoding: parts[0], as: UTF8.self)),
                  let process = ProcessStat(String(decoding: parts[1], as: UTF8.self)), process.isLive,
                  let status = try? decoder.decode(SessionStatus.self, from: Data(parts[2])),
                  status.pid == pid, status.procStart == process.startTime,
                  status.kind == "interactive" || status.kind == "bg",
                  !otherEntrypoints.contains(status.entrypoint ?? ""),
                  let id = status.sessionId, seen.insert(id).inserted
            else { continue }
            live.append(status)
        }
        return live
    }
}

/// The two fields of `/proc/<pid>/stat` that say whether a process is the
/// live one a status file was written by.
struct ProcessStat {
    let state: String
    let startTime: String

    /// The line is "pid (name) state …"; a name may itself contain ") ", so
    /// the fields are counted from the last one. Start time is field 22.
    init?(_ line: String) {
        guard let nameEnd = line.range(of: ") ", options: .backwards) else { return nil }
        let fields = line[nameEnd.upperBound...].split(whereSeparator: { $0 == " " || $0 == "\n" })
        guard fields.count > 19 else { return nil }
        state = String(fields[0])
        startTime = String(fields[19])
    }

    /// Not a zombie, dead, stopped or traced process.
    var isLive: Bool { !["Z", "X", "x", "T", "t"].contains(state) }
}

/// Cage numbers sessions differently from Claude Code; its local record of a
/// session names the Claude Code session behind it.
struct SessionLink: Decodable {
    let cliId: String?
}

enum SessionState: Equatable {
    /// Stopped until the user answers; the reason is Claude Code's own wording.
    case needsUser(String?)
    case working
    case idle
    /// Running, but no status could be matched to it.
    case unknown

    init(_ status: SessionStatus) {
        switch status.status {
        case "waiting", "blocked": self = .needsUser(status.waitingFor)
        case "busy": self = .working
        case "idle": self = .idle
        default: self = .unknown
        }
    }

    /// Order in the list: what needs the user comes first.
    var rank: Int {
        switch self {
        case .needsUser: return 0
        case .working: return 1
        case .idle: return 2
        case .unknown: return 3
        }
    }
}

struct SessionItem: Identifiable {
    let session: CLISession
    let state: SessionState
    var id: String { session.id }
}
