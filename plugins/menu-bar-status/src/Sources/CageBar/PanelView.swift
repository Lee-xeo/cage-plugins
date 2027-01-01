import SwiftUI

struct PanelView: View {
    @EnvironmentObject private var store: Store

    var body: some View {
        // Ages and countdowns are relative to now, so redraw them as time passes.
        TimelineView(.periodic(from: .now, by: 30)) { timeline in
            VStack(alignment: .leading, spacing: 0) {
                header
                Divider()
                content(now: timeline.date)
                Divider()
                footer
            }
        }
        .frame(width: 340)
        // Measured at its natural height, then pinned to the top of the
        // window with the material filling all of it. While the window is
        // taller than the content (it is, for a moment, whenever the list gets
        // shorter) nothing moves but the window's bottom edge.
        .background(WindowFitter())
        .frame(maxHeight: .infinity, alignment: .top)
        // The material system menus are made of. The panel window's own
        // material is far more see-through, and turns muddy over a dark window.
        .background(MenuMaterial())
        .onAppear { store.panelOpened() }
    }

    // MARK: - Header

    private var header: some View {
        HStack(spacing: 8) {
            Circle()
                .fill(statusColor)
                .frame(width: 8, height: 8)
            Text("Cage")
                .font(.system(size: 13, weight: .semibold))
            Text(statusText)
                .font(.system(size: 12))
                .foregroundStyle(.secondary)
            Spacer()
            if store.isRefreshing || store.isCheckingQuota {
                ProgressView().controlSize(.small)
            } else {
                Button(action: store.refresh) {
                    Image(systemName: "arrow.clockwise")
                }
                .buttonStyle(.borderless)
                .help(L("刷新，并让 Cage 重新检查额度", "Refresh and have Cage re-check quota"))
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
    }

    private var statusColor: Color {
        switch store.phase {
        case .ok: return .green
        case .loading: return .gray
        case .stopped, .notInstalled: return .gray
        case .error: return .orange
        }
    }

    private var statusText: String {
        switch store.phase {
        case .ok: return L("运行中", "Running")
        case .loading: return L("正在读取…", "Loading…")
        case .stopped: return L("未运行", "Not running")
        case .notInstalled: return L("未安装", "Not installed")
        case .error: return L("读取出错", "Read error")
        }
    }

    // MARK: - Content

    @ViewBuilder
    private func content(now: Date) -> some View {
        switch store.phase {
        case .notInstalled:
            notice(
                L("没有找到 Cage", "Cage was not found"),
                L("请先安装 Cage.app，或用环境变量 CAGE_BIN 指定 cage 命令的位置。",
                  "Install Cage.app, or point the CAGE_BIN environment variable at the cage command.")
            )
        case .stopped:
            VStack(alignment: .leading, spacing: 8) {
                notice(
                    L("Cage 后台服务没有运行", "The Cage service is not running"),
                    L("打开 Cage 后，这里会显示会话和额度。", "Sessions and quota appear here once Cage is open.")
                )
                Button(L("打开 Cage", "Open Cage"), action: store.openCage)
                    .padding(.horizontal, 14)
                    .padding(.bottom, 12)
            }
        default:
            if case .error(let message) = store.phase {
                notice(L("读取 Cage 状态失败", "Could not read Cage's state"), message)
                Divider()
            }
            sectionTitle(L("账号额度", "Account quota"))
            if store.accounts.isEmpty {
                emptyRow(store.phase == .loading
                    ? L("正在读取…", "Loading…")
                    : L("Cage 里还没有 Claude 账号", "No Claude accounts in Cage yet"))
            } else {
                let cards = VStack(alignment: .leading, spacing: 12) {
                    ForEach(store.accounts) { account in
                        AccountCard(account: account, now: now)
                    }
                }
                .padding(.horizontal, 14)
                .padding(.bottom, 12)
                // Past three accounts the panel would outgrow a small screen.
                if store.accounts.count > 3 {
                    ScrollView { cards }.frame(height: 270)
                } else {
                    cards
                }
            }
            Divider()
            FoldHeader(
                title: L("会话", "Sessions") + "  \(store.sessions.count)",
                collapsed: store.isCollapsed("sessions"),
                action: { store.toggleCollapsed("sessions") }
            )
            .font(.system(size: 11, weight: .semibold))
            .foregroundStyle(.secondary)
            .padding(.horizontal, 14)
            .padding(.top, 10)
            .padding(.bottom, 6)
            if !store.isCollapsed("sessions") {
                sessionList(now: now)
            }
        }
    }

    @ViewBuilder
    private func sessionList(now: Date) -> some View {
        if store.sessions.isEmpty {
            emptyRow(L("没有打开的会话", "No sessions are open"))
        } else {
            // Already sorted by state, so each state's sessions are adjacent.
            let groups = Dictionary(grouping: store.sessions) { $0.state.rank }
            let shown = store.sessions.filter { !store.isCollapsed("group.\($0.state.rank)") }.count
            let rows = VStack(alignment: .leading, spacing: 0) {
                ForEach(groups.keys.sorted(), id: \.self) { rank in
                    let items = groups[rank] ?? []
                    let key = "group.\(rank)"
                    FoldHeader(
                        title: SessionRow.groupTitle(items[0].state) + "  \(items.count)",
                        collapsed: store.isCollapsed(key),
                        action: { store.toggleCollapsed(key) }
                    )
                    .font(.system(size: 10.5, weight: .medium))
                    .foregroundStyle(SessionRow.color(items[0].state))
                    .padding(.horizontal, 8)
                    .padding(.top, 4)
                    .padding(.bottom, 2)
                    if !store.isCollapsed(key) {
                        ForEach(items) { item in
                            SessionRow(
                                session: item.session,
                                state: item.state,
                                accountName: store.accounts.count > 1 ? store.accountName(for: item.session) : nil,
                                now: now,
                                action: store.openCage
                            )
                        }
                    }
                }
            }
            .padding(.horizontal, 6)
            .padding(.bottom, 6)
            if shown > 6 {
                ScrollView { rows }.frame(height: 300)
            } else {
                rows
            }
        }
    }

    private func sectionTitle(_ text: String) -> some View {
        Text(text)
            .font(.system(size: 11, weight: .semibold))
            .foregroundStyle(.secondary)
            .padding(.horizontal, 14)
            .padding(.top, 10)
            .padding(.bottom, 6)
    }

    private func emptyRow(_ text: String) -> some View {
        Text(text)
            .font(.system(size: 12))
            .foregroundStyle(.secondary)
            .padding(.horizontal, 14)
            .padding(.bottom, 12)
    }

    private func notice(_ title: String, _ detail: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title).font(.system(size: 13, weight: .medium))
            Text(detail)
                .font(.system(size: 12))
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 12)
    }

    // MARK: - Footer

    private var footer: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack {
                Button(L("打开 Cage", "Open Cage"), action: store.openCage)
                Spacer()
                Toggle(L("登录时启动", "Launch at login"), isOn: Binding(
                    get: { store.launchAtLogin },
                    set: { store.setLaunchAtLogin($0) }
                ))
                .toggleStyle(.checkbox)
                Button(L("退出", "Quit")) { NSApplication.shared.terminate(nil) }
            }
            .font(.system(size: 12))
            if let error = store.launchAtLoginError {
                Text(error)
                    .font(.system(size: 11))
                    .foregroundStyle(.orange)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(.horizontal, 14)
        .padding(.vertical, 10)
    }
}

// MARK: - Account card

private struct AccountCard: View {
    let account: Account
    let now: Date

    var body: some View {
        VStack(alignment: .leading, spacing: 7) {
            HStack(spacing: 6) {
                Text(account.displayName)
                    .font(.system(size: 13, weight: .medium))
                    .lineLimit(1)
                if let plan = account.plan, !plan.isEmpty {
                    Text(plan.uppercased())
                        .font(.system(size: 9, weight: .semibold))
                        .padding(.horizontal, 5)
                        .padding(.vertical, 1.5)
                        .background(Color.primary.opacity(0.08), in: Capsule())
                        .foregroundStyle(.secondary)
                }
                Spacer()
                if let note = statusNote {
                    Text(note)
                        .font(.system(size: 11))
                        .foregroundStyle(.orange)
                }
            }
            if let quota = account.quota {
                QuotaRow(title: L("5 小时", "5 hours"), window: quota.fiveHour, now: now)
                QuotaRow(title: L("7 天", "7 days"), window: quota.sevenDay, now: now)
                if let stale = staleNote(quota) {
                    Text(stale)
                        .font(.system(size: 10.5))
                        .foregroundStyle(.tertiary)
                }
            } else {
                Text(L("还没有额度读数", "No quota reading yet"))
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
            }
        }
        .opacity(account.isEnabled && account.isReady ? 1 : 0.55)
    }

    private var statusNote: String? {
        if !account.isEnabled { return L("已停用", "Disabled") }
        switch account.status {
        case "ready", nil: return nil
        case "signed_out": return L("已登出", "Signed out")
        case "pending": return L("等待登录", "Sign-in pending")
        case "changed": return L("登录账号已变更", "Signed-in account changed")
        case "duplicate": return L("与其他账号重复", "Same as another account")
        case "identity_conflict": return L("账号身份冲突", "Account identity conflict")
        case let other?: return other
        }
    }

    /// A signed-out account cannot be re-checked, and a check can fail, so a
    /// reading can be days old. Say so instead of presenting it as live.
    private func staleNote(_ quota: Quota) -> String? {
        // Cage can renew one window and keep an older reading for the other,
        // so the note goes by the oldest reading still shown as a percentage.
        let shown = [quota.fiveHour, quota.sevenDay]
            .compactMap { $0?.reading(at: now) }
            .filter { $0.percent != nil }
            .compactMap(\.observedAt)
        guard let date = shown.min() ?? quota.observedAt.flatMap({ $0 > 0 ? Date(timeIntervalSince1970: $0) : nil })
        else { return nil }
        guard now.timeIntervalSince(date) > 15 * 60 else { return nil }
        return L("读数来自 \(ago(date, now: now))", "Read \(ago(date, now: now))")
    }
}

private struct QuotaRow: View {
    let title: String
    let window: QuotaWindow?
    let now: Date

    var body: some View {
        let reading = window?.reading(at: now)
        VStack(spacing: 3) {
            HStack(spacing: 6) {
                Text(title)
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                Spacer()
                Text(detail(reading))
                    .font(.system(size: 11))
                    .foregroundStyle(.tertiary)
                Text(reading?.percent.map { "\(Int($0.rounded()))%" } ?? "—")
                    .font(.system(size: 11, weight: .medium).monospacedDigit())
                    .frame(minWidth: 32, alignment: .trailing)
            }
            GeometryReader { geometry in
                ZStack(alignment: .leading) {
                    Capsule().fill(Color.primary.opacity(0.1))
                    Capsule()
                        .fill(color(reading?.percent ?? 0))
                        .frame(width: geometry.size.width * min(1, max(0, (reading?.percent ?? 0) / 100)))
                }
            }
            .frame(height: 5)
        }
    }

    private func detail(_ reading: QuotaReading?) -> String {
        guard let reading else { return "" }
        if reading.hasReset { return L("读数已过期", "reading expired") }
        if let reset = reading.resetsAt { return resetsIn(reset, now: now) }
        return ""
    }

    private func color(_ percent: Double) -> Color {
        switch percent {
        case ..<70: return .accentColor
        case ..<90: return .orange
        default: return .red
        }
    }
}

// MARK: - Fold header

/// A heading that folds what is under it; the whole line is the click target.
private struct FoldHeader: View {
    let title: String
    let collapsed: Bool
    let action: () -> Void

    var body: some View {
        Button(action: action) {
            HStack(spacing: 4) {
                Image(systemName: collapsed ? "chevron.right" : "chevron.down")
                    .font(.system(size: 8, weight: .semibold))
                    .frame(width: 9)
                Text(title)
                Spacer(minLength: 0)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(collapsed ? L("展开", "Expand") : L("折叠", "Collapse"))
    }
}

// MARK: - Session row

private struct SessionRow: View {
    let session: CLISession
    let state: SessionState
    let accountName: String?
    let now: Date
    let action: () -> Void
    // Held as a plain State value, not with @State: in the macOS 27 SDK that
    // attribute is a macro whose plugin ships only with full Xcode, and this
    // package should build with the Command Line Tools alone.
    private let hovering = State(initialValue: false)

    var body: some View {
        Button(action: action) {
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Circle()
                    .fill(hovering.wrappedValue ? Color.white : Self.color(state))
                    .frame(width: 6, height: 6)
                    .alignmentGuide(.firstTextBaseline) { $0[.bottom] + 3 }
                VStack(alignment: .leading, spacing: 2) {
                    Text(session.displayTitle)
                        .font(.system(size: 12.5))
                        .foregroundStyle(hovering.wrappedValue ? Color.white : Color.primary)
                        .lineLimit(1)
                    Text(subtitle)
                        .font(.system(size: 11))
                        .foregroundStyle(hovering.wrappedValue ? Color.white.opacity(0.85) : Color.secondary)
                        .lineLimit(1)
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 8)
            .padding(.vertical, 6)
            // Highlighted the way a system menu highlights the item under the pointer.
            .background(hovering.wrappedValue ? Color.accentColor : .clear, in: RoundedRectangle(cornerRadius: 7))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { hovering.wrappedValue = $0 }
        .help(session.workspace ?? "")
    }

    static func color(_ state: SessionState) -> Color {
        switch state {
        case .needsUser: return .orange
        case .working: return .green
        case .idle, .unknown: return .secondary
        }
    }

    static func groupTitle(_ state: SessionState) -> String {
        switch state {
        case .needsUser: return L("需要你操作", "Needs you")
        case .working: return L("运行中", "Working")
        case .idle: return L("空闲", "Idle")
        case .unknown: return L("状态未知", "State unknown")
        }
    }

    /// Claude Code's reason for waiting, in the interface language where it
    /// is one of the fixed phrases; anything else is shown as written.
    private var waitingReason: String? {
        guard case .needsUser(let reason) = state else { return nil }
        guard let reason, !reason.isEmpty else { return L("等待你操作", "Waiting for you") }
        switch reason {
        case "dialog open": return L("有对话框等你处理", "A dialog is open")
        case "input needed": return L("等你输入", "Input needed")
        case "sandbox request": return L("等你批准沙箱请求", "Sandbox request")
        case "goal proposal": return L("等你确认目标", "Goal proposal")
        default:
            if reason.hasPrefix("approve ") {
                return L("等你批准 \(reason.dropFirst(8))", "Approve \(reason.dropFirst(8))")
            }
            return reason
        }
    }

    private var subtitle: String {
        var parts: [String] = []
        if let waitingReason { parts.append(waitingReason) }
        if let project = session.projectName { parts.append(project) }
        if let accountName { parts.append(accountName) }
        if let date = session.updatedDate { parts.append(ago(date, now: now)) }
        return parts.joined(separator: " · ")
    }
}

// MARK: - Background

/// The frosted material of a system menu, blurring what is behind the panel.
private struct MenuMaterial: NSViewRepresentable {
    func makeNSView(context: Context) -> NSVisualEffectView {
        let view = NSVisualEffectView()
        view.material = .menu
        view.blendingMode = .behindWindow
        view.state = .active
        return view
    }

    func updateNSView(_ view: NSVisualEffectView, context: Context) {}
}

/// Keeps the panel window as tall as its content. The window grows with the
/// content by itself but never shrinks back, so a shorter list (a group
/// folded, a state group gone) would leave it too tall. This view sits behind
/// the content at the content's natural size, so its height is the height
/// the window should have.
private struct WindowFitter: NSViewRepresentable {
    func makeNSView(context: Context) -> NSView { FittingView() }
    func updateNSView(_ view: NSView, context: Context) {}

    private final class FittingView: NSView {
        override func layout() {
            super.layout()
            // In this same pass, so the content's new layout and the window's
            // new size reach the screen in one frame. Done a moment later, the
            // old-sized window shows for a frame and the panel seems to twitch.
            guard !fitting, bounds.height > 1, let window, let content = window.contentView else { return }
            // The window's content has no height yet in the first pass after
            // the panel opens; fitting to that would stretch the window.
            guard content.bounds.height > 1 else { return }
            let surplus = content.bounds.height - bounds.height
            guard abs(surplus) > 0.5 else { return }
            fitting = true
            defer { fitting = false }
            var frame = window.frame
            frame.origin.y += surplus // the top edge stays under the menu bar
            frame.size.height -= surplus
            window.setFrame(frame, display: true)
        }

        /// Resizing the window lays this view out again; that pass must not resize.
        private var fitting = false
    }
}
