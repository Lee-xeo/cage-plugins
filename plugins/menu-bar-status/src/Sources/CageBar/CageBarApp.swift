import SwiftUI

@main
struct CageBarApp: App {
    @StateObject private var store = Store()

    /// The full-colour icon the build script copies into the app bundle.
    /// Absent under `swift run`, where the symbol is used instead.
    private static let barIcon: NSImage? = {
        guard let image = Bundle.main.image(forResource: "MenuBarIcon") else { return nil }
        image.size = NSSize(width: 18, height: 18)
        image.isTemplate = false
        return image
    }()

    /// The icon with an orange dot in its corner: a session is waiting for the user.
    private static func badged(_ icon: NSImage) -> NSImage {
        let image = NSImage(size: icon.size, flipped: false) { rect in
            icon.draw(in: rect)
            let dot = NSRect(x: rect.maxX - 7.5, y: rect.maxY - 7.5, width: 7, height: 7)
            NSColor.white.setFill()
            NSBezierPath(ovalIn: dot.insetBy(dx: -1, dy: -1)).fill()
            NSColor.systemOrange.setFill()
            NSBezierPath(ovalIn: dot).fill()
            return true
        }
        image.isTemplate = false
        return image
    }

    var body: some Scene {
        MenuBarExtra {
            PanelView()
                .environmentObject(store)
        } label: {
            if store.showsCageIcon, let icon = Self.barIcon {
                Image(nsImage: store.needsUserCount > 0 ? Self.badged(icon) : icon)
            } else {
                Image(systemName: store.barSymbol)
            }
        }
        .menuBarExtraStyle(.window)
    }
}
