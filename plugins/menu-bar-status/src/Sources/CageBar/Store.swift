import AppKit
import Foundation
import ServiceManagement

@MainActor
final class Store: ObservableObject {
    enum Phase: Equatable {
        case loading
        case ok
        case notInstalled
        case stopped
        case error(String)
    }

    @Published private(set) var phase: Phase = .loading
    @Published private(set) var accounts: [Account] = []
    @Published private(set) var runningSessions: [CLISession] = []
    @Published private(set) var lastUpdated: Date?
    @Published private(set) var isRefreshing = false
    @Published private(set) var isCheckingQuota = false
    @Published var launchAtLogin = SMAppService.mainApp.status == .enabled
    @Published var launchAtLoginError: String?

    /// Sessions change often and quota rarely, so quota is read on every
    /// sixth pass (once a minute) and whenever the panel is opened.
    private let interval: UInt64 = 10_000_000_000
    private let quotaEvery = 6
    /// How old a quota reading may get before Cage is asked for a new one.
    private let backgroundQuotaAge: TimeInterval = 600
    private let panelQuotaAge: TimeInterval = 120
    private var client = CageClient.locate()
    private var pass = 0
    private var lastQuotaCheck: Date?
    private var accountsLoaded = false
    private var queuedQuotaAge: TimeInterval?

    init() {
        Task { [weak self] in
            while let self, !Task.isCancelled {
                await self.refreshNow(quotaMaxAge: self.pass % self.quotaEvery == 0 ? self.backgroundQuotaAge : nil)
                self.pass += 1
                try? await Task.sleep(nanoseconds: self.interval)
            }
        }
    }

    /// The refresh button: always asks Cage for a new quota reading.
    func refresh() {
        Task { await refreshNow(quotaMaxAge: 0) }
    }

    func panelOpened() {
        Task { await refreshNow(quotaMaxAge: panelQuotaAge) }
    }

    /// `quotaMaxAge` nil reads sessions only. Otherwise accounts are read too,
    /// and Cage is asked for a new quota reading if the oldest is older.
    private func refreshNow(quotaMaxAge: TimeInterval?) async {
        if client == nil { client = CageClient.locate() }
        guard let client else {
            phase = .notInstalled
            return
        }
        // A request that arrives mid-read is kept and served right after it,
        // so opening the panel during a background pass still gets its quota.
        if isRefreshing {
            if let quotaMaxAge { queuedQuotaAge = min(queuedQuotaAge ?? quotaMaxAge, quotaMaxAge) }
            return
        }
        isRefreshing = true
        var request = quotaMaxAge
        while true {
            await read(client, quotaMaxAge: request)
            guard let queued = queuedQuotaAge else { break }
            queuedQuotaAge = nil
            request = queued
        }
        isRefreshing = false
    }

    private func read(_ client: CageClient, quotaMaxAge: TimeInterval?) async {
        do {
            let sessions = try await client.sessions()
            runningSessions = sessions
                .filter { $0.running == true }
                .sorted { ($0.updatedDate ?? .distantPast) > ($1.updatedDate ?? .distantPast) }
            if quotaMaxAge != nil || !accountsLoaded {
                let data = try await client.accounts()
                // A quota check in flight publishes its own, newer rosters.
                if !isCheckingQuota { accounts = data.accounts ?? [] }
                accountsLoaded = true
            }
            lastUpdated = Date()
            phase = .ok
            if let quotaMaxAge, quotaNeedsCheck(olderThan: quotaMaxAge) {
                // Not awaited: a check takes seconds per account, and the
                // session list should keep updating meanwhile.
                Task { await checkQuota(client) }
            }
        } catch CageError.service(let code, let message) {
            if code == "service_unavailable" {
                runningSessions = []
                phase = .stopped
            } else {
                phase = .error(message.isEmpty ? code : message)
            }
        } catch CageError.failed(let message) {
            phase = .error(message)
        } catch {
            phase = .error(error.localizedDescription)
        }
    }

    private func quotaNeedsCheck(olderThan maxAge: TimeInterval) -> Bool {
        guard !isCheckingQuota else { return false }
        let now = Date()
        let usable = accounts.filter { $0.isEnabled && $0.isReady }
        guard !usable.isEmpty else { return false }
        // An account that never reports would otherwise be asked on every pass.
        if maxAge > 0, let last = lastQuotaCheck, now.timeIntervalSince(last) < maxAge { return false }
        // The stalest account decides; one without a reading counts as oldest.
        let oldest = usable.map { $0.quota?.observedAt ?? 0 }.min() ?? 0
        return now.timeIntervalSince1970 - oldest >= maxAge
    }

    /// A failed check leaves the previous reading in place; its age is shown.
    private func checkQuota(_ client: CageClient) async {
        guard !isCheckingQuota else { return }
        isCheckingQuota = true
        defer { isCheckingQuota = false }
        lastQuotaCheck = Date()
        guard var data = try? await client.startQuotaCheck() else { return }
        for _ in 0..<45 where data.usagePanelRunning == true {
            try? await Task.sleep(nanoseconds: 2_000_000_000)
            guard let next = try? await client.accountsKeepingCheckAlive() else { break }
            data = next
            if let partial = data.accounts { accounts = partial }
        }
        if let fresh = data.accounts { accounts = fresh }
    }

    // MARK: - Menu bar label

    /// The colour icon stands for a reachable Cage; trouble shows the dashed symbol.
    var showsCageIcon: Bool { phase == .ok || phase == .loading }

    var barSymbol: String {
        switch phase {
        case .ok, .loading: return "rectangle.split.3x1"
        case .notInstalled, .stopped, .error: return "rectangle.dashed"
        }
    }

    func accountName(for session: CLISession) -> String? {
        if let match = accounts.first(where: { $0.id == session.accountId }) { return match.displayName }
        return session.accountLabel
    }

    // MARK: - Actions

    func openCage() {
        guard let client else { return }
        if let bundle = client.appBundle {
            NSWorkspace.shared.openApplication(at: bundle, configuration: NSWorkspace.OpenConfiguration())
        } else {
            let process = Process()
            process.executableURL = client.binary
            process.arguments = ["up"]
            try? process.run()
        }
    }

    func setLaunchAtLogin(_ enabled: Bool) {
        do {
            if enabled {
                try SMAppService.mainApp.register()
            } else {
                try SMAppService.mainApp.unregister()
            }
            launchAtLoginError = nil
        } catch {
            launchAtLoginError = error.localizedDescription
        }
        launchAtLogin = SMAppService.mainApp.status == .enabled
    }
}
