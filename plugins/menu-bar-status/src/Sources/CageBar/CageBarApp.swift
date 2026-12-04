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

    var body: some Scene {
        MenuBarExtra {
            PanelView()
                .environmentObject(store)
        } label: {
            if store.showsCageIcon, let icon = Self.barIcon {
                Image(nsImage: icon)
            } else {
                Image(systemName: store.barSymbol)
            }
        }
        .menuBarExtraStyle(.window)
    }
}
