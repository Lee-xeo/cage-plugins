import Foundation

private let prefersChinese: Bool = {
    (Locale.preferredLanguages.first ?? "en").hasPrefix("zh")
}()

/// Two-language strings: Chinese when the system prefers it, English otherwise.
func L(_ zh: String, _ en: String) -> String {
    prefersChinese ? zh : en
}

// Made once: the session list is re-sorted by date on every refresh, and a
// formatter is costly to build. ISO8601DateFormatter is safe to share.
private let fractionalISO: ISO8601DateFormatter = {
    let formatter = ISO8601DateFormatter()
    formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
    return formatter
}()

private let plainISO: ISO8601DateFormatter = {
    let formatter = ISO8601DateFormatter()
    formatter.formatOptions = [.withInternetDateTime]
    return formatter
}()

/// Cage writes timestamps with one to three fractional digits ("…:28.07Z").
func parseISODate(_ string: String) -> Date? {
    if let date = fractionalISO.date(from: string) { return date }
    var plain = string
    if let fraction = plain.range(of: #"\.\d+"#, options: .regularExpression) {
        plain.removeSubrange(fraction)
    }
    return plainISO.date(from: plain)
}

/// "3 分钟前" / "3m ago"
func ago(_ date: Date, now: Date) -> String {
    let seconds = max(0, Int(now.timeIntervalSince(date)))
    switch seconds {
    case ..<60: return L("刚刚", "just now")
    case ..<3600: return L("\(seconds / 60) 分钟前", "\(seconds / 60)m ago")
    case ..<86400: return L("\(seconds / 3600) 小时前", "\(seconds / 3600)h ago")
    default: return L("\(seconds / 86400) 天前", "\(seconds / 86400)d ago")
    }
}

/// "2 小时 13 分后重置" / "resets in 2h 13m"
func resetsIn(_ date: Date, now: Date) -> String {
    let minutes = max(1, Int(date.timeIntervalSince(now) / 60))
    let hours = minutes / 60
    let days = hours / 24
    let span: String
    if days >= 1 {
        span = L("\(days) 天 \(hours % 24) 小时", "\(days)d \(hours % 24)h")
    } else if hours >= 1 {
        span = L("\(hours) 小时 \(minutes % 60) 分", "\(hours)h \(minutes % 60)m")
    } else {
        span = L("\(minutes) 分钟", "\(minutes)m")
    }
    return L("\(span)后重置", "resets in \(span)")
}
