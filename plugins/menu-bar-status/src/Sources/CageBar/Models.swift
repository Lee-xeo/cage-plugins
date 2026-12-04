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

    var displayName: String { name ?? label ?? email ?? id }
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

/// What Claude Code records about one of its own live sessions, in a small
/// status file it keeps up to date. This is the only place that says whether
/// a session is working, finished, or stopped on a question.
struct SessionStatus: Decodable {
    let sessionId: String?
    let cwd: String?
    let status: String?
    let waitingFor: String?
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
