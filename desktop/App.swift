import AppKit

@main
enum App {
    @MainActor
    static func main() {
        let dqx = DQX()
        NSApplication.shared.setActivationPolicy(.regular)
        NSApplication.shared.delegate = dqx
        withExtendedLifetime(dqx) { NSApplication.shared.run() }
    }
}
